from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
from types import SimpleNamespace
import wave

import pytest

from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.reference_audio import DIRECTORY
from app.normal.storage import NormalStore, NormalTarget
from app.normal.tts_worker import TtsWorkerError
from app.s11 import free_input_voice_gate, gate, s51_daily_launch_gate as s51
from app.s11.entry import child_session
from app.s11.s50_daily_voice_gate import S50DailyVoiceLanePlan
from app.s11.s51_daily_launch_ledger import S51DailyLaunchLedger


def _pin(path):
    raw = path.read_bytes()
    return gate.FilePin(str(path), len(raw), sha256(raw).hexdigest())


@pytest.fixture
def trial(tmp_path, monkeypatch):
    day = s51.jst_day()
    scope = gate.decode(gate.read_bounded(Path(__file__).resolve().parents[1] / s51.SCOPE_PATH))
    root = tmp_path / "outputs" / s51.invocation_name(day, "1" * 12)
    private = root.with_name(root.name + "-inputs")
    evidence = root / "evidence"
    for directory in (private, root / "workers", evidence):
        directory.mkdir(parents=True)
    target = NormalTarget.prepare(root / "chat", create=True)
    character = "s51-synthetic"
    store = NormalStore(target, characters=((character, "Synthetic", ""),))
    try:
        store.open()
    finally:
        assert store.close()
    chat = target.root
    (chat / "audio").mkdir()
    (chat / DIRECTORY).mkdir()

    wav = private / "reference-a.wav"
    with wave.open(str(wav), "wb") as output:
        output.setparams((1, 2, 24000, 0, "NONE", ""))
        output.writeframes(b"\x00\x00" * 120)
    (chat / DIRECTORY / f"{character}.wav").write_bytes(wav.read_bytes())
    reference = _pin(wav)
    rights = private / "reference-a.rights.json"
    gate.write_once(rights, dict(reference_sha256=reference.sha256, permission_confirmed=True,
                                 scope=s51.S51DailyLaunchLanePlan.reference_scope, keep_until="after_review"))
    prior = tmp_path / s51.S48_SCOPE_PATH
    prior.parent.mkdir()
    gate.write_once(prior, dict(schema="puella-s48-output-recovery-pilot-fixed-plan-v1",
                                 reference=dict(character_id=character, source=reference.record()),
                                 output=dict(device_id_hex="ab")))
    prior_pin = _pin(prior)
    monkeypatch.setattr(free_input_voice_gate, "S48_SCOPE_SHA256", prior_pin.sha256)

    execution = tmp_path / "checkout"
    scope_path = execution / s51.SCOPE_PATH
    scope_path.parent.mkdir(parents=True)
    scope["source"]["reviewed_scope_sha256"] = prior_pin.sha256
    gate.write_once(scope_path, scope)
    scope_pin = _pin(scope_path)
    monkeypatch.setattr(s51, "SCOPE_SHA256", scope_pin.sha256)
    monkeypatch.setattr(s51, "_repository", lambda: execution)
    monkeypatch.setattr(s51, "os", SimpleNamespace(name="nt", getpid=os.getpid))
    monkeypatch.setattr(s51.S51DailyLaunchLanePlan, "verify_pins", s51.S51DailyLaunchLanePlan.verify_scope)
    monkeypatch.setattr(s51.S51DailyLaunchSession, "_create_root", gate.TrialSession._create_root)

    plans = []
    approvals = []
    for lane, (_, _, (clip,)) in s51.LANES.items():
        work = root / "workers" / lane
        spec = replace(synthetic_launch_spec(output_root=chat / "audio"), work_root=str(work / "runtime"))
        descriptor = s51.S51DailyLaunchDescriptor(
            spec, str(work), (), dict(name="test", uuid="test", pci_bus_id="test"))
        reply = s51._projection(scope["phases"][clip - 1])
        plan = s51.S51DailyLaunchLanePlan(
            descriptor, "ab", disable_debug_heap=True,
            reference_file=reference, rights_record=_pin(rights), inventory=scope_pin,
            parent_python=str(tmp_path / ".venv/Scripts/python.exe"), scope_file=scope_pin,
            scope_sha256=scope_pin.sha256, lane=lane, character=character,
            clip_hashes=(s51._digest(reply.speech[0]),), store_id=target.store_id)
        plans.append(plan)
        approvals.append(s51.ApprovedS51DailyLaunchLane(
            "1" * 40, plan.fingerprint, day, True, True, True, True, True, True, True, True,
            scope_sha256=scope_pin.sha256, daily_voice_approved=True,
            reference_permission_reviewed=True, retention_confirmed=True))
    return SimpleNamespace(root=root, evidence=evidence, scope=scope, plans=plans, approvals=approvals,
                           deadline=1100.0, clock=lambda: 100.0)


