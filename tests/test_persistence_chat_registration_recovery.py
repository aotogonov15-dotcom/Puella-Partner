"""E1/E2: registration acceptance と frame 帰還の独立した回収。"""

from threading import Event, Lock, Thread

import pytest
from PySide6.QtCore import Qt

from app.services.persistence_chat_execution import InvocationPhase, PersistenceChatExecution, _ExecutionAction
from app.workers.chat_worker import ChatWorker
from app.workers.chat_worker_runner import (
    ChatWorkerDispatchRejected, ChatWorkerExecutionHandle, ChatWorkerRegistration,
    ChatWorkerRegistrationPending, _InvocationContinuation,
)

from test_persistence_chat_execution import prepare, setup
from test_persistence_chat_leaf_continuation import pending_handoff


class InsertionFault(dict):
    def __init__(self, *, after=False, failures=1):
        super().__init__()
        self.after, self.failures, self.insertions = after, failures, 0
        self.lookup_failures = 0
        self.after_insert = None

    def __setitem__(self, key, value):
        if self.failures and not self.after:
            self.failures -= 1
            raise MemoryError("synthetic pre-insertion failure")
        super().__setitem__(key, value)
        self.insertions += 1
        if self.after_insert is not None:
            self.after_insert()
        if self.failures:
            self.failures -= 1
            raise MemoryError("synthetic insertion return loss")

    def get(self, key, default=None):
        if self.lookup_failures:
            self.lookup_failures -= 1
            raise MemoryError("synthetic authoritative lookup failure")
        return super().get(key, default)


class LockFault:
    def __init__(self):
        self.lock = Lock()
        self.failures = 0
        self.exit_failures = 0
        self.before_acquire = None
        self.after_release = None

    def __enter__(self):
        if self.before_acquire is not None:
            self.before_acquire()
        if self.failures:
            self.failures -= 1
            raise MemoryError("synthetic lock acquisition failure")
        self.lock.acquire()
        return self

    def __exit__(self, *exc):
        self.lock.release()
        if self.after_release is not None:
            self.after_release()
        if self.exit_failures:
            self.exit_failures -= 1
            raise MemoryError("synthetic guard exit failure")


def finish(env, execution):
    for _ in range(20):
        env.adapter.advance()
        while env.pool.jobs:
            env.pool.run()
        if execution.retired:
            break
    assert execution.retired and execution.physical_returned
    assert env.runner.live_execution_count == 0


@pytest.mark.parametrize("after", [False, True])
def test_e1_insertion_failure_recovers_exact_registration(qapp, after):
    env = setup()
    execution = prepare(env)
    mapping = InsertionFault(after=after)
    env.runner._executions = mapping
    env.adapter.advance()
    held = next(iter(mapping.values()))[0] if mapping else None
    finish(env, execution)
    assert mapping.insertions == 1
    assert held is None or execution.handle is held
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("stage", ["registration", "continuation"])
def test_e2_owner_clear_lock_failure_recovers_returned_frame(qapp, monkeypatch, stage):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    fault = LockFault()
    env.runner._lock = fault
    method = "_submit_execution" if stage == "registration" else "_submit_invocation_continuation"
    submit = getattr(env.runner, method)
    armed = [True]
    def fail_before_submit(*args):
        if armed[0]:
            armed[0] = False
            fault.failures = 1
            raise MemoryError("synthetic unsubmitted frame return")
        return submit(*args)
    monkeypatch.setattr(env.runner, method, fail_before_submit)
    env.adapter.advance()
    assert not env.pool.jobs
    finish(env, execution)
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("boundary", ["before_insert", "after_insert", "guard_exit", "before_callback",
                                     "handoff", "receipt_before", "receipt_after"])
