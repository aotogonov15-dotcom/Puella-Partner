"""Exercise the S45 authority without loading a real worker or audio player."""
from dataclasses import replace
import io
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from app.s11 import gate, managed_reference_gate, managed_sequence_gate as sequence, reference_gate
from app.s11.entry import child_session
from test_s38_reference_gui import reference_plan
from test_s44_managed_reference_once import _approval, _fixture_registration
from test_s45_managed_sequence_operator import sequence_plan


def _sequence_approval(plan):
    return sequence.ApprovedManagedSequence(**vars(_approval(plan)), conversation_switch_approved=True,
        audio_only_stop_approved=True, shutdown_during_playback_approved=True, read_only_reopen_approved=True)


def test_s45_requires_distinct_plan_approval_and_proof(sequence_plan, monkeypatch):
    plan = sequence_plan
    approval = _sequence_approval(plan)
    with pytest.raises(TtsWorkerError):
        reference_gate.check_reference_fields(plan, approval)
    with pytest.raises(TtsWorkerError):
        managed_reference_gate.check_managed_reference_fields(plan, approval)
    with pytest.raises(TtsWorkerError, match="s45_sequence_not_authorized"):
        with sequence.approved_managed_sequence(plan, _approval(plan)):
            pytest.fail("A single-turn approval reached the sequence context")
    monkeypatch.setattr(sequence, "invocation_root", lambda: Path(plan.root))
    with pytest.raises(TtsWorkerError, match="s45_sequence_not_authorized"):
        sequence.check_managed_sequence_fields(plan, replace(approval, audio_only_stop_approved=False))

    proof = dict(plan=plan.record(), approval=approval.record(), deadline=600, nonce="1" * 32)
    for schema in (gate.REFERENCE_GUI_PROOF_SCHEMA, gate.MANAGED_REFERENCE_GUI_PROOF_SCHEMA, gate.S28_PROOF_SCHEMA):
        raw = canonical(dict(proof, schema=schema)) + b"\n"
        with pytest.raises(TtsWorkerError):
            child_session(io.BytesIO(raw), clock=lambda: 1)
    assert not Path(plan.root).exists()


def _sequence_frames(parent, now):
    plan = parent.plan
    evidence = Path(plan.root) / "evidence"
    runtime, handle, revision = "synthetic-runtime", "b" * 32, "c" * 64
    common = dict(runtime_generation=runtime, character_session_id=plan.character_id)
    prepare = dict(id="prepare", type="prepare_voice", reference=plan.reference, **common)
    for request in (
        dict(id="preload", type="preload", output_dir=plan.launch.output_root, character_session_mode="explicit"),
        dict(id="claim", type="claim_character", character_voice={"kind": "base"}, **common),
        prepare,
    ):
        parent.phase(request)
        yield parent.wire_frame(request)
    prepared = dict(runtime_generation=runtime, prepared_voice_id=handle, reference_revision=revision)
    parent.observe_reply(prepare, dict(prepared, id=prepare["id"], cache_hit=False))

    def record(name, **fields):
        gate.write_once(evidence / f"{name}.json", dict(plan=plan.fingerprint, **fields))

    for index, (turn, speech, terminal) in enumerate(zip(sequence.CLIP_TURNS, plan.speeches, sequence.TERMINALS), 1):
        role = plan.turns[turn - 1][0]
        identity = dict(index=turn, role=role, conversation_id=("f" if role == "MAIN" else "e") * 32)
        if index != 2:
            record(f"turn-{turn}", **identity, observed_at=now[0])
        path = str(Path(plan.launch.output_root) / f"{index}.wav")
        request = dict(id=f"generate-{index}", type="generate", text=speech, settings=plan.settings,
                       output_path=path, prepared_voice_id=handle, **common)
        parent.phase(request)
        parent.observe_reply(request, dict(prepared, id=request["id"], output_path=path, cached=True, cache_hit=True))
        generation = gate.decode((evidence / f"parent-generate-{index}.json").read_bytes())
        playback = f"{index:032x}"
        if index != 1:
            role_sequence = sum(previous_role == role for previous_role, _, _ in plan.turns[:turn])
            record(f"saved-{turn}", **identity, turn_id=f"{turn:032x}", seq=role_sequence,
                   observed_at=now[0] + 1, gui_match=True)
        if turn in sequence.ACTIONS:
            record(f"action-{turn}", index=turn, action=sequence.ACTIONS[turn], playback_id=playback,
                   due_at=now[0] + 2, observed_at=now[0] + 2, pcm_processed_us=1_200_000, pcm_duration_us=4_000_000)
        record(f"playback-{index}", index=index, playback_id=playback,
               events=(("admitted", ""), ("started", ""), ("terminal", terminal), ("released", "")),
               event_times=[now[0], now[0] + 1, now[0] + 3, now[0] + 4], file_bytes=100, wav_sha256="1" * 64,
               output_path_sha256=generation["output_path_sha256"])
        now[0] += 5
        yield parent.wire_frame(request)


