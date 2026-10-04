"""C1C-T terminal writes and physical boundaries in synthetic local stores."""

from dataclasses import FrozenInstanceError, fields, replace
from hashlib import sha256
from pathlib import Path
import sqlite3
from threading import Event, Thread, get_ident

import pytest

from app.models.conversation import Conversation, ConversationId, ConversationState, Turn, TurnId, TurnState
from app.models.chat_context import build_recent_pairs_context
from app.models.conversation_create import AttemptDurability as D, AttemptState, CreateConversationCommand, WriteStage
from app.models.conversation_initial import InitialTurnCommand, ParentObservation, TurnObservation
from app.models.conversation_terminal import (
    TerminalEvidence as E, TerminalInterpretation as I, TerminalReason as R, TerminalTurnCommand,
)
from app.services import conversation_schema as schema, conversation_store as storage
from app.services.conversation_store import Admission, ConversationStore, StoragePhase


CID, CID2 = ConversationId("a" * 32), ConversationId("b" * 32)
TID, TID2 = TurnId("c" * 32), TurnId("d" * 32)
OP, DIGEST, MAX = "e" * 32, "f" * 64, 2**63 - 1


def database(app):
    return app / "conversations" / "conversations.sqlite3"


def start(app, **kwargs):
    owner = ConversationStore(app_root=app, **kwargs)
    assert owner.start().result(10).ready
    return owner


def prepare(owner, cid=CID, tid=TID):
    owner.create_conversation(CreateConversationCommand(owner.store_id, cid, "character", 100)).future.result(10)
    initial = InitialTurnCommand(owner.store_id, cid, "character", tid, 101,
                                 "synthetic user", 14, "recent-pairs-v1", "1" * 64)
    submitted = owner.write_initial_turn(initial)
    result = submitted.future.result(10)
    owner.collect_initial_history_input(submitted.attempt_id)
    return initial, result


def command(owner, state=TurnState.SUCCEEDED, reason=None, digest=DIGEST):
    text = " 完全な応答 \né " if state is TurnState.SUCCEEDED else None
    return TerminalTurnCommand(owner.store_id, CID, "character", TID, OP, state, 200,
                               reason, text, len(text.encode("utf-8")) if text else None, digest)


def rows(app):
    with sqlite3.connect(database(app)) as connection:
        return (connection.execute("SELECT * FROM conversations ORDER BY conversation_id").fetchall(),
                connection.execute("SELECT * FROM turns ORDER BY turn_id").fetchall())


def submit(owner, value):
    return owner.write_terminal_turn(value).future.result(10)


@pytest.fixture
def prepared(tmp_path):
    app = tmp_path / "PuellaPartner"
    owner = start(app)
    initial, original = prepare(owner)
    try:
        yield app, owner, initial, original
    finally:
        # Always physically finish the synthetic owner, including RED assertions.
        try:
            owner.close()
        except RuntimeError:
            for aid in owner.pending_terminal_results():
                owner.collect_terminal_result(aid)
            owner.close()


@pytest.mark.parametrize("state,reason", [(TurnState.SUCCEEDED, None)] + [
    (TurnState(state), code) for state, codes in schema.REASON_CODES.items() for code in codes
])
def test_all_terminal_states_and_v1_reasons_are_atomic(prepared, monkeypatch, state, reason):
    app, owner, initial, original = prepared
    before = rows(app)
    monkeypatch.setattr(storage, "time_ns", lambda: 50_000)  # rollback of wall clock
    value = command(owner, state, reason)
    result = submit(owner, value)
    assert (result.receipt.attempt_durability, result.receipt.terminal_evidence,
            result.receipt.interpretation, result.receipt.stage) == (
                D.COMMITTED, E.CONFIRMED, I.NEW_COMMIT, WriteStage.COMMIT_CONFIRMED)
    after = rows(app)
    parent, turn = after[0][0], after[1][0]
    assert parent[6] == before[0][0][6] + 1
    assert parent[5] == before[0][0][5]
    assert parent[:5] == before[0][0][:5] and parent[7:] == before[0][0][7:]
    assert turn[:3] == before[1][0][:3] and turn[4:6] == before[1][0][4:6]
    assert turn[3] == state.value and turn[8:] == (101, 200, OP, reason, "recent-pairs-v1", "1" * 64, DIGEST)
    assert (turn[6], turn[7]) == (value.assistant_text, value.assistant_utf8_bytes)
    assert result.observation.turn is TurnObservation(state.value)
    replay = submit(owner, value)
    assert (replay.receipt.attempt_durability, replay.receipt.terminal_evidence,
            replay.receipt.interpretation, replay.receipt.reason) == (
                D.NOT_COMMITTED, E.CONFIRMED, I.EXACT_PRIOR_COMMIT, R.EXACT_REPLAY)
    assert rows(app) == after
    initial_replay = owner.write_initial_turn(initial).future.result(10)
    assert initial_replay.observation.turn is TurnObservation(state.value)
    assert initial_replay.history_input is None and original.history_input.snapshot_revision == 2
    assert rows(app) == after


