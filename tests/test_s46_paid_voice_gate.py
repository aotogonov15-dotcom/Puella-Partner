"""Test the paid voice authority with file receipts and no runtime or audio."""
from dataclasses import replace
from datetime import date, timedelta
from hashlib import sha256
import io
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from app.s11 import gate, managed_reference_gate, managed_sequence_gate, reference_gate
from app.s11 import paid_voice_gate as paid
from app.s11.entry import LimitedInput, child_session
from app.s11.transport import RestrictedPeer
from test_s38_reference_gui import reference_plan
from test_s44_managed_reference_once import _approval, _fixture_registration


HANDLE = "a" * 32
REVISION = "b" * 64
RUNTIME = "s46-synthetic-runtime"
NONCE = "c" * 32
CHUNKS = ("一つ目です。", "二つ目です。")
APPROVAL_FLAGS = dict(paid_chat_approved=True, project_and_billing_confirmed=True,
                      model_access_confirmed=True, same_day_standard_pricing_confirmed=True)


@pytest.fixture
def paid_plan(reference_plan):
    rights_path = Path(reference_plan.rights_record.path)
    rights = gate.decode(rights_path.read_bytes())
    raw = canonical(dict(rights, scope=paid.PaidVoicePlan.reference_scope)) + b"\n"
    rights_path.write_bytes(raw)
    return paid.PaidVoicePlan(**vars(replace(reference_plan, rights_record=gate.FilePin(
        str(rights_path), len(raw), sha256(raw).hexdigest()))))


def _paid_approval(plan):
    fields = vars(_approval(plan)) | dict(approved_on=paid.jst_day())
    return paid.ApprovedPaidVoice(**fields, **APPROVAL_FLAGS)


def _record(session, name, **values):
    path = Path(session.plan.root) / "evidence" / f"{name}.json"
    gate.write_once(path, dict(plan=session.plan.fingerprint, **values))
    return path


def _saved(parent, turn, **overrides):
    role = paid.TURN_ROLES[turn - 1]
    values = dict(conversation_id=paid.CONVERSATIONS[role], turn_id=f"{turn:032x}",
                  generation=f"{turn + 10:032x}", reply_sha256=f"{turn:064x}")
    values.update(overrides)
    _record(parent, f"saved-{turn}", nonce=parent.nonce, index=turn, role=role, observed_at=parent.clock(), **values)
    return values


def _grant(parent, turn, chunks=CHUNKS, **overrides):
    parent.grant_voice(turn, **_saved(parent, turn, **overrides), chunks=chunks)


def _start(plan, *, nonce=None):
    now = [1]
    parent = paid.PaidVoiceSession(plan, clock=lambda: now[0])
    parent.initialize()
    if nonce is not None:
        parent.proof = dict(nonce=nonce)
    parent.create_layout()
    _fixture_registration(plan)
    gate.write_once(Path(plan.root) / "evidence" / "registered-source.json", plan.registered_evidence())
    common = dict(runtime_generation=RUNTIME, character_session_id=plan.character_id)
    prepare = dict(id="prepare", type="prepare_voice", reference=plan.reference, **common)
    frames = [dict(id="preload", type="preload", output_dir=plan.launch.output_root, character_session_mode="explicit"),
              dict(id="claim", type="claim_character", character_voice={"kind": "base"}, **common), prepare]
    for frame in frames:
        parent.phase(frame)
    parent.observe_reply(prepare, dict(id="prepare", runtime_generation=RUNTIME, prepared_voice_id=HANDLE,
                                      reference_revision=REVISION, cache_hit=False))
    return parent, frames, now


def _generation(plan, index, text, **overrides):
    frame = dict(id=f"generate-{index}", type="generate", text=text, settings=plan.settings,
                 runtime_generation=RUNTIME, character_session_id=plan.character_id, prepared_voice_id=HANDLE,
                 output_path=str(Path(plan.launch.output_root) / f"{index}.wav"))
    return dict(frame, **overrides)


