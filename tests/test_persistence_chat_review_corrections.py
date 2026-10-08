"""D1〜D3: rejection retention、allocation start commit、同期 callback 境界。"""

from contextlib import contextmanager
from threading import Event, RLock, Thread

import pytest
from PySide6.QtCore import Qt

import app.services.persistence_chat_execution as execution_module
from app.models.persistence import PersistenceBlock
from app.workers.chat_worker import ChatWorker
from app.workers.chat_worker_runner import ChatWorkerDispatchRejected, ChatWorkerExecutionHandle
from test_persistence_chat_action_lifecycle import finish
from test_persistence_chat_execution import GuardedStore, prepare, setup, sqlite_store
from test_persistence_chat_leaf_continuation import invalidate
from test_persistence_chat_settlement import defer_allocation, rejected_execution


class LockedStore(GuardedStore):
    """Threaded fake: storage close と final fresh predicate を同じ lock で保護。"""

    def __init__(self):
        super().__init__()
        self._lock = RLock()

    @contextmanager
    def provider_entry_guard(self, *args, **kwargs):
        with self._lock, super().provider_entry_guard(*args, **kwargs) as allowed:
            yield allowed

    def execution_admission_current_locked(self, *args, **kwargs):
        assert self._lock._is_owned()
        return super().execution_admission_current_locked(*args, **kwargs)


def threaded(operation):
    done, errors = Event(), []

    def run():
        try:
            operation()
        except BaseException as error:
            errors.append(error)
        finally:
            done.set()

    thread = Thread(target=run)
    thread.start()
    progressed = done.wait(2)
    thread.join(2)
    assert progressed and not thread.is_alive()
    assert not errors


def revoke(env, execution, cause):
    if cause == "storage":
        with env.store._lock:
            invalidate(env, execution, cause)
    elif cause in ("mismatch", "materialization", "snapshot", "binding", "eligibility"):
        with env.core._lock:
            invalidate(env, execution, cause)
    else:
        invalidate(env, execution, cause)


def assert_unlocked(env, execution):
    assert not any(lock._is_owned() for lock in (
        env.adapter._lock, execution.fence._lock, env.registry._lock,
        execution.control._state_lock, env.adapter._gate._state_lock,
        env.core._lock, execution.request.admission._lock,
    ))
    assert env.runner._lock.acquire(False)
    env.runner._lock.release()
    if hasattr(env.store, "_lock"):
        if hasattr(env.store._lock, "_is_owned"):
            assert not env.store._lock._is_owned()
        assert env.store._lock.acquire(False)
        env.store._lock.release()


