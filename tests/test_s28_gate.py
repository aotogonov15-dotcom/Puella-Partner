from dataclasses import replace
from datetime import date
from hashlib import sha256
import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.tts_worker import TtsWorkerError
from app.s11 import entry, gate, session_gate


def make_plan(root, **kwargs):
    launch = replace(synthetic_launch_spec(output_root=root / "chat" / "audio"),
                     work_root=str(root / "runtime"))
    tts = gate.TrialPlan(launch, str(root), (), dict(
        name="synthetic-gpu", uuid="synthetic-uuid", pci_bus_id="synthetic-pci"))
    return session_gate.AudioSessionPlan(tts, "01", **kwargs)


@pytest.fixture
def plan(tmp_path):
    return make_plan(tmp_path / "once")


def make_frames(plan):
    return [
        dict(id="preload", type="preload", output_dir=plan.launch.output_root,
             character_session_mode="explicit"),
        dict(id="claim", type="claim_character", runtime_generation="runtime",
             character_session_id=plan.character_id, character_voice={"kind": "base"}),
        *(dict(id=f"generate-{index}", type="generate", runtime_generation="runtime",
               character_session_id=plan.character_id, text=speech,
               output_path=str(Path(plan.launch.output_root) / f"{index}.wav"),
               settings=plan.settings, no_ref=True)
          for index, (_, _, speech) in enumerate(plan.turns, start=1)),
    ]


def start(plan):
    session = session_gate.AudioSession(plan)
    session.initialize()
    session.create_layout()
    frames = make_frames(plan)
    for frame in frames[:2]:
        session.phase(frame)
    return session, frames


def approval(plan, **changes):
    return session_gate.ApprovedAudioSession(**(dict(execution_sha="a" * 40,
        plan_sha256=plan.fingerprint, approved_on=date.today(), sony_personal_risk_accepted=True,
        gpu_metadata_confirmed=True, runtime_inventory_reviewed=True,
        local_runtime_network_trust_accepted=True, independent_review_passed=True,
        real_playback_approved=True, output_device_confirmed=True,
        debug_heap_diagnostics_risk_accepted=True, audio_only_stop_approved=True,
        reopen_approved=True, windows_volume_confirmed=True) | changes))


def test_s28_plan_roundtrip_rejects_drift_and_other_approval(plan):
    read = session_gate.AudioSessionPlan.from_record(plan.record())
    assert read.fingerprint == plan.fingerprint
    assert len(plan.turns) == 3 and plan.user == plan.turns[0][0]
    record = plan.record()
    record["limits"]["generate"] = 4
    with pytest.raises(TtsWorkerError):
        session_gate.AudioSessionPlan.from_record(record)
    from app.s11.gui_gate import GuiPlaybackPlan, validate_gui_approval
    with pytest.raises(TtsWorkerError):
        GuiPlaybackPlan.from_record(plan.record())
    with pytest.raises(TtsWorkerError):
        validate_gui_approval(plan, approval(plan), state_reader=lambda: ("a" * 40, True))


def test_armed_stop_is_bound_to_the_plan_and_a_separate_live_root(parent):
    previous = parent.plan
    armed = replace(previous, armed_stop=True)
    assert armed.fingerprint != previous.fingerprint
    record = armed.record()
    assert session_gate.AudioSessionPlan.from_record(record).armed_stop is True
    record["second_turn_stop"]["delay_ms"] = 0
    with pytest.raises(TtsWorkerError, match="s28_plan_refused"):
        session_gate.AudioSessionPlan.from_record(record)
    with pytest.raises(TtsWorkerError, match="s28_not_authorized"):
        session_gate.check_approval_fields(armed, approval(armed), today=date.today())

    root = Path(previous.root).with_name(session_gate.ARMED_INVOCATION)
    next_plan = make_plan(root, inventory=previous.inventory, parent_python=previous.parent_python, armed_stop=True)
    session_gate.check_approval_fields(next_plan, approval(next_plan), today=date.today())
    with pytest.raises(TtsWorkerError, match="s28_not_authorized"):
        session_gate.check_approval_fields(next_plan, approval(previous), today=date.today())
    unscheduled = replace(next_plan, armed_stop=False)
    with pytest.raises(TtsWorkerError, match="s28_not_authorized"):
        session_gate.check_approval_fields(unscheduled, approval(unscheduled), today=date.today())


