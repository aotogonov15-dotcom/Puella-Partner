"""N6: partial admission keeps rollback and Future completion owners."""

from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import replace
import sqlite3
from threading import Event, Thread

import pytest

from app.models.conversation import ConversationId, TurnId, TurnState
from app.models.conversation_create import AttemptDurability, AttemptState, CreateConversationCommand
from app.models.conversation_initial import InitialTurnCommand
from app.models.conversation_terminal import TerminalCommandKind, TerminalTurnCommand
from app.services import conversation_store as storage


CID = ConversationId("a" * 32)


class _Operation:
    def __init__(self, owner, kind):
        self.owner, self.kind = owner, kind
        if kind in ("initial", "terminal"):
            owner.create_conversation(CreateConversationCommand(
                owner.store_id, CID, "character", 100)).future.result(10)
            initial = InitialTurnCommand(
                owner.store_id, CID, "character", TurnId("b" * 32), 101,
                "synthetic", 9, "recent-pairs-v1", "c" * 64)
            if kind == "initial":
                self.command = initial
                self.identity = initial.turn_id
            else:
                for tid in (TurnId("b" * 32), TurnId("e" * 32)):
                    first = owner.write_initial_turn(replace(initial, turn_id=tid))
                    first.future.result(10)
                    owner.collect_initial_history_input(first.attempt_id)
                self.command = TerminalTurnCommand(owner.store_id, CID, "character", initial.turn_id,
                    "d" * 32, TurnState.SUCCEEDED, 200, None, "reply", 5, "f" * 64)
                self.identity = TerminalCommandKind.TERMINAL_TURN
            self.submit = getattr(owner, f"write_{kind}_turn")
            self.attempts = getattr(owner, f"_{kind}_attempts")
            self.index = getattr(owner, f"_{kind}_by_logical")
        else:
            self.command = CreateConversationCommand(owner.store_id, CID, "character", 100)
            self.submit = owner.create_conversation
            self.attempts = owner._create_attempts
            self.index = owner._create_by_logical
            self.identity = CID

    def different_command(self):
        if self.kind == "terminal":
            return replace(self.command, turn_id=TurnId("e" * 32), terminal_op_id="e" * 32)
        if self.kind == "initial":
            return replace(self.command, turn_id=TurnId("e" * 32))
        return replace(self.command, conversation_id=ConversationId("e" * 32))

    def barrier(self):
        self.owner.read_context_history(CID, before_turn_seq=1).result(10)

    def receive(self, submission):
        result = submission.future.result(10)
        if self.kind == "initial":
            if result.history_input is not None:
                assert self.owner.collect_initial_history_input(submission.attempt_id) is result.history_input
            return result.receipt
        if self.kind == "terminal":
            return result.receipt
        return result


@pytest.fixture(params=["initial", "create", "terminal"])
def operation(tmp_path, request, monkeypatch):
    owner = storage.ConversationStore(app_root=tmp_path / "PuellaPartner")
    assert owner.start().result(10).ready
    op = _Operation(owner, request.param)
    try:
        yield op
    finally:
        monkeypatch.undo()
        try:
            owner.close()
        except RuntimeError:
            # Synthetic-store teardown also permits the baseline RED case to
            # retire its physical QThread without masking the failed assertion.
            with owner._lock:
                owner._initial_attempts.clear()
                owner._initial_by_logical.clear()
                owner._create_attempts.clear()
                owner._create_by_logical.clear()
                owner._terminal_attempts.clear()
                owner._terminal_by_logical.clear()
                owner._private_initial_history.clear()
                getattr(owner, "_write_admissions", {}).clear()
            owner.close()


def _snapshot(op):
    path = op.owner._app_root / "conversations" / "conversations.sqlite3"
    with sqlite3.connect(path) as connection:
        return {table: connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                for table in ("store_meta", "schema_migrations", "conversations", "turns")}


