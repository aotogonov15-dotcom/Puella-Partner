"""S11 one-shot boundary probes: no live approval context or real runtime."""
from dataclasses import replace
from datetime import date
import io
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

from app.normal.irodori_launch import synthetic_launch_spec, canonical
from app.normal.tts_worker import TtsWorkerError
from app.s11.gate import (TrialPlan, TrialSession, ApprovedTrial, FilePin, SETTINGS,
    validate_approval, write_once)
from app.s11.entry import child_session, LimitedInput, check_cuda, _child_close_observer
from app.s11.transport import trial_peer_factory, modelled_peer_factory


@pytest.fixture
def plan(tmp_path):
    root = tmp_path / "once"
    launch = synthetic_launch_spec(output_root=root / "chat" / "audio")
    launch = replace(launch, work_root=str(root / "runtime"))
    return TrialPlan(launch, str(root), (), dict(
        name="synthetic-gpu", uuid="GPU-synthetic-uuid", pci_bus_id="synthetic-pci"))


def approval(plan, **change):
    values = dict(execution_sha="a" * 40, plan_sha256=plan.fingerprint,
        approved_on=date.today(), sony_personal_risk_accepted=True,
        gpu_metadata_confirmed=True, runtime_inventory_reviewed=True,
        local_runtime_network_trust_accepted=True, independent_review_passed=True)
    return ApprovedTrial(**(values | change))


def session(plan, **kwargs):
    value = TrialSession(plan, **kwargs)
    value.initialize()
    return value


@pytest.fixture
def fake_finalization(monkeypatch):
    from app.s11 import entry
    events = []
    def register(session):
        events.append("early")
        return lambda: events.append("late")
    monkeypatch.setattr(entry, "register_finalization", register)
    return events


def frame(plan, kind):
    value = dict(type=kind, id="synthetic-id")
    if kind == "preload":
        value.update(output_dir=plan.launch.output_root, character_session_mode="explicit")
    if kind == "claim_character":
        value.update(runtime_generation="synthetic-runtime",
            character_session_id=plan.character_id, character_voice=dict(kind="base"))
    if kind == "generate":
        value.update(runtime_generation="synthetic-runtime",
            character_session_id=plan.character_id, no_ref=True,
            text=plan.speech, settings=plan.settings,
            output_path=str(Path(plan.launch.output_root) / "synthetic.wav"))
    return value


def test_plan_canonical_snapshot_and_mutations(plan):
    record = plan.record()
    again = TrialPlan.from_record(record)
    assert again.fingerprint == plan.fingerprint
    record["gpu"]["name"] = "changed"
    assert plan.gpu_record["name"] == "synthetic-gpu"
    record = plan.record()
    record["speech"] = "unapproved"
    with pytest.raises(TtsWorkerError):
        TrialPlan.from_record(record)


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_old_launch_plan_is_not_silently_migrated_to_new_child_environment(plan, version):
    record = plan.record()
    record["launch"]["schema"] = "puella-normal-irodori-launch-" + version
    if version == "v1":
        del record["launch"]["program_files"]
    with pytest.raises(TtsWorkerError, match="^s11_record_refused$"):
        TrialPlan.from_record(record)


@pytest.mark.parametrize("change", [
    dict(sony_personal_risk_accepted=False), dict(gpu_metadata_confirmed=False),
    dict(runtime_inventory_reviewed=False), dict(local_runtime_network_trust_accepted=False),
    dict(independent_review_passed=False), dict(plan_sha256="b" * 64),
    dict(approved_on=date(2020, 1, 1)), dict(execution_sha="bad"),
    dict(sony_personal_risk_accepted=1),
])
def test_incomplete_human_approval_never_creates_root(plan, change):
    with pytest.raises(TtsWorkerError):
        validate_approval(plan, approval(plan, **change),
            state_reader=lambda: ("a" * 40, True))
    assert not Path(plan.root).exists()


@pytest.mark.parametrize("state", [("b" * 40, True), ("a" * 40, False)])
def test_git_head_or_dirty_mismatch_refused(plan, state):
    with pytest.raises(TtsWorkerError):
        validate_approval(plan, approval(plan), state_reader=lambda: state)