@pytest.mark.parametrize("fault", ["not_sent", "unreleased", "out_of_order", "same_output", "expired"])
def test_parent_spends_only_admitted_ordered_turns_latches_fault_and_keeps_shutdown(plan, fault):
    session, frames = start(plan)
    session.sent = 1
    session.phase(frames[2])
    session.sent = 2
    session.released = 1
    candidate = frames[3].copy()
    if fault == "not_sent":
        session.sent = 1
    elif fault == "unreleased":
        session.released = 0
    elif fault == "out_of_order":
        candidate["text"] = frames[4]["text"]
    elif fault == "same_output":
        candidate["output_path"] = frames[2]["output_path"]
    else:
        session.deadline = session.clock()
    with pytest.raises(TtsWorkerError):
        session.phase(candidate)
    assert session.counts["generate"] == 1 and session.failure
    with pytest.raises(TtsWorkerError):
        session.phase(frames[3])
    session.phase(dict(id="parent-close", type="shutdown"))
    assert session.counts["shutdown"] == 1
    assert not (Path(plan.root) / "evidence" / "parent-generate-2.json").exists()


@pytest.fixture
def parent(tmp_path, monkeypatch):
    src = tmp_path / "app" / "s11" / "session_gate.py"
    monkeypatch.setattr(session_gate, "__file__", str(src))
    # The isolated Native child receives the fixed launch environment only.
    monkeypatch.setattr(session_gate, "os", SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(session_gate.AudioSessionPlan, "verify_pins", lambda self: None)
    pin = gate.FilePin(str(tmp_path / "manifest.json"), 1, "f" * 64)
    plan = make_plan(tmp_path / "outputs" / session_gate.INVOCATION,
                     inventory=pin, parent_python=str(tmp_path / "python.exe"))
    Path(plan.root).parent.mkdir()
    value = session_gate.AudioSession(plan, live=True)
    value.initialize(approval(plan))
    value.create_layout()
    return value


def test_live_programmatic_approval_requires_isolated_parent(parent, monkeypatch):
    plan = parent.plan
    permit = approval(plan)
    monkeypatch.setattr(session_gate, "os",
                        SimpleNamespace(name="nt", environ={"COMPUTERNAME": session_gate.HOST}))
    flags = SimpleNamespace(isolated=0, optimize=0)
    monkeypatch.setattr(session_gate, "sys", SimpleNamespace(
        flags=flags, dont_write_bytecode=True, executable=plan.parent_python))
    state = lambda: (permit.execution_sha, True)
    with pytest.raises(TtsWorkerError, match="s28_not_authorized"):
        session_gate.validate_audio_session_approval(plan, permit, state_reader=state)
    flags.isolated = 1
    with pytest.raises(TtsWorkerError, match="s11_trial_consumed"):
        session_gate.validate_audio_session_approval(plan, permit, state_reader=state)


def child(parent, **changes):
    proof = canonical(dict(parent.proof, **changes)) + b"\n"
    return entry.child_session(io.BytesIO(proof))


def test_s28_child_independently_checks_three_requests_and_durable_parent_records(parent):
    receiver = child(parent)
    frames = make_frames(parent.plan)
    for frame in frames[:2]:
        parent.phase(frame)
        receiver.phase(frame, side="child")
    for index, frame in enumerate(frames[2:], start=1):
        parent.sent, parent.released = index, index - 1
        parent.phase(frame)
        receiver.phase(frame, side="child")
        root = Path(parent.plan.root) / "evidence"
        record = gate.decode((root / f"child-generate-{index}.json").read_bytes())
        assert record["frame_sha256"] == sha256(canonical(frame)).hexdigest()
        assert record["output_path_sha256"] == sha256(canonical(frame["output_path"])).hexdigest()
        assert (root / f"child-generate-{index}.json").read_bytes() == (
            root / f"parent-generate-{index}.json").read_bytes()
    with pytest.raises(TtsWorkerError, match="s11_trial_consumed"):
        receiver.phase(dict(frames[2], id="extra"), side="child")
    receiver.phase(dict(id="shutdown", type="shutdown"), side="child")
    with pytest.raises(FileExistsError):
        child(parent)


def test_child_refuses_unspent_or_substituted_frame(parent):
    receiver = child(parent)
    frames = make_frames(parent.plan)
    for frame in frames[:2]:
        parent.phase(frame)
        receiver.phase(frame, side="child")
    parent.sent = 1
    parent.phase(frames[2])
    with pytest.raises(TtsWorkerError, match="s28_parent_request_mismatch"):
        receiver.phase(dict(frames[2], id="substituted"), side="child")
    assert receiver.counts["generate"] == 0
    with pytest.raises(TtsWorkerError, match="s11_stopped"):
        receiver.phase(frames[2], side="child")


@pytest.mark.parametrize("field", ["windows_volume_confirmed", "reopen_approved", "audio_only_stop_approved"])
def test_child_refuses_missing_exact_s28_approval(parent, field):
    with pytest.raises(TtsWorkerError, match="s28_not_authorized"):
        child(parent, approval=dict(parent.proof["approval"], **{field: False}))
    assert not (Path(parent.plan.root) / "evidence" / "child-start.json").exists()


def test_full_inventory_checks_complete_set_and_content(tmp_path, monkeypatch):
    base = make_plan(tmp_path / "once")
    app = tmp_path / "app"
    worker_root, parent_root = tmp_path / "worker", tmp_path / "parent"
    worker, python = worker_root / "python.exe", parent_root / "Scripts" / "python.exe"
    source, site = worker_root / "source", worker_root / "site"
    gate_source = app / "s11" / "session_gate.py"
    parent_site = parent_root / "Lib" / "site-packages"
    files = [worker, python, source / "entry.py", site / "module.py", gate_source,
             parent_site / "module.py"]
    monkeypatch.setattr(session_gate, "sys", SimpleNamespace(_base_executable=str(worker)))
    for path in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic")
    monkeypatch.setattr(session_gate, "__file__", str(gate_source))
    launch = replace(base.launch, interpreter=str(worker), site_packages=str(site), source_root=str(source))
    manifest = tmp_path / "manifest.json"
    raw = canonical(dict(schema=session_gate.INVENTORY_SCHEMA, execution_sha="a" * 40,
        roots=[str(root) for root in (worker_root, parent_root, app)],
        existing_hardlink_root=str(parent_root), existing_hardlink_files=0,
        files=[dict(path=str(path), bytes=path.stat().st_size, links=1,
                    sha256=sha256(path.read_bytes()).hexdigest()) for path in files]))
    manifest.write_bytes(raw)
    pin = gate.FilePin(str(manifest), len(raw), sha256(raw).hexdigest())
    plan = replace(base, tts=replace(base.tts, launch=launch, gpu=base.gpu_record),
                   inventory=pin, parent_python=str(python))
    assert plan.verify_inventory("a" * 40) == len(files)
    with pytest.raises(TtsWorkerError, match="s28_inventory_refused"):
        plan.verify_inventory("b" * 40)
    extra = site / "extra.py"
    extra.write_bytes(b"extra")
    with pytest.raises(TtsWorkerError, match="s28_inventory_refused"):
        plan.verify_inventory("a" * 40)
    extra.unlink()
    worker.write_bytes(b"different")
    with pytest.raises(TtsWorkerError, match="s28_inventory_refused"):
        plan.verify_inventory("a" * 40)
