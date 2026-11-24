"""Private, immutable emergency checkpoints. No Conversation write authority."""

from __future__ import annotations

import ctypes
from contextlib import closing
from ctypes import wintypes as w
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from time import monotonic
from uuid import uuid4

from app.services.conversation_schema_v2 import verify_known as verify

MAX_FILE = 8 * 1024 * 1024
MAX_TOTAL = 64 * 1024 * 1024
MAX_FILES = 2048
NAME = re.compile(r"([0-9a-f]{32})\.([0-9]{16})\.([0-9a-f]{64})\.json")


def _reject_reparse_components(path):
    # Bootstrap privacy creation needs only stdlib/native primitives. Keep the
    # existing Store guard and its exception contract at the point of use.
    from app.services.conversation_store import _reject_reparse_components as reject
    return reject(path)


class EmergencyQuotaExceeded(OSError):
    """Typed capacity failure; never discard an existing record to fit."""


@dataclass(frozen=True)
class IdentityObservation:
    problems: frozenset
    complete: bool
    conflicts: int = 0

    @property
    def issues(self):
        return len(self.problems) + self.conflicts

    def merge(self, other):
        return IdentityObservation(self.problems | other.problems,
                                   self.complete and other.complete, max(self.conflicts, other.conflicts))


@dataclass(frozen=True)
class IdentityContext:
    records: tuple
    observation: IdentityObservation

    def __iter__(self):
        # Preserve the inventory's existing (records, issue count, complete) API.
        return iter((self.records, self.observation.issues, self.observation.complete))


class IdentityContextIncomplete(OSError):
    def __init__(self, observation):
        super().__init__("recovery identity observation incomplete")
        self.observation = observation


class IdentityCorrespondenceConflict(ValueError):
    def __init__(self, observation):
        super().__init__("conflicting recovery correspondence")
        self.observation = observation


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


def check_private_dacl(sid, text, *, directory):
    aces = re.findall(r"\(([^()]*)\)", text)
    flags = "OICI" if directory else "ID"
    expected = {f"A;{flags};FA;;;{sid}", f"A;{flags};FA;;;SY"}
    if (len(aces) != 2 or set(aces) != expected
            or text.split("(", 1)[0] not in (("D:P",) if directory else ("D:", "D:AI"))):
        raise OSError("private ACL mismatch")


