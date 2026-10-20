"""C1B Conversation-create contract in isolated temporary stores."""

from __future__ import annotations

from concurrent.futures import Future
from dataclasses import FrozenInstanceError, fields
from pathlib import Path
import sqlite3
from threading import Event, Thread, get_ident
from uuid import uuid4

import pytest

from app.models.conversation import ConversationId
from app.models.conversation_create import (
    AttemptDurability as Durability, AttemptState, CreateConversationCommand,
    CreateEvidence as Evidence, CreateInterpretation as Interpretation,
    CreateReason as Reason, InvalidCreateCommand, ObservedState, WriteStage,
)
from app.services import conversation_schema as schema
from app.services import conversation_schema_v2 as schema_v2
from app.services import conversation_store as storage
from app.services.conversation_store import Admission, ConversationStore, StoragePhase


CID = ConversationId("a" * 32)
CID2 = ConversationId("b" * 32)
DELETION = "d" * 32


def app_root(tmp_path: Path, name: str = "") -> Path:
    parent = tmp_path / name if name else tmp_path
    parent.mkdir(exist_ok=True)
    return parent / "PuellaPartner"


def db(app: Path) -> Path:
    return app / "conversations" / "conversations.sqlite3"


def start(app: Path, **kwargs) -> ConversationStore:
    owner = ConversationStore(app_root=app, **kwargs)
    assert owner.start().result(10).ready
    assert owner.store_id is not None
    return owner


def command(owner: ConversationStore, *, cid: ConversationId = CID,
            character: str = "character", created: int = 123) -> CreateConversationCommand:
    assert owner.store_id is not None
    return CreateConversationCommand(owner.store_id, cid, character, created)


def submit(owner: ConversationStore, value: CreateConversationCommand):
    return owner.create_conversation(value).future.result(10)


def row(app: Path, cid: ConversationId = CID) -> tuple[object, ...] | None:
    with sqlite3.connect(db(app)) as connection:
        return connection.execute(f"SELECT {schema._CONVERSATION_COLUMNS} FROM conversations "
                                  "WHERE conversation_id=?", (cid.value,)).fetchone()


def test_fresh_existing_create_initial_row_and_no_meta_mutation(tmp_path: Path) -> None:
    app = app_root(tmp_path)
    owner = start(app)
    value = command(owner)
    with sqlite3.connect(db(app)) as connection:
        before_meta = connection.execute("SELECT * FROM store_meta").fetchall()
        before_migration = connection.execute("SELECT * FROM schema_migrations").fetchall()
    before_intent = (app.parent / ".PuellaPartner.conversations.intent.v1").read_bytes()
    receipt = submit(owner, value)
    assert (receipt.attempt_durability, receipt.create_evidence, receipt.interpretation,
            receipt.observed_state, receipt.stage) == (
                Durability.COMMITTED, Evidence.CONFIRMED, Interpretation.NEW_COMMIT,
                ObservedState.LIVE, WriteStage.COMMIT_CONFIRMED)
    assert receipt.expected_store_id == receipt.actual_store_id == owner.store_id
    assert receipt.owner_session_id == owner.owner_session_id
    assert receipt.logical_identity == value.logical_identity
    assert receipt.character_id == "character" and receipt.created_at_us == 123
    assert row(app) == (CID.value, "character", "新しい会話", "LIVE", 123, 123,
                        1, 1, 1, None, None, None)
    assert owner.read_context_history(CID, before_turn_seq=1).result(10) == ()
    with sqlite3.connect(db(app)) as connection:
        assert connection.execute("SELECT count(*) FROM turns").fetchone() == (0,)
        assert connection.execute("SELECT * FROM store_meta").fetchall() == before_meta
        assert connection.execute("SELECT * FROM schema_migrations").fetchall() == before_migration
    assert (app.parent / ".PuellaPartner.conversations.intent.v1").read_bytes() == before_intent
    assert owner._create_attempts == {}
    owner.close()

    reopened = start(app)
    assert reopened.store_id == value.expected_store_id
    receipt = submit(reopened, command(reopened, cid=CID2, created=456))
    assert receipt.interpretation is Interpretation.NEW_COMMIT
    assert row(app, CID2)[4:9] == (456, 456, 1, 1, 1)
    reopened.close()


def test_exact_replay_receipt_loss_and_identity_conflicts(tmp_path: Path) -> None:
    app = app_root(tmp_path)
    owner = start(app)
    value = command(owner)
    first = submit(owner, value)
    baseline = row(app)
    replay = submit(owner, value)
    assert replay.attempt_id != first.attempt_id
    assert (replay.attempt_durability, replay.create_evidence, replay.interpretation,
            replay.observed_state, replay.reason, replay.stage) == (
                Durability.NOT_COMMITTED, Evidence.CONFIRMED, Interpretation.EXACT_PRIOR_COMMIT,
                ObservedState.LIVE, Reason.EXACT_REPLAY, WriteStage.TRANSACTION_ACTIVE)
    for other in (command(owner, character="other"), command(owner, created=124)):
        conflict = submit(owner, other)
        assert (conflict.attempt_durability, conflict.create_evidence,
                conflict.interpretation, conflict.reason) == (
                    Durability.NOT_COMMITTED, Evidence.IDENTITY_CONFLICT,
                    Interpretation.CONFLICT, Reason.IDENTITY_CONFLICT)
        assert row(app) == baseline
    owner.close()
    # A new owner has no transient receipt but can recognize the durable row.
    restarted = start(app)
    assert submit(restarted, value).interpretation is Interpretation.EXACT_PRIOR_COMMIT
    assert row(app) == baseline
    restarted.close()