def _return(parent, frame):
    parent.observe_reply(frame, dict(id=frame["id"], output_path=frame["output_path"], runtime_generation=RUNTIME,
                                     prepared_voice_id=HANDLE, reference_revision=REVISION,
                                     cache_hit=True, cached=True))


def _finish(parent, frame, now, **overrides):
    _return(parent, frame)
    index = parent.counts["generate"]
    values = dict(index=index, playback_id=f"{index:032x}", file_bytes=100, wav_sha256="1" * 64,
                  events=[["admitted", ""], ["started", ""], ["terminal", "completed"], ["released", ""]],
                  event_times=[now[0], now[0] + 1, now[0] + 2, now[0] + 3],
                  output_path_sha256=sha256(canonical(frame["output_path"])).hexdigest())
    _record(parent, f"playback-{index}", **(values | overrides))
    now[0] += 4


def _sequence(plan, *, nonce=None):
    parent, frames, now = _start(plan, nonce=nonce)
    for turn in range(1, 4):
        _grant(parent, turn)
        for text in CHUNKS:
            index = parent.counts["generate"] + 1
            frame = _generation(plan, index, text)
            parent.phase(frame)
            frames.append(parent.wire_frame(frame))
            _finish(parent, frame, now)
        assert parent.verify_playback() == turn * 2
    return parent, frames


def test_paid_scope_is_distinct(paid_plan, monkeypatch):
    plan = paid_plan
    approval = _paid_approval(plan)
    monkeypatch.setattr(paid, "invocation_root", lambda: Path(plan.root))
    with pytest.raises(TtsWorkerError, match="s46_paid_voice_not_authorized"):
        paid.check_paid_voice_fields(plan, _approval(plan))
    for flag in APPROVAL_FLAGS:
        with pytest.raises(TtsWorkerError, match="s46_paid_voice_not_authorized"):
            paid.check_paid_voice_fields(plan, replace(approval, **{flag: False}))
    for check in (reference_gate.check_reference_fields, managed_reference_gate.check_managed_reference_fields,
                  managed_sequence_gate.check_managed_sequence_fields):
        with pytest.raises(TtsWorkerError):
            check(plan, approval)
    assert paid.PaidVoicePlan.from_record(plan.record()).fingerprint == plan.fingerprint
    assert plan.record()["paid_chat_plan"]["sha256"] == paid.PAID_PLAN_SHA256
    for schema in (gate.REFERENCE_GUI_PROOF_SCHEMA, gate.MANAGED_REFERENCE_GUI_PROOF_SCHEMA,
                   gate.MANAGED_SEQUENCE_PROOF_SCHEMA):
        proof = dict(schema=schema, plan=plan.record(), approval=approval.record(), deadline=600, nonce=NONCE)
        with pytest.raises(TtsWorkerError):
            child_session(io.BytesIO(canonical(proof) + b"\n"), clock=lambda: 1)
    assert not Path(plan.root).exists()


@pytest.mark.parametrize("fault", ["no_grant", "wrong_text", "wrong_handle", "wrong_character",
                                   "forced_reference", "late", "release_missing", "release_cancelled",
                                   "release_path", "release_id"])
def test_paid_parent_generation_refuses_disagreement(paid_plan, fault):
    parent, _, now = _start(paid_plan)
    if fault != "no_grant":
        _grant(parent, 1)
    frame = _generation(paid_plan, 1, CHUNKS[0])
    updates = {"wrong_text": dict(text=CHUNKS[1]), "wrong_handle": dict(prepared_voice_id="d" * 32),
               "wrong_character": dict(character_session_id=gate.CHARACTER),
               "forced_reference": dict(reference=paid_plan.reference)}
    frame.update(updates.get(fault, {}))
    if fault == "late":
        now[0] = parent.deadline - 60
    admitted = 0
    if fault.startswith("release_"):
        parent.phase(frame)
        admitted = 1
        if fault == "release_missing":
            _return(parent, frame)
        elif fault == "release_cancelled":
            _finish(parent, frame, now, events=[["admitted", ""], ["started", ""], ["terminal", "cancelled"],
                                               ["released", ""]])
        elif fault == "release_path":
            _finish(parent, frame, now, output_path_sha256="1" * 64)
        elif fault == "release_id":
            _finish(parent, frame, now, playback_id="")
        frame = _generation(paid_plan, 2, CHUNKS[1])
    with pytest.raises(TtsWorkerError):
        parent.phase(frame)
    assert parent.failure and parent.counts["generate"] == admitted


