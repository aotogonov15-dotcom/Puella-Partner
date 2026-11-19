"""The deadline or interruption is recorded before the same child is joined."""
from dataclasses import replace
from datetime import date
from hashlib import sha256
import os
from pathlib import Path
from subprocess import TimeoutExpired
import sys
from time import monotonic
from types import SimpleNamespace as NS

import pytest

from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.tts_worker import TtsWorkerError
from app.s11.gate import FilePin, TrialPlan
from app.s11 import session_gate
from app.s11.session_verify import _closed_record, _verify_authority, _wait_reopen


@pytest.mark.parametrize(("interrupted", "code"), [
    (False, "s11_deadline"),
    (True, "s11_event_loop_interrupted"),
])
def test_reopen_nonreturn_keeps_same_child_on_timeout_and_interrupt(interrupted, code):
    observations = []

    class Process:
        def wait(self, timeout=None):
            if timeout is not None:
                assert timeout > 0
                observations.append("bounded")
                if interrupted:
                    raise KeyboardInterrupt()
                raise TimeoutExpired("fake-reopen", timeout)
            observations.append("join")
            if observations.count("join") == 1:
                raise KeyboardInterrupt()
            return 0

    with pytest.raises(TtsWorkerError, match=code):
        _wait_reopen(Process(), monotonic() + 3,
                     on_timeout=lambda retained: observations.append(("timeout", retained)),
                     on_interruption=lambda retained: observations.append(("interrupted", retained)))
    assert observations == ["bounded", ("interrupted" if interrupted else "timeout", True), "join", "join"]

@pytest.mark.parametrize("tamper", [None, "slow_ack", "slow_return", "reordered", "changed_snapshot"])
def test_both_native_shutdown_budgets_and_return_snapshot_are_checked(tamper):
    plan = NS(fingerprint="fixed", launch=NS(timeouts=NS(shutdown=10)))
    records = {}
    for index, phase in enumerate(("started", "shutdown_ack", "return_wait", "returned")):
        records["native-close-" + phase] = dict(
            phase=phase, observed_at=100 + index, failure=None, historical_close_failure=False,
            backend_allocated=True, schema="puella-s11-native-close-v1", plan=plan.fingerprint,
            shutdown_attempted=index > 0, returned=index == 3,
            exit_code=0 if index == 3 else None, stdout_eof=index == 3,
            stderr_eof=index == 3, writer_complete=True, native=None,
        )
    if tamper == "slow_ack":
        records["native-close-started"]["observed_at"] = 90
    elif tamper == "slow_return":
        records["native-close-returned"]["observed_at"] = 112
    elif tamper == "reordered":
        records["native-close-return_wait"]["observed_at"] = 100
    elif tamper == "changed_snapshot":
        records["native-close-return_wait"]["writer_complete"] = False
    if tamper is None:
        assert _closed_record(records.__getitem__, plan, False, 120) == 103
    else:
        with pytest.raises(TtsWorkerError, match="s28_acceptance_evidence_unconfirmed"):
            _closed_record(records.__getitem__, plan, False, 120)

@pytest.mark.skipif(os.name != "nt", reason="S28 live authority is scoped to Windows")
@pytest.mark.parametrize("tamper", [None, "consent", "execution_sha"])
def test_live_authority_uses_recorded_day_typed_consent_and_pinned_sha(tmp_path, tamper):
    repo = Path(session_gate.__file__).resolve().parents[2]
    root = repo / "outputs" / session_gate.INVOCATION
    launch = replace(synthetic_launch_spec(output_root=root / "chat" / "audio"),
                     work_root=str(root / "runtime"))
    execution_sha = "a" * 40
    payload = canonical(dict(schema=session_gate.INVENTORY_SCHEMA, execution_sha=execution_sha)) + b"\n"
    inventory = tmp_path / "inventory.json"
    inventory.write_bytes(payload)
    plan = session_gate.AudioSessionPlan(TrialPlan(launch, str(root), (),
        dict(name="synthetic", uuid="synthetic", pci_bus_id="synthetic")), "01",
        inventory=FilePin(str(inventory), len(payload), sha256(payload).hexdigest()),
        parent_python=sys.executable)
    approval = session_gate.ApprovedAudioSession(
        execution_sha, plan.fingerprint, date(2020, 1, 1), True, True, True, True, True,
        real_playback_approved=True, output_device_confirmed=True,
        debug_heap_diagnostics_risk_accepted=True, audio_only_stop_approved=True,
        reopen_approved=True, windows_volume_confirmed=True)
    authority = dict(schema=plan.proof_schema, plan=plan.record(),
                     approval=approval.record(), deadline=600, nonce="c" * 32)
    if tamper == "consent":
        authority["approval"]["audio_only_stop_approved"] = 1
    elif tamper == "execution_sha":
        authority["approval"]["execution_sha"] = "b" * 40
    if tamper is None:
        _verify_authority(plan, authority, 600)
    else:
        with pytest.raises(TtsWorkerError):
            _verify_authority(plan, authority, 600)
