"""Small JSON Lines worker used by TtsService contract tests."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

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
character_session_mode = "legacy"
character_session_id: str | None = None
character_voice_kind: str | None = None
claim_failed = False
settings_contract = None
evict_after_generate = False
strict_handle_sequence = 10
trial_policy = None
trial_approval = None
trial_phases = set()


def reference_revision(reference: object) -> str:
    if not isinstance(reference, dict):
        raise TypeError("missing reference")
    files = reference.get("files")
    if not isinstance(files, list) or len(files) != 1:
        raise ValueError("invalid reference")
    path = Path(files[0])
    data = path.read_bytes()
    if settings_contract is not None:
        return settings_contract['revision'](data, reference)
    preprocessing = json.dumps(
        reference.get("preprocessing", {}),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(data + b"\0" + preprocessing).hexdigest()


def acquire_reference(reference: object) -> tuple[str, str, bool]:
    global strict_handle_sequence
    revision = reference_revision(reference)
    existing = prepared_by_revision.get(revision)
    if existing is not None:
        return existing, revision, True
    if settings_contract is None:
        handle = f"{len(prepared_by_revision) + 10:032x}"
    else:
        handle = f"{strict_handle_sequence:032x}"
        strict_handle_sequence += 1
    prepared_by_revision[revision] = handle
    revision_by_handle[handle] = revision
    return handle, revision, False


def worker_lines():
    # The existing fixed guarded child exercises the new entry's asset/policy
    # scope. No alternate command, interpreter or real issuer is introduced.
    from contextlib import ExitStack
    global trial_policy, settings_contract, trial_approval
    with ExitStack() as scopes:
        for raw in sys.stdin:
            frame = json.loads(raw) if raw.strip() else {}
            if frame.get('type')=='personal_local_offer':
                if trial_approval is not None:raise ValueError('bootstrap replay refused')
                sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
                from app.services.personal_local_authority import child_accept
                trial_approval,_=child_accept(frame,sys.stdin,sys.stdout,synthetic=True)
                continue  # Never echo authentication frames/metadata to diagnostics.
            if trial_approval is not None and frame.get('type')!='shutdown':
                kind=frame.get('type')
                if not trial_approval.admitted() or kind in trial_phases:
                    raise ValueError('child trial attempt refused')
                trial_phases.add(kind)
                if kind=='preload':
                    if frame.get('output_dir')!=str(trial_approval.config.root_path/'wav'):
                        raise ValueError('child output target mismatch')
                elif frame.get('character_session_id')!=trial_approval._state['session_id']:
                    raise ValueError('child Session mismatch')
            if frame.get('type') == 'preload' and isinstance(frame.get('output_dir'), str) and trial_policy is None:
                root = Path(frame['output_dir']).parent
                if (root/'.personal-local-first-trial.json').is_file():
                    import runpy
                    settings_contract = runpy.run_path(str(Path(__file__).with_name('irodori_settings_contract.py')))
                    # Bootstrap already constrains source reads before this import.
                    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
                    from app.smoke.personal_local_trial_entry import synthetic_scope
                    trial_policy = scopes.enter_context(synthetic_scope(root,approval=trial_approval))
            yield raw


_worker_lines = worker_lines()
for raw_line in _worker_lines:
    if not raw_line.strip():
        continue
    print(f"REQUEST:{raw_line.rstrip()}", file=sys.stderr, flush=True)
    request = json.loads(raw_line)
    request_id = request.get("id")
    if trial_policy is not None and request.get('type') == 'generate':
        if ('reference' in request or 'reference_revision' in request or 'reference_audio' in request
                or not isinstance(request.get('prepared_voice_id'), str)):
            write_response(dict(id=request_id, ok=False, error=dict(code='invalid_request', message='handle-only required')))
            continue
        trial_policy.select_output(request['output_path'])
        if trial_policy.config.fault == 'stale':
            write_response(dict(id=request_id, ok=False, error=dict(code='stale_handle', message='synthetic stale')))
            continue
        if trial_policy.config.fault == 'timeout':time.sleep(12)

    # Explicit synthetic fixture only. Legacy Fake behavior remains the default;
    # this marker is not any kind of real-worker execution grant.
    if (request.get('type') == 'preload' and settings_contract is None
            and isinstance(request.get('output_dir'), str)):
        marker = Path(request['output_dir']).parent/'.irodori-settings-contract-v1.json'
        if marker.is_file():
            import runpy
            settings_contract = runpy.run_path(str(Path(__file__).with_name('irodori_settings_contract.py')))
            evict_after_generate = json.loads(marker.read_text(encoding='utf-8')).get('evict_after_generate') is True
    if settings_contract is not None:
        try:
            settings_contract['validate'](request)
        except settings_contract['Refused'] as error:
            write_response(dict(id=request_id, ok=False,
                error=dict(code=error.code, message='synthetic Worker field refusal')))
            continue

    if request.get("type") == "shutdown":
        write_response({"id": request_id, "ok": True})
        if hang_after_shutdown_ack:
            time.sleep(5)
        break

    if request.get("type") == "preload":
        requested_character_mode = request.get("character_session_mode")
        if requested_character_mode == "explicit":
            character_session_mode = "explicit"
            prepared_protocol = True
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
        if request_id == "preload-blocked":
            threading.Event().wait()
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
        if requested_character_mode == "explicit":
            response.update(
                {
                    "protocol_version": 4,
                    "capabilities": [
                        "no_ref",
                        "prepared_voice_handles",
                        "character_sessions",
                    ],
                    "runtime_generation": runtime_generation,
                    "character_session_mode": "explicit",
                    "character_state": (
                        "failed"
                        if claim_failed
                        else "character_locked"
                        if character_session_id is not None
                        else "unclaimed"
                    ),
                }
            )
            missing_capability_markers = {
                "missing-character-sessions": "character_sessions",
                "missing-prepared-voice-handles": "prepared_voice_handles",
                "missing-no-ref": "no_ref",
            }
            for marker, capability in missing_capability_markers.items():
                if isinstance(request_id, str) and marker in request_id:
                    response["capabilities"] = [
                        item
                        for item in response["capabilities"]
                        if item != capability
                    ]
                    break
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

    if request.get("type") == "claim_character":
        requested_session = request.get("character_session_id")
        voice = request.get("character_voice")
        requested_kind = voice.get("kind") if isinstance(voice, dict) else None
        if request_id == "claim-failure":
            claim_failed = True
            write_response(
                {
                    "id": request_id,
                    "ok": False,
                    "error": {
                        "code": "invalid_character_voice",
                        "message": "fake character claim failure",
                        "stage": "claim",
                        "reason": "character_finalize_failed",
                    },
                }
            )
            continue
        if character_session_id is not None and (
            character_session_id != requested_session
            or character_voice_kind != requested_kind
        ):
            write_response(
                {
                    "id": request_id,
                    "ok": False,
                    "error": {
                        "code": "character_claim_conflict",
                        "message": "fake character claim conflict",
                        "stage": "claim",
                        "reason": "different_character_session",
                    },
                }
            )
            continue
        already_claimed = character_session_id is not None
        character_session_id = requested_session
        character_voice_kind = requested_kind
        response_session = (
            "wrong-session" if request_id == "claim-session-mismatch" else requested_session
        )
        response_runtime = (
            "2" * 32 if request_id == "claim-runtime-mismatch" else runtime_generation
        )
        write_response(
            {
                "id": request_id,
                "ok": True,
                "runtime_generation": response_runtime,
                "character_session_id": response_session,
                "character_state": "character_locked",
                "voice_kind": requested_kind,
                "already_claimed": already_claimed,
            }
        )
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
        except (OSError, TypeError, ValueError):
            write_response(
                {
                    "id": request_id,
                    "ok": False,
                    "error": {"code": "invalid_reference", "message": "fake invalid reference"},
                }
            )
            continue
        if request_id == "prepare-admission-barrier":
            time.sleep(0.15)
        response = {
            "id": request_id,
            "ok": True,
            "prepared_voice_id": handle,
            "runtime_generation": runtime_generation,
            "reference_revision": revision,
            "cache_hit": cache_hit,
        }
        if request_id == "prepare-wrong-runtime":
            response["runtime_generation"] = "2" * 32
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
    if text == "__cuda_oom__":
        # Structured OOM-equivalent only; this stdlib Fake never imports torch.
        write_response({"id": request_id, "ok": False,
                        "error": {"code": "cuda_failed", "message": "synthetic CUDA out of memory"}})
        continue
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
    if trial_policy is not None:trial_policy.encode_synthetic()
    output_path = Path(request["output_path"])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if trial_policy is not None and trial_policy.config.layout == 'hf-v1':
        import struct
        data = b'\x01\x00'*32
        if trial_policy.config.fault == 'wav_empty':data = b''
        wav = b'RIFF'+struct.pack('<I',36+len(data))+b'WAVEfmt '+struct.pack('<IHHIIHH',16,1,1,24000,48000,2,16)+b'data'+struct.pack('<I',len(data))+data
        if trial_policy.config.fault == 'wav_corrupt':wav = b'bad!'+wav[4:]
        if trial_policy.config.fault == 'wav_partial':wav = wav[:-1]
        output_path.write_bytes(wav)
    else:output_path.write_bytes(b"RIFF-fake-wave")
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
            except (OSError, TypeError, ValueError):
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
        if evict_after_generate:
            prepared_by_revision.clear()
            revision_by_handle.clear()
        if text == "__success_runtime_generation_mismatch__":
            response["runtime_generation"] = "2" * 32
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
    if trial_policy is not None:
        if trial_policy.config.fault == 'revision':response['reference_revision'] = 'f'*64
        if trial_policy.config.fault == 'runtime':response['runtime_generation'] = 'f'*32
    if text == "__descendant_after_success__":
        # Fixed stdlib child; the native test guard wraps it before execution.
        import subprocess
        subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(20)"])
    write_response(response)

    if text in {"__success_then_exit__", "__descendant_after_success__"}:
        raise SystemExit(0)

_worker_lines.close()