@pytest.mark.parametrize("fault", ["stale_conversation", "stale_generation", "changed_save", "too_many", "too_long"])
def test_paid_parent_refuses_invalid_grants(paid_plan, fault):
    parent, _, now = _start(paid_plan)
    turn = 1
    overrides = {}
    chunks = CHUNKS
    if fault == "stale_generation":
        _grant(parent, 1, CHUNKS[:1])
        frame = _generation(paid_plan, 1, CHUNKS[0])
        parent.phase(frame)
        _finish(parent, frame, now)
        turn = 2
        overrides["generation"] = f"{11:032x}"
    elif fault == "stale_conversation":
        overrides["conversation_id"] = paid.CONVERSATIONS["SUB"]
    elif fault == "too_many":
        chunks = (*CHUNKS, "三つ目です。")
    elif fault == "too_long":
        chunks = ("待" * 81,)
    values = _saved(parent, turn, **overrides)
    if fault == "changed_save":
        values["reply_sha256"] = "9" * 64
    with pytest.raises(TtsWorkerError):
        parent.grant_voice(turn, **values, chunks=chunks)
    assert parent.failure and parent.counts["generate"] == int(fault == "stale_generation")


@pytest.mark.parametrize("name, field, value, admitted, failure", [
    ("voice-grant-1", "nonce", "9" * 32, 0, "grant"),
    ("voice-grant-1", "chunk_bytes", [1, 2], 0, "clip"),
    ("saved-1", "turn_id", "9" * 32, 0, "grant"),
    ("saved-2", "role", "MAIN", 2, "saved_turn"),
    ("saved-2", "observed_at", 0, 2, "saved_turn"),
    ("parent-generate-1", "frame_sha256", "1" * 64, 0, "parent_request"),
    ("reference-generate-1", "cache_hit", False, 1, "return"),
    ("playback-2", "output_path_sha256", "9" * 64, 2, "release"),
    ("playback-2", "playback_id", f"{1:032x}", 2, "release"),
])
def test_paid_child_refuses_tampered_receipts(paid_plan, name, field, value, admitted, failure):
    parent, frames = _sequence(paid_plan, nonce=NONCE)
    evidence = Path(paid_plan.root) / "evidence"
    path = evidence / f"{name}.json"
    receipt = gate.decode(path.read_bytes())
    path.write_bytes(canonical(dict(receipt, **{field: value})) + b"\n")
    child = paid.PaidVoiceSession(paid_plan, clock=parent.clock)
    child.deadline, child.proof = parent.deadline, parent.proof
    with pytest.raises(TtsWorkerError, match=f"s46_{failure}_mismatch"):
        for frame in frames:
            child.phase(frame, side="child")
    assert child.failure and child.counts["generate"] == admitted


def test_paid_child_refuses_altered_wire_output_path(paid_plan):
    parent, frames, _ = _start(paid_plan)
    _grant(parent, 1)
    frame = _generation(paid_plan, 1, CHUNKS[0])
    parent.phase(frame)
    child = paid.PaidVoiceSession(paid_plan, clock=parent.clock)
    for startup in frames:
        child.phase(startup, side="child")
    alternate = Path(frame["output_path"]).with_name("other.wav")
    with pytest.raises(TtsWorkerError, match="s46_parent_request_mismatch"):
        child.phase(dict(frame, output_path=str(alternate)), side="child")
    assert child.counts["generate"] == 0 and child.failure


