"""S5 approval simulation and full synthetic registry/HTTP/SQLite ownership."""
from dataclasses import replace
from datetime import date, timedelta
import json
from pathlib import Path
import socket

import pytest

from app.llm.http_offline import SyntheticBackend, SyntheticNetworkStream
from app.llm.responses import LLMFailure
from app.s5 import gate, execution
from app.s4.plan import TrialPlan
from test_s1_gui import wait


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("real network prohibited")
    for name in ("create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, denied)
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)


def record(tmp_path):
    return gate.ApprovedRun("a"*40, gate.PLAN_SHA256, str(tmp_path/"fresh"),
                            date.today(), True, True, True)


def test_real_entry_defaults_closed_before_storage_credentials_or_backend(monkeypatch):
    assert gate._active is None and gate._spent is False
    def denied(*args, **kwargs):
        raise AssertionError("resource access before approval")
    monkeypatch.setattr(execution, "_build_trial", denied)
    with pytest.raises(LLMFailure, match="not_authorized"):
        execution.create_approved_trial()


@pytest.mark.parametrize("field,value", [
    ("execution_sha", "x"*40), ("execution_sha", "a"*39), ("plan_sha256", "0"*64),
    ("approved_on", date(2000, 1, 1)), ("approved_on", "2026-11-03"),
    ("project_and_key_confirmed", False), ("project_and_key_confirmed", 1),
    ("price_and_model_confirmed", False), ("token_estimate_accepted", False),
    ("sandbox", "relative"), ("sandbox", None),
])
def test_invalid_approval_rejected_without_credential_or_network(tmp_path, field, value):
    with pytest.raises(LLMFailure):
        gate.validate_approval(replace(record(tmp_path), **{field: value}),
                               state_reader=lambda: ("a"*40, True))


@pytest.mark.parametrize("state", [("b"*40, True), ("a"*40, False), ("a"*40, 1)])
def test_changed_execution_sha_or_dirty_worktree_is_not_authorized(tmp_path, state):
    with pytest.raises(LLMFailure):
        gate.validate_approval(record(tmp_path), state_reader=lambda: state)


def test_approval_is_exact_fresh_path_and_never_creates_it(tmp_path):
    approved = record(tmp_path)
    assert gate.validate_approval(approved, state_reader=lambda: ("a"*40, True)) is approved
    assert not Path(approved.sandbox).exists()
    Path(approved.sandbox).mkdir()
    with pytest.raises(LLMFailure):
        gate.validate_approval(approved, state_reader=lambda: ("a"*40, True))


def test_synthetic_session_is_one_attempt_and_does_not_open_real_gate(tmp_path):
    session = gate._Session(record(tmp_path), live=False, state_reader=lambda: ("a"*40, True))
    with pytest.raises(LLMFailure):
        session.require()
    session.start()
    session.require()
    with pytest.raises(LLMFailure):
        session.start()
    session.close()
    with pytest.raises(LLMFailure):
        session.require()
    assert gate._active is None and gate._spent is False


@pytest.fixture
def trials(qapp):
    items, release = [], []
    yield items, release
    for action in release:
        action()
    for trial in items:
        if trial.controller.state != "closed":
            trial.stop()
            for worker in trial.workers:
                worker.stop()
                worker.retry_cleanup()
            trial.controller.retry()
            wait(qapp, lambda: trial.controller.state == "closed", timeout=5)


def test_rehearsal_uses_same_wire_plan_and_live_provider_without_enabling_gate(qapp, tmp_path, trials):
    trial = execution.create_rehearsal(tmp_path/"trial")
    trials[0].append(trial)
    wait(qapp, lambda: trial.summary()["normal_exit"], timeout=10)
    result=trial.summary()
    assert result["mode"] == "s5-offline" and result["live_gate"] == "CLOSED"
    assert result["trial_passed"] and result["post_attempts"] == 2
    assert result["plan_sha256"] == gate.PLAN_SHA256
    assert trial.controller.provider == "openai"
    assert trial.credentials.closed and not trial.credentials.pending_close
    claim=json.loads((tmp_path/"trial"/execution.CLAIM_NAME).read_text())
    assert claim["mode"] == "s5-offline" and claim["execution_sha"] == "0"*40
    assert gate._active is None and gate._spent is False


