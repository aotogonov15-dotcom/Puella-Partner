"""S49 Native and private plan checks with synthetic files only."""

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import io
from pathlib import Path
from shutil import copyfile
import sys

import pytest

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from app.s11 import gate, paid_voice_gate as paid
from app.s11 import free_input_voice_gate as free
from app.s11.entry import child_session
from app.s11.transport import modelled_peer_factory
from scripts import prepare_s38_reference_demo as previous
from scripts import prepare_s49_free_input_voice as preparation
from test_s38_reference_gui import _pin, reference_plan
from test_s44_managed_reference_once import _fixture_registration
from test_s46_paid_voice_gate import APPROVAL_FLAGS, CHUNKS, HANDLE, NONCE, REVISION, RUNTIME
from test_s46_paid_voice_gate import _finish, _generation, _paid_approval, _record


THREE_CLIPS = (*CHUNKS, "星" * 79 + "。")


@pytest.fixture
def plan(reference_plan, tmp_path, monkeypatch):
    path = Path(reference_plan.rights_record.path)
    rights = gate.decode(path.read_bytes())
    path.write_bytes(canonical(dict(rights, scope=free.FreeInputVoicePlan.reference_scope)) + b"\n")
    prior = tmp_path / free.S48_SCOPE_PATH
    prior.parent.mkdir(parents=True)
    gate.write_once(prior, dict(schema="puella-s48-output-recovery-pilot-fixed-plan-v1",
        reference=dict(source=reference_plan.reference_file.record()),
        output=dict(device_id_hex=reference_plan.device_id_hex)))
    prior_pin = _pin(prior)
    monkeypatch.setattr(free, "S48_SCOPE_SHA256", prior_pin.sha256)
    base = reference_plan.tts
    tts = gate.TrialPlan(base.launch, base.root, (prior_pin,), base.gpu_record)
    return free.FreeInputVoicePlan(**vars(replace(reference_plan, tts=tts, rights_record=_pin(path))))


def _approval(plan):
    fields = vars(_paid_approval(plan))
    del fields["windows_volume_confirmed"]
    return free.ApprovedFreeInputVoice(**fields, scope_sha256=free.SCOPE_SHA256,
        reference_a_sha256=plan.reference_file.sha256, reference_a_bytes=plan.reference_file.bytes,
        supervised_free_input_approved=True, device_id_hex=plan.device_id_hex)


@pytest.mark.skipif(sys.platform != "win32", reason="Live reference checks require Windows")
def test_s49_scope_requires_fresh_reference_and_output_approval(plan, monkeypatch):
    approval = _approval(plan)
    assert free.FreeInputVoicePlan.from_record(plan.record()).fingerprint == plan.fingerprint
    assert plan.record()["limits"]["prepare_voice"] == 1
    assert plan.record()["limits"]["sub"] == 0
    record = plan.record()
    assert {key: record["limits"][key] for key in ("clips_per_turn", "generate", "playback", "clip_utf8_bytes")} == {
        "clips_per_turn": 3, "generate": 9, "playback": 9, "clip_utf8_bytes": 240}
    record["limits"].update(clips_per_turn=2, generate=6, playback=6, real_playback=6)
    with pytest.raises(TtsWorkerError):
        free.FreeInputVoicePlan.from_record(record)
    assert plan.record()["output"]["listening_volume_control"] == "participant"
    assert "windows_volume_percent" not in plan.record()["output"]
    with pytest.raises(TtsWorkerError):
        free.check_free_input_voice_fields(plan, approval)
    monkeypatch.setattr(free, "invocation_root", lambda: Path(plan.root))
    free.check_free_input_voice_fields(plan, approval)
    for change in dict(APPROVAL_FLAGS, supervised_free_input_approved=True, retention_confirmed=True,
                       reference_permission_reviewed=True):
        with pytest.raises(TtsWorkerError):
            free.check_free_input_voice_fields(plan, replace(approval, **{change: False}))
    for changes in (dict(scope_sha256="0" * 64), dict(reference_a_sha256="1" * 64),
                    dict(reference_a_bytes=plan.reference_file.bytes + 1), dict(device_id_hex="02")):
        with pytest.raises(TtsWorkerError, match="s49_free_input_voice_not_authorized"):
            free.check_free_input_voice_fields(plan, replace(approval, **changes))
    with pytest.raises(TtsWorkerError, match="s46_paid_voice_not_authorized"):
        paid.check_paid_voice_fields(plan, approval)
    with pytest.raises(TtsWorkerError, match="s49_free_input_voice_not_authorized"):
        free.check_free_input_voice_fields(plan, _paid_approval(plan))
    wrong_output = replace(plan, device_id_hex="02")
    with pytest.raises(TtsWorkerError, match="s49_output_mismatch"):
        free.check_free_input_voice_fields(wrong_output, _approval(wrong_output))
    wrong_ref = replace(plan, reference_file=replace(plan.reference_file, sha256="0" * 64))
    with pytest.raises(TtsWorkerError, match="s49_reference_a_unconfirmed"):
        free.check_free_input_voice_fields(wrong_ref, _approval(wrong_ref))
    assert not Path(plan.root).exists()


