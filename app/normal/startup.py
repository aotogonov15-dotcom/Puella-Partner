"""One explicitly selected recent target; never data, credentials or consent."""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from PySide6.QtCore import QLockFile, QStandardPaths
from app.services.store_exclusive import OwnershipError, canonical_database_path


@dataclass(frozen=True)
class RecentTarget:
    root: str
    store_id: str


class StartupStateError(ValueError):
    pass


def default_startup_path():
    directory = QStandardPaths.writableLocation(QStandardPaths.GenericConfigLocation)
    if not directory:
        raise StartupStateError("startup_location_unavailable")
    return Path(directory) / "PuellaPartner" / "startup.json"


class StartupPreferences:
    """Small, optional launcher state, outside every conversation namespace.

    Invalid or concurrently changed state is never silently replaced. A remembered
    path grants neither permission to open data nor permission to send requests.
    """
    def __init__(self, path):
        self.path = Path(path)
        self.recent = None
        self.warning = ""
        self._revision = None
        self.available = True
        try:
            canonical_database_path(self.path)
            canonical_database_path(Path(str(self.path) + ".lock"))
        except OwnershipError:
            # Optional settings must not prevent a valid, independently checked
            # conversation target from opening. Do not read/write this location.
            self.available = False
            self.warning = "startup_location_unavailable"
            return
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return
        except OSError:
            self.warning = "startup_unreadable"
            return
        self._revision = sha256(raw).hexdigest()
        try:
            if len(raw) > 16384:
                raise ValueError()
            def pairs(items):
                result = {}
                for key, value in items:
                    if key in result:
                        raise ValueError()
                    result[key] = value
                return result
            record = json.loads(raw, object_pairs_hook=pairs)
            if (type(record) is not dict or set(record) != {"schema", "recent"}
                    or record["schema"] != "puella-startup-v1"):
                raise ValueError()
            if record["recent"] is not None:
                value = record["recent"]
                if type(value) is not dict or set(value) != {"root", "store_id"}:
                    raise ValueError()
                self.recent = self._checked(value["root"], value["store_id"])
        except Exception:
            self.recent = None
            self.warning = "startup_invalid_preserved"

    @staticmethod
    def _checked(root, store_id):
        if (type(root) is not str or not root or len(root) > 4096
                or any(ord(char) < 32 for char in root) or not Path(root).is_absolute()
                or type(store_id) is not str or re.fullmatch("[0-9a-f]{32}", store_id) is None):
            raise StartupStateError("startup_invalid")
        return RecentTarget(root, store_id)

    def check_target(self, root):
        # The convenience file must never become a conversation directory,
        # or live inside one. Resolve existing aliases before any creation.
        if not self.available:
            return
        selected = canonical_database_path(Path(root))
        # Both fixed filenames are reserved: a directory at the lock path would
        # permanently prevent QLockFile acquisition even if startup.json is absent.
        for reserved in (self.path, Path(str(self.path) + ".lock")):
            startup = canonical_database_path(reserved)
            if (selected == startup or selected.is_relative_to(startup)
                    or startup.is_relative_to(selected)):
                raise StartupStateError("startup_target_related")

    def remember(self, target):
        self.check_target(target.root)
        self._write(self._checked(str(target.root), target.store_id))

    def forget(self):
        # Only the explicit launcher action may replace a damaged convenience file.
        self._write(None, replace_invalid=True)

    def _write(self, recent, *, replace_invalid=False):
        if not self.available:
            raise StartupStateError("startup_location_unavailable")
        if self.warning and not replace_invalid:
            raise StartupStateError("startup_invalid_preserved")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(self.path) + ".lock")
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            raise StartupStateError("startup_busy")
        temporary = self.path.with_name("." + os.urandom(12).hex() + ".startup.tmp")
        try:
            try:
                actual = sha256(self.path.read_bytes()).hexdigest()
            except FileNotFoundError:
                actual = None
            if actual != self._revision:
                raise StartupStateError("startup_changed")
            record = {"schema": "puella-startup-v1", "recent": None if recent is None else
                      {"root": recent.root, "store_id": recent.store_id}}
            raw = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            with temporary.open("xb") as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(self.path)
            if self.path.read_bytes() != raw:
                raise StartupStateError("startup_publication_unknown")
            self.recent, self.warning, self._revision = recent, "", sha256(raw).hexdigest()
        except OSError:
            raise StartupStateError("startup_save_unconfirmed") from None
        finally:
            try:
                temporary.unlink(missing_ok=True)
            finally:
                lock.unlock()


def remember_when_ready(controller, preferences):
    """Remember only a successfully opened store, after the DB owner validated it."""
    def ready():
        if controller.state == "starting":
            return
        controller.changed.disconnect(ready)
        if (controller.state != "idle" or controller.snapshot is None
                or not controller.snapshot.selected or controller.closing):
            return
        try:
            preferences.remember(controller.storage.target)
        except Exception:
            controller.notice = (controller.notice + "\n" if controller.notice else "") + (
                "次回起動用の保存先を記録できませんでした。会話データはそのまま使えます。"
                "次回は「別の保存先を開く」から選んでください。")
            controller.changed.emit()
    controller.changed.connect(ready)
    ready()
