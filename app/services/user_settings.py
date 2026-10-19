"""アプリ全体の設定。QSettingsの単一レコードを専用Python threadで扱う。

本文・runtime authority・create replay payloadは保存しない。Windows productionは
HKCUの固定application identity、テストだけ明示INI pathを使う。
通常モードの明示preferences-only capabilityはUI設定だけを更新し、
Conversation identityのwriteには専用Storage ownerを必須とする。
"""

from concurrent.futures import Future
from dataclasses import dataclass, replace
from enum import Enum
import json
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Lock, Thread

from PySide6.QtCore import QLockFile, QSettings, QStandardPaths

from app.models.conversation import ConversationId


class StartupDestination(str, Enum):
    HOME = "home"
    LAST_CHARACTER_MAIN = "last_character_main"
    LAST_CONVERSATION = "last_conversation"
    CHARACTER_SELECTION = "character_selection"


@dataclass(frozen=True)
class ConversationRef:
    store_id: str
    character_id: str
    conversation_id: ConversationId

    def __post_init__(self):
        ConversationId(self.store_id)
        if type(self.character_id) is not str or not self.character_id:
            raise ValueError("invalid character identity")
        if type(self.conversation_id) is not ConversationId:
            raise ValueError("invalid conversation identity")


@dataclass(frozen=True)
class UserSettings:
    destination: StartupDestination = StartupDestination.HOME
    last_character_id: str | None = None
    last_conversation: ConversationRef | None = None
    mains: tuple[ConversationRef, ...] = ()
    show_title: bool = True

    def main_for(self, store_id, character_id):
        return next((ref for ref in self.mains
                     if ref.store_id == store_id and ref.character_id == character_id), None)


def _ref_data(ref):
    return dict(store_id=ref.store_id, character_id=ref.character_id,
                conversation_id=ref.conversation_id.value)


def encode(settings):
    return json.dumps(dict(format="puella-user-settings", version=1,
                           destination=settings.destination.value,
                           show_title=settings.show_title,
                           last_character_id=settings.last_character_id,
                           last_conversation=(_ref_data(settings.last_conversation)
                                              if settings.last_conversation else None),
                           mains=[_ref_data(ref) for ref in settings.mains]), ensure_ascii=True)


def decode(raw):
    def pairs(items):
        values = dict(items)
        if len(values) != len(items):
            raise ValueError("duplicate setting keys")
        return values

    data = json.loads(raw, object_pairs_hook=pairs)
    keys = {"format", "version", "destination", "last_character_id", "last_conversation", "mains"}
    if (type(data) is not dict or set(data) not in (keys, keys | {"show_title"})
            or data["format"] != "puella-user-settings"
            or type(data["version"]) is not int or data["version"] != 1):
        raise ValueError("unknown settings format")
    show_title = data.get("show_title", True)
    if type(show_title) is not bool:
        raise ValueError("invalid title preference")
    character = data["last_character_id"]
    if character is not None and (type(character) is not str or not character):
        raise ValueError("invalid last character")

    def ref(value):
        if type(value) is not dict or set(value) != {"store_id", "character_id", "conversation_id"}:
            raise ValueError("invalid conversation reference")
        return ConversationRef(value["store_id"], value["character_id"],
                               ConversationId(value["conversation_id"]))

    if type(data["mains"]) is not list:
        raise ValueError("invalid main registry")
    mains = tuple(ref(value) for value in data["mains"])
    if len({(value.store_id, value.character_id) for value in mains}) != len(mains):
        raise ValueError("duplicate main identity")
    return UserSettings(StartupDestination(data["destination"]), character,
                        ref(data["last_conversation"]) if data["last_conversation"] is not None else None,
                        mains, show_title)