@pytest.mark.parametrize("failures", [1, 3])
def test_e1_registration_boundaries_keep_one_worker_and_handle(qapp, monkeypatch, boundary, failures):
    workers, starts = [], []
    def factory(*a, **k):
        worker = ChatWorker(*a, **k)
        workers.append(worker)
        return worker
    env = setup(worker_factory=factory)
    execution = prepare(env)
    mapping = InsertionFault(after=boundary == "after_insert",
                             failures=failures if boundary.endswith("insert") else 0)
    env.runner._executions = mapping
    if boundary == "guard_exit":
        fault = LockFault()
        env.runner._lock = fault
        mapping.after_insert = lambda: setattr(fault, "exit_failures", 1)
    remaining = [failures]
    if boundary in ("before_callback", "handoff"):
        target, name = (env.runner, "resume") if boundary == "before_callback" else (env.adapter, "_reserve")
        original = getattr(target, name)
        def failure(*a, **k):
            if remaining[0]:
                remaining[0] -= 1
                raise MemoryError("synthetic exact handle handoff failure")
            return original(*a, **k)
        monkeypatch.setattr(target, name, failure)
    if boundary.startswith("receipt"):
        original = ChatWorkerRegistration.__setattr__
        def publish(receipt, name, value):
            if name == "handle" and value is not None and remaining[0]:
                remaining[0] -= 1
                if boundary == "receipt_after":
                    original(receipt, name, value)
                raise MemoryError("synthetic receipt publication failure")
            original(receipt, name, value)
        monkeypatch.setattr(ChatWorkerRegistration, "__setattr__", publish)
    original_start = env.runner.start
    def start(*a, **k):
        starts.append(k["registration"])
        return original_start(*a, **k)
    monkeypatch.setattr(env.runner, "start", start)
    for _ in range(failures + 3):
        env.adapter.advance()
        assert not env.provider.calls and len(env.pool.jobs) <= 1
    handle = execution.runner_registration.registered_handle
    assert handle is not None and execution.handle is handle
    finish(env, execution)
    for _ in range(4):
        env.adapter.advance()
    assert workers == [execution.worker] and mapping.insertions == 1
    assert all(receipt is execution.runner_registration for receipt in starts)
    assert len(starts) == (failures + 1 if boundary == "before_insert" else 1)
    assert execution.handle is handle and len(env.provider.calls) == 1


@pytest.mark.parametrize("inserted", [False, True])
@pytest.mark.parametrize("stop", [None, "cancel", "shutdown"])
def test_e1_uncertain_lookup_keeps_responsibility_until_authoritative_observation(qapp, inserted, stop):
    workers, disposed = [], []
    class ResourceWorker(ChatWorker):
        def dispose_unstarted(self):
            disposed.append(self)
            super().dispose_unstarted()
    def factory(*a, **k):
        worker = ResourceWorker(*a, **k)
        workers.append(worker)
        return worker
    env = setup(worker_factory=factory)
    execution = prepare(env)
    mapping = InsertionFault(after=inserted)
    mapping.lookup_failures = 100
    env.runner._executions = mapping
    env.adapter.advance()
    handle = execution.runner_registration._candidate[0]
    assert handle is not None and execution.handle is None
    if stop == "cancel":
        env.adapter.cancel(execution)
    elif stop == "shutdown":
        env.adapter.shutdown()
    for _ in range(4):
        env.adapter.advance()
        assert execution.runner_registration.acceptance_uncertain
        assert not execution.physical_returned and not execution.retired
        assert not env.pool.jobs and not env.provider.calls and not disposed
        assert mapping.insertions == int(inserted)
        assert workers == [execution.worker]
    mapping.lookup_failures = 0
    finish(env, execution)
    assert execution.handle is handle if inserted or stop is None else execution.handle is None
    assert mapping.insertions == (1 if inserted or stop is None else 0)
    assert len(env.provider.calls) == int(stop is None)
    assert disposed == ([execution.worker] if stop else [])


@pytest.mark.parametrize("stage", ["registration", "continuation"])
@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("failures", [1, 3])
@pytest.mark.parametrize("stop", [None, "cancel", "shutdown"])
def test_e2_return_fact_survives_repeated_owner_lock_failures(qapp, monkeypatch, stage, accepted, failures, stop):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    fault = LockFault()
    env.runner._lock = fault
    name = "_submit_execution" if stage == "registration" else "_submit_invocation_continuation"
    original = getattr(env.runner, name)
    frames, targets, armed = [], [], [True]
    def submit(*a):
        target = a[0]
        owner = target._registration_owner if stage == "registration" else target._submission_owner
        if armed[0]:
            armed[0] = False
            frames.append(owner[0])
            targets.append(target)
            if accepted:
                original(*a)
            fault.failures = failures
            if not accepted:
                raise MemoryError("synthetic returned presubmit frame")
            return
        return original(*a)
    monkeypatch.setattr(env.runner, name, submit)
    env.adapter.advance()
    assert frames[0][0] == 1  # independent of owner-clear lock acquisition
    handle, worker = execution.handle, execution.worker
    assert not execution.physical_returned and not execution.retired
    if stop == "cancel":
        env.adapter.cancel(execution)
    elif stop == "shutdown":
        env.adapter.shutdown()
    fault.failures = 0
    if accepted:
        assert len(env.pool.jobs) == 1
    finish(env, execution)
    assert execution.handle is handle and execution.worker is worker
    # A submitted initial runnable with a lost runner return follows the
    # existing stop-and-observe contract. It had no accepted invocation yet.
    assert len(env.provider.calls) == int(stage == "continuation" or not accepted and stop is None)
    owner = targets[0]._registration_owner if stage == "registration" else targets[0]._submission_owner
    assert owner[0] is None


