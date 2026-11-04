"""S12保存層：合成DBだけで手動記憶・有限検索・既存保存保証を確認する。"""
from dataclasses import FrozenInstanceError, replace
import os
import sqlite3
from threading import get_ident

import pytest

from app.normal.memory import (MAX_HISTORY_CANDIDATES, MAX_HISTORY_EXCERPT_BYTES,
    MAX_MEMORY_NOTES, MEMORY_DDL, MemoryNote)
from app.normal.storage import NormalStore, NormalTarget, normal_storage
from app.normal.conversations import CONVERSATION_DDL
from app.s1.model import CHARACTERS, InitialWrite, StoreProblem, TerminalWrite, digest, identifier, now_us
from app.s1.storage import Store
from app.services import conversation_schema_v2 as schema
from app.services.store_exclusive import ExclusiveOwner, OwnershipError

pytestmark = pytest.mark.skipif(os.name != "nt", reason="normal storage uses Windows ownership")


@pytest.fixture
def store(tmp_path):
    target = NormalTarget.prepare(tmp_path / "synthetic-normal", create=True)
    value = NormalStore(target)
    value.open()
    for cid, _, _ in CHARACTERS:
        assert value.create_main(cid).outcome == "committed"
    value.select_character("s1-akari")
    try:
        yield value
    finally:
        value.hook = lambda *_: None
        assert value.close()


def memory_call(store, method, cid, *args, **kwargs):
    """S16 tests explicitly address the character's already-created main."""
    try:
        row = store.connection.execute(
            "SELECT conversation_id FROM normal_conversation_roles WHERE character_id=? AND role='MAIN'",
            (cid,)).fetchone()
    except Exception:
        row = None
    # An unknown scope exercises production refusal, never an implicit main.
    conversation_id = row[0] if row else "0" * 32
    return getattr(store, method)(cid, *args, conversation_id=conversation_id, **kwargs)


def save(store, body="合成の関係メモ", *, cid="s1-akari", title="合成タイトル", enabled=True):
    return memory_call(store, "save_memory", cid, None, None, title, body, enabled)


def turn(store, *, cid="s1-akari", text="合成の保存済みキーワード", answer="合成の成功応答", status="SUCCEEDED"):
    conversation = next(c for c in store.snapshot().conversations if c.character_id == cid)
    first = InitialWrite(store.target.store_id, conversation.id, cid, identifier(), conversation.next_seq,
                         text, now_us(), digest("synthetic-persona"), digest("synthetic-context"))
    assert store.write(first).outcome == "committed"
    if status != "PENDING":
        reason = {"CANCELLED":"user_cancelled", "FAILED":"provider_error", "INTERRUPTED":"unclean_exit", "REJECTED":"preparation_failed"}.get(status)
        complete = TerminalWrite(first, identifier(), status, answer if status == "SUCCEEDED" else None, reason, max(now_us(), first.accepted_at))
        assert store.write(complete).outcome == "committed"
    return first


def test_crud_is_manual_character_scoped_revision_checked_and_immutable(store):
    first = save(store).note
    assert isinstance(first, MemoryNote) and first.revision == 1
    with pytest.raises(FrozenInstanceError):
        first.body = "changed"
    assert not store.list_memory("s1-hikari").notes
    assert memory_call(store, "save_memory", "s1-hikari", first.id, 1, "", "別キャラ編集", True).outcome == "conflict"
    updated = memory_call(store, "save_memory", first.character_id, first.id, 1, "編集", "本人による訂正", False)
    assert updated.outcome == "committed" and updated.note.revision == 2 and not updated.note.enabled
    assert memory_call(store, "save_memory", first.character_id, first.id, 1, "", "古い編集", True).outcome == "conflict"
    assert memory_call(store, "delete_memory", first.character_id, first.id, 1).outcome == "conflict"
    assert memory_call(store, "delete_memory", "s1-hikari", first.id, 2).outcome == "conflict"
    assert memory_call(store, "delete_memory", first.character_id, first.id, 2).outcome == "committed"
    assert store.list_memory(first.character_id).notes == ()
    turn(store)
    assert store.list_memory(first.character_id).notes == ()  # No automatic promotion.


def test_normalization_detects_duplicates_without_collapsing_internal_space(store):
    first = save(store, "  Cafe\u0301\r\n  二行\r三行  ", title="  題  ").note
    assert first.body == "Café\n  二行\n三行" and first.title == "題"
    assert save(store, "Café\n  二行\n三行", title="異なる題").outcome == "duplicate"
    assert save(store, "Café\n 二行\n三行").outcome == "committed"
    assert save(store, first.body, cid="s1-hikari").outcome == "committed"


