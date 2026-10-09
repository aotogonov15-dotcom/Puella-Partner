"""F1/F2: rejection settlement と延期 allocation の fresh call-start。"""

from threading import Event, Thread

import pytest

from app.models.conversation import TurnState
from app.models.persistence import PersistenceBlock
from app.services.persistence_chat_execution import AllocationPhase, PersistenceChatExecution
from app.workers.chat_worker import ChatWorker
from app.workers.chat_worker_runner import ChatWorkerDispatchRejected, ChatWorkerExecutionHandle
from test_persistence_chat_action_lifecycle import finish
from test_persistence_chat_execution import prepare, setup
from test_persistence_chat_leaf_continuation import invalidate, pending_handoff


def rejected_execution(monkeypatch, source):
    env = setup()
    execution = prepare(env)
    if source.startswith("reservation"):
        reserve = env.adapter._reserve

        def reject(*args):
            if source == "reservation":
                reserve(*args)
            raise ChatWorkerDispatchRejected("synthetic explicit reservation rejection")

        monkeypatch.setattr(env.adapter, "_reserve", reject)
    else:
        env.pool.error = ChatWorkerDispatchRejected("synthetic explicit pool rejection")
    return env, execution


@pytest.mark.parametrize("source", ["reservation", "reservation_unpublished", "pool"])
@pytest.mark.parametrize("publication", ["rejected", "completed"])
@pytest.mark.parametrize("stop", [None, "cancel", "shutdown"])
def test_f1_repeated_rejection_publication_failure_keeps_exact_owner(qapp, monkeypatch, source, publication, stop):
    env, execution = rejected_execution(monkeypatch, source)
    armed = [True]
    name = "_mark_" + publication
    publish = getattr(ChatWorkerExecutionHandle, name)

    def fault(handle):
        if armed[0]:
            raise MemoryError("synthetic settlement publication failure")
        publish(handle)

    monkeypatch.setattr(ChatWorkerExecutionHandle, name, fault)
    env.adapter.advance()
    handle = execution.handle
    assert handle is not None and env.runner.owns_execution(handle)
    assert handle.rejection_confirmed
    assert handle.dispatch_rejected is (publication == "completed")
    winner = env.core.inspect(execution.ticket).semantic
    if stop == "cancel":
        env.adapter.cancel(execution)
    elif stop == "shutdown":
        env.adapter.shutdown()
    for _ in range(3):
        env.adapter.advance()
        assert env.runner.owns_execution(handle)
        assert not execution.physical_returned and not execution.retired
        assert not env.pool.jobs and not env.provider.calls
    armed[0] = False
    finish(env, execution)
    assert execution.handle is handle and handle.dispatch_rejected and handle.is_return_settled()
    assert execution.allocation_cleanup_completed and execution.physical_returned
    assert env.core.inspect(execution.ticket).semantic is winner
    assert not env.provider.calls


@pytest.mark.parametrize("source", ["reservation", "reservation_unpublished", "pool"])
@pytest.mark.parametrize("publication", ["rejected", "completed"])
def test_f1_publication_return_loss_does_not_duplicate_facts(qapp, monkeypatch, source, publication):
    env, execution = rejected_execution(monkeypatch, source)
    calls = {"rejected": 0, "completed": 0}
    armed = [True]
    for kind in calls:
        original = getattr(ChatWorkerExecutionHandle, "_mark_" + kind)

        def publish(handle, _original=original, _kind=kind):
            calls[_kind] += 1
            _original(handle)
            if _kind == publication and armed[0]:
                armed[0] = False
                raise MemoryError("synthetic settlement return loss")

        monkeypatch.setattr(ChatWorkerExecutionHandle, "_mark_" + kind, publish)
    finish(env, execution)
    assert calls == {"rejected": 1, "completed": 1}
    assert execution.handle.dispatch_rejected and execution.handle.is_return_settled()
    assert not env.provider.calls


def defer_allocation(env, execution):
    # Natural reentry: advance cannot call a factory under an outer admission.
    with execution.request.admission._scoped_start_guard(execution.request.activation_id):
        env.adapter.advance()
        action = execution.pending_action
        assert action is not None and action.kind == "allocate"
        assert not action.call.started and not action.frame_active
        assert execution.allocation_phase is AllocationPhase.IN_PROGRESS
        assert execution.worker is None
    return action


@pytest.mark.parametrize("cause", ["cancel", "shutdown", "storage", "mismatch", "fence", "request",
                                   "activation", "terminal", "materialization", "snapshot", "binding", "eligibility"])
