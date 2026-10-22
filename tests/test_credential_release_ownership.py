"""Enrollment release evidence stays in the existing exact attempt (Dummy only)."""
from contextvars import copy_context
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services.openai_chat_service import OpenAIChatServiceError
from app.smoke import credential_enrollment as enrollment
from app.smoke import live_execution as live
from app.smoke.responses_transport import ResponsesTransportError
from app.smoke.scoped_activation import WINDOWS_USER_SOURCE
from test_bounded_responses_transport import no_network_or_credentials
from test_credential_enrollment import VALUE, inputs
from test_credential_enrollment_wiring import owned_source, prepare, fixed_clock, SID
from test_input_app_close import compose, close, pump
from test_product_composition import product


@pytest.mark.parametrize("late_failure", [False, True])
def test_normal_release_is_shared_with_outer_cleanup_even_if_scope_is_not_published(monkeypatch, late_failure):
    f = owned_source()
    state, caller, lease = f[4], f[4]["caller"], f[3]
    release, calls = live.SelectedCredentialLease.release, []

    def observed(held):
        assert state["release_started"] and not state.get("release_confirmed")
        assert caller._pending_attempts[id(state)] is state and state["lease"] is held is lease
        assert held._enrollment_owner == (id(caller), state["identity"])
        calls.append(held)
        release(held)
        if late_failure:
            caller.admission_clock = fixed_clock(caller.contract.expires_at)

    monkeypatch.setattr(live.SelectedCredentialLease, "release", observed)
    if late_failure:
        with pytest.raises(ResponsesTransportError):
            prepare(f)
    else:
        prepare(f).verify_credential(f[2].selection, VALUE)
    assert state["release_confirmed"] and not state.get("release_unknown")
    with pytest.raises(ResponsesTransportError):
        prepare(f)  # Duplicate completion is not another acquisition/release.
    assert f[5].QueryValueEx.call_count == 1
    for _ in range(3):
        caller._finish_client_attempt(state)
    assert calls == [lease] and state == {} and caller.observe_client_cleanup()[0] == 0


@pytest.mark.parametrize("return_loss", [False, True], ids=["before-effects", "after-effects"])
def test_unknown_release_keeps_exact_owner_and_appclose_barrier(monkeypatch, compose, return_loss):
    f = owned_source()
    state, caller, lease = f[4], f[4]["caller"], f[3]
    identity, release, calls = state["identity"], live.SelectedCredentialLease.release, []

    def fail_once(held):
        calls.append(held)
        if len(calls) == 1:
            if return_loss:
                release(held)
            raise OSError("synthetic release failure")
        release(held)  # A retry would appear successful, but must never run.

    monkeypatch.setattr(live.SelectedCredentialLease, "release", fail_once)
    with pytest.raises(ResponsesTransportError):
        prepare(f)
    assert state["release_started"] and state["release_unknown"]
    assert not state.get("release_confirmed") and not state["enrollment_active"]
    # Even disposal of the value is not a trusted release-return receipt.
    assert (lease._value is None) is return_loss
    caller._attempt.set(None)  # Invocation cursor return cannot retire ownership.
    caller._wire_request.set(None)
    caller._finish_client_attempt(state)
    generation = caller.observe_client_cleanup()[1]
    for _ in range(3):
        caller._finish_client_attempt(state)
        assert not caller._release_attempt_lease(state)
        with pytest.raises(ResponsesTransportError):
            prepare(f)
        with pytest.raises(ResponsesTransportError):
            caller.prepare_credential_enrollment(f[0], f[1],
                approved_windows_user=SID, observed_windows_user=SID)
        with pytest.raises(OpenAIChatServiceError):
            caller.admit_content("synthetic instructions", "synthetic unsent draft")
        with pytest.raises(OpenAIChatServiceError):
            caller.stream_snapshot_with_metrics(state["snapshot"])
    assert caller.observe_client_cleanup() == (1, generation)
    assert caller._pending_attempts[id(state)] is state and state["identity"] is identity
    assert state["lease"] is lease and calls == [lease] and not caller.accepts_new_requests
    assert caller._known_consumed == 0  # Enrollment never spends/refunds a send.
    f[5].QueryValueEx.assert_called_once()
    h = compose()
    h.env.adapter.service = caller
    close(h)
    for _ in range(3):
        h.participant.notify_progress()
        pump(h)
    observation = h.participant.observe()
    assert observation.adapters[0].pending_cleanup == 1 and "persistence.execution" in observation.blockers
    assert not observation.settled and not h.env.store.close_calls and not h.app.quit_calls
    assert state["lease"] is lease and calls == [lease]


