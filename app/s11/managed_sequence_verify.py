"""S45の固定会話・音声・終了記録を閉鎖後に読み取り照合する。"""
from contextlib import closing
from datetime import date
from hashlib import file_digest, sha256
import os
from pathlib import Path
import sqlite3
import stat

from app.normal.tts_worker import TtsWorkerError
from app.services.store_exclusive import ExclusiveOwner, OwnershipError

from .evidence import record_bytes
from .finalization import _OLD_PHASES, _PHASES
from .gate import canonical, safe_path
from .managed_sequence_gate import (ACTIONS, CLIP_TURNS, RESULT_PREFIX, STOP_DELAY_SECONDS,
                                    TERMINALS, TURNS, ApprovedManagedSequence, ManagedSequencePlan,
                                    check_managed_sequence_fields)
from .session_gate import INVENTORY_SCHEMA, _file_identity, _read_inventory
from .session_verify import _closed_record, _hex, _positive_int, _record, _when


CODE = "s45_acceptance_evidence_unconfirmed"
ERRORS = (OSError, KeyError, TypeError, ValueError, RecursionError, sqlite3.Error,
          OverflowError, OwnershipError, TtsWorkerError)
COUNTS = dict(start=1, worker=1, preload=1, claim_character=1, prepare_voice=1,
              generate=len(CLIP_TURNS), playback=len(CLIP_TURNS), shutdown=1)


def _require(condition):
    if not condition:
        raise TtsWorkerError(CODE)


def _equal(actual, expected):
    _require(canonical(actual) == canonical(expected))


def _check_no_journal(path):
    _require(not any(os.path.lexists(path.with_name(path.name + suffix))
                     for suffix in ("-wal", "-shm", "-journal")))


def _db_rows(db, plan):
    _require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
             and not db.execute("PRAGMA foreign_key_check").fetchall())
    characters = db.execute(
        "SELECT conversation_id, character_id, state, next_turn_seq FROM conversations").fetchall()
    roles = db.execute(
        "SELECT role, conversation_id, character_id, main_id FROM normal_conversation_roles ORDER BY role").fetchall()
    _require(len(characters) == len(roles) == 2)
    main, sub = roles[0][1], roles[1][1]
    character = plan.character_id
    _require(_hex(main, 32) and _hex(sub, 32) and main != sub
             and roles == [("MAIN", main, character, main), ("SUB", sub, character, main)]
             and set(characters) == {(main, character, "LIVE", 4), (sub, character, "LIVE", 2)}
             and db.execute("SELECT character_id, conversation_id, selected "
                            "FROM normal_conversation_navigation").fetchall() == [(character, main, 1)])
    rows = db.execute("SELECT conversation_id, turn_id, turn_seq, status, user_text, assistant_text FROM turns").fetchall()
    by_position = {(row[0], row[2]): row for row in rows}
    _require(len(rows) == len(by_position) == len(TURNS) and len({row[1] for row in rows}) == len(TURNS))
    accepted = []
    next_seq = {"MAIN": 1, "SUB": 1}
    for (role, user, _segments), assistant in zip(TURNS, plan.responses, strict=True):
        conversation = main if role == "MAIN" else sub
        seq = next_seq[role]
        row = by_position[(conversation, seq)]
        _require(_hex(row[1], 32) and row[3:] == ("SUCCEEDED", user, assistant))
        accepted.append((role, conversation, row[1], seq))
        next_seq[role] += 1
    return accepted


def _closed_store(plan):
    path = safe_path(Path(plan.root) / "chat" / "conversations" / "conversations.sqlite3", exists=True)
    owner = ExclusiveOwner(path)
    owner.acquire()
    try:
        _require(not owner.abandoned)
        _check_no_journal(path)
        info = path.lstat()
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        identity = _file_identity(info)
        with path.open("rb") as stream:
            header = stream.read(100)
            _require(len(header) == 100 and header[:16] == b"SQLite format 3\x00"
                     and header[18:20] == b"\x01\x01" and _file_identity(os.fstat(stream.fileno())) == identity)
            stream.seek(0)
            digest = file_digest(stream, "sha256").hexdigest()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            accepted = _db_rows(db, plan)
        with path.open("rb") as stream:
            _require(_file_identity(os.fstat(stream.fileno())) == identity
                     and file_digest(stream, "sha256").hexdigest() == digest)
        _check_no_journal(path)
        _require(_file_identity(safe_path(path, exists=True).lstat()) == identity)
        return accepted, digest
    finally:
        owner.release()


