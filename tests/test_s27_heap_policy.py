from dataclasses import replace
from datetime import date
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.normal import irodori_entry
from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.tts_worker import TtsWorkerError
from app.s11 import entry, gate
from app.s11.gui_gate import ApprovedGuiPlayback, GuiPlaybackPlan, validate_gui_approval
from app.s11.transport import TrialSpec


@pytest.fixture
def plan(tmp_path):
    root = tmp_path / "unused"
    spec = replace(synthetic_launch_spec(output_root=root / "chat/audio"), work_root=str(root / "runtime"))
    tts = gate.TrialPlan(spec, str(root), (), dict(name="fake", uuid="fake", pci_bus_id="fake"))
    return GuiPlaybackPlan(tts, "01", disable_debug_heap=True)


def approval(plan, **overrides):
    values = dict(execution_sha="a" * 40, plan_sha256=plan.fingerprint, approved_on=date.today(),
        sony_personal_risk_accepted=True, gpu_metadata_confirmed=True, runtime_inventory_reviewed=True,
        local_runtime_network_trust_accepted=True, independent_review_passed=True,
        real_playback_approved=True, output_device_confirmed=True, debug_heap_diagnostics_risk_accepted=True)
    return ApprovedGuiPlayback(**(values | overrides))


def test_worker_environment_is_bound_to_only_the_new_gui_plan(plan):
    new_plan = GuiPlaybackPlan.from_record(plan.record())
    old_plan = replace(plan, disable_debug_heap=False)
    assert new_plan.proof_schema == "puella-s27-gui-proof-v2"
    assert new_plan.fingerprint == plan.fingerprint != old_plan.fingerprint
    assert "child_debug_heap" not in old_plan.record()
    assert GuiPlaybackPlan.from_record(old_plan.record()) == old_plan
    assert new_plan.environment == {**old_plan.environment, "_NO_DEBUG_HEAP": "1"}
    assert TrialSpec(gate.TrialSession(new_plan)).environment == new_plan.environment
    assert TrialSpec(gate.TrialSession(plan.tts)).environment == plan.launch.environment
    assert "_NO_DEBUG_HEAP" not in plan.launch.environment
    for record in (plan.record() | {"child_debug_heap": "arbitrary"},
                   plan.record() | {"schema": "puella-s27-gui-playback-v1"},
                   old_plan.record() | {"schema": "puella-s27-gui-playback-v2"}):
        with pytest.raises(TtsWorkerError, match="s27_gui_plan_refused"):
            GuiPlaybackPlan.from_record(record)
    record = plan.record()
    record["limits"]["real_playback"] = True
    with pytest.raises(TtsWorkerError, match="s27_gui_plan_refused"):
        GuiPlaybackPlan.from_record(record)
    record = plan.record()
    record["tts_only_descriptor"]["limits"]["real_playback"] = False
    with pytest.raises(TtsWorkerError, match="s11_not_authorized"):
        GuiPlaybackPlan.from_record(record)


@pytest.mark.parametrize("risk", [False, 1, "yes"])
def test_parent_requires_explicit_heap_diagnostic_risk_acceptance(plan, risk):
    read_git = lambda: ("a" * 40, True)
    with pytest.raises(TtsWorkerError, match="s27_gui_not_authorized"):
        validate_gui_approval(plan, approval(plan, debug_heap_diagnostics_risk_accepted=risk),
                              state_reader=read_git)
    assert validate_gui_approval(plan, approval(plan), state_reader=read_git) == approval(plan)
    assert not Path(plan.root).exists()


