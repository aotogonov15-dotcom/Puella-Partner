"""Callback observation は実 QThreadPool delivery の開始・帰還を所有しない。"""

from contextlib import contextmanager
from threading import Event, Thread, get_ident

import pytest
from PySide6.QtCore import QRunnable, QThreadPool, Qt

from app.workers.chat_worker import ChatWorkerControl
from test_persistence_chat_execution import prepare, setup
from test_persistence_chat_leaf_continuation import pending_handoff
from receipt_executor_helpers import PoolProbeExecutor, wait_probe_pool


class QueueBlocker(QRunnable):
    def __init__(self):
        super().__init__()
        self.entered, self.release = Event(), Event()

    def run(self):
        self.entered.set()
        self.release.wait(10)


class RecordingPool(QThreadPool):
    def __init__(self):
        super().__init__()
        self.setMaxThreadCount(1)
        self.jobs = []
        self.receipt_executor = PoolProbeExecutor(self)

    def start(self, job):
        job.setAutoDelete(False)
        self.jobs.append(job)
        super().start(job)

    def waitForDone(self, timeout_ms):
        return wait_probe_pool(self, timeout_ms)


@contextmanager
def queued(env):
    pool, blocker = RecordingPool(), QueueBlocker()
    # The unrelated blocker is not an accepted Chat delivery.
    QThreadPool.start(pool, blocker)
    assert blocker.entered.wait(3)
    env.runner._thread_pool = pool
    try:
        yield pool, blocker
    finally:
        blocker.release.set()
        assert pool.waitForDone(3_000)
        # Join only in test teardown; GUI production uses nonblocking reaping.
        for ticket in tuple(pool.receipt_executor._tickets.values()):
            if ticket.observer is not None:
                ticket.observer.join(3)


def finish_real(env, execution, pool, *, provider_limit=1):
    for _ in range(20):
        env.adapter.advance()
        assert pool.waitForDone(3_000)
        from PySide6.QtTest import QTest
        QTest.qWait(1)
        if execution.retired:
            break
    assert execution.retired and execution.physical_returned
    assert env.runner.live_execution_count == 0
    assert len(env.provider.calls) <= provider_limit
    assert len({id(job) for job in pool.jobs}) == len(pool.jobs)


@contextmanager
def entry_callback(env, execution, monkeypatch, callback):
    guard = env.store.provider_entry_guard
    armed = [True]
    errors = []

    @contextmanager
    def hooked(*args, **kwargs):
        with guard(*args, **kwargs) as allowed:
            yield allowed
            if execution.control.provider_entry_committed and armed[0]:
                armed[0] = False
                try:
                    callback()
                except BaseException as error:
                    errors.append(error)
                    raise

    monkeypatch.setattr(env.store, "provider_entry_guard", hooked)
    yield
    # Adapter entry intentionally recovers postcommit exceptions. Test
    # assertions inside the callback must still reach the pytest caller.
    if errors:
        raise errors[0]


def intervene(env, execution, mode):
    if mode == "cancel":
        env.adapter.cancel(execution)
    elif mode == "shutdown":
        env.adapter.shutdown()
    elif mode == "advance":
        for _ in range(3):
            env.adapter.advance()
    elif mode == "concurrent":
        errors = []
        def advance():
            try:
                env.adapter.advance()
            except BaseException as error:
                errors.append(error)
        thread = Thread(target=advance)
        thread.start()
        return thread, errors


@pytest.mark.parametrize("boundary", ["frame", "getter", "lock", "return"])
@pytest.mark.parametrize("mode", [None, "cancel", "shutdown", "concurrent"])
def test_callback_overlap_retains_exact_actual_delivery_return(qapp, monkeypatch, boundary, mode):
    env = setup()
    execution = prepare(env)
    with queued(env) as (pool, blocker):
        env.adapter.advance()
        job = pool.jobs[0]
        observation = env.runner._executions[execution.handle.identity][1]
        callback_thread = get_ident()
        actual_ready, actual_returned = Event(), Event()
        run = type(job).run
        def observed(candidate):
            try:
                run(candidate)
            finally:
                if get_ident() != callback_thread:
                    actual_returned.set()
                    actual_ready.set()
        monkeypatch.setattr(type(job), "run", observed)
        getter = ChatWorkerControl.provider_entry_in_progress.fget
        armed = [True]
        concurrent = []

        def overlap():
            if not armed[0]:
                return
            armed[0] = False
            result = intervene(env, execution, mode)
            if result is not None:
                concurrent.append(result)
            blocker.release.set()
            # Actual delivery reaches its getter, or (on the broken HEAD)
            # returns as a duplicate while the callback holds the token.
            assert actual_ready.wait(3)

        def getter_hook(control):
            if control is execution.control:
                if get_ident() != callback_thread:
                    actual_ready.set()
                elif boundary == "getter":
                    overlap()
            return getter(control)
        monkeypatch.setattr(ChatWorkerControl, "provider_entry_in_progress", property(getter_hook))
        cls = type(observation)
        read = cls.__getattribute__
        def read_hook(candidate, name):
            if candidate is observation and name == "_worker" and boundary == "frame" and get_ident() == callback_thread:
                overlap()
            return read(candidate, name)
        monkeypatch.setattr(cls, "__getattribute__", read_hook)
        state_lock = execution.control._state_lock
        class ObservationLock:
            def _is_owned(self):
                return state_lock._is_owned()
            def __enter__(self):
                if boundary == "lock" and get_ident() == callback_thread:
                    overlap()
                return state_lock.__enter__()
            def __exit__(self, *args):
                state_lock.__exit__(*args)
                if boundary == "return" and get_ident() == callback_thread:
                    overlap()

        def callback():
            execution.control._state_lock = ObservationLock()
            try:
                observation.run()
            finally:
                execution.control._state_lock = state_lock
            assert not job._return_fact[0] and not actual_returned.is_set()
            assert env.runner.owns_execution(execution.handle)
            assert not execution.physical_returned and not execution.retired

        with entry_callback(env, execution, monkeypatch, callback):
            assert env.adapter.enter(execution)
        for thread, errors in concurrent:
            thread.join(3)
            assert not thread.is_alive() and not errors
        assert not armed[0]
        assert pool.waitForDone(3_000)
        assert actual_returned.is_set() and job._return_fact[0]
        finish_real(env, execution, pool)
        assert len(pool.jobs) == 1 and len(env.provider.calls) == 1


