"""C1A conversation storage admission, ownership, and committed-history reads.

Importing this module has no filesystem, Qt application, thread, or SQLite effect.
The control slot is ``parent(A)/.PuellaPartner.conversations.intent.v1``.  Its
JSON contains only type/version, attempt ID, canonical P, store ID and INTENT.
"""

from __future__ import annotations

from concurrent.futures import Future
import ctypes
from dataclasses import dataclass
from enum import Enum
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import sqlite3
from threading import Event, Lock
from typing import Callable
from uuid import uuid4

from PySide6.QtCore import QStandardPaths, QThread

from app.models.conversation import ConversationId, PersistedTurn, Turn, TurnId, TurnState
from app.services import conversation_schema as schema


class StoragePhase(str, Enum):
    NOT_STARTED = "NOT_STARTED"
    STARTING = "STARTING"
    READY = "READY"
    FAILED = "FAILED"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"


class Admission(str, Enum):
    NEW_STORE_ALLOWED = "NEW_STORE_ALLOWED"
    CURRENT_BOOTSTRAP_CONTINUES = "CURRENT_BOOTSTRAP_CONTINUES"
    EXISTING_STORE = "EXISTING_STORE"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    RECOVERY_BLOCKED = "RECOVERY_BLOCKED"


@dataclass(frozen=True, slots=True)
class StartResult:
    admission: Admission
    ready: bool
    detail: str
    stages: tuple[Admission, ...] = ()


class StorageClosedError(RuntimeError):
    pass


class _AdmissionFailure(Exception):
    def __init__(self, admission: Admission, detail: str):
        self.admission = admission
        self.detail = detail
        super().__init__(detail)


@dataclass(frozen=True, slots=True)
class _Target:
    app: Path
    conversations: Path
    database: Path
    anchor: Path
    intent: Path


def _production_app_root() -> Path:
    # The fixed application identity is independent of mutable Qt organization
    # and application metadata. On Windows this is the AppLocalDataLocation for
    # the fixed application name PuellaPartner with no organization prefix.
    root = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)
    if not root:
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "Qt app-data root unavailable")
    generic = Path(os.path.abspath(root))
    if os.name != "nt" or generic.name.casefold() != "local" or generic.parent.name.casefold() != "appdata":
        # Qt normally returns .../AppData/Local on Windows. Unexpected layout
        # must not silently select a different conversation store.
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "unexpected Qt app-data layout")
    return generic / "PuellaPartner"


def _reject_reparse_components(path: Path) -> None:
    """Reject aliases in every existing component, including junctions."""
    if os.name != "nt":
        return
    for component in (path, *path.parents):
        try:
            attributes = component.lstat().st_file_attributes
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "path identity unavailable") from exc
        if attributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "reparse alias in managed path")


def _resolve_target(app_root: Path) -> _Target:
    app = Path(os.path.abspath(app_root))
    if app.name.casefold() != "puellapartner":
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "canonical application name unavailable")
    _reject_reparse_components(app / "conversations" / "conversations.sqlite3")
    try:
        anchor = app.parent.resolve(strict=True)
    except OSError as exc:
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "canonical control anchor unavailable") from exc
    if not anchor.is_dir():
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "canonical control anchor unavailable")
    app = anchor / "PuellaPartner"
    # No listing of H or inspection of A here: first evidence discovery follows
    # successful exclusive ownership acquisition in _StorageThread.run().
    conversations = app / "conversations"
    database = conversations / "conversations.sqlite3"
    return _Target(app, conversations, database, anchor,
                   anchor / ".PuellaPartner.conversations.intent.v1")


_local_owner_lock = Lock()
_local_owners: set[str] = set()
# Keep the Python owner and QThread alive even if a caller drops its reference
# while a physical close is still unsettled.
_active_store_lock = Lock()
_active_stores: set[ConversationStore] = set()