@pytest.mark.parametrize("return_loss", [False, True])
def test_delayed_release_requires_its_own_normal_return_before_appclose(monkeypatch, compose, return_loss):
    f = owned_source()
    state, caller, lease = f[4], f[4]["caller"], f[3]
    entered, proceed = Event(), Event()
    release, calls, errors = live.SelectedCredentialLease.release, [], []

    def delayed(held):
        calls.append(held)
        caller._finish_client_attempt(state)  # Synchronous cleanup callback.
        entered.set()
        assert proceed.wait(5)
        release(held)
        if return_loss:
            raise OSError("synthetic release return loss")

    def run():
        try:
            prepare(f)
        except BaseException as error:
            errors.append(error)

    monkeypatch.setattr(live.SelectedCredentialLease, "release", delayed)
    context = copy_context()
    thread = Thread(target=lambda: context.run(run))
    h = compose()
    h.env.adapter.service = caller
    thread.start()
    try:
        assert entered.wait(5)
        assert state["release_started"] and not state.get("release_confirmed")
        assert not state.get("release_unknown") and state["enrollment_active"]
        assert not caller._release_attempt_lease(state)  # Started is not evidence.
        caller.close_admission()  # MainWindow closes its service; FakeWindow has no service wiring.
        close(h)
        pump(h)
        before = caller.observe_client_cleanup()
        for _ in range(3):
            caller._finish_client_attempt(state)
        assert caller.observe_client_cleanup() == before
        assert before[0] == 1 and state["lease"] is lease and calls == [lease]
        assert not h.env.store.close_calls and not h.app.quit_calls
    finally:
        proceed.set()
        thread.join(5)
    assert not thread.is_alive() and len(errors) == 1 and isinstance(errors[0], ResponsesTransportError)
    assert not state["enrollment_active"]
    assert bool(state.get("release_confirmed")) is not return_loss
    assert bool(state.get("release_unknown")) is return_loss
    caller._finish_client_attempt(state)
    if return_loss:
        pump(h)
        assert caller.observe_client_cleanup()[0] == 1 and state["lease"] is lease
        assert not h.env.store.close_calls and not h.app.quit_calls
    else:
        pump(h, lambda: h.app.quit_calls == 1)
        assert state == {} and caller.observe_client_cleanup()[0] == 0
        assert h.env.store.close_calls == h.app.quit_calls == 1 and h.participant.observe().settled
    assert calls == [lease] and not caller.accepts_new_requests


@pytest.mark.parametrize("phase", ["constructor", "sdk_constructor", "close"])
@pytest.mark.parametrize("return_loss", [False, True])
def test_http_failure_retains_attempt_without_starting_lease_release(monkeypatch, phase, return_loss):
    f = owned_source()
    state, caller, lease = f[4], f[4]["caller"], f[3]
    release = Mock(wraps=live.SelectedCredentialLease.release)
    monkeypatch.setattr(live.SelectedCredentialLease, "release", release)
    closes = []

    class Transport:
        closed = False

        def close(self):
            closes.append(self)
            if return_loss:
                self.closed = True
            raise OSError("synthetic HTTP close unknown")

    class PartialHttp:
        def __init__(self):
            assert state["http"] is self  # Retained before constructor effects.
            self.closed = False
            if phase == "constructor":
                raise OSError("synthetic partial HTTP constructor")

        def close(self):
            closes.append(self)
            if return_loss:
                self.closed = True
            raise OSError("synthetic HTTP close unknown")

    transport = state["transport"] = Transport()
    if phase == "constructor":
        with pytest.raises(OSError):
            caller._construct_owned(state, "http", PartialHttp)
        target = transport  # HTTP failed before publishing its owned transport.
    else:
        target = caller._construct_owned(state, "http", PartialHttp)
        if phase == "sdk_constructor":
            class PartialSdk:
                def __init__(self):
                    assert state["client"] is self
                    self.http = state["http"]
                    raise OSError("synthetic partial SDK constructor")
            with pytest.raises(OSError):
                caller._construct_owned(state, "client", PartialSdk)
            assert state["client"].http is target and not state.get("client_ready")
    for _ in range(3):
        caller._finish_client_attempt(state)
    assert closes == [target] and not state.get("client_cleanup_confirmed")
    assert not state.get("release_started") and state["lease"] is lease
    assert caller.observe_client_cleanup()[0] == 1 and not caller.accepts_new_requests
    release.assert_not_called()


