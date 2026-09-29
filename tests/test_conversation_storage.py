"""C1A fault tests use only isolated Qt-shaped temporary app roots."""

from __future__ import annotations

from concurrent.futures import Future
from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import sqlite3
from threading import Event, Lock, Thread, get_ident

import pytest
from PySide6.QtCore import QCoreApplication

from app.models.conversation import ConversationId, TurnState
from app.services import conversation_schema as schema
from app.services import conversation_store as storage
from app.services.conversation_store import Admission, ConversationStore, StorageClosedError, StoragePhase


CID = "a" * 32
TID = "b" * 32
OP = "c" * 32
DIGEST = "d" * 64


def _root(tmp_path: Path) -> Path:
    return tmp_path / "PuellaPartner"


def _db(app: Path) -> Path:
    return app / "conversations" / "conversations.sqlite3"


def _intent(app: Path) -> Path:
    return app.parent / ".PuellaPartner.conversations.intent.v1"


def _start(app: Path, **kwargs) -> tuple[ConversationStore, storage.StartResult]:
    owner = ConversationStore(app_root=app, **kwargs)
    return owner, owner.start().result(10)


def _make(app: Path) -> None:
    owner, result = _start(app)
    assert result.ready
    owner.close()


def _conversation(connection: sqlite3.Connection, *, cid: str = CID, state: str = "LIVE",
                  next_seq: int = 2, delete_op: str | None = None) -> None:
    connection.execute("INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (cid, "character", "test" if state == "LIVE" else None, state,
                        1, 1, 1, 1, next_seq, None if state == "LIVE" else 2,
                        None, delete_op))


def _turn(connection: sqlite3.Connection, *, tid: str = TID, cid: str = CID, seq: int = 1,
          status: str = "SUCCEEDED", reason: str | None = None,
          assistant: str | None = "answer", op: str | None = OP,
          user: str = "question", assistant_bytes: int | None = None) -> None:
    if status != "SUCCEEDED":
        assistant = None
    if status == "PENDING":
        op = None
    connection.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (tid, cid, seq, status, user, len(user.encode()), assistant,
                        None if assistant is None else (assistant_bytes if assistant_bytes is not None else len(assistant.encode())), 1,
                        None if status == "PENDING" else 2, op, reason,
                        "recent-pairs-v1", DIGEST, None))


def test_fresh_existing_and_physical_close(tmp_path: Path) -> None:
    app = _root(tmp_path)
    owner = ConversationStore(app_root=app)
    assert owner.phase == StoragePhase.NOT_STARTED
    with pytest.raises(StorageClosedError):
        owner.read_context_history(ConversationId(CID), before_turn_seq=100)
    result = owner.start().result(10)
    assert result.ready and result.stages == (Admission.NEW_STORE_ALLOWED,
                                              Admission.CURRENT_BOOTSTRAP_CONTINUES)
    assert _intent(app).is_file() and _db(app).is_file()
    assert owner.read_context_history(ConversationId(CID), before_turn_seq=100).result(10) == ()
    with pytest.raises(RuntimeError):
        owner.start()
    owner.close()
    owner.close()
    assert owner.phase == StoragePhase.CLOSED
    with pytest.raises(StorageClosedError):
        owner.read_context_history(ConversationId(CID), before_turn_seq=100)
    reopened, result = _start(app)
    assert result.ready and result.admission == Admission.EXISTING_STORE
    reopened.close()


def test_close_before_start_and_no_import_side_effect(tmp_path: Path) -> None:
    app = _root(tmp_path)
    qt_application = QCoreApplication.instance()
    owner = ConversationStore(app_root=app)
    assert QCoreApplication.instance() is qt_application
    assert not app.exists() and not _intent(app).exists()
    owner.close()
    assert owner.phase == StoragePhase.CLOSED
    with pytest.raises(RuntimeError):
        owner.start()


@pytest.mark.parametrize("shape", ["empty_a", "known_unrelated"])
def test_existing_unrelated_a_can_initialize(tmp_path: Path, shape: str) -> None:
    app = _root(tmp_path)
    app.mkdir()
    fixture = app / "settings.fixture"
    if shape == "known_unrelated":
        fixture.write_bytes(b"unrelated-app-settings-v1")
    def classify(path: Path) -> bool:
        return path == fixture and path.is_file() and path.read_bytes() == b"unrelated-app-settings-v1"
    owner, result = _start(app, unrelated_app_data=classify)
    assert result.ready
    owner.close()
    assert fixture.exists() if shape == "known_unrelated" else not fixture.exists()