def test_f2_natural_deferred_allocation_revalidates_before_factory(qapp, monkeypatch, cause):
    counts = {"factory": 0, "registration": 0, "dispatch": 0}

    def factory(*args, **kwargs):
        counts["factory"] += 1
        return ChatWorker(*args, **kwargs)

    env = setup(worker_factory=factory)
    execution = prepare(env)
    for name, kind, target in [("_reserve", "registration", env.adapter), ("start", "dispatch", env.pool)]:
        original = getattr(target, name)

        def tracked(*args, _original=original, _kind=kind, **kwargs):
            counts[_kind] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(target, name, tracked)
    action = defer_allocation(env, execution)
    invalidate(env, execution, cause)
    winner = env.core.inspect(execution.ticket).semantic
    for _ in range(8):
        env.adapter.advance()
    assert counts == {"factory": 0, "registration": 0, "dispatch": 0}
    assert not action.call.started and execution.pending_action is None
    assert execution.worker is None and execution.allocation.worker is None and execution.handle is None
    assert execution.physical_returned and env.adapter.pending_worker_count() == 0
    assert env.runner.all_executions_completed() and not env.pool.jobs and not env.provider.calls
    if winner is not None:
        assert env.core.inspect(execution.ticket).semantic is winner
    if cause == "mismatch":
        assert env.core.inspect(execution.ticket).block is PersistenceBlock.EVIDENCE_MISMATCH
    elif cause not in ("storage", "binding", "materialization", "eligibility"):
        assert execution.retired


def test_f2_healthy_deferred_allocation_runs_once(qapp):
    calls = []

    def factory(*args, **kwargs):
        calls.append(1)
        return ChatWorker(*args, **kwargs)

    env = setup(worker_factory=factory)
    execution = prepare(env)
    action = defer_allocation(env, execution)
    finish(env, execution)
    assert calls == [1] and action.call.succeeded
    assert len(env.provider.calls) == 1
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.SUCCEEDED


@pytest.mark.parametrize("cause", ["cancel", "shutdown", "storage", "mismatch", "fence", "request",
                                   "activation", "terminal", "materialization", "snapshot", "binding"])
def test_f2_authority_loss_inside_factory_keeps_allocated_cleanup(qapp, cause):
    workers = []

    def factory(*args, **kwargs):
        worker = ChatWorker(*args, **kwargs)
        workers.append(worker)
        invalidate(env, execution, cause)
        return worker

    env = setup(worker_factory=factory)
    execution = prepare(env)
    defer_allocation(env, execution)
    for _ in range(8):
        env.adapter.advance()
    assert len(workers) == 1 and execution.worker is workers[0]
    assert execution.allocation_cleanup_completed and execution.physical_returned
    assert execution.handle is None and env.runner.all_executions_completed()
    assert not env.pool.jobs and not env.provider.calls


@pytest.mark.parametrize("publication", ["rejected", "completed"])
def test_f1_reject_unstarted_retains_fact_and_cleanup_owner(qapp, monkeypatch, publication):
    env = setup()
    execution = prepare(env)
    submit = env.runner._submit_execution

    def presubmit(*args):
        raise MemoryError("synthetic proven unsubmitted registration")

    monkeypatch.setattr(env.runner, "_submit_execution", presubmit)
    env.adapter.advance()
    handle = execution.handle
    assert handle is not None and not execution.dispatch_attempted
    original = getattr(ChatWorkerExecutionHandle, "_mark_" + publication)
    armed = [True]

    def publish(exact):
        if armed[0]:
            raise MemoryError("synthetic unstarted rejection settlement")
        original(exact)

    monkeypatch.setattr(ChatWorkerExecutionHandle, "_mark_" + publication, publish)
    env.adapter.cancel(execution)
    for _ in range(3):
        env.adapter.advance()
        assert handle.rejection_confirmed and env.runner.owns_execution(handle)
        assert not execution.physical_returned and not execution.retired
    armed[0] = False
    monkeypatch.setattr(env.runner, "_submit_execution", submit)
    finish(env, execution)
    assert execution.handle is handle and handle.is_return_settled()
    assert execution.allocation_cleanup_completed and not env.pool.jobs and not env.provider.calls


