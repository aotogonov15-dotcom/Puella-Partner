from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import os
import wave

import pytest

from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.reference_audio import DIRECTORY
from app.normal.tts_worker import TtsWorkerError
from app.s11 import free_input_voice_gate, gate, s50_daily_voice_gate as s50
from app.s11.daily_voice_gate import DailyVoiceLanePlan
from app.s11.entry import child_session
from app.s11.output_recovery_gate import OutputRecoveryLanePlan
from app.s11.s50_daily_voice_ledger import S50DailyVoiceLedger


def _pin(path):
    raw = path.read_bytes()
    return gate.FilePin(str(path), len(raw), sha256(raw).hexdigest())


@pytest.fixture
def lanes(tmp_path, monkeypatch):
    root = tmp_path / "outputs" / s50.INVOCATION
    private = root.with_name(root.name + "-inputs")
    chat = root / "chat"
    evidence = root / "evidence"
    for directory in (private, chat / "audio", chat / DIRECTORY, root / "workers", evidence):
        directory.mkdir(parents=True)
    wav = private / "reference-a.wav"
    character = "s50-synthetic"
    with wave.open(str(wav), "wb") as output:
        output.setparams((1, 2, 24000, 0, "NONE", ""))
        output.writeframes(b"\x00\x00" * 120)
    (chat / DIRECTORY / f"{character}.wav").write_bytes(wav.read_bytes())
    reference = _pin(wav)
    rights = private / "reference-a.rights.json"
    gate.write_once(rights, dict(reference_sha256=reference.sha256, permission_confirmed=True,
                                 scope=s50.S50DailyVoiceLanePlan.reference_scope, keep_until="after_review"))
    prior = tmp_path / s50.S48_SCOPE_PATH
    prior.parent.mkdir()
    gate.write_once(prior, dict(schema="puella-s48-output-recovery-pilot-fixed-plan-v1",
                                 reference=dict(character_id=character, source=reference.record()),
                                 output=dict(device_id_hex="ab")))
    prior_pin = _pin(prior)
    monkeypatch.setattr(free_input_voice_gate, "S48_SCOPE_SHA256", prior_pin.sha256)

    phases = [dict(index=clip, launch=1 if clip < 3 else 2,
                   audio_action=s50._AUDIO_ACTIONS.get(clip, "silent"),
                   segments=[dict(kind="speech", text=f"試験{clip}です。")]) for clip in range(1, 6)]
    scope_path = tmp_path / s50.SCOPE_PATH
    scope_path.parent.mkdir()
    gate.write_once(scope_path, dict(
        schema="puella-s50-daily-voice-pilot-conditions-v1", execution_authority=False,
        prepared_on_jst=s50.jst_day().isoformat(), output=dict(device_id_hex="ab"),
        paths={key: folder.relative_to(tmp_path).as_posix()
               for key, folder in (("run_root", root), ("data", chat), ("evidence", evidence))},
        phases=phases, limits=dict(clip_utf8_bytes=240), source=dict(
            alias="A", reviewed_scope=s50.S48_SCOPE_PATH, reviewed_scope_sha256=prior_pin.sha256,
            sha256=reference.sha256, bytes=reference.bytes)))
    scope_pin = _pin(scope_path)
    monkeypatch.setattr(s50, "SCOPE_SHA256", scope_pin.sha256)
    monkeypatch.setattr(s50, "os", SimpleNamespace(name="nt", getpid=os.getpid))
    monkeypatch.setattr(s50.S50DailyVoiceLanePlan, "verify_pins", s50.S50DailyVoiceLanePlan.verify_scope)
    monkeypatch.setattr(s50.S50DailyVoiceSession, "_create_root", gate.TrialSession._create_root)

    plans = []
    approvals = []
    for lane, (_, _, (clip,)) in s50.LANES.items():
        work = root / "workers" / lane
        spec = replace(synthetic_launch_spec(output_root=chat / "audio"), work_root=str(work / "runtime"))
        descriptor = s50.S50DailyVoiceDescriptor(
            spec, str(work), (), dict(name="test", uuid="test", pci_bus_id="test"))
        reply = s50._projection(phases[clip - 1])
        plan = s50.S50DailyVoiceLanePlan(
            descriptor, "ab", disable_debug_heap=True,
            reference_file=reference, rights_record=_pin(rights), inventory=scope_pin,
            parent_python=spec.interpreter, scope_file=scope_pin, scope_sha256=scope_pin.sha256,
            lane=lane, character=character, clip_hashes=(s50._digest(reply.speech[0]),))
        plans.append(plan)
        approvals.append(s50.ApprovedS50DailyVoiceLane(
            "1" * 40, plan.fingerprint, s50.jst_day(), True, True, True, True, True, True, True, True,
            scope_sha256=scope_pin.sha256, daily_voice_approved=True,
            reference_permission_reviewed=True, retention_confirmed=True))
    return root, plans, approvals


