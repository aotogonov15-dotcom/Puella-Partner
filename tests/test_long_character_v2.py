"""Synthetic long prompts, Fake Responses, isolated R5. No real API/TTS."""
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.models.chat_context import ChatContextSnapshot, HistoricalPair
from app.models.chat_context_v2 import ChatContextSnapshotV2, build_recent_pairs_context
from app.models.chat_execution import ResponseCompleteness as C
from app.models.chat_timing import ChatTimingMetrics
from app.models.conversation import Conversation, ConversationId, ConversationState, Turn, TurnId, TurnState, PersistedTurn
from app.models.model_capacity import CAPACITY, CapacityClock, CapacityReason as R, CapacityRejected, admit_content
from app.services import conversation_schema as v1, conversation_schema_v2 as v2
from app.services.conversation_store import ConversationStore, StoragePhase, _resolve_target, _publish_intent
from app.services.openai_chat_service import OpenAIChatService, OpenAIChatResult
from app.services.schema_maintenance import (MaintenanceRequest, create_isolated_fixture, data_digest,
                                           read_chain, MaintenanceBlocked)
from app.workers.chat_worker import ChatWorker, ChatWorkerTerminalKind
from test_persistent_startup import startup_product, wait_for


CID, TID = ConversationId("a" * 32), TurnId("b" * 32)
NOW = datetime(2026, 10, 20, 12, tzinfo=timezone.utc).timestamp()


def snapshot(instructions="persona", user="user", pairs=()):
    return ChatContextSnapshotV2(CID, "test", TID, 100, user, instructions, pairs, 5, 99)


@pytest.mark.parametrize("length", [10_000, 30_000, 50_000])
@pytest.mark.parametrize("pattern", ["a", "日本語", "𠮷😀", "e\u0301", "\r\n\u00a0あ😀\u2028\u2029"])
def test_full_long_text(length, pattern):
    text = (pattern * length)[:length]
    value = snapshot(text, " \r\nuser\u00a0 ")
    assert value.instructions.encode() == text.encode()
    assert value.current_user_text == " \r\nuser\u00a0 "
    assert value.persona_sha256 == sha256(text.encode()).hexdigest()
    assert value.context_sha256 == sha256(value.canonical_bytes()).hexdigest()
    assert value.policy_version == "recent-pairs-v2"


def test_exact_boundaries_and_history_stop():
    persona, user = "p" * 262_144, "u" * 16_384
    pair = HistoricalPair(TurnId("c" * 32), 1, "h" * 16_384, "a" * 32_512)
    assert snapshot(persona, user, (pair,)).used_units == 327_680
    for kwargs, reason in [({"instructions": persona + "x"}, R.PERSONA),
                           ({"instructions": persona, "user": user, "pairs": (replace(pair, assistant_text=pair.assistant_text+"x"),)}, R.CONTEXT)]:
        with pytest.raises(CapacityRejected) as exc:
            snapshot(**kwargs)
        assert exc.value.reason is reason
    with pytest.raises(ValueError):
        snapshot(user=user+"x")
    def build(body):
        rows = [PersistedTurn(Turn(pair.turn_id, CID, 1, TurnState.SUCCEEDED), pair.user_text, body),
                PersistedTurn(Turn(TurnId("d"*32), CID, 0+2, TurnState.SUCCEEDED), "u", "a" * 100_000)]
        return build_recent_pairs_context(conversation=Conversation(CID, "test", ConversationState.LIVE),
            current_turn=Turn(TID, CID, 100, TurnState.PENDING), current_user_text=user,
            instructions=persona, conversation_revision=5, persisted_turns=rows)
    # A newer non-fitting pair stops selection; older smaller pairs aren't skipped into.
    assert build(pair.assistant_text).historical_pairs == ()


def test_v1_golden_and_direct_constructor_remain_frozen():
    assert v1.MIGRATION_SHA256 == "10d85b8b207c9aee8b63600e7d5789ed4f3d0b7449e5126c0db4b17b3c37ac68"
    old = ChatContextSnapshot(CID, "test", TID, 1, "u", "p", (), 1, 0)
    canonical = ('["recent-pairs-v1","test","' + CID.value + '","' + TID.value + '",1,1,"p",[],"u"]').encode()
    assert old.canonical_bytes() == canonical
    with pytest.raises(ValueError):
        replace(old, instructions="p" * 16_385)


