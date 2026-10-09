"""受理済み pool delivery は owner 取得前の帰還も exact job に保持する。"""

from contextlib import contextmanager
from threading import Event, Thread

import pytest
from PySide6.QtCore import QThreadPool, Qt

from app.services.persistence_chat_execution import InvocationPhase
from app.workers.chat_worker import ChatWorkerControl
from test_persistence_chat_execution import prepare, setup
from test_persistence_chat_leaf_continuation import pending_handoff
from test_persistence_chat_registration_recovery import finish
from receipt_executor_helpers import PoolProbeExecutor, wait_probe_pool


class DeliveryLockFault:
    def __init__(self, lock, *, acquire=False, exit=False, hook=None):
        self.lock = lock
        self.acquire_fault, self.exit_fault, self.hook = acquire, exit, hook
        self.hits = 0

    def _is_owned(self):
        return self.lock._is_owned()

    def __enter__(self):
        if self.acquire_fault:
            self.acquire_fault = False
            self.hits += 1
            if self.hook is not None:
                self.hook()
            raise MemoryError("synthetic delivery lock acquisition failure")
        return self.lock.__enter__()

    def __exit__(self, *args):
        self.lock.__exit__(*args)
        if self.exit_fault:
            self.exit_fault = False
            self.hits += 1
            if self.hook is not None:
                self.hook()
            raise MemoryError("synthetic delivery guard exit failure after release")


def submitted(env, execution, monkeypatch, stage):
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    env.adapter.advance()
    return env.pool.jobs[0]


def install_fault(monkeypatch, execution, job, stage, boundary, hook=None):
    if boundary == "getter":
        getter = ChatWorkerControl.provider_entry_in_progress.fget
        armed = [True]
        def fault(control):
            if control is execution.control and armed[0]:
                armed[0] = False
                if hook is not None:
                    hook()
                raise MemoryError("synthetic entry getter failure")
            return getter(control)
        monkeypatch.setattr(ChatWorkerControl, "provider_entry_in_progress", property(fault))
    elif boundary in ("getter_acquire", "getter_exit"):
        execution.control._state_lock = DeliveryLockFault(
            execution.control._state_lock, acquire=boundary == "getter_acquire",
            exit=boundary == "getter_exit", hook=hook)
    elif boundary in ("owner_acquire", "owner_exit"):
        name = "_run_lock" if stage == "original" else "_lock"
        setattr(job, name, DeliveryLockFault(getattr(job, name),
                acquire=boundary == "owner_acquire", exit=boundary == "owner_exit", hook=hook))
    else:
        # Attribute faults bracket the first delivery work, owner acquisition,
        # and the body publication immediately after owner acquisition.
        target = ("_worker" if stage == "original" else "_lock") if boundary == "entry" else (
            "_run_lock" if stage == "original" else "_lock")
        cls = type(job)
        armed = [True]
        if boundary == "body":
            original = cls.__setattr__
            target = "_run_started" if stage == "original" else "_started"
            def fault(self, name, value):
                if self is job and name == target and value and armed[0]:
                    armed[0] = False
                    if hook is not None:
                        hook()
                    raise MemoryError("synthetic owner acquired before body publication")
                original(self, name, value)
            monkeypatch.setattr(cls, "__setattr__", fault)
        else:
            original = cls.__getattribute__
            def fault(self, name):
                if self is job and name == target and armed[0]:
                    armed[0] = False
                    if hook is not None:
                        hook()
                    raise MemoryError("synthetic delivery boundary failure")
                return original(self, name)
            monkeypatch.setattr(cls, "__getattribute__", fault)


BOUNDARIES = [("original", boundary) for boundary in
              ("entry", "getter", "getter_acquire", "getter_exit", "before_owner", "owner_acquire", "owner_exit", "body")]
BOUNDARIES += [("continuation", boundary) for boundary in ("entry", "owner_acquire", "owner_exit", "body")]


