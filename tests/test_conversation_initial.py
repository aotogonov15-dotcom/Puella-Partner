"""C1C-I initial Turn persistence in isolated synthetic stores."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, fields, replace
import gc
from pathlib import Path
import sqlite3
from threading import Event, Thread, get_ident
from time import monotonic
import weakref

import pytest

from app.models.conversation import ConversationId, PersistedTurn, TurnId
from app.models.conversation_create import AttemptDurability as Durability, AttemptState, WriteStage
from app.models.conversation_initial import (
    InitialEvidence as Evidence, InitialInterpretation as Interpretation,
    InitialReason as Reason, InitialTurnCommand, ParentObservation, TurnObservation,
)
from app.services import conversation_schema as schema
from app.services import conversation_store as storage
from app.services.conversation_store import Admission, ConversationStore, StoragePhase


CID = ConversationId("a" * 32)
CID2 = ConversationId("b" * 32)
TID = TurnId("c" * 32)
PERSONA = "d" * 64
MAX = 2**63 - 1


def root(tmp_path: Path) -> Path:
    return tmp_path / "PuellaPartner"


def db(app: Path) -> Path:
    return app / "conversations" / "conversations.sqlite3"


def start(app: Path, **kwargs) -> ConversationStore:
    owner = ConversationStore(app_root=app, **kwargs)
    assert owner.start().result(10).ready
    return owner


def create(owner: ConversationStore, cid: ConversationId = CID) -> None:
    from app.models.conversation_create import CreateConversationCommand
    assert owner.store_id is not None
    value = CreateConversationCommand(owner.store_id, cid, "character", 100)
    assert owner.create_conversation(value).future.result(10).attempt_durability is Durability.COMMITTED


def command(owner: ConversationStore, *, cid: ConversationId = CID,
            tid: TurnId = TID, text: str = " こんにちは ", accepted: int = 101) -> InitialTurnCommand:
    assert owner.store_id is not None
    return InitialTurnCommand(owner.store_id, cid, "character", tid, accepted, text,
                              len(text.encode("utf-8")), "recent-pairs-v1", PERSONA)


def submit(owner: ConversationStore, value: InitialTurnCommand, *, history: bool = True):
    submitted = owner.write_initial_turn(value)
    result = submitted.future.result(10)
    if history and result.history_input is not None:
        assert owner.collect_initial_history_input(submitted.attempt_id) is result.history_input
    return result


def rows(app: Path):
    with sqlite3.connect(db(app)) as connection:
        parent = connection.execute(f"SELECT {schema._CONVERSATION_COLUMNS} FROM conversations WHERE conversation_id=?",
                                    (CID.value,)).fetchone()
        turns = connection.execute("SELECT * FROM turns ORDER BY turn_seq").fetchall()
    return parent, turns


def test_command_domain_and_invalid_result_does_not_mutate(tmp_path: Path) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    value = command(owner)
    value.validate()
    before = rows(app)
    variants = (
        replace(value, conversation_id="a" * 32), replace(value, turn_id="c" * 32),
        replace(value, character_id=""), replace(value, accepted_at_us=True),
        replace(value, accepted_at_us=-1), replace(value, accepted_at_us=MAX + 1),
        replace(value, user_text=""), replace(value, user_utf8_bytes=1),
        replace(value, user_text="x" * 16_385, user_utf8_bytes=16_385),
        replace(value, persona_sha256="A" * 64), replace(value, context_policy_version="other"),
    )
    for invalid in variants:
        result = submit(owner, invalid)
        assert result.receipt.reason is Reason.INVALID_COMMAND
        assert result.receipt.stage is WriteStage.ADMISSION
        assert rows(app) == before
    owner.close()


def test_new_initial_row_revision_clock_and_history_handoff(tmp_path: Path) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    value = command(owner)
    before, _ = rows(app)
    submitted = owner.write_initial_turn(value)
    result = submitted.future.result(10)
    receipt = result.receipt
    assert (receipt.attempt_durability, receipt.initial_evidence, receipt.interpretation,
            receipt.reason, receipt.stage) == (Durability.COMMITTED, Evidence.CONFIRMED,
                                             Interpretation.NEW_COMMIT, Reason.NEW_COMMIT,
                                             WriteStage.COMMIT_CONFIRMED)
    assert (receipt.confirmed_turn_seq, receipt.history_upper_seq) == (1, 0)
    assert result.observation.parent is ParentObservation.LIVE
    assert result.observation.turn is TurnObservation.PENDING
    assert result.history_input is not None
    assert (result.history_input.snapshot_revision, result.history_input.prior_turns) == (2, ())
    after, turns = rows(app)
    assert turns == [(TID.value, CID.value, 1, "PENDING", value.user_text,
                      value.user_utf8_bytes, None, None, 101, None, None, None,
                      "recent-pairs-v1", PERSONA, None)]
    assert after[:5] == before[:5]
    assert after[5] >= before[5] and after[5] != value.accepted_at_us
    assert (after[6], after[7], after[8]) == (2, 1, 2)
    assert owner.initial_attempt_status(submitted.attempt_id)[0] is AttemptState.DELIVERY_SETTLED
    with pytest.raises(RuntimeError, match="delivery pending"):
        owner.close()
    assert owner.collect_initial_history_input(submitted.attempt_id) is result.history_input
    assert owner.initial_attempt_status(submitted.attempt_id) is None
    owner.close()


def test_replay_conflict_and_store_wide_turn_identity(tmp_path: Path) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    create(owner, CID2)
    value = command(owner)
    submit(owner, value)
    baseline = rows(app)
    replay = submit(owner, value)
    assert (replay.receipt.attempt_durability, replay.receipt.initial_evidence,
            replay.receipt.interpretation, replay.receipt.confirmed_turn_seq,
            replay.history_input) == (Durability.NOT_COMMITTED, Evidence.CONFIRMED,
                                      Interpretation.EXACT_PRIOR_COMMIT, 1, None)
    for other in (replace(value, conversation_id=CID2), replace(value, accepted_at_us=102),
                  replace(value, user_text="other", user_utf8_bytes=5),
                  replace(value, persona_sha256="e" * 64)):
        conflict = submit(owner, other)
        assert conflict.receipt.reason is Reason.INITIAL_PAYLOAD_CONFLICT
        assert conflict.receipt.initial_evidence is Evidence.IDENTITY_CONFLICT
        assert rows(app) == baseline
    owner.close()


def test_corrupt_existing_turn_is_recovery_not_replay(tmp_path: Path) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    value = command(owner)
    submit(owner, value)
    with sqlite3.connect(db(app)) as connection:
        connection.execute("DROP TRIGGER trg_turn_identity")
        connection.execute("UPDATE turns SET user_utf8_bytes=1 WHERE turn_id=?", (TID.value,))
        connection.execute(schema.DDL["trg_turn_identity"])
    result = submit(owner, value)
    assert result.receipt.initial_evidence is Evidence.UNDETERMINED
    assert result.receipt.reason is Reason.RECOVERY_REQUIRED
    assert owner.phase is StoragePhase.FAILED
    owner.close()


def test_parent_absent_and_character_owner_mismatch(tmp_path: Path) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    absent = submit(owner, command(owner, cid=CID2))
    assert absent.receipt.reason is Reason.PARENT_ABSENT
    wrong = submit(owner, replace(command(owner), character_id="other"))
    assert wrong.receipt.reason is Reason.OWNER_MISMATCH
    assert rows(app)[1] == []
    owner.close()


@pytest.mark.parametrize("status,reason,assistant", [
    ("SUCCEEDED", None, "answer"), ("FAILED", "provider_error", None),
    ("CANCELLED", "user_cancelled", None), ("INTERRUPTED", "unclean_exit", None),
    ("REJECTED", "preparation_failed", None),
])
def test_replay_after_terminalization_preserves_state(tmp_path: Path, status: str,
                                                       reason: str | None, assistant: str | None) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    value = command(owner)
    submit(owner, value)
    with sqlite3.connect(db(app)) as connection:
        connection.execute(
            "UPDATE turns SET status=?, assistant_text=?, assistant_utf8_bytes=?, "
            "terminal_at_us=200, terminal_op_id=?, reason_code=?, context_sha256=? WHERE turn_id=?",
            (status, assistant, len(assistant.encode()) if assistant else None,
             "e" * 32, reason, "f" * 64, TID.value),
        )
        connection.execute("UPDATE conversations SET revision=3, updated_at_us=9999999999999999 WHERE conversation_id=?",
                           (CID.value,))
    before = rows(app)
    replay = submit(owner, value)
    assert replay.receipt.interpretation is Interpretation.EXACT_PRIOR_COMMIT
    assert replay.observation.turn is TurnObservation(status)
    assert replay.history_input is None
    assert rows(app) == before
    owner.close()


def test_seq_boundary_revision_and_deleted_parent(tmp_path: Path) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    with sqlite3.connect(db(app)) as connection:
        connection.execute("UPDATE conversations SET next_turn_seq=?, revision=7 WHERE conversation_id=?",
                           (MAX - 1, CID.value))
    value = command(owner)
    first = submit(owner, value)
    assert first.receipt.confirmed_turn_seq == MAX - 1
    assert first.history_input.snapshot_revision == 8
    assert rows(app)[0][8] == MAX
    assert submit(owner, value).receipt.interpretation is Interpretation.EXACT_PRIOR_COMMIT
    exhausted = submit(owner, command(owner, tid=TurnId("e" * 32)))
    assert exhausted.receipt.reason is Reason.SEQ_EXHAUSTED
    with sqlite3.connect(db(app)) as connection:
        connection.execute("DELETE FROM turns")
        connection.execute("UPDATE conversations SET state='DELETED', title=NULL, "
                           "deleted_at_us=300, delete_op_id=?, revision=9 WHERE conversation_id=?",
                           ("f" * 32, CID.value))
    deleted = submit(owner, value)
    assert (deleted.receipt.attempt_durability, deleted.receipt.initial_evidence,
            deleted.receipt.interpretation, deleted.receipt.reason,
            deleted.observation.parent, deleted.observation.turn) == (
                Durability.NOT_COMMITTED, Evidence.UNDETERMINED, Interpretation.REJECTED,
                Reason.PARENT_DELETED, ParentObservation.DELETED, TurnObservation.ABSENT)
    owner.close()


def test_revision_overflow_and_mutation_clock_fail_closed(tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    value = command(owner)
    with sqlite3.connect(db(app)) as connection:
        connection.execute("UPDATE conversations SET revision=? WHERE conversation_id=?", (MAX, CID.value))
    before = rows(app)
    assert submit(owner, value).receipt.reason is Reason.REVISION_EXHAUSTED
    assert rows(app) == before
    with sqlite3.connect(db(app)) as connection:
        connection.execute("UPDATE conversations SET revision=1 WHERE conversation_id=?", (CID.value,))
    before = rows(app)
    monkeypatch.setattr(storage, "time_ns", lambda: (MAX + 1) * 1000)
    assert submit(owner, value).receipt.reason is Reason.MUTATION_CLOCK_INVALID
    assert rows(app) == before
    owner.close()


def test_history_validation_failure_rolls_back_full_initial(tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    before = rows(app)
    def broken(*args):
        raise RuntimeError("synthetic history acquisition failure")
    monkeypatch.setattr(storage, "_history_rows", broken)
    result = submit(owner, command(owner))
    assert result.receipt.attempt_durability is Durability.NOT_COMMITTED
    assert result.receipt.reason is Reason.SQLITE_PROVEN_NONCOMMIT
    assert rows(app) == before
    owner.close()


@pytest.mark.parametrize("fault,expected,stage", [
    ("begin", Durability.NOT_COMMITTED, WriteStage.PRECHECK),
    ("insert", Durability.NOT_COMMITTED, WriteStage.TRANSACTION_ACTIVE),
    ("commit_before", Durability.NOT_COMMITTED, WriteStage.COMMIT_ATTEMPTED),
    ("commit_after", Durability.UNKNOWN, WriteStage.COMMIT_ATTEMPTED),
    ("rollback", Durability.UNKNOWN, WriteStage.TRANSACTION_ACTIVE),
])
def test_initial_fault_classification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                      fault: str, expected: Durability, stage: WriteStage) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    active = False
    fired = False
    rollback_failed = False
    class Fault(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            nonlocal fired
            if active and not fired and (
                (fault == "begin" and sql == "BEGIN IMMEDIATE")
                or (fault in ("insert", "rollback") and sql.startswith("INSERT INTO turns"))
            ):
                fired = True
                raise sqlite3.OperationalError("synthetic write failure")
            return super().execute(sql, *args, **kwargs)

        def commit(self):
            nonlocal fired
            if active and not fired and fault in ("commit_before", "commit_after"):
                fired = True
                if fault == "commit_after":
                    super().commit()
                raise sqlite3.OperationalError("synthetic commit failure")
            return super().commit()

        def rollback(self):
            nonlocal rollback_failed
            if active and fault == "rollback" and fired and self.in_transaction and not rollback_failed:
                rollback_failed = True
                raise sqlite3.OperationalError("synthetic rollback failure")
            return super().rollback()

    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=Fault, **kwargs))
    owner = start(app)
    create(owner)
    active = True
    result = submit(owner, command(owner))
    assert result.receipt.attempt_durability is expected
    assert result.receipt.stage is stage
    assert result.receipt.reason is (Reason.COMMIT_UNKNOWN if fault == "commit_after" else
                                     Reason.PHYSICAL_SETTLEMENT_FAILED if fault == "rollback" else
                                     Reason.SQLITE_PROVEN_NONCOMMIT)
    assert (rows(app)[1] != []) == (fault == "commit_after")
    owner.close()


def test_history_same_transaction_latest_twelve_and_snapshot_revision(tmp_path: Path) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    with sqlite3.connect(db(app)) as connection:
        for seq in range(1, 17):
            status = "FAILED" if seq == 7 else "SUCCEEDED"
            assistant = None if status == "FAILED" else f"answer-{seq}"
            connection.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (f"{seq:032x}", CID.value, seq, status, f"user-{seq}",
                                len(f"user-{seq}".encode()), assistant,
                                len(assistant.encode()) if assistant else None, 101, 200,
                                f"{seq + 100:032x}", "provider_error" if status == "FAILED" else None,
                                "recent-pairs-v1", PERSONA, None))
        connection.execute("UPDATE conversations SET next_turn_seq=20, revision=20 WHERE conversation_id=?",
                           (CID.value,))
    value = command(owner)
    result = submit(owner, value)
    assert result.receipt.confirmed_turn_seq == 20
    assert result.history_input.snapshot_revision == 21
    assert result.history_input.history_upper_seq == 19
    assert [turn.turn.turn_seq for turn in result.history_input.prior_turns] == list(range(4, 7)) + list(range(8, 17))
    with sqlite3.connect(db(app)) as connection:
        connection.execute("UPDATE conversations SET revision=22 WHERE conversation_id=?", (CID.value,))
    assert result.history_input.snapshot_revision == 21
    assert submit(owner, value).history_input is None
    owner.close()


def test_duplicate_unresolved_cancelled_future_and_close(tmp_path: Path) -> None:
    app = root(tmp_path)
    entered, release = Event(), Event()
    def hook(event: str) -> None:
        if event == "before_initial_commit":
            entered.set()
            assert release.wait(10)
    owner = start(app, _test_hook=hook)
    create(owner)
    value = command(owner)
    first = owner.write_initial_turn(value)
    assert entered.wait(10)
    assert first.future.cancel()
    duplicate = submit(owner, value)
    assert duplicate.receipt.reason is Reason.DUPLICATE_UNRESOLVED
    release.set()
    # The owner retains the original even though the public Future is gone.
    deadline = monotonic() + 10
    while first.attempt_id not in owner.pending_initial_results() and monotonic() < deadline:
        Event().wait(0.01)
    assert first.attempt_id in owner.pending_initial_results()
    result = owner.collect_initial_result(first.attempt_id)
    assert result.receipt.attempt_durability is Durability.COMMITTED
    assert owner.collect_initial_history_input(first.attempt_id) is result.history_input
    owner.close()


def test_close_during_initial_transaction_drains_but_waits_for_history(tmp_path: Path) -> None:
    app = root(tmp_path)
    entered, release, closing = Event(), Event(), Event()
    def hook(event: str) -> None:
        if event == "before_initial_commit":
            entered.set()
            assert release.wait(10)
        elif event == "closing_admitted":
            closing.set()
    owner = start(app, _test_hook=hook)
    create(owner)
    value = command(owner)
    submitted = owner.write_initial_turn(value)
    assert entered.wait(10)
    errors: list[BaseException] = []
    def close() -> None:
        try:
            owner.close()
        except BaseException as exc:
            errors.append(exc)
    closer = Thread(target=close)
    closer.start()
    assert closing.wait(10)
    assert submit(owner, value).receipt.reason is Reason.ADMISSION_CLOSED
    release.set()
    result = submitted.future.result(10)
    closer.join(10)
    assert not closer.is_alive()
    assert result.receipt.attempt_durability is Durability.COMMITTED
    assert len(errors) == 1 and isinstance(errors[0], RuntimeError)
    assert owner.collect_initial_history_input(submitted.attempt_id) is result.history_input
    owner.close()


def test_delivery_failure_keeps_original_result(tmp_path: Path) -> None:
    app = root(tmp_path)
    def hook(event: str) -> None:
        if event == "initial_delivery_pending":
            raise RuntimeError("synthetic callback failure")
    owner = start(app, _test_hook=hook)
    create(owner)
    submitted = owner.write_initial_turn(command(owner))
    deadline = monotonic() + 10
    while submitted.attempt_id not in owner.pending_initial_results() and monotonic() < deadline:
        Event().wait(0.01)
    assert owner.initial_attempt_status(submitted.attempt_id)[1] is Reason.RESULT_DELIVERY_FAILED
    recovered = owner.collect_initial_result(submitted.attempt_id)
    assert recovered.receipt.attempt_durability is Durability.COMMITTED
    assert owner.collect_initial_history_input(submitted.attempt_id) is recovered.history_input
    owner.close()


@pytest.mark.parametrize("fault_index", [0, 1, 2], ids=["head-B", "middle-C", "tail-D"])
def test_incident_drain_result_allocation_fault_cannot_orphan_accepted_jobs(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault_index: int) -> None:
    """N1: A incidents at precommit while B/C/D are accepted, then drain."""
    app = root(tmp_path)
    entered, release = Event(), Event()
    draining = False
    fault_once = True
    late_allocations = []
    tids = [TurnId(digit * 32) for digit in ("e", "f", "0")]
    real_result = storage._initial_result

    def allocate_result(*args, **kwargs):
        nonlocal fault_once
        if (draining and args[0].turn_id == tids[fault_index]
                and args[6] is Reason.RECOVERY_REQUIRED and args[7] is WriteStage.ADMISSION):
            late_allocations.append(args[2])
            if fault_once:
                fault_once = False
                raise MemoryError("single-shot unexecuted completion allocation failure")
        return real_result(*args, **kwargs)

    def hook(event: str) -> None:
        nonlocal draining
        if event == "before_initial_commit":
            entered.set()
            assert release.wait(10)
            draining = True
            raise schema.StoreVerificationError("synthetic precommit incident")

    monkeypatch.setattr(storage, "_initial_result", allocate_result)
    owner = start(app, _test_hook=hook)
    create(owner)
    baseline = rows(app)
    first = owner.write_initial_turn(command(owner))
    assert entered.wait(10)
    queued = [owner.write_initial_turn(command(owner, tid=tid)) for tid in tids]
    try:
        assert all(owner.initial_attempt_status(job.attempt_id)[0] is AttemptState.QUEUED
                   for job in queued)
    finally:
        release.set()
    assert owner._thread.wait(10_000)
    assert all(job.future.done() for job in [first, *queued])
    assert owner._thread._active_job is None
    assert owner._thread.commands.empty()
    assert owner._physical_closed
    assert set(owner.pending_initial_results()) == {job.attempt_id for job in [first, *queued]}
    # The armed single-shot fault reproduces the old path. The fix eliminates
    # that post-admission allocation altogether, including middle/tail jobs.
    assert late_allocations == [] and fault_once
    with pytest.raises(RuntimeError, match="delivery pending"):
        owner.close()
    for job in [first, *queued]:
        result = owner.collect_initial_result(job.attempt_id)
        assert job.future.result(10) is result
        assert result.receipt.attempt_id == job.attempt_id
        assert result.receipt.attempt_durability is Durability.NOT_COMMITTED
        assert result.receipt.reason is Reason.RECOVERY_REQUIRED
        assert result.history_input is None
        if job is not first:
            assert result.receipt.stage is WriteStage.ADMISSION
            assert result.observation.turn is TurnObservation.NOT_OBSERVED
        assert owner.initial_attempt_status(job.attempt_id) is None
    assert rows(app) == baseline
    assert owner._private_initial_history == {}
    assert owner._unknown_initial_receipts == owner._unknown_initial_commands == {}
    owner.close()
    assert owner.phase is StoragePhase.CLOSED


@pytest.mark.parametrize("faults", [1, 2], ids=["finalizer-retry", "close-retry"])
@pytest.mark.parametrize("boundary", ["dequeued", "result-held", "delivered"])
def test_incident_drain_keeps_dequeued_job_across_completion_and_retry_faults(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, faults: int, boundary: str) -> None:
    app = root(tmp_path)
    entered, release = Event(), Event()
    target = TurnId("e" * 32)
    remaining = faults
    visits = []
    completion_threads = []
    delivered = []
    real_fail = storage._StorageThread._fail_unexecuted

    def fail_completion(thread, owner, job):
        nonlocal remaining
        if isinstance(job, storage._InitialJob) and job.command.turn_id == target:
            assert thread._active_job is job
            visits.append(job.attempt_id)
            completion_threads.append(get_ident())
            if remaining:
                remaining -= 1
                if boundary == "result-held":
                    thread._retain_initial_result(owner, job.attempt_id, job.fallback)
                elif boundary == "delivered":
                    real_fail(thread, owner, job)
                    delivered.append(job.fallback)
                raise MemoryError("single completion transfer fault")
        return real_fail(thread, owner, job)

    def hook(event: str) -> None:
        if event == "before_initial_commit":
            entered.set()
            assert release.wait(10)
            raise schema.StoreVerificationError("synthetic precommit incident")

    monkeypatch.setattr(storage._StorageThread, "_fail_unexecuted", fail_completion)
    owner = start(app, _test_hook=hook)
    create(owner)
    first = owner.write_initial_turn(command(owner))
    assert entered.wait(10)
    queued = [owner.write_initial_turn(command(owner, tid=tid))
              for tid in [target, TurnId("f" * 32)]]
    release.set()
    assert owner._settlement_attempt.wait(10)
    if faults == 2:
        assert isinstance(owner._physical_error, MemoryError)
        assert owner._thread.isRunning() and not owner._physical_closed
        assert owner._thread._active_job.attempt_id == queued[0].attempt_id
        assert not queued[1].future.done()
        with pytest.raises(RuntimeError, match="delivery pending"):
            owner.close()  # re-drives the same job and successor on the owner QThread
    assert owner._thread.wait(10_000)
    assert remaining == 0 and visits == [queued[0].attempt_id] * (faults + 1)
    assert len(set(completion_threads)) == 1 and completion_threads[0] != get_ident()
    assert owner._thread._active_job is None and owner._thread.commands.empty()
    for job in [first, *queued]:
        assert job.future.done()
        result = owner.collect_initial_result(job.attempt_id)
        assert job.future.result(10) is result
        assert result.receipt.attempt_durability is Durability.NOT_COMMITTED
        assert result.receipt.reason is Reason.RECOVERY_REQUIRED
        if job is queued[0] and delivered:
            assert all(value is result for value in delivered)
    owner.close()
    assert owner.phase is StoragePhase.CLOSED


def test_failure_result_reservation_fails_before_initial_admission(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = start(root(tmp_path))
    create(owner)
    real_result = storage._initial_result
    fail_once = True

    def allocate(*args, **kwargs):
        nonlocal fail_once
        if fail_once and args[6] is Reason.RECOVERY_REQUIRED:
            fail_once = False
            raise MemoryError("fallback reservation failed")
        return real_result(*args, **kwargs)

    monkeypatch.setattr(storage, "_initial_result", allocate)
    value = command(owner)
    failed = owner.write_initial_turn(value)
    assert failed.future.done()
    with pytest.raises(MemoryError, match="fallback reservation failed"):
        failed.future.result(10)
    assert owner.initial_attempt_status(failed.attempt_id) is None
    assert owner._private_initial_history == {}
    assert owner._unknown_initial_receipts == owner._unknown_initial_commands == {}
    assert owner._initial_by_logical == {}
    assert submit(owner, value).receipt.attempt_durability is Durability.COMMITTED
    assert owner._unknown_initial_receipts == owner._unknown_initial_commands == {}
    owner.close()


@pytest.mark.parametrize("delivery", ["normal", "cancelled", "failed"])
def test_incident_drain_mixed_accepted_work_preserves_delivery_responsibility(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivery: str) -> None:
    from app.models.conversation_create import CreateConversationCommand, CreateReason

    app = root(tmp_path)
    entered, release = Event(), Event()
    draining = False
    real_receipt = storage._receipt

    def allocate_receipt(*args, **kwargs):
        if draining:
            raise MemoryError("no late create completion allocation available")
        return real_receipt(*args, **kwargs)

    def hook(event: str) -> None:
        nonlocal draining
        if event == "before_initial_commit":
            entered.set()
            assert release.wait(10)
            draining = True
            raise schema.StoreVerificationError("synthetic precommit incident")

    monkeypatch.setattr(storage, "_receipt", allocate_receipt)
    owner = start(app, _test_hook=hook)
    create(owner)
    first = owner.write_initial_turn(command(owner))
    assert entered.wait(10)
    second = owner.write_initial_turn(command(owner, tid=TurnId("e" * 32)))
    created = owner.create_conversation(CreateConversationCommand(owner.store_id, CID2, "character", 100))
    history = owner.read_context_history(CID, before_turn_seq=1)
    last = owner.write_initial_turn(command(owner, tid=TurnId("f" * 32)))
    if delivery == "cancelled":
        assert second.future.cancel()
    elif delivery == "failed":
        def fail_delivery(result):
            raise MemoryError("synthetic Future delivery failure")
        monkeypatch.setattr(second.future, "set_result", fail_delivery)
    release.set()
    assert owner._thread.wait(10_000)
    assert owner._thread._active_job is None and owner._thread.commands.empty()
    assert first.future.done() and last.future.done() and created.future.done() and history.done()
    if delivery == "normal":
        assert second.future.done()
    else:
        assert owner.initial_attempt_status(second.attempt_id) == (
            AttemptState.DELIVERY_SETTLED, Reason.RESULT_DELIVERY_FAILED)
    with pytest.raises(storage.StorageClosedError):
        history.result(10)
    for job in [first, second, last]:
        recovered = owner.collect_initial_result(job.attempt_id)
        assert recovered.receipt.attempt_durability is Durability.NOT_COMMITTED
        assert recovered.history_input is None
    receipt = owner.collect_create_result(created.attempt_id)
    assert receipt.attempt_durability is Durability.NOT_COMMITTED
    assert receipt.reason is CreateReason.RECOVERY_REQUIRED
    assert owner._unknown_receipts == {}
    assert rows(app)[1] == []
    owner.close()


@pytest.mark.parametrize("fault", ["precommit-rollback", "commit-ack"])
def test_initial_execution_failure_completion_needs_no_new_result_allocation(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    app = root(tmp_path)
    real_connect, real_result = sqlite3.connect, storage._initial_result
    active = False
    failures = []
    first_rollback = True

    class FaultConnection(sqlite3.Connection):
        def commit(self):
            super().commit()
            if active and fault == "commit-ack":
                raise sqlite3.OperationalError("synthetic commit ack loss")

        def rollback(self):
            nonlocal first_rollback
            if active and fault == "precommit-rollback" and self.in_transaction and first_rollback:
                first_rollback = False
                raise sqlite3.OperationalError("synthetic rollback failure")
            return super().rollback()

    def hook(event: str) -> None:
        if event == "before_initial_commit" and fault == "precommit-rollback":
            raise RuntimeError("synthetic precommit failure")

    def allocate_result(*args, **kwargs):
        if active and args[3] is Durability.UNKNOWN:
            failures.append(args[6])
            raise MemoryError("failure result allocation unavailable")
        return real_result(*args, **kwargs)

    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=FaultConnection, **kwargs))
    monkeypatch.setattr(storage, "_initial_result", allocate_result)
    owner = start(app, _test_hook=hook)
    create(owner)
    captured = _track_captured_body(app, monkeypatch)
    active = True
    job = owner.write_initial_turn(command(owner))
    assert owner._thread.wait(10_000)
    assert failures  # the inner result builder failed, the reserved fallback did not
    assert job.future.done()
    result = owner.collect_initial_result(job.attempt_id)
    assert job.future.result(10) is result
    assert result.history_input is None
    # A proven second rollback may establish noncommit; lost COMMIT ack remains UNKNOWN.
    expected = Durability.UNKNOWN if fault == "commit-ack" else Durability.NOT_COMMITTED
    assert result.receipt.attempt_durability is expected
    with pytest.raises(FrozenInstanceError):
        result.receipt.reason = Reason.NEW_COMMIT
    assert owner._private_initial_history == {}
    gc.collect()
    assert captured[0]() is None
    if expected is Durability.UNKNOWN:
        assert owner._unknown_initial_receipts[job.attempt_id] is result.receipt
    owner.close()
    assert result.receipt.attempt_durability is expected


@pytest.mark.parametrize("kind", ["initial", "create"])
@pytest.mark.parametrize("delivery_boundary", ["before-publication", "after-publication"])
def test_incident_drain_inspection_completion_retains_owner_until_future_done(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        kind: str, delivery_boundary: str) -> None:
    from app.models.conversation_create import CreateConversationCommand, CreateReason

    app = root(tmp_path)
    real_connect = sqlite3.connect
    active = False

    class LostAck(sqlite3.Connection):
        def commit(self):
            super().commit()
            if active:
                raise sqlite3.OperationalError("synthetic commit ack loss")

    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=LostAck, **kwargs))
    prior = start(app)
    if kind == "initial":
        create(prior)
        value = command(prior)
        active = True
        receipt = submit(prior, value).receipt
    else:
        value = CreateConversationCommand(prior.store_id, CID, "character", 100)
        active = True
        receipt = prior.create_conversation(value).future.result(10)
    assert receipt.attempt_durability is Durability.UNKNOWN
    prior.close()
    active = False
    inspection = ConversationStore(app_root=app)
    if kind == "initial":
        inspection.start_initial_inspection(prior, receipt).result(10)
        assert inspection.phase is StoragePhase.INSPECTION
    else:
        assert inspection.start().result(10).ready
    baseline = rows(app)
    entered, release = Event(), Event()
    draining = False
    fault_once = True
    delivery_threads = []

    def fail_inspection(*args, **kwargs):
        nonlocal draining
        entered.set()
        assert release.wait(10)
        draining = True
        raise schema.StoreVerificationError("synthetic inspection incident")

    def reconcile():
        if kind == "initial":
            return inspection.reconcile_unknown_initial(value, prior, receipt)
        return inspection.reconcile_unknown_create(value, prior, receipt)

    builder_name = "_initial_result" if kind == "initial" else "_receipt"
    real_builder = getattr(storage, builder_name)

    def allocate(*args, **kwargs):
        if draining:
            raise MemoryError("late inspection completion allocation unavailable")
        return real_builder(*args, **kwargs)

    monkeypatch.setattr(storage, "_inspect_initial" if kind == "initial" else "_inspect_create",
                        fail_inspection)
    monkeypatch.setattr(storage, builder_name, allocate)
    first = reconcile()
    assert entered.wait(10)
    second, third = reconcile(), reconcile()
    real_delivery = second.set_result

    def deliver(result):
        nonlocal fault_once
        delivery_threads.append(get_ident())
        if fault_once:
            fault_once = False
            if delivery_boundary == "after-publication":
                real_delivery(result)
            raise MemoryError("single-shot inspection delivery failure")
        return real_delivery(result)

    monkeypatch.setattr(second, "set_result", deliver)
    release.set()
    assert inspection._thread.wait(10_000)
    assert first.done() and second.done() and third.done()
    assert len(delivery_threads) == (2 if delivery_boundary == "before-publication" else 1)
    assert len(set(delivery_threads)) == 1 and delivery_threads[0] != get_ident()
    for future in (first, second, third):
        result = future.result(10)
        observed = result.receipt if kind == "initial" else result
        assert observed.attempt_durability is Durability.UNKNOWN
        assert observed.reason is (Reason.RECOVERY_REQUIRED if kind == "initial"
                                   else CreateReason.RECOVERY_REQUIRED)
        if kind == "initial":
            assert result.history_input is None
    assert inspection._thread._active_job is None and inspection._thread.commands.empty()
    assert rows(app) == baseline
    inspection.close()


def test_initial_result_allocation_failure_rolls_back_before_commit(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    before = rows(app)
    real_result = storage._initial_result
    fault_active = True
    def fail_committed_result(*args, **kwargs):
        if fault_active and args[3] is Durability.COMMITTED:
            raise MemoryError("synthetic result allocation failure")
        return real_result(*args, **kwargs)
    monkeypatch.setattr(storage, "_initial_result", fail_committed_result)
    value = command(owner)
    failed = submit(owner, value)
    assert failed.receipt.attempt_durability is Durability.NOT_COMMITTED
    assert failed.receipt.reason is Reason.SQLITE_PROVEN_NONCOMMIT
    assert rows(app) == before
    assert owner.phase is StoragePhase.READY
    fault_active = False
    committed = submit(owner, value)
    assert committed.receipt.attempt_durability is Durability.COMMITTED
    assert committed.history_input.snapshot_revision == before[0][6] + 1
    owner.close()


def test_postcommit_allocation_fault_and_delivery_failure_keep_prepared_result(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    real_result = storage._initial_result
    active = False
    committed = False
    class CommitTracker(sqlite3.Connection):
        def commit(self):
            nonlocal committed
            super().commit()
            if active:
                committed = True
    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=CommitTracker, **kwargs))
    def fail_late_allocation(*args, **kwargs):
        if committed and args[3] is Durability.COMMITTED:
            raise MemoryError("persistent postcommit allocation fault")
        return real_result(*args, **kwargs)
    monkeypatch.setattr(storage, "_initial_result", fail_late_allocation)
    def hook(event: str) -> None:
        if event == "initial_delivery_pending":
            raise MemoryError("synthetic delivery failure")
    owner = start(app, _test_hook=hook)
    create(owner)
    active = True
    submitted = owner.write_initial_turn(command(owner))
    deadline = monotonic() + 10
    while (owner.initial_attempt_status(submitted.attempt_id) is None
           or owner.initial_attempt_status(submitted.attempt_id)[1] is None) and monotonic() < deadline:
        Event().wait(0.01)
    assert committed
    assert owner.initial_attempt_status(submitted.attempt_id)[1] is Reason.RESULT_DELIVERY_FAILED
    result = owner.collect_initial_result(submitted.attempt_id)
    assert result.receipt.attempt_durability is Durability.COMMITTED
    assert result.receipt.stage is WriteStage.COMMIT_CONFIRMED
    assert result.history_input.snapshot_revision == 2
    assert rows(app)[1][0][3] == "PENDING"
    assert owner.collect_initial_history_input(submitted.attempt_id) is result.history_input
    owner.close()


def test_history_body_released_after_handoff_while_worker_idle(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    with sqlite3.connect(db(app)) as connection:
        connection.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           ("1" * 32, CID.value, 1, "SUCCEEDED", "prior user", 10,
                            "prior answer", 12, 101, 200, "2" * 32, None,
                            "recent-pairs-v1", PERSONA, None))
        connection.execute("UPDATE conversations SET next_turn_seq=2, revision=2 WHERE conversation_id=?",
                           (CID.value,))
    real_history = storage._history_rows
    tracked_ref = None
    class TrackedTurn(PersistedTurn):
        pass
    def tracked_history(*args):
        nonlocal tracked_ref
        original = real_history(*args)
        tracked = TrackedTurn(original[0].turn, original[0].user_text,
                              original[0].assistant_text)
        tracked_ref = weakref.ref(tracked)
        return (tracked,)
    monkeypatch.setattr(storage, "_history_rows", tracked_history)
    submitted = owner.write_initial_turn(command(owner))
    attempt_id = submitted.attempt_id
    result = submitted.future.result(10)
    assert result.history_input.prior_turns[0].user_text == "prior user"
    result = None
    submitted = None
    gc.collect()
    assert tracked_ref() is not None  # owner still owes the original body
    assert owner._private_initial_history == {}  # confirmed result uses result ownership
    history = owner.collect_initial_history_input(attempt_id)
    assert history.prior_turns[0].assistant_text == "prior answer"
    assert owner.initial_attempt_status(attempt_id) is None
    history = None
    gc.collect()
    assert tracked_ref() is None  # no next job or shutdown was needed
    owner.close()


def _track_captured_body(app: Path, monkeypatch: pytest.MonkeyPatch):
    """Observe a prior history body without retaining it in the test."""
    with sqlite3.connect(db(app)) as connection:
        connection.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           ("1" * 32, CID.value, 1, "SUCCEEDED", "prior user", 10,
                            "prior answer", 12, 101, 200, "2" * 32, None,
                            "recent-pairs-v1", PERSONA, None))
        connection.execute("UPDATE conversations SET next_turn_seq=2, revision=2 WHERE conversation_id=?",
                           (CID.value,))
    original_history = storage._history_rows
    captured: list[weakref.ReferenceType[PersistedTurn]] = []

    class TrackedTurn(PersistedTurn):
        pass

    def tracked_history(*args):
        rows = original_history(*args)
        body = TrackedTurn(rows[0].turn, rows[0].user_text, rows[0].assistant_text)
        captured.append(weakref.ref(body))
        return (body,)

    monkeypatch.setattr(storage, "_history_rows", tracked_history)
    return captured


@pytest.mark.parametrize("delivery", ["normal", "cancelled", "failed"])
def test_unknown_holding_failure_collection_waits_for_delivery_and_physical_close(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivery: str) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    active = False
    entered, release = Event(), Event()
    physical_entered, physical_release, closing = Event(), Event(), Event()
    close_errors = []

    class LostAckCloseGate(sqlite3.Connection):
        def commit(self):
            super().commit()
            if active:
                raise sqlite3.OperationalError("synthetic initial commit ack loss")

        def close(self):
            if active:
                physical_entered.set()
                assert physical_release.wait(10)
            return super().close()

    monkeypatch.setattr(storage.sqlite3, "connect", lambda *args, **kwargs:
                        real_connect(*args, factory=LostAckCloseGate, **kwargs))

    def hook(event: str) -> None:
        if event == "initial_delivery_pending":
            entered.set()
            assert release.wait(10)
            if delivery == "failed":
                raise RuntimeError("synthetic failed initial delivery")
        elif event == "closing_admitted":
            closing.set()

    owner = start(app, _test_hook=hook)
    create(owner)
    captured = _track_captured_body(app, monkeypatch)
    real_hold = owner._hold_initial_result
    failed = False

    def fail_holding_once(*args):
        nonlocal failed
        if not failed:
            failed = True
            raise MemoryError("single-shot UNKNOWN holding failure")
        return real_hold(*args)

    monkeypatch.setattr(owner, "_hold_initial_result", fail_holding_once)
    active = True
    submitted = owner.write_initial_turn(command(owner))

    def close():
        try:
            owner.close()
        except BaseException as exc:
            close_errors.append(exc)

    closer = Thread(target=close)
    try:
        assert entered.wait(10)
        if delivery == "cancelled":
            assert submitted.future.cancel()
        owned = owner._initial_attempts[submitted.attempt_id]
        holder = owner._private_initial_history[submitted.attempt_id]
        recovered = owner.collect_initial_result(submitted.attempt_id)
        assert recovered is owned.result
        assert recovered.receipt.attempt_durability is Durability.UNKNOWN
        assert recovered.history_input is None
        assert owned.receipt_handed_off and holder.result_handed_off
        assert owned.state is AttemptState.DELIVERY_PENDING
        assert not holder.delivery_settled and not holder.physical_settled
        assert owner._initial_by_logical[owned.logical_identity] == submitted.attempt_id
        gc.collect()
        assert captured[0]() is not None
        closer.start()
        assert closing.wait(10) and closer.is_alive()
        release.set()
        assert physical_entered.wait(10)
        assert owned.state is AttemptState.RETIRED
        assert owner._initial_attempts == {} and owner._initial_by_logical == {}
        assert holder.delivery_settled and not holder.physical_settled
        assert owner._private_initial_history[submitted.attempt_id] is holder
        assert closer.is_alive() and not owner._physical_closed
        holder = None
        gc.collect()
        assert captured[0]() is not None  # delivery return alone cannot release UNKNOWN history
    finally:
        release.set()
        physical_release.set()
        if closer.ident is not None:
            closer.join(10)
        else:
            # Ensure a RED assertion cannot strand this synthetic owner.
            try:
                owner.close()
            except RuntimeError:
                owner.collect_initial_result(submitted.attempt_id)
                owner.close()
    assert not closer.is_alive() and close_errors == []
    assert owner.phase is StoragePhase.CLOSED
    assert owner._private_initial_history == {}
    assert owner._unknown_initial_receipts[submitted.attempt_id] is recovered.receipt
    gc.collect()
    assert captured[0]() is None  # result/Future/receipt still exist without the private body


@pytest.mark.parametrize("component", ["private holder", "progress holder"])
def test_initial_infrastructure_allocation_fails_before_capture_and_does_not_strand_queue(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, component: str) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    first_rollback = True
    active = False
    entered, proceed, blocked, release = Event(), Event(), Event(), Event()

    class SettlementFault(sqlite3.Connection):
        def rollback(self):
            nonlocal first_rollback
            if active and self.in_transaction and first_rollback:
                first_rollback = False
                raise sqlite3.OperationalError("first rollback failed")
            return super().rollback()

        def close(self):
            if active:
                blocked.set()
                assert release.wait(30)
            return super().close()

    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=SettlementFault, **kwargs))

    def hook(event: str) -> None:
        if event == "before_initial_commit":
            entered.set()
            assert proceed.wait(30)
            raise RuntimeError("precommit failure")

    owner = start(app, _test_hook=hook)
    create(owner)
    captured = _track_captured_body(app, monkeypatch)
    real_holder = storage._PrivateInitialHistory
    real_progress = storage._InitialProgress
    fail_once = True

    def allocate_holder(*args):
        nonlocal fail_once
        if fail_once and component == "private holder":
            fail_once = False
            raise MemoryError("private holder allocation failed")
        return real_holder(*args)

    def allocate_progress(*args):
        nonlocal fail_once
        if fail_once and component == "progress holder":
            fail_once = False
            raise MemoryError("progress holder allocation failed")
        return real_progress(*args)

    monkeypatch.setattr(storage, "_PrivateInitialHistory", allocate_holder)
    monkeypatch.setattr(storage, "_InitialProgress", allocate_progress)
    failed = owner.write_initial_turn(command(owner))
    assert failed.future.done()
    with pytest.raises(MemoryError, match=component):
        failed.future.result(10)
    assert captured == []  # no transaction or history capture began
    assert owner.initial_attempt_status(failed.attempt_id) is None
    assert owner._private_initial_history == {}

    active = True
    first = owner.write_initial_turn(command(owner))
    assert entered.wait(10)
    queued = owner.write_initial_turn(command(owner, tid=TurnId("e" * 32)))
    proceed.set()
    unknown = first.future.result(10)
    drained = queued.future.result(10)
    assert unknown.receipt.attempt_durability is Durability.UNKNOWN
    assert unknown.history_input is None
    assert drained.receipt.attempt_durability is Durability.NOT_COMMITTED
    assert drained.receipt.reason is Reason.RECOVERY_REQUIRED
    assert blocked.wait(10)
    assert not owner._physical_closed
    gc.collect()
    assert len(captured) == 1 and captured[0]() is not None
    assert owner._private_initial_history[first.attempt_id].history.attempt_id == first.attempt_id
    release.set()
    assert owner._settlement_attempt.wait(10)
    unknown = drained = first = queued = None
    gc.collect()
    assert captured[0]() is None
    owner.close()


@pytest.mark.parametrize("fault_at", ["wrapper", "validation"])
def test_history_allocation_retains_raw_body_until_physical_settlement(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault_at: str) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    active = False
    first_rollback = True
    blocked, release = Event(), Event()

    class SettlementFault(sqlite3.Connection):
        def rollback(self):
            nonlocal first_rollback
            if active and self.in_transaction and first_rollback:
                first_rollback = False
                raise sqlite3.OperationalError("first rollback failed")
            return super().rollback()

        def close(self):
            if active:
                blocked.set()
                assert release.wait(30)
            return super().close()

    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=SettlementFault, **kwargs))
    owner = start(app)
    create(owner)
    captured = _track_captured_body(app, monkeypatch)
    real_wrapper = storage.InitialHistoryInput
    fail_once = True

    def allocate_wrapper(*args, **kwargs):
        nonlocal fail_once
        if fail_once:
            fail_once = False
            assert len(captured) == 1  # retrieval and validation completed
            raise MemoryError("history wrapper allocation failed")
        return real_wrapper(*args, **kwargs)

    if fault_at == "wrapper":
        monkeypatch.setattr(storage, "InitialHistoryInput", allocate_wrapper)
    else:
        def fail_validation(*args, **kwargs):
            raise MemoryError("history validation allocation failed")
        monkeypatch.setattr(schema, "validate_succeeded_turn", fail_validation)
    active = True
    submitted = owner.write_initial_turn(command(owner))
    result = submitted.future.result(10)
    assert result.receipt.attempt_durability is Durability.UNKNOWN
    assert result.history_input is None
    assert blocked.wait(10)
    assert not owner._physical_closed
    holder = owner._private_initial_history[submitted.attempt_id]
    assert holder.history is None and holder.raw_history is not None
    if fault_at == "wrapper":
        assert holder.pending_row is None
        gc.collect()
        assert captured[0]() is holder.raw_history[0]
    else:
        assert captured == []
        assert holder.pending_row is not None
        assert holder.pending_row[4] == "prior user"
        assert holder.pending_row[6] == "prior answer"
    holder = None
    if fault_at == "wrapper":
        real_settle = owner._settle_private_initial_history_locked
        fail_settlement_once = True

        def fail_private_settlement():
            nonlocal fail_settlement_once
            if fail_settlement_once:
                fail_settlement_once = False
                raise MemoryError("private holder settlement failed")
            real_settle()

        monkeypatch.setattr(owner, "_settle_private_initial_history_locked", fail_private_settlement)
    release.set()
    assert owner._settlement_attempt.wait(10)
    if fault_at == "wrapper":
        assert isinstance(owner._physical_error, MemoryError)
        assert not owner._physical_closed
        gc.collect()
        assert captured[0]() is not None
    owner.close()  # retries the one-shot private settlement failure
    result = submitted = None
    gc.collect()
    if fault_at == "wrapper":
        assert captured[0]() is None
    assert owner._private_initial_history == {}


@pytest.mark.parametrize(("fault", "blocked_at"), [
    ("precommit", "rollback"),
    ("precommit", "close"),
    ("allocation", "rollback"),
])
def test_unknown_private_history_survives_settlement_and_close_boundaries(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        fault: str, blocked_at: str) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    active = False
    first_rollback = True
    rollback_finished, blocked, release = Event(), Event(), Event()

    class SettlementFault(sqlite3.Connection):
        def rollback(self):
            nonlocal first_rollback
            if active and self.in_transaction:
                if first_rollback:
                    first_rollback = False
                    raise sqlite3.OperationalError("first rollback failed")
                if blocked_at == "rollback":
                    blocked.set()
                    assert release.wait(30)
            result = super().rollback()
            if active:
                rollback_finished.set()
            return result

        def close(self):
            if active and blocked_at == "close":
                blocked.set()
                assert release.wait(30)
            return super().close()

    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=SettlementFault, **kwargs))

    def hook(event: str) -> None:
        if fault == "precommit" and event == "before_initial_commit":
            raise RuntimeError("precommit failure")

    owner = start(app, _test_hook=hook)
    create(owner)
    captured = _track_captured_body(app, monkeypatch)
    if fault == "allocation":
        real_result = storage._initial_result

        def fail_prepared_result(*args, **kwargs):
            if active and args[3] is Durability.COMMITTED:
                raise MemoryError("prepared result allocation failed")
            return real_result(*args, **kwargs)

        monkeypatch.setattr(storage, "_initial_result", fail_prepared_result)
    active = True
    submitted = owner.write_initial_turn(command(owner))
    attempt_id = submitted.attempt_id
    result = submitted.future.result(10)
    receipt = result.receipt
    assert receipt.attempt_durability is Durability.UNKNOWN
    assert result.history_input is None
    assert blocked.wait(10)
    if blocked_at == "close":
        assert rollback_finished.is_set()
    result = submitted = None
    gc.collect()
    assert len(captured) == 1 and captured[0]() is not None
    assert owner._private_initial_history[attempt_id].history.attempt_id == attempt_id
    assert not owner._physical_closed
    release.set()
    assert owner._settlement_attempt.wait(10)
    gc.collect()
    assert captured[0]() is None  # both obligations ended without a close() call
    assert attempt_id in owner._unknown_initial_receipts
    owner.close()
    assert [row[0] for row in rows(app)[1]] == ["1" * 32]  # no initial mutation committed
    gc.collect()
    assert captured[0]() is None  # receipt and store still exist
    assert receipt.attempt_durability is Durability.UNKNOWN
    assert owner._private_initial_history == {}


@pytest.mark.parametrize("collection", ["future", "explicit", "cancelled", "delivery_failure"])
@pytest.mark.parametrize("fail_on", [1, 2], ids=["logical-lookup", "logical-delete"])
@pytest.mark.parametrize("physical", ["settled", "close_retry"])
@pytest.mark.parametrize("failure", [MemoryError, RuntimeError])
def test_unknown_collection_retirement_failure_retains_private_history_for_retry(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collection: str,
        fail_on: int, physical: str, failure: type[Exception]) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    first_rollback = True
    close_failures = int(physical == "close_retry")
    entered, release = Event(), Event()

    class SettlementFault(sqlite3.Connection):
        def rollback(self):
            nonlocal first_rollback
            if self.in_transaction and first_rollback:
                first_rollback = False
                raise sqlite3.OperationalError("first rollback failed")
            return super().rollback()

        def close(self):
            nonlocal close_failures
            if close_failures:
                close_failures -= 1
                raise OSError("single-shot physical close failure")
            return super().close()

    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=SettlementFault, **kwargs))

    def hook(event: str) -> None:
        if event == "before_initial_commit":
            raise RuntimeError("synthetic precommit failure")
        if event == "initial_delivery_pending":
            entered.set()
            assert release.wait(10)

    owner = start(app, _test_hook=hook)
    create(owner)
    captured = _track_captured_body(app, monkeypatch)
    value = command(owner)
    submitted = owner.write_initial_turn(value)
    assert entered.wait(10)
    try:
        if collection == "cancelled":
            assert submitted.future.cancel()
        elif collection == "delivery_failure":
            def fail_delivery(result):
                raise RuntimeError("synthetic result publication failure")
            monkeypatch.setattr(submitted.future, "set_result", fail_delivery)
    finally:
        release.set()
    assert owner._settlement_attempt.wait(10)

    try:
        attempt_id = submitted.attempt_id
        owned = owner._initial_attempts[attempt_id]
        original = owned.result
        assert original.receipt.attempt_durability is Durability.UNKNOWN
        assert original.history_input is None
        assert not owned.receipt_handed_off
        holder = owner._private_initial_history[attempt_id]
        assert not holder.result_handed_off
        assert holder.history.prior_turns[0] is captured[0]()
        assert holder.physical_settled is (physical == "settled")
        if collection in ("cancelled", "delivery_failure"):
            assert owned.delivery_failure is Reason.RESULT_DELIVERY_FAILED
        else:
            assert owned.state is AttemptState.DELIVERY_SETTLED

        original_hash = TurnId.__hash__
        remaining = fail_on

        def fail_once(identity):
            nonlocal remaining
            if identity == value.turn_id:
                remaining -= 1
                if remaining == 0:
                    raise failure("single-shot logical retirement failure")
            return original_hash(identity)

        monkeypatch.setattr(TurnId, "__hash__", fail_once)

        class CallerAttemptId(str):
            def __hash__(self):
                if not owner._initial_by_logical:
                    raise RuntimeError("caller hash after logical retirement")
                return super().__hash__()

        caller_id = CallerAttemptId(attempt_id)
        collect = (lambda: submitted.future.result(10)) if collection == "future" else (
            lambda: owner.collect_initial_result(caller_id))
        with pytest.raises(failure, match="single-shot logical retirement failure"):
            collect()
        assert owner._initial_attempts[attempt_id] is owned
        assert owned.result is original
        assert owned.state is AttemptState.DELIVERY_SETTLED
        assert not owned.receipt_handed_off  # a failed call did not hand off its result
        assert owner._initial_by_logical[value.logical_identity] == attempt_id
        assert owner._private_initial_history[attempt_id] is holder
        assert not holder.result_handed_off
        gc.collect()
        assert captured[0]() is not None

        # Close may retry physical settlement, but cannot consume a failed
        # collection's history or declare the exact result retired.
        with pytest.raises(RuntimeError, match="result delivery pending"):
            owner.close()
        assert owner._physical_closed and holder.physical_settled
        assert owner._private_initial_history[attempt_id] is holder
        gc.collect()
        assert captured[0]() is not None
        holder = None

        assert collect() is original
        assert owned.receipt_handed_off and owned.state is AttemptState.RETIRED
        assert owner._initial_attempts == {} and owner._initial_by_logical == {}
        assert owner._private_initial_history == {}
        gc.collect()
        assert captured[0]() is None  # release while receipt/result/store still exist
        assert owner._unknown_initial_receipts[attempt_id] is original.receipt
        if collection in ("future", "explicit"):
            assert submitted.future.result(10) is original  # repeated Future collection
        with pytest.raises(LookupError, match="initial result is not held"):
            owner.collect_initial_result(attempt_id)
        owner.close()
        assert owner.phase is StoragePhase.CLOSED
    finally:
        # Release the synthetic store even when running this regression RED.
        if submitted.attempt_id in owner._initial_attempts:
            owner.collect_initial_result(submitted.attempt_id)
        owner.close()


@pytest.mark.parametrize("handoff", ["cancel", "delivery_failure", "after_ack_failure", "drop"])
def test_unknown_private_history_ignores_future_and_delivery_lifetime(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, handoff: str) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    active = False
    first_rollback = True
    blocked, release = Event(), Event()

    class CloseGate(sqlite3.Connection):
        def rollback(self):
            nonlocal first_rollback
            if active and self.in_transaction and first_rollback:
                first_rollback = False
                raise sqlite3.OperationalError("first rollback failed")
            return super().rollback()

        def close(self):
            if active:
                blocked.set()
                assert release.wait(30)
            return super().close()

    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=CloseGate, **kwargs))

    def hook(event: str) -> None:
        if event == "before_initial_commit":
            raise RuntimeError("precommit failure")
        if handoff == "delivery_failure" and event == "initial_delivery_pending":
            raise RuntimeError("delivery failed")

    owner = start(app, _test_hook=hook)
    create(owner)
    captured = _track_captured_body(app, monkeypatch)
    if handoff == "after_ack_failure":
        real_set_result = storage._InitialFuture.set_result

        def fail_after_ack(self, result):
            real_set_result(self, result)
            self.result()  # receipt was seen, but delivery processing then failed
            raise RuntimeError("post-ack delivery failed")

        monkeypatch.setattr(storage._InitialFuture, "set_result", fail_after_ack)
    active = True
    submitted = owner.write_initial_turn(command(owner))
    attempt_id = submitted.attempt_id
    if handoff == "cancel":
        assert submitted.future.cancel()
    assert blocked.wait(10)
    submitted = None  # caller no longer owns the Future
    gc.collect()
    assert captured[0]() is not None
    assert attempt_id in owner._private_initial_history
    if handoff == "after_ack_failure":
        # The successful acknowledgement and returned delivery end result
        # responsibility, but UNKNOWN's body still waits for physical close.
        assert owner.initial_attempt_status(attempt_id) is None
        holder = owner._private_initial_history[attempt_id]
        assert holder.result_handed_off and holder.delivery_settled
        assert not holder.physical_settled
        holder = None
        release.set()
        owner.close()
        gc.collect()
        assert captured[0]() is None
        assert owner._private_initial_history == {}
        return
    if handoff == "drop":
        release.set()
        assert owner._settlement_attempt.wait(10)
        with pytest.raises(RuntimeError, match="result delivery pending"):
            owner.close()
        gc.collect()
        assert captured[0]() is not None
    recovered = owner.collect_initial_result(attempt_id)
    assert recovered.receipt.attempt_durability is Durability.UNKNOWN
    assert recovered.history_input is None
    recovered = None
    gc.collect()
    if handoff == "drop":
        assert captured[0]() is None  # physical close and delivery are now settled
    else:
        assert captured[0]() is not None  # handoff alone cannot release physical ownership
    release.set()
    owner.close()
    gc.collect()
    assert captured[0]() is None


def test_connection_close_failure_after_initial_preserves_owner(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    active = False
    failures = 1
    class CloseFault(sqlite3.Connection):
        def close(self):
            nonlocal failures
            if active and failures:
                failures -= 1
                raise OSError("synthetic close failure")
            return super().close()
    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=CloseFault, **kwargs))
    owner = start(app)
    create(owner)
    value = command(owner)
    committed = submit(owner, value)
    active = True
    with pytest.raises(RuntimeError, match="physical close failed"):
        owner.close()
    assert owner.phase is StoragePhase.CLOSING
    contender = ConversationStore(app_root=app)
    assert contender.start().result(10).admission is Admission.RECOVERY_BLOCKED
    contender.close()
    owner.close()
    assert committed.receipt.attempt_durability is Durability.COMMITTED


def test_unknown_reconcile_residual_pending_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    active = False
    raised = False
    class LostAck(sqlite3.Connection):
        def commit(self):
            nonlocal raised
            super().commit()
            if active and not raised:
                raised = True
                raise sqlite3.OperationalError("ack lost")
    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=LostAck, **kwargs))
    owner = start(app)
    create(owner)
    value = command(owner)
    active = True
    result = submit(owner, value)
    assert result.receipt.attempt_durability is Durability.UNKNOWN
    assert owner.phase is StoragePhase.FAILED
    owner.close()
    monkeypatch.undo()
    normal = ConversationStore(app_root=app)
    assert normal.start().result(10).admission is Admission.RECOVERY_REQUIRED
    normal.close()
    caller_thread = get_ident()
    inspection_threads: list[int] = []
    real_inspect = storage._inspect_initial
    def inspect_on_owner(*args, **kwargs):
        inspection_threads.append(get_ident())
        return real_inspect(*args, **kwargs)
    monkeypatch.setattr(storage, "_inspect_initial", inspect_on_owner)
    inspection = ConversationStore(app_root=app)
    startup = inspection.start_initial_inspection(owner, result.receipt).result(10)
    assert not startup.ready and inspection.phase is StoragePhase.INSPECTION
    before = rows(app)
    observed = inspection.reconcile_unknown_initial(value, owner, result.receipt).result(10)
    assert observed.receipt.initial_evidence is Evidence.CONFIRMED
    assert observed.receipt.confirmed_turn_seq == 1
    assert observed.history_input is None
    assert inspection_threads and all(tid != caller_thread for tid in inspection_threads)
    assert submit(inspection, value).receipt.reason is Reason.ADMISSION_CLOSED
    assert rows(app) == before
    assert inspection.reconcile_unknown_initial(value, owner, result.receipt).result(10).history_input is None
    inspection.close()


@pytest.mark.parametrize("observe_absence_first", [False, True])
def test_unknown_old_attempt_cannot_supply_later_attempt_history(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        observe_absence_first: bool) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    active = False
    rollback_failed = False
    class RollbackFault(sqlite3.Connection):
        def rollback(self):
            nonlocal rollback_failed
            if active and self.in_transaction and not rollback_failed:
                rollback_failed = True
                raise sqlite3.OperationalError("synthetic unsettled rollback")
            return super().rollback()
    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=RollbackFault, **kwargs))
    def hook(event: str) -> None:
        if event == "before_initial_commit":
            raise RuntimeError("synthetic precommit failure")
    first_owner = start(app, _test_hook=hook)
    create(first_owner)
    value = command(first_owner)
    active = True
    first = submit(first_owner, value)
    assert first.receipt.attempt_durability is Durability.UNKNOWN
    assert rollback_failed
    first_owner.close()
    monkeypatch.undo()
    assert rows(app)[1] == []

    second_owner = start(app)
    if observe_absence_first:
        absent = second_owner.reconcile_unknown_initial(value, first_owner, first.receipt).result(10)
        assert absent.receipt.initial_evidence is Evidence.ABSENT_AT_OBSERVATION
        assert absent.history_input is None
    with sqlite3.connect(db(app)) as connection:
        connection.execute("UPDATE conversations SET revision=revision+1 WHERE conversation_id=?",
                           (CID.value,))
    second = submit(second_owner, value)
    assert second.receipt.attempt_durability is Durability.COMMITTED
    assert second.history_input.snapshot_revision == 3
    assert second.history_input.turn_seq == 1
    second_owner.close()

    inspection = ConversationStore(app_root=app)
    assert inspection.start_initial_inspection(first_owner, first.receipt).result(10).admission is Admission.RECOVERY_REQUIRED
    confirmed = inspection.reconcile_unknown_initial(value, first_owner, first.receipt).result(10)
    assert confirmed.receipt.initial_evidence is Evidence.CONFIRMED
    assert confirmed.receipt.confirmed_turn_seq == 1
    assert confirmed.history_input is None
    inspection.close()


@pytest.mark.parametrize("change,evidence,reason,turn", [
    ("terminal", Evidence.CONFIRMED, Reason.EXACT_REPLAY, TurnObservation.SUCCEEDED),
    ("conflict", Evidence.IDENTITY_CONFLICT, Reason.INITIAL_PAYLOAD_CONFLICT, TurnObservation.PENDING),
    ("absence", Evidence.ABSENT_AT_OBSERVATION, Reason.ABSENCE_CONFIRMED, TurnObservation.ABSENT),
    ("deleted", Evidence.UNDETERMINED, Reason.PARENT_DELETED, TurnObservation.ABSENT),
])
def test_unknown_reconciliation_classifies_durable_observation(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
        evidence: Evidence, reason: Reason, turn: TurnObservation) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    active = False
    fired = False
    class LostAck(sqlite3.Connection):
        def commit(self):
            nonlocal fired
            super().commit()
            if active and not fired:
                fired = True
                raise sqlite3.OperationalError("ack lost")
    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=LostAck, **kwargs))
    owner = start(app)
    create(owner)
    value = command(owner)
    active = True
    unknown = submit(owner, value)
    assert unknown.receipt.attempt_durability is Durability.UNKNOWN
    owner.close()
    monkeypatch.undo()
    with sqlite3.connect(db(app)) as connection:
        if change == "terminal":
            connection.execute(
                "UPDATE turns SET status='SUCCEEDED', assistant_text='reply', assistant_utf8_bytes=5, "
                "terminal_at_us=200, terminal_op_id=? WHERE turn_id=?", ("f" * 32, TID.value))
        elif change == "conflict":
            connection.execute("DROP TRIGGER trg_turn_identity")
            connection.execute("UPDATE turns SET user_text='other', user_utf8_bytes=5 WHERE turn_id=?", (TID.value,))
            connection.execute(schema.DDL["trg_turn_identity"])
        else:
            connection.execute("DELETE FROM turns WHERE turn_id=?", (TID.value,))
            if change == "deleted":
                connection.execute("UPDATE conversations SET state='DELETED', title=NULL, "
                                   "deleted_at_us=300, delete_op_id=? WHERE conversation_id=?",
                                   ("f" * 32, CID.value))
    if change == "conflict":
        reopened = ConversationStore(app_root=app)
        assert reopened.start_initial_inspection(owner, unknown.receipt).result(10).admission is Admission.RECOVERY_REQUIRED
    else:
        reopened = start(app)
    before = rows(app)
    observed = reopened.reconcile_unknown_initial(value, owner, unknown.receipt).result(10)
    assert (observed.receipt.attempt_durability, observed.receipt.initial_evidence,
            observed.receipt.reason, observed.observation.turn) == (
                Durability.NOT_COMMITTED, evidence, reason, turn)
    assert observed.history_input is None
    assert rows(app) == before
    assert unknown.receipt.attempt_durability is Durability.UNKNOWN
    reopened.close()


@pytest.mark.parametrize("artifact", ["conversations.sqlite3-journal", "conversations.sqlite3-wal",
                                       "conversations.sqlite3-shm", "recovery", "maintenance"])
def test_inspection_blocks_sidecars_and_recovery_evidence(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, artifact: str) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    active = False
    fired = False
    class LostAck(sqlite3.Connection):
        def commit(self):
            nonlocal fired
            super().commit()
            if active and not fired:
                fired = True
                raise sqlite3.OperationalError("ack lost")
    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=LostAck, **kwargs))
    owner = start(app)
    create(owner)
    active = True
    unknown = submit(owner, command(owner))
    owner.close()
    monkeypatch.undo()
    evidence = app / "conversations" / artifact
    if artifact in ("recovery", "maintenance"):
        evidence.mkdir()
    else:
        evidence.write_bytes(b"evidence")
    inspection = ConversationStore(app_root=app)
    result = inspection.start_initial_inspection(owner, unknown.receipt).result(10)
    assert result.admission is Admission.RECOVERY_BLOCKED
    assert not result.ready
    assert evidence.exists()
    inspection.close()


def test_inspection_rejects_wal_header_before_sqlite(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = root(tmp_path)
    real_connect = sqlite3.connect
    active = False
    fired = False
    class LostAck(sqlite3.Connection):
        def commit(self):
            nonlocal fired
            super().commit()
            if active and not fired:
                fired = True
                raise sqlite3.OperationalError("ack lost")
    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=LostAck, **kwargs))
    owner = start(app)
    create(owner)
    active = True
    unknown = submit(owner, command(owner))
    owner.close()
    monkeypatch.undo()
    original = db(app).read_bytes()
    db(app).write_bytes(original[:18] + b"\x02\x02" + original[20:])
    monkeypatch.setattr(storage, "_connect", lambda *args, **kwargs: pytest.fail("SQLite opened"))
    inspection = ConversationStore(app_root=app)
    assert inspection.start_initial_inspection(owner, unknown.receipt).result(10).admission is Admission.RECOVERY_BLOCKED
    inspection.close()
    assert db(app).read_bytes()[18:20] == b"\x02\x02"


def test_receipt_is_detached_from_history(tmp_path: Path) -> None:
    app = root(tmp_path)
    owner = start(app)
    create(owner)
    result = submit(owner, command(owner))
    names = {field.name for field in fields(result.receipt)}
    assert names.isdisjoint({"user_text", "history_input", "prior_turns", "snapshot_revision", "context_sha256"})
    with pytest.raises(FrozenInstanceError):
        result.receipt.reason = Reason.INVALID_COMMAND  # type: ignore[misc]
    owner.close()