def test_capacity_clock_latch_revision_and_expiry():
    t = [NOW, 100.0]
    clock = CapacityClock(lambda: t[0], lambda: t[1])
    assert admit_content("p" * 262_144, "u"*16_384, clock=clock) is CAPACITY
    CAPACITY.check_cost(400_000 - 8_192 - 32_768)
    with pytest.raises(CapacityRejected): CAPACITY.check_cost(400_000 - 8_192 - 32_768 + 1)
    with pytest.raises(CapacityRejected) as exc: clock.validate(model="gpt-5-mini-latest")
    assert exc.value.reason is R.MODEL
    with pytest.raises(CapacityRejected): clock.validate(replace(CAPACITY, revision="unknown"))
    t[0] -= 6
    with pytest.raises(CapacityRejected) as exc: clock.validate()
    assert exc.value.reason is R.CLOCK
    t[0] = NOW
    with pytest.raises(CapacityRejected): clock.validate()
    clock.reconfirm()
    end = datetime(2026, 11, 19, tzinfo=timezone.utc).timestamp()
    t[1] += end-t[0]-1
    t[0] = end-1
    clock.validate()
    t[0] += 1; t[1] += 1
    with pytest.raises(CapacityRejected) as exc: clock.validate()
    assert exc.value.reason is R.EXPIRED
    with pytest.raises(CapacityRejected): clock.reconfirm()
    with pytest.raises(CapacityRejected): CapacityClock(lambda: end, lambda: 0).validate()


@pytest.mark.parametrize("invalid",[float("nan"),float("inf"),float("-inf"),None])
def test_nonfinite_clock_never_opens_admission(invalid):
    with pytest.raises(CapacityRejected) as exc:
        CapacityClock(lambda:invalid,lambda:0).validate()
    assert exc.value.reason is R.CLOCK


@pytest.mark.parametrize("status,expected", [("completed", C.COMPLETE), ("incomplete", C.INCOMPLETE),
    ("failed", C.ERROR), (None, C.INVALID), ("UNKNOWN", C.INVALID)])
@pytest.mark.parametrize("stream", [False, True])
def test_service_completeness_both_routes(status, expected, stream):
    response = SimpleNamespace(status=status, output_text=" final\r\n全文 ", error=None, incomplete_details=None)
    class Stream:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def __iter__(self): return iter([SimpleNamespace(type="response.output_text.delta", delta="partial")])
        def get_final_response(self): return response
    calls = []
    responses = SimpleNamespace(create=lambda **kw: (calls.append(kw), response)[1],
                                stream=lambda **kw: (calls.append(kw), Stream())[1])
    client = SimpleNamespace(responses=responses)
    client.with_options = lambda **kw: client
    service = OpenAIChatService(client=client, capacity_clock=CapacityClock(lambda: NOW, lambda: 0))
    deltas = []
    result = service.stream_reply_with_metrics("user", "persona", on_delta=deltas.append) if stream else service.generate_reply_with_metrics("user", "persona")
    assert result.completeness is expected
    assert result.reply == response.output_text
    assert calls[0]["model"] == "gpt-5-mini" and calls[0]["max_output_tokens"] == 32768
    assert calls[0]["truncation"] == "disabled" and calls[0]["reasoning"] == {"effort": "minimal"}
    if stream: assert deltas == ["partial"]


@pytest.mark.parametrize("complete", list(C))
@pytest.mark.parametrize("stream", [False, True])
def test_worker_second_gate(qapp, complete, stream):
    result = OpenAIChatResult("canonical", ChatTimingMetrics(), complete)
    def generate(*args, **kwargs):
        if "on_delta" in kwargs: kwargs["on_delta"]("partial")
        return result
    provider = SimpleNamespace(**{("stream_reply_with_metrics" if stream else "generate_reply_with_metrics"): generate})
    worker = ChatWorker(provider, "user")
    finals, errors = [], []
    worker.signals.reply_ready.connect(lambda *args: finals.append(args))
    worker.signals.error_occurred.connect(lambda *args: errors.append(args))
    worker.run()
    assert bool(finals) == (complete is C.COMPLETE)
    assert bool(errors) == (complete is not C.COMPLETE)