@pytest.mark.parametrize("stop", ["cancel", "shutdown"])
def test_f1_cross_thread_stop_during_rejection_publication(qapp, monkeypatch, stop):
    env, execution = rejected_execution(monkeypatch, "pool")
    original = ChatWorkerExecutionHandle._mark_rejected
    observed, threads = [], []
    armed = [True]

    def publish(handle):
        if armed[0]:
            done = Event()

            def other_thread():
                if stop == "cancel":
                    env.adapter.cancel(execution)
                else:
                    env.adapter.shutdown()
                done.set()

            thread = Thread(target=other_thread)
            threads.append(thread)
            thread.start()
            observed.append(done.wait(2))
            raise MemoryError("synthetic rejection settlement paused after stop")
        original(handle)

    monkeypatch.setattr(ChatWorkerExecutionHandle, "_mark_rejected", publish)
    env.adapter.advance()
    winner = env.core.inspect(execution.ticket).semantic
    assert observed and all(observed) and env.runner.owns_execution(execution.handle)
    assert winner.state is (TurnState.CANCELLED if stop == "cancel" else TurnState.INTERRUPTED)
    armed[0] = False
    finish(env, execution)
    for thread in threads:
        thread.join(2)
        assert not thread.is_alive()
    assert env.core.inspect(execution.ticket).semantic is winner and not env.provider.calls


def test_f1_continuation_rejection_keeps_completion_publication_owner(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    env.pool.error = ChatWorkerDispatchRejected("synthetic explicit continuation rejection")
    original = ChatWorkerExecutionHandle.__setattr__
    armed = [True]

    def publish(handle, name, value):
        if handle is execution.handle and name == "invocation_continuation_pending" and not value and armed[0]:
            raise MemoryError("synthetic continuation completion publication")
        original(handle, name, value)

    monkeypatch.setattr(ChatWorkerExecutionHandle, "__setattr__", publish)
    env.adapter.advance()
    handle, job = env.runner._continuations[execution.handle.identity]
    winner = env.core.inspect(execution.ticket).semantic
    for _ in range(3):
        env.adapter.advance()
        assert env.runner._continuations[handle.identity][1] is job and job._rejected[0]
        assert not job._return_fact[0]  # rejection never fabricates a run return
        assert not execution.physical_returned and not execution.retired
        assert not env.pool.jobs and not env.provider.calls
    armed[0] = False
    env.pool.error = None
    finish(env, execution)
    assert env.core.inspect(execution.ticket).semantic is winner
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("field", ["allocation_phase", "pending_action"])
@pytest.mark.parametrize("after_publication", [False, True])
def test_f2_invalidated_reservation_settlement_publication_redrives(qapp, monkeypatch, field, after_publication):
    calls = []

    def factory(*args, **kwargs):
        calls.append(1)
        return ChatWorker(*args, **kwargs)

    env = setup(worker_factory=factory)
    execution = prepare(env)
    action = defer_allocation(env, execution)
    env.adapter.cancel(execution)
    winner = env.core.inspect(execution.ticket).semantic
    original = PersistenceChatExecution.__setattr__
    armed = [True]

    def publish(exact, name, value):
        if exact is execution and action.invalidated[0] and name == field and armed[0]:
            if after_publication:
                original(exact, name, value)
            raise MemoryError("synthetic invalidated reservation settlement publication")
        original(exact, name, value)

    monkeypatch.setattr(PersistenceChatExecution, "__setattr__", publish)
    for _ in range(3):
        env.adapter.advance()
    assert action.invalidated[0] and not action.call.started and not calls
    armed[0] = False
    finish(env, execution)
    assert execution.physical_returned and execution.pending_action is None
    assert env.core.inspect(execution.ticket).semantic is winner and not env.provider.calls


@pytest.mark.parametrize("stop", [None, "cancel", "shutdown"])
def test_f2_call_start_revalidation_failure_retains_same_uncalled_action(qapp, monkeypatch, stop):
    calls = []

    def factory(*args, **kwargs):
        calls.append(1)
        return ChatWorker(*args, **kwargs)

    env = setup(worker_factory=factory)
    execution = prepare(env)
    action = defer_allocation(env, execution)
    original = env.core.commit_execution_admission
    armed = [True]

    def check(*args, **kwargs):
        if armed[0]:
            raise MemoryError("synthetic call-start eligibility observation failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(env.core, "commit_execution_admission", check)
    for _ in range(3):
        env.adapter.advance()
        assert execution.pending_action is action and not action.call.started
        assert not calls and not execution.physical_returned
    if stop:
        invalidate(env, execution, stop)
    armed[0] = False
    finish(env, execution)
    assert len(calls) == (0 if stop else 1)
    assert len(env.provider.calls) == (0 if stop else 1)
