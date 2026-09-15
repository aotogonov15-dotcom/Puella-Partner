"""Small JSON Lines worker used by TtsService contract tests."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import time


sys.stdin.reconfigure(encoding="utf-8", errors="strict")
sys.stdout.reconfigure(encoding="utf-8", errors="strict")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def write_response(response: object) -> None:
    serialized = json.dumps(response, ensure_ascii=False) + "\n"
    midpoint = max(1, len(serialized) // 2)
    sys.stdout.write(serialized[:midpoint])
    sys.stdout.flush()
    time.sleep(0.01)
    sys.stdout.write(serialized[midpoint:])
    sys.stdout.flush()


hang_after_shutdown_ack = False
runtime_loaded = False
prepared_protocol = False
runtime_generation = "1" * 32
prepared_by_revision: dict[str, str] = {}
revision_by_handle: dict[str, str] = {}


def reference_revision(reference: object) -> str:
    if not isinstance(reference, dict):
        raise ValueError("missing reference")
    files = reference.get("files")
    if not isinstance(files, list) or len(files) != 1:
        raise ValueError("invalid reference")
    path = Path(files[0])
    data = path.read_bytes()
    preprocessing = json.dumps(
        reference.get("preprocessing", {}),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(data + b"\0" + preprocessing).hexdigest()


def acquire_reference(reference: object) -> tuple[str, str, bool]:
    revision = reference_revision(reference)
    existing = prepared_by_revision.get(revision)
    if existing is not None:
        return existing, revision, True
    handle = f"{len(prepared_by_revision) + 10:032x}"
    prepared_by_revision[revision] = handle
    revision_by_handle[handle] = revision
    return handle, revision, False


for raw_line in sys.stdin:
    if not raw_line.strip():
        continue
    print(f"REQUEST:{raw_line.rstrip()}", file=sys.stderr, flush=True)
    request = json.loads(raw_line)
    request_id = request.get("id")

    if request.get("type") == "shutdown":
        write_response({"id": request_id, "ok": True})
        if hang_after_shutdown_ack:
            time.sleep(5)
        break

    if request.get("type") == "preload":
        reference_value = request.get("reference_audio")
        reference_name = (
            Path(reference_value).name
            if isinstance(reference_value, str)
            else Path(request["output_dir"]).name
        )
        if reference_name == "__preload_error__.wav":
            write_response(
                {
                    "id": request_id,
                    "ok": False,
                    "error": {"code": "model_load_failed", "message": "fake preload failure"},
                }
            )
            continue
        if reference_name == "__preload_unknown__.wav":
            write_response(
                {
                    "id": request_id,
                    "ok": False,
                    "error": {"code": "unknown_request", "message": "fake old worker"},
                }
            )
            continue
        if reference_name == "__preload_timeout__.wav":
            time.sleep(5)
        if reference_name == "__preload_slow__.wav":
            time.sleep(0.15)
        if reference_name == "__preload_crash__.wav":
            raise SystemExit(7)

        already_loaded = runtime_loaded
        runtime_loaded = True
        response = {
            "id": request_id,
            "ok": True,
            "ready": True,
            "already_loaded": already_loaded,
        }
        if isinstance(request_id, str) and request_id.startswith("v3-"):
            prepared_protocol = True
            response.update(
                {
                    "protocol_version": 3,
                    "capabilities": ["no_ref", "prepared_voice_handles"],
                    "runtime_generation": runtime_generation,
                    "future_metadata": {"additive": True},
                }
            )
        malformed_preload_fields = {
            "v3-bad-protocol-version": ("protocol_version", "3"),
            "v3-bad-capabilities-type": ("capabilities", "prepared_voice_handles"),
            "v3-bad-capabilities-member": (
                "capabilities",
                ["prepared_voice_handles", 3],
            ),
            "v3-bad-runtime-generation": ("runtime_generation", 3),
        }
        malformed_preload = malformed_preload_fields.get(request_id)
        if malformed_preload is not None:
            response[malformed_preload[0]] = malformed_preload[1]
        write_response(response)
        if reference_name == "__exit_after_preload__.wav":
            time.sleep(0.05)
            raise SystemExit(7)
        continue

    if request.get("type") == "prepare_voice":
        reference = request.get("reference")
        files = reference.get("files") if isinstance(reference, dict) else None
        reference_name = (
            Path(files[0]).name
            if isinstance(files, list) and len(files) == 1
            else ""
        )
        if reference_name == "__prepare_error__.wav":
            write_response(
                {
                    "id": request_id,
                    "ok": False,
                    "error": {"code": "prepare_failed", "message": "fake prepare failure"},
                }
            )
            continue
        if request_id == "prepare-runtime-unavailable":
            write_response(
                {
                    "id": request_id,
                    "ok": False,
                    "error": {
                        "code": "runtime_unavailable",
                        "message": "fake runtime generation mismatch",
                        "stage": "runtime",
                        "reason": "runtime_generation_mismatch",
                    },
                }
            )
            continue
        try:
            handle, revision, cache_hit = acquire_reference(reference)
        except (OSError, ValueError):
            write_response(
                {
                    "id": request_id,
                    "ok": False,
                    "error": {"code": "invalid_reference", "message": "fake invalid reference"},
                }
            )
            continue
        response = {
            "id": request_id,
            "ok": True,
            "prepared_voice_id": handle,
            "runtime_generation": runtime_generation,
            "reference_revision": revision,
            "cache_hit": cache_hit,
        }
        malformed_prepare_fields = {
            "prepare-bad-id": ("prepared_voice_id", 3),
            "prepare-bad-runtime": ("runtime_generation", 3),
            "prepare-bad-revision": ("reference_revision", 3),
            "prepare-bad-cache-hit": ("cache_hit", "yes"),
        }
        malformed_prepare = malformed_prepare_fields.get(request_id)
        if malformed_prepare is not None:
            response[malformed_prepare[0]] = malformed_prepare[1]
        write_response(response)
        continue

    text = request.get("text")
    if text in {
        "__slow_error__",
        "__slow_crash__",
        "__slow_malformed__",
        "__slow_id_mismatch__",
    }:
        time.sleep(0.15)
    if text == "__error__":
        write_response(
            {
                "id": request_id,
                "ok": False,
                "error": {"code": "generation_failed", "message": "fake failure"},
            }
        )
        continue
    if text == "__stale_handle__":
        write_response(
            {
                "id": request_id,
                "ok": False,
                "error": {"code": "stale_handle", "message": "fake stale handle"},
            }
        )
        continue
    if text == "__runtime_unavailable__":
        write_response(
            {
                "id": request_id,
                "ok": False,
                "error": {
                    "code": "runtime_unavailable",
                    "message": "fake runtime generation mismatch",
                    "stage": "runtime",
                    "reason": "runtime_generation_mismatch",
                },
            }
        )
        continue
    if text == "__output_save_failed__":
        write_response(
            {
                "id": request_id,
                "ok": False,
                "error": {
                    "code": "output_save_failed",
                    "message": "fake output save failure",
                },
            }
        )
        continue
    if text == "__slow_error__":
        write_response(
            {
                "id": request_id,
                "ok": False,
                "error": {"code": "generation_failed", "message": "fake failure"},
            }
        )
        continue
    if text == "__malformed__":
        sys.stdout.write("{broken json}\n")
        sys.stdout.flush()
        continue
    if text == "__malformed_then_exit__":
        sys.stdout.write("{broken json}\n")
        sys.stdout.flush()
        time.sleep(0.05)
        raise SystemExit(0)
    if text == "__slow_malformed__":
        sys.stdout.write("{late broken json}\n")
        sys.stdout.flush()
        continue
    if text == "__id_mismatch__":
        write_response({"id": "wrong-id", "ok": True})
        continue
    if text == "__slow_id_mismatch__":
        write_response({"id": "late-wrong-id", "ok": True})
        continue
    if text == "__invalid_utf8__":
        sys.stdout.buffer.write(b"\xff\n")
        sys.stdout.buffer.flush()
        continue
    if text == "__eof__":
        raise SystemExit(0)
    if text in {"__crash__", "__slow_crash__"}:
        raise SystemExit(7)
    if text == "__timeout__":
        time.sleep(5)
    if text == "__timeout_then_exit__":
        time.sleep(0.15)
        raise SystemExit(0)
    if text == "__slow__":
        time.sleep(0.15)
    if text == "__stderr__":
        sys.stderr.write("x" * 262_144 + "\n")
        sys.stderr.flush()
    if text == "__hang_after_shutdown_ack__":
        hang_after_shutdown_ack = True

    runtime_loaded = True
    output_path = Path(request["output_path"])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(b"RIFF-fake-wave")
    response = {
        "id": request_id,
        "ok": True,
        "output_path": str(output_path.resolve()),
        "used_seed": os.getpid(),
        "generation_seconds": 0.01,
    }
    if prepared_protocol:
        handle = request.get("prepared_voice_id")
        revision = revision_by_handle.get(handle) if isinstance(handle, str) else None
        cache_hit = revision is not None
        if revision is None and request.get("reference") is not None:
            try:
                handle, revision, cache_hit = acquire_reference(request["reference"])
            except (OSError, ValueError):
                output_path.unlink(missing_ok=True)
                write_response(
                    {
                        "id": request_id,
                        "ok": False,
                        "error": {
                            "code": "invalid_reference",
                            "message": "fake invalid reference",
                        },
                    }
                )
                continue
            expected_revision = request.get("reference_revision")
            if expected_revision is not None and expected_revision != revision:
                output_path.unlink(missing_ok=True)
                write_response(
                    {
                        "id": request_id,
                        "ok": False,
                        "error": {
                            "code": "invalid_reference",
                            "message": "fake revision mismatch",
                        },
                    }
                )
                continue
        if request.get("no_ref") is True:
            handle = None
            revision = None
            cache_hit = False
        response.update(
            {
                "prepared_voice_id": handle,
                "runtime_generation": runtime_generation,
                "reference_revision": revision,
                "cached": handle is not None,
                "cache_hit": cache_hit,
            }
        )
    malformed_generation_fields = {
        "__bad_prepared_voice_id__": ("prepared_voice_id", 3),
        "__bad_runtime_generation__": ("runtime_generation", 3),
        "__bad_reference_revision__": ("reference_revision", 3),
        "__bad_cached__": ("cached", "yes"),
        "__bad_cache_hit__": ("cache_hit", "yes"),
    }
    malformed_generation = malformed_generation_fields.get(text)
    if malformed_generation is not None:
        response[malformed_generation[0]] = malformed_generation[1]
    write_response(response)
    if text == "__success_then_exit__":
        raise SystemExit(0)