@pytest.mark.parametrize("cleanup_failures", [1, 3])
def test_logical_registration_and_rollback_hash_failures_keep_exact_owner(
        operation, monkeypatch, cleanup_failures):
    op = operation
    previous = op.submit(op.different_command())
    op.barrier()
    assert previous.attempt_id in op.attempts  # unrelated uncollected result
    before = _snapshot(op)
    original_hash = type(op.identity).__hash__
    calls, remaining = 0, cleanup_failures

    def hash_with_fault(identity):
        nonlocal calls, remaining
        if identity == op.identity:
            calls += 1
            if calls == 2:
                raise MemoryError("logical registration fault")
            if calls > 2 and remaining:
                remaining -= 1
                raise MemoryError("admission rollback hash fault")
        return original_hash(identity)

    monkeypatch.setattr(type(op.identity), "__hash__", hash_with_fault)
    failed = op.submit(op.command)
    assert failed.future.done()
    with pytest.raises(MemoryError, match="logical registration fault") as caught:
        failed.future.result(10)
    assert failed.attempt_id in op.owner._write_admissions
    assert op.attempts[failed.attempt_id].state is not AttemptState.QUEUED
    assert _snapshot(op) == before

    while remaining:
        with pytest.raises(RuntimeError, match="admission rollback pending"):
            op.owner.retry_admission_rollbacks()
        assert failed.attempt_id in op.owner._write_admissions
    monkeypatch.setattr(type(op.identity), "__hash__", original_hash)
    assert op.receive(previous).attempt_durability is AttemptDurability.COMMITTED
    op.owner.retry_admission_rollbacks()
    assert failed.attempt_id not in op.attempts
    assert op.owner._write_admissions == {}
    assert op.index == {}
    assert op.owner._private_initial_history == {}
    assert _snapshot(op) == before
    with pytest.raises(MemoryError, match="logical registration fault") as collected:
        failed.future.result(10)
    assert collected.value is caught.value  # the original failure remains collectable
    assert op.receive(op.submit(op.command)).attempt_durability is AttemptDurability.COMMITTED
    op.barrier()
    op.owner.close()
    assert op.owner.phase is storage.StoragePhase.CLOSED


class _PopFault(dict):
    def __init__(self, values, *, after_removal=False):
        super().__init__(values)
        self.after_removal = after_removal
        self.fail = True

    def pop(self, key, *args):
        if self.fail:
            self.fail = False
            if self.after_removal:
                super().pop(key, *args)
            raise MemoryError("registry rollback fault")
        return super().pop(key, *args)


def _reject_before_enqueue(op, monkeypatch):
    queue = op.owner._thread.commands
    real_put = queue.put

    def put(job, *args, **kwargs):
        if isinstance(job, (storage._CreateJob, storage._InitialJob, storage._TerminalJob)) \
                and job.command.logical_identity == op.command.logical_identity:
            raise MemoryError("pre-enqueue admission fault")
        return real_put(job, *args, **kwargs)

    monkeypatch.setattr(queue, "put", put)
    return queue, real_put


@pytest.mark.parametrize("callback_failure", [False, True])
@pytest.mark.parametrize("redrive", ["retry", "close"])
def test_generation_fault_after_failure_publication_cannot_leave_active_completion(
        operation, monkeypatch, callback_failure, redrive):
    op = operation
    before = _snapshot(op)
    queue, real_put = _reject_before_enqueue(op, monkeypatch)
    future_type = {"initial": storage._InitialFuture, "create": storage._CreateFuture,
                   "terminal": storage._TerminalFuture}[op.kind]
    real_publish = future_type.set_exception
    admissions, faults = [], []

    class GenerationFault(int):
        def __add__(self, value):
            if not faults:
                faults.append(True)
                raise MemoryError("single-shot generation failure after publication")
            return int(self) + value

    def publish(future, error):
        admissions.extend(op.owner._write_admissions.values())
        real_publish(future, error)
        assert future.done()
        with op.owner._lock:
            op.owner._obligation_generation = GenerationFault(op.owner._obligation_generation)
        if callback_failure:
            raise SystemExit("publication callback escaped after completion")

    monkeypatch.setattr(future_type, "set_exception", publish)
    failed = op.submit(op.command)
    owned, = admissions
    assert faults and failed.future.done()
    assert not owned.completion_active and owned.completion_settled
    assert owned.attempt.state is storage.AttemptState.RETIRED
    assert _snapshot(op) == before
    monkeypatch.setattr(queue, "put", real_put)
    if redrive == "retry":
        op.owner.retry_admission_rollbacks()
    op.owner.close()
    assert op.owner.phase is storage.StoragePhase.CLOSED
    assert op.owner.observe().pending_physical_work == 0
    assert op.owner._write_admissions == {} and op.attempts == {} and op.index == {}
    with pytest.raises(MemoryError, match="pre-enqueue"):
        failed.future.result(10)


