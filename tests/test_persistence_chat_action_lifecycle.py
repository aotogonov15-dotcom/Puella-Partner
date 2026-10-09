"""C1〜C4: outermost drain、予約、実呼出し、物理帰還の回帰。"""

from threading import Event, Thread

import pytest

from app.services.persistence_chat_execution import _ExecutionAction
from app.models.chat_execution import ChatExecutionEvent, ChatExecutionEventKind
from app.models.conversation import TurnState
from app.workers.chat_worker import ChatWorker
from app.workers.chat_worker_runner import _InvocationContinuation
from test_persistence_chat_execution import prepare, setup
from test_persistence_chat_leaf_continuation import pending_handoff


def finish(env, execution):
    for _ in range(8):
        env.adapter.advance()
        while env.pool.jobs:
            env.pool.run()
    assert execution.retired and env.runner.all_executions_completed()


@pytest.mark.parametrize("stop", ["cancel", "shutdown"])
def test_c1_nested_advance_drains_only_after_outermost_unlock(qapp, stop):
    observed, threads = [], []
    def terminal(exact, decision):
        observed.append(not env.adapter._lock._is_owned())
        done = Event()
        def other_thread():
            env.adapter.cancel(exact)
            env.adapter.shutdown()
            done.set()
        thread = Thread(target=other_thread)
        threads.append(thread)
        thread.start()
        observed.append(done.wait(1))
        env.adapter.advance()
    env = setup(on_terminal=terminal)
    execution = prepare(env)
    with env.adapter._lock:
        with env.adapter._lock:
            if stop == "cancel":
                env.adapter.cancel(execution)
            else:
                env.adapter.shutdown()
            env.adapter.advance()
            env.adapter.advance()
            assert not observed
        assert not observed
    env.adapter.advance()
    for thread in threads:
        thread.join(2)
    assert observed == [True, True]
    finish(env, execution)
    assert not env.provider.calls