def test_approval_validation_is_pure_handoff_not_activation(plan):
    record = approval(plan)
    assert validate_approval(plan, record, state_reader=lambda: ("a" * 40, True)) is record
    assert not Path(plan.root).exists()


def test_root_reuse_and_new_session_cannot_restore_attempt(plan):
    s = session(plan)
    assert s.counts["start"] == 1
    with pytest.raises(FileExistsError):
        TrialSession(plan).initialize()
    with pytest.raises(TtsWorkerError):
        validate_approval(plan, approval(plan), state_reader=lambda: ("a" * 40, True))


@pytest.mark.parametrize("kind", ["preload", "claim_character", "generate"])
def test_phase_consumption_is_durable_and_nonrefundable(plan, kind):
    s = session(plan)
    order = ["preload", "claim_character", "generate"]
    for previous in order[:order.index(kind)]:
        s.phase(frame(plan, previous))
    s.phase(frame(plan, kind))
    assert (Path(plan.root) / "evidence" / ("parent-" + kind + ".json")).exists()
    with pytest.raises(TtsWorkerError):
        s.phase(frame(plan, kind))


@pytest.mark.parametrize("field,value", [
    ("text", "other"), ("settings", {"seed": 1234}), ("no_ref", False),
    ("character_session_id", "old"), ("runtime_generation", "late"),
    ("output_path", "C:/unapproved.wav"), ("reference", {}),
])
def test_unapproved_request_refused_before_generate_count(plan, field, value):
    s = session(plan)
    s.phase(frame(plan, "preload"))
    s.phase(frame(plan, "claim_character"))
    f = frame(plan, "generate")
    f[field] = value
    with pytest.raises(TtsWorkerError):
        s.phase(f)
    assert s.counts["generate"] == 0


@pytest.mark.parametrize("kind", ["claim_character", "generate", "prepare_voice", "unload"])
def test_bad_sequence_or_unplanned_rpc_refused(plan, kind):
    s = session(plan)
    with pytest.raises(TtsWorkerError):
        s.phase(frame(plan, kind))


def test_deadline_prevents_late_admission_but_allows_one_shutdown(plan):
    now = [10.]
    s = session(plan, clock=lambda: now[0])
    now[0] = 610.
    assert s.expired
    with pytest.raises(TtsWorkerError):
        s.phase(frame(plan, "preload"))
    s.phase(frame(plan, "shutdown"))
    with pytest.raises(TtsWorkerError):
        s.phase(frame(plan, "shutdown"))


def test_failed_session_never_restarts_and_keeps_shutdown(plan):
    s = session(plan)
    s.fail("first-failure")
    s.fail("later")
    assert s.failure == "first-failure"
    with pytest.raises(TtsWorkerError):
        s.phase(frame(plan, "preload"))
    s.phase(frame(plan, "shutdown"))


def test_standard_entry_and_real_factory_cannot_open_from_offline_session(plan, monkeypatch):
    s = session(plan)
    import app.normal.native_peer as native
    monkeypatch.setattr(native, "_load_win32_primitives",
                        lambda: pytest.fail("real native load"))
    with pytest.raises(TtsWorkerError):
        trial_peer_factory(s, plan.launch)
    with pytest.raises(TtsWorkerError):
        native.require_native_launch(plan.launch)
    from app.normal.irodori_entry import require_entry_launch
    with pytest.raises(SystemExit):
        require_entry_launch()
    with pytest.raises(SystemExit):
        runpy.run_module("app.s11", run_name="__main__")


def test_peer_allocation_consumed_even_before_start(plan):
    s = session(plan)
    modelled_peer_factory(s, plan.launch)
    with pytest.raises(TtsWorkerError):
        modelled_peer_factory(s, plan.launch)


def child_proof(plan, monkeypatch):
    # Synthetic durable handoff only; never approved_run/live primitive selection.
    s = TrialSession(plan, live=True, clock=lambda: 10.)
    s.initialize(approval(plan))
    monkeypatch.setattr(TrialPlan, "verify_pins", lambda self: None)
    return s.proof