@pytest.mark.parametrize("callback_failure", [False, True])
@pytest.mark.parametrize("redrive", ["retry", "close"])
def test_delivery_generation_fault_preserves_settlement_and_fails_observation_closed(
        operation, monkeypatch, callback_failure, redrive):
    op = operation
    before_generation = op.owner.observe().generation
    future_type = {"initial": storage._InitialFuture, "create": storage._CreateFuture,
                   "terminal": storage._TerminalFuture}[op.kind]
    real_publish = future_type.set_result
    blocked = True
    publications, received = [], []

    class GenerationFault(int):
        def __add__(self, value):
            if blocked:
                raise MemoryError("persistent observation generation fault")
            return int(self) + value

    def callback(future):
        with op.owner._lock:
            op.owner._obligation_generation = GenerationFault(op.owner._obligation_generation)
        result = future.result(10)
        received.append(result)
        if op.kind == "initial":
            assert op.owner.collect_initial_history_input(result.receipt.attempt_id) is result.history_input
        if callback_failure:
            raise SystemExit("callback escaped after successful handoff")

    def publish(future, result):
        publications.append(result)
        future.add_done_callback(callback)
        real_publish(future, result)

    monkeypatch.setattr(future_type, "set_result", publish)
    submitted = op.submit(op.command)
    op.barrier()  # delivery returned and the exact queue owner was released
    assert len(publications) == len(received) == 1 and submitted.future.done()
    receipt = received[0] if op.kind == "create" else received[0].receipt
    assert receipt.attempt_durability is AttemptDurability.COMMITTED
    assert op.attempts == {} and op.index == {} and op.owner.phase is storage.StoragePhase.READY
    with pytest.raises(RuntimeError, match="observation generation update pending"):
        op.owner.observe()
    after = _snapshot(op)
    blocked = False
    if redrive == "retry":
        op.owner.retry_admission_rollbacks()
        assert op.owner.observe().generation > before_generation
    op.owner.close()
    assert op.owner.observe().pending_physical_work == 0
    assert submitted.future.result(10) is received[0]
    assert len(publications) == len(received) == 1 and _snapshot(op) == after


@pytest.mark.parametrize("boundary", [
    "owner", "attempt", "logical", "private_history", "unknown_receipt", "unknown_command", "queue",
])
def test_registration_boundaries_fail_before_mutation_and_cleanup_is_retryable(
        operation, monkeypatch, boundary):
    op = operation
    if op.kind == "create" and boundary in ("private_history", "unknown_command"):
        pytest.skip("initial-only reservations")
    if op.kind == "terminal" and boundary == "private_history":
        pytest.skip("initial-only history reservation")
    previous = op.submit(op.different_command())
    op.barrier()
    before = _snapshot(op)
    class RegistrationFault(dict):
        def __setitem__(self, key, value):
            if boundary != "owner":
                super().__setitem__(key, value)
            raise MemoryError(f"{boundary} registration fault")

    names = {
        "owner": "_write_admissions", "attempt": f"_{op.kind}_attempts",
        "logical": f"_{op.kind}_by_logical", "private_history": "_private_initial_history",
        "unknown_receipt": f"_unknown_{op.kind}_receipts" if op.kind != "create" else "_unknown_receipts",
        "unknown_command": f"_unknown_{op.kind}_commands",
    }
    if boundary == "queue":
        queue, real_put = _reject_before_enqueue(op, monkeypatch)
    else:
        name = names[boundary]
        monkeypatch.setattr(op.owner, name, RegistrationFault(getattr(op.owner, name)))
        op.attempts = getattr(op.owner, f"_{op.kind}_attempts")
        op.index = getattr(op.owner, f"_{op.kind}_by_logical")
    if boundary != "owner":
        # Exercise fallible logical removal after any earlier partial stage.
        index = _PopFault(op.index)
        # Keep the registration fault if this is the faulting index itself.
        if boundary != "logical":
            monkeypatch.setattr(op.owner, f"_{op.kind}_by_logical", index)
            op.index = index
        else:
            real_pop = op.index.pop
            remaining = True

            def pop(*args):
                nonlocal remaining
                if remaining:
                    remaining = False
                    raise MemoryError("registry rollback fault")
                return real_pop(*args)

            monkeypatch.setattr(op.index, "pop", pop)
    failed = op.submit(op.command)
    assert failed.future.done()
    with pytest.raises(MemoryError, match="registration fault|pre-enqueue admission fault"):
        failed.future.result(10)
    assert _snapshot(op) == before
    # Registration failures that precede logical insertion have no logical
    # removal to perform. Later stages retain the exact rollback owner.
    if boundary not in ("owner", "attempt"):
        assert failed.attempt_id in op.owner._write_admissions
        op.owner.retry_admission_rollbacks()
    assert op.owner._write_admissions == {}
    assert failed.attempt_id not in op.attempts
    assert op.receive(previous).attempt_durability is AttemptDurability.COMMITTED
    if boundary == "queue":
        monkeypatch.setattr(queue, "put", real_put)
    else:
        name = names[boundary]
        monkeypatch.setattr(op.owner, name, dict(getattr(op.owner, name)))
    assert op.receive(op.submit(op.command)).attempt_durability is AttemptDurability.COMMITTED
    op.barrier()
    op.owner.close()


