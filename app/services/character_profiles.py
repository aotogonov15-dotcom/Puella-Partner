"""明示保存専用のCharacter JSON。ConversationStore/Settingsへの権限を持たない。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from enum import Enum
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import tempfile

from PySide6.QtCore import QLockFile, QStandardPaths

from app.models.character_profile import CharacterProfile
from app.models.chat_context_v2 import MAX_PERSONA_UTF8_BYTES
from app.services.character_profile_loader import CharacterProfileLoader


MAX_PROFILE_FILE_BYTES = 8 * 1024 * 1024


class ProfileCapacityError(ValueError):
    """A file cannot be kept inside the bounded private profile namespace."""


def encode_profile(data: dict) -> bytes:
    raw = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    if len(raw) > MAX_PROFILE_FILE_BYTES:
        raise ProfileCapacityError("Character JSON exceeds 8 MiB")
    return raw


def user_character_root() -> Path:
    root = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)
    path = Path(root)
    if (not root or os.name != "nt" or path.name.casefold() != "local"
            or path.parent.name.casefold() != "appdata"):
        raise ValueError("Character保存先のWindows local app-dataを確認できません。")
    return path / "PuellaPartner" / "characters"


def _safe_path(path: Path) -> None:
    # Do not traverse junctions/symlinks into another user's data or assets.
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError("Character保存先にリンクがあります。")
        if part.exists() and getattr(part.stat(), "st_file_attributes", 0) & 0x400:
            raise ValueError("Character保存先にreparse pointがあります。")


def _decode(raw: bytes) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result
    def invalid_constant(_value):
        raise ValueError("non-finite JSON constant")
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=invalid_constant)
    if type(value) is not dict:
        raise ValueError("invalid profile root")
    return value


def profile_filename(character_id: str) -> str:
    return sha256(character_id.encode("utf-8")).hexdigest() + ".json"


def profile_usage_error(profile: CharacterProfile) -> str | None:
    try:
        size = len(profile.build_instructions().encode("utf-8"))
    except UnicodeError:
        return "Character設定にUTF-8で表現できない文字があります。設定を編集してください。"
    if size > MAX_PERSONA_UTF8_BYTES:
        return (f"Character設定は {size:,} UTF-8 bytes です。会話への投入上限 {MAX_PERSONA_UTF8_BYTES:,} bytes を超えるため利用できません。"
                "原文は保存されています。設定を編集してください。自動で要約・切り詰めは行いません。")
    return None


@dataclass(frozen=True)
class ProfileSnapshot:
    profile: CharacterProfile
    data: dict
    revision: str | None  # None means no user override exists.


class SaveState(Enum):
    CONFIRMED = "confirmed"
    FAILED = "failed"
    CONFLICT = "conflict"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ProfileSaveResult:
    state: SaveState
    snapshot: ProfileSnapshot | None = None


class CharacterProfiles:
    """Synchronous file operations; the GUI runs mutations on a retained thread.

    Any invalid user namespace fails closed, including an unidentifiable corrupt
    file. It never silently falls back to a bundled persona.
    """

    def __init__(self, root: Path, bundled, errors=(), *, bundled_directory: Path | None = None):
        self.root = Path(root).absolute()
        self._bundled = {}
        originals = {}
        if bundled_directory is not None:
            for path in bundled_directory.glob("*.json"):
                candidate = CharacterProfileLoader._read_json(path)
                if isinstance(candidate.get("character_id"), str):
                    originals[candidate["character_id"]] = candidate
        for profile in bundled:
            data = profile.to_persistent_dict()
            data = originals.get(profile.character_id, data)
            self._bundled[profile.character_id] = ProfileSnapshot(profile, deepcopy(data), None)
        self.errors = tuple(errors)
        self.available = False
        self.entries = {}
        self.reload()

    def _read_users(self):
        _safe_path(self.root)
        entries = {}
        try:
            mode = self.root.stat().st_mode
        except FileNotFoundError:
            return entries
        if not stat.S_ISDIR(mode):
            raise ValueError("invalid Character directory")
        # Path.glob can suppress scandir PermissionError and yield an empty
        # namespace. Only a proven missing directory permits bundled fallback.
        with os.scandir(self.root) as scan:
            paths = [self.root / item.name for item in scan
                     if item.name.casefold().endswith(".json")]
        for path in paths:
            _safe_path(path)
            with path.open("rb") as file:
                raw = file.read(MAX_PROFILE_FILE_BYTES + 1)
            if len(raw) > MAX_PROFILE_FILE_BYTES:
                raise ProfileCapacityError("Character JSON exceeds 8 MiB")
            data = _decode(raw)
            profile = CharacterProfileLoader.from_data(data, path)
            if path.name != profile_filename(profile.character_id) or profile.character_id in entries:
                raise ValueError("ambiguous Character identity")
            # Validate UTF-8 before allowing this profile into the UI/provider.
            profile.build_instructions().encode("utf-8")
            entries[profile.character_id] = ProfileSnapshot(profile, data, sha256(raw).hexdigest())
        return entries

    def reload(self):
        try:
            users = self._read_users()
            if self.errors:
                raise ValueError("invalid bundled namespace")
        except Exception:
            self.entries = {}
            self.available = False
            return
        self.entries = dict(self._bundled, **users)
        self.available = True

    @property
    def profiles(self):
        return tuple(entry.profile for entry in self.entries.values())

    @property
    def diagnostics(self):
        return self.errors + (() if self.available else (
            "Character設定を確認できません。同梱設定へ切り替えず停止しています。設定ファイルを確認して再起動してください。",))

    def new_snapshot(self, character_id):
        if not self.available or character_id in self.entries:
            raise ValueError("Character namespace unavailable")
        data = dict(character_id=character_id, display_name="", first_person="わたし",
                    personality=[], speaking_style=[], relationship="", response_rules=[])
        # A draft has no valid name yet; it cannot enter the catalogue.
        return ProfileSnapshot(CharacterProfile(character_id, "", "わたし", [], [], "", []), data, None)

    def _publish(self, path, raw):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.root, prefix=".profile-", suffix=".tmp", delete=False) as file:
                temporary = Path(file.name)
                file.write(raw)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()  # only this operation's own temporary file

    def save(self, original: ProfileSnapshot, data: dict) -> ProfileSaveResult:
        """Lock + compare exact loaded revision + atomic replace + readback.

        Exceptions once publication may have begun remain UNKNOWN. No implicit
        retry is performed, even when a later read might find the intended file.
        """
        publishing = False
        lock = None
        try:
            if not self.available or data.get("character_id") != original.profile.character_id:
                return ProfileSaveResult(SaveState.FAILED)
            frozen = deepcopy(data)
            profile = CharacterProfileLoader.from_data(frozen, self.root)
            raw = encode_profile(frozen)
            _safe_path(self.root)
            self.root.mkdir(parents=True, exist_ok=True)
            _safe_path(self.root)
            lock = QLockFile(str(self.root / ".profiles.lock"))
            lock.setStaleLockTime(0)
            if not lock.tryLock(0):
                return ProfileSaveResult(SaveState.CONFLICT)
            users = self._read_users()
            current = users.get(profile.character_id)
            if (current.revision if current is not None else None) != original.revision:
                return ProfileSaveResult(SaveState.CONFLICT)
            path = self.root / profile_filename(profile.character_id)
            publishing = True
            self._publish(path, raw)
            if path.read_bytes() != raw:
                return ProfileSaveResult(SaveState.UNKNOWN)
            return ProfileSaveResult(SaveState.CONFIRMED,
                ProfileSnapshot(profile, frozen, sha256(raw).hexdigest()))
        except Exception:
            return ProfileSaveResult(SaveState.UNKNOWN if publishing else SaveState.FAILED)
        finally:
            if lock is not None and lock.isLocked():
                lock.unlock()

    def inspect(self, character_id: str) -> ProfileSnapshot | None:
        """Read-only UNKNOWN reconciliation; never write or replay a save."""
        return self._read_users().get(character_id)

    def install(self, snapshot: ProfileSnapshot):
        self.entries[snapshot.profile.character_id] = snapshot