@pytest.fixture(params=["day", "deadline"])
def expiry(request, monkeypatch):
    today = [date(2090, 11, 23)]
    monkeypatch.setattr(paid, "jst_day", lambda: today[0])

    def cross_boundary(session, now):
        if request.param == "day":
            today[0] += timedelta(days=1)
        else:
            now[0] = session.deadline - (paid.OVERALL_SECONDS - paid.CLOSE_START_SECONDS)

    code = "s46_approval_day_changed" if request.param == "day" else "s46_close_start_deadline"
    return cross_boundary, code


def _mark_live(session):
    session.live = True
    session.proof["approval"] = dict(approved_on=paid.jst_day().isoformat())


def _expire_on_write(monkeypatch, name, expire):
    write_once = gate.write_once

    def slow_write(path, value):
        write_once(path, value)
        if path.name == name:
            expire()

    monkeypatch.setattr(gate, "write_once", slow_write)


@pytest.mark.parametrize("stage", ["receipt", "wire"])
def test_paid_parent_rechecks_at_dispatch(paid_plan, expiry, stage, monkeypatch):
    parent, _, now = _start(paid_plan, nonce=NONCE)
    _mark_live(parent)
    _grant(parent, 1)
    cross_boundary, code = expiry
    if stage == "receipt":
        _expire_on_write(monkeypatch, "parent-generate-1.json", lambda: cross_boundary(parent, now))
    else:
        wire_frame = parent.wire_frame

        def slow_wire(frame):
            request = wire_frame(frame)
            if parent.counts["generate"] == 1:
                cross_boundary(parent, now)
            return request

        monkeypatch.setattr(parent, "wire_frame", slow_wire)

    class Inner:
        aborted = False

        def request(self, *_):
            pytest.fail("Expired parent forwarded a request")

        def abort_and_wait(self):
            self.aborted = True

    inner = Inner()
    with pytest.raises(TtsWorkerError, match=code):
        RestrictedPeer(parent, inner).request(_generation(paid_plan, 1, CHUNKS[0]))
    assert inner.aborted and parent.failure and parent.counts["generate"] == 1
    assert (Path(paid_plan.root) / "evidence" / "parent-generate-1.json").is_file()
    parent.phase(dict(id="cleanup", type="shutdown"))
    assert parent.counts["shutdown"] == 1


def test_paid_child_rechecks_after_receipt_at_dispatch(paid_plan, expiry, monkeypatch):
    parent, frames, now = _start(paid_plan, nonce=NONCE)
    _grant(parent, 1)
    request = _generation(paid_plan, 1, CHUNKS[0])
    parent.phase(request)
    child = paid.PaidVoiceSession(paid_plan, clock=parent.clock)
    child.deadline, child.proof = parent.deadline, dict(nonce=NONCE)
    _mark_live(child)
    for frame in frames:
        child.phase(frame, side="child")
    cross_boundary, code = expiry
    _expire_on_write(monkeypatch, "child-generate-1.json", lambda: cross_boundary(child, now))
    wire = canonical(parent.wire_frame(request)).decode("utf-8") + "\n"
    with pytest.raises(TtsWorkerError, match=code):
        next(LimitedInput(io.StringIO(wire), child))
    assert child.failure and child.counts["generate"] == 1
    assert (Path(paid_plan.root) / "evidence" / "child-generate-1.json").is_file()
    shutdown = canonical(dict(id="cleanup", type="shutdown")).decode("utf-8") + "\n"
    assert next(LimitedInput(io.StringIO(shutdown), child)) == shutdown
    assert child.counts["shutdown"] == 1