def test_multistage_cleanup_and_close_retry_do_not_double_remove(operation, monkeypatch):
    op = operation
    previous = op.submit(op.different_command())
    op.barrier()
    before = _snapshot(op)
    queue, real_put = _reject_before_enqueue(op, monkeypatch)
    index = _PopFault(op.index, after_removal=True)
    monkeypatch.setattr(op.owner, f"_{op.kind}_by_logical", index)
    op.index = index
    reservation_name = f"_unknown_{op.kind}_receipts" if op.kind != "create" else "_unknown_receipts"
    reservation = _PopFault(getattr(op.owner, reservation_name))
    monkeypatch.setattr(op.owner, reservation_name, reservation)
    attempts = _PopFault(op.attempts, after_removal=True)
    monkeypatch.setattr(op.owner, f"_{op.kind}_attempts", attempts)
    op.attempts = attempts
    failed = op.submit(op.command)
    owned = op.owner._write_admissions[failed.attempt_id]
    assert failed.future.done() and owned.completion_settled
    with pytest.raises(MemoryError, match="pre-enqueue"):
        failed.future.result(10)
    assert op.command.logical_identity not in index  # removal happened before failure
    assert op.receive(previous).attempt_durability is AttemptDurability.COMMITTED
    for _ in range(2):
        with pytest.raises(RuntimeError, match="admission rollback pending"):
            op.owner.close()
        assert op.owner._write_admissions[failed.attempt_id] is owned
        assert owned.attempt.state is AttemptState.SETTLING
        assert op.owner.phase is storage.StoragePhase.CLOSING
        assert op.owner._physical_closed and not op.owner._thread.isRunning()
        assert _snapshot(op) == before
    monkeypatch.setattr(queue, "put", real_put)
    op.owner.close()
    assert owned.attempt.state is AttemptState.RETIRED
    assert op.owner._write_admissions == {} and op.attempts == {} and op.index == {}
    assert op.owner._private_initial_history == {}
    assert op.owner.phase is storage.StoragePhase.CLOSED


@pytest.mark.parametrize("delivery", ["retry", "cancel", "after_publication"])
def test_failure_future_publication_is_owned_until_settled(operation, monkeypatch, delivery):
    op = operation
    before = _snapshot(op)
    queue, real_put = _reject_before_enqueue(op, monkeypatch)
    future_type = {"initial": storage._InitialFuture, "create": storage._CreateFuture,
                   "terminal": storage._TerminalFuture}[op.kind]
    real_set_exception = future_type.set_exception
    calls = []
    blocked = True

    def publish(future, error):
        calls.append(future)
        if delivery == "after_publication":
            real_set_exception(future, error)
            raise MemoryError("post-publication fault")
        if blocked:
            raise MemoryError("failure publication fault")
        return real_set_exception(future, error)

    monkeypatch.setattr(future_type, "set_exception", publish)
    failed = op.submit(op.command)
    if delivery != "after_publication":
        assert not failed.future.done()
        owned = op.owner._write_admissions[failed.attempt_id]
        assert owned.cleanup_done and not owned.completion_settled
        assert failed.attempt_id not in op.attempts  # exact admission still owns it
        with pytest.raises(RuntimeError, match="admission rollback pending"):
            op.owner.close()
        assert op.owner._write_admissions[failed.attempt_id] is owned
        blocked = False
        if delivery == "cancel":
            assert failed.future.cancel()
        op.owner.retry_admission_rollbacks()
        assert owned.attempt.state is AttemptState.RETIRED
    if delivery == "cancel":
        with pytest.raises(CancelledError):
            failed.future.result(10)
        assert len(calls) == 2  # cancellation requires no additional publication
    else:
        with pytest.raises(MemoryError, match="pre-enqueue"):
            failed.future.result(10)
        assert len(calls) == (3 if delivery == "retry" else 1)
    assert failed.future.done() and op.owner._write_admissions == {}
    assert _snapshot(op) == before
    monkeypatch.setattr(queue, "put", real_put)
    op.owner.close()


