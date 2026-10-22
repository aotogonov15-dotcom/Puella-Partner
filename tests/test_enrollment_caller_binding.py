"""Existing attempt custody + Mock grant/registry only; no real registration."""
from dataclasses import replace
from threading import Event, Thread
from contextvars import copy_context

import pytest

from app.smoke import credential_enrollment as enrollment
from app.smoke import live_execution as live
from app.smoke.responses_transport import ResponsesTransportError
from test_bounded_responses_transport import no_network_or_credentials
from test_credential_enrollment import VALUE
from test_credential_enrollment_wiring import owned_source, prepare, SID
from test_input_app_close import compose, close, pump


@pytest.mark.parametrize("fault", ["no_caller", "attempt", "lease", "trial", "authorization", "project",
    "credential", "store", "conversation", "retired", "cursor", "wire", "expired", "released",
    "cleanup", "owner_closed", "stopped", "observation", "grant", "real_grant", "borrowed_attached", "subclass"])
def test_caller_mismatch_refuses_before_dummy_acquisition(fault):
    f = owned_source()
    pin, record, source, lease, state, registry = f
    caller, request = state["caller"], state["request"]
    if fault == "no_caller":
        caller = None
    elif fault == "subclass":
        class Lookalike(live.PreparedLiveExecutionTransport):
            def _begin_credential_enrollment(self, *args):
                pass
            def _check_enrollment_owner(self, *args):
                pass
        caller = object.__new__(Lookalike)
    elif fault == "attempt":
        state = dict(state)  # Equal metadata is not the owned attempt.
    elif fault == "lease":
        lease = source._enrollment_lease(lease._scope)
    elif fault == "borrowed_attached":
        lease = source._enrollment_lease(lease._scope)
        lease._enrollment_owner = (id(caller), object())
        state["lease"] = lease  # Holder equality cannot launder another attempt's lease.
    elif fault in {"trial", "authorization", "project", "credential", "store", "conversation"}:
        contract = request.contract
        if fault == "authorization":
            contract = replace(contract, authorization_id="candidate:" + "f" * 32)
        elif fault in {"project", "credential"}:
            key = "project_id" if fault == "project" else "key_selection_id"
            contract = replace(contract, credentials=replace(contract.credentials, **{key: "other"}))
        else:
            contract = replace(contract, binding=replace(contract.binding, **{fault + "_id": "f" * 32}))
        request = replace(request, contract=contract)
    elif fault == "retired":
        caller._pending_attempts.clear()
    elif fault == "cursor":
        caller._attempt.set(dict(state))
    elif fault == "wire":
        caller._wire_request.set(replace(request.wire_request))
    elif fault == "expired":
        from test_credential_enrollment_wiring import fixed_clock
        caller.admission_clock = fixed_clock(request.contract.expires_at)
    elif fault == "released":
        lease.release()
    elif fault == "cleanup":
        state["cleanup_started"] = True
    elif fault == "owner_closed":
        caller.close_admission()
    elif fault == "stopped":
        state["cancelled"] = lambda: True
    elif fault == "observation":
        caller._observe = lambda _: live.ProductAdmissionObservation(True, True, True, True, False)
    elif fault == "grant":
        caller._execution_gate.issuer.load_offline.return_value = None
    else:
        grant = caller._execution_gate.authorization
        caller._execution_gate.authorization = live.RealExecutionAuthorization(grant.contract, grant.ledger)
    with pytest.raises(ResponsesTransportError):
        enrollment.prepare_owned_credential_scope(pin, record, source, lease,
            caller=caller, request=request, attempt=state, approved_windows_user=SID, observed_windows_user=SID)
    registry.OpenKey.assert_not_called()


@pytest.mark.parametrize("change", ["cleanup", "stop", "close", "owner", "selection", "request"])
def test_owner_changes_inside_getter_publish_nothing_and_keep_exact_custody(change):
    def acquire(lease, registry):
        caller = f[4]["caller"]
        if change == "cleanup":
            caller._finish_client_attempt(f[4])
            before = caller.observe_client_cleanup()
            caller._finish_client_attempt(f[4])
            assert caller.observe_client_cleanup() == before
            assert f[4]["lease"] is lease and lease._scope is not None
        elif change == "stop":
            f[4]["cancelled"] = lambda: True
        elif change == "close":
            caller.close_admission()
        elif change == "owner":
            caller._attempt.set(None)
        elif change == "selection":
            f[2].selection = replace(f[2].selection, project_id="other")
        else:
            f[4]["request"] = replace(f[4]["request"])
        return VALUE
    f = owned_source(acquire)
    with pytest.raises(ResponsesTransportError):
        prepare(f)
    state, caller = f[4], f[4]["caller"]
    assert state["lease"] is f[3] and caller.observe_client_cleanup()[0] == 1
    assert not state["enrollment_active"]
    with pytest.raises(ResponsesTransportError):
        prepare(f)