def test_c2_reservation_return_loss_reuses_proven_unsubmitted_job(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    original = _InvocationContinuation.__setattr__
    armed = [True]
    def publish(job, name, value):
        original(job, name, value)
        if name == "_submission_in_progress" and value and armed[0]:
            armed[0] = False
            raise MemoryError("synthetic reservation return loss")
    monkeypatch.setattr(_InvocationContinuation, "__setattr__", publish)
    env.adapter.advance()
    job = env.runner._continuations[execution.handle.identity][1]
    assert not env.pool.jobs and not job._submission_attempted
    env.adapter.advance()
    assert env.pool.jobs == [job]
    finish(env, execution)
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("stage", ["allocate", "dispatch", "continuation", "cleanup", "terminal"])
@pytest.mark.parametrize("after_publication", [False, True])
def test_c3_physical_return_survives_returned_publication_failure(qapp, monkeypatch, stage, after_publication):
    counts = {"allocate": 0, "dispatch": 0, "continuation": 0, "cleanup": 0, "terminal": 0}
    class ResourceWorker(ChatWorker):
        def dispose_unstarted(self):
            counts["cleanup"] += 1
            super().dispose_unstarted()
    def factory(*a, **k):
        counts["allocate"] += 1
        if stage == "cleanup":
            env.adapter.cancel(execution)
        return ResourceWorker(*a, **k)
    def terminal(*a):
        counts["terminal"] += 1
    env = setup(worker_factory=factory, on_terminal=terminal)
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    for name, field in [("start", "dispatch"), ("continue_invocation", "continuation")]:
        original_call = getattr(env.runner, name)
        def tracked(*a, _call=original_call, _field=field, **k):
            counts[_field] += 1
            return _call(*a, **k)
        monkeypatch.setattr(env.runner, name, tracked)
    original = _ExecutionAction.__setattr__
    armed, returned = [True], []
    def publish(action, name, value):
        if name == "returned" and value and action.kind == stage and armed[0]:
            returned.append(action)
            if after_publication:
                original(action, name, value)
            raise MemoryError("synthetic return publication failure")
        original(action, name, value)
    monkeypatch.setattr(_ExecutionAction, "__setattr__", publish)
    env.adapter.advance()
    if stage == "terminal":
        env.pool.run()
        env.adapter.advance()
    assert returned and execution.pending_action is returned[0]
    before = counts.copy()
    for _ in range(3):
        env.adapter.advance()
    assert counts == before
    armed[0] = False
    finish(env, execution)
    assert counts[stage] == 1
    assert len(env.provider.calls) == (0 if stage == "cleanup" else 1)


def test_c4_execute_entry_failure_does_not_count_as_runner_call(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    original = env.adapter._execute_action
    reserved = []
    def execute(action):
        if action.kind == "dispatch" and not reserved:
            reserved.append(action)
            raise MemoryError("synthetic execute entry failure")
        return original(action)
    monkeypatch.setattr(env.adapter, "_execute_action", execute)
    env.adapter.advance()
    assert reserved and not env.pool.jobs and env.runner.live_execution_count == 0
    assert not execution.dispatch_attempted
    env.adapter.advance()
    assert len(env.pool.jobs) == 1
    finish(env, execution)
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("boundary", ["prepare", "entry", "admission", "semantic"])
@pytest.mark.parametrize("stop", ["cancel", "shutdown"])
def test_c1_authority_callback_and_semantic_mailbox_defer_drain(qapp, monkeypatch, boundary, stop):
    observations, notifications, threads = [], [], []
    def terminal(exact, decision):
        notifications.append(decision)
        observations.append(not env.adapter._authority_scope_owned(exact))
        done = Event()
        def other():
            env.adapter.cancel(exact)
            env.adapter.shutdown()
            done.set()
        thread = Thread(target=other)
        threads.append(thread)
        thread.start()
        observations.append(done.wait(1))
        env.adapter.advance()
    env = setup(on_terminal=terminal)
    armed = [True]
    def callback(exact):
        if not armed[0]:
            return
        armed[0] = False
        with env.adapter._lock, env.adapter._lock:
            if stop == "cancel":
                env.adapter.cancel(exact)
            else:
                env.adapter.shutdown()
            env.adapter.advance()
            env.adapter.advance()
            assert not observations
    if boundary == "prepare":
        original = env.core.prepare
        def core_prepare(*a, **k):
            ticket = original(*a, **k)
            callback(env.adapter.execution_for(env.request))
            return ticket
        monkeypatch.setattr(env.core, "prepare", core_prepare)
        execution = prepare(env)
    else:
        execution = prepare(env)
        env.adapter.advance()
        if boundary == "entry":
            original = env.registry.is_authoritative
            def authoritative(*a):
                if execution.entry_coordinating:
                    callback(execution)
                return original(*a)
            monkeypatch.setattr(env.registry, "is_authoritative", authoritative)
            env.adapter.enter(execution)
        elif boundary == "admission":
            from contextlib import contextmanager
            from app.models.character_activation import ExactActivationAdmission
            original = ExactActivationAdmission._scoped_start_guard
            @contextmanager
            def guard(admission, activation):
                with original(admission, activation) as allowed:
                    if execution.entry_coordinating:
                        callback(execution)
                    yield allowed
            monkeypatch.setattr(ExactActivationAdmission, "_scoped_start_guard", guard)
            env.adapter.enter(execution)
        else:
            assert env.adapter.enter(execution)
            with env.adapter._lock, env.adapter._lock:
                callback(execution)
                execution.worker._publish_semantic_event(
                    ChatExecutionEvent(ChatExecutionEventKind.FINAL, env.provider.result))
                assert not observations
    finish(env, execution)
    for thread in threads:
        thread.join(2)
        assert not thread.is_alive()
    assert observations == [True, True] and len(notifications) == 1
    assert env.core.inspect(execution.ticket).semantic is notifications[0]
    assert notifications[0].state is (TurnState.CANCELLED if stop == "cancel" else TurnState.INTERRUPTED)


@pytest.mark.parametrize("boundary", ["reserve_before", "reserve_after", "clear_before", "clear_after",
                                    "pending_before", "pending_after", "submit_helper", "submit_boundary"])
@pytest.mark.parametrize("failures", [1, 3])
def test_c2_repeated_reservation_and_presubmit_publication_failures(qapp, monkeypatch, boundary, failures):
    from app.workers.chat_worker_runner import ChatWorkerExecutionHandle
    from app.workers import chat_worker_runner as runner_module
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    armed = [True]
    original = _InvocationContinuation.__setattr__
    def publish(job, name, value):
        target = (hasattr(job, "_submission_owner") and name == "_submission_in_progress"
                  and bool(value) == boundary.startswith("reserve"))
        if boundary.startswith(("reserve", "clear")) and target and armed[0]:
            if boundary.endswith("after"):
                original(job, name, value)
            raise MemoryError("synthetic reservation publication failure")
        original(job, name, value)
    monkeypatch.setattr(_InvocationContinuation, "__setattr__", publish)
    pending_set = ChatWorkerExecutionHandle.__setattr__
    def publish_pending(handle, name, value):
        if (handle is execution.handle and name == "invocation_continuation_pending" and value
                and boundary.startswith("pending") and armed[0]):
            if boundary.endswith("after"):
                pending_set(handle, name, value)
            raise MemoryError("synthetic pending publication failure")
        pending_set(handle, name, value)
    monkeypatch.setattr(ChatWorkerExecutionHandle, "__setattr__", publish_pending)
    submit = env.runner._submit_invocation_continuation
    def presubmit(job):
        if boundary in ("clear_before", "clear_after", "submit_helper") and armed[0]:
            raise MemoryError("synthetic pre-submit failure")
        return submit(job)
    monkeypatch.setattr(env.runner, "_submit_invocation_continuation", presubmit)
    external = runner_module.call_external
    def before_call(receipt, invoke, *a, **k):
        if boundary == "submit_boundary" and armed[0]:
            raise MemoryError("synthetic failure immediately before pool call")
        return external(receipt, invoke, *a, **k)
    monkeypatch.setattr(runner_module, "call_external", before_call)
    job = None
    for _ in range(failures):
        env.adapter.advance()
        held = env.runner._continuations[execution.handle.identity][1]
        assert job is None or held is job
        job = held
        assert job._submission_owner[0] is None and not job._submission_call.facts[0]
        assert not env.pool.jobs and not env.provider.calls and not execution.retired
    armed[0] = False
    env.adapter.advance()
    assert env.pool.jobs == [job]
    finish(env, execution)
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("stop", ["cancel", "shutdown"])
def test_c2_live_reservation_concurrent_resume_and_stop(qapp, monkeypatch, stop):
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    entered, release = Event(), Event()
    errors = []
    submit = env.runner._submit_invocation_continuation
    def paused(job):
        entered.set()
        assert release.wait(2)
        raise MemoryError("synthetic proven pre-submit failure")
    monkeypatch.setattr(env.runner, "_submit_invocation_continuation", paused)
    def advance():
        try:
            env.adapter.advance()
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=advance)
    thread.start()
    assert entered.wait(2)
    job = env.runner._continuations[execution.handle.identity][1]
    env.runner.continue_invocation(execution.worker, execution.handle, can_run=lambda: True)
    assert env.runner._continuations[execution.handle.identity][1] is job and not env.pool.jobs
    if stop == "cancel":
        env.adapter.cancel(execution)
    else:
        env.adapter.shutdown()
    winner = env.core.inspect(execution.ticket).semantic
    release.set()
    thread.join(2)
    assert not thread.is_alive() and not errors and job._submission_owner[0] is None
    monkeypatch.setattr(env.runner, "_submit_invocation_continuation", submit)
    finish(env, execution)
    assert env.core.inspect(execution.ticket).semantic is winner and len(env.provider.calls) == 1


@pytest.mark.parametrize("boundary", ["callable_lookup", "before_invocation", "started_publication"])
@pytest.mark.parametrize("stop", [None, "cancel", "shutdown"])
def test_c4_proven_uncalled_dispatch_redrives_or_cleans_same_owner(qapp, monkeypatch, boundary, stop):
    from app.services import persistence_chat_execution as adapter_module
    from app.workers.chat_worker_runner import ChatWorkerRunner
    env = setup()
    execution = prepare(env)
    armed, actions = [True], []
    if boundary == "callable_lookup":
        original = ChatWorkerRunner.start
        def lookup(runner):
            action = execution.pending_action
            if runner is env.runner and action is not None and action.kind == "dispatch" and armed[0]:
                actions.append(action)
                raise MemoryError("synthetic runner callable lookup failure")
            return original.__get__(runner)
        monkeypatch.setattr(ChatWorkerRunner, "start", property(lookup))
    elif boundary == "before_invocation":
        original = adapter_module.call_external
        def invoke(receipt, call, *a, **k):
            action = execution.pending_action
            if action is not None and action.kind == "dispatch" and receipt is action.call and armed[0]:
                actions.append(action)
                raise MemoryError("synthetic callable acquired but not invoked")
            return original(receipt, call, *a, **k)
        monkeypatch.setattr(adapter_module, "call_external", invoke)
    else:
        original = _ExecutionAction.__setattr__
        def publish(action, name, value):
            if name == "started" and value and action.kind == "dispatch" and armed[0]:
                original(action, name, value)
                actions.append(action)
                raise MemoryError("synthetic wrapper-start publication return loss")
            if name == "started" and not value and action.kind == "dispatch" and actions and armed[0]:
                raise MemoryError("synthetic wrapper-start clear publication failure")
            original(action, name, value)
        monkeypatch.setattr(_ExecutionAction, "__setattr__", publish)
    for _ in range(3):
        env.adapter.advance()
        assert actions and execution.pending_action is actions[0]
        assert not actions[0].call.facts[0] and not actions[0].frame_active
        assert not env.pool.jobs and env.runner.live_execution_count == 0
    worker = execution.worker
    armed[0] = False
    if stop == "cancel":
        env.adapter.cancel(execution)
    elif stop == "shutdown":
        env.adapter.shutdown()
    finish(env, execution)
    assert execution.worker is worker
    assert len(env.provider.calls) == (0 if stop else 1)


@pytest.mark.parametrize("stage,field,value", [
    ("allocate", "allocation_phase", "allocated"),
    ("dispatch", "dispatch_returned", True),
    ("cleanup", "allocation_cleanup_completed", True),
    ("terminal", "notified", True),
])
def test_c3_outcome_publication_failure_keeps_normal_return(qapp, monkeypatch, stage, field, value):
    from app.services.persistence_chat_execution import PersistenceChatExecution
    calls = []
    class ResourceWorker(ChatWorker):
        def dispose_unstarted(self):
            calls.append("cleanup")
            super().dispose_unstarted()
    def factory(*a, **k):
        calls.append("allocate")
        if stage == "cleanup":
            env.adapter.cancel(execution)
        return ResourceWorker(*a, **k)
    env = setup(worker_factory=factory, on_terminal=lambda *a: calls.append("terminal"))
    execution = prepare(env)
    start = env.runner.start
    def dispatch(*a, **k):
        calls.append("dispatch")
        return start(*a, **k)
    monkeypatch.setattr(env.runner, "start", dispatch)
    original = PersistenceChatExecution.__setattr__
    armed = [True]
    def publish(exact, name, fact):
        action = exact.pending_action if exact is execution else None
        if (name == field and fact == value and action is not None and action.kind == stage
                and action.call.facts[1] and armed[0]):
            raise MemoryError("synthetic normal outcome publication failure")
        original(exact, name, fact)
    monkeypatch.setattr(PersistenceChatExecution, "__setattr__", publish)
    env.adapter.advance()
    if stage == "terminal":
        env.pool.run()
        env.adapter.advance()
    assert execution.pending_action is not None and execution.pending_action.call.facts[1:3] == bytearray([1, 1])
    for _ in range(3):
        env.adapter.advance()
    assert calls.count(stage) == 1
    armed[0] = False
    finish(env, execution)
    assert calls.count(stage) == 1 and len(env.provider.calls) == (0 if stage == "cleanup" else 1)


@pytest.mark.parametrize("stage", ["runner", "continuation"])
def test_c3_runnable_return_fact_precedes_returned_publication(qapp, monkeypatch, stage):
    from app.workers.chat_worker_runner import _AcceptedChatDelivery
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    env.adapter.advance()
    job = env.pool.jobs[0]
    cls = _AcceptedChatDelivery if stage == "runner" else _InvocationContinuation
    original = cls.__setattr__
    armed = [True]
    def publish(runnable, name, value):
        if runnable is job and name == "_returned" and value and armed[0]:
            raise MemoryError("synthetic physical return field publication failure")
        original(runnable, name, value)
    monkeypatch.setattr(cls, "__setattr__", publish)
    with pytest.raises(MemoryError):
        env.pool.run()
    for _ in range(3):
        env.adapter.advance()
    assert job._return_fact[0] and not job._returned
    assert env.runner.live_execution_count == 1 and len(env.provider.calls) == 1
    assert not execution.retired and not env.pool.jobs
    armed[0] = False
    finish(env, execution)
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("boundary", ["return_publication", "before_call"])
def test_shared_provider_invocation_recovers_without_duplicate_call(qapp, monkeypatch, boundary):
    from app.services import persistence_chat_execution as adapter_module
    from app.services.persistence_chat_execution import InvocationPhase, PersistenceChatExecution
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    armed = [True]
    if boundary == "return_publication":
        original = PersistenceChatExecution.__setattr__
        def publish(exact, name, value):
            if exact is execution and name == "invocation_phase" and value is InvocationPhase.RETURNED and armed[0]:
                raise MemoryError("synthetic invocation return publication failure")
            original(exact, name, value)
        monkeypatch.setattr(PersistenceChatExecution, "__setattr__", publish)
    else:
        original = adapter_module.call_external
        def invoke(receipt, call, *a, **k):
            if receipt is execution.invocation_call and armed[0]:
                raise MemoryError("synthetic provider callable not started")
            return original(receipt, call, *a, **k)
        monkeypatch.setattr(adapter_module, "call_external", invoke)
    env.pool.run()
    winner = env.core.inspect(execution.ticket).semantic
    assert not execution.retired
    for _ in range(3):
        env.adapter.advance()
        while env.pool.jobs:
            env.pool.run()
    assert len(env.provider.calls) == (1 if boundary == "return_publication" else 0)
    armed[0] = False
    finish(env, execution)
    assert len(env.provider.calls) == 1 and env.core.inspect(execution.ticket).semantic is winner


@pytest.mark.parametrize("accepted", [False, True])
def test_c4_started_uncertain_or_accepted_dispatch_is_never_repeated(qapp, monkeypatch, accepted):
    env = setup()
    execution = prepare(env)
    submitted = []
    def lost(job):
        submitted.append(job)
        if accepted:
            env.pool.jobs.append(job)
        raise MemoryError("synthetic started pool call return loss")
    monkeypatch.setattr(env.pool, "start", lost)
    for _ in range(5):
        env.adapter.advance()
    assert len(submitted) == 1 and execution.handle is not None and not execution.retired
    assert env.runner.owns_execution(execution.handle)
    handle, worker = execution.handle, execution.worker
    # No elapsed time/empty queue inference: only the exact runnable return
    # settles acceptance uncertainty in this synthetic pool.
    if accepted:
        env.pool.run()
    else:
        env.pool.deliver(submitted[0])
    finish(env, execution)
    assert len(submitted) == 1 and execution.handle is handle and execution.worker is worker


@pytest.mark.parametrize("boundary", ["reserve_before", "reserve_after", "clear_before", "clear_after"])
def test_shared_runner_registration_reservation_is_recoverable(qapp, monkeypatch, boundary):
    from app.workers.chat_worker_runner import ChatWorkerExecutionHandle
    env = setup()
    execution = prepare(env)
    armed = [True]
    original = ChatWorkerExecutionHandle.__setattr__
    def publish(handle, name, value):
        if (hasattr(handle, "_registration_owner") and name == "_registration_in_progress"
                and bool(value) == boundary.startswith("reserve") and armed[0]):
            if boundary.endswith("after"):
                original(handle, name, value)
            raise MemoryError("synthetic registration reservation publication failure")
        original(handle, name, value)
    monkeypatch.setattr(ChatWorkerExecutionHandle, "__setattr__", publish)
    submit = env.runner._submit_execution
    def presubmit(*a):
        if boundary.startswith("clear") and armed[0]:
            raise MemoryError("synthetic registration frame proven unsubmitted")
        return submit(*a)
    monkeypatch.setattr(env.runner, "_submit_execution", presubmit)
    handle = None
    for _ in range(3):
        env.adapter.advance()
        assert execution.handle is not None
        assert handle is None or execution.handle is handle
        handle = execution.handle
        assert handle._registration_owner[0] is None and env.runner.owns_execution(handle)
        assert not handle._submission_call.facts[0] and not env.pool.jobs
    armed[0] = False
    finish(env, execution)
    assert execution.handle is handle and len(env.provider.calls) == 1


@pytest.mark.parametrize("stage", ["runner", "continuation"])
@pytest.mark.parametrize("after_publication", [False, True])
def test_shared_runnable_entry_publication_failure_reaches_cleanup(qapp, monkeypatch, stage, after_publication):
    from app.workers.chat_worker_runner import _AcceptedChatDelivery
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    env.adapter.advance()
    job = env.pool.jobs[0]
    cls, target = (_AcceptedChatDelivery, "_run_started") if stage == "runner" else (_InvocationContinuation, "_started")
    original = cls.__setattr__
    def publish(runnable, name, value):
        if runnable is job and name == target and value:
            if after_publication:
                original(runnable, name, value)
            raise MemoryError("synthetic runnable wrapper entered but worker not called")
        original(runnable, name, value)
    monkeypatch.setattr(cls, "__setattr__", publish)
    with pytest.raises(MemoryError):
        env.pool.run()
    assert job._return_fact[0] and not env.provider.calls
    # Same job cannot manufacture another physical return or invoke a worker.
    job.run()
    finish(env, execution)
    assert len(env.provider.calls) == (0 if stage == "runner" else 1)
    if stage == "runner":
        assert execution.handle.worker_proven_unstarted and execution.allocation_cleanup_completed


@pytest.mark.parametrize("after_publication", [False, True])
def test_c2_accepted_submission_publication_failure_never_resubmits(qapp, monkeypatch, after_publication):
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    original = _InvocationContinuation.__setattr__
    armed = [True]
    def publish(job, name, value):
        if name == "_submission_accepted" and value and armed[0]:
            if after_publication:
                original(job, name, value)
            raise MemoryError("synthetic accepted pool return publication failure")
        original(job, name, value)
    monkeypatch.setattr(_InvocationContinuation, "__setattr__", publish)
    for _ in range(4):
        env.adapter.advance()
    job = env.runner._continuations[execution.handle.identity][1]
    assert env.pool.jobs == [job] and job._submission_call.succeeded
    assert not execution.retired and not env.provider.calls
    armed[0] = False
    finish(env, execution)
    assert len(env.provider.calls) == 1


def test_shared_unstarted_worker_cleanup_keeps_runner_publication_owner(qapp, monkeypatch):
    from app.workers.chat_worker_runner import _AcceptedChatDelivery
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    job = env.pool.jobs[0]
    original = _AcceptedChatDelivery.__setattr__
    armed = [True]
    def publish(runnable, name, value):
        if runnable is job and value and (name == "_run_started" or name == "_returned" and armed[0]):
            raise MemoryError("synthetic unstarted worker and runner publication failure")
        original(runnable, name, value)
    monkeypatch.setattr(_AcceptedChatDelivery, "__setattr__", publish)
    with pytest.raises(MemoryError):
        env.pool.run()
    env.adapter.cancel(execution)
    for _ in range(3):
        env.adapter.advance()
    assert execution.allocation_cleanup_completed and env.runner.owns_execution(execution.handle)
    assert not execution.physical_returned and not execution.retired
    armed[0] = False
    finish(env, execution)
    assert not env.provider.calls