def make_v1(tmp_path, *, pending=False):
    root = tmp_path / "fixture"
    isolation = create_isolated_fixture(root)
    app = root / "PuellaPartner"
    app.mkdir(); (app / "conversations").mkdir()
    target = _resolve_target(app)
    sid = uuid4().hex
    _publish_intent(target, uuid4().hex, sid)
    with sqlite3.connect(target.database, isolation_level=None) as db:
        v1.configure(db); v1.bootstrap(db, sid)
        db.execute("INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (CID.value,"test","synthetic","LIVE",1,1,3,1,2,None,None,None))
        db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (TID.value,CID.value,1,"PENDING" if pending else "SUCCEEDED","合成\r\n\u00a0",len("合成\r\n\u00a0".encode()),None if pending else "応答",None if pending else 6,1,None if pending else 2,None if pending else "c"*32,None,"recent-pairs-v1","d"*64,None))
        v1.verify(db,sid)
        digest = data_digest(db)
    request = MaintenanceRequest.for_fixture(root, sid, digest, isolation)
    return app, target.database, request


def upgrade(app, request, hook=None):
    store = ConversationStore(app_root=app, _test_hook=hook)
    result = store.start_maintenance(request).result(10)
    store.close()
    assert store.observe().physically_closed
    return result


def test_upgrade_exact_retained_and_old_app_rejection(tmp_path):
    app, database, request = make_v1(tmp_path)
    before = database.read_bytes()
    old = ConversationStore(app_root=app)
    assert not old.start().result(10).ready
    assert old.phase is StoragePhase.UPGRADE_REQUIRED
    assert old.maintenance_source_digest == request.source_digest
    old.close()
    assert database.read_bytes() == before
    result = upgrade(app, request)
    assert result.ready, result
    assert read_chain(Path(request.backup).parent)[-1]["phase"] == "VERIFIED_RETAINED"
    assert Path(request.backup).exists()
    with sqlite3.connect(database) as db:
        v2.verify(db, request.store_id)
        assert data_digest(db, target=True) == request.source_digest
        with pytest.raises(v1.StoreVerificationError): v1.verify(db, request.store_id, read_only=True)
    normal = ConversationStore(app_root=app)
    assert normal.start().result(10).ready
    normal.close()


@pytest.mark.parametrize("event", ["preparing", "backup_ready", "before_sql", "before_commit", "after_commit", "committed_unverified",
    "after_reopen", "verified_cleanup_pending", "before_retention_publication", "verified_retained"])
def test_r5_durable_return_loss_resume(tmp_path, event):
    app, database, request = make_v1(tmp_path)
    hit = []
    def fault(name):
        if name == "maintenance_"+event:
            hit.append(name)
            raise OSError("synthetic return loss")
    assert not upgrade(app, request, fault).ready
    assert hit
    assert upgrade(app, request).ready
    assert Path(request.backup).exists()
    with sqlite3.connect(database) as db:
        assert data_digest(db, target=True) == request.source_digest


@pytest.mark.parametrize("corrupt", ["same_length", "missing_row", "columns", "old_checksum"])
def test_full_evidence_counterexamples(tmp_path, corrupt):
    _, database, request = make_v1(tmp_path)
    with sqlite3.connect(database) as db:
        if corrupt == "same_length":
            db.execute("DROP TRIGGER trg_turn_identity")
            db.execute("UPDATE turns SET user_text='改変' || char(13,10,160)")
        elif corrupt == "missing_row": db.execute("DELETE FROM turns")
        elif corrupt == "old_checksum": db.execute("UPDATE schema_migrations SET migration_sha256=?", ("f"*64,))
        else:
            # Equal types/values in changed column order still fail the witness.
            db.execute("ALTER TABLE conversations RENAME COLUMN title_revision TO swap")
            db.execute("ALTER TABLE conversations RENAME COLUMN revision TO title_revision")
            db.execute("ALTER TABLE conversations RENAME COLUMN swap TO revision")
        assert data_digest(db) != request.source_digest