def _proof(trial, launch):
    plan = trial.plans[launch - 1]
    approval = trial.approvals[launch - 1]
    return dict(schema=s51.GUI_SCHEMA, execution_sha=approval.execution_sha, scope_sha256=plan.scope_sha256,
                bundle_sha256="e" * 64, launch=launch, deadline=trial.deadline, slot=str(launch) * 32,
                approved_on=approval.approved_on.isoformat(), lane_fingerprints=[plan.fingerprint],
                conditions=dict.fromkeys(s51.GUI_CONDITIONS, True))


def _write_gui(trial, launch):
    proof = _proof(trial, launch)
    gate.write_once(trial.evidence / f"gui-authority-{launch}.json", proof)
    gate.write_once(trial.evidence / f"gui-started-{launch}.json",
                    dict(slot=proof["slot"], deadline=proof["deadline"], pid=os.getpid()))
    return proof


def _write_saved(trial, index, **changes):
    plan = trial.plans[0]
    reply = s51._projection(trial.scope["phases"][index - 1])
    receipt = dict(scope_sha256=plan.scope_sha256, store_id=plan.store_id, index=index, seq=index, character="A",
                   conversation_id="c" * 32, turn_id=f"{index:032x}", generation=f"{index + 10:032x}",
                   full_sha256=s51._digest(reply.text), speech_sha256=s51._digest(reply.speech[0]))
    gate.write_once(trial.evidence / f"saved-{index}.json", dict(receipt, **changes))
    return reply


def _ledger(trial):
    return S51DailyLaunchLedger(trial.root, trial.plans[0].scope_sha256, clock=trial.clock)


def _gui_ledger(trial, launch):
    ledger = _ledger(trial)
    ledger.admit_gui(launch=launch, deadline=trial.deadline)
    return ledger


def test_s51_native_scope_keeps_the_date_store_device_and_s50_separate(trial):
    plan, second = trial.plans
    approval = trial.approvals[0]
    for lane, lane_approval in zip(trial.plans, trial.approvals, strict=True):
        assert s51.S51DailyLaunchLanePlan.from_record(lane.record()).fingerprint == lane.fingerprint
        s51.check_s51_daily_launch_fields(lane, lane_approval)
        with pytest.raises(TtsWorkerError):
            S50DailyVoiceLanePlan.from_record(lane.record())
    with pytest.raises(TtsWorkerError, match="s51_approval_day_changed"):
        s51.check_s51_daily_launch_fields(plan, replace(approval, approved_on=approval.approved_on - timedelta(days=1)))
    with pytest.raises(TtsWorkerError, match="s51_store_mismatch"):
        replace(plan, store_id="f" * 32).verify_scope()
    with pytest.raises(TtsWorkerError, match="s51_scope_mismatch"):
        replace(second, device_id_hex="cd").verify_scope()


@pytest.mark.parametrize("fault", [None, "missing_first_save", "wrong_gui_pid", "wrong_store", "old_main"])
def test_s51_native_child_validates_bound_gui_and_saved_turn_before_generation(trial, monkeypatch, fault):
    plan = trial.plans[0]
    supervisor = _ledger(trial)
    supervisor.begin_launch(1, deadline=trial.deadline)
    ledger = _gui_ledger(trial, 1)
    ledger.reserve("post", 1)
    if fault != "missing_first_save":
        _write_saved(trial, 1)
    ledger.reserve("native", 2, lane_sha256=plan.fingerprint)
    _write_gui(trial, 1)

    class FakeAuthority:
        failure = None

        def check(self):
            ledger.check()

        def reserve_generation(self, clip, frame, receipt):
            ledger.reserve("generate", clip, frame_sha256=receipt["frame_sha256"])

    authority = FakeAuthority()
    authority.ledger = ledger
    parent = s51.S51DailyLaunchSession(plan, live=True, clock=trial.clock, authority=authority)
    parent.attach_parent(trial.approvals[0], supervisor.deadline)
    monkeypatch.setattr(parent, "hold_inputs", lambda: None)
    parent.release_inputs = lambda: None
    if fault == "wrong_gui_pid":
        started = trial.evidence / "gui-started-1.json"
        record = gate.decode(started.read_bytes())
        started.write_bytes(canonical(dict(record, pid=os.getpid() + 1)) + b"\n")
    frame = canonical(parent.proof) + b"\n"
    if fault in ("wrong_gui_pid", "missing_first_save"):
        with pytest.raises(TtsWorkerError):
            child_session(BytesIO(frame), clock=trial.clock, today=trial.approvals[0].approved_on)
        assert not (trial.evidence / "ledger/native-admit-2").exists()
        return
    child = child_session(BytesIO(frame), clock=trial.clock, today=trial.approvals[0].approved_on)
    assert type(child) is s51.S51DailyLaunchSession
    common = dict(runtime_generation="test", character_session_id=plan.character_id)
    setup = (
        dict(type="preload", id="1" * 32, output_dir=plan.launch.output_root, character_session_mode="explicit"),
        dict(type="claim_character", id="2" * 32, character_voice=dict(kind="base"), **common),
        dict(type="prepare_voice", id="3" * 32, reference=plan.reference, **common),
    )
    for item in setup:
        parent.phase(item)
        child.phase(item, side="child")
    parent.observe_reply(setup[-1], dict(id=setup[-1]["id"], runtime_generation="test",
                                        prepared_voice_id="a" * 32, reference_revision="b" * 64, cache_hit=False))
    ledger.reserve("post", 2)
    changes = {"wrong_store": dict(store_id="f" * 32), "old_main": dict(conversation_id="a" * 32)}
    reply = _write_saved(trial, 2, **changes.get(fault, {}))
    output = Path(plan.launch.output_root) / ("a" * 32) / ("b" * 32 + ".wav")
    generate = dict(type="generate", id="4" * 32, text=reply.speech[0], settings=plan.settings,
                    output_path=str(output), prepared_voice_id="a" * 32, **common)
    if fault:
        with pytest.raises(TtsWorkerError, match="s51_saved_turn_mismatch"):
            parent.phase(generate)
        assert ledger.counts()["synth_attempts"] == 0
    else:
        parent.phase(generate)
        child.phase(generate, side="child")
        assert ledger.counts()["synth_attempts"] == 1
        with pytest.raises(TtsWorkerError):
            child.phase(generate, side="child")