class _ExclusiveOwner:
    """A process-local guard plus a cross-process Windows named mutex."""

    def __init__(self, target: _Target) -> None:
        self.key = str(target.database).casefold()
        self.handle: int | None = None
        self._local_acquired = False

    def acquire(self) -> None:
        with _local_owner_lock:
            if self.key in _local_owners:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "store already owned")
            _local_owners.add(self.key)
            self._local_acquired = True
        try:
            if os.name != "nt":
                raise OSError("Windows owner primitive unavailable")
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
            kernel.CreateMutexW.restype = ctypes.c_void_p
            kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
            kernel.WaitForSingleObject.restype = ctypes.c_ulong
            kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
            kernel.CloseHandle.restype = ctypes.c_int
            # Global spans Windows logon sessions that can reach the same A/P.
            name = "Global\\PuellaPartner.Conversations." + sha256(self.key.encode("utf-8")).hexdigest()
            handle = kernel.CreateMutexW(None, 0, name)
            if not handle:
                raise OSError(ctypes.get_last_error(), "CreateMutexW")
            result = kernel.WaitForSingleObject(handle, 0)
            if result != 0:  # WAIT_TIMEOUT/WAIT_ABANDONED/WAIT_FAILED all fail closed.
                if result == 0x80:
                    kernel.ReleaseMutex(ctypes.c_void_p(handle))
                kernel.CloseHandle(ctypes.c_void_p(handle))
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "exclusive ownership unavailable")
            self.handle = handle
        except BaseException:
            if self._local_acquired:
                with _local_owner_lock:
                    _local_owners.discard(self.key)
                self._local_acquired = False
            raise

    def check(self) -> None:
        if self.handle is None or not self._local_acquired or self.key not in _local_owners:
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "ownership lost")

    def release(self) -> None:
        if self.handle is not None:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.ReleaseMutex.argtypes = (ctypes.c_void_p,)
            kernel.ReleaseMutex.restype = ctypes.c_int
            kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
            kernel.CloseHandle.restype = ctypes.c_int
            if not kernel.ReleaseMutex(ctypes.c_void_p(self.handle)):
                raise RuntimeError("storage mutex release failed")
            kernel.CloseHandle(ctypes.c_void_p(self.handle))
            self.handle = None
        if self._local_acquired:
            with _local_owner_lock:
                _local_owners.discard(self.key)
            self._local_acquired = False


def _flush_directory(path: Path) -> None:
    """Flush the parent namespace after exclusive E creation (Windows)."""
    if os.name != "nt":
        raise OSError("directory durability primitive unavailable")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
                                   ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p)
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.FlushFileBuffers.argtypes = (ctypes.c_void_p,)
    kernel.FlushFileBuffers.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel.CloseHandle.restype = ctypes.c_int
    handle = kernel.CreateFileW(str(path), 0x40000000, 7, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_last_error(), "open control directory for flush")
    try:
        if not kernel.FlushFileBuffers(ctypes.c_void_p(handle)):
            raise OSError(ctypes.get_last_error(), "flush control directory")
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def _intent_bytes(target: _Target, attempt_id: str, store_id: str) -> bytes:
    return json.dumps({"type": "puella-conversation-bootstrap", "version": 1,
                       "bootstrap_attempt_id": attempt_id, "target": str(target.database),
                       "store_id": store_id, "phase": "INTENT"},
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


def _read_intent(target: _Target) -> dict[str, object]:
    try:
        raw = target.intent.read_bytes()
        record = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "intent unreadable or malformed") from exc
    keys = {"type", "version", "bootstrap_attempt_id", "target", "store_id", "phase"}
    if (not isinstance(record, dict) or set(record) != keys
            or record["type"] != "puella-conversation-bootstrap"
            or type(record["version"]) is not int or record["version"] != 1
            or record["phase"] != "INTENT" or record["target"] != str(target.database)
            or not isinstance(record["bootstrap_attempt_id"], str)
            or not re.fullmatch("[0-9a-f]{32}", record["bootstrap_attempt_id"])
            or not isinstance(record["store_id"], str)
            or not re.fullmatch("[0-9a-f]{32}", record["store_id"])):
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "intent target/format mismatch")
    if raw != _intent_bytes(target, record["bootstrap_attempt_id"], record["store_id"]):
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "intent serialization mismatch")
    return record


def _write_intent_exclusive(path: Path, body: bytes) -> None:
    with path.open("xb") as output:
        if output.write(body) != len(body):
            raise OSError("short intent write")
        output.flush()
        os.fsync(output.fileno())


def _publish_intent(target: _Target, attempt_id: str, store_id: str) -> None:
    body = _intent_bytes(target, attempt_id, store_id)
    try:
        _write_intent_exclusive(target.intent, body)
        _flush_directory(target.anchor)
        if target.intent.read_bytes() != body or _read_intent(target)["store_id"] != store_id:
            raise OSError("intent readback mismatch")
    except BaseException as exc:
        # Preserve a partial/existing control artifact for recovery inspection.
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "intent publication unverified") from exc


def _list(path: Path) -> tuple[Path, ...]:
    try:
        with os.scandir(path) as entries:
            return tuple(Path(entry.path) for entry in entries)
    except OSError as exc:
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "evidence enumeration failed") from exc