def _sequence_fixture(plan):
    now = [1]
    parent = sequence.ManagedSequenceSession(plan, clock=lambda: now[0])
    parent.initialize()
    parent.create_layout()
    _fixture_registration(plan)
    frames = list(_sequence_frames(parent, now))
    return parent, frames


@pytest.mark.parametrize("name, field, value, admitted, failure", [
    ("turn-1", "observed_at", None, 0, "turn"),
    ("turn-2", "observed_at", 5, 2, "turn"),
    ("saved-1", "gui_match", False, 2, "save"),
    ("saved-2", "conversation_id", "f" * 32, 3, "save"),
    ("saved-2", "observed_at", 1, 3, "save"),
    ("playback-1", "playback_id", "A" * 32, 1, "release"),
    ("playback-2", "file_bytes", 44, 2, "release"),
    ("action-2", "pcm_processed_us", 4_000_000, 3, "action"),
])
def test_sequence_child_refuses_tampered_prerequisites(sequence_plan, name, field, value, admitted, failure):
    plan = sequence_plan
    parent, frames = _sequence_fixture(plan)
    path = Path(plan.root) / "evidence" / f"{name}.json"
    receipt = gate.decode(path.read_bytes())
    if value is None:
        del receipt[field]
    else:
        receipt[field] = value
    path.write_bytes(canonical(receipt) + b"\n")
    child = sequence.ManagedSequenceSession(plan, clock=parent.clock)
    child.deadline = parent.deadline
    with pytest.raises(TtsWorkerError, match=f"s45_sequence_{failure}_mismatch"):
        for request in frames:
            child.phase(request, side="child")
    assert child.counts["generate"] == admitted and child.failure


@pytest.mark.skipif(sys.platform != "win32", reason="S45 authority is Windows-only")
def test_isolated_s45_child_admits_five_bound_frames_and_only_one_bootstrap(sequence_plan, tmp_path):
    plan = sequence_plan
    parent, frames = _sequence_fixture(plan)
    excess = dict(frames[-1], id="excess-request")
    with pytest.raises(TtsWorkerError, match="s11_trial_consumed"):
        parent.phase(excess)
    assert parent.counts["generate"] == 5

    evidence = Path(plan.root) / "evidence"
    proof = dict(schema=plan.proof_schema, plan=plan.record(), approval=_sequence_approval(plan).record(),
                 deadline=parent.deadline, nonce="1" * 32)
    (evidence / "start.json").write_bytes(canonical(dict(plan=plan.fingerprint, live=True, deadline=parent.deadline)) + b"\n")
    gate.write_once(evidence / "authority.json", proof)
    probe = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from app.s11 import managed_sequence_gate as sequence
from app.s11.entry import LimitedInput, child_session
from app.normal.tts_worker import TtsWorkerError
sequence.invocation_root = lambda: Path(sys.argv[2])
sequence.ManagedSequencePlan.verify_pins = lambda value: value.verify_reference()
session = child_session(sys.stdin.buffer, clock=lambda: 30)
assert type(session) is sequence.ManagedSequenceSession
assert not any(name in sys.modules for name in ('PySide6', 'torch', 'silentcipher', 'irodori_tts'))
sys.stdin.reconfigure(encoding='utf-8')
limited = LimitedInput(sys.stdin, session)
for _ in range(8):
    next(limited)
assert session.counts['generate'] == 5
try:
    next(limited)
except TtsWorkerError as error:
    assert str(error) == 's11_trial_consumed'
else:
    raise AssertionError('sixth request admitted')
session.phase(dict(type='shutdown', id='test-shutdown'), side='child')
try:
    with (Path(sys.argv[2]) / 'evidence' / 'authority.json').open('rb') as proof:
        child_session(proof, clock=lambda: 30)
except FileExistsError:
    pass
else:
    raise AssertionError('second child admitted')
"""
    payload = b"".join(canonical(value) + b"\n" for value in (proof, *frames, excess))
    environment = {"SYSTEMROOT": os.environ["SYSTEMROOT"], "TEMP": str(tmp_path), "TMP": str(tmp_path)}
    repo = Path(__file__).resolve().parents[1]
    result = subprocess.run([sys.executable, "-I", "-S", "-B", "-u", "-c", probe, str(repo), plan.root],
                            input=payload, capture_output=True, timeout=10, env=environment)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    for index in range(1, 6):
        assert (evidence / f"child-generate-{index}.json").read_bytes() == (evidence / f"parent-generate-{index}.json").read_bytes()
    assert not (evidence / "child-generate-6.json").exists()