def test_paid_grant_rechecks_after_write(paid_plan, expiry, monkeypatch):
    parent, _, now = _start(paid_plan, nonce=NONCE)
    _mark_live(parent)
    saved = _saved(parent, 1)
    cross_boundary, code = expiry
    _expire_on_write(monkeypatch, "voice-grant-1.json", lambda: cross_boundary(parent, now))
    with pytest.raises(TtsWorkerError, match=code):
        parent.grant_voice(1, **saved, chunks=CHUNKS)
    assert parent.failure and parent.counts["generate"] == 0
    assert (Path(paid_plan.root) / "evidence" / "voice-grant-1.json").is_file()


def _handoff(parent):
    plan = parent.plan
    evidence = Path(plan.root) / "evidence"
    proof = dict(schema=plan.proof_schema, plan=plan.record(), approval=_paid_approval(plan).record(),
                 deadline=parent.deadline, nonce=NONCE)
    start = dict(plan=plan.fingerprint, live=True, deadline=parent.deadline)
    (evidence / "start.json").write_bytes(canonical(start) + b"\n")
    gate.write_once(evidence / "authority.json", proof)
    return evidence, proof


@pytest.mark.skipif(sys.platform != "win32", reason="S46 live entry is Windows-only")
def test_paid_child_bootstrap_rechecks_after_source_verification(paid_plan, expiry, monkeypatch):
    parent, _, now = _start(paid_plan, nonce=NONCE)
    evidence, proof = _handoff(parent)
    monkeypatch.setattr(paid, "invocation_root", lambda: Path(paid_plan.root))
    cross_boundary, code = expiry

    def slow_pins(plan):
        plan.verify_reference()
        cross_boundary(parent, now)

    monkeypatch.setattr(paid.PaidVoicePlan, "verify_pins", slow_pins)
    with pytest.raises(TtsWorkerError, match=code):
        child_session(io.BytesIO(canonical(proof) + b"\n"), clock=parent.clock)
    assert (evidence / "child-start.json").is_file()


@pytest.mark.skipif(sys.platform != "win32", reason="S46 live entry is Windows-only")
def test_isolated_paid_child_admits_exactly_six_clips_and_one_bootstrap(paid_plan, tmp_path):
    parent, frames = _sequence(paid_plan, nonce=NONCE)
    excess = _generation(paid_plan, 7, CHUNKS[0])
    with pytest.raises(TtsWorkerError, match="s11_trial_consumed"):
        parent.phase(excess)
    evidence, proof = _handoff(parent)
    probe = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from app.s11 import paid_voice_gate as paid
from app.s11.entry import LimitedInput, child_session
from app.normal.tts_worker import TtsWorkerError
paid.invocation_root = lambda: Path(sys.argv[2])
paid.PaidVoicePlan.verify_pins = lambda plan: plan.verify_reference()
session = child_session(sys.stdin.buffer, clock=lambda: 30)
assert type(session) is paid.PaidVoiceSession
assert not any(name in sys.modules for name in ('PySide6', 'torch', 'silentcipher', 'irodori_tts'))
sys.stdin.reconfigure(encoding='utf-8')
limited = LimitedInput(sys.stdin, session)
for _ in range(9):
    next(limited)
assert session.counts['generate'] == 6
assert session.verify_playback() == 6
try:
    next(limited)
except TtsWorkerError as error:
    assert str(error) == 's11_trial_consumed'
else:
    raise AssertionError('seventh clip admitted')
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
    result = subprocess.run([sys.executable, "-I", "-S", "-B", "-u", "-c", probe, str(repo), paid_plan.root],
                            input=payload, capture_output=True, timeout=10, env=environment)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    for index in range(1, 7):
        assert (evidence / f"child-generate-{index}.json").read_bytes() == (evidence / f"parent-generate-{index}.json").read_bytes()
    assert not (evidence / "child-generate-7.json").exists()
    for path in evidence.glob("*.json"):
        assert all(text.encode("utf-8") not in path.read_bytes() for text in CHUNKS)