def test_replay_after_valid_mutations_and_deleted_tombstone(tmp_path: Path) -> None:
    app = app_root(tmp_path)
    owner = start(app)
    value = command(owner)
    submit(owner, value)
    owner.close()
    with sqlite3.connect(db(app)) as connection:
        connection.execute("UPDATE conversations SET title=?, revision=7, title_revision=3, "
                           "next_turn_seq=2, updated_at_us=900, last_rename_op_id=? "
                           "WHERE conversation_id=?", ("renamed", "e" * 32, CID.value))
        connection.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           ("f" * 32, CID.value, 1, "SUCCEEDED", "user", 4, "assistant", 9,
                            124, 125, "c" * 32, None, "recent-pairs-v1", "1" * 64, None))
    mutated = row(app)
    owner = start(app)
    replay = submit(owner, value)
    assert replay.interpretation is Interpretation.EXACT_PRIOR_COMMIT
    assert row(app) == mutated
    owner.close()
    with sqlite3.connect(db(app)) as connection:
        connection.execute("DELETE FROM turns WHERE conversation_id=?", (CID.value,))
        connection.execute("UPDATE conversations SET state='DELETED', title=NULL, revision=8, "
                           "deleted_at_us=901, delete_op_id=? WHERE conversation_id=?",
                           (DELETION, CID.value))
    tombstone = row(app)
    owner = start(app)
    deleted = submit(owner, value)
    assert (deleted.attempt_durability, deleted.create_evidence, deleted.interpretation,
            deleted.observed_state) == (Durability.NOT_COMMITTED, Evidence.CONFIRMED,
                                        Interpretation.EXACT_PRIOR_COMMIT, ObservedState.DELETED)
    assert row(app) == tombstone
    assert submit(owner, command(owner, character="other")).observed_state is ObservedState.DELETED
    owner.close()


def test_receipt_domain_and_command_validation(tmp_path: Path) -> None:
    app = app_root(tmp_path)
    owner = start(app)
    value = command(owner)
    receipt = submit(owner, value)
    names = {field.name for field in fields(receipt)}
    assert {"kind", "logical_identity", "expected_store_id", "actual_store_id",
            "owner_session_id", "attempt_id", "conversation_id", "character_id",
            "created_at_us", "attempt_durability", "create_evidence", "interpretation",
            "observed_state", "reason", "stage"} == names
    assert names.isdisjoint({"title", "turn_body", "history", "revision", "title_revision",
                             "next_turn_seq", "ticket", "activation_id", "runtime"})
    with pytest.raises(FrozenInstanceError):
        receipt.character_id = "changed"  # type: ignore[misc]
    for bad in (-1, 2**63, True, 1.5, "123"):
        with pytest.raises(InvalidCreateCommand):
            CreateConversationCommand(owner.store_id, CID, "character", bad)  # type: ignore[arg-type]
    for field_name, bad in (("expected_store_id", "BAD"), ("conversation_id", "a" * 32),
                            ("character_id", ""), ("character_id", "\ud800")):
        values = dict(expected_store_id=owner.store_id, conversation_id=CID,
                      character_id="character", created_at_us=123)
        values[field_name] = bad
        with pytest.raises(InvalidCreateCommand):
            CreateConversationCommand(**values)
    assert CreateConversationCommand(owner.store_id, CID, "character", 0).created_at_us == 0
    assert CreateConversationCommand(owner.store_id, CID, "character", 2**63 - 1).created_at_us == 2**63 - 1
    with pytest.raises(InvalidCreateCommand):
        owner.create_conversation(object())  # type: ignore[arg-type]
    owner.close()


def test_wrong_store_binding_and_admission_close(tmp_path: Path) -> None:
    a = start(app_root(tmp_path, "a"))
    b = start(app_root(tmp_path, "b"))
    value = command(a)
    wrong = submit(b, value)
    assert (wrong.attempt_durability, wrong.interpretation, wrong.reason,
            wrong.observed_state, wrong.actual_store_id) == (
                Durability.NOT_COMMITTED, Interpretation.REJECTED,
                Reason.STORE_ID_MISMATCH, ObservedState.NOT_OBSERVED, b.store_id)
    assert row(app_root(tmp_path, "b")) is None
    a.close()
    closed = submit(a, value)
    assert closed.reason is Reason.ADMISSION_CLOSED
    assert closed.actual_store_id is None
    b.close()