def intervene(env, execution, mode):
    if mode == "cancel":
        env.adapter.cancel(execution)
    elif mode == "shutdown":
        env.adapter.shutdown()
    elif mode == "concurrent":
        errors = []
        def advance():
            try:
                env.adapter.advance()
            except BaseException as error:
                errors.append(error)
        thread = Thread(target=advance)
        thread.start()
        thread.join(3)
        assert not thread.is_alive() and not errors


@pytest.mark.parametrize("stage,boundary", BOUNDARIES)
@pytest.mark.parametrize("mode", [None, "cancel", "shutdown", "concurrent"])
def test_ownerless_delivery_return_converges_without_resubmission(qapp, monkeypatch, stage, boundary, mode):
    env = setup()
    execution = prepare(env)
    submissions = []
    submit = env.pool.start
    def record(job):
        submissions.append(job)
        submit(job)
    monkeypatch.setattr(env.pool, "start", record)
    job = submitted(env, execution, monkeypatch, stage)
    attempt = execution.control.provider_entry_attempt
    install_fault(monkeypatch, execution, job, stage, boundary,
                  lambda: intervene(env, execution, mode))
    with pytest.raises(MemoryError):
        env.pool.run()
    assert job._return_fact[0] == 1
    assert not job._frame_active[0] and not env.provider.calls
    if stage == "continuation":
        assert attempt.responsibility is execution and not attempt.invocation_started
        assert execution.invocation_phase is InvocationPhase.ASSIGNED
    winner = env.core.inspect(execution.ticket).semantic
    job.run()
    finish(env, execution)
    assert sum(candidate is job for candidate in submissions) == 1
    assert len(env.provider.calls) == int(stage == "continuation")
    if stage == "original":
        assert execution.handle.worker_proven_unstarted and execution.allocation_cleanup_completed
    if winner is not None:
        assert env.core.inspect(execution.ticket).semantic is winner


@pytest.mark.parametrize("stage", ["original", "continuation"])
@pytest.mark.parametrize("mode", [None, "cancel", "shutdown", "concurrent"])
def test_ownerless_active_delivery_is_not_settled_or_stolen(qapp, monkeypatch, stage, mode):
    env = setup()
    execution = prepare(env)
    job = submitted(env, execution, monkeypatch, stage)
    entered, release = Event(), Event()
    errors = []
    def blocked():
        entered.set()
        assert release.wait(3)
    install_fault(monkeypatch, execution, job, stage, "owner_acquire", blocked)
    def delivery():
        try:
            env.pool.run()
        except MemoryError as error:
            errors.append(error)
    thread = Thread(target=delivery)
    thread.start()
    try:
        assert entered.wait(2)
        # Delivery lifetime starts before frame owner activation. A duplicate
        # on either this or the delivery thread cannot steal that lifetime.
        assert job._delivery_entered[0] and not job._frame_active[0]
        job.run()
        intervene(env, execution, mode)
        for _ in range(3):
            env.adapter.advance()
            job.run()
        assert not job._return_fact[0] and not execution.physical_returned
        assert not execution.retired and not env.pool.jobs and not env.provider.calls
        if stage == "original":
            assert env.runner.owns_execution(execution.handle)
        else:
            assert env.runner.owns_invocation_continuation(execution.handle)
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and len(errors) == 1 and job._return_fact[0]
    finish(env, execution)
    assert len(env.provider.calls) == int(stage == "continuation")


