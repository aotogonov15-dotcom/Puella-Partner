"""F1 final leaf against actual product Stop/admission/core ownership."""

from dataclasses import replace
import sys
from threading import Event, Thread
from unittest.mock import Mock

import pytest

from app.models.character_activation import CharacterActivationPlan
from app.models.character_profile import CharacterProfile
from app.models.chat_submission import ChatSubmission
from app.models.conversation import Conversation, ConversationState
from app.services.persistence_chat_execution import ChatExecutionFence
from app.smoke import live_execution as live, scoped_activation as scoped
from app.smoke.live_admission import AcceptedAdmissionRequest
from app.smoke.responses_transport import AcceptedResponsesRequest, ResponsesTransportError
from app.smoke.trial import TrialPaths
from app.smoke.budget import RequestBudget
from app.services.openai_chat_service import OpenAIChatServiceCancelled
from test_bounded_responses_transport import no_network_or_credentials
from test_credential_enrollment_wiring import fixed_clock
from test_input_app_close import compose, close, pump
from test_live_scoped_activation import registry_fixture
from test_persistence_chat_execution import drive
from test_turn_persistence import CID
from test_final_pin_race import final_pin, EVENTS


@pytest.fixture
def product_entry(tmp_path, monkeypatch, compose):
    h = compose()
    env = h.env
    scope, registry = registry_fixture(monkeypatch, tmp_path)
    instructions = CharacterProfile(**TrialPaths.character()).build_instructions()
    activation = env.coordinator.accept(CharacterActivationPlan("smoke-test", "Synthetic", instructions, None, None)).attempt
    request = env.registry.accept(activation, request_id="final-pin-product")
    contract = scope.contract_for(env.store.store_id, "smoke-test", CID.value)
    grant = replace(registry.grant, contract=contract)
    source = live.ScopedCredentialAdapter(scope.credentials, Mock(), source_id=scope.credential_source)
    budget = RequestBudget(registry.paths)
    budget.inspect_trial = Mock(return_value=[])
    caller = live.PreparedLiveExecutionTransport(contract, grant, budget, source,
        live.ProductExecutionObserver(env.adapter), clock=fixed_clock())
    # Explicit Mock durable grant/spend observations. No registry registration.
    caller._execution_gate.validate_spent = Mock()
    env.adapter.service = caller
    execution = env.adapter.prepare(request, ChatSubmission(1, "synthetic input", 1),
        Conversation(CID, "smoke-test", ConversationState.LIVE), predecessor_resolved=True,
        fence=ChatExecutionFence(), accepted_at_us=101)
    drive(env, lambda: bool(env.pool.jobs))
    assert env.adapter.enter(execution)
    wire = AcceptedResponsesRequest(contract.binding, execution.snapshot)
    accepted = AcceptedAdmissionRequest(contract, wire)
    lease = live.SelectedCredentialLease._deferred(scope, None)
    state = dict(identity=object(), entered=True, snapshot=execution.snapshot,
        cancelled=execution.control.is_stop_requested, lease=lease,
        proof=live.ExecutionSpend(grant, accepted, 3, "f" * 64))
    lease._execution_owner = (id(caller), state["identity"])
    lease._source_resource = [123, Mock(), False]
    caller._pending_attempts[id(state)] = state
    tokens = caller._attempt.set(state), live._SCOPED_CALLER.set(caller), caller._wire_request.set(wire)
    hooks = []
    monkeypatch.setattr(sys, "addaudithook", hooks.append)
    scoped.scoped_runtime_guard("resume")
    h.caller, h.execution, h.attempt, h.lease, h.hook = caller, execution, state, lease, hooks[0]
    yield h
    caller._wire_request.reset(tokens[2])
    live._SCOPED_CALLER.reset(tokens[1])
    caller._attempt.reset(tokens[0])
    # The queued fake worker is delivered once; its stopped invocation cannot
    # perform IO. Resolve only the known normal lease cleanup in this fixture.
    caller._finish_client_attempt(state)
    env.adapter.cancel(execution)
    if env.pool.jobs:
        env.pool.run()
    pump(h)
    source._acquire_value.assert_not_called()


def invalidate(h, action):
    env, execution = h.env, h.execution
    if action == "stop":
        env.adapter.cancel(execution)
    elif action == "cancel":
        execution.control.request_stop()
    elif action == "appclose":
        close(h)
    elif action == "owner":
        env.registry.release(execution.request)
    elif action == "activation":
        execution.request.admission.close(execution.request.activation_id)
    elif action == "fence":
        execution.fence.revoke()
    elif action == "cleanup":
        h.caller._cleanup_client_attempt(h.attempt)


@pytest.mark.parametrize("event,args", EVENTS)
@pytest.mark.parametrize("action", ["stop", "cancel", "appclose", "owner", "activation", "fence", "cleanup"])
def test_product_invalidation_during_final_pin_has_no_io_entry(product_entry, monkeypatch, event, args, action):
    h = product_entry
    calls = final_pin(monkeypatch, lambda: invalidate(h, action))
    with pytest.raises((ResponsesTransportError, OpenAIChatServiceCancelled)):
        h.hook(event, args)
    assert len(calls) == 2 and not h.attempt.get("io_entries")
    assert h.attempt["lease"] is h.lease and h.caller.observe_client_cleanup()[0] == 1
    winner = h.env.core.inspect(h.execution.ticket).semantic
    if winner is not None:
        assert h.env.core.inspect(h.execution.ticket).semantic is winner


@pytest.mark.parametrize("action", ["stop", "cancel", "owner", "activation", "fence", "appclose"])
def test_reentry_after_final_observation_before_commit_is_refused(product_entry, monkeypatch, action):
    h = product_entry
    original = h.caller.admission_clock.validate
    injected = []
    def validate(contract):
        original(contract)
        # Last callback-capable preparation, already inside the product locks.
        if sys._getframe(2).f_code.co_name == "prepare":
            injected.append(True)
            invalidate(h, action)
    monkeypatch.setattr(h.caller.admission_clock, "validate", validate)
    with pytest.raises((ResponsesTransportError, OpenAIChatServiceCancelled)):
        h.caller._validate_provider_entry()
    assert injected and not h.attempt.get("io_entries")


def test_entry_wins_then_stop_waits_for_exact_lock_and_keeps_cleanup(product_entry, monkeypatch):
    h = product_entry
    reached, stopping, stopped = Event(), Event(), Event()
    original = h.caller._attempt_lock
    class EntryLock:
        def __enter__(self):
            original.acquire()
            if sys._getframe(1).f_code.co_name == "_commit_scoped_io":
                reached.set()
                assert stopping.wait(2)
                assert not stopped.is_set()
            return self
        def __exit__(self, *_):
            original.release()
    h.caller._attempt_lock = EntryLock()
    def stop():
        assert reached.wait(2)
        stopping.set()
        h.env.adapter.cancel(h.execution)
        stopped.set()
    thread = Thread(target=stop)
    thread.start()
    try:
        h.hook(*EVENTS[0])
        assert h.attempt["io_entries"] == 1
        assert stopped.wait(2)
    finally:
        thread.join(2)
    assert not thread.is_alive() and h.caller.observe_client_cleanup()[0] == 1
    assert h.attempt["lease"] is h.lease and not h.attempt.get("release_started")
    winner = h.env.core.inspect(h.execution.ticket).semantic
    with pytest.raises((ResponsesTransportError, OpenAIChatServiceCancelled)):
        h.hook(*EVENTS[0])
    assert h.env.core.inspect(h.execution.ticket).semantic is winner
    close(h)
    pump(h)
    assert not h.app.quit_calls and not h.env.store.close_calls