def test_initial_credential_close_failure_is_owned_until_explicit_retry_and_no_http(qapp,tmp_path,trials):
    fault=[True]
    calls=[]
    class Registry(execution._SyntheticRegistry):
        @staticmethod
        def QueryValueEx(handle,name):
            calls.append("read")
            return "synthetic-private-token", 1
        @staticmethod
        def CloseKey(handle):
            calls.append("close")
            if fault[0]:
                raise OSError("synthetic-private-error")
    approved=record(tmp_path)
    session=gate._Session(approved, live=False, state_reader=lambda: ("a"*40, True))
    trial=execution._build_trial(session, registry_factory=Registry,
        backend_factory=lambda i,c: SyntheticBackend(), close_timeout=.03)
    trials[0].append(trial)
    trials[1].append(lambda: fault.__setitem__(0,False))
    wait(qapp,lambda: trial.credentials.pending_close and trial.controller.can_retry_cleanup,timeout=5)
    assert trial.budget.post_attempt_count==0 and len(trial.backends)==0
    assert not trial.summary()["normal_exit"] and not trial.summary()["trial_passed"]
    assert calls==["read","close"]
    for _ in range(3):
        qapp.processEvents()
    assert calls==["read","close"]
    fault[0]=False
    trial.controller.retry()
    wait(qapp,lambda: trial.summary()["normal_exit"],timeout=5)
    assert calls==["read","close","close"] and trial.credentials.closed
    assert trial.summary()["trial_passed"] is False and trial.budget.post_attempt_count==0
    assert not trial.session.live and gate._active is None


@pytest.mark.parametrize("status",[401,403,429,500])
def test_auth_rate_server_errors_consume_one_slot_and_stop_remaining(qapp,tmp_path,trials,status):
    class ErrorBackend(SyntheticBackend):
        def __init__(self):
            super().__init__(delay=0)
            self.wire=b"HTTP/1.1 "+str(status).encode()+b" Error\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    backend=lambda i,c: ErrorBackend()
    trial=execution.create_rehearsal(tmp_path/"error",backend_factory=backend)
    trials[0].append(trial)
    wait(qapp,lambda: trial.summary()["normal_exit"],timeout=5)
    assert trial.summary()["post_attempts"]==1 and trial.summary()["reserved_posts"]==1
    assert trial.summary()["trial_passed"] is False and trial.credentials.closed



def test_finished_observer_sees_capability_closed_before_summary(qapp,tmp_path,trials):
    # Simulate the live-mode notification branch with BOTH I/O sources synthetic.
    session=gate._Session(record(tmp_path),live=True,state_reader=lambda: ("a"*40,True))
    trial=execution._build_trial(session,registry_factory=execution._SyntheticRegistry,
        backend_factory=lambda i,c: SyntheticBackend(),close_timeout=.03)
    trials[0].append(trial)
    observed=[]
    trial.finished.connect(lambda: observed.append((trial.summary()["live_gate"],session.closed)))
    wait(qapp,lambda: trial.summary()["normal_exit"],timeout=10)
    assert observed==[("CLOSED",True)] and gate._active is None and gate._spent is False



def test_native_unknown_view_explains_unrecoverable_cleanup(qapp,tmp_path,trials):
    from types import SimpleNamespace
    from app.s5.window import TrialWindow
    trial=execution.create_rehearsal(tmp_path/"view")
    trial.timer.stop()
    trials[0].append(trial)
    wait(qapp,lambda: trial.controller.can_send)
    trial.backends.append(SimpleNamespace(construction_failed=True))
    window=TrialWindow(trial)
    assert "cleanup再試行では解消できません" in window.trial_status.text()
    assert "異常終了" in window.trial_status.text() and not window.retry_button.isEnabled()
    trial.stop()
    wait(qapp,lambda: trial.summary()["normal_exit"],timeout=5)
    window.close()