@pytest.mark.parametrize("stage", ["original", "continuation"])
@pytest.mark.parametrize("boundary", ["helper", "publication", "publication_return_loss"])
def test_ownerless_return_survives_repeated_settlement_failure(qapp, monkeypatch, stage, boundary):
    env = setup()
    execution = prepare(env)
    job = submitted(env, execution, monkeypatch, stage)
    install_fault(monkeypatch, execution, job, stage, "owner_acquire")
    with pytest.raises(MemoryError):
        env.pool.run()
    assert job._return_fact[0] and env.runner.live_execution_count == 1
    failures = 1 if stage == "original" and boundary == "publication_return_loss" else 3
    remaining = [failures]
    if boundary == "helper":
        name = "_execution_returned" if stage == "original" else "_invocation_continuation_returned"
        settle = getattr(env.runner, name)
        def fault(*args):
            if remaining[0]:
                remaining[0] -= 1
                raise MemoryError("synthetic return slot publication failure")
            return settle(*args)
        monkeypatch.setattr(env.runner, name, fault)
    elif stage == "original":
        settle = execution.handle._mark_completed
        def fault():
            if remaining[0]:
                remaining[0] -= 1
                if boundary == "publication_return_loss":
                    settle()
                raise MemoryError("synthetic completion publication failure")
            settle()
        monkeypatch.setattr(execution.handle, "_mark_completed", fault)
    else:
        cls = type(execution.handle)
        publish = cls.__setattr__
        def fault(handle, name, value):
            if handle is execution.handle and name == "invocation_continuation_pending" and not value and remaining[0]:
                remaining[0] -= 1
                if boundary == "publication_return_loss":
                    publish(handle, name, value)
                raise MemoryError("synthetic pending publication failure")
            publish(handle, name, value)
        monkeypatch.setattr(cls, "__setattr__", fault)
    for _ in range(failures):
        env.adapter.advance()
        assert job._return_fact[0] and not execution.retired and not env.provider.calls
        assert env.runner.live_execution_count == 1
        job.run()
    assert remaining[0] == 0
    finish(env, execution)
    assert len(env.provider.calls) == int(stage == "continuation")


@pytest.mark.parametrize("boundary", ["getter", "owner_acquire", "owner_exit"])
@pytest.mark.parametrize("mode", [None, "cancel", "shutdown", "concurrent"])
def test_original_ownerless_return_preserves_preaccepted_invocation(qapp, monkeypatch, boundary, mode):
    env = setup()
    execution = prepare(env)
    job = submitted(env, execution, monkeypatch, "original")
    assert env.adapter.enter(execution)
    attempt = execution.control.provider_entry_attempt
    snapshot = execution.snapshot
    install_fault(monkeypatch, execution, job, "original", boundary,
                  lambda: intervene(env, execution, mode))
    with pytest.raises(MemoryError):
        env.pool.run()
    assert job._return_fact[0] and execution.handle.worker_proven_unstarted
    assert not env.provider.calls and attempt.responsibility is execution
    winner = env.core.inspect(execution.ticket).semantic
    finish(env, execution)
    assert env.provider.calls == [snapshot]
    assert execution.invocation_phase is InvocationPhase.RETURNED
    assert execution.allocation_cleanup_completed
    if winner is not None:
        assert env.core.inspect(execution.ticket).semantic is winner


@pytest.mark.parametrize("stage", ["original", "continuation"])
def test_ownerless_return_survives_repeated_runner_cleanup_lock_failure(qapp, monkeypatch, stage):
    env = setup()
    execution = prepare(env)
    job = submitted(env, execution, monkeypatch, stage)
    install_fault(monkeypatch, execution, job, stage, "owner_acquire")
    with pytest.raises(MemoryError):
        env.pool.run()
    for _ in range(3):
        fault = DeliveryLockFault(env.runner._lock, acquire=True)
        env.runner._lock = fault
        with pytest.raises(MemoryError):
            if stage == "original":
                env.runner.recover_execution_return(execution.handle)
            else:
                env.runner.recover_invocation_continuation(execution.handle)
        assert fault.hits == 1 and job._return_fact[0] and not execution.retired
        env.runner._lock = fault.lock
    finish(env, execution)
    assert len(env.provider.calls) == int(stage == "continuation")


