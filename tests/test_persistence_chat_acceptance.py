"""Side effect の受理・return loss・物理責任の継続を検証する。"""

from contextlib import contextmanager
from threading import Event, Thread

import pytest

from app.models.persistence import Materialization
from app.services.persistence_chat_execution import AllocationPhase, InvocationPhase, PreparationPhase
from app.workers.chat_worker import ChatWorker, ChatWorkerAllocation
from test_persistence_chat_execution import Provider, prepare, setup
from test_persistence_chat_execution_corrections import revoke, redrive


def test_n1_postcommit_nested_runner_preserves_invocation(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    def outside_locks():
        locks = [env.adapter._lock, env.core._lock, execution.control._state_lock,
                 env.adapter._gate._state_lock, env.registry._lock, execution.fence._lock]
        assert not any(lock._is_owned() for lock in locks)
    env.provider.hook = outside_locks
    env.adapter.advance()
    job = env.runner._executions[execution.handle.identity][1]
    original = env.store.provider_entry_guard
    armed = [True]

    @contextmanager
    def guard(*a, **k):
        with original(*a, **k) as allowed:
            yield allowed
            if execution.control.provider_entry_committed and armed[0]:
                armed[0] = False
                job.run()
                assert not execution.handle.is_completed()
                assert execution.invocation_phase is InvocationPhase.ASSIGNED

    monkeypatch.setattr(env.store, "provider_entry_guard", guard)
    assert env.adapter.enter(execution)
    env.pool.run()
    env.adapter.advance()
    assert len(env.provider.calls) == 1
    assert execution.invocation_phase is InvocationPhase.RETURNED


def test_n1_direct_worker_guard_reentry_keeps_unresolved_duty(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    original = env.store.provider_entry_guard
    @contextmanager
    def guard(*a, **k):
        with original(*a, **k) as allowed:
            yield allowed
            if execution.entry_coordinating and execution.control.provider_entry_committed:
                execution.worker.run()
    monkeypatch.setattr(env.store, "provider_entry_guard", guard)
    assert env.adapter.enter(execution)
    env.pool.run()
    env.adapter.advance()
    assert not env.provider.calls and env.core.provider_entered(execution.ticket)
    assert execution.invocation_phase is InvocationPhase.ASSIGNED
    assert execution.invocation_owner is execution.worker
    assert not execution.retired and not execution.physical_returned


def test_n2_ticket_publication_loss_with_lookup_failure_cannot_redrive(qapp, monkeypatch):
    from app.services.turn_persistence import TurnPreparationRegistration
    env = setup()
    original = TurnPreparationRegistration.__setattr__

    def publish(self, name, value):
        if name == "ticket" and value is not None:
            raise MemoryError("synthetic receipt publication failure")
        original(self, name, value)

    monkeypatch.setattr(TurnPreparationRegistration, "__setattr__", publish)
    monkeypatch.setattr(env.core, "ticket_for_request", lambda *a: (_ for _ in ()).throw(MemoryError()))
    with pytest.raises(MemoryError):
        prepare(env)
    execution = env.adapter.execution_for(env.request)
    with pytest.raises(ValueError, match="already"):
        env.adapter.prepare(env.request, execution.submission, execution.conversation,
                            predecessor_resolved=True, fence=execution.fence, accepted_at_us=101)
    assert len(env.core._tickets) == 1


def test_n3_allocated_worker_return_loss_cannot_retire_unobserved(qapp):
    captured = []
    def factory(*a, **k):
        captured.append(ChatWorker(*a, **k))
        raise MemoryError("synthetic allocated return loss")
    env = setup(worker_factory=factory)
    execution = prepare(env)
    env.adapter.advance()
    assert execution.worker is captured[0] or not execution.physical_returned


def test_n4_final_snapshot_storage_close_prevents_allocation(qapp, monkeypatch):
    calls = []
    def factory(*a, **k):
        calls.append(1)
        return ChatWorker(*a, **k)
    env = setup(worker_factory=factory)
    execution = prepare(env)
    original = env.core.snapshot_for_execution
    count = [0]
    def snapshot(*a):
        value = original(*a)
        count[0] += 1
        if count[0] == 2:
            env.store.open = False
        return value
    monkeypatch.setattr(env.core, "snapshot_for_execution", snapshot)
    env.adapter.advance()
    assert calls == [] and env.pool.jobs == [] and env.provider.calls == []


@pytest.mark.parametrize("action", ["guard_failure", "handle_failure", "stop", "shutdown", "outer_return_loss"])
def test_n1_committed_duty_survives_postcommit_failures(qapp, monkeypatch, action):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    original = env.store.provider_entry_guard
    armed = [True]
    @contextmanager
    def guard(*a, **k):
        with original(*a, **k) as allowed:
            yield allowed
            if not execution.control.provider_entry_committed or not armed[0]:
                return
            armed[0] = False
            assert execution.invocation_owner is execution.worker
            assert execution.invocation_phase is InvocationPhase.ASSIGNED
            assert execution.entry_coordinating
            if action == "handle_failure":
                monkeypatch.setattr(execution.handle, "is_completed", lambda: (_ for _ in ()).throw(MemoryError()))
            elif action in {"stop", "shutdown"}:
                revoke(env, execution, action)
            elif action == "guard_failure":
                raise MemoryError("synthetic committed guard failure")
    monkeypatch.setattr(env.store, "provider_entry_guard", guard)
    if action == "outer_return_loss":
        enter = env.adapter.enter
        def lost(exact):
            assert enter(exact)
            raise MemoryError("synthetic committed enter return loss")
        monkeypatch.setattr(env.adapter, "enter", lost)
    env.pool.run()
    assert env.provider.calls == [execution.snapshot]
    assert env.core.provider_entered(execution.ticket)
    assert execution.invocation_phase is InvocationPhase.RETURNED


def test_n1_lost_invocation_callback_keeps_canonical_obligation(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    assert env.adapter.enter(execution)
    monkeypatch.setattr(execution.worker, "_snapshot_invocation", lambda call: (_ for _ in ()).throw(MemoryError()))
    env.pool.run()
    for _ in range(3):
        env.adapter.advance()
    assert env.provider.calls == [] and env.core.provider_entered(execution.ticket)
    assert execution.invocation_phase is InvocationPhase.ASSIGNED
    assert execution.invocation_owner is execution.worker
    assert not execution.retired and not execution.physical_returned
    assert env.adapter.pending_worker_count() == 1


def test_n1_concurrent_and_same_thread_duplicate_runner_cannot_claim_return(qapp):
    started, release = Event(), Event()
    env = setup(provider=Provider())
    execution = prepare(env)
    env.adapter.advance()
    job = env.pool.jobs[0]
    def hook():
        job.run()
        assert not execution.handle.is_completed()
        started.set()
        assert release.wait(3)
    env.provider.hook = hook
    errors = []
    def run():
        try:
            env.pool.run()
        except BaseException as exc:
            errors.append(exc)
    thread = Thread(target=run)
    thread.start()
    try:
        assert started.wait(3)
        job.run()
        assert not execution.handle.is_completed()
        assert not execution.physical_returned
        assert len(env.provider.calls) == 1
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors
    env.runner.recover_executor_resources()
    assert execution.handle.is_completed()
    assert execution.physical_returned and len(env.provider.calls) == 1


@pytest.mark.parametrize("lookup_failures", [0, 1, 4])
@pytest.mark.parametrize("publication", ["before", "after"])
def test_n2_accepted_receipt_publication_failure_preserves_ticket(qapp, monkeypatch, lookup_failures, publication):
    from app.services.turn_persistence import TurnPreparationRegistration
    env = setup()
    original = TurnPreparationRegistration.__setattr__
    def publish(self, name, value):
        if name == "ticket" and value is not None:
            if publication == "after":
                original(self, name, value)
            raise MemoryError("synthetic receipt callback/allocation failure")
        original(self, name, value)
    monkeypatch.setattr(TurnPreparationRegistration, "__setattr__", publish)
    lookup = env.core.ticket_for_request
    remaining = [lookup_failures]
    def read(*a):
        if remaining[0]:
            remaining[0] -= 1
            raise MemoryError()
        return lookup(*a)
    monkeypatch.setattr(env.core, "ticket_for_request", read)
    with pytest.raises(MemoryError):
        prepare(env)
    execution = env.adapter.execution_for(env.request)
    assert execution.preparation_phase is PreparationPhase.ACCEPTED
    assert execution.ticket is next(iter(env.core._tickets.values())).ticket
    for _ in range(4):
        env.adapter.advance()
        with pytest.raises(ValueError, match="already"):
            redrive(env, execution)
    assert len(env.core._tickets) == 1
    assert len(env.store.initial_commands) <= 1 and not env.provider.calls


def test_n2_registration_receipt_allocation_failure_before_core_is_redrivable(qapp, monkeypatch):
    from app.services import persistence_chat_execution as module
    env = setup()
    constructor = module.TurnPreparationRegistration
    monkeypatch.setattr(module, "TurnPreparationRegistration", lambda *a: (_ for _ in ()).throw(MemoryError()))
    with pytest.raises(MemoryError):
        prepare(env)
    execution = env.adapter.execution_for(env.request)
    assert execution.preparation_phase is PreparationPhase.UNACCEPTED
    assert not env.core._tickets and not env.store.initial_commands
    monkeypatch.setattr(module, "TurnPreparationRegistration", constructor)
    assert redrive(env, execution) is execution
    assert len(env.core._tickets) == len(env.store.initial_commands) == 1


@pytest.mark.parametrize("action", [None, "request", "shutdown", "cancel"])
def test_n3_factory_return_loss_retains_and_cleans_exact_worker(qapp, action):
    workers, cleaned = [], []
    class ResourceWorker(ChatWorker):
        def dispose_unstarted(self):
            cleaned.append(self)
            super().dispose_unstarted()
    def factory(*a, **k):
        worker = ResourceWorker(*a, **k)
        workers.append(worker)
        execution = env.adapter.execution_for(env.request)
        assert execution.allocation.worker is worker
        env.adapter.advance()
        assert not k["snapshot_entry"]()
        if action:
            revoke(env, execution, action)
        raise MemoryError("synthetic factory callback return loss")
    env = setup(worker_factory=factory)
    execution = prepare(env)
    env.adapter.advance()
    for _ in range(3):
        env.adapter.advance()
    assert execution.worker is workers[0] and cleaned == workers
    assert execution.physical_returned and execution.retired
    assert execution.worker.context_snapshot is None
    assert not env.pool.jobs and not env.provider.calls and env.runner.live_execution_count == 0


def test_n3_allocation_publication_failure_keeps_partial_exact_worker(qapp, monkeypatch):
    accept = ChatWorkerAllocation.accept
    def publish(slot, worker):
        accept(slot, worker)
        raise MemoryError("synthetic constructor publication failure")
    monkeypatch.setattr(ChatWorkerAllocation, "accept", publish)
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    assert execution.worker is execution.allocation.worker
    assert execution.worker is not None and execution.allocation_cleanup_completed
    env.adapter.advance()
    assert execution.retired and not env.provider.calls


@pytest.mark.parametrize("failure", ["before_cleanup", "after_cleanup"])
def test_n3_cleanup_callback_failure_remains_physical_pending_and_redrives(qapp, failure):
    cleaned = []
    class ResourceWorker(ChatWorker):
        def dispose_unstarted(self):
            cleaned.append(self)
            env.adapter.advance()
            if failure == "after_cleanup":
                super().dispose_unstarted()
            if len(cleaned) == 1:
                raise MemoryError("synthetic cleanup return loss")
            super().dispose_unstarted()
    def factory(*a, **k):
        worker = ResourceWorker(*a, **k)
        env.adapter.cancel(env.adapter.execution_for(env.request))
        return worker
    env = setup(worker_factory=factory)
    execution = prepare(env)
    env.adapter.advance()
    assert not execution.physical_returned and not execution.retired
    assert env.adapter.pending_worker_count() == 1
    env.adapter.advance()
    assert execution.physical_returned and execution.retired
    assert cleaned == [execution.worker, execution.worker]
    assert not env.provider.calls


def test_n3_uninstrumented_factory_return_loss_stays_uncertain_until_recovered(qapp):
    workers = []
    def factory(*a, **k):
        k.pop("allocation")
        workers.append(ChatWorker(*a, **k))
        raise MemoryError("synthetic unobserved allocation")
    env = setup(worker_factory=factory)
    execution = prepare(env)
    for _ in range(4):
        env.adapter.advance()
    assert len(workers) == 1 and execution.worker is None
    assert execution.allocation_phase is AllocationPhase.UNCERTAIN
    assert not execution.retired and not execution.physical_returned
    assert env.adapter.pending_worker_count() == 1
    execution.allocation.accept(workers[0])
    env.adapter.advance()
    assert execution.worker is workers[0] and execution.allocation_cleanup_completed
    assert execution.physical_returned and execution.retired and not env.provider.calls


def test_n3_proven_preallocation_failure_safely_redrives(qapp):
    calls = []
    def factory(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            k["allocation"].reject_unallocated()
            raise MemoryError("synthetic proven pre-allocation rejection")
        return ChatWorker(*a, **k)
    env = setup(worker_factory=factory)
    execution = prepare(env)
    env.adapter.advance()
    assert execution.worker is None and execution.physical_returned
    assert env.core.inspect(execution.ticket).semantic is None
    env.adapter.advance()
    env.pool.run()
    assert calls == [1, 1] and len(env.provider.calls) == 1


@pytest.mark.parametrize("action", [None, "storage", "eligibility", "materialization", "mismatch", "terminal",
                                        "shutdown", "request", "fence", "activation", "cancel"])
def test_n4_final_snapshot_rechecks_all_execution_eligibility(qapp, monkeypatch, action):
    calls = []
    def factory(*a, **k):
        calls.append(1)
        return ChatWorker(*a, **k)
    env = setup(worker_factory=factory)
    execution = prepare(env)
    snapshot = env.core.snapshot_for_execution
    reads = [0]
    def read(*a):
        value = snapshot(*a)
        reads[0] += 1
        if reads[0] == 2:
            record = env.core._record(execution.ticket)
            if action == "storage":
                env.store.open = False
            elif action == "eligibility":
                record.initial.confirmed = False
            elif action == "materialization":
                record.materialization = Materialization.UNCONFIRMED
            elif action == "mismatch":
                record.evidence_mismatch = True
            elif action:
                revoke(env, execution, action)
        return value
    monkeypatch.setattr(env.core, "snapshot_for_execution", read)
    env.adapter.advance()
    assert len(calls) == (1 if action is None else 0)
    assert env.runner.live_execution_count == (1 if action is None else 0)
    assert not env.provider.calls
    if action is None:
        env.pool.run()
        assert len(env.provider.calls) == 1
    else:
        assert not env.pool.jobs


@pytest.mark.parametrize("action", ["storage", "eligibility", "mismatch", "terminal", "shutdown", "request", "fence", "activation"])
def test_n4_factory_revocation_keeps_cleanup_but_prohibits_registration(qapp, action):
    cleaned = []
    class ResourceWorker(ChatWorker):
        def dispose_unstarted(self):
            cleaned.append(self)
            super().dispose_unstarted()
    def factory(*a, **k):
        worker = ResourceWorker(*a, **k)
        execution = env.adapter.execution_for(env.request)
        record = env.core._record(execution.ticket)
        if action == "storage":
            env.store.open = False
        elif action == "eligibility":
            record.initial.confirmed = False
        elif action == "mismatch":
            record.evidence_mismatch = True
        else:
            revoke(env, execution, action)
        return worker
    env = setup(worker_factory=factory)
    execution = prepare(env)
    env.adapter.advance()
    assert cleaned == [execution.worker]
    assert execution.physical_returned and execution.handle is None
    assert not env.pool.jobs and not env.provider.calls
    assert env.runner.live_execution_count == 0


def test_registration_return_loss_preserves_handle_and_continues_dispatch(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    reserved = env.adapter._reserve
    def lost(exact, handle):
        reserved(exact, handle)
        assert exact.handle is handle
        raise MemoryError("synthetic registration return loss")
    monkeypatch.setattr(env.adapter, "_reserve", lost)
    env.adapter.advance()
    handle = execution.handle
    assert handle is not None and not handle.dispatch_rejected
    assert execution.allocation.worker is execution.worker
    assert not execution.allocation_cleanup_completed and not execution.physical_returned
    assert not env.pool.jobs and not env.provider.calls
    monkeypatch.setattr(env.adapter, "_reserve", reserved)
    env.adapter.advance()
    assert execution.handle is handle and len(env.pool.jobs) == 1
    env.pool.run()
    env.adapter.advance()
    assert execution.retired and env.runner.live_execution_count == 0 and len(env.provider.calls) == 1