@pytest.mark.parametrize("stage", ["registration", "continuation"])
@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("stop", [None, "cancel", "shutdown"])
def test_e2_repeated_owner_clear_publication_recovers_same_frame(qapp, monkeypatch, stage, after, stop):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    cls = ChatWorkerExecutionHandle if stage == "registration" else _InvocationContinuation
    field = "_registration_in_progress" if stage == "registration" else "_submission_in_progress"
    original_setattr = cls.__setattr__
    armed, frames = [False], []
    def publish(target, name, value):
        if armed[0] and name == field and value is False:
            if after:
                original_setattr(target, name, value)
            raise MemoryError("synthetic owner-clear publication failure")
        original_setattr(target, name, value)
    monkeypatch.setattr(cls, "__setattr__", publish)
    method = "_submit_execution" if stage == "registration" else "_submit_invocation_continuation"
    submit = getattr(env.runner, method)
    def fault(*a):
        if not frames:
            owner = a[0]._registration_owner if stage == "registration" else a[0]._submission_owner
            frames.append(owner[0])
            armed[0] = True
            raise MemoryError("synthetic unsubmitted body return")
        return submit(*a)
    monkeypatch.setattr(env.runner, method, fault)
    env.adapter.advance()
    if stop == "cancel":
        env.adapter.cancel(execution)
    elif stop == "shutdown":
        env.adapter.shutdown()
    for _ in range(4):
        env.adapter.advance()
        assert not env.pool.jobs and not execution.retired
        assert frames[0][0] == 1
    if stop and stage == "registration":
        assert execution.handle.rejection_confirmed
    armed[0] = False
    finish(env, execution)
    assert len(env.provider.calls) == int(stage == "continuation" or stop is None)


@pytest.mark.parametrize("stage", ["registration", "continuation"])
@pytest.mark.parametrize("stop", [None, "cancel", "shutdown"])
def test_e2_active_frame_cannot_be_stolen_by_concurrent_resume(qapp, monkeypatch, stage, stop):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    entered, release = Event(), Event()
    frames, targets, failures = [], [], []
    method = "_submit_execution" if stage == "registration" else "_submit_invocation_continuation"
    submit = getattr(env.runner, method)
    def blocked(*a):
        if not frames:
            target = a[0]
            targets.append(target)
            owner = target._registration_owner if stage == "registration" else target._submission_owner
            frames.append(owner[0])
            entered.set()
            if not release.wait(3):
                raise AssertionError("test did not release active frame")
            raise MemoryError("synthetic active frame returned without submission")
        return submit(*a)
    monkeypatch.setattr(env.runner, method, blocked)
    thread = Thread(target=env.adapter.advance)
    thread.start()
    try:
        assert entered.wait(2)
        handle = execution.handle
        assert frames[0][0] == 0
        def competing():
            try:
                if stage == "registration":
                    with pytest.raises(ChatWorkerRegistrationPending):
                        env.runner.resume(handle)
                    env.runner.reject_unstarted(handle)
                else:
                    env.runner.continue_invocation(execution.worker, handle, can_run=lambda: True)
                env.adapter.advance()
                if stop == "cancel":
                    env.adapter.cancel(execution)
                elif stop == "shutdown":
                    env.adapter.shutdown()
            except BaseException as exc:
                failures.append(exc)
        other = Thread(target=competing)
        other.start()
        other.join(2)
        assert not other.is_alive() and not failures
        owner = targets[0]._registration_owner if stage == "registration" else targets[0]._submission_owner
        assert owner[0] is frames[0] and frames[0][0] == 0
        assert not env.pool.jobs and not execution.physical_returned
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and frames[0][0] == 1
    finish(env, execution)
    assert len(env.provider.calls) == int(stage == "continuation" or stop is None)