def test_child_matches_parent_handoff_and_cannot_be_restarted(plan, monkeypatch):
    proof = child_proof(plan, monkeypatch)
    raw = canonical(proof) + b"\n"
    child = child_session(io.BytesIO(raw), clock=lambda: 11.)
    assert child.plan.fingerprint == plan.fingerprint
    with pytest.raises(FileExistsError):
        child_session(io.BytesIO(raw), clock=lambda: 11.)


@pytest.mark.parametrize("alter", ["plan", "nonce", "deadline", "approval"])
def test_child_tampered_handoff_refused_before_import(plan, monkeypatch, alter):
    proof = child_proof(plan, monkeypatch)
    if alter == "plan":
        proof["plan"]["speech"] = "changed"
    elif alter == "nonce":
        proof["nonce"] = "b" * 32
    elif alter == "deadline":
        proof["deadline"] = 611.
    else:
        proof["approval"]["sony_personal_risk_accepted"] = False
    with pytest.raises(TtsWorkerError):
        child_session(io.BytesIO(canonical(proof) + b"\n"), clock=lambda: 11.)


def test_child_expired_handoff_refused(plan, monkeypatch):
    proof = child_proof(plan, monkeypatch)
    with pytest.raises(TtsWorkerError):
        child_session(io.BytesIO(canonical(proof) + b"\n"), clock=lambda: 611.)


def test_child_input_limits_same_sequence_without_runtime(plan):
    s = session(plan)
    stream = io.StringIO("".join(canonical(frame(plan, kind)).decode() + "\n"
        for kind in ("preload", "claim_character", "generate", "shutdown")))
    assert len(list(LimitedInput(stream, s))) == 4
    with pytest.raises(TtsWorkerError):
        next(LimitedInput(io.StringIO(canonical(frame(plan, "generate")).decode()+"\n"), s))


def test_child_close_observation_contains_only_fixed_phase_and_timing(plan):
    import json
    s = session(plan, clock=lambda: 12.5)
    observer = _child_close_observer(s)
    for phase in ("worker_returned", "dependencies_released", "runtime_released", "entry_returned"):
        observer(phase)
        record = json.loads((Path(plan.root) / "evidence" /
            ("child-close-" + phase + ".json")).read_text(encoding="utf-8"))
        assert record == dict(schema="puella-s11-child-close-v1", plan=plan.fingerprint,
                              phase=phase, observed_at=12.5)
    assert not s.closed and s.failure is None
    assert not (Path(plan.root) / "evidence/result.json").exists()
    with pytest.raises(FileExistsError):
        observer("worker_returned")


def test_child_main_wires_close_observations_to_same_assembly(plan, monkeypatch, fake_finalization):
    from app.s11 import entry
    s = session(plan)
    expected_bindings = object()
    outcome = object()
    monkeypatch.setattr(entry, "child_session", lambda stream: s)
    def make_bindings(streams, child):
        assert child is s
        return expected_bindings
    monkeypatch.setattr(entry, "TrialBindings", make_bindings)
    original_write = entry.write_once
    def write(path, record):
        original_write(path, record)
        if path.name == "child-close-entry_returned.json":
            fake_finalization.append("entry_returned")
    monkeypatch.setattr(entry, "write_once", write)
    def assemble(launch, *, bindings, close_observer):
        assert launch is plan.launch and bindings is expected_bindings
        fake_finalization.append("assembly")
        for phase in ("worker_returned", "dependencies_released", "runtime_released"):
            close_observer(phase)
        return outcome
    monkeypatch.setattr(entry, "assemble_entry", assemble)
    assert entry.main() is outcome
    assert len(list((Path(plan.root) / "evidence").glob("child-close-*.json"))) == 4
    assert not s.closed and s.failure is None
    assert fake_finalization == ["early", "assembly", "entry_returned", "late"]


