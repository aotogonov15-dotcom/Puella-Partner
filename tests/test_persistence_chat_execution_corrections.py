"""Entry、prepare、cause、allocation の境界に対する fake 回帰検証。"""

from threading import Barrier, Thread

import pytest

from app.models.chat_execution import ChatExecutionEvent, ChatExecutionEventKind as E
from app.models.chat_submission import ChatSubmission
from app.models.persistence import PersistenceBlock, StopCause
from app.models.conversation import TurnState
from app.services.openai_chat_service import OpenAIChatServiceCancelled
from app.services.turn_persistence import PersistenceAdmissionClosed
from app.workers.chat_worker import ChatWorker
from app.workers.chat_worker_runner import ChatWorkerDispatchRejected

from test_persistence_chat_execution import Provider, prepare, setup


def revoke(env, execution, action):
    actions = {
        "stop": execution.control.request_stop,
        "gate": env.adapter._gate.close,
        "request": lambda: env.registry.release(env.request),
        "fence": execution.fence.revoke,
        "activation": lambda: env.request.admission.close(env.request.activation_id),
        "shutdown": env.adapter.shutdown,
        "cancel": lambda: env.adapter.cancel(execution),
        "terminal": lambda: env.core.cancel(execution.ticket, StopCause.SUPERSEDED),
    }
    actions[action]()


def assert_entry(env, execution, count):
    assert len(env.provider.calls) == count
    assert execution.control.provider_entry_committed is bool(count)
    assert env.core.provider_entered(execution.ticket) is bool(count)
    if count:
        assert env.provider.calls == [execution.snapshot]


@pytest.mark.parametrize("boundary", ["authorization", "evidence", "guard"])
@pytest.mark.parametrize("action", [None, "stop", "gate", "activation", "fence", "shutdown"])
def test_nested_entry_retains_invocation_owner(qapp, monkeypatch, boundary, action):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    nested = []
    armed = [True]

    def callback():
        if armed[0]:
            armed[0] = False
            nested.append(env.adapter.enter(execution))
            if action:
                revoke(env, execution, action)

    if boundary == "authorization":
        class ReentrantProvider(Provider):
            @property
            def accepts_new_requests(self):
                callback()
                return True
        env.provider = env.adapter.service = execution.worker.service = ReentrantProvider()
    elif boundary == "evidence":
        original = env.store.check_turn_evidence
        def check(*a, **k):
            original(*a, **k)
            callback()
        monkeypatch.setattr(env.store, "check_turn_evidence", check)
    else:
        from contextlib import contextmanager
        original = env.store.provider_entry_guard
        @contextmanager
        def guard(*a, **k):
            with original(*a, **k) as allowed:
                callback()
                yield allowed
        monkeypatch.setattr(env.store, "provider_entry_guard", guard)
    env.pool.run()
    assert nested == [False]
    assert_entry(env, execution, 0 if action else 1)


def test_sequential_entry_reservation_is_invoked_by_exact_worker(qapp):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    assert env.adapter.enter(execution)
    assert not env.adapter.enter(execution)
    env.pool.run()
    assert_entry(env, execution, 1)
    assert not env.adapter.enter(execution)