@pytest.mark.parametrize("kwargs", [dict(body=" "),dict(body="x"*4097),dict(body="🌸"*1025),
    dict(title="x"*257),dict(body="bad\0body"),dict(body="bad\x7fbody"),dict(body=7),
    dict(enabled=1),dict(note_id="bad",expected_revision=1),dict(expected_revision=1),dict(cid="unknown")])
def test_invalid_input_is_body_free_and_never_changes_rows(store, kwargs):
    args = dict(cid="s1-akari",note_id=None,expected_revision=None,title="",body="synthetic",enabled=True)
    args.update(kwargs)
    result = memory_call(store, "save_memory", args.pop("cid"), **args)
    assert result.outcome in ("invalid","unavailable")
    assert "synthetic" not in result.code and not store.list_memory("s1-akari").notes


def test_note_count_and_utf8_limits_keep_edits_and_deletion_available(store):
    first = save(store, "🌸"*1024, title="🌸"*64).note
    for number in range(1,MAX_MEMORY_NOTES):
        assert save(store, f"合成メモ-{number}").outcome == "committed"
    assert len(store.list_memory(first.character_id).notes) == MAX_MEMORY_NOTES
    assert save(store, "上限を越す新規").outcome == "limit"
    assert memory_call(store, "save_memory", first.character_id,first.id,1,"","既存編集",True).outcome == "committed"
    assert memory_call(store, "delete_memory", first.character_id,first.id,2).outcome == "committed"
    assert save(store,"削除後の新規").outcome == "committed"


@pytest.mark.parametrize("stage,committed", [("memory_before_commit",False),("memory_after_commit",True)])
@pytest.mark.parametrize("kind", ["create","edit","delete"])
def test_uncertain_writes_are_not_retried_and_refresh_reports_current_rows(store,stage,committed,kind):
    original = save(store).note if kind != "create" else None
    injected = []
    def hook(where, command, db):
        if where == stage and not injected:
            injected.append(where)
            raise OSError("synthetic-private-error-must-not-escape")
    store.hook = hook
    if kind == "delete":
        operation = lambda: memory_call(store, "delete_memory", original.character_id,original.id,original.revision)
    else:
        operation = lambda: memory_call(store, "save_memory", "s1-akari", original.id if original else None, original.revision if original else None,"","訂正した合成メモ",True)
    result = operation()
    assert result.outcome == "unknown" and result.code == "memory_write_unknown"
    assert operation().outcome == "unavailable"
    assert not store._memory_fence_pending
    turn(store, text="メモ結果不明でも本文保存は正常")
    current = store.list_memory("s1-akari")
    assert current.available
    if kind == "delete":
        assert bool(current.notes) is not committed
    elif kind == "create":
        assert bool(current.notes) is committed
    else:
        assert current.notes[0].body == ("訂正した合成メモ" if committed else original.body)
        assert current.notes[0].revision == (2 if committed else 1)
    store.hook = lambda *_: None
    assert len(store.snapshot().turns) == 1


def test_unconfirmed_memory_fence_blocks_shared_db_until_physical_settlement(store):
    fault = {"fence":True}
    def hook(stage, command, db):
        if stage == "memory_after_commit" or (stage == "memory_before_fence" and fault["fence"]):
            raise OSError("synthetic")
    store.hook = hook
    assert save(store).outcome == "unknown"
    assert store._memory_fence_pending
    with pytest.raises(StoreProblem,match="memory_fence_pending"):
        store.snapshot()
    contender = ExclusiveOwner(store.target.database)
    with pytest.raises(OwnershipError):
        contender.acquire()
    assert not store.list_memory("s1-akari").available
    fault["fence"] = False
    assert len(store.list_memory("s1-akari").notes) == 1
    turn(store,text="物理決着後の保存")


def test_restart_keeps_note_identity_revision_and_base_turns(store):
    first = save(store,enabled=False).note
    completed = turn(store)
    root = store.target.root
    assert store.close()
    reopened = NormalStore(NormalTarget.prepare(root))
    try:
        reopened.open()
        assert reopened.list_memory(first.character_id).notes == (first,)
        assert reopened.search_memory_history(first.character_id,"キーワード").references[0].turn_id == completed.turn_id
        assert memory_call(reopened, "memory_context", first.character_id).snapshot.notes == (first,)
    finally:
        assert reopened.close()