def test_unupgraded_v1_historical_recovery_keeps_upgrade_wait(tmp_path, monkeypatch):
    from app.models.conversation_initial import InitialTurnCommand
    from app.models.conversation_terminal import TerminalTurnCommand
    from app.models.recovery import RecoveryAction as A
    from app.services.emergency_backup import command_value
    from app.models.model_capacity import CAPACITY_CLOCK
    monkeypatch.setattr(CAPACITY_CLOCK, "_latched", True)
    app, database, request = make_v1(tmp_path, pending=True)
    assert not upgrade(app, request).ready  # PENDING forbids maintenance
    assert not Path(request.backup).exists()
    store = ConversationStore(app_root=app)
    assert not store.start_recovery(request.store_id).result(10).ready
    assert store.phase is StoragePhase.RECOVERY
    original = InitialTurnCommand(request.store_id, CID, "test", TID, 1, "合成\r\n\u00a0", len("合成\r\n\u00a0".encode()), "recent-pairs-v1", "d"*64)
    terminal = TerminalTurnCommand(request.store_id, CID, "test", TID, "e"*32, TurnState.SUCCEEDED, 2, None, "合成応答", 12, "f"*64)
    entry = dict(key=f"turn:{TID.value}", kind="turn", target=dict(store=request.store_id, character="test", conversation=CID.value),
        request=dict(session=uuid4().hex, ticket=uuid4().hex, turn=TID.value, request_id="historical"),
        user=original.user_text, assistant=terminal.assistant_text, initial=command_value(original), terminal=command_value(terminal), state="FAILED")
    owner = object()
    try:
        for action, expected in [(A.RESTORE, "RESTORED"), (A.RESTORE, "DB_ALREADY_SAVED"), (A.OPEN_NORMAL, "UPGRADE_REQUIRED")]:
            sub = store.prepare_recovery(action, entry, owner)
            sub.source_authorization = owner
            sub.inventory_authorization = owner
            store.submit_recovery(sub)
            assert sub.future.result(10).code == expected
            assert sub.returned.wait(10)
            store.collect_recovery(sub, owner, acknowledge=True)
        assert store.phase is StoragePhase.UPGRADE_REQUIRED
        assert not store.observe().write_admission_open
        with sqlite3.connect(database) as db:
            assert db.execute("SELECT turn_id, turn_seq, context_policy_version, context_sha256 FROM turns").fetchone() == (TID.value,1,"recent-pairs-v1","f"*64)
            assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert store.maintenance_source_digest != request.source_digest
    finally:
        store.close()


@pytest.mark.parametrize("bad", ["backup_missing", "backup_corrupted", "unknown_artifact", "checksum", "manifest_checksum", "source_changed"])
def test_r5_rejects_ambiguous_evidence_preserves_backup(tmp_path, bad):
    app, database, request = make_v1(tmp_path)
    hit = []
    def pause(name):
        if name == "maintenance_backup_ready":
            hit.append(name)
            raise OSError("synthetic pause")
    assert not upgrade(app, request, pause).ready and hit
    backup = Path(request.backup)
    original = backup.read_bytes()
    if bad == "backup_missing": backup.rename(app.parent/"missing-backup.sqlite3")
    elif bad == "backup_corrupted":
        with backup.open("r+b") as out: out.write(b"wrong")
    elif bad == "unknown_artifact": (backup.parent / "unknown").write_bytes(b"synthetic")
    elif bad == "checksum": request = replace(request, checksum="f"*64)
    elif bad == "manifest_checksum":
        import json
        path=sorted(backup.parent.glob("*.json"))[-1]
        record=json.loads(path.read_bytes())
        record["checksum"]="0"*64
        from app.services.schema_maintenance import encode
        path.write_bytes(encode(record))
    else:
        with sqlite3.connect(database) as db: db.execute("UPDATE conversations SET title='changed'")
    if bad == "checksum":
        with pytest.raises(MaintenanceBlocked): upgrade(app, request)
    else:
        assert not upgrade(app, request).ready
    if bad not in ("backup_missing", "backup_corrupted"):
        assert backup.read_bytes() == original
    with sqlite3.connect(database) as db: assert db.execute("PRAGMA user_version").fetchone() == (1,)