def test_concurrent_retry_and_close_keep_inflight_failure_delivery_owner(operation, monkeypatch):
    op = operation
    queue, real_put = _reject_before_enqueue(op, monkeypatch)
    future_type = {"initial": storage._InitialFuture, "create": storage._CreateFuture,
                   "terminal": storage._TerminalFuture}[op.kind]
    real_set_exception = future_type.set_exception

    def fail_publication(*args):
        raise MemoryError("failure publication fault")

    monkeypatch.setattr(future_type, "set_exception", fail_publication)
    failed = op.submit(op.command)
    owned = op.owner._write_admissions[failed.attempt_id]
    monkeypatch.setattr(future_type, "set_exception", real_set_exception)
    entered, release = Event(), Event()
    callbacks, errors, callback_errors = [], [], []

    def callback(future):
        try:
            callbacks.append(future)
            entered.set()
            assert release.wait(10)
        except BaseException as exc:
            callback_errors.append(exc)
            raise

    def retry():
        try:
            op.owner.retry_admission_rollbacks()
        except BaseException as exc:
            errors.append(exc)

    failed.future.add_done_callback(callback)
    publisher = Thread(target=retry)
    publisher.start()
    try:
        assert entered.wait(10)
        assert failed.future.done() and owned.completion_active
        with pytest.raises(RuntimeError, match="admission rollback pending"):
            op.owner.retry_admission_rollbacks()
        with pytest.raises(RuntimeError, match="admission rollback pending"):
            op.owner.close()
        assert op.owner._write_admissions[failed.attempt_id] is owned
        assert not owned.completion_settled
    finally:
        release.set()
        publisher.join(10)
    assert not publisher.is_alive() and not errors and callbacks == [failed.future]
    assert not callback_errors
    assert owned.attempt.state is AttemptState.RETIRED
    assert op.owner._write_admissions == {}
    monkeypatch.setattr(queue, "put", real_put)
    op.owner.close()


@pytest.mark.parametrize("boundary", ["append", "put_return"])
def test_post_enqueue_failure_keeps_accepted_job_and_retries_notification(
        operation, monkeypatch, boundary):
    op = operation
    queue = op.owner._thread.commands
    entered, release = Event(), Event()
    real_history = storage._history
    real_put, real_append = queue.put, queue._put
    real_notify = queue.not_empty.notify
    notification_fault = True
    exact_jobs = []

    def hold_worker(*args):
        entered.set()
        assert release.wait(10)
        return real_history(*args)

    monkeypatch.setattr(storage, "_history", hold_worker)
    blocker = op.owner.read_context_history(CID, before_turn_seq=1)
    assert entered.wait(10)

    def append(job):
        real_append(job)
        if isinstance(job, (storage._CreateJob, storage._InitialJob, storage._TerminalJob)):
            exact_jobs.append(job)
            if boundary == "append":
                raise MemoryError("post-append fault")

    def notify(*args):
        if notification_fault:
            raise MemoryError("notification fault")
        return real_notify(*args)

    monkeypatch.setattr(queue, "_put", append)
    # In the put_return case the original put must notify before its wrapper
    # escapes. The retry notification then fails independently.
    if boundary == "append":
        monkeypatch.setattr(queue.not_empty, "notify", notify)
    else:
        def put_then_fault(job, *args, **kwargs):
            real_put(job, *args, **kwargs)
            if isinstance(job, (storage._CreateJob, storage._InitialJob, storage._TerminalJob)):
                monkeypatch.setattr(queue.not_empty, "notify", notify)
                raise MemoryError("post-put return fault")
        monkeypatch.setattr(queue, "put", put_then_fault)
    try:
        submitted = op.submit(op.command)
        owned = op.owner._write_admissions[submitted.attempt_id]
        assert owned.accepted and owned.failure is None
        assert op.attempts[submitted.attempt_id].state is AttemptState.QUEUED
        with queue.mutex:
            assert list(queue.queue) == exact_jobs and len(exact_jobs) == 1
        assert not submitted.future.done()
        with pytest.raises(RuntimeError, match="admission rollback pending"):
            op.owner.retry_admission_rollbacks()
        notification_fault = False
        op.owner.retry_admission_rollbacks()
        assert op.owner._write_admissions == {}
    finally:
        notification_fault = False
        release.set()
    blocker.result(10)
    monkeypatch.setattr(queue, "put", real_put)
    monkeypatch.setattr(queue, "_put", real_append)
    assert op.receive(submitted).attempt_durability is AttemptDurability.COMMITTED
    op.barrier()
    assert len(exact_jobs) == 1 and op.attempts == {} and op.index == {}
    op.owner.close()