def _authority(read, plan, deadline):
    proof = read("authority")
    nonce = proof["nonce"]
    values = dict(proof["approval"])
    values["approved_on"] = date.fromisoformat(values["approved_on"])
    approval = ApprovedManagedSequence(**values)
    check_managed_sequence_fields(plan, approval)
    _require(_hex(nonce, 32) and approval.plan_sha256 == plan.fingerprint
             and approval.debug_heap_diagnostics_risk_accepted is plan.disable_debug_heap
             and all(flag is True for flag in (approval.sony_personal_risk_accepted,
                 approval.gpu_metadata_confirmed, approval.runtime_inventory_reviewed,
                 approval.local_runtime_network_trust_accepted, approval.independent_review_passed,
                 approval.real_playback_approved, approval.output_device_confirmed)))
    _equal(proof, dict(schema=plan.proof_schema, plan=plan.record(), approval=approval.record(),
                       deadline=deadline, nonce=nonce))
    inventory = _read_inventory(plan)
    _require(inventory["schema"] == INVENTORY_SCHEMA and inventory["execution_sha"] == approval.execution_sha)
    _equal(read("child-start"), dict(plan=plan.fingerprint, nonce=nonce))


def _native(read, plan, live, earliest, deadline):
    returned = _closed_record(read, plan, live, deadline)
    started = read("native-close-started")["observed_at"]
    _require(earliest <= started)
    for phase in ("started", "shutdown_ack", "return_wait", "returned"):
        close = read("native-close-" + phase)
        _require(set(close) == {"schema", "plan", "phase", "observed_at", "backend_allocated", "returned",
                                "shutdown_attempted", "historical_close_failure", "native", "failure",
                                "exit_code", "stdout_eof", "stderr_eof", "writer_complete"}
                 and type(close["returned"]) is bool
                 and close["shutdown_attempted"] is (phase != "started")
                 and all(type(close[key]) is bool for key in ("stdout_eof", "stderr_eof", "writer_complete"))
                 and (close["exit_code"] is None or type(close["exit_code"]) is int)
                 and (type(close["native"]) is dict if live else close["native"] is None))
    if live:
        previous = started
        for phase in (*_OLD_PHASES, *_PHASES):
            finalizing = phase in _PHASES
            prefix = "child-finalization-" if finalizing else "child-close-"
            record = read(prefix + phase)
            observed = record["observed_at"]
            _require(_when(observed) and previous <= observed <= returned)
            expected = dict(schema="puella-s11-finalization-v1" if finalizing else "puella-s11-child-close-v1",
                            plan=plan.fingerprint, phase=phase, observed_at=observed)
            if finalizing:
                expected["sequence"] = _PHASES.index(phase) + 1
            _equal(record, expected)
            previous = observed
    return started, returned


def _worker_receipts(read, plan, live):
    fingerprint = plan.fingerprint
    _equal(read("worker"), dict(plan=fingerprint, consumed=True))
    parent = {}
    request_ids = set()
    runtime = None
    for kind in ("preload", "claim_character", "prepare_voice", "shutdown"):
        phase = read("parent-" + kind)
        parent[kind] = phase
        expected = dict(plan=fingerprint, kind=kind)
        if kind != "shutdown":
            request = phase["id"]
            _require(type(request) is str and request and request not in request_ids and _hex(phase["frame_sha256"], 64))
            request_ids.add(request)
            expected.update(id=request, frame_sha256=phase["frame_sha256"])
        if kind == "claim_character":
            runtime = phase["runtime_generation"]
            _require(type(runtime) is str and runtime)
        if kind in ("claim_character", "prepare_voice"):
            expected.update(runtime_generation=runtime, character_session_id=plan.character_id)
        _equal(phase, expected)
        if live:
            _equal(read("child-" + kind), phase)

    prepared = read("reference-prepare_voice")
    handle, revision = prepared["prepared_voice_id"], prepared["reference_revision"]
    _require(_hex(handle, 32) and _hex(revision, 64))
    binding = dict(plan=fingerprint, reference_sha256=plan.reference_file.sha256,
                   reference_revision=revision, prepared_voice_id=handle, runtime_generation=runtime)
    _equal(prepared, dict(binding, id=parent["prepare_voice"]["id"]))
    return binding, request_ids


def _turn(read, plan, index, durable, previous, deadline):
    role, conversation, turn, seq = durable
    record = read(f"turn-{index}")
    saved = read(f"saved-{index}")
    submitted_at, saved_at = record["observed_at"], saved["observed_at"]
    common = dict(plan=plan.fingerprint, index=index, role=role, conversation_id=conversation)
    _equal(record, dict(common, observed_at=submitted_at))
    _equal(saved, dict(common, turn_id=turn, seq=seq, observed_at=saved_at, gui_match=True))
    _require(_when(submitted_at) and _when(saved_at) and previous <= submitted_at <= saved_at < deadline)
    return submitted_at, saved_at