@pytest.mark.parametrize("field,value", [
    ("expected_store_id", "bad"), ("conversation_id", "a" * 32), ("turn_id", "c" * 32),
    ("character_id", ""), ("character_id", "\ud800"), ("terminal_op_id", "A" * 32),
    ("terminal_state", TurnState.PENDING), ("terminal_state", "SUCCEEDED"),
    ("terminal_at_us", True), ("terminal_at_us", -1), ("terminal_at_us", MAX + 1),
    ("assistant_text", ""), ("assistant_text", "\ud800"), ("assistant_utf8_bytes", True),
    ("assistant_utf8_bytes", 1), ("reason_code", "provider_error"), ("context_sha256", "F" * 64),
    ("kind", "TERMINAL_TURN"),
])
def test_invalid_command_is_typed_and_mutation_free(prepared, field, value):
    app, owner, *_ = prepared
    before = rows(app)
    result = submit(owner, replace(command(owner), **{field: value}))
    assert result.receipt.reason is R.INVALID_COMMAND and result.receipt.stage is WriteStage.ADMISSION
    assert rows(app) == before


@pytest.mark.parametrize("state,reason,text,byte_count", [
    (TurnState.CANCELLED, None, None, None), (TurnState.FAILED, "user_cancelled", None, None),
    (TurnState.INTERRUPTED, " app_shutdown", None, None), (TurnState.REJECTED, "PREPARATION_FAILED", None, None),
    (TurnState.CANCELLED, "user_cancelled", "partial", 7),
    (TurnState.FAILED, "provider_error", None, 0),
])
def test_non_success_payload_domain(prepared, state, reason, text, byte_count):
    app, owner, *_ = prepared
    before = rows(app)
    value = replace(command(owner, state, reason), assistant_text=text, assistant_utf8_bytes=byte_count)
    assert submit(owner, value).receipt.reason is R.INVALID_COMMAND
    assert rows(app) == before


@pytest.mark.parametrize("state,reason", [(TurnState.SUCCEEDED, None), (TurnState.FAILED, "provider_error")])
def test_new_digest_requirement_does_not_reclassify_legacy_replay(prepared, state, reason):
    app, owner, *_ = prepared
    value = command(owner, state, reason, digest=None)
    before = rows(app)
    assert submit(owner, value).receipt.reason is R.INVALID_COMMAND
    assert rows(app) == before
    with sqlite3.connect(database(app)) as connection:
        connection.execute("UPDATE turns SET status=?, assistant_text=?, assistant_utf8_bytes=?, "
                           "terminal_at_us=?, terminal_op_id=?, reason_code=? WHERE turn_id=?",
                           (state.value, value.assistant_text, value.assistant_utf8_bytes, 200, OP, reason, TID.value))
    legacy = rows(app)
    assert submit(owner, value).receipt.reason is R.EXACT_REPLAY
    assert rows(app) == legacy


@pytest.mark.parametrize("state,reason", [
    (TurnState.CANCELLED, "user_cancelled"), (TurnState.INTERRUPTED, "app_shutdown"),
    (TurnState.REJECTED, "preparation_failed")])
def test_optional_digest_before_snapshot_and_existing_pending_binding(prepared, state, reason):
    app, owner, *_ = prepared
    value = command(owner, state, reason, digest=None)
    with sqlite3.connect(database(app)) as connection:
        connection.execute("UPDATE turns SET context_sha256=? WHERE turn_id=?", (DIGEST, TID.value))
    before = rows(app)
    assert submit(owner, value).receipt.reason is R.INVALID_COMMAND
    assert submit(owner, replace(value, context_sha256="2" * 64)).receipt.reason is R.INVALID_COMMAND
    assert rows(app) == before
    assert submit(owner, replace(value, context_sha256=DIGEST)).receipt.attempt_durability is D.COMMITTED


