"""F1: synthetic audit events only, under the pre-import NativeTestGuard."""

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import sys
from threading import RLock
from threading import Event, Thread
from contextvars import copy_context
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from app.smoke import live_execution as live, scoped_activation as scoped
from app.smoke.live_admission import AcceptedAdmissionRequest, ProductAdmissionObservation
from app.smoke.responses_transport import AcceptedResponsesRequest, ResponsesTransportError
from app.services.openai_chat_service import OpenAIChatServiceCancelled
from test_live_scoped_activation import registry_fixture
from test_bounded_responses_transport import snapshot, no_network_or_credentials
from app.models.character_profile import CharacterProfile
from app.smoke.trial import TrialPaths


@pytest.fixture
def entry(tmp_path, monkeypatch):
    scope, f = registry_fixture(monkeypatch, tmp_path)
    _, issuer, grant = live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
    budget = issuer.budget
    budget.inspect_trial = Mock(side_effect=lambda: f.rows[:])
    observer = live.ProductExecutionObserver.__new__(live.ProductExecutionObserver)
    current = [True]
    monkeypatch.setattr(live.ProductExecutionObserver, "__call__", lambda *_:
        ProductAdmissionObservation(True, True, True, True, current[0]))
    # The full product owner/lock composition is separately exercised below.
    @contextmanager
    def guard(_, request, prepare):
        with owner_lock:
            yield lambda: current[0], prepare()
    owner_lock = RLock()
    if hasattr(live.ProductExecutionObserver, "_scoped_entry_guard"):
        monkeypatch.setattr(live.ProductExecutionObserver, "_scoped_entry_guard", guard)
    source = live.ScopedCredentialAdapter(scope.credentials, Mock(), source_id=scope.credential_source)
    caller = live.PreparedLiveExecutionTransport(grant.contract, grant, budget, source, observer, clock=f.clock)
    snap = replace(snapshot(grant.contract.binding),
        instructions=CharacterProfile(**TrialPaths.character()).build_instructions())
    wire = AcceptedResponsesRequest(grant.contract.binding, snap)
    request = AcceptedAdmissionRequest(grant.contract, wire)
    f.rows.extend((n, request.request_id if n == 3 else str(n), "c" * 32, "store") for n in (1, 2, 3))
    budget.paths.quota.mkdir(parents=True)
    quota = budget.paths.quota / "0003.json"
    quota.write_bytes(b"synthetic spent third slot")
    lease = live.SelectedCredentialLease._deferred(scope, None)
    lease._source_resource = [123, Mock(), False]
    state = dict(identity=object(), entered=True, snapshot=snap, cancelled=lambda: False, lease=lease,
        proof=live.ExecutionSpend(grant, request, 3, sha256(quota.read_bytes()).hexdigest()))
    lease._execution_owner = (id(caller), state["identity"])
    caller._pending_attempts[id(state)] = state
    tokens = caller._attempt.set(state), live._SCOPED_CALLER.set(caller), caller._wire_request.set(wire)
    hooks = []
    monkeypatch.setattr(sys, "addaudithook", hooks.append)
    scoped.scoped_runtime_guard("resume")
    value = NS(caller=caller, state=state, lease=lease, current=current, rows=f.rows,
        hook=hooks[0], scope=scope, owner_lock=owner_lock, request=request, source=source)
    yield value
    source._acquire_value.assert_not_called()
    assert len(f.rows) == 3 and state.get("proof").slot == 3
    caller._wire_request.reset(tokens[2])
    live._SCOPED_CALLER.reset(tokens[1])
    caller._attempt.reset(tokens[0])


def final_pin(monkeypatch, action):
    original = scoped.require_scoped_conditions
    calls = []
    def read():
        result = original()
        if sys._getframe(1).f_code.co_name == "_validate_scoped_io":
            calls.append(True)
            if len(calls) == 2:
                action()
        return result
    monkeypatch.setattr(scoped, "require_scoped_conditions", read)
    return calls


def invalidate(f, fault):
    if fault == "close":
        f.caller.close_admission()
    elif fault == "cancel":
        f.state["cancelled"] = lambda: True
    elif fault == "owner":
        f.current[0] = False
    elif fault == "cleanup":
        f.state["cleanup_started"] = True


EVENTS = [("socket.connect", (None, ("synthetic.invalid", 443))),
          ("winreg.QueryValue", (123, None, "OPENAI_API_KEY"))]