@pytest.mark.parametrize("source", ["reservation", "reservation_unpublished", "pool"])
@pytest.mark.parametrize("boundary", ["helper_entry", "helper_lock", "rejected", "completed"])
@pytest.mark.parametrize("stop", [None, "cancel", "shutdown"])
def test_d1_rejection_is_retained_before_fallible_helper(qapp, monkeypatch, source, boundary, stop):
    env, execution = rejected_execution(monkeypatch, source)
    armed, in_helper = [True], [False]
    seen, publications = [], {"rejected": 0, "completed": 0}
    original_lock = env.runner._lock

    class HelperLock:
        def __enter__(self):
            if boundary == "helper_lock" and armed[0] and in_helper[0]:
                raise MemoryError("synthetic failure before legacy helper fact retention")
            original_lock.acquire()

        def __exit__(self, *args):
            original_lock.release()

    monkeypatch.setattr(env.runner, "_lock", HelperLock())
    reject = env.runner._reject_execution

    def helper(handle):
        assert type(handle._rejection_fact) is bytearray
        assert handle.rejection_confirmed and env.runner.owns_execution(handle)
        seen.append(handle)
        if boundary == "helper_entry" and armed[0]:
            raise MemoryError("synthetic rejection helper entry")
        in_helper[0] = True
        try:
            reject(handle)
        finally:
            in_helper[0] = False

    monkeypatch.setattr(env.runner, "_reject_execution", helper)
    for kind in publications:
        original = getattr(ChatWorkerExecutionHandle, "_mark_" + kind)

        def publish(handle, _kind=kind, _original=original):
            if _kind == boundary and armed[0]:
                raise MemoryError("synthetic rejection/completion publication")
            _original(handle)
            publications[_kind] += 1

        monkeypatch.setattr(ChatWorkerExecutionHandle, "_mark_" + kind, publish)
    # Helper faults precede publication, so prevent recovery from completing
    # while the synthetic fault remains active.
    recovery = env.runner.recover_execution_return
    if boundary in ("helper_entry", "helper_lock"):
        def recover(exact):
            if armed[0]:
                helper(exact)
            else:
                recovery(exact)
        monkeypatch.setattr(env.runner, "recover_execution_return", recover)
    env.adapter.advance()
    handle = execution.handle
    assert seen and all(exact is handle for exact in seen) and handle.rejection_confirmed
    winner = env.core.inspect(execution.ticket).semantic
    if stop:
        invalidate(env, execution, stop)
    for _ in range(3):
        env.adapter.advance()
        assert env.runner.owns_execution(handle) and not handle.is_return_settled()
        assert handle.rejection_confirmed and not execution.physical_returned and not execution.retired
        assert not env.pool.jobs and not env.provider.calls
    armed[0] = False
    finish(env, execution)
    assert execution.handle is handle and handle.is_return_settled() and handle.dispatch_rejected
    assert execution.allocation_cleanup_completed and execution.physical_returned
    assert publications == {"rejected": 1, "completed": 1}
    assert env.core.inspect(execution.ticket).semantic is winner
    assert not env.provider.calls


@pytest.mark.parametrize("source", ["reservation_unpublished", "pool"])
@pytest.mark.parametrize("publication", ["rejected", "completed"])
def test_d1_successful_publication_return_loss_is_acknowledged(qapp, monkeypatch, source, publication):
    env, execution = rejected_execution(monkeypatch, source)
    counts = {"rejected": 0, "completed": 0}
    armed = [True]
    for kind in counts:
        original = getattr(ChatWorkerExecutionHandle, "_mark_" + kind)

        def publish(handle, _kind=kind, _original=original):
            counts[_kind] += 1
            _original(handle)
            if _kind == publication and armed[0]:
                armed[0] = False
                raise MemoryError("synthetic publication return loss")

        monkeypatch.setattr(ChatWorkerExecutionHandle, "_mark_" + kind, publish)
    finish(env, execution)
    assert counts == {"rejected": 1, "completed": 1}
    assert execution.handle.rejection_confirmed and execution.physical_returned
    assert not env.provider.calls


@pytest.mark.parametrize("source", ["reservation_unpublished", "pool"])
@pytest.mark.parametrize("settled", [False, True])
def test_d1_rejection_error_construction_failure_keeps_reservation_receipt(qapp, monkeypatch, source, settled):
    env = setup()
    execution = prepare(env)
    error = ChatWorkerDispatchRejected("synthetic preconstructed explicit rejection")
    if source == "pool":
        env.pool.error = error
    else:
        def reject(*args):
            raise error
        monkeypatch.setattr(env.adapter, "_reserve", reject)
    returned = env.runner._reject_execution
    handles = []

    def loss(handle):
        assert handle.rejection_confirmed
        assert execution.pending_action.reserved_handle[0] is handle
        handles.append(handle)
        if settled:
            returned(handle)
        raise MemoryError("synthetic rejection helper failure")

    def construction(*args, **kwargs):
        raise MemoryError("synthetic typed rejection receipt allocation")

    monkeypatch.setattr(env.runner, "_reject_execution", loss)
    monkeypatch.setattr(ChatWorkerDispatchRejected, "__init__", construction)
    env.adapter.advance()
    assert len(handles) == 1 and execution.handle is handles[0]
    finish(env, execution)
    assert execution.handle.rejection_confirmed and execution.handle.is_return_settled()
    assert execution.allocation_cleanup_completed and not env.provider.calls