@pytest.mark.parametrize("state,reason", [
    (TurnState.CANCELLED, "user_cancelled"), (TurnState.INTERRUPTED, "app_shutdown"),
    (TurnState.REJECTED, "initial_save_failed")])
def test_no_snapshot_digest_can_stay_null(prepared, state, reason):
    app, owner, *_ = prepared
    assert submit(owner, command(owner, state, reason, digest=None)).receipt.attempt_durability is D.COMMITTED
    assert rows(app)[1][0][14] is None


@pytest.mark.parametrize("field,value", [
    ("terminal_at_us", 201), ("assistant_text", "x"), ("context_sha256", None),
    ("context_sha256", "2" * 64), ("terminal_state", TurnState.FAILED),
])
def test_payload_conflict_never_changes_terminal(prepared, field, value):
    app, owner, *_ = prepared
    original = command(owner)
    submit(owner, original)
    variant = replace(original, **{field: value})
    if field == "assistant_text":
        variant = replace(variant, assistant_utf8_bytes=1)
    if field == "terminal_state":
        variant = replace(variant, reason_code="provider_error", assistant_text=None, assistant_utf8_bytes=None)
    before = rows(app)
    result = submit(owner, variant)
    assert result.receipt.reason is R.TERMINAL_PAYLOAD_CONFLICT
    assert result.receipt.terminal_evidence is E.OPERATION_CONFLICT
    assert rows(app) == before


def test_all_conflict_identities_are_distinct_and_store_wide(prepared):
    app, owner, *_ = prepared
    original = command(owner)
    submit(owner, original)
    prepare(owner, CID2, TID2)
    before = rows(app)
    assert submit(owner, replace(original, terminal_op_id="2" * 32)).receipt.reason is R.TERMINAL_DECISION_CONFLICT
    for variant in (replace(original, conversation_id=CID2, turn_id=TID2),
                    replace(original, turn_id=TID2), replace(original, character_id="other")):
        assert submit(owner, variant).receipt.reason is R.TERMINAL_OP_TARGET_CONFLICT
    assert rows(app) == before


@pytest.mark.parametrize("change,reason", [
    ("absent_parent", R.PARENT_ABSENT), ("absent_turn", R.TARGET_ABSENT),
    ("owner", R.OWNER_MISMATCH), ("deleted", R.PARENT_DELETED),
    ("timestamp", R.INVALID_COMMAND), ("revision", R.REVISION_EXHAUSTED),
])
def test_rejections_never_create_or_resurrect_turn(prepared, change, reason):
    app, owner, *_ = prepared
    value = command(owner)
    if change == "absent_parent": value = replace(value, conversation_id=CID2, turn_id=TID2)
    elif change == "absent_turn": value = replace(value, turn_id=TID2)
    elif change == "owner": value = replace(value, character_id="other")
    elif change == "timestamp": value = replace(value, terminal_at_us=100)
    else:
        with sqlite3.connect(database(app)) as connection:
            if change == "revision":
                connection.execute("UPDATE conversations SET revision=?", (MAX,))
            else:
                connection.execute("DELETE FROM turns")
                connection.execute("UPDATE conversations SET state='DELETED', title=NULL, deleted_at_us=300, delete_op_id=?",
                                   ("3" * 32,))
    before = rows(app)
    result = submit(owner, value)
    assert result.receipt.reason is reason and result.receipt.attempt_durability is D.NOT_COMMITTED
    assert result.receipt.terminal_evidence is E.UNDETERMINED
    assert rows(app) == before


def test_revision_exhaustion_still_allows_replay_and_conflict(prepared):
    app, owner, *_ = prepared
    value = command(owner)
    submit(owner, value)
    with sqlite3.connect(database(app)) as connection:
        connection.execute("UPDATE conversations SET revision=?, next_turn_seq=?", (MAX, MAX))
    before = rows(app)
    assert submit(owner, value).receipt.reason is R.EXACT_REPLAY
    assert submit(owner, replace(value, terminal_op_id="2" * 32)).receipt.reason is R.TERMINAL_DECISION_CONFLICT
    assert rows(app) == before