class SettingsWorker:
    """Qt objectはworker内で構築・破棄。GUIはFutureとthread帰還を別々に観測する。"""
    KEY = "product/settings-v1"

    def __init__(self, *, ini_path: Path | None = None, store=None, autostart=True,
                 preferences_only=False):
        self._thread = None
        self.ini_path = ini_path
        self.store = store
        # Explicit legacy capability: only the two UI preferences may change.
        # Conversation identity writes still require the dedicated Store owner.
        self.preferences_only = preferences_only and store is None
        self._queue = Queue()
        self._closed = False
        self._admission = Lock()
        self._stop = Event()
        self._waiting = Event()
        self._thread = Thread(target=self._run, name="PuellaUserSettings", daemon=False)
        self._start_attempted = False
        if autostart:
            self.start()

    def start(self):
        """起動前に製品ownerへ保持できる。実行後のreturn lossでも同じthreadを残す。"""
        with self._admission:
            if self._closed or self._start_attempted:
                raise RuntimeError("settings worker already started or closed")
            self._start_attempted = True
        try:
            self._thread.start()
        except BaseException:
            self.close()
            raise

    def submit(self, operation, *args):
        with self._admission:
            if self._closed:
                raise RuntimeError("settings admission closed")
            authority = None
            if operation != "load":
                if self.preferences_only and operation == "preferences":
                    future = Future()
                    self._queue.put((operation, args, "preferences", future))
                    return future
                if self.store is None:
                    raise RuntimeError("settings writes require the dedicated Storage owner")
                authority = (self.store.store_id, self.store.owner_session_id)
                self._require_owner(authority)
                # Register before queue publication, atomically against Store
                # failure/close. Initial read-only startup stays independent of
                # Storage admission; failed instances can still read settings.
                try:
                    registered = self.store.register_owner_release_worker(self._thread, self.close)
                except BaseException:
                    # Registration may have succeeded before return loss. Keep
                    # the Store-owned duty, close this worker's admission, and
                    # allow its physical return without requiring the caller.
                    self._closed = True
                    self._stop.set()
                    raise
                if not registered:
                    raise RuntimeError("settings Storage ownership is no longer current")
            future = Future()
            self._queue.put((operation, args, authority, future))
            return future

    def close(self):
        if not hasattr(self, "_admission"):
            return  # allocation failed before any Thread could be started
        with self._admission:
            self._closed = True
            self._stop.set()

    @property
    def waiting_for_lock(self):
        return self._waiting.is_set()

    def _require_owner(self, authority):
        if self.preferences_only and authority == "preferences":
            return
        if self.store is None or authority is None:
            raise RuntimeError("settings write authority unavailable")
        with self.store.conversation_binding_guard(*authority) as allowed:
            if not allowed:
                raise RuntimeError("settings Storage ownership is no longer current")

    @property
    def physically_closed(self):
        thread = getattr(self, "_thread", None)
        return thread is None or self._closed and not thread.is_alive()

    def _run(self):
        # A separate instance for each operation also resets QSettings' sticky
        # status after a read-only retry. No QObject crosses the worker boundary.
        while True:
            try:
                job = self._queue.get(timeout=0.05)
            except Empty:
                if self._closed:
                    return
                continue
            operation, args, authority, future = job
            try:
                value = self._execute(operation, args, authority)
            except Exception:
                # Raw OS/Qt exception text can contain private paths/values.
                future.set_exception(RuntimeError("user settings unavailable or invalid"))
            else:
                future.set_result(value)

    def _native(self):
        native = (QSettings(str(self.ini_path), QSettings.Format.IniFormat)
                  if self.ini_path is not None else
                  QSettings(QSettings.Format.NativeFormat, QSettings.Scope.UserScope,
                            "PuellaPartner", "PuellaPartner"))
        native.setFallbacksEnabled(False)
        return native

    def _lock_path(self):
        if self.ini_path is not None:
            return str(self.ini_path.resolve()) + ".product-settings.lock"
        # A per-user OS location, outside the Store's bootstrap namespace.
        location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)
        root = Path(location)
        if not location or not root.is_absolute() or not root.is_dir():
            raise RuntimeError("settings lock location unavailable")
        return str(root / "PuellaPartner.product-settings-v1.lock")

    def _execute(self, operation, args, authority):
        lock = QLockFile(self._lock_path())
        lock.setStaleLockTime(0)  # never expire an alive process by elapsed time
        acquired = False
        try:
            while not self._stop.is_set():
                if operation != "load":
                    self._require_owner(authority)
                if lock.tryLock(0):
                    acquired = True
                    break
                if lock.error() != QLockFile.LockError.LockFailedError:
                    raise RuntimeError("settings exclusion unavailable")
                self._waiting.set()
                self._stop.wait(0.05)  # worker only; shutdown interrupts the wait
            self._waiting.clear()
            # Pure entry claim against close(). No OS/Qt I/O holds this lock.
            # Once entered, this exact job retains custody through worker return.
            with self._admission:
                if not acquired or self._closed:
                    raise RuntimeError("settings operation stopped before publication")
                if operation != "load":
                    self._require_owner(authority)
            return self._update(operation, args, authority)
        finally:
            self._waiting.clear()
            if acquired:
                lock.unlock()

    def _update(self, operation, args, authority):
        # Re-read AFTER exclusion, including other processes' main reservations.
        native = self._native()
        native.sync()
        if native.status() != QSettings.Status.NoError:
            raise RuntimeError("settings read failed")
        snapshot = decode(native.value(self.KEY)) if native.contains(self.KEY) else UserSettings()
        if operation == "load":
            return snapshot
        if operation == "reserve_main":
            ref, = args
            if type(ref) is not ConversationRef or ref.store_id != authority[0]:
                raise ValueError("main must belong to the exact Storage owner")
            existing = snapshot.main_for(ref.store_id, ref.character_id)
            if existing is not None and existing != ref:
                raise ValueError("main already designated")
            updated = replace(snapshot, mains=snapshot.mains + (ref,)) if existing is None else snapshot
        elif operation == "remember":
            ref, = args
            if type(ref) is not ConversationRef or ref.store_id != authority[0]:
                raise ValueError("last Conversation must belong to the exact Storage owner")
            updated = replace(snapshot, last_character_id=ref.character_id, last_conversation=ref)
        elif operation == "destination":
            destination, = args
            if type(destination) is not StartupDestination:
                raise ValueError("typed destination required")
            updated = replace(snapshot, destination=destination)
        elif operation == "preferences":
            show_title, destination = args
            if type(show_title) is not bool or type(destination) is not StartupDestination:
                raise ValueError("typed startup preferences required")
            updated = replace(snapshot, show_title=show_title, destination=destination)
        else:
            raise ValueError("unsupported settings operation")
        payload = encode(updated)
        self._require_owner(authority)
        native.setValue(self.KEY, payload)
        native.sync()
        if native.status() != QSettings.Status.NoError:
            raise RuntimeError("settings publication unavailable")
        # Independently sync/read back under the same process exclusion.
        confirmed = self._native()
        confirmed.sync()
        if confirmed.status() != QSettings.Status.NoError or confirmed.value(self.KEY) != payload:
            raise RuntimeError("settings publication unavailable")
        return updated