@pytest.mark.parametrize("event,expected", [("normal", "FAILED"), ("stop", "CANCELLED"),
    ("appclose", "INTERRUPTED"), ("completed", "SUCCEEDED")])
def test_retired_product_request_keeps_release_unknown_without_replacing_terminal(monkeypatch, compose, tmp_path, event, expected):
    from app.models.character_activation import CharacterActivationPlan
    from app.models.character_profile import CharacterProfile
    from app.models.chat_submission import ChatSubmission
    from app.models.conversation import Conversation, ConversationState
    from app.models.persistence import LogicalOutcome
    from app.services.persistence_chat_execution import ChatExecutionFence
    from app.smoke.budget import RequestBudget
    from app.smoke.fakes import FakeClient, FakeStream
    from app.smoke.live_admission import AcceptedAdmissionRequest
    from app.smoke.trial import TrialPaths
    from test_persistence_chat_execution import drive
    from test_turn_persistence import CID

    h = compose()
    env = h.env
    pin, record, selection = inputs()
    instructions = CharacterProfile(**TrialPaths.character()).build_instructions()
    env.activation = env.coordinator.accept(CharacterActivationPlan("smoke-test", "Synthetic", instructions, None, None)).attempt
    request = env.registry.accept(env.activation, request_id="release-ownership")
    proposal = enrollment.enrollment_proposal(pin, record, selection)
    contract = proposal.contract_for(env.store.store_id, "smoke-test", CID.value)
    budget = RequestBudget(SimpleNamespace(root=proposal.root, identity=proposal.trial_id, contract={},
        quota=tmp_path / "quota"))
    rows = []  # Explicit Mock budget observation, not a new Fake registration.
    budget.inspect_trial = Mock(side_effect=lambda: rows[:])
    budget.reserve_trial = Mock(side_effect=AssertionError("enrollment is not a send"))
    if event == "completed":
        def reserve(request_id, conversation, store):
            assert not rows and (conversation, store) == (contract.binding.conversation_id, contract.binding.store_id)
            rows.append((1, request_id, conversation, store))
            budget.paths.quota.mkdir()
            (budget.paths.quota / "0001.json").write_bytes(b"synthetic quota observation")
            return 1
        budget.reserve_trial.side_effect = reserve
    grant = live.OfflineExecutionAuthorization(contract,
        live.LedgerIdentity("mock-only", (1,), (2,), (3,), (4,), "0" * 64, "1" * 64))
    acquisitions, states, calls = [], [], []

    def acquire(proof, lease):
        assert proof is None and caller._attempt.get()["lease"] is lease
        acquisitions.append(lease)
        return VALUE

    source = live.ScopedCredentialAdapter(selection, acquire, source_id=WINDOWS_USER_SOURCE)
    caller = live.PreparedLiveExecutionTransport(contract, grant, budget, source,
        live.ProductExecutionObserver(env.adapter), clock=fixed_clock())
    caller._execution_gate.issuer.load_offline = Mock(return_value=grant)
    env.adapter.service = caller
    release = live.SelectedCredentialLease.release

    def lost_once(lease):
        calls.append(lease)
        if event == "stop":
            env.adapter.cancel(execution)
        elif event == "appclose":
            close(h)
        release(lease)
        if len(calls) == 1:
            raise OSError("synthetic release return loss")

    def client_seam():
        state = caller._attempt.get()
        states.append(state)
        if event == "completed":
            request = AcceptedAdmissionRequest(contract, caller._wire_request.get())
            state["entered"] = True
            state["proof"] = caller._execution_gate.consume(request, caller._observe(request), selection)
            caller._known_consumed = state["proof"].slot
            state["lease"] = live.SelectedCredentialLease(selection, VALUE)
            acquisitions.append(state["lease"])
            client = FakeClient()  # No SDK constructor or network.
            client.close = Mock()
            state.update(client=client, client_ready=True)
            return client, True
        caller.prepare_credential_enrollment(pin, record, approved_windows_user=SID, observed_windows_user=SID)
        raise AssertionError("unknown release published a scope")

    monkeypatch.setattr(live.SelectedCredentialLease, "release", lost_once)
    monkeypatch.setattr(caller, "_acquire_client", client_seam)
    execution = env.adapter.prepare(request, ChatSubmission(1, "synthetic accepted input", 1),
        Conversation(CID, "smoke-test", ConversationState.LIVE), predecessor_resolved=True,
        fence=ChatExecutionFence(), accepted_at_us=101)
    drive(env, lambda: bool(env.pool.jobs))
    env.pool.run()
    drive(env, lambda: execution.retired)
    state = states[0]
    winner = env.core.inspect(execution.ticket).semantic
    terminal = env.store.terminal_commands[0]
    assert winner.state.value == expected and terminal.terminal_state.value == expected
    assert env.core.inspect(execution.ticket).logical_outcome is LogicalOutcome.TERMINAL_COMMITTED
    assert request not in env.registry.requests_for_activation(request.activation_id)
    assert env.adapter.pending_worker_count() == 0 and env.adapter.observe_shutdown().pending_cleanup == 1
    assert caller._attempt.get() is None and caller._pending_attempts[id(state)] is state
    assert state["lease"] is calls[0] is acquisitions[0] and state["release_unknown"]
    for _ in range(3):
        caller._finish_client_attempt(state)
        h.participant.notify_progress()
    close(h)
    pump(h)
    assert env.core.inspect(execution.ticket).semantic is winner
    assert env.store.terminal_commands == [terminal] and len(calls) == len(acquisitions) == 1
    assert len(env.store.initial_commands) == 1 and not h.app.quit_calls and not env.store.close_calls
    if event == "completed":
        assert terminal.assistant_text == FakeStream.TEXT and state["proof"].slot == 1
        assert len(rows) == caller._known_consumed == budget.reserve_trial.call_count == 1
        state["client"].close.assert_called_once()
    else:
        budget.reserve_trial.assert_not_called()


def test_unknown_release_preserves_unaccepted_product_editor(monkeypatch, product):
    from test_product_composition import select, send, rows
    from test_persistence_chat_execution import Provider
    f = owned_source()
    caller, state, lease = f[4]["caller"], f[4], f[3]
    release = live.SelectedCredentialLease.release
    calls = []

    def lose_return(held):
        calls.append(held)
        release(held)
        raise OSError("synthetic release return loss")

    monkeypatch.setattr(live.SelectedCredentialLease, "release", lose_return)
    with pytest.raises(ResponsesTransportError):
        prepare(f)
    caller._finish_client_attempt(state)
    env = product(provider=caller)
    try:
        select(env)
        text = "  synthetic unsent draft\u00a0 "
        send(env, text)
        assert env.window.message_input.text() == text and rows(env) == []
        assert not env.p.adapter.pending_worker_count() and calls == [lease]
        env.close.request_close()
        assert not env.quit_calls and caller.observe_client_cleanup()[0] == 1
    finally:
        # Fixture teardown owns its isolated UI/Store. This is not release
        # evidence or successful product shutdown: caller still holds UNKNOWN.
        env.p.adapter.service = Provider()
