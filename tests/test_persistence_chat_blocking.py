"""B1〜B3: paired evidence、submission、同期 dispatch の回帰。"""

from threading import Barrier, Event, Thread

import pytest

from app.models.conversation import TurnState
from app.services.openai_chat_service import OpenAIChatServiceCancelled
from app.workers.chat_worker import ChatWorker, ProviderEntryAcceptance
from app.workers.chat_worker_runner import ChatWorkerRunner
from app.services.turn_persistence import _Ticket
from test_persistence_chat_execution import Provider, drive, prepare, setup, sqlite_store
from test_persistence_chat_leaf_continuation import pending_handoff


def test_b1_repeated_entered_publication_failure_redrives(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    original = _Ticket.__setattr__
    armed = [True]

    def publish(record, name, value):
        if record.ticket is execution.ticket and name == "entered" and value and armed[0]:
            raise MemoryError("synthetic entered evidence publication failure")
        original(record, name, value)

    monkeypatch.setattr(_Ticket, "__setattr__", publish)
    env.pool.run()
    for _ in range(3):
        env.adapter.advance()
    assert len(env.provider.calls) == 1
    assert env.core.inspect(execution.ticket).semantic is None
    assert not execution.retired and not env.core.inspect(execution.ticket).retired
    armed[0] = False
    for _ in range(3):
        env.adapter.advance()
    assert env.core.provider_entered(execution.ticket)
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.SUCCEEDED
    assert execution.retired and len(env.provider.calls) == 1


def test_b2_pending_publication_failure_redrives_same_continuation(qapp, monkeypatch):
    from app.workers.chat_worker_runner import ChatWorkerExecutionHandle
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    original = ChatWorkerExecutionHandle.__setattr__
    armed = [True]

    def publish(handle, name, value):
        if handle is execution.handle and name == "invocation_continuation_pending" and value and armed[0]:
            raise MemoryError("synthetic continuation pending publication failure")
        original(handle, name, value)

    monkeypatch.setattr(ChatWorkerExecutionHandle, "__setattr__", publish)
    env.adapter.advance()
    job = env.runner._continuations[execution.handle.identity][1]
    assert not env.pool.jobs
    armed[0] = False
    env.adapter.advance()
    assert env.pool.jobs == [job]
    env.pool.run()
    env.adapter.advance()
    assert len(env.provider.calls) == 1 and execution.retired


def test_b3_synchronous_dispatch_does_not_block_threaded_cancel(qapp):
    env = setup()
    execution = prepare(env)
    cancelled = Event()
    threads = []
    observed = []

    def hook():
        observed.append(env.adapter._lock._is_owned())
        def cancel():
            env.adapter.cancel(execution)
            cancelled.set()
        thread = Thread(target=cancel)
        threads.append(thread)
        thread.start()
        observed.append(cancelled.wait(1))

    env.provider.hook = hook
    env.pool.start = env.pool.deliver
    env.adapter.advance()
    for thread in threads:
        thread.join(2)
    assert observed == [False, True]
    assert len(env.provider.calls) == 1
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.CANCELLED


def evidence_fault(env, execution, monkeypatch, *, method=False, failures=None):
    remaining = [failures]
    if method:
        original = env.core.record_provider_entry
        def record(*a, **k):
            if remaining[0] is None or remaining[0] > 0:
                if remaining[0] is not None:
                    remaining[0] -= 1
                raise MemoryError("synthetic entry evidence recording failure")
            return original(*a, **k)
        monkeypatch.setattr(env.core, "record_provider_entry", record)
    else:
        original = _Ticket.__setattr__
        def publish(record, name, value):
            if record.ticket is execution.ticket and name == "entered" and value:
                if remaining[0] is None or remaining[0] > 0:
                    if remaining[0] is not None:
                        remaining[0] -= 1
                    raise MemoryError("synthetic entered evidence publication failure")
            original(record, name, value)
        monkeypatch.setattr(_Ticket, "__setattr__", publish)
    return remaining


@pytest.mark.parametrize("method", [False, True])
@pytest.mark.parametrize("failures", [1, 2])
def test_b1_single_and_paired_synchronous_evidence_failures(qapp, monkeypatch, method, failures):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    remaining = evidence_fault(env, execution, monkeypatch, method=method, failures=failures)
    env.pool.run()
    drive(env, lambda: execution.retired)
    assert remaining == [0]
    assert len(env.provider.calls) == 1
    assert execution.control.provider_entry_attempt.acceptance is ProviderEntryAcceptance.ACCEPTED
    assert execution.entry_evidence_confirmed and env.core.provider_entered(execution.ticket)
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.SUCCEEDED


@pytest.mark.parametrize("method", [False, True])
@pytest.mark.parametrize("outcome,state,reason", [
    ("success", TurnState.SUCCEEDED, None),
    ("error", TurnState.FAILED, "provider_error"),
    ("unknown_cancel", TurnState.FAILED, "worker_finished_without_result"),
    ("cancel", TurnState.CANCELLED, "user_cancelled"),
    ("shutdown", TurnState.INTERRUPTED, "app_shutdown"),
])
def test_b1_pending_evidence_keeps_mailbox_winner_and_retirement_barrier(
    qapp, monkeypatch, method, outcome, state, reason,
):
    error = {"error": RuntimeError("synthetic provider failure"),
             "unknown_cancel": OpenAIChatServiceCancelled()}.get(outcome)
    env = setup(provider=Provider(error=error))
    execution = prepare(env)
    env.adapter.advance()
    worker, handle, snapshot = execution.worker, execution.handle, execution.snapshot
    remaining = evidence_fault(env, execution, monkeypatch, method=method)
    env.pool.run()
    if outcome == "cancel":
        env.adapter.cancel(execution)
    elif outcome == "shutdown":
        env.adapter.shutdown()
    winner = env.core.inspect(execution.ticket).semantic
    for _ in range(4):
        env.adapter.advance()
    assert len(env.provider.calls) == 1 and execution.control.provider_entry_committed
    assert not env.core.provider_entered(execution.ticket)
    assert not execution.physical_returned and not execution.retired
    assert not env.core.inspect(execution.ticket).retired
    assert env.core.observe().pending_handoffs > 0
    if winner is None:
        assert env.core.inspect(execution.ticket).semantic is None
        assert worker.pending_semantic_events()
    else:
        assert env.core.inspect(execution.ticket).semantic is winner
    remaining[0] = 0
    drive(env, lambda: execution.retired)
    decision = env.core.inspect(execution.ticket).semantic
    assert decision.state is state and decision.reason_code == reason
    if winner is not None:
        assert decision is winner
    assert execution.worker is worker and execution.handle is handle
    assert env.provider.calls == [snapshot] and execution.entry_evidence_confirmed
    assert env.core.provider_entered(execution.ticket)
    assert len(env.store.initial_commands) == len(env.store.terminal_commands) == 1


def test_b1_evidence_recovery_return_loss_uses_canonical_fact(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    record = env.core.record_provider_entry
    calls = []
    def lost(*a, **k):
        calls.append(1)
        assert record(*a, **k)
        raise MemoryError("synthetic evidence callback return loss")
    monkeypatch.setattr(env.core, "record_provider_entry", lost)
    env.pool.run()
    drive(env, lambda: execution.retired)
    assert calls and execution.entry_evidence_confirmed
    assert env.core.provider_entered(execution.ticket) and len(env.provider.calls) == 1
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.SUCCEEDED


def test_b1_core_cannot_reject_proven_entry_while_evidence_pending(qapp, monkeypatch):
    from app.models.persistence import PreparationFailure
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    remaining = evidence_fault(env, execution, monkeypatch, method=True)
    env.pool.run()
    with pytest.raises(RuntimeError, match="accepted entry"):
        env.core.reject_preparation(execution.ticket, PreparationFailure.PREPARATION_FAILED)
    with pytest.raises(RuntimeError, match="accepted entry"):
        env.core.worker_finished(execution.ticket, env.request, authority_valid=True)
    assert env.core.inspect(execution.ticket).semantic is None
    remaining[0] = 0
    assert not env.core.record_provider_entry(execution.ticket, object())
    drive(env, lambda: execution.retired)
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.SUCCEEDED


@pytest.mark.parametrize("boundary", ["pending", "submit_helper"])
@pytest.mark.parametrize("failures", [1, 3])
def test_b2_repeated_proven_presubmit_failures_reuse_exact_job(qapp, monkeypatch, boundary, failures):
    from app.workers.chat_worker_runner import ChatWorkerExecutionHandle
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    remaining = [failures]
    if boundary == "pending":
        original = ChatWorkerExecutionHandle.__setattr__
        def publish(handle, name, value):
            if handle is execution.handle and name == "invocation_continuation_pending" and value and remaining[0]:
                remaining[0] -= 1
                raise MemoryError("synthetic pending publication failure")
            original(handle, name, value)
        monkeypatch.setattr(ChatWorkerExecutionHandle, "__setattr__", publish)
    else:
        submit = env.runner._submit_invocation_continuation
        def presubmit(job):
            if remaining[0]:
                remaining[0] -= 1
                raise MemoryError("synthetic failure immediately before submission")
            submit(job)
        monkeypatch.setattr(env.runner, "_submit_invocation_continuation", presubmit)
    env.adapter.advance()
    job = env.runner._continuations[execution.handle.identity][1]
    for _ in range(failures - 1):
        env.adapter.advance()
    assert not env.pool.jobs and not job._submission_attempted
    assert not execution.physical_returned and not execution.retired
    env.adapter.advance()
    assert env.pool.jobs == [job] and job._submission_accepted
    for _ in range(3):
        env.adapter.advance()
    assert env.pool.jobs == [job]
    env.pool.run()
    drive(env, lambda: execution.retired)
    assert len(env.provider.calls) == 1 and env.runner.all_executions_completed()


@pytest.mark.parametrize("accepted", [False, True])
def test_b2_uncertain_or_accepted_return_loss_never_resubmits(qapp, monkeypatch, accepted):
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    submitted = []
    def lost(job):
        submitted.append(job)
        if accepted:
            env.pool.jobs.append(job)
        raise MemoryError("synthetic submission acceptance uncertainty")
    monkeypatch.setattr(env.pool, "start", lost)
    for _ in range(5):
        env.adapter.advance()
    assert len(submitted) == 1 and execution.handle.invocation_continuation_pending
    assert not execution.retired and not execution.physical_returned
    job = submitted[0]
    assert job._submission_attempted and not job._submission_accepted
    # Only explicit physical return can resolve an uncertain submission.
    env.pool.deliver(job)
    drive(env, lambda: execution.retired)
    assert len(submitted) == len(env.provider.calls) == 1


def test_b2_concurrent_resume_and_submission_reentry_are_single_delivery(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    barrier = Barrier(3)
    held, release = Event(), Event()
    errors = []
    submit = env.runner._submit_invocation_continuation
    def paused(job):
        held.set()
        assert release.wait(2)
        submit(job)
    monkeypatch.setattr(env.runner, "_submit_invocation_continuation", paused)
    def resume():
        try:
            barrier.wait(2)
            env.runner.continue_invocation(execution.worker, execution.handle, can_run=lambda: True)
        except BaseException as exc:
            errors.append(exc)
    threads = [Thread(target=resume) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait(2)
    assert held.wait(2)
    env.runner.continue_invocation(execution.worker, execution.handle, can_run=lambda: True)
    release.set()
    for thread in threads:
        thread.join(2)
    assert not errors and not any(thread.is_alive() for thread in threads)
    assert len(env.pool.jobs) == 1
    env.pool.run()
    drive(env, lambda: execution.retired)
    assert len(env.provider.calls) == 1


def test_b2_returned_continuation_cleanup_publication_redrives(qapp, monkeypatch):
    from app.workers.chat_worker_runner import ChatWorkerExecutionHandle
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    env.adapter.advance()
    job = env.pool.jobs[0]
    original = ChatWorkerExecutionHandle.__setattr__
    armed = [True]
    def publish(handle, name, value):
        if handle is execution.handle and name == "invocation_continuation_pending" and not value and armed[0]:
            raise MemoryError("synthetic returned continuation cleanup publication failure")
        original(handle, name, value)
    monkeypatch.setattr(ChatWorkerExecutionHandle, "__setattr__", publish)
    with pytest.raises(MemoryError):
        env.pool.run()
    for _ in range(3):
        env.adapter.advance()
    assert job._returned and env.runner.live_execution_count == 1 and not execution.retired
    assert len(env.provider.calls) == 1 and not env.pool.jobs
    armed[0] = False
    drive(env, lambda: execution.retired)
    assert env.runner.all_executions_completed() and len(env.provider.calls) == 1


def authority_locks(env, execution):
    locks = [env.adapter._lock, execution.fence._lock, env.registry._lock,
             execution.control._state_lock, env.adapter._gate._state_lock, env.core._lock,
             execution.request.admission._lock]
    return locks


@pytest.mark.parametrize("stage", ["start", "resume", "continuation"])
@pytest.mark.parametrize("action", ["cancel", "shutdown", "advance", "thread_cancel", "thread_shutdown", "thread_advance"])
def test_b3_all_synchronous_external_paths_release_authority_locks(qapp, monkeypatch, stage, action):
    env = setup()
    execution = prepare(env)
    if stage == "resume":
        reserve = env.adapter._reserve
        def lost(*a):
            reserve(*a)
            raise MemoryError("synthetic registration return loss")
        monkeypatch.setattr(env.adapter, "_reserve", lost)
        env.adapter.advance()
        monkeypatch.setattr(env.adapter, "_reserve", reserve)
    elif stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    winner = env.core.inspect(execution.ticket).semantic
    observations, threads = [], []
    def hook():
        observations.append(not any(lock._is_owned() for lock in authority_locks(env, execution)))
        callback = {"cancel": lambda: env.adapter.cancel(execution),
                    "shutdown": env.adapter.shutdown, "advance": env.adapter.advance}[action.removeprefix("thread_")]
        if action.startswith("thread_"):
            done = Event()
            def run():
                callback()
                done.set()
            thread = Thread(target=run)
            threads.append(thread)
            thread.start()
            observations.append(done.wait(2))
        else:
            callback()
        assert not execution.physical_returned
    env.provider.hook = hook
    env.pool.start = env.pool.deliver
    env.adapter.advance()
    for thread in threads:
        thread.join(2)
    assert observations and all(observations)
    drive(env, lambda: execution.retired)
    assert len(env.provider.calls) == 1
    if winner is not None:
        assert env.core.inspect(execution.ticket).semantic is winner


def test_b3_qthreadpool_and_sqlite_provider_boundary(sqlite_store, qapp):
    env = setup(sqlite_store)
    env.runner = env.adapter.runner = ChatWorkerRunner()
    execution = prepare(env)
    observed = []
    def hook():
        observed.append(not any(lock._is_owned() for lock in authority_locks(env, execution)))
        returned = Event()
        def observe_store():
            sqlite_store.observe()
            returned.set()
        thread = Thread(target=observe_store)
        thread.start()
        observed.append(returned.wait(2))
        thread.join(2)
    env.provider.hook = hook
    drive(env, lambda: execution.retired)
    from receipt_executor_helpers import drain_runner
    assert drain_runner(env.runner, 2000)
    assert observed == [True, True] and len(env.provider.calls) == 1
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.SUCCEEDED


def test_b3_factory_cleanup_and_terminal_callback_reentry_are_unlocked(qapp):
    observed = []
    class ResourceWorker(ChatWorker):
        def dispose_unstarted(self):
            observed.append(("cleanup", not env.adapter._lock._is_owned()))
            thread = Thread(target=env.adapter.advance)
            thread.start()
            thread.join(2)
            observed.append(("cleanup_thread", not thread.is_alive()))
            super().dispose_unstarted()
    def factory(*a, **k):
        observed.append(("factory", not env.adapter._lock._is_owned()))
        thread = Thread(target=lambda: env.adapter.cancel(execution))
        thread.start()
        thread.join(2)
        observed.append(("factory_thread", not thread.is_alive()))
        return ResourceWorker(*a, **k)
    def terminal(exact, decision):
        observed.append(("terminal", not any(lock._is_owned() for lock in authority_locks(env, exact))))
        assert env.core.inspect(exact.ticket).semantic is decision
        env.adapter.shutdown()
        env.adapter.advance()
    env = setup(worker_factory=factory, on_terminal=terminal)
    execution = prepare(env)
    drive(env, lambda: execution.retired)
    assert observed == [("factory", True), ("factory_thread", True), ("cleanup", True),
                        ("cleanup_thread", True), ("terminal", True)]
    assert not env.provider.calls and not env.pool.jobs
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.CANCELLED


@pytest.mark.parametrize("stage", ["allocate", "dispatch", "continuation", "cleanup", "terminal"])
def test_b3_reserved_action_before_external_call_is_redrivable(qapp, monkeypatch, stage):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    if stage == "cleanup":
        def factory(*a, **k):
            env.adapter.cancel(execution)
            return ChatWorker(*a, **k)
        env.adapter._factory = factory
    original = env.adapter._run_action
    lost = []
    def run(action):
        if action.kind == stage and not lost:
            lost.append(action)
            raise MemoryError("synthetic reserved action delivery failure")
        return original(action)
    monkeypatch.setattr(env.adapter, "_run_action", run)
    env.adapter.advance()
    if stage == "terminal":
        env.pool.run()
        env.adapter.advance()
    assert lost and execution.pending_action is lost[0] and not lost[0].started
    for _ in range(4):
        env.adapter.advance()
        if env.pool.jobs:
            env.pool.run()
    drive(env, lambda: execution.retired)
    assert len(env.provider.calls) == (0 if stage == "cleanup" else 1)


def test_b3_returned_action_publication_loss_never_repeats_dispatch(qapp, monkeypatch):
    from app.services.persistence_chat_execution import PersistenceChatExecution
    env = setup()
    execution = prepare(env)
    original = PersistenceChatExecution.__setattr__
    armed = [True]
    def publish(exact, name, value):
        action = exact.pending_action if exact is execution else None
        if (name == "pending_action" and value is None and action is not None
                and action.kind == "dispatch" and armed[0]):
            raise MemoryError("synthetic dispatch return publication loss")
        original(exact, name, value)
    monkeypatch.setattr(PersistenceChatExecution, "__setattr__", publish)
    env.pool.start = env.pool.deliver
    env.adapter.advance()
    assert execution.pending_action.returned and len(env.provider.calls) == 1
    for _ in range(3):
        env.adapter.advance()
    assert len(env.provider.calls) == 1 and not execution.retired
    armed[0] = False
    drive(env, lambda: execution.retired)
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("index", range(7))
def test_b3_guard_callback_retains_handoff_and_mailbox_until_unlocked(qapp, index):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    assert env.adapter.enter(execution)
    lock = authority_locks(env, execution)[index]
    with lock:
        execution.worker.run()
        assert not env.provider.calls
        assert env.core.inspect(execution.ticket).semantic is None
        assert execution.worker.pending_semantic_events()
    env.pool.run()  # original runnable physically returns; worker.run is not repeated
    env.adapter.advance()
    winner = env.core.inspect(execution.ticket).semantic
    assert winner.state is TurnState.FAILED and winner.reason_code == "worker_finished_without_result"
    assert len(env.pool.jobs) == 1
    env.pool.run()  # deliver the accepted handoff outside every authority scope
    drive(env, lambda: execution.retired)
    assert len(env.provider.calls) == 1 and env.core.inspect(execution.ticket).semantic is winner


@pytest.mark.parametrize("boundary", ["adapter_reservation", "runner_submit", "runner_publication", "continuation_publication"])
def test_shared_presubmit_publication_redrives_without_duplicate_execution(qapp, monkeypatch, boundary):
    from app.services.persistence_chat_execution import PersistenceChatExecution
    from app.workers.chat_worker_runner import ChatWorkerExecutionHandle, _InvocationContinuation
    env = setup()
    execution = prepare(env)
    if boundary == "continuation_publication":
        pending_handoff(env, execution, monkeypatch)
    remaining = [3]
    if boundary == "runner_submit":
        original = env.runner._submit_execution
        def submit(*a):
            if remaining[0]:
                remaining[0] -= 1
                raise MemoryError("synthetic undispatched submission preparation failure")
            original(*a)
        monkeypatch.setattr(env.runner, "_submit_execution", submit)
    else:
        cls, field = {
            "adapter_reservation": (PersistenceChatExecution, "dispatch_attempted"),
            "runner_publication": (ChatWorkerExecutionHandle, "_dispatch_attempted"),
            "continuation_publication": (_InvocationContinuation, "_submission_attempted"),
        }[boundary]
        original = cls.__setattr__
        def publish(obj, name, value):
            if name == field and value and remaining[0]:
                remaining[0] -= 1
                raise MemoryError("synthetic proven presubmit publication failure")
            original(obj, name, value)
        monkeypatch.setattr(cls, "__setattr__", publish)
    for _ in range(3):
        env.adapter.advance()
        assert not env.pool.jobs and not env.provider.calls
    worker = execution.worker
    env.adapter.advance()
    assert len(env.pool.jobs) == 1 and execution.worker is worker
    env.pool.run()
    drive(env, lambda: execution.retired)
    assert len(env.provider.calls) == 1 and env.runner.all_executions_completed()


def test_shared_allocated_phase_publication_loss_retains_factory_side_effect(qapp, monkeypatch):
    from app.services.persistence_chat_execution import AllocationPhase, PersistenceChatExecution
    workers = []
    def factory(*a, **k):
        worker = ChatWorker(*a, **k)
        workers.append(worker)
        return worker
    env = setup(worker_factory=factory)
    execution = prepare(env)
    armed = [True]
    original = PersistenceChatExecution.__setattr__
    def publish(exact, name, value):
        if exact is execution and name == "allocation_phase" and value is AllocationPhase.ALLOCATED and armed[0]:
            raise MemoryError("synthetic allocated phase publication failure")
        original(exact, name, value)
    monkeypatch.setattr(PersistenceChatExecution, "__setattr__", publish)
    for _ in range(3):
        env.adapter.advance()
    assert len(workers) == 1 and execution.allocation.worker is workers[0]
    assert not env.pool.jobs and not execution.retired
    armed[0] = False
    env.adapter.advance()
    assert len(env.pool.jobs) == 1 and execution.worker is workers[0]
    env.pool.run()
    drive(env, lambda: execution.retired)
    assert len(workers) == len(env.provider.calls) == 1


def test_shared_dispatch_return_flag_publication_redrives_from_action(qapp, monkeypatch):
    from app.services.persistence_chat_execution import PersistenceChatExecution
    env = setup()
    execution = prepare(env)
    original = PersistenceChatExecution.__setattr__
    armed = [True]
    def publish(exact, name, value):
        if exact is execution and name == "dispatch_returned" and value and armed[0]:
            raise MemoryError("synthetic dispatch return flag publication failure")
        original(exact, name, value)
    monkeypatch.setattr(PersistenceChatExecution, "__setattr__", publish)
    env.pool.start = env.pool.deliver
    for _ in range(3):
        env.adapter.advance()
    assert execution.pending_action.returned and not execution.dispatch_returned
    assert not execution.retired and len(env.provider.calls) == 1
    armed[0] = False
    drive(env, lambda: execution.retired)
    assert execution.dispatch_returned and len(env.provider.calls) == 1


def test_b2_cleanup_flag_return_loss_cannot_hide_retained_map_owner(qapp, monkeypatch):
    from app.workers.chat_worker_runner import ChatWorkerExecutionHandle
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    env.adapter.advance()
    original = ChatWorkerExecutionHandle.__setattr__
    armed = [True]
    def publish(handle, name, value):
        original(handle, name, value)
        if handle is execution.handle and name == "invocation_continuation_pending" and not value and armed[0]:
            raise MemoryError("synthetic cleanup flag return loss after publication")
    monkeypatch.setattr(ChatWorkerExecutionHandle, "__setattr__", publish)
    with pytest.raises(MemoryError):
        env.pool.run()
    for _ in range(3):
        env.adapter.advance()
    assert env.runner.live_execution_count == 1 and not execution.handle.invocation_continuation_pending
    assert not execution.physical_returned and not execution.retired
    assert len(env.provider.calls) == 1
    armed[0] = False
    drive(env, lambda: execution.retired)
    assert env.runner.all_executions_completed() and len(env.provider.calls) == 1


@pytest.mark.parametrize("after_publication", [False, True])
def test_shared_original_runner_return_evidence_publication_redrives(qapp, monkeypatch, after_publication):
    from app.workers.chat_worker_runner import ChatWorkerExecutionHandle
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    original = ChatWorkerExecutionHandle._mark_completed
    armed = [True]
    publications = []
    def mark(handle):
        publications.append(handle)
        if handle is execution.handle and armed[0]:
            if after_publication:
                original(handle)
            raise MemoryError("synthetic runner return evidence publication loss")
        original(handle)
    monkeypatch.setattr(ChatWorkerExecutionHandle, "_mark_completed", mark)
    with pytest.raises(MemoryError):
        env.pool.run()
    assert env.runner.owns_execution(execution.handle)
    for _ in range(3):
        env.adapter.advance()
    if after_publication:
        # Canonical completion survived caller return loss. Recovery releases
        # the retained owner without publishing the same fact again.
        assert execution.runner_returned and execution.physical_returned and execution.retired
        assert publications == [execution.handle] and env.runner.live_execution_count == 0
    else:
        assert not execution.runner_returned and not execution.physical_returned and not execution.retired
        assert env.runner.live_execution_count == 1
    assert len(env.provider.calls) == 1
    armed[0] = False
    drive(env, lambda: execution.retired)
    assert env.runner.all_executions_completed() and len(env.provider.calls) == 1