CAUSES = ["cancel", "shutdown", "storage", "mismatch", "request", "fence", "activation",
          "terminal", "materialization", "snapshot", "binding", "eligibility", "stop", "gate"]


@pytest.mark.parametrize("cause", CAUSES)
@pytest.mark.parametrize("order", ["revoke_first", "commit_first"])
def test_d2_threaded_allocation_start_orders(qapp, monkeypatch, cause, order):
    counts = {"factory": 0, "registration": 0, "dispatch": 0, "cleanup": 0}

    class Worker(ChatWorker):
        def dispose_unstarted(self):
            assert_unlocked(env, execution)
            counts["cleanup"] += 1
            super().dispose_unstarted()

    def factory(*args, **kwargs):
        assert_unlocked(env, execution)
        assert action.allocation_start_commit[0]
        counts["factory"] += 1
        return Worker(*args, **kwargs)

    env = setup(LockedStore(), worker_factory=factory)
    execution = prepare(env)
    action = defer_allocation(env, execution)
    commit = env.adapter._commit_allocation_start
    armed, winner = [True], []

    def boundary(exact_action, snapshot):
        assert exact_action is action and exact_action.execution is execution
        assert_unlocked(env, execution)
        if armed[0]:
            armed[0] = False
            if order == "commit_first":
                assert commit(exact_action, snapshot)
                assert exact_action.allocation_start_commit[0] and not exact_action.call.started
            threaded(lambda: revoke(env, execution, cause))
            winner.append(env.core.inspect(execution.ticket).semantic)
            if order == "commit_first":
                return True
        return commit(exact_action, snapshot)

    monkeypatch.setattr(env.adapter, "_commit_allocation_start", boundary)
    for name, kind, target in [("_reserve", "registration", env.adapter), ("start", "dispatch", env.pool)]:
        original = getattr(target, name)

        def tracked(*args, _original=original, _kind=kind, **kwargs):
            counts[_kind] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(target, name, tracked)
    for _ in range(8):
        env.adapter.advance()
    expected = int(order == "commit_first")
    assert counts == {"factory": expected, "registration": 0, "dispatch": 0, "cleanup": expected}
    assert bool(action.allocation_start_commit[0]) is bool(expected)
    assert action.call.started is bool(expected)
    assert execution.physical_returned and env.adapter.pending_worker_count() == 0
    assert env.runner.all_executions_completed() and not env.pool.jobs and not env.provider.calls
    assert execution.pending_action is None
    assert action.prepared_call is None
    if expected:
        assert execution.worker is execution.allocation.worker and execution.allocation_cleanup_completed
    if winner[0] is not None:
        assert env.core.inspect(execution.ticket).semantic is winner[0]
    if cause == "mismatch":
        assert env.core.inspect(execution.ticket).block is PersistenceBlock.EVIDENCE_MISMATCH