@pytest.mark.parametrize("stop", [None, "cancel", "shutdown"])
def test_accepted_invocation_survives_temporary_continuation_rejection(qapp, monkeypatch, stop):
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    handle, worker = execution.handle, execution.worker
    winner = env.core.inspect(execution.ticket).semantic
    env.pool.error = ChatWorkerDispatchRejected("synthetic explicit delivery rejection")
    for _ in range(3):
        env.adapter.advance()
        assert execution.invocation_phase is InvocationPhase.ASSIGNED
        assert not execution.physical_returned and not execution.retired
        assert not env.pool.jobs and not env.provider.calls
    if stop == "cancel":
        env.adapter.cancel(execution)
    elif stop == "shutdown":
        env.adapter.shutdown()
    env.pool.error = None
    finish(env, execution)
    assert execution.handle is handle and execution.worker is worker
    assert env.core.inspect(execution.ticket).semantic is winner
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("stage", ["registration", "continuation"])
def test_e2_synchronous_return_keeps_map_until_submission_frame_return(qapp, monkeypatch, stage):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    observations, callbacks = [], []
    def completed(handle):
        callbacks.append(handle)
        assert not env.runner._lock.locked()
        assert not env.adapter._lock._is_owned()
        env.adapter.advance()
    env.runner.execution_completed.connect(completed, Qt.ConnectionType.DirectConnection)
    def synchronous(job):
        env.pool.deliver(job)
        owner = job._handle._registration_owner if stage == "registration" else job._submission_owner
        observations.append(owner[0])
        assert owner[0] is not None and owner[0][0] == 0
        assert (env.runner.owns_execution(execution.handle) if stage == "registration"
                else env.runner.owns_invocation_continuation(execution.handle))
        assert not callbacks
    monkeypatch.setattr(env.pool, "start", synchronous)
    finish(env, execution)
    assert len(observations) == len(callbacks) == 1 and observations[0][0] == 1
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("stage", ["registration", "continuation"])
def test_e1_e2_request_id_reuse_does_not_mix_exact_recovery(qapp, monkeypatch, stage):
    env = setup()
    old = prepare(env)
    if stage == "registration":
        mapping = InsertionFault(after=True)
        mapping.lookup_failures = 100
        env.runner._executions = mapping
        env.adapter.advance()
    else:
        pending_handoff(env, old, monkeypatch)
        env.adapter.advance()
        job = env.pool.jobs[0]
        monkeypatch.setattr(job, "_can_run", lambda: False)
        fault = LockFault()
        fault.failures = 1
        env.runner._lock = fault
        with pytest.raises(MemoryError):
            env.pool.run()
    old_request = env.request
    env.registry.release(old_request)
    env.request = env.registry.accept(old_request.activation, request_id=old_request.request_id)
    assert env.request is not old_request
    new = prepare(env)
    if stage == "registration":
        mapping.lookup_failures = 0
    finish(env, old)
    finish(env, new)
    assert old.handle is not new.handle and old.worker is not new.worker
    assert old.runner_registration is not new.runner_registration
    assert len(env.provider.calls) == (1 if stage == "registration" else 2)
    for _ in range(3):
        env.runner.recover_registration(old.runner_registration)
        env.runner.recover_execution_return(old.handle)
        env.runner.recover_invocation_continuation(old.handle)
        env.adapter.advance()
    assert new.retired and env.runner.all_executions_completed()


@pytest.mark.parametrize("after", [False, True])
def test_e1_adapter_handle_publication_failure_retains_exact_receipt(qapp, monkeypatch, after):
    env = setup()
    execution = prepare(env)
    original = PersistenceChatExecution.__setattr__
    armed = [True]
    def publish(target, name, value):
        if target is execution and name == "handle" and value is not None and armed[0]:
            if after:
                original(target, name, value)
            raise MemoryError("synthetic adapter exact handle handoff failure")
        original(target, name, value)
    monkeypatch.setattr(PersistenceChatExecution, "__setattr__", publish)
    for _ in range(3):
        env.adapter.advance()
        assert not env.pool.jobs and not execution.retired and not execution.physical_returned
    handle = execution.runner_registration.registered_handle
    assert handle is not None and env.runner.owns_execution(handle)
    armed[0] = False
    finish(env, execution)
    assert execution.handle is handle and len(env.provider.calls) == 1