class WindowsPrivacy:
    """Create with a protected DACL; never repair an existing directory's ACL."""

    def __init__(self, *, strict_release=False):
        self._strict_release = strict_release is True
        if os.name != "nt":
            raise OSError("Windows privacy required")
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.a = ctypes.WinDLL("advapi32", use_last_error=True)
        self.k.GetCurrentProcess.restype = w.HANDLE
        self.k.LocalFree.argtypes = [w.HLOCAL]
        if self._strict_release:
            self.k.LocalFree.restype = w.HLOCAL
        self.k.CloseHandle.argtypes = [w.HANDLE]
        self.a.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
        self.a.GetTokenInformation.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD)]
        self.a.ConvertSidToStringSidW.argtypes = [w.LPVOID, ctypes.POINTER(w.LPWSTR)]
        token = w.HANDLE()
        if not self._owned_native(self.a.OpenProcessToken, self.k.GetCurrentProcess(), 8, ctypes.byref(token)):
            if self._strict_release and token:
                self._close(token)
            raise OSError("token unavailable")
        try:
            size = w.DWORD()
            self._owned_native(self.a.GetTokenInformation, token, 1, None, 0, ctypes.byref(size))
            buf = ctypes.create_string_buffer(size.value)
            if not self._owned_native(self.a.GetTokenInformation, token, 1, buf, size, ctypes.byref(size)):
                raise OSError("token user unavailable")
            sid = ctypes.cast(buf, ctypes.POINTER(w.LPVOID))[0]
            text = w.LPWSTR()
            converted = self._owned_native(self.a.ConvertSidToStringSidW, sid, ctypes.byref(text))
            try:
                if not converted:
                    raise OSError("user identity unavailable")
                self.sid = text.value
            finally:
                if converted or self._strict_release:
                    self._free(text)
        finally:
            self._close(token)
        self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [w.LPCWSTR, w.DWORD,
            ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.DWORD)]
        self.a.GetNamedSecurityInfoW.argtypes = [w.LPWSTR, ctypes.c_int, w.DWORD, w.LPVOID,
            w.LPVOID, w.LPVOID, w.LPVOID, ctypes.POINTER(w.LPVOID)]
        self.a.GetSecurityInfo.argtypes = [w.HANDLE, ctypes.c_int, w.DWORD, w.LPVOID,
            w.LPVOID, w.LPVOID, w.LPVOID, ctypes.POINTER(w.LPVOID)]
        self.a.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [w.LPVOID, w.DWORD,
            w.DWORD, ctypes.POINTER(w.LPWSTR), ctypes.POINTER(w.DWORD)]

    def _owned_native(self, operation, *arguments):
        try:
            return operation(*arguments)
        except BaseException:
            if self._strict_release:
                from app.services.fresh_private_directory import _hold_unknown
                _hold_unknown()  # Caller retains input/output buffers and owner.
            raise

    def _free(self, pointer):
        if self._strict_release:
            from app.services.fresh_private_directory import _free
            return _free(self.k, pointer)
        return self.k.LocalFree(pointer)

    def _close(self, handle):
        if self._strict_release:
            from app.services.fresh_private_directory import _close
            return _close(self.k, handle)
        return self.k.CloseHandle(handle)

    def check(self, path, *, directory=False):
        # Preserve the Store admission guard for existing callers.
        _reject_reparse_components(Path(_native_path(path)))
        self._check_path_acl(path, directory=directory)

    def _check_path_acl(self, path, *, directory=False):
        """Observe a DACL after the caller checks the complete path for aliases."""
        native = Path(_native_path(path))
        info = native.stat(follow_symlinks=False)
        if info.st_nlink != 1 or (directory != native.is_dir()):
            raise OSError("ambiguous private object")
        sd = w.LPVOID()
        if self._owned_native(self.a.GetNamedSecurityInfoW, _native_path(path), 1, 4, None, None, None, None, ctypes.byref(sd)):
            if self._strict_release:
                self._free(sd)
            raise OSError("ACL unreadable")
        value = w.LPWSTR()
        try:
            if not self._owned_native(self.a.ConvertSecurityDescriptorToStringSecurityDescriptorW, sd, 1, 4, ctypes.byref(value), None):
                raise OSError("ACL unavailable")
            text = value.value
            self._check_dacl(text, directory=directory)
        finally:
            if value:
                self._free(value)
            self._free(sd)

    def _check_dacl(self, text, *, directory):
        # Only current user and SYSTEM; no broad inherited/unknown ACEs.
        check_private_dacl(self.sid, text, directory=directory)

    def fresh_directory(self, path):
        """Exclusive private creation; keep its path pinned through the block.

        Unlike directory(), this never adopts an existing object. No ACL repair.
        Native creation and handle custody are entered only by the caller.
        """
        from app.services.fresh_private_directory import fresh_directory
        return fresh_directory(self, path)

    def directory(self, path):
        if self._strict_release:
            raise OSError("exclusive private creation required")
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


class PublicationSuperseded(Exception):
    """An uncommitted staging file lost its observation authority."""


