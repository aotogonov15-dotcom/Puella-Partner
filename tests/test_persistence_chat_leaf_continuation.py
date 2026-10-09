"""R1〜R3: final leaf と accepted exact responsibility の回帰。"""

from contextlib import contextmanager
from threading import Barrier, Event, Thread
from time import monotonic

import pytest

from app.models.character_activation import ExactActivationAdmission
from app.models.persistence import Materialization
from app.services.persistence_chat_execution import AllocationPhase, InvocationPhase, EntryPhase
from app.workers.chat_worker import ChatWorker, ChatProviderEntryAttempt, ProviderEntryAcceptance
from test_persistence_chat_execution import prepare, setup, sqlite_store, drive
from test_persistence_chat_execution_corrections import revoke


def test_r1_inner_runtime_guard_return_loss(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    original = ExactActivationAdmission._scoped_start_guard
    armed = [True]

    @contextmanager
    def guard(admission, activation):
        with original(admission, activation) as allowed:
            yield allowed
            if execution.control.provider_entry_committed and armed[0]:
                armed[0] = False
                raise MemoryError("synthetic inner guard return loss")

    monkeypatch.setattr(ExactActivationAdmission, "_scoped_start_guard", guard)
    env.pool.run()
    for _ in range(3):
        env.adapter.advance()
    assert len(env.provider.calls) == 1
    assert env.core.provider_entered(execution.ticket)
    assert execution.invocation_phase is InvocationPhase.RETURNED


def invalidate(env, execution, action):
    record = env.core._record(execution.ticket)
    if action == "storage":
        env.store.open = False
    elif action == "eligibility":
        record.initial.confirmed = False
    elif action == "materialization":
        record.materialization = Materialization.UNCONFIRMED
    elif action == "mismatch":
        record.evidence_mismatch = True
    elif action == "snapshot":
        record.snapshot = None
    elif action == "binding":
        record.request_owner = object()
    else:
        revoke(env, execution, action)


@pytest.mark.parametrize("stage", ["allocation", "registration"])
@pytest.mark.parametrize("action", ["storage", "eligibility", "materialization", "mismatch", "snapshot", "binding", "terminal",
                                    "shutdown", "cancel", "request", "fence", "activation"])
def test_r2_final_activation_guard_rechecks_all_authorities(qapp, monkeypatch, stage, action):
    workers = []

    def factory(*a, **k):
        worker = ChatWorker(*a, **k)
        workers.append(worker)
        return worker

    env = setup(worker_factory=factory)
    execution = prepare(env)
    original = ExactActivationAdmission._scoped_start_guard
    armed = [True]

    @contextmanager
    def guard(admission, activation):
        with original(admission, activation) as allowed:
            target = (execution.allocation_phase is AllocationPhase.NOT_STARTED if stage == "allocation"
                      else execution.dispatch_attempted and execution.allocation_phase is AllocationPhase.ALLOCATED)
            if target and armed[0]:
                armed[0] = False
                invalidate(env, execution, action)
            yield allowed

    monkeypatch.setattr(ExactActivationAdmission, "_scoped_start_guard", guard)
    env.adapter.advance()
    assert not armed[0]
    assert len(workers) == (0 if stage == "allocation" else 1)
    assert execution.allocation_phase is not AllocationPhase.REGISTERED
    assert not env.pool.jobs and not env.provider.calls


@pytest.mark.parametrize("boundary", ["snapshot", "admission", "registration"])
@pytest.mark.parametrize("failures", [1, 3])
def test_r3_allocated_worker_redrives_same_stage(qapp, monkeypatch, boundary, failures):
    workers = []
    remaining = [failures]
    env = setup()
    snapshot = env.core.snapshot_for_execution
    admission = env.core.commit_execution_admission

    def check(*a, **k):
        if workers and remaining[0]:
            remaining[0] -= 1
            raise MemoryError("synthetic temporary post-allocation check")
        return snapshot(*a, **k)

    def admit(*a, **k):
        target = workers and (boundary == "admission" or env.adapter.execution_for(env.request).handle is not None)
        if target and remaining[0]:
            remaining[0] -= 1
            raise MemoryError("synthetic temporary admission")
        return admission(*a, **k)

    def factory(*a, **k):
        worker = ChatWorker(*a, **k)
        workers.append(worker)
        return worker

    env.adapter._factory = factory
    monkeypatch.setattr(env.core, "snapshot_for_execution", check if boundary == "snapshot" else snapshot)
    monkeypatch.setattr(env.core, "commit_execution_admission", admit)
    execution = prepare(env)
    env.adapter.advance()
    assert execution.worker is workers[0] and not execution.physical_returned
    for _ in range(failures + 4):
        env.adapter.advance()
    assert len(workers) == 1 and len(env.pool.jobs) == 1
    env.pool.run()
    for _ in range(3):
        env.adapter.advance()
    assert len(env.provider.calls) == 1 and execution.retired


@pytest.mark.parametrize("fault", ["receipt", "callback", "runner", "stop", "shutdown"])
def test_r1_inner_commit_preserves_exact_assignment(qapp, monkeypatch, fault):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    original = ExactActivationAdmission._scoped_start_guard
    armed = [True]

    @contextmanager
    def guard(admission, activation):
        with original(admission, activation) as allowed:
            yield allowed
            if execution.control.provider_entry_committed and armed[0]:
                armed[0] = False
                assert env.core.provider_entered(execution.ticket)
                assert execution.invocation_phase is InvocationPhase.ASSIGNED
                if fault == "runner":
                    env.runner._executions[execution.handle.identity][1].run()
                    assert not execution.handle.is_completed()
                elif fault in ("stop", "shutdown"):
                    revoke(env, execution, fault)

    monkeypatch.setattr(ExactActivationAdmission, "_scoped_start_guard", guard)
    if fault == "receipt":
        commit = execution.control._commit_provider_entry
        def lost(**kw):
            assert commit(**kw)
            raise MemoryError("synthetic receipt allocation failure")
        monkeypatch.setattr(execution.control, "_commit_provider_entry", lost)
    elif fault == "callback":
        monkeypatch.setattr(env.adapter, "_publish_entry_assignment",
                            lambda *a: (_ for _ in ()).throw(MemoryError()))
    assert env.adapter.enter(execution)
    slot = execution.control.provider_entry_attempt
    assert slot.responsibility is execution and slot.acceptance is ProviderEntryAcceptance.ACCEPTED
    env.pool.run()
    for _ in range(3):
        env.adapter.advance()
    assert len(env.provider.calls) == 1
    assert execution.invocation_phase is InvocationPhase.RETURNED


def test_r1_acceptance_uncertain_never_recommits_or_retires(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    original = ChatProviderEntryAttempt.__setattr__
    def publish(slot, name, value):
        if name == "acceptance" and value is ProviderEntryAcceptance.ACCEPTED:
            raise MemoryError("synthetic acceptance publication uncertainty")
        original(slot, name, value)
    monkeypatch.setattr(ChatProviderEntryAttempt, "__setattr__", publish)
    env.pool.run()
    for _ in range(4):
        env.adapter.advance()
    slot = execution.control.provider_entry_attempt
    assert slot.acceptance is ProviderEntryAcceptance.UNCERTAIN and slot.responsibility is execution
    assert execution.entry_phase is EntryPhase.UNCERTAIN
    assert execution.control.provider_entry_committed and not env.provider.calls
    assert not env.core.provider_entered(execution.ticket)
    assert not execution.physical_returned and not execution.retired
    assert not execution.control.begin_provider_entry(lambda: True)


def test_r1_concurrent_commit_has_one_exact_receipt(qapp):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    barrier = Barrier(3)
    results = []
    def enter():
        barrier.wait(3)
        results.append(env.adapter.enter(execution))
    threads = [Thread(target=enter) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait(3)
    for thread in threads:
        thread.join(3)
    assert not any(thread.is_alive() for thread in threads)
    assert sorted(results) == [False, True]
    env.pool.run()
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("boundary", ["snapshot", "storage", "evidence", "registration"])
@pytest.mark.parametrize("action", [None, "request", "storage", "shutdown", "cancel"])
def test_r3_temporary_failure_then_recovery_or_cleanup(qapp, monkeypatch, boundary, action):
    workers, cleaned = [], []
    class ResourceWorker(ChatWorker):
        def dispose_unstarted(self):
            cleaned.append(self)
            if len(cleaned) == 1:
                raise MemoryError("synthetic cleanup callback loss")
            super().dispose_unstarted()
    def factory(*a, **k):
        worker = ResourceWorker(*a, **k)
        workers.append(worker)
        return worker
    env = setup(worker_factory=factory)
    execution = prepare(env)
    name, obj = {
        "snapshot": ("snapshot_for_execution", env.core),
        "storage": ("execution_admission_current_locked", env.store),
        "evidence": ("check_turn_evidence", env.store),
        "registration": ("commit_execution_admission", env.core),
    }[boundary]
    check = getattr(obj, name)
    armed = [True]
    def transient(*a, **k):
        target = workers and (boundary != "registration" or execution.handle is not None)
        if target and armed[0]:
            armed[0] = False
            raise MemoryError("synthetic temporary mechanical observation")
        return check(*a, **k)
    monkeypatch.setattr(obj, name, transient)
    env.adapter.advance()
    assert not armed[0] and len(workers) == 1 and not env.pool.jobs
    assert not execution.physical_returned and not execution.retired
    if action:
        invalidate(env, execution, action)
    for _ in range(5):
        env.adapter.advance()
    assert execution.worker is workers[0] and len(workers) == 1
    if action:
        assert not env.pool.jobs and not env.provider.calls
        assert cleaned == [workers[0], workers[0]] and execution.physical_returned
        assert env.runner.live_execution_count == 0
        if action == "storage":
            assert not execution.retired
    else:
        assert len(env.pool.jobs) == 1 and not cleaned
        env.pool.run()
        env.adapter.advance()
        assert len(env.provider.calls) == 1 and execution.retired


@pytest.mark.parametrize("stage", ["allocation", "registration"])
def test_r2_canonical_storage_latch_at_inner_leaf(sqlite_store, qapp, monkeypatch, stage):
    env = setup(sqlite_store)
    execution = prepare(env)
    env.core.advance()
    drive_core = env.core.advance
    deadline = monotonic() + 5
    while env.core.snapshot_for(execution.ticket, env.request) is None and monotonic() < deadline:
        drive_core()
        Event().wait(.001)
    original = ExactActivationAdmission._scoped_start_guard
    armed = [True]
    @contextmanager
    def guard(admission, activation):
        with original(admission, activation) as allowed:
            target = (execution.allocation_phase is AllocationPhase.NOT_STARTED if stage == "allocation"
                      else execution.dispatch_attempted and execution.allocation_phase is AllocationPhase.ALLOCATED)
            if target and armed[0]:
                armed[0] = False
                record = env.core._record(execution.ticket)
                aid = record.initial.writes[0].receipt.attempt_id
                sqlite_store._turn_tracking[aid].evidence_mismatch = True
            yield allowed
    monkeypatch.setattr(ExactActivationAdmission, "_scoped_start_guard", guard)
    env.adapter.advance()
    assert not armed[0] and not env.pool.jobs and not env.provider.calls
    assert execution.allocation_phase is not AllocationPhase.REGISTERED
    assert env.core._record(execution.ticket).evidence_mismatch


@pytest.mark.parametrize("action", ["storage", "eligibility", "mismatch", "terminal", "shutdown", "cancel",
                                    "request", "fence", "activation", "stop"])
def test_r1_inner_runtime_acquisition_rejects_before_commit(qapp, monkeypatch, action):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    original = ExactActivationAdmission._scoped_start_guard
    @contextmanager
    def guard(admission, activation):
        with original(admission, activation) as allowed:
            if execution.entry_coordinating:
                invalidate(env, execution, action)
            yield allowed
    monkeypatch.setattr(ExactActivationAdmission, "_scoped_start_guard", guard)
    env.pool.run()
    assert not execution.control.provider_entry_committed and not env.provider.calls
    assert not env.core.provider_entered(execution.ticket)
    assert execution.control.provider_entry_attempt.acceptance is ProviderEntryAcceptance.UNACCEPTED


@pytest.mark.parametrize("action", [None, "request", "shutdown"])
def test_r3_pure_allocation_reservation_return_loss_is_redrivable(qapp, monkeypatch, action):
    workers = []
    def factory(*a, **k):
        worker = ChatWorker(*a, **k)
        workers.append(worker)
        return worker
    env = setup(worker_factory=factory)
    execution = prepare(env)
    original = ExactActivationAdmission._scoped_start_guard
    armed = [True]
    @contextmanager
    def guard(admission, activation):
        with original(admission, activation) as allowed:
            yield allowed
            if execution.allocation_phase is AllocationPhase.IN_PROGRESS and armed[0]:
                armed[0] = False
                raise MemoryError("synthetic reservation receipt return loss")
    monkeypatch.setattr(ExactActivationAdmission, "_scoped_start_guard", guard)
    env.adapter.advance()
    assert not workers and execution.allocation_phase is AllocationPhase.NOT_STARTED
    if action:
        invalidate(env, execution, action)
    for _ in range(3):
        env.adapter.advance()
    if action:
        assert not workers and execution.physical_returned and execution.retired
    else:
        assert len(workers) == len(env.pool.jobs) == 1


def test_r3_reservation_callback_failure_before_handle_publication(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    reserve = env.adapter._reserve
    armed = [True]
    def fail(exact, handle):
        if armed[0]:
            armed[0] = False
            raise MemoryError("synthetic handle publication failure")
        return reserve(exact, handle)
    monkeypatch.setattr(env.adapter, "_reserve", fail)
    env.adapter.advance()
    handle = execution.handle
    assert handle is not None and not execution.dispatch_attempted
    for _ in range(3):
        env.adapter.advance()
    assert execution.handle is handle and len(env.pool.jobs) == 1 and env.runner.live_execution_count == 1
    env.pool.run()
    assert len(env.provider.calls) == 1


def test_r3_registered_redrive_does_not_repeat_registration_or_early_entry(qapp, monkeypatch):
    from app.services.persistence_chat_execution import PersistenceChatExecution
    env = setup()
    execution = prepare(env)
    reserve = env.adapter._reserve
    assignments, nested = [], []
    original = PersistenceChatExecution.__setattr__
    def publish(exact, name, value):
        if exact is execution and name == "allocation_phase" and value is AllocationPhase.REGISTERED:
            assignments.append(value)
        original(exact, name, value)
    monkeypatch.setattr(PersistenceChatExecution, "__setattr__", publish)
    armed = [True]
    def lost(exact, handle):
        reserve(exact, handle)
        if armed[0]:
            armed[0] = False
            raise MemoryError("synthetic accepted registration return loss")
        nested.append(env.adapter.enter(exact))
    monkeypatch.setattr(env.adapter, "_reserve", lost)
    env.adapter.advance()
    assert execution.allocation_phase is AllocationPhase.REGISTERED and not execution.dispatch_attempted
    env.adapter.advance()
    assert assignments == [AllocationPhase.REGISTERED] and nested == [False]
    for _ in range(4):
        env.adapter.advance()
    assert len(env.pool.jobs) == 1
    env.pool.run()
    assert len(env.provider.calls) == 1


def test_provider_invocation_allows_threaded_stop_and_storage_observation(sqlite_store, qapp):
    started, stopped = Event(), Event()
    env = setup(sqlite_store)
    execution = prepare(env)
    drive(env, lambda: bool(env.pool.jobs))
    errors = []
    def observe():
        try:
            assert started.wait(3)
            sqlite_store.observe()
            env.adapter.cancel(execution)
        except BaseException as exc:
            errors.append(exc)
        finally:
            stopped.set()
    def hook():
        locks = [env.adapter._lock, env.core._lock, env.registry._lock, execution.fence._lock,
                 execution.control._state_lock, env.adapter._gate._state_lock, env.request.admission._lock]
        assert not any(lock._is_owned() for lock in locks)
        assert sqlite_store._lock.acquire(False)
        sqlite_store._lock.release()
        started.set()
        assert stopped.wait(3)
    env.provider.hook = hook
    thread = Thread(target=observe)
    thread.start()
    env.pool.run()
    thread.join(3)
    assert not thread.is_alive() and not errors
    assert len(env.provider.calls) == 1 and execution.physical_returned


def test_r1_runtime_bit_without_authoritative_receipt_is_uncertain(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    def lost(**kw):
        execution.control._provider_entry_committed = True
        raise MemoryError("synthetic authoritative receipt loss")
    monkeypatch.setattr(execution.control, "_commit_provider_entry", lost)
    env.pool.run()
    for _ in range(3):
        env.adapter.advance()
    assert not env.provider.calls and not execution.retired and not execution.physical_returned
    assert execution.control.provider_entry_attempt.acceptance is ProviderEntryAcceptance.UNCERTAIN


@pytest.mark.parametrize("failures", [1, 3])
@pytest.mark.parametrize("action", [None, "shutdown", "stop"])
def test_r1_assigned_handoff_continues_same_worker_without_recommitting(qapp, monkeypatch, failures, action):
    workers, starts = [], []
    def factory(*a, **k):
        worker = ChatWorker(*a, **k)
        workers.append(worker)
        return worker
    env = setup(worker_factory=factory)
    execution = prepare(env)
    start = env.runner.start
    def dispatch(*a, **k):
        starts.append(1)
        return start(*a, **k)
    monkeypatch.setattr(env.runner, "start", dispatch)
    env.adapter.advance()
    assert env.adapter.enter(execution)
    invoke = execution.worker._snapshot_invocation
    remaining = [failures]
    def transient(call):
        if remaining[0]:
            remaining[0] -= 1
            raise MemoryError("synthetic assigned handoff failure")
        return invoke(call)
    monkeypatch.setattr(execution.worker, "_snapshot_invocation", transient)
    env.pool.run()
    handle = execution.handle
    assert execution.runner_returned and not execution.physical_returned
    decision = env.core.inspect(execution.ticket).semantic
    assert decision is not None
    if action:
        revoke(env, execution, action)
    for _ in range(failures + 2):
        env.adapter.advance()
        if env.pool.jobs:
            assert len(env.pool.jobs) == 1
            env.pool.run()
    env.adapter.advance()
    assert workers == [execution.worker] and starts == [1] and execution.handle is handle
    assert len(env.provider.calls) == 1 and execution.invocation_phase is InvocationPhase.RETURNED
    assert execution.physical_returned and execution.retired
    assert env.core.inspect(execution.ticket).semantic is decision
    assert env.runner.live_execution_count == 0


def pending_handoff(env, execution, monkeypatch):
    env.adapter.advance()
    assert env.adapter.enter(execution)
    invoke = execution.worker._snapshot_invocation
    monkeypatch.setattr(execution.worker, "_snapshot_invocation", lambda call: (_ for _ in ()).throw(MemoryError()))
    env.pool.run()
    monkeypatch.setattr(execution.worker, "_snapshot_invocation", invoke)


def test_r1_continuation_dispatch_return_loss_keeps_same_delivery(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    start = env.pool.start
    submitted = []
    def lost(job):
        submitted.append(job)
        start(job)
        raise MemoryError("synthetic accepted continuation delivery return loss")
    monkeypatch.setattr(env.pool, "start", lost)
    for _ in range(4):
        env.adapter.advance()
    assert len(submitted) == 1 and len(env.pool.jobs) == 1
    assert execution.handle.invocation_continuation_pending and not execution.physical_returned
    assert not execution.retired and env.runner.live_execution_count == 1
    env.pool.run()
    env.adapter.advance()
    assert len(env.provider.calls) == 1 and execution.retired


def test_r1_continuation_duplicate_run_cannot_claim_physical_return(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    env.adapter.advance()
    job = env.pool.jobs[0]
    def hook():
        job.run()
        env.adapter.advance()
        assert execution.handle.invocation_continuation_pending
        assert not execution.physical_returned and not execution.retired
        assert execution.snapshot is not None
    env.provider.hook = hook
    env.pool.run()
    env.adapter.advance()
    assert len(env.provider.calls) == 1 and execution.retired


@pytest.mark.parametrize("failure", ["closed_scope", "mechanical_failure"])
def test_r1_continuation_guard_failure_redrives_only_unstarted_delivery(qapp, monkeypatch, failure):
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    env.adapter.advance()
    job = env.pool.jobs[0]
    def fault():
        if failure == "mechanical_failure":
            raise MemoryError("synthetic continuation guard failure")
        return False
    monkeypatch.setattr(job, "_can_run", fault)
    if failure == "mechanical_failure":
        with pytest.raises(MemoryError):
            env.pool.run()
    else:
        env.pool.run()
    env.runner.recover_invocation_continuation(execution.handle)
    assert not execution.handle.invocation_continuation_pending
    assert execution.invocation_phase is InvocationPhase.ASSIGNED and not execution.physical_returned
    env.adapter.advance()
    assert len(env.pool.jobs) == 1 and env.pool.jobs[0] is not job
    env.pool.run()
    env.adapter.advance()
    assert len(env.provider.calls) == 1 and execution.retired
