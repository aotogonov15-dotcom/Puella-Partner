"""N3: accepted queue removal must preserve an exact worker owner."""

from __future__ import annotations

from pathlib import Path
import sqlite3
from threading import Event, get_ident

import pytest

from app.models.conversation import ConversationId, TurnId, TurnState
from app.models.conversation_create import (
    AttemptDurability, AttemptState, CreateConversationCommand, CreateReason, WriteStage,
)
from app.models.conversation_initial import InitialReason, InitialTurnCommand
from app.models.conversation_terminal import TerminalReason, TerminalTurnCommand
from app.services import conversation_schema as schema
from app.services import conversation_store as storage


CID = ConversationId("a" * 32)


def _snapshot(app: Path):
    with sqlite3.connect(app / "conversations" / "conversations.sqlite3") as connection:
        return {table: connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                for table in ("store_meta", "schema_migrations", "conversations", "turns")}


def _exercise_fault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, kind: str,
                    route: str, boundary: str, index: int,
                    delivery: str = "normal", close_retry: bool = False,
                    fault_type: type[Exception] = MemoryError) -> None:
    app = tmp_path / "PuellaPartner"
    entered, release = Event(), Event()
    real_history = storage._history

    def hold_worker(*args):
        entered.set()
        assert release.wait(10)
        if route != "normal":
            raise schema.StoreVerificationError("synthetic read incident")
        return real_history(*args)

    owner = storage.ConversationStore(app_root=app)
    assert owner.start().result(10).ready
    parent = CreateConversationCommand(owner.store_id, CID, "character", 100)
    assert owner.create_conversation(parent).future.result(10).attempt_durability is AttemptDurability.COMMITTED
    if kind == "terminal":
        for digit in ("0", "1", "2"):
            initial = owner.write_initial_turn(InitialTurnCommand(
                owner.store_id, CID, "character", TurnId(digit * 32), 101,
                "synthetic", 9, "recent-pairs-v1", "d" * 64))
            initial.future.result(10)
            owner.collect_initial_history_input(initial.attempt_id)
    monkeypatch.setattr(storage, "_history", hold_worker)
    blocker = owner.read_context_history(CID, before_turn_seq=1)
    assert entered.wait(10)
    thread = owner._thread
    queue = thread.commands

    def submit(job_kind: str, digit: str):
        if job_kind == "terminal":
            return owner.write_terminal_turn(TerminalTurnCommand(
                owner.store_id, CID, "character", TurnId(digit * 32), digit * 32,
                TurnState.SUCCEEDED, 200, None, "reply", 5, "e" * 64))
        if job_kind == "initial":
            command = InitialTurnCommand(owner.store_id, CID, "character", TurnId(digit * 32),
                                         101, "synthetic", 9, "recent-pairs-v1", "d" * 64)
            return owner.write_initial_turn(command)
        command = CreateConversationCommand(owner.store_id, ConversationId(digit * 32), "character", 100)
        return owner.create_conversation(command)

    try:
        if route == "finalizer":
            real_set_exception = blocker.set_exception

            def escape_read_completion(error):
                real_set_exception(error)
                raise MemoryError("single read completion escape to finalizer")

            monkeypatch.setattr(blocker, "set_exception", escape_read_completion)
        accepted = [(kind, submit(kind, digit)) for digit in ("0", "1", "2")]
        # Mixed successors exercise the same transfer and accepted drain.
        accepted += [("initial", submit("initial", "3")), ("create", submit("create", "4"))]
        trailing_read = owner.read_context_history(CID, before_turn_seq=1)
        target = accepted[index][1]
        with queue.mutex:
            exact_jobs = {job.attempt_id: job for job in queue.queue
                          if isinstance(job, (storage._InitialJob, storage._CreateJob, storage._TerminalJob))}
            puts_before_fault = queue.unfinished_tasks
        assert all((owner.initial_attempt_status(sub.attempt_id) if job_kind == "initial"
                    else owner.terminal_attempt_status(sub.attempt_id) if job_kind == "terminal"
                    else owner.create_attempt_status(sub.attempt_id))[0] is AttemptState.QUEUED
                   for job_kind, sub in accepted)
        if delivery == "cancelled":
            assert target.future.cancel()
        elif delivery == "failed":
            real_set_result = target.future.set_result

            def publish_then_fail(value):
                real_set_result(value)
                raise MemoryError("single delivery callback failure")

            monkeypatch.setattr(target.future, "set_result", publish_then_fail)

        removals = []
        observations = []
        snapshot_at_fault = None
        last_removed = None
        real_get = queue._get
        real_notify = queue.not_full.notify
        fault_pending = True

        def fault_after_removal(job):
            nonlocal fault_pending, snapshot_at_fault
            if getattr(job, "attempt_id", None) == target.attempt_id and fault_pending:
                fault_pending = False
                observations.append((job, thread._active_job, tuple(queue.queue), get_ident()))
                snapshot_at_fault = _snapshot(app)
                raise fault_type("single post-removal dequeue failure")

        def get():
            nonlocal last_removed
            job = real_get()
            last_removed = job
            removals.append(job)
            if boundary == "get-postprocess":
                fault_after_removal(job)
            return job

        def notify(n=1):
            fault_after_removal(last_removed)
            return real_notify(n)

        monkeypatch.setattr(queue, "_get", get)
        if boundary == "notify":
            monkeypatch.setattr(queue.not_full, "notify", notify)

        retry_pending = close_retry
        recovery_threads = []
        real_fail = thread._fail_unexecuted

        def fail_unexecuted(store, job):
            nonlocal retry_pending
            if job is exact_jobs[target.attempt_id]:
                recovery_threads.append(get_ident())
                if retry_pending:
                    retry_pending = False
                    raise MemoryError("single completion failure requires close retry")
            return real_fail(store, job)

        monkeypatch.setattr(thread, "_fail_unexecuted", fail_unexecuted)
    finally:
        release.set()

    assert owner._settlement_attempt.wait(10)
    needs_close_retry = close_retry or (route == "finalizer" and fault_type is MemoryError)
    if needs_close_retry:
        assert isinstance(owner._physical_error, MemoryError)
        assert thread.isRunning() and not owner._physical_closed
        assert thread._active_job is exact_jobs[target.attempt_id]
        assert not accepted[index + 1][1].future.done()
        with pytest.raises(RuntimeError, match="result delivery pending"):
            owner.close()
    assert thread.wait(10_000)
    assert not fault_pending
    removed, active, remaining_queue, fault_thread = observations[0]
    assert removed is active is exact_jobs[target.attempt_id]
    assert all(job is not removed for job in remaining_queue)
    assert fault_thread != get_ident()
    assert recovery_threads == [fault_thread] * (2 if close_retry else 1)
    assert thread._active_job is None and queue.empty() and owner._physical_closed
    # No compensating put, skipped item or double dequeue. Queue's original
    # unfinished-task bookkeeping is untouched (this lifecycle uses no join).
    assert queue.unfinished_tasks == puts_before_fault + int(needs_close_retry)
    assert all(sum(job is exact for job in removals) == 1 for exact in exact_jobs.values())
    assert sum(job is None for job in removals) == int(needs_close_retry)
    assert all(sub.future.done() for _, sub in accepted)
    if route != "normal":
        with pytest.raises(schema.StoreVerificationError):
            blocker.result(10)
    else:
        assert blocker.result(10) == ()
    with pytest.raises(storage.StorageClosedError):
        trailing_read.result(10)
    if not needs_close_retry:
        with pytest.raises(RuntimeError, match="result delivery pending"):
            owner.close()

    for position, (job_kind, sub) in enumerate(accepted):
        if job_kind == "initial":
            result = owner.collect_initial_result(sub.attempt_id)
            receipt = result.receipt
            if result.history_input is not None:
                assert owner.collect_initial_history_input(sub.attempt_id) is result.history_input
            assert owner.initial_attempt_status(sub.attempt_id) is None
        elif job_kind == "terminal":
            result = owner.collect_terminal_result(sub.attempt_id)
            receipt = result.receipt
            assert owner.terminal_attempt_status(sub.attempt_id) is None
        else:
            result = receipt = owner.collect_create_result(sub.attempt_id)
            assert owner.create_attempt_status(sub.attempt_id) is None
        assert receipt.attempt_id == sub.attempt_id
        if sub.future.cancelled():
            assert sub is target and delivery == "cancelled"
        else:
            assert sub.future.result(10) is result
        executed = route == "normal" and position < index
        assert receipt.attempt_durability is (AttemptDurability.COMMITTED if executed
                                             else AttemptDurability.NOT_COMMITTED)
        if not executed:
            assert receipt.stage is WriteStage.ADMISSION
            assert receipt.reason is (InitialReason.RECOVERY_REQUIRED if job_kind == "initial"
                                      else TerminalReason.RECOVERY_REQUIRED if job_kind == "terminal"
                                      else CreateReason.RECOVERY_REQUIRED)
            if job_kind == "initial":
                assert result.history_input is None
    assert _snapshot(app) == snapshot_at_fault
    assert owner._initial_attempts == owner._create_attempts == {}
    assert owner._initial_by_logical == owner._create_by_logical == {}
    assert owner._private_initial_history == {}
    assert owner._unknown_initial_receipts == owner._unknown_initial_commands == owner._unknown_receipts == {}
    assert owner._terminal_attempts == owner._terminal_by_logical == {}
    assert owner._unknown_terminal_receipts == owner._unknown_terminal_commands == {}
    owner.close()
    owner.close()
    assert owner.phase is storage.StoragePhase.CLOSED
    assert owner not in storage._active_stores