def _proof(plan, plans, approval, launch):
    return dict(schema=s50.GUI_SCHEMA, execution_sha=approval.execution_sha, scope_sha256=plan.scope_sha256,
                bundle_sha256="e" * 64, launch=launch, deadline=1100.0, slot=str(launch) * 32,
                approved_on=approval.approved_on.isoformat(), lane_fingerprints=[
                    item.fingerprint for item in plans if item.launch_number == launch],
                conditions=dict.fromkeys(s50.GUI_CONDITIONS, True))


def _write_gui(evidence, proof):
    launch = proof["launch"]
    gate.write_once(evidence / f"gui-authority-{launch}.json", proof)
    gate.write_once(evidence / f"gui-started-{launch}.json",
                    dict(slot=proof["slot"], deadline=proof["deadline"], pid=os.getpid()))


def test_scope_and_lane_types_are_disjoint(lanes):
    _, plans, approvals = lanes
    for plan, approval in zip(plans, approvals, strict=True):
        assert s50.S50DailyVoiceLanePlan.from_record(plan.record()).record() == plan.record()
        s50.check_s50_daily_voice_fields(plan, approval)
        with pytest.raises(TtsWorkerError):
            DailyVoiceLanePlan.from_record(plan.record())
        with pytest.raises(TtsWorkerError):
            OutputRecoveryLanePlan.from_record(plan.record())
    with pytest.raises(TtsWorkerError, match="s50_scope_mismatch"):
        replace(plans[0], character="other-character").verify_scope()
    with pytest.raises(TtsWorkerError, match="s50_scope_mismatch"):
        replace(plans[0], clip_hashes=plans[1].clip_hashes).verify_scope()


@pytest.mark.parametrize("bad_prepare", [None, "unreserved", "changed"])
def test_child_checks_native_then_preparation_then_generation(lanes, monkeypatch, bad_prepare):
    root, plans, approvals = lanes
    plan = plans[0]
    clock = lambda: 100.0
    supervisor = S50DailyVoiceLedger(root, plan.scope_sha256, clock=clock)
    supervisor.begin_launch(1, deadline=1100.0)
    ledger = S50DailyVoiceLedger(root, plan.scope_sha256, clock=clock)
    ledger.admit_gui(launch=1, deadline=supervisor.deadline)
    ledger.reserve("post", 1)
    ledger.reserve("native", 2, lane_sha256=plan.fingerprint)
    _write_gui(root / "evidence", _proof(plan, plans, approvals[0], 1))

    class FakeAuthority:
        failure = None

        def __init__(self):
            self.ledger = ledger

        def check(self):
            self.ledger.check()

        def reserve_generation(self, clip, frame, receipt):
            self.ledger.reserve("generate", clip, frame_sha256=receipt["frame_sha256"])

    parent = s50.S50DailyVoiceSession(plan, live=True, clock=clock, authority=FakeAuthority())
    parent.attach_parent(approvals[0], supervisor.deadline)
    monkeypatch.setattr(parent, "hold_inputs", lambda: None)
    parent.release_inputs = lambda: None
    child = child_session(BytesIO(canonical(parent.proof) + b"\n"), clock=clock, today=s50.jst_day())
    assert type(child) is s50.S50DailyVoiceSession
    common = dict(runtime_generation="test", character_session_id=plan.character_id)
    setup = (
        dict(type="preload", id="1" * 32, output_dir=plan.launch.output_root, character_session_mode="explicit"),
        dict(type="claim_character", id="2" * 32, character_voice=dict(kind="base"), **common),
    )
    for frame in setup:
        parent.phase(frame)
        child.phase(frame, side="child")
    prepare = dict(type="prepare_voice", id="3" * 32, reference=plan.reference, **common)
    if bad_prepare == "unreserved":
        monkeypatch.setattr(ledger, "reserve", lambda *args, **kwargs: None)
    parent.phase(prepare)
    if bad_prepare:
        wrong = dict(prepare, id="4" * 32) if bad_prepare == "changed" else prepare
        with pytest.raises(TtsWorkerError):
            child.phase(wrong, side="child")
        assert child.counts["prepare_voice"] == 0
        assert ledger.counts()["reference_preparations"] == int(bad_prepare == "changed")
        return
    child.phase(prepare, side="child")
    parent.observe_reply(prepare, dict(id=prepare["id"], runtime_generation="test",
                                     prepared_voice_id="a" * 32, reference_revision="b" * 64, cache_hit=False))
    ledger.reserve("post", 2)
    speech = s50._projection(plan.verify_scope()["phases"][1])
    gate.write_once(root / "evidence/saved-2.json", dict(
        scope_sha256=plan.scope_sha256, index=2, character="A", conversation_id="c" * 32, turn_id="d" * 32,
        generation="e" * 32, seq=2, full_sha256=s50._digest(speech.text), speech_sha256=s50._digest(speech.speech[0])))
    output = Path(plan.launch.output_root) / ("a" * 32) / ("b" * 32 + ".wav")
    generate = dict(type="generate", id="4" * 32, text=speech.speech[0], settings=plan.settings,
                    output_path=str(output), prepared_voice_id="a" * 32, **common)
    parent.phase(generate)
    child.phase(generate, side="child")
    assert ledger.counts()["reference_preparations"] == ledger.counts()["synth_attempts"] == 1
    with pytest.raises(TtsWorkerError):
        child.phase(generate, side="child")
    assert child.counts["generate"] == 1