def test_receipt_is_immutable_detached_and_body_free(prepared):
    _, owner, *_ = prepared
    result = submit(owner, command(owner))
    assert {f.name for f in fields(result.receipt)}.isdisjoint(
        {"assistant_text", "user_text", "history_input", "revision", "snapshot_revision", "authority"})
    with pytest.raises(FrozenInstanceError): result.receipt.terminal_at_us = 201
    assert result.receipt.logical_identity == (result.receipt.kind, OP)
    assert result.receipt.owner_session_id == owner.owner_session_id


@pytest.mark.parametrize("fault,durability,stage,reason", [
    ("begin", D.NOT_COMMITTED, WriteStage.PRECHECK, R.SQLITE_PROVEN_NONCOMMIT),
    ("update", D.NOT_COMMITTED, WriteStage.TRANSACTION_ACTIVE, R.SQLITE_PROVEN_NONCOMMIT),
    ("parent", D.NOT_COMMITTED, WriteStage.MUTATION_APPLIED, R.SQLITE_PROVEN_NONCOMMIT),
    ("commit_before", D.NOT_COMMITTED, WriteStage.COMMIT_ATTEMPTED, R.SQLITE_PROVEN_NONCOMMIT),
    ("commit_after", D.UNKNOWN, WriteStage.COMMIT_ATTEMPTED, R.COMMIT_UNKNOWN),
    ("commit_rollback", D.UNKNOWN, WriteStage.COMMIT_ATTEMPTED, R.COMMIT_UNKNOWN),
    ("rollback", D.UNKNOWN, WriteStage.MUTATION_APPLIED, R.PHYSICAL_SETTLEMENT_FAILED),
])
def test_transaction_faults_never_partially_commit(tmp_path, monkeypatch, fault, durability, stage, reason):
    app = tmp_path / "PuellaPartner"
    connect = sqlite3.connect
    active, fired, rollback_failed = False, False, False

    class Fault(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            nonlocal fired
            if active and not fired and ((fault == "begin" and sql == "BEGIN IMMEDIATE")
                    or (fault == "update" and sql.startswith("UPDATE turns SET status"))
                    or (fault in ("parent", "rollback") and sql.startswith("UPDATE conversations SET revision"))):
                fired = True
                raise sqlite3.OperationalError("synthetic transaction fault")
            return super().execute(sql, *args, **kwargs)

        def commit(self):
            nonlocal fired
            if active and not fired and fault.startswith("commit_"):
                fired = True
                if fault == "commit_after": super().commit()
                if fault == "commit_rollback": super().rollback()
                raise sqlite3.OperationalError("synthetic commit fault")
            return super().commit()

        def rollback(self):
            nonlocal rollback_failed
            if active and fault == "rollback" and fired and self.in_transaction and not rollback_failed:
                rollback_failed = True
                raise sqlite3.OperationalError("synthetic rollback fault")
            return super().rollback()

    monkeypatch.setattr(storage.sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Fault, **kw))
    owner = start(app)
    prepare(owner)
    before = rows(app)
    active = True
    result = submit(owner, command(owner))
    assert (result.receipt.attempt_durability, result.receipt.stage, result.receipt.reason) == (durability, stage, reason)
    assert owner.phase is (StoragePhase.FAILED if durability is D.UNKNOWN else StoragePhase.READY)
    owner.close()
    after = rows(app)
    if fault == "commit_after":
        assert after[0][0][6] == before[0][0][6] + 1 and after[1][0][3] == "SUCCEEDED"
    else:
        assert after == before
    assert result.receipt.attempt_durability is durability


@pytest.mark.parametrize("allocation", ["reservation", "success", "error_result"])
def test_allocation_failure_keeps_accepted_completion_and_precommit_rollback(tmp_path, monkeypatch, allocation):
    app = tmp_path / "PuellaPartner"
    owner = start(app)
    prepare(owner)
    before = rows(app)
    real_result = storage._terminal_result
    calls = []

    def allocate(*args, **kwargs):
        calls.append(get_ident())
        if allocation == "reservation" or args[3] is D.COMMITTED or allocation == "error_result":
            raise MemoryError("synthetic result allocation fault")
        return real_result(*args, **kwargs)

    if allocation == "error_result":
        def hook(event):
            if event == "before_terminal_update":
                monkeypatch.setattr(storage, "_terminal_result", allocate)
                raise MemoryError("synthetic execution fault")
        owner._hook = hook
    else:
        monkeypatch.setattr(storage, "_terminal_result", allocate)
    submission = owner.write_terminal_turn(command(owner))
    if allocation == "reservation":
        with pytest.raises(MemoryError): submission.future.result(10)
        assert owner._terminal_attempts == {} and owner._write_admissions == {}
    else:
        result = submission.future.result(10)
        assert result.receipt.attempt_durability is D.NOT_COMMITTED
        assert result.receipt.stage in (WriteStage.TRANSACTION_ACTIVE, WriteStage.MUTATION_APPLIED)
    assert rows(app) == before
    monkeypatch.undo()
    owner.close()