@pytest.mark.parametrize("stop", ["cancel", "shutdown"])
@pytest.mark.parametrize("boundary", ["helper_return", "guard_exit", "wrapper_entry", "false_return"])
def test_d2_committed_unentered_call_survives_return_loss(qapp, monkeypatch, stop, boundary):
    workers = []

    def factory(*args, **kwargs):
        assert_unlocked(env, execution)
        worker = ChatWorker(*args, **kwargs)
        workers.append(worker)
        return worker

    env = setup(LockedStore(), worker_factory=factory)
    execution = prepare(env)
    action = defer_allocation(env, execution)
    armed = [True]
    commit = env.adapter._commit_allocation_start

    if boundary in ("helper_return", "false_return"):
        def commit_return(*args):
            result = commit(*args)
            if armed[0] and action.allocation_start_commit[0]:
                if boundary == "false_return":
                    invalidate(env, execution, stop)
                    armed[0] = False
                    return False  # canonical slot, never this stale boolean, wins
                raise MemoryError("synthetic committed helper return loss")
            return result
        monkeypatch.setattr(env.adapter, "_commit_allocation_start", commit_return)
    elif boundary == "guard_exit":
        from app.models.character_activation import ExactActivationAdmission
        original = ExactActivationAdmission._scoped_start_guard

        @contextmanager
        def guard(admission, activation):
            with original(admission, activation) as allowed:
                yield allowed
                if action.allocation_start_commit[0] and armed[0]:
                    raise MemoryError("synthetic committed leaf exit loss")
        monkeypatch.setattr(ExactActivationAdmission, "_scoped_start_guard", guard)
    else:
        original = execution_module.call_external

        def wrapper(receipt, invoke, *args, **kwargs):
            if receipt is action.call and armed[0]:
                raise MemoryError("synthetic accepted invocation wrapper not entered")
            return original(receipt, invoke, *args, **kwargs)
        monkeypatch.setattr(execution_module, "call_external", wrapper)
    env.adapter.advance()
    assert action.allocation_start_commit[0]
    if boundary != "false_return":
        assert not action.call.started and not workers
        assert execution.pending_action is action and not execution.physical_returned
        def replaced_factory(*args, **kwargs):
            raise AssertionError("committed action switched to a different factory")
        monkeypatch.setattr(env.adapter, "_factory", replaced_factory)
        threaded(lambda: invalidate(env, execution, stop))
        for _ in range(3):
            env.adapter.advance()
        # Return-loss helper is no longer called after its accepted commit.
        if boundary in ("helper_return", "guard_exit"):
            assert len(workers) == 1
        else:
            assert not workers and execution.pending_action is action
        armed[0] = False
    finish(env, execution)
    assert len(workers) == 1 and execution.worker is workers[0]
    assert execution.allocation_cleanup_completed and execution.physical_returned
    assert action.call.succeeded and action.prepared_call is None
    assert not env.provider.calls
    # An old committed action is never delivered into another execution.
    other = setup()
    other_execution = prepare(other)
    with pytest.raises(ValueError):
        other.adapter._run_action(action)
    assert other_execution.worker is None and not other.provider.calls


@pytest.mark.parametrize("order", ["revoke_first", "commit_first"])
def test_d2_real_storage_close_at_start_boundary(sqlite_store, qapp, monkeypatch, order):
    workers = []

    def factory(*args, **kwargs):
        assert_unlocked(env, execution)
        worker = ChatWorker(*args, **kwargs)
        workers.append(worker)
        return worker

    env = setup(sqlite_store, worker_factory=factory)
    execution = prepare(env)
    env.core.advance()
    # Drive only the core until its canonical original snapshot is available.
    from time import monotonic
    deadline = monotonic() + 5
    while env.core.snapshot_for(execution.ticket, env.request) is None:
        assert monotonic() < deadline
        env.core.advance()
        Event().wait(.001)
    action = defer_allocation(env, execution)
    commit = env.adapter._commit_allocation_start

    def boundary(*args):
        if order == "commit_first":
            assert commit(*args) and action.allocation_start_commit[0]
        threaded(sqlite_store.close)
        return True if order == "commit_first" else commit(*args)

    monkeypatch.setattr(env.adapter, "_commit_allocation_start", boundary)
    for _ in range(8):
        env.adapter.advance()
    assert len(workers) == int(order == "commit_first")
    assert execution.physical_returned and not env.provider.calls and not env.pool.jobs
    assert env.runner.all_executions_completed()


def unsubmitted(env, execution, monkeypatch):
    def fail(*args):
        raise MemoryError("synthetic proven unsubmitted runner reservation")
    monkeypatch.setattr(env.runner, "_submit_execution", fail)
    env.adapter.advance()
    assert execution.handle is not None and not execution.dispatch_attempted
    assert env.runner.owns_execution(execution.handle) and not env.pool.jobs