def test_corrupt_matching_row_never_counts_as_replay(tmp_path: Path) -> None:
    app = app_root(tmp_path)
    owner = start(app)
    value = command(owner)
    submit(owner, value)
    with sqlite3.connect(db(app)) as connection:
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute("UPDATE conversations SET revision=0 WHERE conversation_id=?", (CID.value,))
    result = submit(owner, value)
    assert result.create_evidence is Evidence.UNDETERMINED
    assert result.reason is Reason.RECOVERY_REQUIRED
    assert result.interpretation is Interpretation.UNRESOLVED
    assert owner.phase is StoragePhase.FAILED
    owner.close()


@pytest.mark.parametrize("fault,expected", [
    ("begin", Durability.NOT_COMMITTED),
    ("insert", Durability.NOT_COMMITTED),
    ("commit_before", Durability.NOT_COMMITTED),
    ("commit_after", Durability.UNKNOWN),
    ("commit_rollback", Durability.UNKNOWN),
    ("rollback", Durability.UNKNOWN),
])
def test_transaction_fault_classification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                          fault: str, expected: Durability) -> None:
    app = app_root(tmp_path)
    active = False
    once = False
    real_connect = sqlite3.connect

    class FaultConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            nonlocal once
            if active and not once and (
                (fault == "begin" and sql == "BEGIN IMMEDIATE")
                or (fault in {"insert", "rollback"} and sql.startswith("INSERT INTO conversations"))
            ):
                once = True
                raise sqlite3.OperationalError("injected transaction fault")
            return super().execute(sql, *args, **kwargs)

        def commit(self):
            nonlocal once
            if active and not once and fault in {"commit_before", "commit_rollback"}:
                once = True
                raise sqlite3.OperationalError("commit rejected before application")
            if active and not once and fault == "commit_after":
                once = True
                super().commit()
                raise sqlite3.OperationalError("ack lost after commit")
            return super().commit()

        def rollback(self):
            if active and fault in {"rollback", "commit_rollback"} and once and self.in_transaction:
                # One settlement attempt fails; the owner thread's mandatory
                # finalization retries the same connection after result UNKNOWN.
                nonlocal rollback_failed
                if not rollback_failed:
                    rollback_failed = True
                    raise sqlite3.OperationalError("rollback failed")
            return super().rollback()

    rollback_failed = False
    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=FaultConnection, **kwargs))
    owner = start(app)
    value = command(owner)
    active = True
    result = submit(owner, value)
    assert result.attempt_durability is expected
    if expected is Durability.UNKNOWN:
        assert result.interpretation is Interpretation.UNRESOLVED
        assert owner.phase is StoragePhase.FAILED
    else:
        assert result.reason is Reason.SQLITE_PROVEN_NONCOMMIT
        assert row(app) is None
    assert result.stage is (WriteStage.COMMIT_ATTEMPTED if fault.startswith("commit")
                            else WriteStage.TRANSACTION_ACTIVE if fault in {"insert", "rollback"}
                            else WriteStage.PRECHECK)
    owner.close()
    assert (row(app) is not None) == (fault == "commit_after")


@pytest.mark.parametrize("outer_fallback", [False, True])
def test_durable_commit_with_failed_transaction_inspection_remains_unknown(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outer_fallback: bool) -> None:
    app = app_root(tmp_path)
    active = False
    commit_raised = False
    inspection_failures = 0
    inserts = 0
    real_connect = sqlite3.connect

    class LostCommitAndState(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            nonlocal inserts
            if active and sql.startswith("INSERT INTO conversations"):
                inserts += 1
            return super().execute(sql, *args, **kwargs)

        def commit(self):
            nonlocal commit_raised
            if active and not commit_raised:
                super().commit()
                commit_raised = True
                raise sqlite3.OperationalError("ack lost after durable commit")
            return super().commit()

        @property
        def in_transaction(self):
            nonlocal inspection_failures
            if active and commit_raised and not inspection_failures:
                inspection_failures += 1
                raise sqlite3.OperationalError("transaction state unavailable")
            return super().in_transaction

    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=LostCommitAndState, **kwargs))
    owner = start(app)
    value = command(owner)
    if outer_fallback:
        real_receipt = storage._receipt
        failed = False

        def fail_inner_receipt(*args, **kwargs):
            nonlocal failed
            if not failed and args[7] is Reason.COMMIT_UNKNOWN:
                failed = True
                raise RuntimeError("inner receipt construction failed")
            return real_receipt(*args, **kwargs)

        monkeypatch.setattr(storage, "_receipt", fail_inner_receipt)
    active = True
    result = submit(owner, value)
    assert commit_raised and inspection_failures == 1 and inserts == 1
    assert (result.attempt_durability, result.create_evidence, result.interpretation,
            result.observed_state, result.reason, result.stage) == (
                Durability.UNKNOWN, Evidence.UNDETERMINED, Interpretation.UNRESOLVED,
                ObservedState.NOT_OBSERVED, Reason.COMMIT_UNKNOWN, WriteStage.COMMIT_ATTEMPTED)
    assert result.actual_store_id == owner.store_id == value.expected_store_id
    assert owner.phase is StoragePhase.FAILED
    assert submit(owner, value).reason is Reason.ADMISSION_CLOSED
    assert inserts == 1
    assert row(app) is not None
    owner.close()
    assert owner.phase is StoragePhase.CLOSED
    assert result.attempt_durability is Durability.UNKNOWN
    monkeypatch.undo()
    reopened = start(app)
    observed = reopened.reconcile_unknown_create(value, owner, result).result(10)
    assert (observed.create_evidence, observed.interpretation, observed.observed_state) == (
        Evidence.CONFIRMED, Interpretation.EXACT_PRIOR_COMMIT, ObservedState.LIVE)
    assert observed.attempt_durability is Durability.NOT_COMMITTED
    assert result.attempt_durability is Durability.UNKNOWN
    with sqlite3.connect(db(app)) as connection:
        assert connection.execute("SELECT count(*) FROM conversations").fetchone() == (1,)
    reopened.close()