def _clip(read, plan, live, index, turn_index, conversation, binding, seen, previous, deadline):
    generated = read(f"parent-generate-{index}")
    reply = read(f"reference-generate-{index}")
    audio = read(f"playback-{index}")
    request, path, playback = generated["id"], generated["output_path_sha256"], audio["playback_id"]
    identifiers = (("request", request), ("path", path), ("playback", playback))
    _require(type(request) is str and request and _hex(path, 64) and _hex(playback, 32)
             and _hex(generated["frame_sha256"], 64)
             and all(value not in seen[key] for key, value in identifiers))
    for key, value in identifiers:
        seen[key].add(value)
    _equal(generated, dict(plan=plan.fingerprint, kind="generate", index=index, id=request,
                           frame_sha256=generated["frame_sha256"], runtime_generation=binding["runtime_generation"],
                           character_session_id=plan.character_id, output_path_sha256=path,
                           prepared_voice_id=binding["prepared_voice_id"], turn_index=turn_index,
                           conversation_id=conversation))
    if live:
        _equal(read(f"child-generate-{index}"), generated)
    returned_at = reply["observed_at"]
    _equal(reply, dict(binding, id=request, index=index, output_path_sha256=path,
                       cache_hit=True, cached=True, observed_at=returned_at))
    sequence = [["admitted", ""], ["started", ""], ["terminal", TERMINALS[index - 1]], ["released", ""]]
    times, wav, byte_count = audio["event_times"], audio["wav_sha256"], audio["file_bytes"]
    _require(_positive_int(byte_count) and byte_count > 44 and _hex(wav, 64) and _when(returned_at)
             and type(times) is list and len(times) == len(sequence) and all(_when(t) for t in times)
             and times == sorted(times) and previous <= returned_at <= times[0] <= times[-1] < deadline)
    _equal(audio, dict(plan=plan.fingerprint, index=index, playback_id=playback, events=sequence, event_times=times,
                       file_bytes=byte_count, wav_sha256=wav, output_path_sha256=path))
    events = [dict(kind=kind, playback_id=playback, outcome=outcome) for kind, outcome in sequence]
    return events, dict(file_bytes=byte_count, sha256=wav), returned_at, times


def _action(read, plan, index, playback, generated, saved, times):
    action = read(f"action-{index}")
    observed, due = action["observed_at"], action["due_at"]
    processed, duration = action["pcm_processed_us"], action["pcm_duration_us"]
    _require(_when(observed) and _when(due) and due == max(generated, saved, times[1]) + STOP_DELAY_SECONDS
             and due <= observed <= times[2]
             and type(processed) is int and type(duration) is int and 0 <= processed < duration)
    _equal(action, dict(plan=plan.fingerprint, index=index, action=ACTIONS[index],
                        playback_id=playback, observed_at=observed, due_at=due,
                        pcm_processed_us=processed, pcm_duration_us=duration))
    return observed


def _close_wait(read, evidence, plan):
    if not os.path.lexists(evidence / "close-wait.json"):
        return False
    wait = read("close-wait")
    observed = {key: wait[key] for key in ("storage_closed", "audio_closed", "shutdown_unconfirmed",
                                          "audio_cleanup_unconfirmed")}
    _require(all(type(value) is bool for value in observed.values())
             and (observed["shutdown_unconfirmed"] or observed["audio_cleanup_unconfirmed"])
             and wait["controller_state"] in ("audio_closing", "closing"))
    _equal(wait, dict(schema="puella-s11-close-wait-v1", plan=plan.fingerprint, phase="close-wait",
                      failure=None, controller_state=wait["controller_state"], cleanup_recheck_used=False,
                      observation="WAITING", final_verdict=False, **observed))
    return True


def _check_generated_absent(directory, registered):
    for child in safe_path(directory, exists=True).iterdir():
        path = safe_path(child, exists=True)
        if path.is_dir():
            _check_generated_absent(path, registered)
        elif path.suffix.casefold() == ".wav":
            _require(path == registered)