class EmergencyFiles:
    def __init__(self, root: Path, *, hook=None, publication=None):
        self.root = Path(os.path.abspath(root))
        self.privacy = WindowsPrivacy()
        self.hook = hook or (lambda _event: None)
        self.publication = publication or (lambda commit: commit())
        self.writer_version = 1

    def locked(self):
        from app.services.emergency_disposition import file_mutex
        self.prepare()
        return file_mutex(self)

    def prepare(self):
        self.privacy.directory(self.root)

    def publish(self, session, revision, entries):
        try:
            with self.locked():
                return self._publish_locked(session, revision, entries)
        except OSError as error:
            if isinstance(error, EmergencyQuotaExceeded):
                raise
            # A peer holding publication may have a visible partial. Preserve
            # that observed uncertainty even when mutex admission itself failed.
            context = self.identity_context()
            if not context.observation.complete or context.observation.issues:
                uncertainty = IdentityContextIncomplete(context.observation)
                import errno
                if error.errno == errno.ENOSPC or getattr(error, "winerror", None) in (39, 112):
                    from app.models.recovery import StartupFailure
                    uncertainty.failure = StartupFailure.CAPACITY
                raise uncertainty from None
            raise

    def _publish_locked(self, session, revision, entries):
        if (not isinstance(session, str) or not re.fullmatch(r"[0-9a-f]{32}", session)
                or type(revision) is not int or not 1 <= revision < 10**16
                or type(entries) is not list or len(entries) > 256):
            raise ValueError("invalid checkpoint publication")
        validate_entries(entries, checkpoint_session=session)
        self.prepare()
        self._check_correspondence(session, entries)
        payload = {"type": "puella-emergency", "version": 2 if self.writer_version == 2 or any("order" in e for e in entries) else 1, "session": session,
                   "revision": revision, "entries": entries}
        if payload["version"] == 2:
            from app.services.emergency_disposition import publisher_identity
            payload["publisher"] = publisher_identity()
        raw = encode(payload)
        digest = sha256(raw).hexdigest()
        final = self.root / f"{session}.{revision:016d}.{digest}.json"
        if Path(_native_path(final)).exists():
            return self._verify_readback(final, payload)
        total = count = 0
        with os.scandir(_native_path(self.root)) as listing:
            for item in listing:
                count += 1
                total += item.stat(follow_symlinks=False).st_size
                if count >= MAX_FILES or total + len(raw) > MAX_TOTAL:
                    raise EmergencyQuotaExceeded("checkpoint quota exhausted")
        if len(raw) > MAX_FILE:
            raise EmergencyQuotaExceeded("checkpoint too large")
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
        def commit():
            if not k.MoveFileExW(_native_path(staging), _native_path(final), 8):
                raise OSError("checkpoint publication failed")
        try:
            self.publication(commit)
        except PublicationSuperseded:
            # Only our exact, closed, never-published staging object is removed.
            # Verified checkpoints and interrupted/ambiguous writes are preserved.
            os.unlink(_native_path(staging))
            raise
        self.hook("after_publish")
        return self._verify_readback(final, payload)

    def _readback_failure(self, path):
        # A later inventory may read the object successfully. Preserve the
        # exact failed observation, together with any observed peer problems.
        observation = self.identity_context().observation.merge(
            IdentityObservation(frozenset({(str(path), "record")}), False))
        return IdentityContextIncomplete(observation)

    def _verify_readback(self, path, expected):
        try:
            if self.read(path) != expected:
                raise OSError("checkpoint readback mismatch")
        except (IdentityContextIncomplete, IdentityCorrespondenceConflict):
            raise
        except Exception:
            raise self._readback_failure(path) from None
        return path

    def read(self, path):
        try:
            value = self._read_payload(path)
        except (IdentityContextIncomplete, IdentityCorrespondenceConflict):
            raise
        except Exception:
            if path.parent != self.root or not NAME.fullmatch(path.name):
                raise  # invalid caller path is not checkpoint evidence
            raise self._readback_failure(path) from None
        # Individual schema was checked above; this common record-set check
        # also carries confirmed within-checkpoint correspondence conflicts.
        self._check_correspondence(value["session"], value["entries"])
        return value

    def _read_payload(self, path):
        """Structural/byte evidence only; correspondence requires the record set."""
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
        keys = {"type", "version", "session", "revision", "entries"}
        if (encode(value) != raw or sha256(raw).hexdigest() != match[3]
                or type(value) is not dict or set(value) != (keys | {"publisher"} if value.get("version") == 2 else keys)
                or value["type"] != "puella-emergency" or type(value["version"]) is not int or value["version"] not in (1, 2)
                or value["session"] != match[1] or type(value["revision"]) is not int
                or value["revision"] != int(match[2]) or type(value["entries"]) is not list
                or len(value["entries"]) > 256):
            raise ValueError("checkpoint format invalid")
        if value["version"] == 2:
            publisher = value["publisher"]
            if (type(publisher) is not dict or set(publisher) != {"pid", "created"}
                    or any(type(publisher[k]) is not int or publisher[k] < 1 for k in publisher)):
                raise ValueError("invalid publisher lifetime")
        for entry in value["entries"]:
            if value["version"] == 1 and "order" in entry:
                raise ValueError("v1 cannot claim order evidence")
            validate_entry(entry)
        return value

    def identity_context(self, *, deadline=None):
        """Bounded, read-only inventory. Never create/repair/delete source data."""
        records, problems, complete = [], set(), True
        total = 0
        deadline = min(monotonic() + 5, deadline) if deadline is not None else monotonic() + 5
        try:
            self.privacy.check(self.root, directory=True)
            with os.scandir(_native_path(self.root)) as listing:
                for index, item in enumerate(listing):
                    if index >= MAX_FILES or monotonic() > deadline:
                        problems.add((str(self.root), "inventory-limit"))
                        complete = False
                        break
                    path = self.root / item.name
                    if item.name in (".state", ".prune", ".interruptions"):
                        self.privacy.check(path, directory=True)
                        if item.name == ".state":
                            from app.services.emergency_disposition import state_records
                            state_records(self)
                        elif item.name == ".interruptions":
                            from app.services.emergency_interruption import records as interruption_records
                            interruption_records(self)
                        else:
                            from app.services.emergency_disposition import prune_plans
                            prune_plans(self)
                        continue
                    try:
                        total += item.stat(follow_symlinks=False).st_size
                        if total > MAX_TOTAL:
                            problems.add((str(self.root), "inventory-limit"))
                            complete = False
                            break
                        if not NAME.fullmatch(item.name):
                            problems.add((str(path), "record"))  # preserve partial/unknown artifacts
                            continue
                        records.append((path, self._read_payload(path)))
                    except Exception:
                        problems.add((str(path), "record"))
        except Exception:
            problems.add((str(self.root), "inventory-unavailable"))
            complete = False
        return IdentityContext(tuple(records), IdentityObservation(frozenset(problems), complete and not problems))

    def _check_correspondence(self, session, entries):
        if not any(e["kind"] == "turn" or e["state"] == "ACCEPTED_WAIT" for e in entries):
            return
        context = self.identity_context()
        records, _issues, complete = context
        groups = [(v["session"], v["entries"]) for _p, v in records]
        candidate = len(groups)
        groups.append((session, entries))
        bad = entry_conflicts(groups)
        if any(group == candidate for group, _entry in bad):
            raise IdentityCorrespondenceConflict(IdentityObservation(context.observation.problems,
                complete, len({group for group, _entry in bad})))
        if not complete:
            raise IdentityContextIncomplete(context.observation)

    def scan(self, current_session, *, on_observation=None):
        self.prepare()
        context = self.identity_context()
        records, _issues, complete = context
        problems, conflicts = set(context.observation.problems), 0
        bad = entry_conflicts([(v["session"], v["entries"]) for _p, v in records])
        latest = {}
        for group, (path, value) in enumerate(records):
            rejected = {index for g, index in bad if g == group}
            if rejected:
                conflicts += 1
                # A recovery projection of individually verified, unrelated
                # entries; the original immutable file is never rewritten.
                value = dict(value, entries=[e for i, e in enumerate(value["entries"]) if i not in rejected])
                if not value["entries"]:
                    continue  # quarantine is not an authoritative empty checkpoint
            if value["session"] == current_session:
                continue
            prior = latest.get(value["session"])
            if prior is None or value["revision"] > prior[1]["revision"]:
                latest[value["session"]] = (path, value)
            elif value["revision"] == prior[1]["revision"] and value != prior[1]:
                conflicts += 1
        result, entries = [], 0
        for path, value in latest.values():
            if not value["entries"]:
                continue
            entries += len(value["entries"])
            if entries > 256:
                problems.add((str(self.root), "recovery-entry-limit"))
                complete = False
                break
            result.append((path, value))
        from app.services.emergency_disposition import state_records, state_key
        dispositions = state_records(self)
        # An empty later checkpoint cannot hide a consent awaiting next-startup
        # interruption, including the original process's final empty capture.
        for path, value in records:
            pending = [e for e in value["entries"] if dispositions.get(state_key(path, e), {}).get("state") == "ABANDON_AUTHORIZED"]
            if pending and not any(p == path for p, _ in result):
                result.append((path, dict(value, entries=pending)))
        observation = IdentityObservation(frozenset(problems), complete, conflicts)
        if on_observation is not None:
            on_observation(observation)
        return tuple(result), observation.issues