@pytest.mark.parametrize("stage", ["registration", "continuation"])
def test_e2_return_cleanup_cannot_clear_a_newer_active_frame(qapp, monkeypatch, stage):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    method = "_submit_execution" if stage == "registration" else "_submit_invocation_continuation"
    submit = getattr(env.runner, method)
    initial = [True]
    def presubmit(*a):
        if initial[0]:
            initial[0] = False
            raise MemoryError("synthetic initial unsubmitted frame")
        return submit(*a)
    monkeypatch.setattr(env.runner, method, presubmit)
    env.adapter.advance()
    handle = execution.handle
    target = handle if stage == "registration" else env.runner._continuations[handle.identity][1]
    owner = target._registration_owner if stage == "registration" else target._submission_owner
    fault = LockFault()
    env.runner._lock = fault
    frames, threads, errors = [], [], []
    entered, release = Event(), Event()
    def invoke():
        if stage == "registration":
            return env.runner.resume(handle)
        return env.runner.continue_invocation(execution.worker, handle, can_run=lambda: True)
    def returning(*a):
        frames.append(owner[0])
        if len(frames) == 2:
            entered.set()
            if not release.wait(3):
                raise AssertionError("test did not release newer frame")
        raise MemoryError("synthetic frame body return")
    monkeypatch.setattr(env.runner, method, returning)
    armed = [True]
    def reentry():
        if not armed[0] or not frames or not frames[0][0]:
            return
        armed[0] = False
        def other():
            try:
                invoke()
            except (MemoryError, ChatWorkerRegistrationPending):
                pass
            except BaseException as exc:
                errors.append(exc)
        thread = Thread(target=other)
        threads.append(thread)
        thread.start()
        assert entered.wait(2)
    fault.before_acquire = reentry  # callback executes before runner lock acquisition
    try:
        with pytest.raises((MemoryError, ChatWorkerRegistrationPending)):
            invoke()
        assert len(frames) == 2 and frames[0][0] == 1
        assert owner[0] is frames[1] and frames[1][0] == 0
        assert not execution.physical_returned and not env.pool.jobs
    finally:
        release.set()
        for thread in threads:
            thread.join(3)
    assert not errors and all(not thread.is_alive() for thread in threads)
    assert frames[1][0] == 1
    monkeypatch.setattr(env.runner, method, submit)
    finish(env, execution)
    assert execution.handle is handle and len(env.provider.calls) == 1