@pytest.mark.parametrize("shape", ["unknown_a", "empty_c", "valid_e_no_c", "partial_e", "zero_e",
                                  "bad_e", "wrong_target", "partial_p", "missing_p",
                                  "missing_c_p", "extra_c", "temp_e", "missing_h"])
def test_ambiguous_evidence_never_bootstraps(tmp_path: Path, shape: str) -> None:
    app = _root(tmp_path)
    if shape != "missing_h":
        if shape in {"valid_e_no_c", "partial_e", "zero_e", "bad_e", "wrong_target", "missing_c_p"}:
            _make(app)
            _db(app).unlink()
            (app / "conversations").rmdir()
            if shape == "partial_e":
                _intent(app).write_bytes(b"{")
            elif shape == "zero_e":
                _intent(app).write_bytes(b"")
            elif shape == "bad_e":
                _intent(app).write_bytes(b"bad")
            elif shape == "wrong_target":
                data = json.loads(_intent(app).read_text())
                data["target"] = "wrong"
                _intent(app).write_text(json.dumps(data))
        elif shape in {"partial_p", "missing_p", "extra_c"}:
            _make(app)
            if shape == "partial_p":
                _db(app).write_bytes(b"partial")
            elif shape == "missing_p":
                _db(app).unlink()
            else:
                (app / "conversations" / "recovery").mkdir()
        elif shape == "temp_e":
            (tmp_path / (_intent(app).name + ".tmp" )).write_bytes(b"partial")
        elif shape == "unknown_a":
            app.mkdir()
            (app / "unknown").write_text("x")
        else:
            (app / "conversations").mkdir(parents=True)
    else:
        app = tmp_path / "absent" / "PuellaPartner"
    before = _db(app).read_bytes() if _db(app).is_file() else None
    owner, result = _start(app)
    assert not result.ready
    assert result.admission in (Admission.RECOVERY_REQUIRED, Admission.RECOVERY_BLOCKED)
    owner.close()
    assert (_db(app).read_bytes() if _db(app).is_file() else None) == before


def test_erasing_all_conversation_evidence_allows_observational_fresh(tmp_path: Path) -> None:
    app = _root(tmp_path)
    _make(app)
    _db(app).unlink()
    (app / "conversations").rmdir()
    _intent(app).unlink()  # External erasure is the architectural observation limit.
    owner, result = _start(app)
    assert result.ready and result.stages[0] == Admission.NEW_STORE_ALLOWED
    owner.close()


def test_exclusive_owner_and_evidence_faults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _root(tmp_path)
    first, result = _start(app)
    assert result.ready
    second, result = _start(app)
    assert not result.ready and result.admission == Admission.RECOVERY_BLOCKED
    second.close()
    first.close()
    app2 = tmp_path / "other" / "PuellaPartner"
    app2.parent.mkdir()
    monkeypatch.setattr(storage, "_flush_directory", lambda path: (_ for _ in ()).throw(OSError("fault")))
    failed, result = _start(app2)
    assert result.admission == Admission.RECOVERY_BLOCKED
    failed.close()
    assert _intent(app2).exists() and not app2.exists()
    retry, result = _start(app2)
    assert not result.ready
    retry.close()


def test_publish_faults_preserve_e_and_do_not_mutate_a(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _root(tmp_path)
    original = storage.os.fsync
    monkeypatch.setattr(storage.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("flush fault")))
    owner, result = _start(app)
    assert not result.ready
    owner.close()
    assert _intent(app).exists() and not app.exists()
    monkeypatch.setattr(storage.os, "fsync", original)


@pytest.mark.parametrize("fault", ["short_write", "directory_flush", "readback"])
def test_intent_publication_fault_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                              fault: str) -> None:
    app = _root(tmp_path)
    if fault == "short_write":
        def partial(path: Path, body: bytes) -> None:
            with path.open("xb") as output:
                output.write(body[:4])
            raise OSError("short write")
        monkeypatch.setattr(storage, "_write_intent_exclusive", partial)
    elif fault == "directory_flush":
        monkeypatch.setattr(storage, "_flush_directory", lambda path: (_ for _ in ()).throw(OSError("flush")))
    else:
        original = Path.read_bytes
        def altered(path: Path) -> bytes:
            data = original(path)
            return data + b"mismatch" if path == _intent(app) else data
        monkeypatch.setattr(Path, "read_bytes", altered)
    owner, result = _start(app)
    assert result.admission == Admission.RECOVERY_BLOCKED and not result.ready
    owner.close()
    assert _intent(app).exists() and not app.exists()