def test_child_assembly_exception_keeps_identity_without_entry_return_marker(plan, monkeypatch, fake_finalization):
    from app.s11 import entry
    s = session(plan)
    original = ValueError("synthetic assembly failure")
    monkeypatch.setattr(entry, "child_session", lambda stream: s)
    monkeypatch.setattr(entry, "TrialBindings", lambda streams, child: object())
    def assemble(*args, close_observer, **kwargs):
        close_observer("runtime_released")
        raise original
    monkeypatch.setattr(entry, "assemble_entry", assemble)
    with pytest.raises(ValueError) as caught:
        entry.main()
    assert caught.value is original
    assert fake_finalization == ["early"]
    assert not (Path(plan.root) / "evidence/child-close-entry_returned.json").exists()


@pytest.mark.parametrize("stage", ["early", "late"])
def test_child_main_registration_failure_preserves_boundary_and_fixed_error(plan, monkeypatch, stage):
    from app.s11 import entry
    s = session(plan)
    events = []
    failure = RuntimeError("s11_finalization_registration_failed")
    monkeypatch.setattr(entry, "child_session", lambda stream: s)
    monkeypatch.setattr(entry, "TrialBindings", lambda streams, child: object())
    def register(child):
        assert child is s
        events.append("early")
        if stage == "early":
            raise failure
        def arm():
            events.append("late")
            raise failure
        return arm
    monkeypatch.setattr(entry, "register_finalization", register)
    def assemble(*args, **kwargs):
        events.append("assembly")
    monkeypatch.setattr(entry, "assemble_entry", assemble)
    monkeypatch.setattr(entry, "_child_close_observer", lambda child: lambda phase: events.append(phase))
    expected = "s11_finalization_registration_failed" if stage == "early" else "irodori_close_evidence_failed"
    with pytest.raises(RuntimeError, match="^" + expected + "$") as caught:
        entry.main()
    if stage == "early":
        assert caught.value is failure
        assert events == ["early"]
    else:
        assert caught.value.__suppress_context__
        assert events == ["early", "assembly", "entry_returned", "late"]


@pytest.mark.parametrize("interruption", [OSError, KeyboardInterrupt, SystemExit])
def test_child_entry_return_observation_failure_surfaces_fixed_error_only(plan, monkeypatch, interruption, fake_finalization):
    import traceback
    from app.s11 import entry
    s = session(plan)
    monkeypatch.setattr(entry, "child_session", lambda stream: s)
    monkeypatch.setattr(entry, "TrialBindings", lambda streams, child: object())
    def assemble(*args, close_observer, **kwargs):
        for phase in ("worker_returned", "dependencies_released", "runtime_released"):
            close_observer(phase)
    monkeypatch.setattr(entry, "assemble_entry", assemble)
    original_write = entry.write_once
    def unavailable(path, record):
        if path.name == "child-close-entry_returned.json":
            raise interruption("private observation detail")
        original_write(path, record)
    monkeypatch.setattr(entry, "write_once", unavailable)
    with pytest.raises(RuntimeError, match="^irodori_close_evidence_failed$") as caught:
        entry.main()
    assert "private observation detail" not in "".join(traceback.format_exception(caught.value))
    assert len(list((Path(plan.root) / "evidence").glob("child-close-*.json"))) == 3
    assert not s.closed


@pytest.mark.parametrize("issue", ["count", "uuid", "name", "capability", "bf16"])
def test_cuda_validation_uses_injected_metadata_only(plan, issue):
    props = SimpleNamespace(uuid="GPU-synthetic-uuid", name="synthetic-gpu", major=8, minor=6)
    count, bf16 = 1, True
    if issue == "count": count = 2
    if issue == "uuid": props.uuid = "other"
    if issue == "name": props.name = "other"
    if issue == "capability": props.major = 7
    if issue == "bf16": bf16 = False
    cuda = SimpleNamespace(device_count=lambda: count,
        get_device_properties=lambda i: props,
        is_bf16_supported=lambda **kw: bf16)
    with pytest.raises(TtsWorkerError):
        check_cuda(plan.launch, plan.gpu_record,
            importer=lambda name: SimpleNamespace(cuda=cuda),
            record=lambda value: pytest.fail("invalid GPU was accepted"))


