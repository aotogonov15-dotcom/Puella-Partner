from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
from types import SimpleNamespace
import wave

import pytest

from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.tts_worker import TtsWorkerError
from app.s11 import daily_voice_gate as daily, gate
from app.s11.daily_voice_ledger import DailyVoiceLedger
from app.s11.entry import child_session
from app.s11.finalization import _OLD_PHASES, _PHASES
from app.s11.gui_gate import GuiPlaybackPlan, _gui_trial_latch


def _wav(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, 24000, 0, "NONE", ""))
        output.writeframes(b"\x00\x00" * 120)
    return _pin(path)


def _pin(path):
    data = path.read_bytes()
    return gate.FilePin(str(path), len(data), sha256(data).hexdigest())


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root = tmp_path / "outputs" / daily.INVOCATION
    (root / "evidence").mkdir(parents=True)
    (root / "workers").mkdir()
    (root / "chat/audio").mkdir(parents=True)
    inputs = root.with_name(root.name + "-inputs")
    refs = {}
    for alias in "AB":
        voice = _wav(inputs / (alias + ".wav"))
        rights = inputs / (alias + ".rights.json")
        gate.write_once(rights, dict(reference_sha256=voice.sha256, permission_confirmed=True,
                                     scope=daily.DailyVoiceLanePlan.reference_scope, keep_until="after_review"))
        refs[alias] = voice, _pin(rights)
        _wav(root / "chat" / daily.DIRECTORY / (alias + ".wav"))
    speech = ("音声OFF。", "本人の一文目。", "本人の二文目。", "Bの発話です。", "再開したAです。")
    scope_path = tmp_path / daily.SCOPE_PATH
    scope_path.parent.mkdir()
    scope = dict(schema="puella-s47-pilot-fixed-scope-v1", run_root=str(root), chat_path=str(root / "chat"),
                 evidence_path=str(root / "evidence"), output=dict(device_id_hex="ab", gain=0.05),
                 copies=dict(scope=daily.DailyVoiceLanePlan.reference_scope),
                 references={alias: dict(character_id=alias, bytes=pin.bytes, sha256=pin.sha256)
                             for alias, (pin, _) in refs.items()},
                 mock_turns=[dict(session=1 if index < 4 else 2, character="B" if index == 3 else "A",
                                  expected="action", full=text, segments=[dict(kind="speech", text=text)])
                             for index, text in enumerate(speech)])
    gate.write_once(scope_path, scope)
    scope_pin = _pin(scope_path)
    monkeypatch.setattr(daily, "_repository", lambda: tmp_path)
    monkeypatch.setattr(daily, "SCOPE_SHA256", scope_pin.sha256)
    monkeypatch.setattr(daily, "os", SimpleNamespace(name="nt", getpid=os.getpid))
    monkeypatch.setattr(daily.DailyVoiceLanePlan, "verify_pins", daily.DailyVoiceLanePlan.verify_scope)
    monkeypatch.setattr(gate, "_active", None)
    monkeypatch.setattr(gate, "_spent", False)
    monkeypatch.setattr(daily.DailyVoiceSession, "_create_root", gate.TrialSession._create_root)
    plans = {}
    approvals = {}
    for lane, (_, alias, clips) in daily.LANES.items():
        lane_root = root / "workers" / lane
        launch = synthetic_launch_spec(output_root=root / "chat/audio")
        launch = replace(launch, work_root=str(lane_root / "runtime"))
        tts = daily.DailyVoiceDescriptor(launch, str(lane_root), (), dict(name="model", uuid="gpu", pci_bus_id="0"))
        voice, rights = refs[alias]
        plan = daily.DailyVoiceLanePlan(tts, "ab", disable_debug_heap=True,
                                      reference_file=voice, rights_record=rights, inventory=scope_pin,
                                      parent_python=launch.interpreter, scope_file=scope_pin,
                                      scope_sha256=scope_pin.sha256, lane=lane, character=alias,
                                      clip_hashes=tuple(sha256(canonical(speech[clip])).hexdigest() for clip in clips))
        plans[lane] = plan
        approvals[lane] = daily.ApprovedDailyVoiceLane(
            "1" * 40, plan.fingerprint, daily.jst_day(), True, True, True, True, True, True, True, True,
            scope_sha256=scope_pin.sha256, daily_voice_approved=True,
            reference_permission_reviewed=True, retention_confirmed=True)
    return root, plans, approvals, speech