def test_no_postcommit_result_allocation_and_delivery_failure_keeps_commit(prepared, monkeypatch):
    app, owner, *_ = prepared
    real_result = storage._terminal_result
    committed = False

    def allocate(*args, **kwargs):
        if committed: raise MemoryError("postcommit allocation forbidden")
        return real_result(*args, **kwargs)

    def hook(event):
        nonlocal committed
        if event == "terminal_delivery_pending":
            committed = True
            raise MemoryError("synthetic delivery failure")

    monkeypatch.setattr(storage, "_terminal_result", allocate)
    owner._hook = hook
    submitted = owner.write_terminal_turn(command(owner))
    owner.read_context_history(CID, before_turn_seq=1).result(10)
    assert not submitted.future.done()
    assert owner.terminal_attempt_status(submitted.attempt_id) == (AttemptState.DELIVERY_SETTLED, R.RESULT_DELIVERY_FAILED)
    result = owner.collect_terminal_result(submitted.attempt_id)
    assert result.receipt.attempt_durability is D.COMMITTED
    assert rows(app)[1][0][3] == "SUCCEEDED"


@pytest.mark.parametrize("observation", ["exact", "pending", "absent", "deleted", "payload", "decision", "op_target"])
def test_unknown_reconciliation_is_read_only_and_preserves_old_receipt(tmp_path, monkeypatch, observation):
    app = tmp_path / "PuellaPartner"
    connect = sqlite3.connect
    active, fired = False, False

    class LostAck(sqlite3.Connection):
        def commit(self):
            nonlocal fired
            if active and not fired:
                fired = True
                if observation in ("pending", "absent", "deleted"): super().rollback()
                else: super().commit()
                raise sqlite3.OperationalError("synthetic lost acknowledgement")
            return super().commit()

    monkeypatch.setattr(storage.sqlite3, "connect", lambda *a, **kw: connect(*a, factory=LostAck, **kw))
    owner = start(app)
    prepare(owner)
    prepare(owner, CID2, TID2)  # residual PENDING forces inspection-only
    value = command(owner)
    active = True
    unknown = submit(owner, value)
    assert unknown.receipt.attempt_durability is D.UNKNOWN
    owner.close()
    monkeypatch.undo()
    with sqlite3.connect(database(app)) as connection:
        if observation in ("absent", "deleted"):
            connection.execute("DELETE FROM turns WHERE turn_id=?", (TID.value,))
            if observation == "deleted":
                connection.execute("UPDATE conversations SET state='DELETED', title=NULL, deleted_at_us=300, delete_op_id=? "
                                   "WHERE conversation_id=?", ("2" * 32, CID.value))
        elif observation in ("payload", "decision", "op_target"):
            connection.execute("DROP TRIGGER trg_turn_identity")
            if observation == "payload":
                connection.execute("UPDATE turns SET assistant_text='other', assistant_utf8_bytes=5 WHERE turn_id=?", (TID.value,))
            else:
                connection.execute("UPDATE turns SET terminal_op_id=? WHERE turn_id=?", ("2" * 32, TID.value))
                if observation == "op_target":
                    connection.execute("UPDATE turns SET status='SUCCEEDED', assistant_text='other', assistant_utf8_bytes=5, "
                                       "terminal_at_us=200, terminal_op_id=? WHERE turn_id=?", (OP, TID2.value))
            connection.execute(schema.DDL["trg_turn_identity"])
    before = rows(app)
    image = database(app).read_bytes()
    threads, statements = [], []
    real_inspect = storage._inspect_terminal

    def inspect(connection, *args):
        threads.append(get_ident())
        connection.set_trace_callback(statements.append)
        try: return real_inspect(connection, *args)
        finally: connection.set_trace_callback(None)

    monkeypatch.setattr(storage, "_inspect_terminal", inspect)
    inspector = ConversationStore(app_root=app)
    if observation == "op_target":
        assert inspector.start().result(10).ready
    else:
        normal = ConversationStore(app_root=app)
        assert normal.start().result(10).admission is Admission.RECOVERY_REQUIRED
        normal.close()
        assert not inspector.start_terminal_inspection(owner, unknown.receipt).result(10).ready
        assert inspector.phase is StoragePhase.INSPECTION
        assert submit(inspector, value).receipt.reason is R.ADMISSION_CLOSED
    observed = inspector.reconcile_unknown_terminal(value, owner, unknown.receipt).result(10)
    expected = {
        "exact": (E.CONFIRMED, R.EXACT_REPLAY, TurnObservation.SUCCEEDED),
        "pending": (E.PENDING_AT_OBSERVATION, R.PENDING_OBSERVED, TurnObservation.PENDING),
        "absent": (E.ABSENT_AT_OBSERVATION, R.ABSENCE_CONFIRMED, TurnObservation.ABSENT),
        "deleted": (E.UNDETERMINED, R.PARENT_DELETED, TurnObservation.ABSENT),
        "payload": (E.OPERATION_CONFLICT, R.TERMINAL_PAYLOAD_CONFLICT, TurnObservation.SUCCEEDED),
        "decision": (E.OPERATION_CONFLICT, R.TERMINAL_DECISION_CONFLICT, TurnObservation.SUCCEEDED),
        "op_target": (E.OPERATION_CONFLICT, R.TERMINAL_OP_TARGET_CONFLICT, TurnObservation.SUCCEEDED),
    }[observation]
    assert (observed.receipt.terminal_evidence, observed.receipt.reason, observed.observation.turn) == expected
    assert observed.receipt.attempt_durability is D.NOT_COMMITTED
    assert unknown.receipt.attempt_durability is D.UNKNOWN
    assert threads and all(t != get_ident() for t in threads)
    assert statements and all(s.split()[0] in ("BEGIN", "SELECT", "ROLLBACK") for s in statements)
    assert rows(app) == before and database(app).read_bytes() == image
    with pytest.raises(storage.StorageEvidenceMismatch):
        inspector.reconcile_unknown_terminal(replace(value, assistant_text="other", assistant_utf8_bytes=5), owner, unknown.receipt)
    assert owner.turn_evidence_mismatch(unknown.receipt.attempt_id)
    with pytest.raises(storage.StorageEvidenceMismatch):
        inspector.reconcile_unknown_terminal(value, owner, unknown.receipt)
    assert rows(app) == before and database(app).read_bytes() == image
    inspector.close()