@pytest.mark.parametrize("fault", ["enumeration", "app_creation"])
def test_pre_sqlite_filesystem_faults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                      fault: str) -> None:
    app = _root(tmp_path)
    if fault == "enumeration":
        original = storage._list
        def blocked(path: Path):
            if path == tmp_path:
                raise OSError("unlistable")
            return original(path)
        monkeypatch.setattr(storage, "_list", blocked)
    else:
        original = Path.mkdir
        def blocked(path: Path, *args, **kwargs):
            if path == app:
                raise OSError("cannot create A")
            return original(path, *args, **kwargs)
        monkeypatch.setattr(Path, "mkdir", blocked)
    owner, result = _start(app)
    assert result.admission == Admission.RECOVERY_BLOCKED and not result.ready
    owner.close()
    assert not app.exists()
    assert _intent(app).exists() == (fault == "app_creation")


def test_intent_unknown_version_and_store_mismatch(tmp_path: Path) -> None:
    app = _root(tmp_path)
    _make(app)
    original = _intent(app).read_bytes()
    data = json.loads(original)
    data["version"] = 2
    _intent(app).write_text(json.dumps(data))
    owner, result = _start(app)
    assert not result.ready and result.admission == Admission.RECOVERY_BLOCKED
    owner.close()
    data["version"] = 1
    data["store_id"] = "f" * 32
    _intent(app).write_text(json.dumps(data))
    owner, result = _start(app)
    assert not result.ready and result.admission == Admission.RECOVERY_BLOCKED
    owner.close()
    assert _db(app).is_file()


def test_same_operation_recheck_and_restart(tmp_path: Path) -> None:
    app = _root(tmp_path)
    def after_evidence(event: str) -> None:
        if event == "after_evidence":
            raise OSError("simulated stop")
    failed, result = _start(app, _test_hook=after_evidence)
    assert not result.ready
    failed.close()
    assert _intent(app).exists() and not app.exists()
    restart, result = _start(app)
    assert result.admission == Admission.RECOVERY_REQUIRED and not result.ready
    restart.close()


@pytest.mark.parametrize("race", ["c_created", "unexpected_before_sqlite"])
def test_competing_artifact_fails_closed(tmp_path: Path, race: str) -> None:
    app = _root(tmp_path)
    def hook(event: str) -> None:
        if race == "c_created" and event == "after_evidence":
            (app / "conversations").mkdir(parents=True)
        if race == "unexpected_before_sqlite" and event == "before_sqlite":
            (app / "conversations" / "unexpected").write_bytes(b"x")
    owner, result = _start(app, _test_hook=hook)
    assert not result.ready and not _db(app).exists()
    owner.close()


def test_exclusive_e_creation_never_overwrites_racing_artifact(tmp_path: Path) -> None:
    app = _root(tmp_path)
    def race(event: str) -> None:
        if event == "after_discovery":
            _intent(app).write_bytes(b"racing evidence")
    owner, result = _start(app, _test_hook=race)
    assert not result.ready and result.admission == Admission.RECOVERY_BLOCKED
    owner.close()
    assert _intent(app).read_bytes() == b"racing evidence" and not app.exists()


@pytest.mark.parametrize("fault", ["open", "configure", "bootstrap", "verify"])
def test_sqlite_startup_faults_leave_recovery_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                        fault: str) -> None:
    app = _root(tmp_path)
    if fault == "open":
        monkeypatch.setattr(storage, "_connect", lambda *a, **kw: (_ for _ in ()).throw(OSError("fault")))
    elif fault == "configure":
        monkeypatch.setattr(schema, "configure", lambda c: (_ for _ in ()).throw(OSError("fault")))
    elif fault == "bootstrap":
        monkeypatch.setattr(schema, "bootstrap", lambda *a: (_ for _ in ()).throw(OSError("fault")))
    else:
        monkeypatch.setattr(schema, "verify", lambda *a: (_ for _ in ()).throw(OSError("fault")))
    owner, result = _start(app)
    assert not result.ready and _intent(app).exists() and (app / "conversations").is_dir()
    owner.close()
    assert owner.phase == StoragePhase.CLOSED


