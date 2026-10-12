"""Private, immutable emergency checkpoints. No Conversation write authority."""

from __future__ import annotations

import ctypes
from contextlib import closing
from ctypes import wintypes as w
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from time import monotonic
from uuid import uuid4

from app.services.conversation_store import _reject_reparse_components
from app.services.conversation_schema import verify

MAX_FILE = 8 * 1024 * 1024
MAX_TOTAL = 64 * 1024 * 1024
MAX_FILES = 2048
NAME = re.compile(r"([0-9a-f]{32})\.([0-9]{16})\.([0-9a-f]{64})\.json")


def _native_path(path):
    """Explicit long-path namespace for direct Win32 calls, including UNC."""
    value = str(path)
    if os.name != "nt":
        return value
    if value.startswith("\\\\?\\"):
        return value
    value = os.path.abspath(value)
    if value.startswith("\\\\"):
        return "\\\\?\\UNC\\" + value[2:]
    return "\\\\?\\" + value


def encode(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")


class WindowsPrivacy:
    """Create with a protected DACL; never repair an existing directory's ACL."""

    def __init__(self):
        if os.name != "nt":
            raise OSError("Windows privacy required")
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.a = ctypes.WinDLL("advapi32", use_last_error=True)
        self.k.GetCurrentProcess.restype = w.HANDLE
        self.k.LocalFree.argtypes = [w.HLOCAL]
        self.k.CloseHandle.argtypes = [w.HANDLE]
        self.a.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
        self.a.GetTokenInformation.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD)]
        self.a.ConvertSidToStringSidW.argtypes = [w.LPVOID, ctypes.POINTER(w.LPWSTR)]
        token = w.HANDLE()
        if not self.a.OpenProcessToken(self.k.GetCurrentProcess(), 8, ctypes.byref(token)):
            raise OSError("token unavailable")
        try:
            size = w.DWORD()
            self.a.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
            buf = ctypes.create_string_buffer(size.value)
            if not self.a.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)):
                raise OSError("token user unavailable")
            sid = ctypes.cast(buf, ctypes.POINTER(w.LPVOID))[0]
            text = w.LPWSTR()
            if not self.a.ConvertSidToStringSidW(sid, ctypes.byref(text)):
                raise OSError("user identity unavailable")
            try:
                self.sid = text.value
            finally:
                self.k.LocalFree(text)
        finally:
            self.k.CloseHandle(token)
        self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [w.LPCWSTR, w.DWORD,
            ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.DWORD)]
        self.a.GetNamedSecurityInfoW.argtypes = [w.LPWSTR, ctypes.c_int, w.DWORD, w.LPVOID,
            w.LPVOID, w.LPVOID, w.LPVOID, ctypes.POINTER(w.LPVOID)]
        self.a.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [w.LPVOID, w.DWORD,
            w.DWORD, ctypes.POINTER(w.LPWSTR), ctypes.POINTER(w.DWORD)]

    def check(self, path, *, directory=False):
        native = Path(_native_path(path))
        _reject_reparse_components(native)
        info = native.stat(follow_symlinks=False)
        if info.st_nlink != 1 or (directory != native.is_dir()):
            raise OSError("ambiguous private object")
        sd = w.LPVOID()
        if self.a.GetNamedSecurityInfoW(_native_path(path), 1, 4, None, None, None, None, ctypes.byref(sd)):
            raise OSError("ACL unreadable")
        value = w.LPWSTR()
        try:
            if not self.a.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, 4, ctypes.byref(value), None):
                raise OSError("ACL unavailable")
            text = value.value
            # Only current user and SYSTEM; no broad inherited/unknown ACEs.
            aces = re.findall(r"\(([^()]*)\)", text)
            flags = "OICI" if directory else "ID"
            expected = {f"A;{flags};FA;;;{self.sid}", f"A;{flags};FA;;;SY"}
            if (len(aces) != 2 or set(aces) != expected
                    or text.split("(", 1)[0] not in (("D:P",) if directory else ("D:", "D:AI"))):
                raise OSError("private ACL mismatch")
        finally:
            if value:
                self.k.LocalFree(value)
            self.k.LocalFree(sd)

    def directory(self, path):
        native = Path(_native_path(path))
        _reject_reparse_components(native)
        if not native.exists():
            class SA(ctypes.Structure):
                _fields_ = [("length", w.DWORD), ("descriptor", w.LPVOID), ("inherit", w.BOOL)]
            sd = w.LPVOID()
            sddl = f"D:P(A;OICI;FA;;;{self.sid})(A;OICI;FA;;;SY)"
            if not self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
                raise OSError("private descriptor unavailable")
            try:
                sa = SA(ctypes.sizeof(SA), sd, False)
                self.k.CreateDirectoryW.argtypes = [w.LPCWSTR, ctypes.POINTER(SA)]
                if not self.k.CreateDirectoryW(_native_path(path), ctypes.byref(sa)) and ctypes.get_last_error() != 183:
                    raise OSError("private directory creation failed")
            finally:
                self.k.LocalFree(sd)
        self.check(path, directory=True)