@pytest.mark.parametrize("kind", ["initial", "create", "terminal"])
@pytest.mark.parametrize("route", ["normal", "incident"])
@pytest.mark.parametrize("index", [0, 1, 2], ids=["head", "middle", "tail"])
@pytest.mark.parametrize("boundary", ["notify", "get-postprocess"])
def test_accepted_dequeue_failure_preserves_exact_job_and_successors(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, route: str,
        index: int, boundary: str) -> None:
    _exercise_fault(tmp_path, monkeypatch, kind=kind, route=route, boundary=boundary, index=index)


@pytest.mark.parametrize("kind", ["initial", "create", "terminal"])
@pytest.mark.parametrize("route", ["normal", "incident"])
@pytest.mark.parametrize("delivery", ["normal", "cancelled", "failed"])
def test_dequeue_failure_with_close_retry_and_delivery_fault(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, route: str, delivery: str) -> None:
    _exercise_fault(tmp_path, monkeypatch, kind=kind, route=route, boundary="notify", index=1,
                    delivery=delivery, close_retry=True)


@pytest.mark.parametrize("kind", ["initial", "create", "terminal"])
@pytest.mark.parametrize("boundary", ["notify", "get-postprocess"])
@pytest.mark.parametrize("fault_type", [MemoryError, storage.Empty])
def test_finalizer_dequeue_fault_cannot_claim_physical_close_with_an_active_job(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, boundary: str,
        fault_type: type[Exception]) -> None:
    _exercise_fault(tmp_path, monkeypatch, kind=kind, route="finalizer", boundary=boundary,
                    index=0, fault_type=fault_type)