def test_old_base_normal_db_adds_only_known_tables_and_old_store_stays_strict(tmp_path):
    target = NormalTarget.prepare(tmp_path/"synthetic-old-normal",create=True)
    old = Store(target)
    old.open()
    completed = turn(old)
    assert old.close()
    upgraded = NormalStore(NormalTarget.prepare(target.root))
    upgraded.open()
    assert upgraded.snapshot().turns[0].id == completed.turn_id
    assert upgraded.adopt_main("s1-akari", completed.conversation_id).outcome == "committed"
    assert save(upgraded).outcome == "committed"
    schema.verify(upgraded.connection,target.store_id,additional_ddl={**MEMORY_DDL, **CONVERSATION_DDL})
    assert upgraded.connection.execute("PRAGMA user_version").fetchone() == (2,)
    assert upgraded.close()
    before = target.database.read_bytes()
    old_reopen = Store(NormalTarget.prepare(target.root))
    try:
        with pytest.raises(Exception):
            old_reopen.open()
    finally:
        assert old_reopen.close()
    assert target.database.read_bytes() == before


def test_corrupt_memory_row_fails_only_its_character_without_replacement(store):
    first = save(store).note
    other = save(store,cid="s1-hikari").note
    store.connection.execute("UPDATE normal_memory_notes SET body='  unnormalized synthetic  ' WHERE note_id=?",(first.id,))
    assert not store.list_memory(first.character_id).available
    assert store.list_memory(other.character_id).notes == (other,)
    assert memory_call(store, "save_memory", first.character_id,first.id,1,"","overwrite",True).outcome == "unavailable"
    turn(store,text="メモ不整合でも本文保存")
    root=store.target.root
    assert store.close()
    reopened=NormalStore(NormalTarget.prepare(root))
    try:
        assert reopened.open().turns
        assert not reopened.list_memory(first.character_id).available
        assert reopened.connection.execute("SELECT body FROM normal_memory_notes WHERE note_id=?",(first.id,)).fetchone() == ("  unnormalized synthetic  ",)
    finally:
        assert reopened.close()


def test_partial_memory_schema_is_preserved_and_text_remains_available(store):
    save(store)
    store.connection.execute("DROP TABLE normal_memory_notes")
    root=store.target.root
    assert store.close()
    reopened=NormalStore(NormalTarget.prepare(root))
    try:
        reopened.open()
        assert not reopened.list_memory("s1-akari").available
        assert not reopened.connection.execute("SELECT 1 FROM sqlite_schema WHERE name='normal_memory_notes'").fetchone()
        turn(reopened,text="部分的なメモschema欠落でも本文保存")
    finally:
        assert reopened.close()


def test_search_contains_only_same_character_saved_live_success_pairs(store):
    good = turn(store,text="共通キー 合成の成功")
    for status in ("FAILED","CANCELLED","REJECTED","INTERRUPTED","PENDING"):
        turn(store,text="共通キー 合成の失敗",status=status)
    turn(store,cid="s1-hikari",text="共通キー 別キャラクター")
    save(store,"共通キー memoonlykey")
    result=store.search_memory_history("s1-akari","共通キー")
    assert result.available and result.scanned == 1
    assert [r.turn_id for r in result.references] == [good.turn_id]
    reference=result.references[0]
    assert reference.conversation_title and reference.accepted_at_us == good.accepted_at
    assert reference.user == good.user and reference.assistant == "合成の成功応答" and not reference.truncated
    assert not store.search_memory_history("s1-akari","neverpersistedkey").references
    assert not store.search_memory_history("s1-akari","memoonlykey").references


def test_literal_unicode_search_has_finite_candidate_result_and_excerpt_bounds(store):
    for number in range(MAX_HISTORY_CANDIDATES+2):
        turn(store,text=("初回限定目印" if number == 0 else "")+f"synthetic-{number} 同じ検索語")
    result=store.search_memory_history("s1-akari","同じ検索語")
    assert result.scanned == MAX_HISTORY_CANDIDATES and len(result.references) == 5
    assert not store.search_memory_history("s1-akari","初回限定目印").references
    long = turn(store,text="a"*12000+"末尾照合 🌸",answer="b"*12000+"末尾照合")
    result=store.search_memory_history("s1-akari","末尾照合")
    reference=result.references[0]
    assert reference.turn_id == long.turn_id and reference.truncated
    assert "末尾照合" in reference.user and "末尾照合" in reference.assistant
    assert len(reference.user.encode()) <= MAX_HISTORY_EXCERPT_BYTES
    assert len(reference.assistant.encode()) <= MAX_HISTORY_EXCERPT_BYTES
    assert not store.search_memory_history("s1-akari","%_'").references
    assert not store.search_memory_history("s1-akari","").available
    assert not store.search_memory_history("s1-akari","a",6).available