@pytest.mark.parametrize("corruption", ["target", "bound", "parent", "counter"])
def test_corrupt_domain_is_recovery_instead_of_conflict(prepared, corruption):
    app, owner, *_ = prepared
    value = command(owner)
    prepare(owner, CID2, TID2)
    with sqlite3.connect(database(app)) as connection:
        if corruption == "bound":
            connection.execute("UPDATE turns SET status='SUCCEEDED', assistant_text='reply', assistant_utf8_bytes=5, "
                               "terminal_at_us=200, terminal_op_id=? WHERE turn_id=?", (OP, TID2.value))
        connection.execute("PRAGMA ignore_check_constraints=ON")
        if corruption in ("target", "bound"):
            connection.execute("DROP TRIGGER trg_turn_identity")
            connection.execute("UPDATE turns SET user_utf8_bytes=1 WHERE turn_id=?",
                               (TID2.value if corruption == "bound" else TID.value,))
            connection.execute(schema.DDL["trg_turn_identity"])
        else:
            connection.execute("UPDATE conversations SET " + ("revision=0" if corruption == "parent" else "next_turn_seq=1")
                               + " WHERE conversation_id=?", (CID.value,))
    before = rows(app)
    result = submit(owner, value)
    assert result.receipt.reason is R.RECOVERY_REQUIRED
    assert result.receipt.terminal_evidence is E.UNDETERMINED
    assert owner.phase is StoragePhase.FAILED and rows(app) == before


def test_duplicate_ownership_fifo_decision_and_cancelled_future(prepared):
    app, owner, *_ = prepared
    entered, release = Event(), Event()

    def hook(event):
        if event == "before_terminal_update":
            entered.set()
            assert release.wait(10)

    owner._hook = hook
    value = command(owner)
    first = owner.write_terminal_turn(value)
    assert entered.wait(10)
    try:
        assert submit(owner, value).receipt.reason is R.DUPLICATE_UNRESOLVED
        second = owner.write_terminal_turn(replace(value, terminal_op_id="2" * 32))
        assert first.future.cancel()
    finally:
        release.set()
    assert second.future.result(10).receipt.reason is R.TERMINAL_DECISION_CONFLICT
    first_result = owner.collect_terminal_result(first.attempt_id)
    assert first_result.receipt.attempt_durability is D.COMMITTED
    assert rows(app)[0][0][6] == 3
    assert submit(owner, value).receipt.reason is R.EXACT_REPLAY