def test_e1_active_registration_observation_cannot_prove_absence_or_register_twice(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    mapping = InsertionFault(failures=0)
    env.runner._executions = mapping
    entered, release = Event(), Event()
    original = ChatWorkerExecutionHandle.__init__
    def allocation(handle, *a, **k):
        original(handle, *a, **k)
        entered.set()
        assert release.wait(3)
    monkeypatch.setattr(ChatWorkerExecutionHandle, "__init__", allocation)
    thread = Thread(target=env.adapter.advance)
    thread.start()
    try:
        assert entered.wait(2)
        receipt = execution.runner_registration
        assert receipt.frame_active and not execution.physical_returned
        env.runner.recover_registration(receipt)
        with pytest.raises(ChatWorkerRegistrationPending):
            env.runner.start(execution.worker, registration=receipt, retain_registration=True)
        env.adapter.advance()
        assert not env.pool.jobs and mapping.insertions == 0 and not execution.retired
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    finish(env, execution)
    assert mapping.insertions == 1 and len(env.provider.calls) == 1


@pytest.mark.parametrize("publication", ["receipt", "action"])
@pytest.mark.parametrize("after", [False, True])
def test_e1_recovery_publication_loss_retains_canonical_acceptance(qapp, monkeypatch, publication, after):
    env = setup()
    execution = prepare(env)
    mapping = InsertionFault(after=True)
    mapping.lookup_failures = 100
    env.runner._executions = mapping
    env.adapter.advance()
    assert execution.runner_registration.acceptance_uncertain
    handle = execution.runner_registration._candidate[0]
    armed = [True]
    cls = ChatWorkerRegistration if publication == "receipt" else _ExecutionAction
    original = cls.__setattr__
    def publish(target, name, value):
        wanted = (name == "handle" and value is handle if publication == "receipt" else
                  name == "returned" and value and target.kind == "registration_recovery")
        if wanted and armed[0]:
            if after:
                original(target, name, value)
            raise MemoryError("synthetic recovery publication loss")
        original(target, name, value)
    monkeypatch.setattr(cls, "__setattr__", publish)
    mapping.lookup_failures = 0
    for _ in range(3):
        env.adapter.advance()
        assert execution.runner_registration.registered_handle is handle
        assert mapping.insertions == 1 and not execution.retired
        assert not env.provider.calls
    armed[0] = False
    finish(env, execution)
    assert execution.handle is handle and len(env.provider.calls) == 1


@pytest.mark.parametrize("stage", ["dispatch", "continuation", "cleanup", "terminal"])
@pytest.mark.parametrize("failures", [1, 3])
def test_e2_adapter_driver_return_survives_owner_clear_lock_failure(qapp, monkeypatch, stage, failures):
    workers, cleanups, notifications = [], [], []
    class ResourceWorker(ChatWorker):
        def dispose_unstarted(self):
            cleanups.append(self)
            super().dispose_unstarted()
    def factory(*a, **k):
        worker = ResourceWorker(*a, **k)
        workers.append(worker)
        if stage == "cleanup":
            env.adapter.cancel(execution)
        return worker
    env = setup(worker_factory=factory, on_terminal=lambda *a: notifications.append(a[1]))
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    elif stage == "terminal":
        env.adapter.advance()
        env.pool.run()
    calls, armed = [0], [0]
    advance = env.core.advance
    acquire = env.adapter._lock.acquire
    def core_advance():
        advance()
        calls[0] += 1
        if calls[0] == 2:
            armed[0] = failures  # next acquire is the driver's finally cleanup
    def lock(*a, **k):
        if armed[0]:
            armed[0] -= 1
            raise MemoryError("synthetic driver owner-clear lock failure")
        return acquire(*a, **k)
    monkeypatch.setattr(env.core, "advance", core_advance)
    monkeypatch.setattr(env.adapter._lock, "acquire", lock)
    with pytest.raises(MemoryError):
        env.adapter.advance()
    owner = env.adapter._drive_owner[0]
    assert not env.adapter._driving
    assert owner is not None and owner[0] == 1
    armed[0] = 0
    finish(env, execution)
    for _ in range(3):
        env.adapter.advance()
    assert env.adapter._drive_owner[0] is None
    assert workers == [execution.worker] and len(notifications) == 1
    assert cleanups == ([execution.worker] if stage == "cleanup" else [])
    assert len(env.provider.calls) == int(stage != "cleanup")


def test_e2_old_driver_finally_cannot_release_new_active_driver(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    acquire = env.adapter._lock.acquire
    cleanup = env.runner.recover_execution_return
    entered, release = Event(), Event()
    owners, threads, errors, armed = [], [], [], [True]
    def blocked(handle):
        if armed[0]:
            return cleanup(handle)
        owners.append(env.adapter._drive_owner[0])
        entered.set()
        assert release.wait(3)
        cleanup(handle)
    monkeypatch.setattr(env.runner, "recover_execution_return", blocked)
    def reentry(*a, **k):
        owner = env.adapter._drive_owner[0]
        if armed[0] and owner is not None and owner[0]:
            armed[0] = False
            owners.append(owner)
            def other():
                try:
                    env.adapter.advance()
                except BaseException as exc:
                    errors.append(exc)
            thread = Thread(target=other)
            threads.append(thread)
            thread.start()
            assert entered.wait(2)
        return acquire(*a, **k)
    monkeypatch.setattr(env.adapter._lock, "acquire", reentry)
    try:
        env.adapter.advance()
        assert len(owners) == 2 and owners[0][0] == 1
        assert env.adapter._drive_owner[0] is owners[1] and owners[1][0] == 0
        env.adapter.advance()  # active replacement driver still owns progress
        assert env.adapter._drive_owner[0] is owners[1]
    finally:
        release.set()
        for thread in threads:
            thread.join(3)
    assert not errors and all(not thread.is_alive() for thread in threads)
    monkeypatch.setattr(env.runner, "recover_execution_return", cleanup)
    finish(env, execution)
    assert len(env.provider.calls) == 1