def test_context_reloads_current_selected_rows_excludes_recent_and_never_autopromotes(store):
    note=save(store).note
    one=turn(store,text="synthetic keyword one")
    two=turn(store,text="synthetic keyword two")
    cross=turn(store,cid="s1-hikari",text="synthetic keyword cross")
    context=memory_call(store, "memory_context", note.character_id,"keyword",(one.turn_id,),(two.turn_id,))
    assert context.snapshot.notes == (note,)
    assert [r.turn_id for r in context.references] == [one.turn_id]
    invalid=memory_call(store, "memory_context", note.character_id,"",(cross.turn_id,))
    assert not invalid.search_available and not invalid.references and invalid.snapshot.notes == (note,)
    assert not memory_call(store, "memory_context", note.character_id).references  # Empty query performs no automatic search.
    store.connection.execute("DELETE FROM turns WHERE turn_id=?",(one.turn_id,))
    invalid=memory_call(store, "memory_context", note.character_id,"",(one.turn_id,))
    assert not invalid.search_available and not invalid.references
    assert store.list_memory(note.character_id).notes == (note,)


def test_search_failure_preserves_manual_notes_and_recent_history(store):
    note=save(store).note
    turn(store)
    def hook(stage,*_):
        if stage == "memory_before_search":
            raise OSError("synthetic-private-failure")
    store.hook=hook
    result=store.search_memory_history(note.character_id,"合成")
    assert not result.available and "private" not in result.code
    context=memory_call(store, "memory_context", note.character_id,"合成")
    assert context.snapshot.notes == (note,) and not context.search_available
    assert store.snapshot().history
    turn(store,text="検索失敗後の新規会話")


def test_worker_serializes_memory_cas_and_closes_the_one_existing_owner(tmp_path):
    target=NormalTarget.prepare(tmp_path/"synthetic-worker",create=True)
    observed=[]
    worker=normal_storage(target,CHARACTERS,hook=lambda stage,*_: observed.append(get_ident()) if stage.startswith("memory_") else None)
    try:
        worker.startup.result(10)
        main = worker.submit("create_main", "s1-akari").result(10).snapshot.selected
        first=worker.submit("save_memory","s1-akari",None,None,"","合成メモ",True,main).result(10).note
        a=worker.submit("save_memory",first.character_id,first.id,1,"","合成更新A",True,main)
        b=worker.submit("save_memory",first.character_id,first.id,1,"","合成更新B",True,main)
        assert [a.result(10).outcome,b.result(10).outcome] == ["committed","conflict"]
        assert worker.submit("memory_context",first.character_id,"",(),(),"",main).result(10).snapshot.notes[0].body == "合成更新A"
        assert len(set(observed)) == 1 and observed[0] != get_ident()
    finally:
        assert worker.submit("close").result(10)
        worker._thread.join(5)
        assert worker.physically_closed


def test_japanese_related_search_keeps_bounded_match_evidence(store):
    good=turn(store,text="去年の文化祭では一緒に展示を見た",answer="合成の出典応答")
    turn(store,text="今日は駅まで散歩した",answer="別の合成応答")
    result=store.search_memory_history("s1-akari","前に文化祭に行ったね")
    assert result.available and result.references[0].turn_id == good.turn_id
    assert "文化" in result.references[0].matched_terms and result.references[0].score > 0
    assert len(result.references[0].matched_terms) <= 16


@pytest.mark.parametrize("column,value", [("revision",0),("body",None),("body","x"*5000),("enabled",2),("title",b"invalid-text-domain"),("created_at_us",-1)])
def test_malformed_memory_domain_is_isolated_even_across_reopen(store,column,value):
    first=save(store).note
    store.connection.execute(f"UPDATE normal_memory_notes SET {column}=? WHERE note_id=?",(value,first.id))
    assert not store.list_memory(first.character_id).available
    assert store.connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    root=store.target.root
    assert store.close()
    reopened=NormalStore(NormalTarget.prepare(root))
    try:
        reopened.open()
        assert not reopened.list_memory(first.character_id).available
        turn(reopened,text="メモdomain破損から独立した本文保存")
    finally:
        assert reopened.close()