def test_close_failure_retains_same_qthread_and_exclusive_owner(tmp_path, monkeypatch):
    app = tmp_path / "PuellaPartner"
    connect = sqlite3.connect
    fail_close, close_threads = False, []

    class CloseFault(sqlite3.Connection):
        def close(self):
            nonlocal fail_close
            close_threads.append(get_ident())
            if fail_close:
                fail_close = False
                raise sqlite3.OperationalError("synthetic physical close fault")
            return super().close()

    monkeypatch.setattr(storage.sqlite3, "connect", lambda *a, **kw: connect(*a, factory=CloseFault, **kw))
    owner = start(app)
    prepare(owner)
    receipt = submit(owner, command(owner)).receipt
    fail_close = True
    with pytest.raises(RuntimeError, match="physical close failed"): owner.close()
    assert owner.phase is StoragePhase.CLOSING and not owner._physical_closed
    contender = ConversationStore(app_root=app)
    assert contender.start().result(10).admission is Admission.RECOVERY_BLOCKED
    contender.close()
    owner.close()
    assert receipt.attempt_durability is D.COMMITTED
    assert len(set(close_threads)) == 1 and close_threads[0] != get_ident()


def test_close_drains_accepted_terminal_but_waits_for_uncollected_result(prepared):
    app, owner, *_ = prepared
    entered, release, closing = Event(), Event(), Event()
    errors = []

    def hook(event):
        if event == "before_terminal_commit":
            entered.set()
            assert release.wait(10)
        if event == "closing_admitted": closing.set()

    owner._hook = hook
    first = owner.write_terminal_turn(command(owner))
    assert entered.wait(10)
    second = owner.write_terminal_turn(replace(command(owner), terminal_op_id="2" * 32))

    def close():
        try: owner.close()
        except RuntimeError as exc: errors.append(exc)

    closer = Thread(target=close)
    closer.start()
    try:
        assert closing.wait(10)
        assert submit(owner, command(owner)).receipt.reason is R.ADMISSION_CLOSED
    finally:
        release.set()
    closer.join(10)
    assert not closer.is_alive() and errors and "result delivery pending" in str(errors[0])
    assert owner._physical_closed
    assert first.future.result(10).receipt.attempt_durability is D.COMMITTED
    assert second.future.result(10).receipt.reason is R.TERMINAL_DECISION_CONFLICT
    owner.close()
    assert rows(app)[0][0][6] == 3


@pytest.mark.parametrize("now", [-1, MAX + 1, True])
def test_invalid_mutation_clock_is_rejected_before_dml(prepared, monkeypatch, now):
    app, owner, *_ = prepared
    before = rows(app)

    class Clock:
        def __floordiv__(self, other): return now

    monkeypatch.setattr(storage, "time_ns", Clock)
    assert submit(owner, command(owner)).receipt.reason is R.MUTATION_CLOCK_INVALID
    assert rows(app) == before


def test_mutation_clock_is_captured_once_separately_from_claim_time(prepared, monkeypatch):
    app, owner, *_ = prepared
    with sqlite3.connect(database(app)) as connection:
        connection.execute("UPDATE conversations SET updated_at_us=150")
    calls, sql_threads = [], []

    def clock():
        calls.append(get_ident())
        return 600_000

    real_execute = storage._execute_terminal

    def execute(*args, **kwargs):
        sql_threads.append(get_ident())
        return real_execute(*args, **kwargs)

    monkeypatch.setattr(storage, "time_ns", clock)
    monkeypatch.setattr(storage, "_execute_terminal", execute)
    value = replace(command(owner), terminal_at_us=MAX)
    assert submit(owner, value).receipt.terminal_at_us == MAX
    assert calls == sql_threads and calls[0] != get_ident()
    parent, turn = rows(app)
    assert parent[0][5] == 600 and turn[0][9] == MAX