def entry_conflicts(groups):
    """Pure correspondence check, scoped IDs and optional historical evidence.

    Return affected (group, entry) coordinates, including nullable aliases of
    disputed identities. This is evidence validation, never a persistence owner.
    """
    claims, payloads, bad = {}, {}, set()
    def claim(key, value, coordinate):
        claims.setdefault(key, {}).setdefault(encode(value), set()).add(coordinate)
    for group, (checkpoint_session, entries) in enumerate(groups):
        for index, entry in enumerate(entries):
            coordinate = (group, index)
            try:
                validate_entry(entry)
            except Exception:
                bad.add(coordinate)
                continue
            request, kind = entry["request"], entry["kind"]
            request_id = request.get("request_id")
            if request_id is not None:
                accepted = entry["initial"]["accepted_at_us"] if kind == "turn" else request["accepted_at_us"]
                payloads.setdefault((checkpoint_session, request_id), []).append(
                    (coordinate, kind, encode((entry["target"], entry["user"], accepted))))
            if kind == "input" and request_id is not None:
                claim(("input", checkpoint_session, request_id),
                      (request["submission"], request["revision"], entry["target"], entry["user"], accepted), coordinate)
            if kind != "turn":
                continue
            if entry.get("order") is not None:
                claim(("turn-order", entry["target"]["store"], request["turn"]),
                      {k:v for k,v in entry["order"].items() if k != "materialization"}, coordinate)
            session, ticket, turn = request["session"], request["ticket"], request["turn"]
            initial = entry["initial"]
            claim(("ticket", session, ticket), initial, coordinate)
            claim(("turn", entry["target"]["store"], turn), (session, ticket, initial), coordinate)
            if request_id is not None:
                claim(("request", session, request_id), (ticket, turn, initial), coordinate)
                claim(("ticket-request", session, ticket), request_id, coordinate)
            if entry["terminal"] is not None:
                claim(("terminal", entry["target"]["store"], turn), entry["terminal"], coordinate)
                claim(("terminal-op", entry["target"]["store"], entry["terminal"]["terminal_op_id"]),
                      entry["terminal"], coordinate)
    # v1 accepted input has no orchestration session or Turn. Its payload may
    # corroborate a Turn in the same checkpoint owner, never invent that Turn.
    for (session, request_id), values in payloads.items():
        if any(kind == "input" for _coordinate, kind, _value in values):
            for coordinate, _kind, value in values:
                claim(("input-payload", session, request_id), value.hex(), coordinate)
    links = {}
    for values in claims.values():
        coordinates = set().union(*values.values())
        if len(values) > 1:
            bad.update(coordinates)
        for coordinate in coordinates:
            links.setdefault(coordinate, []).append(coordinates)
    pending, visited = list(bad), set()
    while pending:
        for related in links.get(pending.pop(), ()):
            identity = id(related)
            if identity in visited:
                continue
            visited.add(identity)  # each identity relation is expanded once
            added = related - bad
            bad.update(added)
            pending.extend(added)
    return bad