def _gui_handoff(root, plans, approvals, launch, deadline):
    parent = root / "evidence"

    def write(number):
        selected = [lane for lane in plans if lane.startswith(str(number))]
        approval = approvals[selected[0]]
        proof = dict(schema=daily._GUI_SCHEMA, execution_sha=approval.execution_sha,
                     scope_sha256=approval.scope_sha256, bundle_sha256="e" * 64, launch=number,
                     deadline=deadline, slot=str(number) * 32, approved_on=approval.approved_on.isoformat(),
                     lane_fingerprints=[plans[lane].fingerprint for lane in selected],
                     conditions=dict.fromkeys(daily._GUI_CONDITIONS, True))
        gate.write_once(parent / f"gui-authority-{number}.json", proof)
        gate.write_once(parent / f"gui-started-{number}.json", dict(slot=proof["slot"], deadline=deadline, pid=os.getpid()))
        return proof

    if launch == 2:
        previous = write(1)
        closure = parent / "gui-closed-1.json"
        gate.write_once(closure, dict(schema=daily._GUI_SCHEMA, launch=1, slot=previous["slot"],
                                     scope_sha256=previous["scope_sha256"], bundle_sha256=previous["bundle_sha256"],
                                     storage_closed=True, audio_closed=True, player_closed=True, native_closed=True,
                                     generated_wavs_absent=True))
        gate.write_once(parent / "gui-returned-1.json",
                        dict(slot=previous["slot"], returncode=0, closure_sha256=_pin(closure).sha256))
    return write(launch)


def test_descriptor_scope_does_not_widen_legacy_gui(setup):
    _, plans, _, _ = setup
    plan = plans["1-A"]
    assert daily.DailyVoiceLanePlan.from_record(plan.record()).record() == plan.record()
    plan.verify_scope()
    with pytest.raises(TtsWorkerError, match="s27_gui_plan_refused"):
        GuiPlaybackPlan(plan.tts, "ab")
    with pytest.raises(TtsWorkerError):
        gate.TrialPlan.from_record(plan.tts.record())
    with pytest.raises(TtsWorkerError, match="s47_scope_mismatch"):
        replace(plan, clip_hashes=("0" * 64, plan.clip_hashes[1])).verify_scope()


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


@pytest.mark.parametrize("fault", [None, "no-reservation", "removed-save"])
def test_child_requires_exact_parent_generation_and_shared_reservation(setup, fault):
    root, plans, approvals, speech = setup
    plan = plans["1-A"]
    clock = lambda: 100.0
    ledger = DailyVoiceLedger(root, plan.scope_sha256, clock=clock)
    ledger.begin_launch(1, deadline=1100.0)
    _gui_handoff(root, plans, approvals, 1, ledger.deadline)
    parent = daily.DailyVoiceSession(plan, live=True, clock=clock)
    parent.attach_parent(approvals["1-A"], ledger.deadline)
    assert parent.deadline == 700.0
    parent.release_inputs = lambda: None
    child = child_session(BytesIO(canonical(parent.proof) + b"\n"), clock=clock, today=daily.jst_day())
    frames = _frames(plan, speech[1])
    for frame in frames[:3]:
        parent.phase(frame)
        child.phase(frame, side="child")
    parent.observe_reply(frames[2], dict(id="3" * 32, runtime_generation="synthetic",
                                        prepared_voice_id="c" * 32, reference_revision="d" * 64, cache_hit=False))
    generate = frames[3]
    saved = root / "evidence" / "saved-1.json"
    speech_hash = sha256(canonical(speech[1])).hexdigest()
    gate.write_once(saved, dict(scope_sha256=plan.scope_sha256, index=1, character="A", conversation_id="a" * 32,
                               turn_id="b" * 32, generation="c" * 32, seq=2,
                               full_sha256=speech_hash, speech_sha256=speech_hash))
    parent.phase(generate)
    if fault != "no-reservation":
        ledger.reserve("generate", 1, frame_sha256=sha256(canonical(generate)).hexdigest())
    if fault is None:
        child.phase(generate, side="child")
        output = Path(generate["output_path"])
        wav = _wav(output)
        parent.observe_reply(generate, dict(id=generate["id"], ok=True, output_path=str(output), used_seed=1234,
                                            generation_seconds=0.25, runtime_generation="synthetic",
                                            prepared_voice_id="c" * 32, reference_revision="d" * 64,
                                            cached=True, cache_hit=True))
        record = parent._read("reference-generate-1")
        assert record["clip"] == 1 and record["wav_sha256"] == wav.sha256
    else:
        if fault == "removed-save":
            saved.unlink()
        with pytest.raises(TtsWorkerError, match="s47_ledger_sequence|s11_path_refused"):
            child.phase(generate, side="child")
        assert child.failure and child.counts["generate"] == 0


def test_active_latch_blocks_new_lane_after_unconfirmed_close(setup, monkeypatch):
    root, plans, approvals, _ = setup
    first, second = plans["1-A"], plans["1-B"]
    clock = lambda: 100.0
    ledger = DailyVoiceLedger(root, first.scope_sha256, clock=clock)
    ledger.begin_launch(1, deadline=1100.0)
    with _gui_trial_latch(lambda: daily.DailyVoiceNativeAuthority(
            (first, second), (approvals["1-A"], approvals["1-B"]), ledger, 1,
            lambda *_: True, None, clock=clock)) as authority:
        session = daily.DailyVoiceSession(first, live=True, clock=clock, authority=authority)
        authority._sessions.append(session)
        authority._current = session
        gate.require_live(session)
        other = daily.DailyVoiceSession(second, live=True, clock=clock, authority=authority)
        with pytest.raises(TtsWorkerError):
            gate.require_live(other)
        peer = SimpleNamespace(returned=False, historical_close_failure=False)
        authority.record_close(session, peer, normal=True, finalized=True)
        assert authority.failure == "s47_native_lane_return_unconfirmed"
        assert authority.lanes_returned == ()
        with pytest.raises(TtsWorkerError, match="s47_native_stopped"):
            authority.peer_factory(first.launch)
    assert authority.closed and gate._spent


