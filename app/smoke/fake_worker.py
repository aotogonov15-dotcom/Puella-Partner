"""合成JSONL worker。本文をstderr/logへ出さず、モデルをimportしない。"""

import hashlib
import json
import os
from pathlib import Path
import sys
import wave


def serve(*, before_request=None, emit=None):
    """既存SmokeとStage Cで同じFake protocol実装を使う。"""
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    generation = "1" * 32
    handles = {}
    session = None
    if emit is None:
        emit = lambda response: print(json.dumps(response), flush=True)

    def reference(value):
        data = Path(value["files"][0]).read_bytes()
        preprocessing = json.dumps(value.get("preprocessing", {}), ensure_ascii=False,
                                   sort_keys=True, separators=(",", ":")).encode("utf-8")
        revision = hashlib.sha256(data + b"\0" + preprocessing).hexdigest()
        handle = handles.setdefault(revision, f"{len(handles) + 10:032x}")
        return handle, revision

    for line in sys.stdin:
        request = json.loads(line)
        if before_request is not None:
            before_request(request)
        kind = request.get("type")
        response = dict(id=request["id"], ok=True)
        if kind == "shutdown":
            emit(response)
            break
        if kind == "isolation_probe":
            response.update(cwd=str(Path.cwd()), environment_keys=sorted(os.environ),
                bytecode_disabled=sys.dont_write_bytecode, torch_imported="torch" in sys.modules,
                cache={key: os.environ[key] for key in ("HF_HOME", "TORCH_HOME", "NUMBA_CACHE_DIR", "TMP")})
        elif kind == "preload":
            response.update(ready=True, already_loaded=False, protocol_version=4,
                capabilities=["no_ref", "prepared_voice_handles", "character_sessions"],
                runtime_generation=generation, character_session_mode="explicit",
                character_state="unclaimed")
        elif kind == "claim_character":
            session = request["character_session_id"]
            response.update(runtime_generation=generation, character_session_id=session,
                character_state="character_locked", voice_kind=request["character_voice"]["kind"],
                already_claimed=False)
        elif kind == "prepare_voice":
            handle, revision = reference(request["reference"])
            response.update(prepared_voice_id=handle, reference_revision=revision,
                            runtime_generation=generation, cache_hit=False)
        elif kind == "generate":
            output = Path(request["output_path"])
            with wave.open(str(output), "wb") as wav:
                wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                wav.writeframes(b"\0\0" * 2400)
            handle = request.get("prepared_voice_id")
            revision = next((key for key, value in handles.items() if value == handle), None)
            response.update(output_path=str(output), used_seed=1, generation_seconds=0.001,
                runtime_generation=generation, prepared_voice_id=handle,
                reference_revision=revision, cached=handle is not None, cache_hit=True)
        else:
            response = dict(id=request["id"], ok=False,
                            error=dict(code="unknown_request", message="unsupported fake request"))
        emit(response)


if __name__ == "__main__":
    serve()