def validate_entries(entries, *, checkpoint_session=None):
    if type(entries) is not list or len(entries) > 256:
        raise ValueError("invalid recovery entries")
    if entry_conflicts([(checkpoint_session, entries)]):
        raise ValueError("conflicting recovery correspondence")


def validate_entry(entry):
    keys = {"key", "kind", "target", "request", "user", "assistant", "initial", "terminal", "state"}
    if (type(entry) is not dict or set(entry) not in (keys, keys | {"order"}) or type(entry["key"]) is not str
            or type(entry["kind"]) is not str or type(entry["state"]) is not str
            or entry["kind"] not in ("editor", "input", "turn") or type(entry["user"]) is not str
            or (entry["assistant"] is not None and type(entry["assistant"]) is not str)
            or type(entry["request"]) is not dict
            or entry["state"] not in ("UNSENT", "ACCEPTED_WAIT", "SAVE_WAIT", "RETRY_WAIT", "FAILED", "UNKNOWN")):
        raise ValueError("invalid recovery entry")
    if "order" in entry:
        from app.services.recovery_sql import validate_order
        if entry["kind"] != "turn":
            raise ValueError("only a Turn has owner ordering evidence")
        validate_order(entry["order"])
    target = entry["target"]
    if target is not None and (type(target) is not dict or set(target) != {"store", "character", "conversation"}
            or any(type(target[n]) is not str or not target[n] for n in target)
            or not re.fullmatch(r"[0-9a-f]{32}", target["store"])
            or not re.fullmatch(r"[0-9a-f]{32}", target["conversation"])):
        raise ValueError("invalid recovery target")
    if target is not None:
        target["character"].encode("utf-8")
    request, kind, state = entry["request"], entry["kind"], entry["state"]
    def integer(name, minimum):
        return type(request.get(name)) is int and minimum <= request[name] <= 2**63 - 1
    def identity(name):
        return type(request.get(name)) is str and re.fullmatch(r"[0-9a-f]{32}", request[name])
    def request_id(optional=False):
        value = request.get("request_id")
        if value is None:
            return optional
        return type(value) is str and bool(value) and bool(value.encode("utf-8"))
    if kind == "editor":
        # v1 CLOSED-editor custody uses null for the frozen shutdown value.
        if (set(request) != {"revision"} or not (integer("revision", 0) or request.get("revision") is None)
                or entry["key"] != f"editor:{request['revision']}" or state != "UNSENT"):
            raise ValueError("invalid editor identity")
    elif kind == "input":
        accepted = state == "ACCEPTED_WAIT"
        expected = {"submission", "revision"} | ({"request_id", "accepted_at_us"} if accepted else set())
        if (state not in ("UNSENT", "ACCEPTED_WAIT") or set(request) != expected
                or not integer("submission", 1) or not integer("revision", 0)
                or entry["key"] != f"input:{request['submission']}"
                or accepted and (target is None or not request_id() or not integer("accepted_at_us", 0))):
            raise ValueError("invalid input identity")
    if entry["kind"] == "turn":
        if (set(request) != {"session", "ticket", "turn", "request_id"}
                or not all(identity(name) for name in ("session", "ticket", "turn"))
                or not request_id(optional=True) or entry["key"] != f"turn:{request['turn']}"
                or state not in ("SAVE_WAIT", "RETRY_WAIT", "FAILED", "UNKNOWN")):
            raise ValueError("invalid Turn request identity")
        initial = initial_command(entry["initial"])
        initial.validate()
        if (target != {"store": initial.expected_store_id, "character": initial.character_id,
                       "conversation": initial.conversation_id.value} or entry["user"] != initial.user_text
                or request["turn"] != initial.turn_id.value):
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
    _command_fields(value, InitialTurnCommand)
    data = dict(value)
    data["conversation_id"] = ConversationId(data["conversation_id"])
    data["turn_id"] = TurnId(data["turn_id"])
    from app.models.conversation_initial_v2 import InitialTurnCommandV2
    command_type = InitialTurnCommandV2 if data.get("context_policy_version") == "recent-pairs-v2" else InitialTurnCommand
    return command_type(**data)