def test_native_generation_refuses_a_different_valid_saved_receipt_before_spending(setup):
    root, plans, approvals, speech = setup
    plan = plans["1-A"]
    clock = lambda: 100.0
    ledger = DailyVoiceLedger(root, plan.scope_sha256, clock=clock)
    ledger.begin_launch(1, deadline=1100.0)
    with _gui_trial_latch(lambda: daily.DailyVoiceNativeAuthority(
            (plan,), (approvals["1-A"],), ledger, 1,
            lambda *_: "1" * 64, None, clock=clock)) as authority:
        frame = _frames(plan, speech[1])[3]
        receipt = dict(output_path_sha256="2" * 64, frame_sha256=sha256(canonical(frame)).hexdigest(),
                       saved_sha256="3" * 64)
        with pytest.raises(TtsWorkerError, match="s47_clip_not_authorized"):
            authority.reserve_generation(1, frame, receipt)
        watcher = DailyVoiceLedger(root, plan.scope_sha256, clock=clock)
        assert watcher.observe(1, next_clip=1) == 1100.0


def test_native_close_evidence_accepts_existing_child_cuda_receipt_shape(setup):
    root, plans, approvals, _ = setup
    plan = plans["2-A"]
    session = daily.DailyVoiceSession(plan, live=True, clock=lambda: 250.0)
    _gui_handoff(root, plans, approvals, 2, 700.0)
    session.attach_parent(approvals["2-A"], 700.0)
    evidence = Path(plan.root) / "evidence"

    def write(name, **values):
        gate.write_once(evidence / (name + ".json"), dict(plan=plan.fingerprint, **values))

    write("parent-shutdown", kind="shutdown")
    write("child-shutdown", kind="shutdown")
    write("reference-generate-4", clip=4)
    session._returned.add(4)
    for index, phase in enumerate(_OLD_PHASES, 1):
        write("child-close-" + phase, schema="puella-s11-child-close-v1", phase=phase, observed_at=300 + index)
    for index, phase in enumerate(_PHASES, 1):
        write("child-finalization-" + phase, schema="puella-s11-finalization-v1", phase=phase,
              observed_at=304 + index, sequence=index)
    member = dict(pid=20, creation=3002, wait=0, exit_event=0)
    returned = dict(direct_returned=True, tree_returned=True, exception_evidence_known=True, exception_count=0,
                    exact_return_available=True, exact_return=dict(job_total=1, members=[member], job_active=0,
                                                                   direct_wait=0, members_omitted=0, direct_pid=20))
    for phase, stamp in (("started", 300), ("shutdown_ack", 301), ("return_wait", 302), ("returned", 308)):
        is_returned = phase == "returned"
        write("native-close-" + phase, schema="puella-s11-native-close-v1", phase=phase, observed_at=stamp,
              failure=None, historical_close_failure=False, backend_allocated=True, shutdown_attempted=phase != "started",
              returned=is_returned, exit_code=0 if is_returned else None, stdout_eof=is_returned,
              stderr_eof=is_returned, writer_complete=True, native=returned if is_returned else {})
    write("worker-debug-heap", schema="puella-s27-worker-debug-heap-v1", debugger_present=True,
          nt_global_flags=0, worker_pid=member["pid"], worker_creation=member["creation"])
    gate.write_once(evidence / "cuda.json", dict(cuda_ordinal=0, uuid="gpu", name="model", major=8, minor=9, bf16=True))
    witness = session.return_evidence()
    assert witness["lane"] == "2-A" and witness["returned_at"] == 308


def test_child_bootstrap_rejects_gui_start_receipt_changed_since_parent_handoff(setup):
    root, plans, approvals, _ = setup
    plan = plans["1-A"]
    clock = lambda: 100.0
    ledger = DailyVoiceLedger(root, plan.scope_sha256, clock=clock)
    ledger.begin_launch(1, deadline=1100.0)
    proof = _gui_handoff(root, plans, approvals, 1, ledger.deadline)
    parent = daily.DailyVoiceSession(plan, live=True, clock=clock)
    parent.attach_parent(approvals["1-A"], ledger.deadline)
    path = root / "evidence" / "gui-started-1.json"
    path.unlink()
    gate.write_once(path, dict(slot=proof["slot"], deadline=ledger.deadline, pid=os.getpid() + 1))
    with pytest.raises(TtsWorkerError, match="s47_native_evidence_mismatch"):
        child_session(BytesIO(canonical(parent.proof) + b"\n"), clock=clock, today=daily.jst_day())