def test_late_old_continuation_return_cannot_settle_new_generation(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    old = submitted(env, execution, monkeypatch, "continuation")
    install_fault(monkeypatch, execution, old, "continuation", "owner_acquire")
    with pytest.raises(MemoryError):
        env.pool.run()
    env.adapter.advance()
    new = env.pool.jobs[0]
    assert new is not old and new._return_fact is not old._return_fact
    assert new._handle is old._handle and new._worker is old._worker
    entered, release = Event(), Event()
    def blocked():
        entered.set()
        assert release.wait(3)
    env.provider.hook = blocked
    thread = Thread(target=env.pool.run)
    thread.start()
    try:
        assert entered.wait(2)
        old.run()
        env.runner._invocation_continuation_returned(execution.handle, old)
        env.adapter.advance()
        assert new._frame_active[0] and not new._return_fact[0]
        assert env.runner._continuations[execution.handle.identity][1] is new
        assert not execution.physical_returned and not execution.retired
        assert len(env.provider.calls) == 1
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    finish(env, execution)
    assert len(env.provider.calls) == 1


def test_late_original_return_isolated_from_reused_request_id(qapp, monkeypatch):
    env = setup()
    first = prepare(env)
    old = submitted(env, first, monkeypatch, "original")
    install_fault(monkeypatch, first, old, "original", "owner_acquire")
    with pytest.raises(MemoryError):
        env.pool.run()
    finish(env, first)
    env.request = env.registry.accept(env.request.activation, request_id=env.request.request_id)
    assert env.request is not None
    second = prepare(env)
    env.adapter.advance()
    new = env.pool.jobs[0]
    old.run()
    env.runner._execution_returned(first.handle)
    assert first.handle.identity != second.handle.identity
    assert new._return_fact is not old._return_fact and not new._return_fact[0]
    assert env.runner.owns_execution(second.handle) and not second.physical_returned
    finish(env, second)
    assert len(env.provider.calls) == 1


def test_entry_callback_getter_failure_preserves_queued_delivery(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    job = submitted(env, execution, monkeypatch, "original")
    observation = env.runner._executions[execution.handle.identity][1]
    notified = []
    def completion(handle):
        assert handle is execution.handle
        assert not env.adapter._authority_scope_owned(execution)
        assert not env.runner._lock.locked()
        notified.append(handle)
    env.runner.execution_completed.connect(completion, Qt.ConnectionType.DirectConnection)
    guard = env.store.provider_entry_guard
    @contextmanager
    def callback(*args, **kwargs):
        with guard(*args, **kwargs) as allowed:
            yield allowed
            if execution.control.provider_entry_committed:
                install_fault(monkeypatch, execution, job, "original", "getter")
                with pytest.raises(MemoryError):
                    observation.run()
                assert not job._return_fact[0] and not job._delivery_entered[0]
                assert not notified and not execution.handle.is_completed()
    monkeypatch.setattr(env.store, "provider_entry_guard", callback)
    assert env.adapter.enter(execution)
    env.pool.run()  # only the accepted delivery now enters and returns
    finish(env, execution)
    assert len(env.provider.calls) == 1 and len(notified) == 1


@pytest.mark.parametrize("stage", ["original", "continuation"])
@pytest.mark.parametrize("boundary", ["entry", "owner_acquire", "owner_exit"])
def test_real_qthreadpool_ownerless_return_probe(qapp, monkeypatch, stage, boundary):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    errors, jobs = [], []
    class ProbePool(QThreadPool):
        def waitForDone(self, timeout_ms):
            return wait_probe_pool(self, timeout_ms)

        def start(self, job):
            jobs.append(job)
            job.setAutoDelete(False)
            install_fault(monkeypatch, execution, job, stage, boundary)
            run = type(job).run
            def observed(candidate):
                try:
                    run(candidate)
                except MemoryError as error:
                    errors.append(error)
            monkeypatch.setattr(type(job), "run", observed)
            super().start(job)
    pool = ProbePool()
    pool.receipt_executor = PoolProbeExecutor(pool)
    env.runner._thread_pool = pool
    env.adapter.advance()
    assert pool.waitForDone(3_000)
    assert len(errors) == 1 and len(jobs) == 1 and jobs[0]._return_fact[0]
    assert not jobs[0]._frame_active[0] and not env.provider.calls
    for ticket in tuple(pool.receipt_executor._tickets.values()):
        ticket.observer.join(3)
        assert not ticket.observer.is_alive()
    # Recovery uses the canonical manual pool to expose the next generation.
    env.runner._thread_pool = env.pool
    finish(env, execution)
    assert len(jobs) == 1 and len(env.provider.calls) == int(stage == "continuation")