def terminal_command(value):
    from app.models.conversation import ConversationId, TurnId, TurnState
    from app.models.conversation_terminal import TerminalTurnCommand
    _command_fields(value, TerminalTurnCommand)
    data = dict(value)
    data["conversation_id"] = ConversationId(data["conversation_id"])
    data["turn_id"] = TurnId(data["turn_id"])
    data["terminal_state"] = TurnState(data["terminal_state"])
    return TerminalTurnCommand(**data)


def _command_fields(value, command_type):
    from dataclasses import fields
    if type(value) is not dict or set(value) != {f.name for f in fields(command_type) if f.name != "kind"}:
        raise ValueError("invalid recovery command fields")


def _database_identity_context(database, deadline):
    # Same fixed sibling namespace as ConversationStore.emergency_location.
    # JSON cannot choose either the DB or its peer evidence directory.
    root = Path(database).parent.parent.parent / "PuellaPartnerEmergency"
    try:
        os.stat(_native_path(root), follow_symlinks=False)
    except FileNotFoundError:
        return IdentityContext((), IdentityObservation(frozenset(), True))
    except OSError:
        return IdentityContext((), IdentityObservation(
            frozenset({(str(root), "inventory-unavailable")}), False))
    return EmergencyFiles(root).identity_context(deadline=deadline)