def test_rollback_retry_cannot_remove_concurrently_admitted_successor(operation, monkeypatch):
    op = operation
    previous = op.submit(op.different_command())
    op.barrier()
    before = _snapshot(op)
    entered, release = Event(), Event()
    real_history = storage._history
    cleanup_fault = True
    registration_fault = True

    def hold_worker(*args):
        entered.set()
        assert release.wait(10)
        return real_history(*args)

    class LogicalIndex(dict):
        def __setitem__(self, key, value):
            nonlocal registration_fault
            if key == op.command.logical_identity and registration_fault:
                registration_fault = False
                raise MemoryError("logical registration fault")
            return super().__setitem__(key, value)

        def get(self, key, *args):
            if key == op.command.logical_identity and cleanup_fault:
                raise MemoryError("logical cleanup fault")
            return super().get(key, *args)

    index = LogicalIndex(op.index)
    monkeypatch.setattr(op.owner, f"_{op.kind}_by_logical", index)
    op.index = index
    failed = op.submit(op.command)
    owned = op.owner._write_admissions[failed.attempt_id]
    with pytest.raises(MemoryError, match="logical registration fault"):
        failed.future.result(10)
    assert not owned.accepted and not owned.cleanup_done
    assert op.receive(previous).attempt_durability is AttemptDurability.COMMITTED
    monkeypatch.setattr(storage, "_history", hold_worker)
    blocker = op.owner.read_context_history(CID, before_turn_seq=1)
    assert entered.wait(10)
    submissions, errors = [], []

    def submit():
        try:
            submissions.append(op.submit(op.command))
        except BaseException as exc:
            errors.append(exc)

    submitter = Thread(target=submit)
    submitter.start()
    try:
        submitter.join(10)
        assert not submitter.is_alive() and not errors and len(submissions) == 1
        successor = submissions[0]
        assert index[op.command.logical_identity] == successor.attempt_id
        assert op.attempts[successor.attempt_id].state is AttemptState.QUEUED
        cleanup_fault = False
        op.owner.retry_admission_rollbacks()
        assert owned.attempt.state is AttemptState.RETIRED
        assert failed.attempt_id not in op.attempts
        assert index[op.command.logical_identity] == successor.attempt_id
        assert _snapshot(op) == before
    finally:
        release.set()
        submitter.join(10)
    blocker.result(10)
    assert op.receive(successor).attempt_durability is AttemptDurability.COMMITTED
    op.barrier()
    assert op.attempts == {} and index == {} and op.owner._write_admissions == {}
    op.owner.close()


def test_close_latches_admission_before_failure_callbacks_and_reentrant_close(
        operation, monkeypatch):
    op = operation
    before = _snapshot(op)
    queue, real_put = _reject_before_enqueue(op, monkeypatch)
    future_type = {"initial": storage._InitialFuture, "create": storage._CreateFuture, "terminal": storage._TerminalFuture}[op.kind]
    real_set_exception = future_type.set_exception

    def fail_publication(*args):
        raise MemoryError("failure publication fault")

    monkeypatch.setattr(future_type, "set_exception", fail_publication)
    failed = op.submit(op.command)
    owned = op.owner._write_admissions[failed.attempt_id]
    monkeypatch.setattr(future_type, "set_exception", real_set_exception)
    monkeypatch.setattr(queue, "put", real_put)
    observed, callback_errors = [], []

    def callback(future):
        try:
            assert future is failed.future
            assert op.owner.phase is storage.StoragePhase.CLOSING
            rejected = op.submit(op.command)
            result = rejected.future.result(10)
            receipt = result.receipt if op.kind != "create" else result
            observed.append(receipt.reason.value)
            with pytest.raises(RuntimeError, match="admission rollback pending"):
                op.owner.close()
            assert op.owner._write_admissions[failed.attempt_id] is owned
            assert owned.completion_active and not owned.completion_settled
        except BaseException as exc:
            callback_errors.append(exc)
            raise

    failed.future.add_done_callback(callback)
    op.owner.close()
    assert observed == ["ADMISSION_CLOSED"]
    assert not callback_errors
    assert owned.attempt.state is AttemptState.RETIRED
    assert failed.future.done() and op.owner._write_admissions == {}
    assert _snapshot(op) == before
    assert op.owner.phase is storage.StoragePhase.CLOSED
