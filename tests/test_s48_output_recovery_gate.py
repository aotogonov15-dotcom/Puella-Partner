from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
from types import SimpleNamespace
import wave

import pytest

from app.llm.structured_reply import project_reply
from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.reference_audio import DIRECTORY
from app.normal.tts_worker import TtsWorkerError
from app.s11 import gate, output_recovery_gate as recovery
from app.s11.daily_voice_gate import DailyVoiceLanePlan
from app.s11.entry import child_session
from app.s11.gui_gate import GuiPlaybackPlan, _gui_trial_latch
from app.s11.output_recovery_ledger import OutputRecoveryLedger


def _digest(value):
    return sha256(canonical(value)).hexdigest()


def _pin(path):
    raw = path.read_bytes()
    return gate.FilePin(str(path), len(raw), sha256(raw).hexdigest())


def _wav(path):
    path.parent.mkdir(exist_ok=True, parents=True)
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, 24000, 0, "NONE", ""))
        output.writeframes(b"\x00\x00" * 120)
    return _pin(path)


@pytest.fixture
def lane_group(tmp_path, monkeypatch):
    root = tmp_path / "outputs" / recovery.INVOCATION
    evidence = root / "evidence"
    workers = root / "workers"
    private = root.with_name(root.name + "-inputs")
    evidence.mkdir(parents=True)
    workers.mkdir()
    chat = root / "chat"
    (chat / "audio").mkdir(parents=True)
    voice = _wav(private / "reference-a.wav")
    _wav(chat / DIRECTORY / "s1-akari.wav")
    rights = private / "reference-a.rights.json"
    gate.write_once(rights, dict(reference_sha256=voice.sha256, permission_confirmed=True,
                                 scope=recovery.OutputRecoveryLanePlan.reference_scope, keep_until="after_review"))
    phases = [dict(step=clip, synth_attempts=int(clip != 2), playback_attempts=int(clip != 2), segments=[
        dict(kind="narration", text="記録します。"), dict(kind="speech", text=f"第{clip}段階です。")])
        for clip in (1, 2, 3)]
    scope = dict(schema="puella-s48-output-recovery-pilot-fixed-plan-v1", execution_authority=False,
                 paths=dict(run_root=str(root), worker_root=str(workers), normal_store=str(chat),
                            evidence=str(evidence), private_reference_input=voice.path),
                 output=dict(device_id_hex="ab", application_gain=0.05),
                 reference=dict(scope=recovery.OutputRecoveryLanePlan.reference_scope, character_id="s1-akari",
                                source=dict(sha256=voice.sha256, bytes=voice.bytes)), phases=phases)
    scope_path = tmp_path / recovery.SCOPE_PATH
    scope_path.parent.mkdir(parents=True)
    gate.write_once(scope_path, scope)
    scope_pin = _pin(scope_path)
    monkeypatch.setattr(recovery, "SCOPE_SHA256", scope_pin.sha256)
    monkeypatch.setattr(recovery, "os", SimpleNamespace(name="nt", getpid=os.getpid))
    monkeypatch.setattr(recovery.OutputRecoveryLanePlan, "verify_pins", recovery.OutputRecoveryLanePlan.verify_scope)
    monkeypatch.setattr(recovery.OutputRecoverySession, "_create_root", gate.TrialSession._create_root)
    monkeypatch.setattr(gate, "_active", None)
    monkeypatch.setattr(gate, "_spent", False)
    plans, approvals, replies = [], [], []
    clock = lambda: 100.0
    for lane, (_, _, (clip,)) in recovery.LANES.items():
        lane_root = workers / lane
        launch = synthetic_launch_spec(output_root=chat / "audio")
        launch = replace(launch, work_root=str(lane_root / "runtime"))
        tts = recovery.OutputRecoveryDescriptor(launch, str(lane_root), (), dict(name="model", uuid="gpu", pci_bus_id="0"))
        reply = project_reply(canonical(dict(segments=phases[clip - 1]["segments"])).decode("utf-8"))
        plan = recovery.OutputRecoveryLanePlan(
            tts, "ab", disable_debug_heap=True, reference_file=voice, rights_record=_pin(rights),
            inventory=scope_pin, parent_python=launch.interpreter, scope_file=scope_pin,
            scope_sha256=scope_pin.sha256, lane=lane, character="s1-akari", clip_hashes=(_digest(reply.speech[0]),))
        approvals.append(recovery.ApprovedOutputRecoveryLane(
            "1" * 40, plan.fingerprint, recovery.jst_day(), True, True, True, True, True, True, True, True,
            scope_sha256=scope_pin.sha256, daily_voice_approved=True,
            reference_permission_reviewed=True, retention_confirmed=True))
        plans.append(plan)
        replies.append(reply)
    supervisor = OutputRecoveryLedger(root, scope_pin.sha256, clock=clock)
    supervisor.begin_launch(1, deadline=1100.0)
    ledger = OutputRecoveryLedger(root, scope_pin.sha256, clock=clock)
    ledger.admit_gui(deadline=supervisor.deadline)
    proof = dict(schema=recovery.GUI_SCHEMA, execution_sha=approvals[0].execution_sha,
                 scope_sha256=scope_pin.sha256, bundle_sha256="e" * 64, launch=1,
                 deadline=ledger.deadline, slot="a" * 32, approved_on=approvals[0].approved_on.isoformat(),
                 lane_fingerprints=[plan.fingerprint for plan in plans], conditions=dict.fromkeys(recovery.GUI_CONDITIONS, True))
    gate.write_once(evidence / "gui-authority-1.json", proof)
    gate.write_once(evidence / "gui-started-1.json", dict(slot=proof["slot"], deadline=ledger.deadline, pid=os.getpid()))
    return root, tuple(plans), tuple(approvals), replies, ledger, clock