def test_second_launch_requires_matching_prior_closure_and_process_exit(lanes):
    from scripts.s50_daily_voice_pilot import _closure_record

    root, plans, approvals = lanes
    evidence = root / "evidence"
    first = _proof(plans[0], plans, approvals[0], 1)
    second = _proof(plans[1], plans, approvals[1], 2)
    for proof in (first, second):
        _write_gui(evidence, proof)
    closure = _closure_record(dict.fromkeys(("storage_closed", "audio_closed", "player_closed",
                                             "native_closed", "generated_wavs_absent"), True), first)
    gate.write_once(evidence / "gui-closed-1.json", closure)
    with pytest.raises(TtsWorkerError):
        s50._gui_handoff(plans[1], approvals[1].record(), second["deadline"])
    gate.write_once(evidence / "gui-returned-1.json", dict(
        slot=first["slot"], returncode=0, closure_sha256=sha256(canonical(closure) + b"\n").hexdigest()))
    _, fingerprints = s50._gui_handoff(plans[1], approvals[1].record(), second["deadline"])
    assert fingerprints == [plan.fingerprint for plan in plans[1:]]


def test_closed_native_lane_can_be_verified_during_cleanup_reserve(lanes, monkeypatch):
    root, plans, approvals = lanes
    first = plans[0]
    now = [1.0]
    clock = lambda: now[0]
    supervisor, gui, native = (S50DailyVoiceLedger(root, first.scope_sha256, clock=clock) for _ in range(3))
    supervisor.begin_launch(1, deadline=1200)
    gui.admit_gui(launch=1, deadline=1200)
    gui.reserve("post", 1)
    gui.reserve("native", 2, lane_sha256=first.fingerprint)
    native.observe(1, deadline=1200, next_clip=2, lane_sha256=first.fingerprint)
    gui.reserve("prepare", 2, frame_sha256="1" * 64)
    native.verify_preparation(2, frame_sha256="1" * 64)
    gui.reserve("post", 2)
    gui.reserve("generate", 2, frame_sha256="2" * 64)
    native.verify_generation(2, frame_sha256="2" * 64)
    gui.reserve("play", 2, playback_id="3" * 32, wav_sha256="4" * 64)

    authority = s50.S50DailyVoiceNativeAuthority((first,), (approvals[0],), gui, 1,
                                                lambda *_: None, None, clock=clock)
    monkeypatch.setattr(gate, "_active", authority)
    proof = {"lane": first.lane, "closed": True}
    authority._sessions.append(SimpleNamespace(plan=first, closed=True, return_evidence=lambda: proof,
                                               _read=lambda _: proof))
    now[0] = 1081.0
    assert authority.verify_completed() == (first.lane,)
    gui.finish_launch()
    supervisor.verify_finished(1)
    with pytest.raises(TtsWorkerError, match="s48_ledger_deadline"):
        supervisor.begin_launch(2, deadline=1200)
