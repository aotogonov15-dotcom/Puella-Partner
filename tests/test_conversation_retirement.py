"""C1B/C1C-I retirement ownership in isolated synthetic stores."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import sqlite3
from threading import Event

import pytest

from app.models.conversation import ConversationId, TurnId
from app.models.conversation_create import (
    AttemptDurability, AttemptState, CreateConversationCommand,
)
from app.models.conversation_initial import InitialTurnCommand
from app.services.conversation_store import ConversationStore, StoragePhase


CID = ConversationId("a" * 32)
TID = TurnId("b" * 32)


class _Operation:
    def __init__(self, owner: ConversationStore, kind: str) -> None:
        self.owner = owner
        self.kind = kind
        assert owner.store_id is not None
        if kind == "initial":
            owner.create_conversation(CreateConversationCommand(
                owner.store_id, CID, "character", 100)).future.result(10)
            self.command = InitialTurnCommand(
                owner.store_id, CID, "character", TID, 101,
                "synthetic user", 14, "recent-pairs-v1", "c" * 64)
            self.identity = TID
            self.attempts = owner._initial_attempts
            self.index = owner._initial_by_logical
            self.submit = owner.write_initial_turn
            self.collect = owner.collect_initial_result
            self.status = owner.initial_attempt_status
            self.pending = owner.pending_initial_results
        else:
            self.command = CreateConversationCommand(owner.store_id, CID, "character", 100)
            self.identity = CID
            self.attempts = owner._create_attempts
            self.index = owner._create_by_logical
            self.submit = owner.create_conversation
            self.collect = owner.collect_create_result
            self.status = owner.create_attempt_status
            self.pending = owner.pending_create_results

    def receipt(self, result):
        return result.receipt if self.kind == "initial" else result

    def collector(self, attempt_id: str):
        # Confirmed new initial results have two independent handoffs. Exercise
        # the final history handoff; replay results retire at receipt collection.
        if self.kind == "initial" and self.attempts[attempt_id].result.history_input is not None:
            self.collect(attempt_id)
            return lambda: self.owner.collect_initial_history_input(attempt_id)
        return lambda: self.collect(attempt_id)

    def barrier(self) -> None:
        # FIFO read proves the preceding write's delivery frame has returned,
        # without acknowledging or retiring its public Future result.
        self.owner.read_context_history(CID, before_turn_seq=1).result(10)


@pytest.fixture(params=["create", "initial"])
def operation(tmp_path: Path, request):
    owner = ConversationStore(app_root=tmp_path / "PuellaPartner")
    assert owner.start().result(10).ready
    op = _Operation(owner, request.param)
    try:
        yield op
    finally:
        # Finish the physical worker even on a RED assertion. Any registry
        # clearing here is teardown of this test's synthetic store only.
        try:
            owner.close()
        except RuntimeError:
            with owner._lock:
                owner._create_attempts.clear()
                owner._create_by_logical.clear()
                owner._initial_attempts.clear()
                owner._initial_by_logical.clear()
            owner.close()


def _single_hash_failure(op: _Operation, monkeypatch: pytest.MonkeyPatch,
                         fail_on: int = 1) -> None:
    original_hash = type(op.identity).__hash__
    remaining = fail_on

    def fail_once(identity):
        nonlocal remaining
        if identity == op.identity:
            remaining -= 1
            if remaining == 0:
                raise MemoryError("single-shot logical identity allocation failure")
        return original_hash(identity)

    monkeypatch.setattr(type(op.identity), "__hash__", fail_once)


def _durable_rows(op: _Operation):
    database = op.owner._app_root / "conversations" / "conversations.sqlite3"
    with sqlite3.connect(database) as connection:
        return (connection.execute("SELECT * FROM conversations").fetchall(),
                connection.execute("SELECT * FROM turns").fetchall())


@pytest.mark.parametrize("delivery", ["normal", "cancelled", "failed", "replay"])
@pytest.mark.parametrize("fail_on", [1, 2], ids=["lookup", "delete"])
def test_collection_failure_keeps_exact_owner_and_allows_retry_and_resubmission(
        operation: _Operation, monkeypatch: pytest.MonkeyPatch,
        delivery: str, fail_on: int) -> None:
    op = operation
    entered, release = Event(), Event()

    def hook(event: str) -> None:
        if event == f"{op.kind}_delivery_pending":
            entered.set()
            assert release.wait(10)

    if delivery == "replay":
        first = op.submit(op.command)
        op.barrier()
        op.collector(first.attempt_id)()
    monkeypatch.setattr(op.owner, "_hook", hook)
    submitted = op.submit(op.command)
    assert entered.wait(10)
    # This read is accepted while delivery is blocked, so the failure/retry
    # also exercises retirement with a queued successor.
    successor = op.owner.read_context_history(CID, before_turn_seq=1)
    if delivery == "cancelled":
        assert submitted.future.cancel()
    elif delivery == "failed":
        def fail_delivery(result):
            raise MemoryError("synthetic Future publication failure")
        monkeypatch.setattr(submitted.future, "set_result", fail_delivery)
    release.set()
    successor.result(10)
    if delivery in ("normal", "replay"):
        assert submitted.future.done() and not submitted.future.cancelled()
        assert op.status(submitted.attempt_id) == (AttemptState.DELIVERY_SETTLED, None)
    else:
        assert op.status(submitted.attempt_id)[1].value == "RESULT_DELIVERY_FAILED"

    before = _durable_rows(op)
    collect = op.collector(submitted.attempt_id)
    owned = op.attempts[submitted.attempt_id]
    original = owned.result if op.kind == "initial" else owned.receipt
    _single_hash_failure(op, monkeypatch, fail_on)
    with pytest.raises(MemoryError, match="single-shot logical identity"):
        collect()
    assert op.attempts[submitted.attempt_id] is owned
    assert op.status(submitted.attempt_id)[0] is AttemptState.DELIVERY_SETTLED
    assert submitted.attempt_id in op.pending()
    assert op.index[op.command.logical_identity] == submitted.attempt_id
    assert (owned.result if op.kind == "initial" else owned.receipt) is original
    if op.kind == "initial":
        assert not owned.history_handed_off  # the final history call failed before return
    duplicate = op.receipt(op.submit(op.command).future.result(10))
    assert duplicate.reason.value == "DUPLICATE_UNRESOLVED"

    collect()
    assert owned.state is AttemptState.RETIRED
    assert op.status(submitted.attempt_id) is None
    assert submitted.attempt_id not in op.pending()
    assert op.attempts == {} and op.index == {}
    replay = op.receipt(op.submit(op.command).future.result(10))
    assert replay.reason.value == "EXACT_REPLAY"
    assert replay.attempt_durability is AttemptDurability.NOT_COMMITTED
    assert op.receipt(original).attempt_durability is (
        AttemptDurability.NOT_COMMITTED if delivery == "replay" else AttemptDurability.COMMITTED)
    assert _durable_rows(op) == before
    op.owner.close()
    assert op.owner.phase is StoragePhase.CLOSED


def test_close_waits_for_collection_retry_after_retirement_failure(
        operation: _Operation, monkeypatch: pytest.MonkeyPatch) -> None:
    op = operation
    submitted = op.submit(op.command)
    op.barrier()
    collect = op.collector(submitted.attempt_id)
    _single_hash_failure(op, monkeypatch)
    with pytest.raises(MemoryError, match="single-shot logical identity"):
        collect()
    with pytest.raises(RuntimeError, match="result delivery pending"):
        op.owner.close()
    assert op.owner.phase is StoragePhase.CLOSING
    assert op.owner._physical_closed
    assert op.status(submitted.attempt_id)[0] is AttemptState.DELIVERY_SETTLED
    collect()
    op.owner.close()
    assert op.owner.phase is StoragePhase.CLOSED
    assert op.attempts == {} and op.index == {}


def test_future_acknowledgement_failure_can_retry_same_published_result(
        operation: _Operation, monkeypatch: pytest.MonkeyPatch) -> None:
    op = operation
    if op.kind == "initial":
        first = op.submit(op.command)
        op.barrier()
        op.collector(first.attempt_id)()
    submitted = op.submit(op.command)
    op.barrier()
    owned = op.attempts[submitted.attempt_id]
    original = owned.result if op.kind == "initial" else owned.receipt
    _single_hash_failure(op, monkeypatch, fail_on=2)
    with pytest.raises(MemoryError, match="single-shot logical identity"):
        submitted.future.result(10)
    assert submitted.future.done()
    assert op.attempts[submitted.attempt_id] is owned
    assert op.index[op.command.logical_identity] == submitted.attempt_id
    if op.kind == "initial":
        assert not owned.receipt_handed_off
    else:
        assert not owned.handed_off
    assert submitted.future.result(10) is original
    assert owned.state is AttemptState.RETIRED
    # Re-reading a handed-off Future must not perform a second cleanup.
    assert submitted.future.result(10) is original
    assert op.attempts == {} and op.index == {}
    op.owner.close()
    assert op.owner.phase is StoragePhase.CLOSED


def test_worker_retirement_failure_preserves_owner_and_drains_cancelled_successor(
        operation: _Operation, monkeypatch: pytest.MonkeyPatch) -> None:
    op = operation
    if op.kind == "initial":
        first = op.submit(op.command)
        op.barrier()
        op.collector(first.attempt_id)()
    before = _durable_rows(op)
    entered, release = Event(), Event()

    def hook(event: str) -> None:
        if event == f"{op.kind}_delivery_pending":
            entered.set()
            assert release.wait(10)

    monkeypatch.setattr(op.owner, "_hook", hook)
    submitted = op.submit(op.command)
    assert entered.wait(10)
    try:
        successor_command = (replace(op.command, turn_id=TurnId("d" * 32))
                             if op.kind == "initial" else
                             replace(op.command, conversation_id=ConversationId("d" * 32)))
        successor = op.submit(successor_command)
        assert successor.future.cancel()
        delivered = []
        # Acknowledge during publication; retirement is then attempted by the
        # worker after delivery returns, with a cancelled write queued behind it.
        submitted.future.add_done_callback(lambda future: delivered.append(future.result()))
        _single_hash_failure(op, monkeypatch, fail_on=2)
    finally:
        release.set()
    with pytest.raises(RuntimeError, match="result delivery pending"):
        op.owner.close()
    assert op.owner._physical_closed
    assert len(delivered) == 1
    assert op.status(submitted.attempt_id) == (AttemptState.DELIVERY_SETTLED, None)
    assert op.index[op.command.logical_identity] == submitted.attempt_id
    assert op.collect(submitted.attempt_id) is delivered[0]
    unexecuted = op.receipt(op.collect(successor.attempt_id))
    assert unexecuted.reason.value == "RECOVERY_REQUIRED"
    assert unexecuted.attempt_durability is AttemptDurability.NOT_COMMITTED
    after = _durable_rows(op)
    if op.kind == "initial":
        assert after == before
    else:
        assert len(after[0]) == 1 and after[1] == []
    assert op.attempts == {} and op.index == {}
    op.owner.close()
    assert op.owner.phase is StoragePhase.CLOSED


def test_final_owner_removal_uses_registered_id_without_caller_hash(
        operation: _Operation) -> None:
    op = operation
    submitted = op.submit(op.command)
    op.barrier()

    class CallerAttemptId(str):
        def __hash__(self):
            if not op.index:
                raise MemoryError("caller hash after logical retirement")
            return super().__hash__()

    # Public lookup may receive a string subclass. The final owner removal
    # must use the exact pre-registered ID, with no fallible caller hash after
    # the logical index has been removed.
    caller_id = CallerAttemptId(submitted.attempt_id)
    if op.kind == "initial":
        result = op.collect(submitted.attempt_id)
        assert op.owner.collect_initial_history_input(caller_id) is result.history_input
    else:
        assert op.collect(caller_id).attempt_durability is AttemptDurability.COMMITTED
    assert op.attempts == {} and op.index == {}
    op.owner.close()
    assert op.owner.phase is StoragePhase.CLOSED


@pytest.mark.parametrize("registration", ["missing", "wrong-owner"])
def test_mismatched_logical_index_cannot_retire_or_close_as_success(
        operation: _Operation, registration: str) -> None:
    op = operation
    submitted = op.submit(op.command)
    op.barrier()
    collect = op.collector(submitted.attempt_id)
    if registration == "missing":
        del op.index[op.command.logical_identity]
    else:
        op.index[op.command.logical_identity] = "different-attempt"
    with pytest.raises(RuntimeError, match="logical identity ownership mismatch"):
        collect()
    assert op.status(submitted.attempt_id)[0] is AttemptState.DELIVERY_SETTLED
    with pytest.raises(RuntimeError, match="result delivery pending"):
        op.owner.close()
    assert op.owner.phase is StoragePhase.CLOSING
    op.index[op.command.logical_identity] = submitted.attempt_id
    collect()
    op.owner.close()
    assert op.owner.phase is StoragePhase.CLOSED


def test_close_rejects_orphan_logical_registration(operation: _Operation) -> None:
    op = operation
    # Defensively reject the historical N2 shape even if it was introduced
    # outside the corrected retirement path.
    op.index[op.command.logical_identity] = "missing-attempt"
    try:
        with pytest.raises(RuntimeError, match="logical identity retirement pending"):
            op.owner.close()
        assert op.owner.phase is StoragePhase.CLOSING
    finally:
        del op.index[op.command.logical_identity]
        op.owner.close()