def test_cuda_uuid_match_receipt_does_not_claim_memory_fit(plan):
    props = SimpleNamespace(uuid="GPU-synthetic-uuid", name="synthetic-gpu", major=8, minor=6)
    calls, records = [], []
    def bf16(**kwargs):
        calls.append(kwargs)
        return True
    cuda = SimpleNamespace(device_count=lambda: 1,
        get_device_properties=lambda i: props, is_bf16_supported=bf16)
    check_cuda(plan.launch, plan.gpu_record,
        importer=lambda name: SimpleNamespace(cuda=cuda), record=records.append)
    assert calls == [dict(including_emulation=False)]
    assert records == [dict(cuda_ordinal=0, uuid="synthetic-uuid",
        name="synthetic-gpu", major=8, minor=6, bf16=True)]


def test_incomplete_pin_inventory_refused_before_real_file_reads(plan):
    with pytest.raises(TtsWorkerError, match="inventory"):
        plan.verify_pins()

def test_unplanned_rpc_terminates_admission_without_refunding_session(plan):
    s = session(plan)
    with pytest.raises(TtsWorkerError):
        s.phase(dict(type="prepare_voice", id="unplanned"))
    with pytest.raises(TtsWorkerError):
        s.phase(frame(plan, "preload"))
    assert s.counts["preload"] == 0
    s.phase(frame(plan, "shutdown"))


def test_pin_mutation_and_hardlink_refused(tmp_path):
    from hashlib import sha256
    import os
    path = tmp_path / "synthetic.bin"
    path.write_bytes(b"first")
    pin = FilePin(str(path), 5, sha256(b"first").hexdigest())
    pin.verify()
    path.write_bytes(b"other")
    with pytest.raises(TtsWorkerError):
        pin.verify()
    path.write_bytes(b"first")
    os.link(path, tmp_path / "alias.bin")
    with pytest.raises(TtsWorkerError):
        pin.verify()


def test_late_native_reply_is_aborted_and_not_adopted(plan):
    from app.s11.transport import RestrictedPeer
    now = [0.]
    s = session(plan, clock=lambda: now[0])
    class Inner:
        aborted = False
        def request(self, frame, cancel_event):
            now[0] = 601.
            return {"ok": True, "id": frame["id"]}
        def abort_and_wait(self):
            self.aborted = True
    inner = Inner()
    peer = RestrictedPeer(s, inner)
    with pytest.raises(TtsWorkerError):
        peer.request(frame(plan, "preload"))
    assert inner.aborted and s.failure is not None
    assert s.counts["preload"] == 1
    with pytest.raises(TtsWorkerError):
        s.phase(frame(plan, "claim_character"))


def test_parent_cancel_is_forwarded_without_native_call(plan):
    from threading import Event
    from app.s11.transport import _Cancellation
    s = session(plan)
    event = Event()
    token = _Cancellation(s, event)
    assert not token.is_set()
    event.set()
    assert token.is_set()

@pytest.mark.parametrize("reject_at", [1, 2, 3])
def test_native_admission_rejection_before_create_or_resume_returns_same_slots(plan, reject_at):
    from app.normal.native_peer import Win32Backend
    from test_s10_native import PrimitiveModel
    model = PrimitiveModel()
    original = model.primitives.Process
    class Process(original):
        def start(self, *args, **kwargs):
            if "before_create" in kwargs:
                assert kwargs["before_create"]() is True
            return super().start(*args, **kwargs)
    model.primitives.Process = Process
    checks = []
    def admitted():
        checks.append(len(checks) + 1)
        if len(checks) == reject_at:
            raise TtsWorkerError("s11_deadline")
        return True
    backend = Win32Backend(plan.launch, primitives=model.primitives, admission_check=admitted)
    model.owner = backend
    with pytest.raises(TtsWorkerError, match="s11_deadline"):
        backend.start()
    assert ("create_suspended" in model.log) is (reject_at == 3)
    assert "resume" not in model.log
    model.complete(backend)
    assert backend.returned
    assert checks == list(range(1, reject_at + 1))