def test_snapshot_digest_and_next_initial_history_keep_original_revision(tmp_path):
    app = tmp_path / "PuellaPartner"
    owner = start(app)
    owner.create_conversation(CreateConversationCommand(owner.store_id, CID, "character", 100)).future.result(10)
    instructions = "synthetic persona"
    initial = InitialTurnCommand(owner.store_id, CID, "character", TID, 101,
                                 "synthetic", 9, "recent-pairs-v1", sha256(instructions.encode()).hexdigest())
    first = owner.write_initial_turn(initial)
    result = first.future.result(10)
    history = owner.collect_initial_history_input(first.attempt_id)
    snapshot = build_recent_pairs_context(
        conversation=Conversation(CID, "character", ConversationState.LIVE),
        current_turn=Turn(TID, CID, history.turn_seq, TurnState.PENDING),
        current_user_text=initial.user_text, instructions=instructions,
        conversation_revision=history.snapshot_revision, persisted_turns=history.prior_turns)
    value = replace(command(owner), context_sha256=snapshot.context_sha256)
    submit(owner, value)
    assert rows(app)[1][0][14] == snapshot.context_sha256
    second = owner.write_initial_turn(replace(initial, turn_id=TID2))
    following = second.future.result(10)
    next_history = owner.collect_initial_history_input(second.attempt_id)
    assert history.snapshot_revision == snapshot.conversation_revision == 2
    assert next_history.snapshot_revision == 4 and next_history.history_upper_seq == 1
    assert len(next_history.prior_turns) == 1
    assert next_history.prior_turns[0].assistant_text == value.assistant_text
    assert following.receipt.confirmed_turn_seq == 2
    assert submit(owner, value).receipt.reason is R.EXACT_REPLAY
    owner.close()


def test_store_mismatch_does_not_observe_or_mutate_target(prepared):
    app, owner, *_ = prepared
    before = rows(app)
    result = submit(owner, replace(command(owner), expected_store_id="0" * 32))
    assert result.receipt.reason is R.STORE_ID_MISMATCH
    assert result.receipt.actual_store_id == owner.store_id
    assert result.observation.parent is ParentObservation.NOT_OBSERVED
    assert rows(app) == before


def test_incident_drains_mixed_accepted_jobs_without_result_allocation(prepared, monkeypatch):
    app, owner, *_ = prepared
    prepare(owner, CID2, TID2)
    before = rows(app)
    entered, release = Event(), Event()
    real_result = storage._terminal_result
    failed_allocations = []

    def broken_result(*args, **kwargs):
        failed_allocations.append(get_ident())
        raise MemoryError("synthetic post-admission result fault")

    def hook(event):
        if event == "before_terminal_commit":
            entered.set()
            assert release.wait(10)

    owner._hook = hook
    first = owner.write_terminal_turn(command(owner))
    assert entered.wait(10)
    try:
        second = owner.write_terminal_turn(replace(command(owner), conversation_id=CID2,
                                                  turn_id=TID2, terminal_op_id="2" * 32))
        initial = owner.write_initial_turn(InitialTurnCommand(owner.store_id, CID, "character", TurnId("3" * 32),
                                                             101, "synthetic", 9, "recent-pairs-v1", "1" * 64))
        create = owner.create_conversation(CreateConversationCommand(owner.store_id, ConversationId("4" * 32), "character", 100))
        monkeypatch.setattr(owner, "_hold_terminal_result", lambda *args: (_ for _ in ()).throw(MemoryError("holding fault")))
        monkeypatch.setattr(storage, "_terminal_result", broken_result)
        assert second.future.cancel()
    finally:
        release.set()
    assert first.future.result(10).receipt.attempt_durability is D.COMMITTED
    assert owner._settlement_attempt.wait(10)
    assert owner._thread.wait(10_000)
    unexecuted = owner.collect_terminal_result(second.attempt_id)
    assert unexecuted.receipt.reason is R.RECOVERY_REQUIRED
    assert unexecuted.receipt.attempt_durability is D.NOT_COMMITTED
    assert initial.future.result(10).receipt.attempt_durability is D.NOT_COMMITTED
    assert create.future.result(10).attempt_durability is D.NOT_COMMITTED
    assert not failed_allocations
    after = rows(app)
    assert len(after[0]) == len(before[0]) and len(after[1]) == len(before[1])
    assert after[1][0][3] == "SUCCEEDED" and after[1][1][3] == "PENDING"
    assert owner.phase is StoragePhase.FAILED
    monkeypatch.setattr(storage, "_terminal_result", real_result)