def _identity(path: Path) -> tuple[int, int]:
    try:
        _reject_reparse_components(path)
        stat = path.stat(follow_symlinks=False)
        return stat.st_dev, stat.st_ino
    except OSError as exc:
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "target identity unavailable") from exc


def _discover(target: _Target, unrelated: Callable[[Path], bool], *, created_c: bool = False) -> Admission:
    """Enumerate known canonical control/store locations; unknown means blocked."""
    _reject_reparse_components(target.database)
    anchor_entries = _list(target.anchor)
    for entry in anchor_entries:
        if entry == target.intent:
            continue
        name = entry.name.casefold() if os.name == "nt" else entry.name
        namespace = ".puellapartner.conversations" if os.name == "nt" else ".PuellaPartner.conversations"
        if name.startswith(namespace + "."):
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "unexpected control evidence")
    intent_present = target.intent in anchor_entries
    if intent_present:
        _read_intent(target)
    app_present = target.app in anchor_entries
    if app_present:
        if not target.app.is_dir() or target.app.is_symlink():
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "application root ambiguous")
        for entry in _list(target.app):
            if entry == target.conversations:
                continue
            try:
                accepted = unrelated(entry)
            except BaseException as exc:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "unrelated data unclassifiable") from exc
            if not accepted:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "unknown application artifact")
    c_present = app_present and target.conversations in _list(target.app)
    if c_present:
        if not target.conversations.is_dir() or target.conversations.is_symlink():
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "conversation directory ambiguous")
        contents = _list(target.conversations)
        for entry in contents:
            if entry != target.database:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "recovery/journal/migration or unknown evidence")
        p_present = target.database in contents
        if p_present and (not target.database.is_file() or target.database.is_symlink()):
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "database target ambiguous")
        if created_c:
            if p_present or not intent_present:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "bootstrap target changed")
            return Admission.CURRENT_BOOTSTRAP_CONTINUES
        if p_present:
            return Admission.EXISTING_STORE
        return Admission.RECOVERY_REQUIRED
    if intent_present:
        return Admission.RECOVERY_REQUIRED
    return Admission.NEW_STORE_ALLOWED