@pytest.mark.parametrize("stage", ["rejection", "cleanup"])
@pytest.mark.parametrize("callback", ["cancel", "shutdown", "thread_cancel", "thread_shutdown", "advance", "reentry"])
def test_d3_direct_completion_callback_is_outside_all_locks(qapp, monkeypatch, stage, callback):
    disposed, notifications, rejected = [], [], []

    class Worker(ChatWorker):
        def dispose_unstarted(self):
            assert_unlocked(env, execution)
            disposed.append(self)
            if stage == "cleanup":
                env.runner.execution_completed.emit(execution.handle)
            super().dispose_unstarted()

    env = setup(worker_factory=Worker)
    execution = prepare(env)
    unsubmitted(env, execution, monkeypatch)
    original = env.runner.reject_unstarted

    def reject(handle):
        assert_unlocked(env, execution)
        rejected.append(handle)
        original(handle)
    monkeypatch.setattr(env.runner, "reject_unstarted", reject)

    def completion(handle):
        assert_unlocked(env, execution)
        notifications.append(handle)
        if callback == "cancel":
            env.adapter.cancel(execution)
        elif callback == "shutdown":
            env.adapter.shutdown()
        elif callback == "thread_cancel":
            threaded(lambda: env.adapter.cancel(execution))
        elif callback == "thread_shutdown":
            threaded(env.adapter.shutdown)
        elif callback == "advance":
            env.adapter.advance()
        else:
            env.adapter.cancel(execution)
            env.adapter.shutdown()
            env.adapter.advance()
            env.runner.recover_execution_return(handle)

    env.runner.execution_completed.connect(completion, Qt.ConnectionType.DirectConnection)
    env.adapter.cancel(execution)
    finish(env, execution)
    assert rejected == [execution.handle] and disposed == [execution.worker]
    assert notifications == [execution.handle] * (2 if stage == "cleanup" else 1)
    assert execution.handle.is_return_settled() and execution.physical_returned
    assert not env.provider.calls


@pytest.mark.parametrize("after_publication", [False, True])
def test_d3_rejection_action_return_publication_loss_does_not_repeat_call(qapp, monkeypatch, after_publication):
    env = setup()
    execution = prepare(env)
    unsubmitted(env, execution, monkeypatch)
    calls, notifications = [], []
    reject = env.runner.reject_unstarted

    def tracked(handle):
        assert_unlocked(env, execution)
        calls.append(handle)
        reject(handle)
    monkeypatch.setattr(env.runner, "reject_unstarted", tracked)
    env.runner.execution_completed.connect(notifications.append, Qt.ConnectionType.DirectConnection)
    publish = env.adapter._publish_action_return
    armed = [True]

    def fault(action):
        if action.kind == "reject_unstarted" and armed[0]:
            if after_publication:
                publish(action)
            raise MemoryError("synthetic completed rejection action return publication")
        publish(action)

    monkeypatch.setattr(env.adapter, "_publish_action_return", fault)
    env.adapter.cancel(execution)
    for _ in range(3):
        env.adapter.advance()
    assert calls == [execution.handle] and notifications == [execution.handle]
    armed[0] = False
    finish(env, execution)
    assert calls == [execution.handle] and execution.allocation_cleanup_completed
    assert not env.provider.calls


def test_d3_completion_return_loss_preserves_exact_cleanup(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    unsubmitted(env, execution, monkeypatch)
    notifications, calls = [], []
    env.runner.execution_completed.connect(notifications.append, Qt.ConnectionType.DirectConnection)
    returned = env.runner._execution_returned
    armed = [True]

    def loss(handle):
        assert_unlocked(env, execution)
        calls.append(handle)
        returned(handle)
        if armed[0]:
            armed[0] = False
            raise MemoryError("synthetic canonical completion return loss")

    monkeypatch.setattr(env.runner, "_execution_returned", loss)
    env.adapter.cancel(execution)
    finish(env, execution)
    assert notifications == calls == [execution.handle]
    assert execution.allocation_cleanup_completed and execution.physical_returned
    assert not env.provider.calls
