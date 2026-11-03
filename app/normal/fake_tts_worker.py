"""Fixed stdlib-only synthetic Irodori JSONL v4 peer; never imports a model.

CLI model identifiers and bounded fault scenarios are synthetic launch inputs.
No request field is added to Irodori's protocol for choosing a model.
"""
import hashlib
import json
import math
from pathlib import Path
import struct
import sys
import time
from uuid import uuid4
import wave

MAX_LINE = 65536
MODELS = {"synthetic-a": 440, "synthetic-b": 660}
FIELDS = {
    "preload": {"id", "type", "output_dir", "reference_audio", "character_session_mode"},
    "claim_character": {"id", "type", "runtime_generation", "character_session_id", "character_voice"},
    "prepare_voice": {"id", "type", "runtime_generation", "character_session_id", "reference"},
    "generate": {"id", "type", "text", "output_path", "settings", "runtime_generation",
                 "character_session_id", "no_ref", "prepared_voice_id", "reference", "reference_revision"},
    "shutdown": {"id", "type"},
}
TYPES = {"num_steps": int, "t_schedule_mode": str, "sway_coeff": (int, float),
         "cfg_guidance_mode": str, "cfg_scale_text": (int, float),
         "cfg_scale_speaker": (int, float), "duration_scale": (int, float),
         "seed": int, "num_candidates": int, "decode_mode": str,
         "ref_normalize_db": (int, float, type(None)), "ref_ensure_max": bool,
         "max_ref_seconds": (int, float)}
PREPROCESSING = {"ref_normalize_db": -16.0, "ref_ensure_max": True, "max_ref_seconds": 30.0}


def settings(value):
    if type(value) is not dict or set(value) - TYPES.keys():
        raise ValueError("invalid_settings")
    for name, item in value.items():
        kind = TYPES[name]
        if not isinstance(item, kind) or (isinstance(item, bool) and kind is not bool):
            raise ValueError("invalid_settings")
        if isinstance(item, (int, float)) and not isinstance(item, bool) and not math.isfinite(item):
            raise ValueError("invalid_settings")
    return value