@pytest.mark.parametrize("mode", ["getter", "lock", "cancel", "shutdown", "advance"])
@pytest.mark.parametrize("preaccepted", [False, True])
def test_callback_while_queued_cannot_publish_delivery_return(qapp, monkeypatch, mode, preaccepted):
    env = setup()
    execution = prepare(env)
    completions = []
    env.runner.execution_completed.connect(completions.append, Qt.ConnectionType.DirectConnection)
    with queued(env) as (pool, blocker):
        env.adapter.advance()
        job = pool.jobs[0]
        observation = env.runner._executions[execution.handle.identity][1]
        def callback():
            if mode == "getter":
                getter = ChatWorkerControl.provider_entry_in_progress
                def fail(control):
                    raise MemoryError("synthetic callback getter failure")
                monkeypatch.setattr(ChatWorkerControl, "provider_entry_in_progress", property(fail))
                try:
                    with pytest.raises(MemoryError):
                        observation.run()
                finally:
                    monkeypatch.setattr(ChatWorkerControl, "provider_entry_in_progress", getter)
            elif mode == "lock":
                lock = execution.control._state_lock
                class FailedObservationLock:
                    def _is_owned(self):
                        return lock._is_owned()
                    def __enter__(self):
                        raise MemoryError("synthetic callback lock failure")
                    def __exit__(self, *args):
                        raise AssertionError("not acquired")
                execution.control._state_lock = FailedObservationLock()
                try:
                    with pytest.raises(MemoryError):
                        observation.run()
                finally:
                    execution.control._state_lock = lock
            else:
                intervene(env, execution, mode)
                observation.run()
            assert not job._delivery_entered[0] and not job._return_fact[0]
            assert env.runner.owns_execution(execution.handle)
            assert not execution.physical_returned and not execution.retired
            assert not completions and not env.provider.calls
        if preaccepted:
            with entry_callback(env, execution, monkeypatch, callback):
                assert env.adapter.enter(execution)
        else:
            callback()
        for _ in range(3):
            env.adapter.advance()
        assert not job._return_fact[0] and env.runner.owns_execution(execution.handle)
        assert not execution.physical_returned and not execution.retired
        blocker.release.set()
        assert pool.waitForDone(3_000)
        assert job._delivery_entered[0] and job._return_fact[0]
        finish_real(env, execution, pool)
        assert len(pool.jobs) == 1
        assert len(env.provider.calls) == int(preaccepted or mode not in ("cancel", "shutdown"))


def test_real_continuation_generations_keep_exact_return_ownership(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    with queued(env) as (pool, blocker):
        env.adapter.advance()
        old = pool.jobs[0]
        # A delivered but unstarted continuation keeps the accepted invocation.
        old._can_run = lambda: False
        blocker.release.set()
        assert pool.waitForDone(3_000) and old._return_fact[0]
        entered, release = Event(), Event()
        def provider():
            entered.set()
            assert release.wait(3)
        env.provider.hook = provider
        try:
            env.adapter.advance()
            assert entered.wait(3)
            new = pool.jobs[1]
            assert new is not old and new._return_fact is not old._return_fact
            assert new._handle is old._handle and new._worker is old._worker
            old.run()
            env.runner._invocation_continuation_returned(execution.handle, old)
            env.adapter.advance()
            assert new._delivery_entered[0] and not new._return_fact[0]
            assert env.runner._continuations[execution.handle.identity][1] is new
            assert not execution.physical_returned and not execution.retired
            assert len(env.provider.calls) == 1
        finally:
            release.set()
            assert pool.waitForDone(3_000)
        finish_real(env, execution, pool)
        assert len(pool.jobs) == 2 and len(env.provider.calls) == 1


def test_real_original_return_isolated_from_reused_request_id(qapp):
    env = setup()
    first = prepare(env)
    with queued(env) as (pool, blocker):
        env.adapter.advance()
        old = pool.jobs[0]
        blocker.release.set()
        assert pool.waitForDone(3_000)
        finish_real(env, first, pool)
        env.request = env.registry.accept(env.request.activation, request_id=env.request.request_id)
        assert env.request is not None
        second_blocker = QueueBlocker()
        QThreadPool.start(pool, second_blocker)
        assert second_blocker.entered.wait(3)
        try:
            second = prepare(env)
            env.adapter.advance()
            new = pool.jobs[1]
            old.run()
            env.runner._execution_returned(first.handle)
            env.adapter.advance()
            assert first.handle.identity != second.handle.identity
            assert new._return_fact is not old._return_fact and not new._return_fact[0]
            assert not new._delivery_entered[0] and env.runner.owns_execution(second.handle)
            assert not second.physical_returned and not second.retired
            assert len(env.provider.calls) == 1
        finally:
            second_blocker.release.set()
            assert pool.waitForDone(3_000)
        finish_real(env, second, pool, provider_limit=2)
        assert len(pool.jobs) == 2 and len(env.provider.calls) == 2