def test_unknown_cancelled_delivery_survives_failed_physical_close(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = app_root(tmp_path)
    entered, release = Event(), Event()
    active = False
    close_failures = 1
    inserts = 0
    real_connect = sqlite3.connect

    class LostAckAndClose(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            nonlocal inserts
            if active and sql.startswith("INSERT INTO conversations"):
                inserts += 1
            return super().execute(sql, *args, **kwargs)

        def commit(self):
            if active:
                super().commit()
                raise sqlite3.OperationalError("commit acknowledgement lost")
            return super().commit()

        def close(self):
            nonlocal close_failures
            if active and close_failures:
                close_failures -= 1
                raise OSError("physical close unavailable")
            return super().close()

    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=LostAckAndClose, **kwargs))

    def hook(event: str) -> None:
        if event == "before_create_commit":
            entered.set()
            assert release.wait(10)

    owner = start(app, _test_hook=hook)
    value = command(owner)
    active = True
    submitted = owner.create_conversation(value)
    assert entered.wait(10)
    assert submitted.future.cancel()
    assert submit(owner, value).reason is Reason.DUPLICATE_UNRESOLVED
    release.set()
    with pytest.raises(RuntimeError, match="physical close failed"):
        owner.close()
    assert owner.phase is StoragePhase.CLOSING
    assert owner._thread.isRunning() and owner in storage._active_stores
    assert owner.create_attempt_status(submitted.attempt_id) == (
        AttemptState.DELIVERY_SETTLED, Reason.RESULT_DELIVERY_FAILED)
    receipt = owner.collect_create_result(submitted.attempt_id)
    assert (receipt.attempt_durability, receipt.stage, receipt.reason) == (
        Durability.UNKNOWN, WriteStage.COMMIT_ATTEMPTED, Reason.COMMIT_UNKNOWN)
    assert inserts == 1
    assert row(app) is not None
    owner.close()
    assert owner.phase is StoragePhase.CLOSED
    assert receipt.attempt_durability is Durability.UNKNOWN


def _unknown_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                   *, committed: bool) -> tuple[Path, ConversationStore, CreateConversationCommand, object]:
    app = app_root(tmp_path)
    active = False
    once = False
    real_connect = sqlite3.connect

    class AmbiguousConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            nonlocal once
            if active and not committed and not once and sql.startswith("INSERT INTO conversations"):
                once = True
                raise sqlite3.OperationalError("insert failed")
            return super().execute(sql, *args, **kwargs)

        def rollback(self):
            nonlocal once
            if active and not committed and once and self.in_transaction:
                once = False
                raise sqlite3.OperationalError("rollback unconfirmed")
            return super().rollback()

        def commit(self):
            nonlocal once
            if active and committed and not once:
                once = True
                super().commit()
                raise sqlite3.OperationalError("commit acknowledgement lost")
            return super().commit()

    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=AmbiguousConnection, **kwargs))
    owner = start(app)
    value = command(owner)
    active = True
    unknown = submit(owner, value)
    assert unknown.attempt_durability is Durability.UNKNOWN
    assert owner.phase is StoragePhase.FAILED
    assert submit(owner, value).reason is Reason.ADMISSION_CLOSED
    owner.close()
    active = False
    return app, owner, value, unknown