def _connect(target: _Target, *, fresh: bool) -> sqlite3.Connection:
    if fresh:
        # Exclusive physical creation closes the recheck-to-connect race.
        descriptor = os.open(target.database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
    # Existing C1A reads are opened read-only; no recovery/journal conversion or
    # accidental write can occur before later slices define their write gate.
    from urllib.parse import quote
    mode = "rw" if fresh else "ro"
    uri = "file:" + quote(target.database.as_posix(), safe="/:") + f"?mode={mode}"
    return sqlite3.connect(uri, uri=True, isolation_level=None, timeout=1.0)


def _history(connection: sqlite3.Connection, conversation_id: ConversationId,
             before_turn_seq: int) -> tuple[PersistedTurn, ...]:
    connection.execute("BEGIN")
    try:
        row = connection.execute("SELECT state, title, next_turn_seq FROM conversations WHERE conversation_id=?",
                                 (conversation_id.value,)).fetchone()
        if row is None or row[0] != "LIVE":
            connection.commit()
            return ()
        if not schema._valid_title(row[1]) or type(row[2]) is not int or row[2] < 1:
            raise schema.StoreVerificationError("untrustworthy history conversation")
        # The frozen context policy inspects at most 12 recent successful
        # candidates.  Select only their IDs/seq first, then fetch their bodies
        # within the same committed-store snapshot.
        candidates = connection.execute(
            "SELECT turn_id, turn_seq FROM turns WHERE conversation_id=? AND status='SUCCEEDED' "
            "AND turn_seq < ? ORDER BY turn_seq DESC LIMIT 12",
            (conversation_id.value, before_turn_seq),
        ).fetchall()
        values: list[PersistedTurn] = []
        for tid, seq in reversed(candidates):
            body = connection.execute(
                "SELECT turn_id, conversation_id, turn_seq, status, user_text, user_utf8_bytes, "
                "assistant_text, assistant_utf8_bytes, accepted_at_us, terminal_at_us, "
                "terminal_op_id, reason_code, context_policy_version, persona_sha256, context_sha256 "
                "FROM turns WHERE turn_id=?", (tid,)
            ).fetchone()
            if body is None:
                raise schema.StoreVerificationError("history candidate vanished")
            schema.validate_succeeded_turn(body, conversation_id.value, min(before_turn_seq, row[2]))
            actual_tid, cid, actual_seq, _, user, _, assistant, *_ = body
            if actual_tid != tid or actual_seq != seq:
                raise schema.StoreVerificationError("untrustworthy history row")
            values.append(PersistedTurn(Turn(TurnId(tid), ConversationId(cid), seq, TurnState.SUCCEEDED),
                                        user, assistant))
        connection.commit()
        return tuple(values)
    except BaseException:
        connection.rollback()
        raise


class _StorageThread(QThread):
    def __init__(self, owner: ConversationStore) -> None:
        super().__init__()
        self._owner = owner
        self.commands: Queue[tuple[ConversationId, int, Future[tuple[PersistedTurn, ...]]] | None] = Queue()

    def run(self) -> None:
        owner = self._owner
        connection: sqlite3.Connection | None = None
        exclusive: _ExclusiveOwner | None = None
        try:
            target = _resolve_target(owner._app_root or _production_app_root())
            exclusive = _ExclusiveOwner(target)
            exclusive.acquire()
            anchor_identity = _identity(target.anchor)
            state = _discover(target, owner._unrelated)
            stages = (state,)
            if state == Admission.NEW_STORE_ALLOWED:
                app_initial_identity = _identity(target.app) if target.app.exists() else None
                owner._hook("after_discovery")
                exclusive.check()
                if (_identity(target.anchor) != anchor_identity
                        or (None if not target.app.exists() else _identity(target.app)) != app_initial_identity):
                    raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "target changed before intent")
                attempt_id, store_id = uuid4().hex, uuid4().hex
                _publish_intent(target, attempt_id, store_id)
                owner._hook("after_evidence")
                if app_initial_identity is None:
                    target.app.mkdir()
                elif _identity(target.app) != app_initial_identity:
                    raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "application root changed")
                app_identity = _identity(target.app)
                # exist_ok=False is required even for an empty existing C.
                target.conversations.mkdir()
                c_identity = _identity(target.conversations)
                exclusive.check()
                if (_identity(target.anchor) != anchor_identity
                        or _identity(target.app) != app_identity
                        or _resolve_target(target.app) != target
                        or _discover(target, owner._unrelated, created_c=True) != Admission.CURRENT_BOOTSTRAP_CONTINUES
                        or _identity(target.conversations) != c_identity
                        or target.intent.read_bytes() != _intent_bytes(target, attempt_id, store_id)):
                    raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "bootstrap identity/evidence changed")
                owner._hook("before_sqlite")
                exclusive.check()
                if (_identity(target.anchor) != anchor_identity
                        or _identity(target.app) != app_identity
                        or _identity(target.conversations) != c_identity
                        or target.intent.read_bytes() != _intent_bytes(target, attempt_id, store_id)
                        or _discover(target, owner._unrelated, created_c=True) != Admission.CURRENT_BOOTSTRAP_CONTINUES):
                    raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "unexpected pre-SQLite artifact")
                stages += (Admission.CURRENT_BOOTSTRAP_CONTINUES,)
                connection = _connect(target, fresh=True)
                schema.configure(connection)
                schema.bootstrap(connection, store_id)
            elif state == Admission.EXISTING_STORE:
                intent = _read_intent(target)
                connection = _connect(target, fresh=False)
                store_id = str(intent["store_id"])
            else:
                raise _AdmissionFailure(state, "conversation evidence requires recovery")
            schema.verify(connection, store_id)
            if connection.execute("SELECT 1 FROM turns WHERE status='PENDING' LIMIT 1").fetchone():
                raise _AdmissionFailure(Admission.RECOVERY_REQUIRED, "startup PENDING recovery deferred")
            exclusive.check()
            with owner._lock:
                closing = owner._phase == StoragePhase.CLOSING
                if not closing:
                    owner._phase = StoragePhase.READY
            owner._start_future.set_result(StartResult(stages[-1], not closing, "verified v1", stages))
            while True:
                command = self.commands.get()
                if command is None:
                    break
                conversation_id, before_turn_seq, future = command
                if not future.set_running_or_notify_cancel():
                    continue
                try:
                    future.set_result(_history(connection, conversation_id, before_turn_seq))
                except BaseException as exc:
                    future.set_exception(exc)
                    with owner._lock:
                        if owner._phase != StoragePhase.CLOSING:
                            owner._phase = StoragePhase.FAILED
                    while True:
                        try:
                            queued = self.commands.get_nowait()
                        except Empty:
                            break
                        if queued is not None and queued[2].set_running_or_notify_cancel():
                            queued[2].set_exception(StorageClosedError("storage read failed"))
                    break
        except BaseException as exc:
            classification = exc.admission if isinstance(exc, _AdmissionFailure) else Admission.RECOVERY_BLOCKED
            with owner._lock:
                if owner._phase != StoragePhase.CLOSING:
                    owner._phase = StoragePhase.FAILED
            if not owner._start_future.done():
                owner._start_future.set_result(StartResult(classification, False, type(exc).__name__))
        finally:
            # A failed physical close retains the connection, this QThread and
            # the exclusive owner. A later close() explicitly re-drives the
            # settlement on this same thread.
            while True:
                try:
                    if connection is not None:
                        if connection.in_transaction:
                            connection.rollback()
                        connection.close()
                        connection = None
                    if exclusive is not None:
                        exclusive.release()
                        exclusive = None
                    with owner._lock:
                        owner._physical_error = None
                        owner._physical_closed = True
                    owner._settlement_attempt.set()
                    break
                except BaseException as exc:
                    with owner._lock:
                        owner._physical_error = exc
                    # Drain the original close sentinel and any queued reads
                    # before waiting for a new, explicit retry request.
                    while True:
                        try:
                            pending = self.commands.get_nowait()
                        except Empty:
                            break
                        if pending is not None and pending[2].set_running_or_notify_cancel():
                            pending[2].set_exception(StorageClosedError("storage settlement pending"))
                    owner._settlement_attempt.set()
                    while True:
                        retry = self.commands.get()
                        if retry is None:
                            break
                        if retry[2].set_running_or_notify_cancel():
                            retry[2].set_exception(StorageClosedError("storage settlement pending"))