class EmergencyFiles:
    def __init__(self, root: Path, *, hook=None):
        self.root = Path(os.path.abspath(root))
        self.privacy = WindowsPrivacy()
        self.hook = hook or (lambda _event: None)

    def prepare(self):
        self.privacy.directory(self.root)

    def publish(self, session, revision, entries):
        if (not isinstance(session, str) or not re.fullmatch(r"[0-9a-f]{32}", session)
                or type(revision) is not int or not 1 <= revision < 10**16
                or type(entries) is not list or len(entries) > 256):
            raise ValueError("invalid checkpoint publication")
        for entry in entries:
            validate_entry(entry)
        self.prepare()
        payload = {"type": "puella-emergency", "version": 1, "session": session,
                   "revision": revision, "entries": entries}
        raw = encode(payload)
        digest = sha256(raw).hexdigest()
        final = self.root / f"{session}.{revision:016d}.{digest}.json"
        if Path(_native_path(final)).exists():
            if self.read(final) != payload:
                raise OSError("checkpoint conflict")
            return final
        total = count = 0
        with os.scandir(_native_path(self.root)) as listing:
            for item in listing:
                count += 1
                total += item.stat(follow_symlinks=False).st_size
                if count >= MAX_FILES or total + len(raw) > MAX_TOTAL:
                    raise OSError("checkpoint quota exhausted")
        if len(raw) > MAX_FILE:
            raise OSError("checkpoint too large")
        staging = self.root / f"{session}.{revision:016d}.{uuid4().hex}.partial"
        # Parent is private before any bytes exist. A stopped write stays partial.
        with open(_native_path(staging), "xb") as output:
            self.privacy.check(staging)
            self.hook("before_write")
            if output.write(raw) != len(raw):
                raise OSError("short checkpoint write")
            output.flush()
            os.fsync(output.fileno())
            self.hook("after_flush")
        self.privacy.check(self.root, directory=True)
        self.privacy.check(staging)
        k = self.privacy.k
        k.MoveFileExW.argtypes = [w.LPCWSTR, w.LPCWSTR, w.DWORD]
        # Same directory/volume, exclusive destination; never replace old data.
        if not k.MoveFileExW(_native_path(staging), _native_path(final), 8):
            raise OSError("checkpoint publication failed")
        self.hook("after_publish")
        if self.read(final) != payload:
            raise OSError("checkpoint readback failed")
        return final

    def read(self, path):
        if path.parent != self.root or not NAME.fullmatch(path.name):
            raise ValueError("checkpoint name invalid")
        self.privacy.check(self.root, directory=True)
        self.privacy.check(path)
        with open(_native_path(path), "rb") as source:
            raw = source.read(MAX_FILE + 1)
        if len(raw) > MAX_FILE:
            raise ValueError("checkpoint size invalid")
        value = json.loads(raw)
        match = NAME.fullmatch(path.name)
        if (encode(value) != raw or sha256(raw).hexdigest() != match[3]
                or type(value) is not dict or set(value) != {"type", "version", "session", "revision", "entries"}
                or value["type"] != "puella-emergency" or type(value["version"]) is not int or value["version"] != 1
                or value["session"] != match[1] or type(value["revision"]) is not int
                or value["revision"] != int(match[2]) or type(value["entries"]) is not list
                or len(value["entries"]) > 256):
            raise ValueError("checkpoint format invalid")
        for entry in value["entries"]:
            validate_entry(entry)
        return value

    def scan(self, current_session):
        self.prepare()
        latest, issues = {}, 0
        total = 0
        deadline = monotonic() + 5
        with os.scandir(_native_path(self.root)) as listing:
            for index, item in enumerate(listing):
                total += item.stat(follow_symlinks=False).st_size
                if index >= MAX_FILES or total > MAX_TOTAL or monotonic() > deadline:
                    issues += 1
                    break
                match = NAME.fullmatch(item.name)
                if not match:
                    issues += 1  # preserve unknown/partial/old artifacts, no auto deletion
                    continue
                if match[1] == current_session:
                    continue
                try:
                    path = self.root / item.name
                    value = self.read(path)
                    prior = latest.get(match[1])
                    if prior is None or value["revision"] > prior[1]["revision"]:
                        latest[match[1]] = (path, value)
                    elif value["revision"] == prior[1]["revision"] and value != prior[1]:
                        issues += 1
                except Exception:
                    issues += 1
        result, entries = [], 0
        for path, value in latest.values():
            if not value["entries"]:
                continue
            entries += len(value["entries"])
            if entries > 256:
                issues += 1
                break
            result.append((path, value))
        return tuple(result), issues