def test_committed_phase_plus_source_is_not_remigrated(tmp_path):
    from app.services.schema_maintenance import _publish
    app, database, request = make_v1(tmp_path)
    def pause(name):
        if name == "maintenance_backup_ready": raise OSError("synthetic pause")
    assert not upgrade(app,request,pause).ready
    root = Path(request.backup).parent
    evidence = read_chain(root)[-1]["evidence"]
    _publish(root,request,"COMMITTED_UNVERIFIED",evidence)
    calls = []
    assert not upgrade(app,request,calls.append).ready
    assert "maintenance_before_sql" not in calls
    assert Path(request.backup).exists()
    assert read_chain(root)[-1]["phase"] == "MAINTENANCE_BLOCKED"
    # Even a second explicit retry cannot erase the contradictory phase.
    assert not upgrade(app,request,calls.append).ready


def test_complete_allows_later_turns_and_rejects_neighbor_artifact(tmp_path):
    from app.models.conversation_create import CreateConversationCommand
    app,database,request=make_v1(tmp_path)
    assert upgrade(app,request).ready
    store=ConversationStore(app_root=app)
    try:
        assert store.start().result(10).ready
        receipt=store.create_conversation(CreateConversationCommand(request.store_id,ConversationId("f"*32),"test",10)).future.result(10)
        assert receipt.actual_store_id==request.store_id
    finally: store.close()
    store=ConversationStore(app_root=app)
    assert store.start().result(10).ready
    store.close()
    (Path(request.backup).parent / "neighbor").write_bytes(b"synthetic unknown")
    store=ConversationStore(app_root=app)
    assert not store.start().result(10).ready
    store.close()


def test_provider_capacity_error_is_typed_and_never_retried():
    error = RuntimeError("synthetic")
    error.code = "context_length_exceeded"
    calls=[]
    def create(**kwargs): calls.append(kwargs); raise error
    service=OpenAIChatService(client=SimpleNamespace(responses=SimpleNamespace(create=create)),
        capacity_clock=CapacityClock(lambda:NOW,lambda:0))
    from app.services.openai_chat_service import OpenAIChatServiceError
    with pytest.raises(OpenAIChatServiceError) as exc: service.generate_reply("user")
    assert exc.value.capacity_reason is R.PROVIDER and len(calls)==1


def test_product_maintenance_uses_existing_file_worker_and_reopens_startup(tmp_path, startup_product):
    app, database, request=make_v1(tmp_path)
    env=startup_product(directory=app.parent)
    wait_for(lambda: env.p.emergency.settled and not env.s._jobs)
    pending=env.root.request_schema_upgrade(request)
    wait_for(lambda: pending["done"])
    assert pending["future"].result().ready
    assert env.p.store is pending["replacement"] and env.s.store is env.p.store
    assert env.p.store.phase is StoragePhase.READY
    wait_for(lambda: env.p.emergency.settled and not env.s._jobs)
    assert not env.provider.calls
    assert env.store.observe().physically_closed


def test_product_close_defers_maintenance_and_returns_every_worker(tmp_path, startup_product, qapp):
    from threading import Event
    from PySide6.QtCore import QTimer
    app,database,request=make_v1(tmp_path)
    reached,release=Event(),Event()
    def hook(event):
        if event=="maintenance_preparing":
            reached.set()
            assert release.wait(10)
    env=startup_product(directory=app.parent,hook=hook)
    wait_for(lambda: env.p.emergency.settled and not env.s._jobs)
    pending=env.root.request_schema_upgrade(request)
    wait_for(reached.is_set)
    env.close.request_close()
    QTimer.singleShot(50,release.set)
    wait_for(lambda: env.root.qt_disposed)
    assert env.p.settings_physically_closed and env.p.emergency.settled
    assert all(s.observe().physically_closed for s in env.p.core.storage_owners())
    assert all(j.physically_returned for j in env.p.shutdown._jobs.values())
    assert read_chain(Path(request.backup).parent)[-1]["phase"]=="MAINTENANCE_BLOCKED"
    with sqlite3.connect(database) as db: assert db.execute("PRAGMA user_version").fetchone()==(1,)