class ConversationStore:
    """One-shot C1A owner. Futures deliver committed immutable values, never SQL handles."""

    def __init__(self, *, app_root: Path | None = None,
                 unrelated_app_data: Callable[[Path], bool] | None = None,
                 _test_hook: Callable[[str], None] | None = None) -> None:
        self._app_root = app_root
        self._unrelated = unrelated_app_data or (lambda path: False)
        self._hook = _test_hook or (lambda event: None)
        self._lock = Lock()
        self._phase = StoragePhase.NOT_STARTED
        self._thread: _StorageThread | None = None
        self._start_future: Future[StartResult] = Future()
        self._physical_error: BaseException | None = None
        self._physical_closed = False
        self._settlement_attempt = Event()
        self._close_serial = Lock()

    @property
    def phase(self) -> StoragePhase:
        with self._lock:
            return self._phase

    def start(self) -> Future[StartResult]:
        with self._lock:
            if self._phase != StoragePhase.NOT_STARTED:
                raise RuntimeError("storage already started or closed")
            self._phase = StoragePhase.STARTING
            self._thread = _StorageThread(self)
            with _active_store_lock:
                _active_stores.add(self)
            try:
                self._thread.start()
            except BaseException:
                with _active_store_lock:
                    _active_stores.discard(self)
                self._phase = StoragePhase.FAILED
                self._physical_closed = True
                self._settlement_attempt.set()
                self._start_future.set_result(StartResult(Admission.RECOVERY_BLOCKED, False, "thread start failed"))
        return self._start_future

    def read_context_history(self, conversation_id: ConversationId,
                             *, before_turn_seq: int) -> Future[tuple[PersistedTurn, ...]]:
        if not isinstance(conversation_id, ConversationId):
            raise TypeError("conversation_id must be ConversationId")
        if type(before_turn_seq) is not int or before_turn_seq < 1:
            raise ValueError("before_turn_seq must be positive")
        with self._lock:
            if self._phase != StoragePhase.READY or self._thread is None:
                raise StorageClosedError("storage is not ready for reads")
            future: Future[tuple[PersistedTurn, ...]] = Future()
            self._thread.commands.put((conversation_id, before_turn_seq, future))
            return future

    def close(self) -> None:
        if self._thread is not None and QThread.currentThread() == self._thread:
            raise RuntimeError("close must be called outside the storage thread")
        with self._close_serial:
            with self._lock:
                if self._phase == StoragePhase.CLOSED:
                    return
                if self._phase == StoragePhase.NOT_STARTED:
                    self._phase = StoragePhase.CLOSED
                    return
                self._phase = StoragePhase.CLOSING
                thread = self._thread
                if thread is not None and not self._physical_closed:
                    self._settlement_attempt.clear()
                    thread.commands.put(None)
            self._hook("closing_admitted")
            if thread is not None:
                self._settlement_attempt.wait()
                with self._lock:
                    error = self._physical_error
                if error is not None:
                    raise RuntimeError("storage physical close failed") from error
                if not thread.wait():
                    raise RuntimeError("storage thread did not retire")
            with self._lock:
                self._phase = StoragePhase.CLOSED
            with _active_store_lock:
                _active_stores.discard(self)