def reconcile_groups(database, groups, *, files=None, batch_deadline=None, on_conflicts=None, on_observation=None):
    """Check correspondence before/after read-only DB comparison, per entry."""
    return _compare_groups(database, groups, files=files, batch_deadline=batch_deadline,
                           on_conflicts=on_conflicts, on_observation=on_observation)


def _compare_groups(database, groups, *, files=None, batch_deadline=None,
                    on_conflicts=None, on_observation=None, conflict_code="UNAVAILABLE"):
    deadline = batch_deadline if batch_deadline is not None else monotonic() + 5
    def observe():
        if files is None:
            context = _database_identity_context(database, deadline)
        else:
            context = files.identity_context(deadline=deadline)
        peers = [(v["session"], v["entries"]) for _p, v in context.records]
        bad = entry_conflicts(groups + peers)
        observation = IdentityObservation(context.observation.problems, context.observation.complete,
                                          len({g for g, _i in bad}))
        return bad, observation
    bad, observation = observe()
    results = [conflict_code if (g, i) in bad else "UNAVAILABLE" if not observation.complete else
               _reconcile_validated(database, entry, batch_deadline=deadline)
               for g, (_session, entries) in enumerate(groups) for i, entry in enumerate(entries)]
    later_bad, later = observe()  # incorporate publication arriving during SQL reads
    bad |= later_bad
    observation = observation.merge(later)  # never lose an issue that disappeared during SQL
    if on_conflicts is not None:
        on_conflicts(observation.conflicts)
    if on_observation is not None:
        on_observation(observation)
    return tuple(conflict_code if (g, i) in bad else "UNAVAILABLE" if not observation.complete else result
                 for (g, i), result in zip(
                     ((g, i) for g, (_s, entries) in enumerate(groups) for i in range(len(entries))), results))


def reconcile(database, entry, *, batch_deadline=None, on_observation=None):
    """Bounded read-only single-entry comparison with existing peer evidence."""
    validate_entry(entry)
    try:
        return _compare_groups(database, [(None, [entry])], batch_deadline=batch_deadline,
                               on_observation=on_observation, conflict_code="CONFLICT")[0]
    except Exception:
        return "UNAVAILABLE"


def _reconcile_validated(database, entry, *, batch_deadline=None):
    """No write/retry authority; called only after correspondence validation."""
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


@dataclass(frozen=True)
class DraftExportReceipt:
    """Exact exclusive file, flush/close and UTF-8 readback; never DB evidence."""
    destination: str = field(repr=False)
    identity: tuple[int, int]
    size: int
    digest: str = field(repr=False)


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
        written = os.fstat(output.fileno())
    _reject_reparse_components(Path(_native_path(path)))
    with open(_native_path(path), "rb") as source:
        read = os.fstat(source.fileno())
        if (written.st_dev, written.st_ino) != (read.st_dev, read.st_ino):
            raise OSError("export identity changed")
        if source.read(len(raw) + 1) != raw:
            raise OSError("export readback failed")
    return DraftExportReceipt(str(path.absolute()), (read.st_dev, read.st_ino), len(raw), sha256(raw).hexdigest())