@pytest.mark.parametrize("event,args", EVENTS)
@pytest.mark.parametrize("fault", ["close", "cancel", "owner", "cleanup"])
def test_astra_eight_final_pin_invalidations_refuse_before_io(entry, monkeypatch, event, args, fault):
    f = entry
    calls = final_pin(monkeypatch, lambda: invalidate(f, fault))
    side_effect = Mock()
    with pytest.raises((ResponsesTransportError, OpenAIChatServiceCancelled)):
        f.hook(event, args)
        side_effect()
    assert len(calls) == 2
    side_effect.assert_not_called()
    with pytest.raises((ResponsesTransportError, OpenAIChatServiceCancelled)):
        f.caller._validate_entry()
    assert f.state["lease"] is f.lease and not f.state.get("release_started")


@pytest.mark.parametrize("fault", ["expiry", "authorization", "pin", "operation", "lease", "wire", "proof", "source"])
def test_other_final_pin_invalidations_refuse(entry, monkeypatch, fault):
    from test_credential_enrollment_wiring import fixed_clock
    f = entry
    def change():
        if fault == "expiry":
            f.caller.admission_clock = fixed_clock(f.scope.expires_at)
        elif fault == "authorization":
            f.caller._execution_gate.authorization = replace(f.state["proof"].authorization, issued_at=None)
        elif fault == "pin":
            monkeypatch.setattr(scoped, "_APPROVED_SCOPE", None)
        elif fault == "operation":
            monkeypatch.setattr(scoped, "_APPROVED_OPERATIONS", frozenset({"issue"}))
        elif fault == "lease":
            f.lease._execution_owner = (id(f.caller), object())
        elif fault == "proof":
            f.state["proof"] = replace(f.state["proof"], slot=2)
        elif fault == "source":
            f.caller._credential_source = live.ScopedCredentialAdapter(f.scope.credentials, Mock(),
                source_id=f.scope.credential_source)
        else:
            f.caller._wire_request.set(replace(f.request.wire_request))
    final_pin(monkeypatch, change)
    with pytest.raises((ResponsesTransportError, OpenAIChatServiceCancelled)):
        f.hook(*EVENTS[0])
    assert not f.state.get("io_entries") and not f.state.get("release_started")
    if fault == "proof":
        f.state["proof"] = replace(f.state["proof"], slot=3)  # Fixture's spent-slot observation stays 3.


@pytest.mark.parametrize("fault", ["close", "cleanup", "expiry"])
def test_invalidation_after_preparation_before_attempt_lock_is_not_a_permit(entry, monkeypatch, fault):
    f = entry
    original = f.caller._attempt_lock
    class InterposedLock:
        def __enter__(self):
            original.acquire()
            # Target only the last acquisition, after prepare() has finished.
            if sys._getframe(1).f_code.co_name == "_commit_scoped_io":
                if fault == "close":
                    f.caller._accepts_new_requests = False
                elif fault == "cleanup":
                    f.state["cleanup_started"] = True
                else:
                    # Synthetic monotonic advance, without sleeping past expiry.
                    monkeypatch.setattr(live, "monotonic", lambda: 10**15)
            return self
        def __exit__(self, *_):
            original.release()
    f.caller._attempt_lock = InterposedLock()
    with pytest.raises(ResponsesTransportError):
        f.hook(*EVENTS[0])
    assert not f.state.get("io_entries")


def test_committed_entry_has_no_reusable_permission_and_releases_all_locks(entry):
    f = entry
    f.hook(*EVENTS[0])
    assert f.state["io_entries"] == 1
    # Side effects are outside both locks: another thread can complete Stop.
    finished = Event()
    def stop():
        with f.owner_lock:
            f.current[0] = False
            f.caller.close_admission()
        finished.set()
    thread = Thread(target=stop)
    thread.start()
    assert finished.wait(2)
    thread.join(2)
    assert f.caller.observe_client_cleanup()[0] == 1 and f.state["lease"] is f.lease
    with pytest.raises((ResponsesTransportError, OpenAIChatServiceCancelled)):
        f.hook(*EVENTS[0])
    assert f.state["io_entries"] == 1


def test_close_wins_while_final_pin_read_is_blocked_on_another_thread(entry, monkeypatch):
    f = entry
    reading, resume = Event(), Event()
    def paused():
        reading.set()
        assert resume.wait(2)
    final_pin(monkeypatch, paused)
    errors = []
    def invoke():
        try:
            f.hook(*EVENTS[0])
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=copy_context().run, args=(invoke,))
    thread.start()
    try:
        assert reading.wait(2)
        f.caller.close_admission()
    finally:
        resume.set()
        thread.join(2)
    assert not thread.is_alive() and len(errors) == 1
    assert isinstance(errors[0], (ResponsesTransportError, OpenAIChatServiceCancelled))
    assert not f.state.get("io_entries")
