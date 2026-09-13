"""Small JSON Lines worker used by TtsService contract tests."""

from __future__ import annotations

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
        write_response(
            {
                "id": request_id,
                "ok": True,
                "ready": True,
                "already_loaded": already_loaded,
            }
        )
        if reference_name == "__exit_after_preload__.wav":
            time.sleep(0.05)
            raise SystemExit(7)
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

    output_path = Path(request["output_path"])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(b"RIFF-fake-wave")
    write_response(
        {
            "id": request_id,
            "ok": True,
            "output_path": str(output_path.resolve()),
            "used_seed": os.getpid(),
            "generation_seconds": 0.01,
        }
    )
    if text == "__success_then_exit__":
        raise SystemExit(0)