@pytest.mark.parametrize("mutation", [
    "DROP INDEX idx_turns_pending", "ALTER TABLE conversations ADD COLUMN alien TEXT",
    "DROP TRIGGER trg_turn_tombstone_insert", "PRAGMA user_version=2",
])
def test_existing_schema_drift_rejected(tmp_path: Path, mutation: str) -> None:
    app = _root(tmp_path)
    _make(app)
    with sqlite3.connect(_db(app)) as connection:
        connection.execute(mutation)
    owner, result = _start(app)
    assert not result.ready and result.admission == Admission.RECOVERY_BLOCKED
    owner.close()


def test_existing_fk_and_domain_corruption_rejected(tmp_path: Path) -> None:
    app = _root(tmp_path)
    _make(app)
    with sqlite3.connect(_db(app)) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        _turn(connection, cid="f" * 32)
    owner, result = _start(app)
    assert not result.ready
    owner.close()


@pytest.mark.parametrize("kind", ["duplicate_cid", "duplicate_tid", "duplicate_seq", "invalid_fk",
                                   "bad_conversation_state", "bad_turn_state", "pending_reason",
                                   "success_reason", "terminal_null_reason", "wrong_reason",
                                   "unknown_reason", "missing_assistant", "non_success_assistant",
                                   "bad_revision", "duplicate_terminal_op", "duplicate_rename_op",
                                   "tombstone_turn", "revive_deleted"])
def test_v1_constraints_reject_invalid_writes(tmp_path: Path, kind: str) -> None:
    app = _root(tmp_path)
    _make(app)
    connection = sqlite3.connect(_db(app))
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        _conversation(connection)
        _turn(connection)
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            if kind == "duplicate_cid":
                _conversation(connection)
            elif kind == "bad_conversation_state":
                _conversation(connection, cid="e" * 32, state="OTHER", delete_op=OP)
            elif kind == "bad_revision":
                connection.execute("UPDATE conversations SET revision=0 WHERE conversation_id=?", (CID,))
            elif kind == "duplicate_rename_op":
                connection.execute("UPDATE conversations SET last_rename_op_id=? WHERE conversation_id=?", (OP, CID))
                _conversation(connection, cid="e" * 32)
                connection.execute("UPDATE conversations SET last_rename_op_id=? WHERE conversation_id=?", (OP, "e" * 32))
            elif kind == "tombstone_turn":
                _conversation(connection, cid="e" * 32, state="DELETED", delete_op="f" * 32)
                _turn(connection, tid="e" * 32, cid="e" * 32, op="e" * 32)
            elif kind == "revive_deleted":
                _conversation(connection, cid="e" * 32, state="DELETED", delete_op="f" * 32)
                connection.execute("UPDATE conversations SET state='LIVE', title='x', deleted_at_us=NULL, delete_op_id=NULL WHERE conversation_id=?", ("e" * 32,))
            else:
                fields = {"tid": "e" * 32, "seq": 2, "op": "e" * 32}
                if kind == "duplicate_tid": fields["tid"] = TID
                if kind == "duplicate_seq": fields["seq"] = 1
                if kind == "invalid_fk": fields["cid"] = "f" * 32
                if kind == "bad_turn_state": fields["status"] = "OTHER"
                if kind == "pending_reason": fields.update(status="PENDING", reason="user_cancelled")
                if kind == "success_reason": fields["reason"] = "provider_error"
                if kind == "terminal_null_reason": fields["status"] = "FAILED"
                if kind == "wrong_reason": fields.update(status="FAILED", reason="user_cancelled")
                if kind == "unknown_reason": fields.update(status="CANCELLED", reason="other")
                if kind == "missing_assistant": fields["assistant"] = ""
                if kind == "non_success_assistant":
                    fields.update(status="FAILED", reason="provider_error")
                    # Direct write is needed because _turn intentionally removes the assistant.
                    connection.execute("INSERT INTO turns SELECT ?, conversation_id, 2, 'FAILED', user_text, user_utf8_bytes, assistant_text, assistant_utf8_bytes, accepted_at_us, 2, ?, 'provider_error', context_policy_version, persona_sha256, NULL FROM turns WHERE turn_id=?", ("e" * 32, "e" * 32, TID))
                    return
                if kind == "duplicate_terminal_op": fields["op"] = OP
                _turn(connection, **fields)
    finally:
        connection.rollback()
        connection.close()