def _start(plan):
    now = [1]
    parent = free.FreeInputVoiceSession(plan, clock=lambda: now[0])
    parent.initialize()
    parent.proof = dict(nonce=NONCE)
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


def _grant(parent, turn, *, role="MAIN", chunks=CHUNKS):
    values = dict(conversation_id=paid.CONVERSATIONS[role], turn_id=f"{turn:032x}",
                  generation=f"{turn + 10:032x}", reply_sha256=f"{turn:064x}")
    _record(parent, f"saved-{turn}", nonce=parent.nonce, index=turn, role=role, observed_at=parent.clock(), **values)
    parent.grant_voice(turn, **values, chunks=chunks)


@pytest.mark.skipif(sys.platform != "win32", reason="Live reference checks require Windows")
def test_s49_child_bound_to_three_main_grants_and_nine_released_clips(plan, monkeypatch):
    parent, frames, now = _start(plan)
    for turn in range(1, 4):
        _grant(parent, turn, chunks=THREE_CLIPS)
        for text in THREE_CLIPS:
            frame = _generation(plan, parent.counts["generate"] + 1, text)
            parent.phase(frame)
            frames.append(parent.wire_frame(frame))
            _finish(parent, frame, now)
        assert parent.verify_playback() == turn * 3
    excess = _generation(plan, 10, CHUNKS[0])
    with pytest.raises(TtsWorkerError, match="s11_trial_consumed"):
        parent.phase(excess)
    proof = dict(schema=plan.proof_schema, plan=plan.record(), approval=_approval(plan).record(),
                 deadline=parent.deadline, nonce=NONCE)
    evidence = Path(plan.root) / "evidence"
    (evidence / "start.json").write_bytes(canonical(dict(plan=plan.fingerprint, live=True,
                                                         deadline=parent.deadline)) + b"\n")
    gate.write_once(evidence / "authority.json", proof)
    monkeypatch.setattr(free, "invocation_root", lambda: Path(plan.root))
    monkeypatch.setattr(free.FreeInputVoicePlan, "verify_pins", lambda self: self.verify_reference())

    for previous_schema in (gate.PAID_VOICE_PROOF_SCHEMA, "puella-s49-free-input-voice-proof-v1"):
        with pytest.raises(TtsWorkerError):
            child_session(io.BytesIO(canonical(dict(proof, schema=previous_schema)) + b"\n"), clock=parent.clock)
    with pytest.raises(TtsWorkerError):
        child_session(io.BytesIO(canonical(proof) + b" \n"), clock=parent.clock)
    child = child_session(io.BytesIO(canonical(proof) + b"\n"), clock=parent.clock)
    assert type(child) is free.FreeInputVoiceSession
    for frame in frames:
        child.phase(frame, side="child")
    assert child.counts["prepare_voice"] == 1
    assert child.verify_playback() == 9
    with pytest.raises(TtsWorkerError, match="s11_trial_consumed"):
        child.phase(excess, side="child")
    with pytest.raises(FileExistsError):
        child_session(io.BytesIO(canonical(proof) + b"\n"), clock=parent.clock)
    with pytest.raises(TtsWorkerError, match="s11_not_authorized"):
        gate.require_live(parent)
    with pytest.raises(TtsWorkerError, match="s11_not_authorized"):
        modelled_peer_factory(child, plan.launch)