def test_unknown_reconciliation_matches_durable_row_and_does_not_rewrite_receipt(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, prior, value, unknown = _unknown_owner(tmp_path, monkeypatch, committed=True)
    baseline = row(app)
    reopened = start(app)
    observed = reopened.reconcile_unknown_create(value, prior, unknown).result(10)
    assert (observed.create_evidence, observed.interpretation, observed.observed_state) == (
        Evidence.CONFIRMED, Interpretation.EXACT_PRIOR_COMMIT, ObservedState.LIVE)
    assert observed.attempt_durability is Durability.NOT_COMMITTED
    assert unknown.attempt_durability is Durability.UNKNOWN
    assert row(app) == baseline
    reopened.close()


@pytest.mark.parametrize("finding", ["absent", "conflict", "unsafe"])
def test_unknown_reconciliation_absence_conflict_or_unsafe(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, finding: str) -> None:
    app, prior, value, unknown = _unknown_owner(tmp_path, monkeypatch, committed=False)
    assert row(app) is None
    if finding != "absent":
        with sqlite3.connect(db(app)) as connection:
            connection.execute("INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                               (CID.value, "other", "title", "LIVE", 123, 123, 1, 1, 1,
                                None, None, None))
            if finding == "unsafe":
                connection.execute("PRAGMA ignore_check_constraints=ON")
                connection.execute("UPDATE conversations SET revision=0 WHERE conversation_id=?", (CID.value,))
    before = db(app).read_bytes()
    reopened = ConversationStore(app_root=app)
    startup = reopened.start().result(10)
    if finding == "unsafe":
        assert not startup.ready
        observed = reopened.reconcile_unknown_create(value, prior, unknown).result(10)
        assert (observed.create_evidence, observed.interpretation, observed.observed_state) == (
            Evidence.UNDETERMINED, Interpretation.UNRESOLVED, ObservedState.NOT_OBSERVED)
    else:
        assert startup.ready
        observed = reopened.reconcile_unknown_create(value, prior, unknown).result(10)
        assert (observed.create_evidence, observed.interpretation, observed.observed_state) == (
            (Evidence.ABSENT_AT_OBSERVATION, Interpretation.ABSENCE_CONFIRMED, ObservedState.ABSENT)
            if finding == "absent" else
            (Evidence.IDENTITY_CONFLICT, Interpretation.CONFLICT, ObservedState.LIVE))
    assert db(app).read_bytes() == before
    assert unknown.attempt_durability is Durability.UNKNOWN
    reopened.close()


def test_reconciliation_requires_physical_settlement(tmp_path: Path) -> None:
    app = app_root(tmp_path)
    owner = start(app)
    value = command(owner)
    fake = storage._receipt(value, owner.owner_session_id, "f" * 32,
                            Durability.UNKNOWN, Evidence.UNDETERMINED,
                            Interpretation.UNRESOLVED, ObservedState.NOT_OBSERVED,
                            Reason.COMMIT_UNKNOWN, WriteStage.COMMIT_ATTEMPTED)
    other = ConversationStore(app_root=app)
    with pytest.raises(RuntimeError, match="physically settled"):
        other.reconcile_unknown_create(value, owner, fake)
    owner.close()


def test_unknown_incident_rejects_queued_business_create(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = app_root(tmp_path)
    entered, release = Event(), Event()
    active = False
    real_connect = sqlite3.connect
    class LostCommitAck(sqlite3.Connection):
        def commit(self):
            if active:
                super().commit()
                raise sqlite3.OperationalError("commit outcome uncertain")
            return super().commit()
    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=LostCommitAck, **kwargs))
    def hook(event: str) -> None:
        if event == "before_create_commit":
            entered.set()
            assert release.wait(10)
    owner = start(app, _test_hook=hook)
    active = True
    first = owner.create_conversation(command(owner))
    assert entered.wait(10)
    queued = owner.create_conversation(command(owner, cid=CID2))
    release.set()
    assert first.future.result(10).attempt_durability is Durability.UNKNOWN
    second = queued.future.result(10)
    assert (second.attempt_durability, second.interpretation, second.reason) == (
        Durability.NOT_COMMITTED, Interpretation.REJECTED, Reason.RECOVERY_REQUIRED)
    owner.close()
    assert row(app, CID2) is None


def test_cancelled_reconciliation_cannot_strand_queued_create_during_incident(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, prior, original, unknown = _unknown_owner(tmp_path, monkeypatch, committed=False)
    monkeypatch.undo()
    entered, release = Event(), Event()
    active = False
    real_connect = sqlite3.connect
    class LostCommitAck(sqlite3.Connection):
        def commit(self):
            if active:
                super().commit()
                raise sqlite3.OperationalError("commit outcome uncertain")
            return super().commit()
    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=LostCommitAck, **kwargs))
    def hook(event: str) -> None:
        if event == "before_create_commit":
            entered.set()
            assert release.wait(10)
    owner = start(app, _test_hook=hook)
    active = True
    first = owner.create_conversation(command(owner, cid=CID2))
    assert entered.wait(10)
    inspection = owner.reconcile_unknown_create(original, prior, unknown)
    assert inspection.cancel()
    later = owner.create_conversation(command(owner, cid=ConversationId("c" * 32)))
    release.set()
    assert first.future.result(10).attempt_durability is Durability.UNKNOWN
    assert later.future.result(10).reason is Reason.RECOVERY_REQUIRED
    owner.close()
    assert owner.phase is StoragePhase.CLOSED