def test_upgrade_continues_same_conversation_with_mixed_policies(tmp_path):
    from app.services.turn_persistence import TurnPersistenceOwner
    from test_turn_persistence import drive
    app,database,request=make_v1(tmp_path)
    with sqlite3.connect(database) as db: original=db.execute("SELECT rowid,* FROM turns").fetchall()
    assert upgrade(app,request).ready
    store=ConversationStore(app_root=app)
    assert store.start().result(10).ready
    core=TurnPersistenceOwner(store)
    owned=object()
    text="あ😀e\u0301\r\n\u00a0"*6_250
    try:
        ticket=core.prepare(conversation_id=CID,character_id="test",user_text="new",instructions=text,request_owner=owned)
        drive(core,lambda: core.snapshot_for(ticket,owned) is not None)
        context=core.snapshot_for(ticket,owned)
        assert context.turn_seq==2 and context.instructions==text and len(context.historical_pairs)==1
        assert context.historical_pairs[0].turn_id==TID and context.policy_version=="recent-pairs-v2"
        assert core.record_provider_entry(ticket,owned)
        core.complete_final(ticket,owned,"new final",complete=True,exact_live=True)
        drive(core,lambda: not core.observe().unresolved_logical_tickets)
        with sqlite3.connect(database) as db:
            assert db.execute("SELECT rowid,* FROM turns WHERE turn_id=?",(TID.value,)).fetchall()==original
            assert db.execute("SELECT context_policy_version FROM turns ORDER BY turn_seq").fetchall()==[("recent-pairs-v1",),("recent-pairs-v2",)]
            assert db.execute("SELECT context_sha256 FROM turns WHERE turn_seq=2").fetchone()==(context.context_sha256,)
    finally: store.close()


def test_waiting_request_expires_before_provider_entry_but_saves_terminal(tmp_path,qapp):
    from app.models.conversation_create import CreateConversationCommand
    from test_persistence_chat_execution import setup,prepare,drive
    from test_turn_persistence import CID as adapter_cid
    t=[NOW,0.0]
    service=OpenAIChatService(client=SimpleNamespace(responses=SimpleNamespace()),
        capacity_clock=CapacityClock(lambda:t[0],lambda:t[1]))
    store=ConversationStore(app_root=tmp_path/"PuellaPartner")
    assert store.start().result(10).ready
    store.create_conversation(CreateConversationCommand(store.store_id,adapter_cid,"character",100)).future.result(10)
    env=setup(store,provider=service)
    try:
        execution=prepare(env)
        drive(env,lambda: bool(env.pool.jobs))
        end=datetime(2026,11,19,tzinfo=timezone.utc).timestamp()
        t[1]+=end-t[0];t[0]=end
        env.pool.deliver(env.pool.jobs[0])
        drive(env,lambda: execution.retired)
        assert execution.capacity_rejection is R.EXPIRED
        assert not execution.control.provider_entry_committed
        with sqlite3.connect(store.storage_location) as db:
            assert db.execute("SELECT status,reason_code FROM turns").fetchall()==[("REJECTED","preparation_failed")]
    finally:
        env.adapter.shutdown()
        store.close()