@pytest.mark.parametrize("mode", [
    "approved", "risk_missing", "risk_numeric", "legacy_proof", "disk_risk_numeric", "disk_live_numeric",
])
def test_child_reconstructs_policy_and_checks_proof_before_consumption(plan, monkeypatch, mode):
    accepted = approval(plan).record()
    schema = plan.proof_schema
    if mode == "risk_missing":
        del accepted["debug_heap_diagnostics_risk_accepted"]
    elif mode == "risk_numeric":
        accepted["debug_heap_diagnostics_risk_accepted"] = 1
    elif mode == "legacy_proof":
        schema = "puella-s27-gui-proof-v1"
    evidence = Path(plan.root) / "evidence"
    evidence.mkdir(parents=True)
    proof = dict(schema=schema, plan=plan.record(), approval=accepted, deadline=600., nonce="a" * 32)
    disk_approval = dict(accepted)
    if mode == "disk_risk_numeric":
        disk_approval["debug_heap_diagnostics_risk_accepted"] = 1
    gate.write_once(evidence / "authority.json", dict(proof, approval=disk_approval))
    live = 1 if mode == "disk_live_numeric" else True
    gate.write_once(evidence / "start.json", dict(plan=plan.fingerprint, live=live, deadline=600.))
    monkeypatch.setattr(GuiPlaybackPlan, "verify_pins", lambda _: None)
    stream = io.BytesIO(canonical(proof) + b"\n")
    if mode != "approved":
        with pytest.raises(TtsWorkerError):
            entry.child_session(stream, clock=lambda: 1.)
        assert not (evidence / "child-start.json").exists()
        return
    child = entry.child_session(stream, clock=lambda: 1.)
    assert child.plan.fingerprint == plan.fingerprint
    assert child.plan.environment == TrialSpec(gate.TrialSession(plan)).environment


@pytest.mark.parametrize("mode", ["ok", "no_setting", "unexpected_setting", "heap_probe_failure"])
def test_runtime_checks_environment_and_heap_before_any_cuda_call(plan, monkeypatch, mode):
    spec = plan.launch
    evidence = Path(plan.root) / "evidence"
    evidence.mkdir(parents=True)
    environment = dict(plan.environment)
    if mode == "no_setting":
        del environment["_NO_DEBUG_HEAP"]
    elif mode == "unexpected_setting":
        environment["SYNTHETIC_EXTRA"] = "unexpected"

    class ChildPaths:
        def __new__(cls, value):
            return Path(value)

        @staticmethod
        def cwd():
            return Path(spec.cwd)

    fake_sys = SimpleNamespace(argv=["entry.py"], path=["stdlib"], executable=spec.interpreter,
        flags=SimpleNamespace(isolated=True, no_site=True), dont_write_bytecode=True)
    monkeypatch.setattr(irodori_entry, "sys", fake_sys)
    monkeypatch.setattr(irodori_entry, "Path", ChildPaths)
    from contextlib import nullcontext
    monkeypatch.setattr(irodori_entry, "os",
        SimpleNamespace(environ=environment, add_dll_directory=lambda _: nullcontext()))
    events = []
    def probe(root):
        events.append("heap")
        assert root == spec.system_root
        if mode == "heap_probe_failure":
            raise TtsWorkerError("s27_debug_heap_unconfirmed")
        return dict(worker_pid=17, worker_creation=19, debugger_present=True, nt_global_flags=0)
    def cuda(*args, **kwargs):
        assert json.loads((evidence / "worker-debug-heap.json").read_text())["worker_pid"] == 17
        events.append("cuda")
    monkeypatch.setattr(entry, "_check_worker_debug_heap", probe)
    monkeypatch.setattr(entry, "check_cuda", cuda)
    bindings = entry.TrialBindings((None, None, None), gate.TrialSession(plan))
    if mode == "ok":
        with bindings.runtime_scope(spec):
            assert events == ["heap", "cuda"]
    else:
        with pytest.raises((RuntimeError, TtsWorkerError)):
            with bindings.runtime_scope(spec):
                pytest.fail("invalid worker setup reached runtime")
        assert events == (["heap"] if mode == "heap_probe_failure" else [])
        assert not (evidence / "worker-debug-heap.json").exists()
    assert fake_sys.path == ["stdlib"]
