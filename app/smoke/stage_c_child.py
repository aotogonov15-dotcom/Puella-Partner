"""Stage Cのstdlib-only Fake入口。実Runtimeへの分岐を持たない。"""

import importlib
import json
import os
from pathlib import Path
import runpy
import sys
import time

from app.smoke.paths import IsolationError
from app.smoke.stage_b_child import child_paths, install_guard


SCENARIOS = frozenset({"success", "start_failure", "abnormal", "hang", "delayed",
    "wrong_id", "wrong_generation", "duplicate", "malformed", "oversize", "truncated",
    "eof_alive", "shutdown_hang", "stderr_flood", "guard_probe", "delayed_generate",
    "late_shutdown", "wrong_claim", "wrong_handle", "wrong_artifact", "error_response"})


def main(root, arguments):
    if len(arguments) != 1 or arguments[0] not in SCENARIOS:
        raise IsolationError("invalid Stage C Fake scenario")
    scenario = arguments[0]
    paths = child_paths(root)
    if Path.cwd() != paths.cwd:
        raise IsolationError("invalid Stage C cwd")
    expected = paths.environment()
    # No environment additions, secrets, proxy or Python hooks are accepted.
    if dict(os.environ) != {key.upper(): value for key, value in expected.items()}:
        raise IsolationError("invalid Stage C environment")
    source = Path(__file__).parent
    install_guard(root, [root, source, Path(sys.base_prefix) / "Lib",
                         Path(sys.base_prefix) / "DLLs",
                         Path(sys.base_prefix) / f"python{sys.version_info.major}{sys.version_info.minor}.zip"])
    if scenario == "start_failure":
        raise SystemExit(2)
    if scenario == "guard_probe":
        # Refuse BEFORE module code, a socket operation or checkpoint read occurs.
        for name in ("openai", "silentcipher", "irodori_tts.voice_engine",
                     "irodori_tts.inference_runtime", "torch", "transformers"):
            try:
                importlib.import_module(name)
            except PermissionError:
                continue
            raise IsolationError("forbidden import accepted")
        import socket
        for operation in (lambda: socket.socket(),
                          lambda: (root / "SilentCipher-checkpoint.pt").open("rb")):
            try:
                operation()
            except PermissionError:
                continue
            raise IsolationError("forbidden effect accepted")

    def before(request):
        kind = request.get("type")
        if kind not in {"preload", "claim_character", "prepare_voice", "generate", "shutdown"}:
            raise IsolationError("unsupported Stage C request")
        if kind == "preload" and (request.get("character_session_mode") != "explicit"
                or paths.inside(request["output_dir"]) != paths.wav):
            raise IsolationError("invalid Stage C preload")
        if kind == "claim_character" and request.get("character_voice") != {"kind": "base"}:
            raise IsolationError("Stage C LoRA disabled")
        if kind == "prepare_voice" and request.get("reference") != {
                "files": [str(paths.assets / "synthetic.wav")], "preprocessing": {}}:
            raise IsolationError("Stage C synthetic reference required")
        if kind == "generate":
            output = paths.inside(request["output_path"])
            if (output.parent != paths.wav or output.suffix != ".wav"
                    or request.get("text") != "Stage C synthetic probe."):
                raise IsolationError("Stage C synthetic output required")
        if kind == "preload":
            if scenario == "abnormal":
                os._exit(7)
            if scenario == "hang":
                time.sleep(60)
            if scenario == "delayed":
                time.sleep(.25)
            if scenario == "eof_alive":
                os.close(1)
                os.close(2)
                time.sleep(60)
            if scenario == "stderr_flood":
                sys.stderr.write("x" * 131072)
                sys.stderr.flush()
        if kind == "shutdown" and scenario == "shutdown_hang":
            time.sleep(60)

    def emit(response):
        if "character_session_id" in response and scenario == "wrong_claim":
            response["character_session_id"] = "stale"
        if "prepared_voice_id" in response and scenario == "wrong_handle":
            response["prepared_voice_id"] = "stale"
        if "output_path" in response:
            if scenario == "wrong_artifact":
                response["output_path"] = str(root / "foreign.wav")
            if scenario == "delayed_generate":
                time.sleep(.25)
        if "ready" in response:
            if scenario == "error_response":
                response = dict(id=response["id"], ok=False,
                    error=dict(code="runtime_unavailable", message="synthetic failure"))
            if scenario == "wrong_id":
                response["id"] = "stale"
            if scenario == "wrong_generation":
                response["runtime_generation"] = "stale"
            if scenario == "malformed":
                print("{", flush=True)
                return
            if scenario == "oversize":
                print("x" * 65537, flush=True)
                return
            if scenario == "truncated":
                sys.stdout.write('{"id":')
                sys.stdout.flush()
                raise SystemExit(0)
        print(json.dumps(response), flush=True)
        if set(response) == {"id", "ok"} and scenario == "late_shutdown":
            print(json.dumps(response), flush=True)
        if "ready" in response and scenario == "duplicate":
            print(json.dumps(response), flush=True)

    fake = runpy.run_path(str(source / "fake_worker.py"))
    fake["serve"](before_request=before, emit=emit)