def revision(reference, values=None):
    if type(reference) is not dict or set(reference) - {"files", "preprocessing"}:
        raise ValueError("invalid_reference")
    files = reference.get("files")
    if type(files) is not list or len(files) != 1 or type(files[0]) is not str:
        raise ValueError("invalid_reference")
    raw = reference.get("preprocessing", {})
    if type(raw) is not dict or set(raw) - PREPROCESSING.keys():
        raise ValueError("invalid_reference")
    values = values or {}
    if any(raw[k] != values[k] for k in raw.keys() & values.keys()):
        raise ValueError("invalid_reference")
    preprocessing = dict(PREPROCESSING)
    preprocessing.update({k: v for k, v in values.items() if k in PREPROCESSING})
    preprocessing.update(raw)
    if type(preprocessing["ref_ensure_max"]) is not bool:
        raise ValueError("invalid_reference")
    for key in ("ref_normalize_db", "max_ref_seconds"):
        value = preprocessing[key]
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError("invalid_reference")
            preprocessing[key] = float(value)
    if preprocessing["ref_normalize_db"] is not None:
        preprocessing["ref_normalize_db"] = preprocessing["ref_normalize_db"] or 0.0
        preprocessing["ref_ensure_max"] = False
    if preprocessing["max_ref_seconds"] is not None and preprocessing["max_ref_seconds"] <= 0:
        preprocessing["max_ref_seconds"] = None
    with Path(files[0]).open("rb") as source:
        content = source.read(1024 * 1024 + 1)
    if len(content) > 1024 * 1024:
        raise ValueError("invalid_reference")
    payload = dict(content_sha256=[hashlib.sha256(content).hexdigest()], kind="audio_file",
                   preparation_schema_revision=1, preprocessing=preprocessing)
    return hashlib.sha256(json.dumps(payload, ensure_ascii=True, allow_nan=False,
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def serve(model, fault):
    runtime, loaded, claim, handles = uuid4().hex, False, None, {}
    evicted = False
    def emit(reply):
        data = (json.dumps(reply, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        if fault == "split_utf8":
            for byte in data:
                sys.stdout.buffer.write(bytes([byte]))
                sys.stdout.buffer.flush()
        else:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
    while True:
        line = sys.stdin.buffer.readline(MAX_LINE + 1)
        if not line:
            return
        if len(line) > MAX_LINE or not line.endswith(b"\n"):
            return
        request_id, kind = None, None
        try:
            request = json.loads(line)
            if type(request) is not dict:
                raise ValueError("invalid_request")
            request_id, kind = request.get("id"), request.get("type")
            if type(request_id) is not str or not request_id.strip() or kind not in FIELDS:
                raise ValueError("invalid_request")
            if set(request) - FIELDS[kind]:
                raise ValueError("invalid_request")
            reply = dict(id=request_id, ok=True)
            if kind == "shutdown":
                if fault == "shutdown_failed":
                    emit(dict(id=request_id, ok=False, error=dict(
                        code="runtime_unavailable", message="synthetic close failure",
                        stage="shutdown", reason="close_failed")))
                else:
                    emit(reply)
                if fault == "late_shutdown_ack":
                    time.sleep(30)
                if fault == "shutdown_crash_after_ack":
                    raise SystemExit(9)
                return
            if kind == "preload":
                if (request.get("character_session_mode") != "explicit"
                        or type(request.get("output_dir")) is not str):
                    raise ValueError("invalid_request")
                if fault == "load_failed":
                    raise ValueError("model_load_failed")
                if fault == "slow_prepare":
                    time.sleep(30)
                reply.update(ready=True, already_loaded=loaded, protocol_version=4,
                             capabilities=["no_ref", "prepared_voice_handles", "character_sessions"],
                             runtime_generation=runtime, character_session_mode="explicit",
                             character_state="character_locked" if claim else "unclaimed")
                loaded = True
            elif kind == "claim_character":
                if not loaded or request.get("runtime_generation") != runtime:
                    raise ValueError("runtime_unavailable")
                identity = (request.get("character_session_id"), request.get("character_voice"))
                if type(identity[0]) is not str or not identity[0] or identity[1] != {"kind": "base"}:
                    raise ValueError("invalid_character_voice")
                if claim is not None and claim != identity:
                    raise ValueError("character_claim_conflict")
                reply.update(runtime_generation=runtime, character_session_id=identity[0],
                             character_state="character_locked", voice_kind="base",
                             already_claimed=claim is not None)
                claim = identity
            else:
                if (not loaded or claim is None or request.get("runtime_generation") != runtime
                        or request.get("character_session_id") != claim[0]):
                    raise ValueError("runtime_unavailable")
                if kind == "prepare_voice":
                    rev = revision(request["reference"])
                    hit = rev in handles
                    handle = handles.setdefault(rev, uuid4().hex)
                    reply.update(prepared_voice_id=handle, runtime_generation=runtime,
                                 reference_revision=rev, cache_hit=hit)
                elif kind == "generate":
                    text = request.get("text")
                    if type(text) is not str or not text.strip() or len(text.encode("utf-8")) > 32768:
                        raise ValueError("empty_text")
                    values = settings(request.get("settings", {}))
                    no_ref = request.get("no_ref", False)
                    handle, rev = request.get("prepared_voice_id"), None
                    cache_hit = False
                    if type(no_ref) is not bool:
                        raise ValueError("invalid_request")
                    if no_ref:
                        if any(k in request for k in ("prepared_voice_id", "reference", "reference_revision")):
                            raise ValueError("invalid_request")
                    else:
                        if fault in ("evict_prepared", "replace_resident") and not evicted:
                            if fault == "evict_prepared":
                                handles.clear()
                            else:
                                prepared_revision = revision(request["reference"], values)
                                handles[prepared_revision] = uuid4().hex
                            evicted = True
                        if "reference" not in request:
                            raise ValueError("stale_handle")
                        rev = revision(request["reference"], values)
                        if request.get("reference_revision") != rev:
                            raise ValueError("invalid_reference")
                        if handle in handles.values():
                            if handles.get(rev) != handle:
                                raise ValueError("invalid_reference")
                            cache_hit = True
                        else:
                            cache_hit = rev in handles
                            handle = handles.setdefault(rev, uuid4().hex)
                    if fault == "hang_generate":
                        time.sleep(30)
                    if fault == "crash_generate":
                        raise SystemExit(7)
                    if fault == "malformed":
                        sys.stdout.buffer.write(b"{invalid\n"); sys.stdout.buffer.flush(); continue
                    if fault == "oversized":
                        sys.stdout.buffer.write(b"x" * (MAX_LINE + 4096) + b"\n")
                        sys.stdout.buffer.flush(); continue
                    if fault == "stderr_flood":
                        for _ in range(256):
                            sys.stderr.buffer.write(b"x" * 4096)
                        sys.stderr.buffer.flush()
                    output = Path(request["output_path"])
                    frames, rate = 2400, 24000
                    pcm = b"".join(struct.pack("<h", int(600 * math.sin(
                        2 * math.pi * MODELS[model] * i / rate))) for i in range(frames))
                    with wave.open(str(output), "wb") as wav:
                        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                        wav.writeframes(pcm)
                    reply.update(output_path=str(output.resolve()),
                                 used_seed=values.get("seed", 1234), generation_seconds=0.001,
                                 prepared_voice_id=handle, runtime_generation=runtime,
                                 reference_revision=rev, cached=not no_ref, cache_hit=cache_hit)
                    if fault == "wrong_runtime":
                        reply["runtime_generation"] = "different-runtime"
                    if fault == "wrong_path":
                        reply["output_path"] = str(output.with_name("unrequested.wav"))
            emit(reply)
        except Exception:
            emit(dict(id=request_id, ok=False,
                      error=dict(code="synthetic_refused", message="synthetic request refused")))


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in MODELS:
        raise SystemExit(2)
    serve(sys.argv[1], sys.argv[2])