def test_committed_history_boundary_and_order(tmp_path: Path) -> None:
    app = _root(tmp_path)
    _make(app)
    with sqlite3.connect(_db(app)) as connection:
        _conversation(connection, next_seq=8)
        _turn(connection, seq=4)
        _turn(connection, tid="1" * 32, seq=1, op="1" * 32, user="first", assistant="one")
        _turn(connection, tid="2" * 32, seq=2, status="CANCELLED", reason="user_cancelled", op="2" * 32)
        _turn(connection, tid="3" * 32, seq=3, status="FAILED", reason="provider_error", op="3" * 32)
        _turn(connection, tid="5" * 32, seq=5, status="REJECTED", reason="preparation_failed", op="5" * 32)
        _turn(connection, tid="6" * 32, seq=6, status="INTERRUPTED", reason="app_shutdown", op="6" * 32)
    owner, result = _start(app)
    assert result.ready
    rows = owner.read_context_history(ConversationId(CID), before_turn_seq=100).result(10)
    assert [item.turn.turn_seq for item in rows] == [1, 4]
    assert [item.turn.turn_seq for item in owner.read_context_history(
        ConversationId(CID), before_turn_seq=4).result(10)] == [1]
    assert all(item.turn.state is TurnState.SUCCEEDED and item.assistant_text for item in rows)
    assert owner.read_context_history(ConversationId("f" * 32), before_turn_seq=100).result(10) == ()
    assert isinstance(rows, tuple)
    with pytest.raises(FrozenInstanceError):
        rows[0].user_text = "changed"
    assert not any(isinstance(item, sqlite3.Connection) for item in rows)
    owner.close()


def test_context_read_caps_candidates_at_twelve(tmp_path: Path) -> None:
    app = _root(tmp_path)
    _make(app)
    with sqlite3.connect(_db(app)) as connection:
        _conversation(connection, next_seq=16)
        for seq in range(1, 16):
            _turn(connection, tid=f"{seq:032x}", seq=seq, op=f"{seq + 100:032x}")
    owner, result = _start(app)
    assert result.ready
    rows = owner.read_context_history(ConversationId(CID), before_turn_seq=15).result(10)
    assert [row.turn.turn_seq for row in rows] == list(range(3, 15))
    owner.close()


def test_pending_recovery_deferred_and_deleted_history_ineligible(tmp_path: Path) -> None:
    app = _root(tmp_path)
    _make(app)
    with sqlite3.connect(_db(app)) as connection:
        _conversation(connection)
        _turn(connection, status="PENDING", assistant=None)
    owner, result = _start(app)
    assert not result.ready and result.admission == Admission.RECOVERY_REQUIRED
    owner.close()
    with sqlite3.connect(_db(app)) as connection:
        connection.execute("DELETE FROM turns")
        _turn(connection)
        connection.execute("UPDATE conversations SET state='DELETED', title=NULL, deleted_at_us=2, delete_op_id=? WHERE conversation_id=?", ("e" * 32, CID))
    owner, result = _start(app)
    assert result.ready
    assert owner.read_context_history(ConversationId(CID), before_turn_seq=100).result(10) == ()
    owner.close()


def test_uncommitted_turn_is_never_persisted_history(tmp_path: Path) -> None:
    app = _root(tmp_path)
    _make(app)
    owner, result = _start(app)
    assert result.ready
    writer = sqlite3.connect(_db(app))
    writer.execute("PRAGMA foreign_keys=ON")
    try:
        writer.execute("BEGIN IMMEDIATE")
        _conversation(writer)
        _turn(writer)
        assert owner.read_context_history(ConversationId(CID), before_turn_seq=2).result(10) == ()
        writer.commit()
        rows = owner.read_context_history(ConversationId(CID), before_turn_seq=2).result(10)
        assert len(rows) == 1 and rows[0].turn.state is TurnState.SUCCEEDED
    finally:
        writer.rollback()
        writer.close()
        owner.close()