def test_scope_and_descriptor_are_disjoint_from_ordinary_and_s47_plans(lane_group):
    _, (first, second), _, _, _, _ = lane_group
    assert (first.clips, second.clips) == ((1,), (3,))
    for plan in first, second:
        assert recovery.OutputRecoveryLanePlan.from_record(plan.record()).record() == plan.record()
        assert plan.verify_scope()["execution_authority"] is False
    with pytest.raises(TtsWorkerError):
        GuiPlaybackPlan(first.tts, "ab")
    with pytest.raises(TtsWorkerError):
        DailyVoiceLanePlan.from_record(first.record())
    with pytest.raises(TtsWorkerError, match="s48_scope_mismatch"):
        replace(first, clip_hashes=second.clip_hashes).verify_scope()


def _frames(plan, speech):
    common = dict(runtime_generation="synthetic", character_session_id=plan.character_id)
    output = Path(plan.launch.output_root) / ("a" * 32) / ("b" * 32 + ".wav")
    return (
        dict(type="preload", id="1" * 32, output_dir=plan.launch.output_root, character_session_mode="explicit"),
        dict(type="claim_character", id="2" * 32, character_voice=dict(kind="base"), **common),
        dict(type="prepare_voice", id="3" * 32, reference=plan.reference, **common),
        dict(type="generate", id="4" * 32, text=speech, settings=plan.settings, output_path=str(output),
             prepared_voice_id="c" * 32, **common),
    )


@pytest.mark.parametrize("fault", [None, "missing-native", "missing-synthesis", "changed-save"])
def test_child_requires_exact_limited_native_and_synthesis_reservations(lane_group, fault):
    root, (plan, _), (approval, _), (reply, _), ledger, clock = lane_group
    if fault != "missing-native":
        ledger.reserve("native", 1, lane_sha256=plan.fingerprint)
    parent = recovery.OutputRecoverySession(plan, live=True, clock=clock)
    parent.attach_parent(approval, ledger.deadline)
    parent.release_inputs = lambda: None
    proof = BytesIO(canonical(parent.proof) + b"\n")
    if fault == "missing-native":
        with pytest.raises(TtsWorkerError, match="s48_ledger_sequence"):
            child_session(proof, clock=clock, today=recovery.jst_day())
        assert ledger.counts()["native_launches"] == 0
        return
    child = child_session(proof, clock=clock, today=recovery.jst_day())
    assert type(child) is recovery.OutputRecoverySession
    frames = _frames(plan, reply.speech[0])
    for frame in frames[:3]:
        parent.phase(frame)
        child.phase(frame, side="child")
    parent.observe_reply(frames[2], dict(id="3" * 32, runtime_generation="synthetic",
                                        prepared_voice_id="c" * 32, reference_revision="d" * 64, cache_hit=False))
    saved = root / "evidence" / "saved-1.json"
    receipt = dict(scope_sha256=plan.scope_sha256, index=1, character="A", conversation_id="a" * 32,
                   turn_id="b" * 32, generation="c" * 32, seq=1,
                   full_sha256=_digest(reply.text), speech_sha256=_digest(reply.speech[0]))
    gate.write_once(saved, receipt)
    ledger.reserve("post", 1)
    generate = frames[3]
    parent.phase(generate)
    if fault != "missing-synthesis":
        ledger.reserve("generate", 1, frame_sha256=_digest(generate))
    if fault == "changed-save":
        saved.write_bytes(canonical(dict(receipt, full_sha256="d" * 64)) + b"\n")
    if fault:
        with pytest.raises(TtsWorkerError, match="s48_ledger_sequence|s48_saved_turn_mismatch"):
            child.phase(generate, side="child")
        assert child.counts["generate"] == 0
    else:
        child.phase(generate, side="child")
        assert child.counts["generate"] == 1
        assert ledger.counts()["synth_attempts"] == 1


def test_phase_three_native_not_reserved_until_exact_return(lane_group):
    root, plans, approvals, _, ledger, clock = lane_group
    first, second = plans
    ledger.reserve("native", 1, lane_sha256=first.fingerprint)
    observer = OutputRecoveryLedger(root, first.scope_sha256, clock=clock)
    observer.observe(1, deadline=ledger.deadline, next_clip=1, lane_sha256=first.fingerprint)
    ledger.reserve("post", 1)
    ledger.reserve("generate", 1, frame_sha256="a" * 64)
    observer.verify_generation(1, frame_sha256="a" * 64)
    ledger.reserve("play", 1, playback_id="b" * 32, wav_sha256="c" * 64)
    ledger.reserve("post", 2)
    with _gui_trial_latch(lambda: recovery.OutputRecoveryNativeAuthority(
            plans, approvals, ledger, 1, lambda *_: None, None, clock=clock)) as authority:
        session = recovery.OutputRecoverySession(first, live=True, clock=clock, authority=authority)
        authority._sessions.append(session)
        # A vacant current slot alone cannot establish that the old process returned.
        with pytest.raises(TtsWorkerError, match="s47_native_lane_return_unconfirmed"):
            authority.peer_factory(first.launch)
    assert ledger.counts()["native_launches"] == 1
    assert not Path(second.root).exists()