def test_s51_second_native_requires_the_returned_first_gui_for_the_same_store(trial):
    first, second = (_write_gui(trial, launch) for launch in (1, 2))
    closure = dict.fromkeys(("storage_closed", "audio_closed", "player_closed", "native_closed",
                             "generated_wavs_absent"), True)
    closure.update(schema=s51.GUI_SCHEMA, launch=1, slot=first["slot"], bundle_sha256=first["bundle_sha256"],
                   scope_sha256=first["scope_sha256"], store_id=trial.plans[0].store_id)
    gate.write_once(trial.evidence / "gui-closed-1.json", closure)
    plan = trial.plans[1]
    approval = trial.approvals[1].record()
    with pytest.raises(TtsWorkerError):
        s51._gui_handoff(plan, approval, second["deadline"])
    gate.write_once(trial.evidence / "gui-returned-1.json", dict(
        slot=first["slot"], returncode=0, closure_sha256=sha256(canonical(closure) + b"\n").hexdigest()))
    assert s51._gui_handoff(plan, approval, second["deadline"])[1] == [plan.fingerprint]


def test_s51_ledger_spends_only_the_two_audio_lanes_and_three_mock_posts(trial):
    supervisor = _ledger(trial)
    for launch, plan in enumerate(trial.plans, 1):
        supervisor.begin_launch(launch, deadline=trial.deadline)
        gui = _gui_ledger(trial, launch)
        clip, = plan.clips
        if launch == 1:
            gui.reserve("post", 1)
        else:
            with pytest.raises(TtsWorkerError, match="s51_ledger_launch"):
                _ledger(trial).observe(launch, deadline=trial.deadline, next_clip=5, lane_sha256=plan.fingerprint)
        gui.reserve("native", clip, lane_sha256=plan.fingerprint)
        native = _ledger(trial)
        native.observe(launch, deadline=trial.deadline, next_clip=clip, lane_sha256=plan.fingerprint)
        witness = dict(frame_sha256=f"{clip:064x}")
        gui.reserve("prepare", clip, **witness)
        native.verify_preparation(clip, **witness)
        gui.reserve("post", clip)
        gui.reserve("generate", clip, **witness)
        native.verify_generation(clip, **witness)
        gui.reserve("play", clip, playback_id=f"{clip:032x}", wav_sha256=f"{clip:064x}")
        gui.finish_launch()
        supervisor.verify_finished(launch)
    assert supervisor.counts() == dict(gui_launches=2, mock_posts=3, native_launches=2,
                                       reference_preparations=2, synth_attempts=2, playback_attempts=2)
    assert [clip for kind, clip, _ in supervisor.admissions() if kind == "post"] == [1, 2, 3]


def test_s51_ledger_blocks_native_before_first_mock_post(trial):
    supervisor = _ledger(trial)
    supervisor.begin_launch(1, deadline=trial.deadline)
    gui = _gui_ledger(trial, 1)
    with pytest.raises(TtsWorkerError, match="s48_ledger_sequence"):
        gui.reserve("native", 2, lane_sha256=trial.plans[0].fingerprint)
    with pytest.raises(TtsWorkerError):
        gui.reserve("post", 1)
    assert supervisor.counts()["native_launches"] == 0
