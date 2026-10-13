"""File operations of EmergencyFiles. No SQL, ticket, or execution ownership."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes as w
from hashlib import sha256
import json
import os
import re
from pathlib import Path
from time import time_ns
from uuid import uuid4

FINAL = frozenset({"RESTORED", "DB_ALREADY_SAVED", "ABANDONED"})
STATES = FINAL | {"RESTORE_PENDING", "DB_CONFIRMED", "ABANDON_AUTHORIZED", "NEEDS_REVIEW"}
RETENTION_US = 30 * 86400 * 1_000_000
STATE_QUOTA = 4 * 1024 * 1024
HEX32 = re.compile(r"[0-9a-f]{32}")
HEX64 = re.compile(r"[0-9a-f]{64}")


def validate_state(value):
    from app.services.emergency_files import NAME, terminal_command
    if (not HEX64.fullmatch(value["key"]) or not HEX64.fullmatch(value["entry_digest"])
            or type(value["source"]) is not str or not NAME.fullmatch(value["source"])
            or value["key"] != sha256((value["source"] + ":" + value["entry_digest"]).encode()).hexdigest()
            or (value["state"] in FINAL) != (value["resolved_at_us"] is not None)
            or value["authorized_session"] is not None and (type(value["authorized_session"]) is not str or not HEX32.fullmatch(value["authorized_session"]))):
        raise ValueError("invalid disposition binding")
    target = value["target"]
    if target is not None and (type(target) is not dict or set(target) != {"store", "character", "conversation"}
            or type(target["character"]) is not str or not target["character"]
            or type(target["store"]) is not str or not HEX32.fullmatch(target["store"])
            or type(target["conversation"]) is not str or not HEX32.fullmatch(target["conversation"])):
        raise ValueError("invalid disposition target")
    if value["interruption"] is not None:
        command = terminal_command(value["interruption"])
        command.validate()
        if (command.terminal_state.value != "INTERRUPTED" or command.reason_code != "unclean_exit"
                or target != dict(store=command.expected_store_id, character=command.character_id, conversation=command.conversation_id.value)):
            raise ValueError("invalid interruption consent")
    if value["state"] == "ABANDON_AUTHORIZED" and (value["interruption"] is None or value["authorized_session"] is None):
        raise ValueError("incomplete interruption consent")


def prune_plans(files):
    from app.services.emergency_files import NAME, _native_path, encode
    root = files.root / ".prune"
    if not Path(_native_path(root)).exists(): return {}
    files.privacy.check(root, directory=True)
    plans, total = {}, 0
    for index, path in enumerate(Path(_native_path(root)).iterdir()):
        files.privacy.check(path)
        raw = path.read_bytes()
        total += len(raw)
        names = json.loads(raw)
        session = path.stem
        if (index >= 2048 or total > STATE_QUOTA or len(raw) > 512*1024 or not HEX32.fullmatch(session)
                or path.suffix != ".json" or type(names) is not list or not names or len(names) > 2048
                or encode(names) != raw or len(set(names)) != len(names)
                or any(type(n) is not str or not NAME.fullmatch(n) or NAME.fullmatch(n)[1] != session for n in names)):
            raise ValueError("incomplete prune progress")
        plans[session] = names
    return plans


def publisher_identity(pid=None):
    pid = os.getpid() if pid is None else pid
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]; k.OpenProcess.restype = w.HANDLE
    k.GetProcessTimes.argtypes = [w.HANDLE, w.LPVOID, w.LPVOID, w.LPVOID, w.LPVOID]
    k.GetExitCodeProcess.argtypes = [w.HANDLE, w.LPVOID]
    k.CloseHandle.argtypes = [w.HANDLE]
    handle = k.OpenProcess(0x1000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87: return None
        raise OSError("publisher lifetime unavailable")
    try:
        values = [ctypes.c_ulonglong() for _ in range(4)]
        code = w.DWORD()
        if not k.GetProcessTimes(handle, *(ctypes.byref(v) for v in values)) or not k.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise OSError("publisher lifetime unavailable")
        return dict(pid=pid, created=values[0].value) if code.value == 259 else None
    finally:
        k.CloseHandle(handle)


@contextmanager
def file_mutex(files):
    """Cross-process, recursive on the same worker; never called from GUI."""
    name = "Global\\PuellaEmergency-" + sha256((files.privacy.sid + str(files.root).casefold()).encode()).hexdigest()
    k = files.privacy.k
    k.CreateMutexW.argtypes = [w.LPVOID, w.BOOL, w.LPCWSTR]
    k.CreateMutexW.restype = w.HANDLE
    k.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    k.ReleaseMutex.argtypes = [w.HANDLE]
    handle = k.CreateMutexW(None, False, name)
    if not handle:
        raise OSError("emergency mutex unavailable")
    acquired = False
    try:
        status = k.WaitForSingleObject(handle, 2000)
        if status not in (0, 128):
            raise OSError("emergency mutex busy")
        acquired = True
        yield
    finally:
        if acquired:
            k.ReleaseMutex(handle)
        k.CloseHandle(handle)


def entry_digest(entry):
    from app.services.emergency_files import encode
    return sha256(encode(entry)).hexdigest()


def state_key(path, entry):
    return sha256((path.name + ":" + entry_digest(entry)).encode()).hexdigest()


def state_records(files):
    from app.services.emergency_files import encode, _native_path, EmergencyQuotaExceeded
    root = files.root / ".state"
    if not Path(_native_path(root)).exists():
        return {}
    files.privacy.check(root, directory=True)
    result, total, chains = {}, 0, {}
    for index, path in enumerate(Path(_native_path(root)).iterdir()):
        files.privacy.check(path)
        raw = path.read_bytes()
        total += len(raw)
        if index >= 8192 or total > STATE_QUOTA or len(raw) > 65536:
            raise EmergencyQuotaExceeded("disposition capacity exceeded")
        value = json.loads(raw)
        expected = {"type", "version", "key", "generation", "source", "entry_digest", "target", "state", "resolved_at_us", "interruption", "authorized_session"}
        if (type(value) is not dict or set(value) != expected or value["type"] != "puella-disposition"
                or type(value["version"]) is not int or value["version"] != 1
                or type(value["generation"]) is not int or value["generation"] < 1
                or value["state"] not in STATES or encode(value) != raw
                or path.name != f"{value['key']}.{value['generation']:016d}.{sha256(raw).hexdigest()}.json"
                or type(value["key"]) is not str or len(value["key"]) != 64
                or type(value["entry_digest"]) is not str or len(value["entry_digest"]) != 64
                or value["resolved_at_us"] is not None and (type(value["resolved_at_us"]) is not int or value["resolved_at_us"] < 0)):
            raise ValueError("invalid disposition evidence")
        validate_state(value)
        chain = chains.setdefault(value["key"], {})
        if value["generation"] in chain and chain[value["generation"]] != value:
            raise ValueError("disposition generation conflict")
        chain[value["generation"]] = value
        prior = result.get(value["key"])
        if prior is None or prior["generation"] < value["generation"]:
            result[value["key"]] = value
        elif prior["generation"] == value["generation"] and prior != value:
            raise ValueError("disposition generation conflict")
    for chain in chains.values():
        ordered = [chain[g] for g in sorted(chain)]
        if sorted(chain) != list(range(1, len(chain)+1)):
            raise ValueError("disposition history incomplete")
        if any(any(state[k] != ordered[0][k] for k in ("source", "entry_digest", "target")) for state in ordered):
            raise ValueError("disposition binding drift")
        if any(state["state"] in FINAL for state in ordered[:-1]):
            raise ValueError("resolved disposition history changed")
    return result


def publish_disposition(files, path, entry, state, *, expected_generation, interruption=None, resolved_at_us=None, authorized_session=None):
    from app.services.emergency_files import encode, _native_path, EmergencyQuotaExceeded
    if state not in STATES:
        raise ValueError("invalid disposition state")
    key = state_key(path, entry)
    with file_mutex(files):
        original = files.read(path)
        if entry not in original["entries"]:
            raise ValueError("disposition source changed")
        records = state_records(files)
        prior = records.get(key)
        generation = 0 if prior is None else prior["generation"]
        if generation != expected_generation:
            if prior is not None and prior["state"] == state and prior["interruption"] == interruption:
                return prior  # readback after publication return loss
            raise ValueError("stale disposition")
        if prior is not None and prior["state"] in FINAL:
            if prior["state"] == state:
                return prior
            raise ValueError("resolved disposition is immutable")
        stamp = (resolved_at_us if resolved_at_us is not None else time_ns() // 1000) if state in FINAL else None
        value = dict(type="puella-disposition", version=1, key=key, generation=generation+1,
            source=path.name, entry_digest=entry_digest(entry), target=entry["target"], state=state,
            resolved_at_us=stamp, interruption=interruption, authorized_session=authorized_session)
        validate_state(value)
        raw = encode(value)
        root = files.root / ".state"
        files.privacy.directory(root)
        total = sum(p.stat().st_size for p in Path(_native_path(root)).iterdir())
        if total + len(raw) > STATE_QUOTA - 65536:
            raise EmergencyQuotaExceeded("disposition reserved capacity exhausted")
        staging = root / (uuid4().hex + ".partial")
        published = False
        try:
            with open(_native_path(staging), "xb") as out:
                files.privacy.check(staging)
                if out.write(raw) != len(raw): raise OSError("short disposition write")
                out.flush(); os.fsync(out.fileno())
            files.hook("before_disposition_publish")
            final = root / f"{key}.{generation+1:016d}.{sha256(raw).hexdigest()}.json"
            files.privacy.k.MoveFileExW.argtypes = [w.LPCWSTR, w.LPCWSTR, w.DWORD]
            if not files.privacy.k.MoveFileExW(_native_path(staging), _native_path(final), 8):
                raise OSError("disposition publication failed")
            published = True
            files.hook("after_disposition_publish")
            if state_records(files).get(key) != value:
                raise OSError("disposition readback failed")
            return value
        finally:
            if not published and Path(_native_path(staging)).exists():
                files.privacy.check(staging)
                os.unlink(_native_path(staging))  # exact private unpublished staging only


def prune(files, *, current_session, confirm, now_us=None):
    """Conservative complete-session pruning. Missing proof always retains data."""
    from app.services.emergency_files import _native_path, NAME, encode
    now = time_ns() // 1000 if now_us is None else now_us
    if type(now) is not int or not 0 <= now < 2**63:
        return ()
    removed = []
    with file_mutex(files):
        inventory = files.identity_context()
        if not inventory.observation.complete or inventory.observation.issues:
            return ()
        records = state_records(files)
        plans = prune_plans(files)
        sessions = {}
        for path, value in inventory.records:
            sessions.setdefault(value["session"], []).append((path, value))
        for session, sources in sessions.items():
            if session == current_session:
                continue
            # A live/unknown publisher may still own unpublished responsibility.
            # Legacy files lack lifetime evidence and are retained conservatively.
            if any(v.get("publisher") is None or publisher_identity(v["publisher"]["pid"]) == v["publisher"] for _, v in sources):
                continue
            entries = [(path, entry) for path, value in sources for entry in value["entries"]]
            if not entries:
                continue  # no independent disposition/age proof for empty sessions
            states = [records.get(state_key(path, entry)) for path, entry in entries]
            if any(s is None or s["state"] not in FINAL or s["resolved_at_us"] is None
                   or now < s["resolved_at_us"] or now - s["resolved_at_us"] < RETENTION_US for s in states):
                continue
            if not all(confirm(path, entry, state) for (path, entry), state in zip(entries, states)):
                continue
            files.hook("before_prune")
            # Re-read all evidence after the last callback, under the same mutex.
            latest = state_records(files)
            if any(latest.get(s["key"]) != s for s in states):
                continue
            current = files.identity_context()
            expected_inventory = tuple((p, v) for p, v in inventory.records if p.name not in removed)
            if not current.observation.complete or current.records != expected_inventory:
                continue
            for path, expected in sources:
                if files.read(path) != expected:
                    raise ValueError("prune source changed")
            # A durable body-free plan makes interruption resumable. Remaining
            # files continue to require final dispositions; no raw unlink list is trusted.
            plan_root = files.root / ".prune"
            files.privacy.directory(plan_root)
            plan = plan_root / (session + ".json")
            names = [path.name for path, _ in sources]
            raw = encode(names)
            if not Path(_native_path(plan)).exists():
                with open(_native_path(plan), "xb") as out:
                    files.privacy.check(plan); out.write(raw); out.flush(); os.fsync(out.fileno())
            elif Path(_native_path(plan)).read_bytes() != raw:
                # Resume a prior validated plan only for its remaining subset.
                old_names = plans.get(session, [])
                if not set(names) <= set(old_names): continue
            for path, _ in sources:
                remaining = {(p.name, json.dumps(v, sort_keys=True)) for p, v in inventory.records if p.name not in removed}
                current = files.identity_context()
                if (not current.observation.complete or {(p.name, json.dumps(v, sort_keys=True)) for p, v in current.records} != remaining
                        or any(state_records(files).get(s["key"]) != s for s in states)):
                    break
                if not NAME.fullmatch(path.name): raise ValueError("invalid prune target")
                files.privacy.check(path)
                os.unlink(_native_path(path))
                removed.append(path.name)
                files.hook("after_prune_file")
            if all(name in removed for name in names):
                files.privacy.check(plan)
                os.unlink(_native_path(plan))
    return tuple(removed)