@pytest.mark.parametrize(("role", "chunks", "failure"), [
    ("SUB", CHUNKS, "s46_saved_turn_mismatch"),
    ("MAIN", (*THREE_CLIPS, "四つ目です。"), "s46_grant_refused"),
    ("MAIN", ("待" * 80 + "a",), "s46_grant_refused"),
])
def test_s49_rejects_wrong_conversation_or_clip_overflow(plan, role, chunks, failure):
    parent, _, _ = _start(plan)
    with pytest.raises(TtsWorkerError, match=failure):
        _grant(parent, 1, role=role, chunks=chunks)
    assert parent.failure and parent.counts["generate"] == 0


def test_s49_pinned_scope_bytes():
    raw = (Path(__file__).resolve().parents[1] / free.SCOPE_PATH).read_bytes()
    assert sha256(raw).hexdigest() == free.SCOPE_SHA256
    scope = gate.decode(raw)
    assert tuple(step["role"] for step in scope["steps"]) == free.TURN_ROLES
    assert {role: item["id"] for role, item in scope["conversations"].items()} == dict(free.CONVERSATIONS)
    assert scope["output_root"] == "outputs/" + free.INVOCATION


def test_preparation_requires_copy_permission_and_publishes_exact_plan_without_starting(plan, tmp_path, monkeypatch):
    root = tmp_path / free.INVOCATION
    execution = "a" * 40
    monkeypatch.setattr(preparation, "invocation_root", lambda: root)
    monkeypatch.setattr(previous, "ANCHOR", tmp_path)
    monkeypatch.setattr(previous, "clean_execution", lambda sha: None)
    monkeypatch.setattr(previous, "approved_baseline", lambda: (plan, {"old": "inventory"}))
    monkeypatch.setattr(previous, "rebound_inventory", lambda *args, **kwargs: {"new": "inventory"})
    monkeypatch.setattr(preparation, "_verify_inventory", lambda *args: 20)
    monkeypatch.setattr(free.FreeInputVoicePlan, "verify_pins", lambda self: self.verify_reference())

    def rebind(baseline, *, root, **pins):
        assert free.SCOPE_PATH in pins["required_repository_pins"]
        launch = replace(baseline.launch, work_root=str(root / "runtime"), output_root=str(root / "chat/audio"))
        return gate.TrialPlan(launch, str(root), (), baseline.gpu_record)

    def copy(source, target):
        source.verify()
        copyfile(source.path, target)
        return replace(source, path=str(target)), None

    class Privacy:
        def __init__(self, *, strict_release):
            assert strict_release is True

        @contextmanager
        def fresh_directory(self, path):
            path.mkdir()
            yield path

        def check(self, path, *, directory):
            assert Path(path).is_file() and directory is False

    monkeypatch.setattr(previous, "rebound_tts", rebind)
    monkeypatch.setattr(previous, "copy_reference", copy)
    monkeypatch.setattr(preparation, "WindowsPrivacy", Privacy)
    options = dict(device_id_hex=plan.device_id_hex, keep_until="after_review")
    with pytest.raises(TtsWorkerError, match="s49_preparation_not_authorized"):
        preparation.prepare_execution(execution, plan.reference_file, reference_copy_approved=False, **options)
    with pytest.raises(TtsWorkerError, match="s49_output_mismatch"):
        preparation.prepare_execution(execution, plan.reference_file, reference_copy_approved=True,
                                      **dict(options, device_id_hex="02"))
    with pytest.raises(TtsWorkerError, match="s49_reference_a_unconfirmed"):
        preparation.prepare_execution(execution, replace(plan.reference_file, sha256="0" * 64),
                                      reference_copy_approved=True, **options)
    binding = preparation.prepare_execution(execution, plan.reference_file, reference_copy_approved=True, **options)
    assert not root.exists()
    new_plan, version = preparation.load_prepared_plan(binding.sha256)
    assert type(new_plan) is free.FreeInputVoicePlan and version == execution
    assert new_plan.reference_file.sha256 == plan.reference_file.sha256
    assert new_plan.reference_file.path != plan.reference_file.path
    new_plan.verify_reference_a()
    new_plan.verify_rights()
    with pytest.raises(TtsWorkerError, match="s49_preparation_binding"):
        preparation.load_prepared_plan("0" * 64)
    with pytest.raises(TtsWorkerError, match="s11_trial_consumed"):
        preparation.prepare_execution(execution, plan.reference_file, reference_copy_approved=True, **options)