def validate_entry(entry):
    keys = {"key", "kind", "target", "request", "user", "assistant", "initial", "terminal", "state"}
    if (type(entry) is not dict or set(entry) != keys or type(entry["key"]) is not str
            or entry["kind"] not in ("editor", "input", "turn") or type(entry["user"]) is not str
            or (entry["assistant"] is not None and type(entry["assistant"]) is not str)
            or type(entry["request"]) is not dict
            or entry["state"] not in ("UNSENT", "ACCEPTED_WAIT", "SAVE_WAIT", "RETRY_WAIT", "FAILED", "UNKNOWN")):
        raise ValueError("invalid recovery entry")
    target = entry["target"]
    if target is not None and (type(target) is not dict or set(target) != {"store", "character", "conversation"}
            or any(type(target[n]) is not str or not target[n] for n in target)
            or not re.fullmatch(r"[0-9a-f]{32}", target["store"])
            or not re.fullmatch(r"[0-9a-f]{32}", target["conversation"])):
        raise ValueError("invalid recovery target")
    if entry["kind"] == "turn":
        initial = initial_command(entry["initial"])
        initial.validate()
        if (target != {"store": initial.expected_store_id, "character": initial.character_id,
                       "conversation": initial.conversation_id.value} or entry["user"] != initial.user_text):
            raise ValueError("initial recovery mismatch")
        if entry["terminal"] is not None:
            terminal = terminal_command(entry["terminal"])
            terminal.validate()
            if (terminal.expected_store_id != initial.expected_store_id or terminal.character_id != initial.character_id
                    or terminal.conversation_id != initial.conversation_id or terminal.turn_id != initial.turn_id
                    or terminal.assistant_text != entry["assistant"]):
                raise ValueError("terminal recovery mismatch")
        elif entry["assistant"] is not None:
            raise ValueError("unbound assistant recovery")
    elif entry["initial"] is not None or entry["terminal"] is not None or entry["assistant"] is not None:
        raise ValueError("draft claims Turn evidence")


def initial_command(value):
    from app.models.conversation import ConversationId, TurnId
    from app.models.conversation_initial import InitialTurnCommand
    data = dict(value)
    data["conversation_id"] = ConversationId(data["conversation_id"])
    data["turn_id"] = TurnId(data["turn_id"])
    return InitialTurnCommand(**data)


def terminal_command(value):
    from app.models.conversation import ConversationId, TurnId, TurnState
    from app.models.conversation_terminal import TerminalTurnCommand
    data = dict(value)
    data["conversation_id"] = ConversationId(data["conversation_id"])
    data["turn_id"] = TurnId(data["turn_id"])
    data["terminal_state"] = TurnState(data["terminal_state"])
    return TerminalTurnCommand(**data)


def reconcile(database, entry, *, batch_deadline=None):
    """Bounded read-only comparison, never UNKNOWN retry or runtime settlement."""
    validate_entry(entry)
    if entry["target"] is None:
        return "UNTARGETED"
    deadline = min(monotonic() + 2, batch_deadline) if batch_deadline is not None else monotonic() + 2
    if monotonic() >= deadline:
        return "UNAVAILABLE"
    try:
        _reject_reparse_components(database)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
            db.set_progress_handler(lambda: int(monotonic() > deadline), 1000)
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN")
            verify(db, entry["target"]["store"], read_only=True)
            parent = db.execute("SELECT character_id,state FROM conversations WHERE conversation_id=?",
                                (entry["target"]["conversation"],)).fetchone()
            if parent != (entry["target"]["character"], "LIVE"):
                return "TARGET_MISMATCH"
            if entry["kind"] != "turn":
                return "DRAFT"  # no Turn identity: equal body never proves an equal request
            initial = entry["initial"]
            row = db.execute("SELECT conversation_id,user_text,user_utf8_bytes,accepted_at_us,context_policy_version,persona_sha256,"
                "status,terminal_op_id,terminal_at_us,reason_code,assistant_text,assistant_utf8_bytes,context_sha256 "
                "FROM turns WHERE turn_id=?", (initial["turn_id"],)).fetchone()
            if row is None:
                return "ABSENT"  # absence at observation does not authorize a write
            if row[:6] != tuple(initial[n] for n in ("conversation_id", "user_text", "user_utf8_bytes",
                                                     "accepted_at_us", "context_policy_version", "persona_sha256")):
                return "CONFLICT"
            terminal = entry["terminal"]
            if row[6] == "PENDING":
                return "PENDING"
            if terminal is not None and row[6:] != tuple(terminal[n] for n in ("terminal_state", "terminal_op_id",
                    "terminal_at_us", "reason_code", "assistant_text", "assistant_utf8_bytes", "context_sha256")):
                return "CONFLICT"
            return "ALREADY_SAVED"
    except Exception:
        return "UNAVAILABLE"


def export_body(destination, text):
    """Explicit alternative destination, exclusive file: never overwrite user data."""
    path = Path(destination)
    _reject_reparse_components(Path(_native_path(path)))
    raw = text.encode("utf-8")
    with open(_native_path(path), "xb") as output:
        if output.write(raw) != len(raw):
            raise OSError("short export write")
        output.flush()
        os.fsync(output.fileno())
    with open(_native_path(path), "rb") as source:
        if source.read(len(raw) + 1) != raw:
            raise OSError("export readback failed")