def test_duplicate_logical_create_is_rejected_while_first_unretired(tmp_path: Path) -> None:
    app = app_root(tmp_path)
    entered, release = Event(), Event()
    def hook(event: str) -> None:
        if event == "before_create_insert":
            entered.set()
            assert release.wait(10)
    owner = start(app, _test_hook=hook)
    value = command(owner)
    first = owner.create_conversation(value)
    assert entered.wait(10)
    for duplicate in (value, command(owner, character="other")):
        rejected = owner.create_conversation(duplicate).future.result(10)
        assert (rejected.attempt_durability, rejected.interpretation, rejected.reason) == (
            Durability.NOT_COMMITTED, Interpretation.REJECTED, Reason.DUPLICATE_UNRESOLVED)
    release.set()
    assert first.future.result(10).interpretation is Interpretation.NEW_COMMIT
    assert row(app)[1] == "character"
    assert owner._create_attempts == {} and owner._create_by_logical == {}
    owner.close()


def test_close_drains_queued_create_and_active_transaction(tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    app = app_root(tmp_path)
    entered, release, closing = Event(), Event(), Event()
    original = storage._history
    def held_history(*args):
        entered.set()
        assert release.wait(10)
        return original(*args)
    monkeypatch.setattr(storage, "_history", held_history)
    owner = start(app)
    value = command(owner)
    read = owner.read_context_history(CID, before_turn_seq=1)
    assert entered.wait(10)
    created = owner.create_conversation(value)
    owner._hook = lambda event: closing.set() if event == "closing_admitted" else None
    closer = Thread(target=owner.close)
    closer.start()
    assert closing.wait(10) and owner.phase is StoragePhase.CLOSING
    release.set()
    assert read.result(10) == ()
    assert created.future.result(10).attempt_durability is Durability.COMMITTED
    closer.join(10)
    assert not closer.is_alive() and owner.phase is StoragePhase.CLOSED
    assert row(app) is not None

    app2 = app_root(tmp_path, "second")
    entered.clear(); release.clear(); closing.clear()
    def hook(event: str) -> None:
        if event == "before_create_commit":
            entered.set()
            assert release.wait(10)
        if event == "closing_admitted":
            closing.set()
    owner = start(app2, _test_hook=hook)
    created = owner.create_conversation(command(owner))
    assert entered.wait(10)
    closer = Thread(target=owner.close)
    closer.start()
    assert closing.wait(10) and owner.phase is StoragePhase.CLOSING
    release.set()
    assert created.future.result(10).attempt_durability is Durability.COMMITTED
    closer.join(10)
    assert not closer.is_alive() and owner.phase is StoragePhase.CLOSED


def test_close_waits_for_delivery_after_commit(tmp_path: Path) -> None:
    app = app_root(tmp_path)
    entered, release, closing = Event(), Event(), Event()
    def hook(event: str) -> None:
        if event == "create_delivery_pending":
            entered.set()
            assert release.wait(10)
        if event == "closing_admitted":
            closing.set()
    owner = start(app, _test_hook=hook)
    value = command(owner)
    created = owner.create_conversation(value)
    assert entered.wait(10)
    assert owner.create_attempt_status(created.attempt_id)[0] is AttemptState.DELIVERY_PENDING
    closer = Thread(target=owner.close)
    closer.start()
    assert closing.wait(10) and closer.is_alive()
    assert row(app) is not None
    release.set()
    assert created.future.result(10).attempt_durability is Durability.COMMITTED
    closer.join(10)
    assert not closer.is_alive() and owner.phase is StoragePhase.CLOSED
    assert owner._create_attempts == {}


@pytest.mark.parametrize("delivery_fault", ["cancel", "hook", "future"])
def test_durable_result_held_when_public_delivery_fails(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivery_fault: str) -> None:
    app = app_root(tmp_path)
    entered, release = Event(), Event()
    def hook(event: str) -> None:
        if event == "before_create_insert":
            entered.set()
            assert release.wait(10)
        if delivery_fault == "hook" and event == "create_result_held":
            raise RuntimeError("injected holding-to-delivery failure")
    owner = start(app, _test_hook=hook)
    created = owner.create_conversation(command(owner))
    assert entered.wait(10)
    if delivery_fault == "cancel":
        assert created.future.cancel()
    elif delivery_fault == "future":
        monkeypatch.setattr(created.future, "set_result",
                            lambda result: (_ for _ in ()).throw(RuntimeError("delivery failed")))
    release.set()
    with pytest.raises(RuntimeError, match="result delivery pending"):
        owner.close()
    assert owner.phase is StoragePhase.CLOSING
    assert owner.create_attempt_status(created.attempt_id) == (
        AttemptState.DELIVERY_SETTLED, Reason.RESULT_DELIVERY_FAILED)
    receipt = owner.collect_create_result(created.attempt_id)
    assert receipt.attempt_durability is Durability.COMMITTED
    assert receipt.reason is Reason.NEW_COMMIT
    assert owner._create_attempts == {}
    owner.close()
    assert row(app) is not None


def test_result_holder_fault_keeps_confirmed_commit(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = app_root(tmp_path)
    owner = start(app)
    monkeypatch.setattr(owner, "_hold_create_result",
                        lambda *args: (_ for _ in ()).throw(RuntimeError("holder fault")))
    receipt = submit(owner, command(owner))
    assert receipt.attempt_durability is Durability.COMMITTED
    assert receipt.reason is Reason.NEW_COMMIT
    assert owner.phase is StoragePhase.FAILED
    assert owner._create_attempts == {}
    owner.close()
    assert row(app) is not None


def test_callback_failure_does_not_change_committed_result(tmp_path: Path) -> None:
    app = app_root(tmp_path)
    entered, release = Event(), Event()
    def hook(event: str) -> None:
        if event == "before_create_insert":
            entered.set()
            assert release.wait(10)
    owner = start(app, _test_hook=hook)
    created = owner.create_conversation(command(owner))
    assert entered.wait(10)
    callback_called = Event()
    def broken_callback(future: Future) -> None:
        callback_called.set()
        raise RuntimeError("callback fault")
    created.future.add_done_callback(broken_callback)
    release.set()
    assert created.future.result(10).attempt_durability is Durability.COMMITTED
    assert callback_called.wait(10)
    owner.close()
    assert owner._create_attempts == {}


def test_dropped_future_does_not_erase_result_responsibility(tmp_path: Path) -> None:
    app = app_root(tmp_path)
    owner = start(app)
    value = command(owner)
    submitted = owner.create_conversation(value)
    attempt_id = submitted.attempt_id
    del submitted
    with pytest.raises(RuntimeError, match="result delivery pending"):
        owner.close()
    assert owner.pending_create_results() == (attempt_id,)
    assert owner.create_attempt_status(attempt_id) == (AttemptState.DELIVERY_SETTLED, None)
    duplicate = owner.create_conversation(value).future.result(10)
    assert duplicate.reason is Reason.ADMISSION_CLOSED
    assert owner.collect_create_result(attempt_id).attempt_durability is Durability.COMMITTED
    assert owner.pending_create_results() == ()
    owner.close()


def test_connection_close_failure_after_create_retains_owner(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = app_root(tmp_path)
    real_connect = sqlite3.connect
    remaining = 1
    close_threads: list[int] = []
    class FailingClose(sqlite3.Connection):
        def close(self):
            nonlocal remaining
            close_threads.append(get_ident())
            if remaining:
                remaining -= 1
                raise OSError("injected physical close failure")
            return super().close()
    monkeypatch.setattr(storage.sqlite3, "connect",
                        lambda *args, **kwargs: real_connect(*args, factory=FailingClose, **kwargs))
    owner = start(app)
    assert submit(owner, command(owner)).attempt_durability is Durability.COMMITTED
    with pytest.raises(RuntimeError, match="physical close failed"):
        owner.close()
    assert owner.phase is StoragePhase.CLOSING
    assert owner._thread.isRunning() and owner in storage._active_stores
    blocked = ConversationStore(app_root=app)
    assert not blocked.start().result(10).ready
    blocked.close()
    owner.close()
    assert owner.phase is StoragePhase.CLOSED
    assert len(set(close_threads)) == 1 and close_threads[0] != get_ident()


def close_and_assert_returned(owner: ConversationStore) -> None:
    owner.close()
    assert owner.observe().physically_closed
    assert owner._thread is not None and owner._thread.wait(0)
    assert not owner._thread.isRunning()


def test_existing_writable_reopen_is_create_prohibited_and_verified_first(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = app_root(tmp_path)
    first = ConversationStore(app_root=app)
    try:
        assert first.start().result(10).ready
    finally:
        close_and_assert_returned(first)
    opened: list[bool] = []
    verifications: list[bool] = []
    real_connect = storage._connect
    real_verify = schema_v2.verify
    def verify(connection, store_id, *, read_only=False):
        real_verify(connection, store_id, read_only=read_only)
        verifications.append(read_only)
    def tracked_connect(target, *, fresh, writable_existing=False):
        if writable_existing:
            assert verifications == [True]
        opened.append(writable_existing)
        return real_connect(target, fresh=fresh, writable_existing=writable_existing)
    monkeypatch.setattr(schema_v2, "verify", verify)
    monkeypatch.setattr(storage, "_connect", tracked_connect)
    owner = ConversationStore(app_root=app)
    try:
        assert owner.start().result(10).ready
        assert owner.phase is StoragePhase.READY
        assert verifications == [True, False]
        assert opened == [False, True]
        assert submit(owner, command(owner)).attempt_durability is Durability.COMMITTED
    finally:
        close_and_assert_returned(owner)
    db(app).unlink()
    target = storage._resolve_target(app)
    with pytest.raises(sqlite3.OperationalError):
        real_connect(target, fresh=False, writable_existing=True)
    assert not db(app).exists()
    missing = ConversationStore(app_root=app)
    try:
        assert not missing.start().result(10).ready
    finally:
        close_and_assert_returned(missing)
    assert not db(app).exists()


@pytest.mark.parametrize("schema_version", [1, 2])
def test_existing_verification_failure_never_opens_writable(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, schema_version: int) -> None:
    app = app_root(tmp_path)
    if schema_version == 1:
        # Frozen v1 fixture: normal reopening must still use the v1 verifier.
        app.mkdir()
        (app / "conversations").mkdir()
        target = storage._resolve_target(app)
        store_id = uuid4().hex
        storage._publish_intent(target, uuid4().hex, store_id)
        with sqlite3.connect(db(app), isolation_level=None) as connection:
            schema.configure(connection)
            schema.bootstrap(connection, store_id)
    else:
        first = ConversationStore(app_root=app)
        try:
            assert first.start().result(10).ready
        finally:
            close_and_assert_returned(first)
    opened: list[bool] = []
    verifications: list[tuple[int, bool]] = []
    real_connect = storage._connect
    def tracked_connect(target, *, fresh, writable_existing=False):
        opened.append(writable_existing)
        return real_connect(target, fresh=fresh, writable_existing=writable_existing)
    monkeypatch.setattr(storage, "_connect", tracked_connect)
    def fail_verification(connection, store_id, *, read_only=False):
        verifications.append((connection.execute("PRAGMA user_version").fetchone()[0], read_only))
        raise schema.StoreVerificationError("injected")
    monkeypatch.setattr(schema if schema_version == 1 else schema_v2,
                        "verify", fail_verification)
    owner = ConversationStore(app_root=app)
    try:
        assert not owner.start().result(10).ready
        assert owner.phase is not StoragePhase.READY
        assert verifications == [(schema_version, True)]
        assert opened == [False]
        rejected = owner.create_conversation(
            CreateConversationCommand("a" * 32, CID, "character", 123)).future.result(10)
        assert rejected.interpretation is Interpretation.REJECTED
        assert rejected.reason is Reason.ADMISSION_CLOSED
        assert rejected.attempt_durability is Durability.NOT_COMMITTED
    finally:
        close_and_assert_returned(owner)


def test_verification_connection_close_failure_never_opens_writable(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = app_root(tmp_path)
    start(app).close()
    real_connect = sqlite3.connect
    opened: list[str] = []
    failed = False
    class VerificationConnection(sqlite3.Connection):
        def close(self):
            nonlocal failed
            if not failed:
                failed = True
                raise OSError("verification close failed")
            return super().close()
    def connect(path, *args, **kwargs):
        opened.append(path)
        return real_connect(path, *args, factory=VerificationConnection, **kwargs)
    monkeypatch.setattr(storage.sqlite3, "connect", connect)
    owner = ConversationStore(app_root=app)
    result = owner.start().result(10)
    assert not result.ready
    owner.close()
    assert len(opened) == 1 and opened[0].endswith("?mode=ro")
    assert failed


@pytest.mark.parametrize("fault", ["binding", "ownership"])
def test_binding_or_ownership_loss_blocks_writable_reopen(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    app = app_root(tmp_path)
    start(app).close()
    opened: list[bool] = []
    real_connect = storage._connect
    def tracked_connect(target, *, fresh, writable_existing=False):
        opened.append(writable_existing)
        return real_connect(target, fresh=fresh, writable_existing=writable_existing)
    monkeypatch.setattr(storage, "_connect", tracked_connect)
    lost = False
    real_check = storage._ExclusiveOwner.check
    def check(self):
        if lost:
            raise storage._AdmissionFailure(Admission.RECOVERY_BLOCKED, "injected ownership loss")
        return real_check(self)
    monkeypatch.setattr(storage._ExclusiveOwner, "check", check)
    def hook(event: str) -> None:
        nonlocal lost
        if event == "after_existing_verification":
            if fault == "binding":
                (app.parent / ".PuellaPartner.conversations.intent.v1").write_bytes(b"changed")
            else:
                lost = True
    owner = ConversationStore(app_root=app, _test_hook=hook)
    assert not owner.start().result(10).ready
    owner.close()
    assert opened == [False]


def test_existing_reopen_has_one_owner_thread_connection(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = app_root(tmp_path)
    start(app).close()
    real_connect = sqlite3.connect
    live = 0
    maximum = 0
    events: list[tuple[str, int]] = []
    modes: list[str] = []
    class Tracked(sqlite3.Connection):
        def execute(self, *args, **kwargs):
            events.append(("use", get_ident()))
            return super().execute(*args, **kwargs)
        def close(self):
            nonlocal live
            events.append(("close", get_ident()))
            result = super().close()
            live -= 1
            return result
    def connect(path, *args, **kwargs):
        nonlocal live, maximum
        events.append(("create", get_ident()))
        modes.append(path.split("?mode=")[-1])
        live += 1
        maximum = max(maximum, live)
        return real_connect(path, *args, factory=Tracked, **kwargs)
    monkeypatch.setattr(storage.sqlite3, "connect", connect)
    owner = start(app)
    assert submit(owner, command(owner)).attempt_durability is Durability.COMMITTED
    owner.close()
    assert modes == ["ro", "rw"]
    assert live == 0 and maximum == 1
    assert {kind for kind, _ in events} == {"create", "use", "close"}
    assert len({thread_id for _, thread_id in events}) == 1
    assert events[0][1] != get_ident()