def test_r5_commit_return_loss_then_resume_in_distinct_pids(tmp_path):
    from dataclasses import asdict
    import json,subprocess,sys
    from app.models.conversation_create import CreateConversationCommand
    app,database,request=make_v1(tmp_path)
    request_file=app.parent/"synthetic-request.json"
    request_file.write_text(json.dumps(asdict(request)),encoding="utf-8")
    def probe(mode):
        result=subprocess.run([sys.executable,str(Path(__file__).with_name("schema_v2_maintenance_probe.py")),str(request_file),mode],
            capture_output=True,text=True,timeout=20)
        (app.parent/(mode+"-stdout.log")).write_text(result.stdout,encoding="utf-8")
        (app.parent/(mode+"-stderr.log")).write_text(result.stderr,encoding="utf-8")
        assert result.returncode==0,(result.stdout,result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])
    first=probe("maintenance_after_commit")
    second=probe("resume")
    assert not first["ready"] and first["closed"] and first["sql_attempts"]==1
    assert second["ready"] and second["closed"] and second["sql_attempts"]==0
    store=ConversationStore(app_root=app)
    assert store.start().result(10).ready
    store.create_conversation(CreateConversationCommand(request.store_id,ConversationId("f"*32),"test",10)).future.result(10)
    store.close()
    third=probe("normal")
    assert third["ready"] and third["closed"]
    assert len({p["pid"] for p in (first,second,third)})==3


@pytest.mark.parametrize("committed",[False,True])
def test_sqlite_commit_unknown_is_observed_before_explicit_resume(tmp_path,monkeypatch,committed):
    app,database,request=make_v1(tmp_path)
    connect=sqlite3.connect
    armed=[False]
    class UnknownCommit(sqlite3.Connection):
        def commit(self):
            if armed[0]:
                armed[0]=False
                if committed: super().commit()
                raise sqlite3.OperationalError("synthetic COMMIT UNKNOWN")
            return super().commit()
    monkeypatch.setattr(sqlite3,"connect",lambda *args,**kwargs:connect(*args,factory=UnknownCommit,**kwargs))
    def arm(event):
        if event=="maintenance_before_commit": armed[0]=True
    assert not upgrade(app,request,arm).ready
    monkeypatch.undo()
    sql=[]
    assert upgrade(app,request,sql.append).ready
    assert sql.count("maintenance_before_sql")==int(not committed)


def test_backup_ready_confirmed_commit_evidence_never_allows_source_retry(tmp_path):
    from app.services.schema_maintenance import _publish
    app,database,request=make_v1(tmp_path)
    def pause(event):
        if event=="maintenance_backup_ready": raise OSError("synthetic pause")
    assert not upgrade(app,request,pause).ready
    root=Path(request.backup).parent
    evidence=dict(read_chain(root)[-1]["evidence"],commit_confirmed=True)
    _publish(root,request,"MAINTENANCE_BLOCKED",evidence,last_phase="BACKUP_READY",reason="TRANSIENT")
    sql=[]
    assert not upgrade(app,request,sql.append).ready
    assert "maintenance_before_sql" not in sql and Path(request.backup).exists()


def test_preparing_target_observation_never_runs_sql(tmp_path,monkeypatch):
    app,database,request=make_v1(tmp_path)
    def pause(event):
        if event=="maintenance_preparing": raise OSError("synthetic pause")
    assert not upgrade(app,request,pause).ready
    connect=sqlite3.connect
    class TargetObservation(sqlite3.Connection):
        def execute(self,sql,*args):
            if sql=="PRAGMA user_version": return SimpleNamespace(fetchone=lambda:(2,))
            return super().execute(sql,*args)
    monkeypatch.setattr(sqlite3,"connect",lambda *args,**kwargs:connect(*args,factory=TargetObservation,**kwargs))
    sql=[]
    assert not upgrade(app,request,sql.append).ready
    assert "maintenance_before_sql" not in sql and not Path(request.backup).exists()


def test_verified_target_change_retains_backup_and_refuses_cleanup(tmp_path):
    app,database,request=make_v1(tmp_path)
    def pause(event):
        if event=="maintenance_verified_cleanup_pending": raise OSError("synthetic pause")
    assert not upgrade(app,request,pause).ready
    backup=Path(request.backup)
    before=backup.read_bytes()
    with sqlite3.connect(database) as db: db.execute("UPDATE conversations SET title='changed'")
    assert not upgrade(app,request).ready
    assert backup.read_bytes()==before