def _run_evidence(plan, live, *, published):
    _require(type(plan) is ManagedSequencePlan and type(live) is bool)
    root = safe_path(plan.root, exists=True)
    evidence = safe_path(root / "evidence", exists=True)
    receipts = {}

    def read(name):
        if name not in receipts:
            receipts[name] = _record(evidence / (name + ".json"))
        return receipts[name]

    start = read("start")
    deadline = start["deadline"]
    _require(_when(deadline))
    _equal(start, dict(plan=plan.fingerprint, live=live, deadline=deadline))
    if live:
        _authority(read, plan, deadline)
    plan.verify_registered()
    _equal(read("registered-source"), plan.registered_evidence())
    binding, requests = _worker_receipts(read, plan, live)
    nearest_start = deadline - plan.record()["limits"]["overall_seconds"]
    native_started, native_returned = _native(read, plan, live, nearest_start, deadline)
    storage = read("storage-close")
    storage_at = storage["observed_at"]
    _require(_when(storage_at) and native_returned <= storage_at < deadline)
    _equal(storage, dict(plan=plan.fingerprint, observed_at=storage_at, audio_closed=True))
    durable, db_digest = _closed_store(plan)

    previous = nearest_start
    clip_index = 0
    all_events, all_wav = [], []
    seen = {"request": requests, "path": set(), "playback": set()}
    for turn_index, committed in enumerate(durable, 1):
        submitted_at, saved_at = _turn(read, plan, turn_index, committed, previous, deadline)
        previous = submitted_at
        for _ in range(CLIP_TURNS.count(turn_index)):
            clip_index += 1
            _require(CLIP_TURNS[clip_index - 1] == turn_index)
            events, wav, generated_at, times = _clip(read, plan, live, clip_index, turn_index, committed[1],
                                                    binding, seen, previous, deadline)
            all_events.extend(events)
            all_wav.append(wav)
            previous = times[-1]
        if turn_index in ACTIONS:
            observed = _action(read, plan, turn_index, events[0]["playback_id"], generated_at, saved_at, times)
            if ACTIONS[turn_index] == "close":
                _require(observed <= native_started)
        previous = max(previous, saved_at)
    _require(clip_index == len(CLIP_TURNS) and previous <= storage_at)

    close_wait = _close_wait(read, evidence, plan)
    expected = {name + ".json" for name in receipts}
    if published:
        expected.update(("result.json", "closure.json"))
    observed_names = {path.name for path in evidence.iterdir() if path.suffix.casefold() in (".json", ".pending")}
    _require(observed_names == expected)
    safe_path(plan.launch.output_root, exists=True)
    _check_generated_absent(root, Path(plan.registered_pin.path))
    digest = sha256(canonical(dict(receipts=receipts, db_sha256=db_digest))).hexdigest()
    return digest, all_events, all_wav, close_wait


def verify_sequence_body(plan, *, live):
    """既存ownerの物理帰還後、PASS公開前の原証拠を照合する。"""
    try:
        return _run_evidence(plan, live, published=False)
    except ERRORS:
        raise TtsWorkerError(CODE) from None


def _published_records(plan, operator_result):
    _require(type(plan) is ManagedSequencePlan)
    evidence = safe_path(Path(plan.root) / "evidence", exists=True)
    _require(not any(path.suffix.casefold() == ".pending" for path in evidence.iterdir()))
    result, closure = (_record(evidence / f"{name}.json") for name in ("result", "closure"))
    _require(result["closure_sha256"] == sha256(record_bytes(closure)).hexdigest()
             and result["state"] == closure["state"] == "PASS"
             and type(result["live"]) is bool and type(result["close_wait_observed"]) is bool
             and all(closure[key] is True for key in ("controller_closed", "storage_closed", "audio_closed")))
    _equal(operator_result, dict(result, closure=closure))
    return result, closure


def _verify_pair(plan, result, closure, proof, events, wav, close_wait):
    _require(_hex(proof, 64))
    live = result["live"]
    clips = len(CLIP_TURNS)
    common = dict(plan=plan.fingerprint, state="PASS", failure=None, deadline_exceeded=False,
                  counts=COUNTS, close_wait_observed=close_wait, sink_receipts=clips,
                  real_playback=clips if live else 0, simulated_playback_started=0 if live else clips,
                  playback_events=events, confirmed_evidence_sha256=proof)
    _equal(result, dict(common, schema=RESULT_PREFIX + "-result-v1", live=live, normal_exit=True,
                        owner_retained=False, synthetic_generation_count=len(TURNS), accepted_turns=len(TURNS),
                        wav_metadata=wav, closure_sha256=result["closure_sha256"]))
    _equal(closure, dict(common, schema=RESULT_PREFIX + "-closure-v1", evidence_failed=False,
                         controller_closed=True, storage_closed=True, audio_closed=True))
    return result, closure


def verify_published_sequence(plan, operator_result, *, confirmed):
    """一回の受入で照合済みの証拠と、公開されたPASS・閉鎖を照合する。"""
    try:
        result, closure = _published_records(plan, operator_result)
        return _verify_pair(plan, result, closure, *confirmed)
    except ERRORS:
        raise TtsWorkerError(CODE) from None


def verify_managed_sequence(plan, operator_result):
    """別途行う監査で、公開済みの正式PASSと原証拠を再照合する。"""
    try:
        result, closure = _published_records(plan, operator_result)
        live = result["live"]
        proof, events, wav, close_wait = _run_evidence(plan, live, published=True)
        return _verify_pair(plan, result, closure, proof, events, wav, close_wait)
    except ERRORS:
        raise TtsWorkerError(CODE) from None