def test_close_during_start_and_read_close_barrier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _root(tmp_path)
    entered, release = Event(), Event()
    def hook(event: str) -> None:
        if event == "after_discovery":
            entered.set()
            assert release.wait(10)
    owner = ConversationStore(app_root=app, _test_hook=hook)
    future = owner.start()
    assert entered.wait(10)
    closer = Thread(target=owner.close)
    closer.start()
    assert owner.phase == StoragePhase.CLOSING
    release.set()
    closer.join(10)
    assert not closer.is_alive() and owner.phase == StoragePhase.CLOSED
    assert not future.result(10).ready

    app2 = tmp_path / "other" / "PuellaPartner"
    app2.parent.mkdir()
    owner, result = _start(app2)
    assert result.ready
    original = storage._history
    entered.clear(); release.clear()
    def held(*args):
        entered.set()
        assert release.wait(10)
        return original(*args)
    monkeypatch.setattr(storage, "_history", held)
    read = owner.read_context_history(ConversationId(CID), before_turn_seq=100)
    assert entered.wait(10)
    closer = Thread(target=owner.close)
    closer.start()
    assert owner.phase == StoragePhase.CLOSING
    with pytest.raises(StorageClosedError):
        owner.read_context_history(ConversationId(CID), before_turn_seq=100)
    release.set()
    assert read.result(10) == ()
    closer.join(10)
    assert owner.phase == StoragePhase.CLOSED


def test_connection_creation_use_close_on_one_storage_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _root(tmp_path)
    ids: list[tuple[str, int]] = []
    real_connect = storage.sqlite3.connect
    class TrackedConnection(sqlite3.Connection):
        def execute(self, *args, **kwargs):
            ids.append(("use", get_ident()))
            return super().execute(*args, **kwargs)
        def close(self):
            ids.append(("close", get_ident()))
            return super().close()
    def tracked_connect(*args, **kwargs):
        ids.append(("create", get_ident()))
        return real_connect(*args, factory=TrackedConnection, **kwargs)
    monkeypatch.setattr(storage.sqlite3, "connect", tracked_connect)
    owner, result = _start(app)
    assert result.ready
    futures = [owner.read_context_history(ConversationId(CID), before_turn_seq=100) for _ in range(5)]
    assert all(f.result(10) == () for f in futures)
    owner.close()
    assert {kind for kind, _ in ids} == {"create", "use", "close"}
    assert len({thread_id for _, thread_id in ids}) == 1
    assert ids[0][1] != get_ident()
    assert not owner._thread.isRunning()


def test_multiple_reads_are_serialized_and_cancelled_future_is_safe(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    app = _root(tmp_path)
    owner, result = _start(app)
    assert result.ready
    entered, release = Event(), Event()
    active = 0
    maximum = 0
    guard = Lock()
    original = storage._history
    def tracked(*args):
        nonlocal active, maximum
        with guard:
            active += 1
            maximum = max(maximum, active)
        entered.set()
        assert release.wait(10)
        try:
            return original(*args)
        finally:
            with guard:
                active -= 1
    monkeypatch.setattr(storage, "_history", tracked)
    first = owner.read_context_history(ConversationId(CID), before_turn_seq=100)
    assert entered.wait(10)
    second = owner.read_context_history(ConversationId(CID), before_turn_seq=100)
    cancelled = owner.read_context_history(ConversationId(CID), before_turn_seq=100)
    assert cancelled.cancel()
    release.set()
    assert first.result(10) == () and second.result(10) == ()
    owner.close()
    assert maximum == 1 and active == 0 and cancelled.cancelled()


def test_byte_count_corruption_is_not_trusted(tmp_path: Path) -> None:
    app = _root(tmp_path)
    _make(app)
    with sqlite3.connect(_db(app)) as connection:
        _conversation(connection)
        _turn(connection, assistant_bytes=999)
    owner, result = _start(app)
    assert not result.ready and result.admission == Admission.RECOVERY_BLOCKED
    owner.close()


def test_schema_bootstrap_rolls_back_partial_ddl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _root(tmp_path)
    statements = dict(schema.DDL)
    statements["broken"] = "CREATE TABLE broken ("
    monkeypatch.setattr(schema, "DDL", statements)
    owner, result = _start(app)
    assert not result.ready and _intent(app).exists()
    owner.close()
    with sqlite3.connect(f"file:{_db(app).as_posix()}?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall() == []


def test_read_failure_closes_admission_and_retires_thread(tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    app = _root(tmp_path)
    owner, result = _start(app)
    assert result.ready
    monkeypatch.setattr(storage, "_history", lambda *args: (_ for _ in ()).throw(
        schema.StoreVerificationError("fault")))
    read = owner.read_context_history(ConversationId(CID), before_turn_seq=100)
    with pytest.raises(schema.StoreVerificationError):
        read.result(10)
    assert owner.phase == StoragePhase.FAILED
    with pytest.raises(StorageClosedError):
        owner.read_context_history(ConversationId(CID), before_turn_seq=100)
    owner.close()
    assert owner.phase == StoragePhase.CLOSED and not owner._thread.isRunning()