def test_unknown_schema_and_physical_corruption_keep_global_refusal(tmp_path):
    target=NormalTarget.prepare(tmp_path/"synthetic-unknown",create=True)
    original=NormalStore(target)
    original.open()
    original.connection.execute("CREATE TABLE unknown_synthetic (value TEXT)")
    assert original.close()
    before=target.database.read_bytes()
    reopened=NormalStore(NormalTarget.prepare(target.root))
    try:
        with pytest.raises(Exception):
            reopened.open()
    finally:
        assert reopened.close()
    assert target.database.read_bytes() == before


@pytest.mark.parametrize("stage",["memory_schema_before_commit","memory_schema_after_commit"])
def test_memory_schema_failure_does_not_create_an_empty_replacement_or_lose_turns(tmp_path,stage):
    target=NormalTarget.prepare(tmp_path/("synthetic-"+stage),create=True)
    base=Store(target)
    base.open()
    completed=turn(base)
    assert base.close()
    def hook(where,*_):
        if where == stage:
            raise OSError("synthetic-only-schema-fault")
    normal=NormalStore(NormalTarget.prepare(target.root),hook=hook)
    try:
        snapshot=normal.open()
        assert snapshot.turns[0].id == completed.turn_id
        assert not memory_call(normal, "memory_context", "s1-akari").snapshot.available
        # Refresh reports whichever complete schema is actually durable, and
        # never reconstructs a missing table during an active session.
        refreshed=normal.list_memory("s1-akari")
        assert refreshed.available is (stage == "memory_schema_after_commit")
        turn(normal,text="schema障害後も本文保存")
    finally:
        assert normal.close()


def test_context_excludes_recent_before_ranking_so_older_matches_remain_available(store):
    older=turn(store,text="historicalkeyword older")
    recent=tuple(turn(store,text=f"historicalkeyword recent-{index}").turn_id for index in range(8))
    context=memory_call(store, "memory_context", "s1-akari","historicalkeyword",(),recent)
    assert context.search_available and [reference.turn_id for reference in context.references] == [older.turn_id]


def test_deleted_conversation_is_excluded_but_independent_manual_memory_remains(store):
    note=save(store).note
    saved=turn(store,text="deletedconversationkeyword")
    store.connection.execute("BEGIN IMMEDIATE")
    store.connection.execute("DELETE FROM turns WHERE conversation_id=?",(saved.conversation_id,))
    store.connection.execute("UPDATE conversations SET state='DELETED',title=NULL,deleted_at_us=?,delete_op_id=? WHERE conversation_id=?",(now_us(),identifier(),saved.conversation_id))
    store.connection.commit()
    assert not store.search_memory_history(note.character_id,"deletedconversationkeyword").references
    assert not memory_call(store, "memory_context", note.character_id,"",(saved.turn_id,)).search_available
    assert store.list_memory(note.character_id).notes == (note,)


def test_memory_metadata_mismatch_is_unavailable_without_automatic_repair(store):
    note=save(store).note
    store.connection.execute("UPDATE normal_memory_meta SET store_id=?",(identifier(),))
    root=store.target.root
    assert store.close()
    reopened=NormalStore(NormalTarget.prepare(root))
    try:
        reopened.open()
        assert not reopened.list_memory(note.character_id).available
        assert reopened.connection.execute("SELECT store_id FROM normal_memory_meta").fetchone() != (reopened.target.store_id,)
        turn(reopened,text="記憶識別不一致でも本文保存は独立")
    finally:
        assert reopened.close()

@pytest.mark.parametrize("field", ["note_id","revision","enabled","created_at_us","updated_at_us"])
def test_oversized_corrupt_note_metadata_is_bounded_and_isolated(store, field):
    saved = save(store).note
    store.connection.execute("UPDATE normal_memory_notes SET " + field + "=? WHERE note_id=?",
                             (b"x"*200000, saved.id))
    assert not store.list_memory(saved.character_id).available
    # Domain corruption in this character's memory cannot become prompt data
    # and does not erase or prevent a new canonical text turn.
    turn(store, text="本文は維持")
    assert not store.list_memory(saved.character_id).available