def test_concurrent_entry_reserves_one_worker_invocation(qapp):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    barrier = Barrier(3)
    entered, errors = [], []
    def entry():
        try:
            barrier.wait(3)
            entered.append(env.adapter.enter(execution))
        except BaseException as exc:
            errors.append(exc)
    threads = [Thread(target=entry) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait(3)
    for thread in threads:
        thread.join(3)
        assert not thread.is_alive()
    assert not errors and sorted(entered) == [False, True]
    env.pool.run()
    assert_entry(env, execution, 1)


def redrive(env, execution):
    return env.adapter.prepare(
        execution.request, execution.submission, execution.conversation,
        predecessor_resolved=True, fence=execution.fence, accepted_at_us=101,
    )


@pytest.mark.parametrize("failures", [1, 3])
def test_prepare_allocation_failure_before_registration_can_redrive(qapp, monkeypatch, failures):
    from app.services import turn_persistence as module
    env = setup()
    original = module.TurnTicket
    remaining = [failures]
    def allocate(*a, **k):
        if remaining[0]:
            remaining[0] -= 1
            raise MemoryError("synthetic pre-registration allocation failure")
        return original(*a, **k)
    monkeypatch.setattr(module, "TurnTicket", allocate)
    with pytest.raises(MemoryError):
        prepare(env)
    execution = env.adapter.execution_for(env.request)
    assert execution.ticket is None and env.core.ticket_for_request(env.request) is None
    for _ in range(failures - 1):
        with pytest.raises(MemoryError):
            redrive(env, execution)
        env.adapter.advance()
        assert env.adapter.execution_for(env.request) is execution
        assert not env.store.initial_commands
    assert redrive(env, execution) is execution
    env.adapter.advance()
    env.pool.run()
    assert_entry(env, execution, 1)
    assert len(env.store.initial_commands) == 1


def test_nonready_prepare_redrives_same_input_when_ready(qapp):
    env = setup()
    env.store.open = False
    with pytest.raises(PersistenceAdmissionClosed):
        prepare(env)
    execution = env.adapter.execution_for(env.request)
    env.store.open = True
    assert redrive(env, execution) is execution
    env.adapter.advance()
    env.pool.run()
    assert_entry(env, execution, 1)


@pytest.mark.parametrize("boundary", ["registered", "returned", "uncertain"])
def test_prepare_accepted_or_uncertain_never_duplicates(qapp, monkeypatch, boundary):
    env = setup()
    if boundary == "registered":
        monkeypatch.setattr(env.core, "_submit", lambda *a: (_ for _ in ()).throw(MemoryError()))
    else:
        original = env.core.prepare
        def lost(**kwargs):
            ticket = original(**kwargs)
            raise RuntimeError("synthetic accepted return loss")
        monkeypatch.setattr(env.core, "prepare", lost)
        if boundary == "uncertain":
            monkeypatch.setattr(env.core, "ticket_for_request", lambda *a: (_ for _ in ()).throw(MemoryError()))
    with pytest.raises((MemoryError, RuntimeError)):
        prepare(env)
    execution = env.adapter.execution_for(env.request)
    with pytest.raises(ValueError, match="already"):
        redrive(env, execution)
    assert len(env.core._tickets) == 1
    assert len(env.store.initial_commands) <= 1
    assert not env.provider.calls
    if boundary == "registered":
        assert env.core.inspect(execution.ticket).block is PersistenceBlock.SUBMISSION_FAILED


@pytest.mark.parametrize("action", ["cancel", "shutdown"])
def test_pre_registration_failure_does_not_redrive_stopped_input(qapp, monkeypatch, action):
    from app.services import turn_persistence as module
    env = setup()
    original = module.TurnTicket
    def fail(*a, **k):
        execution = env.adapter.execution_for(env.request)
        revoke(env, execution, action)
        raise MemoryError()
    monkeypatch.setattr(module, "TurnTicket", fail)
    with pytest.raises(MemoryError):
        prepare(env)
    execution = env.adapter.execution_for(env.request)
    monkeypatch.setattr(module, "TurnTicket", original)
    with pytest.raises(PersistenceAdmissionClosed):
        redrive(env, execution)
    assert env.core.ticket_for_request(env.request) is None
    assert not env.store.initial_commands and not env.provider.calls


@pytest.mark.parametrize("notification", ["event", "exception", "stop_flag"])
def test_unexplained_cancel_uses_worker_finish_domain(qapp, notification):
    provider = Provider(error=OpenAIChatServiceCancelled()) if notification == "exception" else Provider()
    env = setup(provider=provider)
    execution = prepare(env)
    env.adapter.advance()
    if notification == "exception":
        env.pool.run()
    else:
        assert env.adapter.enter(execution)
        if notification == "stop_flag":
            execution.control.request_stop()
        execution.worker._publish_semantic_event(ChatExecutionEvent(E.CANCELLED))
        execution.worker._publish_semantic_event(ChatExecutionEvent(E.FINISHED))
    winner = env.core.inspect(execution.ticket).semantic
    assert winner.state is TurnState.FAILED
    assert winner.reason_code == "worker_finished_without_result"
    env.adapter.cancel(execution)
    env.adapter.shutdown()
    if notification != "exception":
        env.pool.run()
    assert len(env.provider.calls) == 1
    assert execution.physical_returned
    assert env.core.inspect(execution.ticket).semantic is winner
    env.adapter.advance()
    assert execution.retired


@pytest.mark.parametrize("action,reason,state", [
    ("cancel", "user_cancelled", TurnState.CANCELLED),
    ("superseded", "superseded", TurnState.CANCELLED),
    ("activation", "activation_revoked", TurnState.CANCELLED),
    ("shutdown", "app_shutdown", TurnState.INTERRUPTED),
])
def test_known_cancel_cause_precedes_generic_event(qapp, action, reason, state):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    assert env.adapter.enter(execution)
    if action == "superseded":
        env.adapter.cancel(execution, StopCause.SUPERSEDED)
    else:
        revoke(env, execution, action)
    execution.worker._publish_semantic_event(ChatExecutionEvent(E.CANCELLED))
    winner = env.core.inspect(execution.ticket).semantic
    assert (winner.state, winner.reason_code) == (state, reason)
    env.pool.run()
    assert_entry(env, execution, 1)
    assert env.core.inspect(execution.ticket).semantic is winner


@pytest.mark.parametrize("action", ["request", "fence", "activation", "shutdown", "cancel", "terminal"])
def test_snapshot_callback_revocation_prevents_allocation(qapp, monkeypatch, action):
    allocations = []
    def factory(*a, **k):
        allocations.append(1)
        return ChatWorker(*a, **k)
    env = setup(worker_factory=factory)
    execution = prepare(env)
    env.core.advance()
    original = env.core.snapshot_for_execution
    def snapshot(*a):
        value = original(*a)
        assert value is not None
        revoke(env, execution, action)
        return value
    monkeypatch.setattr(env.core, "snapshot_for_execution", snapshot)
    env.adapter.advance()
    assert allocations == []
    assert env.pool.jobs == [] and env.runner.live_execution_count == 0
    assert_entry(env, execution, 0)


@pytest.mark.parametrize("action", [None, "request", "fence", "activation", "shutdown", "cancel", "terminal", "stop", "gate"])
def test_factory_callback_owns_allocated_but_undispatched_worker(qapp, action):
    allocations = []
    def factory(*a, **k):
        allocations.append(1)
        execution = env.adapter.execution_for(env.request)
        env.adapter.advance()
        assert not k["snapshot_entry"]()
        if action:
            revoke(env, execution, action)
        return ChatWorker(*a, **k)
    env = setup(worker_factory=factory)
    execution = prepare(env)
    env.adapter.advance()
    assert allocations == [1]
    if action:
        assert env.pool.jobs == [] and env.runner.live_execution_count == 0
        assert execution.physical_returned
        env.adapter.advance()
        assert execution.retired
        assert execution.worker.context_snapshot is None
        assert_entry(env, execution, 0)
    else:
        env.pool.run()
        assert_entry(env, execution, 1)


@pytest.mark.parametrize("action", [None, "stop", "gate", "activation", "shutdown"])
def test_commit_return_loss_keeps_worker_invocation_duty(qapp, monkeypatch, action):
    from contextlib import contextmanager
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    original = env.store.provider_entry_guard
    nested = []
    @contextmanager
    def guard(*a, **k):
        with original(*a, **k) as allowed:
            yield allowed
            nested.append(env.adapter.enter(execution))
            if action:
                revoke(env, execution, action)
            raise RuntimeError("synthetic return loss after paired commit")
    monkeypatch.setattr(env.store, "provider_entry_guard", guard)
    env.pool.run()
    assert nested == [False]
    assert_entry(env, execution, 1)


def test_provider_callback_nested_entry_is_not_a_second_invocation(qapp):
    nested = []
    env = setup(provider=Provider(hook=lambda: nested.append(env.adapter.enter(execution))))
    execution = prepare(env)
    env.adapter.advance()
    env.pool.run()
    assert nested == [False]
    assert_entry(env, execution, 1)


def test_direct_runtime_control_reentry_cannot_steal_paired_entry(qapp):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    nested = []
    class ReentrantProvider(Provider):
        @property
        def accepts_new_requests(self):
            nested.append(execution.control.begin_provider_entry(lambda: True))
            return True
    env.provider = env.adapter.service = execution.worker.service = ReentrantProvider()
    env.pool.run()
    assert nested == [False]
    assert_entry(env, execution, 1)


@pytest.mark.parametrize("action", [None, "cancel", "activation", "shutdown"])
def test_registration_validation_reentry_cannot_enter_reserved_worker(qapp, monkeypatch, action):
    env = setup()
    execution = prepare(env)
    original = env.registry.is_authoritative
    nested = []
    armed = [True]
    def check(request):
        value = original(request)
        if execution.handle is not None and armed[0]:
            armed[0] = False
            nested.append(env.adapter.enter(execution))
            if action:
                revoke(env, execution, action)
        return value
    monkeypatch.setattr(env.registry, "is_authoritative", check)
    env.adapter.advance()
    assert nested == [False]
    if action:
        assert not env.pool.jobs and env.runner.live_execution_count == 0
        assert execution.physical_returned
        assert_entry(env, execution, 0)
    else:
        env.pool.run()
        assert_entry(env, execution, 1)


@pytest.mark.parametrize("boundary", ["authorization", "initial_submission"])
def test_prepare_callback_reentry_has_one_exact_owner(qapp, monkeypatch, boundary):
    env = setup()
    nested = []
    def callback():
        execution = env.adapter.execution_for(env.request)
        with pytest.raises(ValueError, match="already"):
            redrive(env, execution)
        nested.append(execution)
    if boundary == "authorization":
        original = env.registry.is_authoritative
        armed = [True]
        def check(request):
            if armed[0]:
                armed[0] = False
                callback()
            return original(request)
        monkeypatch.setattr(env.registry, "is_authoritative", check)
    else:
        env.store.hook = lambda command: callback()
    execution = prepare(env)
    assert nested == [execution]
    assert len(env.core._tickets) == len(env.store.initial_commands) == 1
    env.adapter.advance()
    env.pool.run()
    assert_entry(env, execution, 1)


def test_concurrent_duplicate_prepare_has_one_ticket_and_write(qapp):
    from app.services.persistence_chat_execution import ChatExecutionFence
    env = setup()
    fence = ChatExecutionFence()
    barrier = Barrier(3)
    executions, errors = [], []
    def call():
        try:
            barrier.wait(3)
            executions.append(prepare(env, fence=fence))
        except BaseException as exc:
            errors.append(exc)
    threads = [Thread(target=call) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait(3)
    for thread in threads:
        thread.join(3)
        assert not thread.is_alive()
    assert len(executions) == len(errors) == 1 and isinstance(errors[0], ValueError)
    assert len(env.core._tickets) == len(env.store.initial_commands) == 1
    env.adapter.advance()
    env.pool.run()
    assert_entry(env, executions[0], 1)


def test_uncertain_absent_registration_stays_blocked_after_lookup_recovers(qapp, monkeypatch):
    from app.services.persistence_chat_execution import PreparationPhase
    env = setup()
    lookup = env.core.ticket_for_request
    calls = []
    def fail(**kwargs):
        calls.append(1)
        raise RuntimeError()
    monkeypatch.setattr(env.core, "prepare", fail)
    monkeypatch.setattr(env.core, "ticket_for_request", lambda *a: (_ for _ in ()).throw(MemoryError()))
    with pytest.raises(RuntimeError):
        prepare(env)
    execution = env.adapter.execution_for(env.request)
    monkeypatch.setattr(env.core, "ticket_for_request", lookup)
    env.adapter.advance()
    assert execution.preparation_phase is PreparationPhase.UNCERTAIN
    with pytest.raises(ValueError, match="already"):
        redrive(env, execution)
    assert calls == [1] and not env.store.initial_commands


def test_unaccepted_redrive_cannot_replace_accepted_input(qapp):
    env = setup()
    env.store.open = False
    with pytest.raises(PersistenceAdmissionClosed):
        prepare(env)
    execution = env.adapter.execution_for(env.request)
    env.store.open = True
    with pytest.raises(ValueError, match="accepted input"):
        env.adapter.prepare(
            env.request, ChatSubmission(1, "changed input", 7), execution.conversation,
            predecessor_resolved=True, fence=execution.fence, accepted_at_us=101,
        )
    assert not env.store.initial_commands
    assert redrive(env, execution) is execution


def test_low_level_stop_during_final_claim_does_not_stall_mailbox(qapp):
    armed = [False]
    def utc():
        if armed[0]:
            armed[0] = False
            execution.control.request_stop()
        return 105
    env = setup(owner_kwargs={"utc_clock": utc})
    execution = prepare(env)
    env.adapter.advance()
    armed[0] = True
    env.pool.run()
    winner = env.core.inspect(execution.ticket).semantic
    assert (winner.state, winner.reason_code) == (TurnState.FAILED, "worker_finished_without_result")
    assert execution.worker.pending_semantic_events() == ()
    env.adapter.advance()
    assert execution.retired


def test_semantic_mailbox_reentry_claims_before_terminal_callback(qapp):
    callbacks = []
    armed = [False]
    def utc():
        if armed[0]:
            armed[0] = False
            execution.worker._publish_semantic_event(ChatExecutionEvent(E.CANCELLED))
        return 105
    def terminal(execution, decision):
        assert env.core.inspect(execution.ticket).semantic is decision
        callbacks.append(env.adapter.enter(execution))
    env = setup(owner_kwargs={"utc_clock": utc}, on_terminal=terminal)
    execution = prepare(env)
    env.adapter.advance()
    armed[0] = True
    env.pool.run()
    env.adapter.advance()
    assert callbacks == [False]
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.SUCCEEDED
    assert len(env.store.terminal_commands) == 1


def test_retirement_before_prepare_return_loss_preserves_accepted_ticket(qapp, monkeypatch):
    env = setup()
    original = env.core.prepare
    captured = []
    def lost(**kwargs):
        ticket = original(**kwargs)
        captured.append(ticket)
        env.core.cancel(ticket, StopCause.SUPERSEDED)
        for _ in range(3):
            env.core.advance()
        assert env.core.inspect(ticket).retired
        assert env.core.ticket_for_request(env.request) is None
        raise RuntimeError("synthetic return loss after core retirement")
    monkeypatch.setattr(env.core, "prepare", lost)
    with pytest.raises(RuntimeError):
        prepare(env)
    execution = env.adapter.execution_for(env.request)
    assert execution.ticket is captured[0]
    with pytest.raises(ValueError, match="already"):
        redrive(env, execution)
    env.adapter.advance()
    assert execution.retired
    assert len(env.core._tickets) == len(env.store.initial_commands) == len(env.store.terminal_commands) == 1
    assert_entry(env, execution, 0)


def test_proven_unaccepted_core_attempt_does_not_depend_on_lookup_success(qapp, monkeypatch):
    from app.services import turn_persistence as module
    env = setup()
    allocate = module.TurnTicket
    lookup = env.core.ticket_for_request
    monkeypatch.setattr(module, "TurnTicket", lambda *a: (_ for _ in ()).throw(MemoryError()))
    monkeypatch.setattr(env.core, "ticket_for_request", lambda *a: (_ for _ in ()).throw(MemoryError()))
    with pytest.raises(MemoryError):
        prepare(env)
    execution = env.adapter.execution_for(env.request)
    monkeypatch.setattr(module, "TurnTicket", allocate)
    monkeypatch.setattr(env.core, "ticket_for_request", lookup)
    assert redrive(env, execution) is execution
    assert len(env.store.initial_commands) == 1


@pytest.mark.parametrize("action", ["request", "fence", "activation", "shutdown", "cancel", "terminal"])
def test_storage_observation_inside_snapshot_prevents_allocation(qapp, monkeypatch, action):
    allocations = []
    def factory(*a, **k):
        allocations.append(1)
        return ChatWorker(*a, **k)
    env = setup(worker_factory=factory)
    execution = prepare(env)
    env.core.advance()
    armed = [False]
    snapshot = env.core.snapshot_for_execution
    observe = env.store.observe
    def acquire(*a):
        armed[0] = True
        try:
            return snapshot(*a)
        finally:
            armed[0] = False
    def observation():
        value = observe()
        if armed[0]:
            armed[0] = False
            revoke(env, execution, action)
        return value
    monkeypatch.setattr(env.core, "snapshot_for_execution", acquire)
    monkeypatch.setattr(env.store, "observe", observation)
    env.adapter.advance()
    assert allocations == [] and env.pool.jobs == []
    assert env.runner.live_execution_count == 0
    assert_entry(env, execution, 0)


def test_dispatch_return_loss_after_inline_invocation_keeps_first_winner(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    def inline_then_lose_return(job):
        env.pool.deliver(job)
        raise RuntimeError("synthetic return loss after physical worker return")
    monkeypatch.setattr(env.pool, "start", inline_then_lose_return)
    env.adapter.advance()
    winner = env.core.inspect(execution.ticket).semantic
    assert winner.state is TurnState.SUCCEEDED
    assert_entry(env, execution, 1)
    assert execution.physical_returned and env.runner.live_execution_count == 0
    env.adapter.advance()
    assert execution.retired
    assert env.core.inspect(execution.ticket).semantic is winner
    assert len(env.store.initial_commands) == len(env.store.terminal_commands) == 1


@pytest.mark.parametrize("outcome", ["accepted", "rejected", "return_loss"])
def test_dispatcher_callback_cannot_enter_before_worker_or_dispatch_return(qapp, monkeypatch, outcome):
    env = setup()
    execution = prepare(env)
    start = env.pool.start
    nested = []
    def dispatch(job):
        nested.append(env.adapter.enter(execution))
        if outcome == "rejected":
            from app.workers.chat_delivery_executor import Acceptance
            env.pool._exact(job._executor_reservation).acceptance = Acceptance.REJECTED
            raise ChatWorkerDispatchRejected("synthetic positive rejection")
        start(job)
        if outcome == "return_loss":
            raise RuntimeError("synthetic dispatch return loss")
    monkeypatch.setattr(env.pool, "start", dispatch)
    env.adapter.advance()
    assert nested == [False]
    assert_entry(env, execution, 0)
    if outcome != "rejected":
        env.pool.run()
    assert_entry(env, execution, 1 if outcome == "accepted" else 0)
    assert execution.physical_returned


@pytest.mark.parametrize("boundary", ["currentness", "factory", "registration"])
def test_storage_admission_close_in_callback_does_not_dispatch(qapp, monkeypatch, boundary):
    allocations = []
    def factory(*a, **k):
        allocations.append(1)
        if boundary == "factory":
            env.store.open = False
        return ChatWorker(*a, **k)
    env = setup(worker_factory=factory)
    execution = prepare(env)
    if boundary != "factory":
        original = env.registry.is_authoritative
        def check(request):
            ready = original(request)
            at_boundary = (execution.snapshot is not None and execution.worker is None
                           if boundary == "currentness" else execution.handle is not None)
            if at_boundary:
                env.store.open = False
            return ready
        monkeypatch.setattr(env.registry, "is_authoritative", check)
    env.adapter.advance()
    assert len(allocations) == (0 if boundary == "currentness" else 1)
    assert env.pool.jobs == [] and env.runner.live_execution_count == 0
    assert_entry(env, execution, 0)