def test_synchronous_reentry_duplicate_callback_and_return_loss_never_reacquire():
    calls = []
    def acquire(lease, registry):
        calls.append(True)
        with pytest.raises(ResponsesTransportError):
            prepare(f)
        assert f[4]["enrollment_active"]
        return VALUE
    f = owned_source(acquire)
    def lose_return():
        prepare(f)
        raise RuntimeError("synthetic caller return loss")
    with pytest.raises(RuntimeError):
        lose_return()
    with pytest.raises(ResponsesTransportError):
        prepare(f)
    assert calls == [True] and f[4]["lease"] is f[3]
    assert f[4]["enrollment_started"] and f[4]["enrollment_complete"] and not f[4]["enrollment_active"]


def test_competing_context_cannot_enter_same_attempt_twice():
    entered, leave = Event(), Event()
    calls, results = [], []
    def acquire(lease, registry):
        calls.append(True)
        entered.set()
        assert leave.wait(5)
        return VALUE
    f = owned_source(acquire)
    def run():
        try:
            results.append(prepare(f))
        except BaseException as error:
            results.append(type(error))
    context = copy_context()
    thread = Thread(target=lambda: context.run(run))
    thread.start()
    try:
        assert entered.wait(5)
        with pytest.raises(ResponsesTransportError):
            prepare(f)
    finally:
        leave.set()
        thread.join(5)
    assert not thread.is_alive() and len(results) == 1 and not isinstance(results[0], type)
    assert calls == [True]


def test_caller_entry_retains_before_getter_and_uses_same_appclose_attempt():
    f = owned_source()
    state, caller = f[4], f[4]["caller"]
    old = state.pop("lease")
    old.release()
    result = caller.prepare_credential_enrollment(f[0], f[1], approved_windows_user=SID, observed_windows_user=SID)
    result.verify_credential(f[2].selection, VALUE)
    assert state["lease"] is not old and state["enrollment_started"]
    caller._finish_client_attempt(state)
    assert caller.observe_client_cleanup()[0] == 0 and state == {}


def test_enrollment_close_unknown_blocks_new_requests_on_existing_owner():
    def acquire(lease, registry):
        registry.CloseKey.side_effect = RuntimeError("synthetic close unknown")
        from app.smoke.windows_user_credential import _query_user_value
        return _query_user_value(lease, registry)
    f = owned_source(acquire)
    with pytest.raises(ResponsesTransportError):
        prepare(f)
    caller, state = f[4]["caller"], f[4]
    for _ in range(2):
        caller._finish_client_attempt(state)
    assert caller.observe_client_cleanup()[0] == 1 and state["lease"] is f[3]
    assert not caller.accepts_new_requests and f[3]._source_resource is not None
    from app.services.openai_chat_service import OpenAIChatServiceError
    with pytest.raises(OpenAIChatServiceError):
        caller.stream_snapshot_with_metrics(state["snapshot"])
    f[5].CloseKey.assert_called_once()


def test_cancel_observation_can_reenter_cleanup_without_deadlock():
    f = owned_source()
    state, caller = f[4], f[4]["caller"]
    def cancelled():
        caller._finish_client_attempt(state)
        return False
    state["cancelled"] = cancelled
    with pytest.raises(ResponsesTransportError):
        prepare(f)
    assert state["enrollment_cleanup_requested"] and not state["enrollment_active"]
    f[5].OpenKey.assert_not_called()


@pytest.mark.parametrize("unknown", [False, True])
def test_enrollment_uses_existing_product_appclose_barrier(compose, unknown):
    def acquire(lease, registry):
        close(h)
        h.participant.notify_progress()
        assert h.env.adapter.observe_shutdown().pending_cleanup == 1 and not h.app.quit_calls
        if unknown:
            registry.CloseKey.side_effect = RuntimeError("synthetic close unknown")
        from app.smoke.windows_user_credential import _query_user_value
        return _query_user_value(lease, registry)
    f = owned_source(acquire)
    caller, state = f[4]["caller"], f[4]
    h = compose()
    h.env.adapter.service = caller
    caller._observe = lambda _: live.ProductAdmissionObservation(True, True, True,
        not h.env.adapter._shutdown, True)  # Same AppClose fact as ProductExecutionObserver.
    with pytest.raises(ResponsesTransportError):
        prepare(f)
    caller._finish_client_attempt(state)
    close(h)
    if unknown:
        pump(h)
        assert h.participant.observe().adapters[0].pending_cleanup == 1
        assert not h.app.quit_calls and not h.env.store.close_calls
    else:
        pump(h, lambda: h.app.quit_calls == 1)
        assert h.participant.observe().settled and caller.observe_client_cleanup()[0] == 0
