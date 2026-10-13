"""Body-free, immutable original-Turn interruption evidence. File worker only."""
from hashlib import sha256
from ctypes import wintypes as w
import json
import os
from pathlib import Path
from uuid import uuid4

from app.services.emergency_disposition import STATE_QUOTA
from app.services.emergency_files import encode, _native_path, terminal_command, EmergencyQuotaExceeded


def identity(entry):
    initial = entry["initial"]
    return {n: initial[n] for n in ("expected_store_id", "character_id", "conversation_id", "turn_id")}


def evidence(entry):
    # Revision/order and terminal progression do not change original acceptance.
    return sha256(encode(dict(initial=entry["initial"], request=entry["request"]))).hexdigest()


def records(files):
    root = files.root / ".interruptions"
    if not Path(_native_path(root)).exists(): return {}
    files.privacy.check(root, directory=True)
    result, total = {}, 0
    for index, path in enumerate(Path(_native_path(root)).iterdir()):
        files.privacy.check(path)
        raw = path.read_bytes()
        total += len(raw)
        if index >= 8192 or total > STATE_QUOTA or len(raw) > 65536:
            raise EmergencyQuotaExceeded("interruption capacity exceeded")
        value = json.loads(raw)
        if (type(value) is not dict or set(value) != {"type", "version", "key", "evidence", "command"}
                or value["type"] != "puella-interruption" or type(value["version"]) is not int or value["version"] != 1
                or encode(value) != raw or type(value["evidence"]) is not str
                or len(value["evidence"]) != 64 or any(c not in "0123456789abcdef" for c in value["evidence"])):
            raise ValueError("invalid interruption evidence")
        command = terminal_command(value["command"])
        command.validate()
        target = {n: value["command"][n] for n in ("expected_store_id", "character_id", "conversation_id", "turn_id")}
        key = sha256(encode(target)).hexdigest()
        if (value["key"] != key or path.name != f"{key}.{sha256(raw).hexdigest()}.json"
                or command.terminal_state.value != "INTERRUPTED" or command.reason_code != "unclean_exit"
                or key in result):
            raise ValueError("conflicting interruption evidence")
        result[key] = value
    return result


def freeze(files, entry, *, existing, create):
    """Caller holds the common publication/disposition/prune mutex.

    Freeze before alias dispositions. A lost return can only recover this file;
    no retry, alias, revision or process may choose another ID/time.
    """
    key = sha256(encode(identity(entry))).hexdigest()
    proof = evidence(entry)
    prior = records(files).get(key)
    if prior is not None:
        if prior["evidence"] != proof or any(c != prior["command"] for c in existing):
            raise ValueError("original Turn interruption conflict")
        return prior["command"]
    if existing and any(c != existing[0] for c in existing):
        raise ValueError("original Turn interruption conflict")
    command = existing[0] if existing else create(entry)
    value = dict(type="puella-interruption", version=1, key=key, evidence=proof, command=command)
    raw = encode(value)
    root = files.root / ".interruptions"
    files.privacy.directory(root)
    if sum(p.stat().st_size for p in Path(_native_path(root)).iterdir()) + len(raw) > STATE_QUOTA - 65536:
        raise EmergencyQuotaExceeded("interruption reserved capacity exhausted")
    staging = root / (uuid4().hex + ".partial")
    published = False
    try:
        with open(_native_path(staging), "xb") as out:
            files.privacy.check(staging)
            if out.write(raw) != len(raw): raise OSError("short interruption write")
            out.flush(); os.fsync(out.fileno())
        files.hook("before_interruption_publish")
        final = root / f"{key}.{sha256(raw).hexdigest()}.json"
        files.privacy.k.MoveFileExW.argtypes = [w.LPCWSTR, w.LPCWSTR, w.DWORD]
        if not files.privacy.k.MoveFileExW(_native_path(staging), _native_path(final), 8):
            raise OSError("interruption publication failed")
        published = True
        files.hook("after_interruption_publish")
        if records(files).get(key) != value: raise OSError("interruption readback failed")
        return command
    finally:
        if not published and Path(_native_path(staging)).exists():
            files.privacy.check(staging)
            os.unlink(_native_path(staging))
