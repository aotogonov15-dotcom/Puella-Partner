"""S16 owner-thread conversation roles/navigation and portable backup, synthetic only."""
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

import pytest

from app.normal.backup import restore_backup, verify_backup
from app.normal.conversations import CONVERSATION_DDL, ConversationResult
from app.normal.memory import MemoryStoreMixin, MEMORY_DDL
from app.normal.storage import NormalStore, NormalTarget, normal_storage
from app.s1.model import CHARACTERS, InitialWrite, TerminalWrite, digest, identifier, now_us, StoreProblem
from app.s1.storage import Store

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows shared owner")


@pytest.fixture
def opened(tmp_path):
    stores = []
    def make(name="normal", *, hook=None, existing=None):
        target = NormalTarget.prepare(existing) if existing else NormalTarget.prepare(tmp_path / name, create=True)
        s = NormalStore(target, hook)
        stores.append(s)
        s.open()
        return s
    yield make
    for s in stores:
        s.hook = lambda *_: None
        if s._conversation_pending is not None:
            s.reconcile_conversations()
        s._memory_fence_pending = False
        assert s.close()


def success_turn(s, text):
    c = next(c for c in s.snapshot().conversations if c.id == s.snapshot().selected)
    first = InitialWrite(s.target.store_id, c.id, c.character_id, identifier(), c.next_seq,
        text, now_us(), digest("synthetic-persona"), digest("synthetic-context"))
    assert s.write(first).outcome == "committed"
    terminal = TerminalWrite(first, identifier(), "SUCCEEDED", "synthetic reply", None, max(now_us(), first.accepted_at))
    assert s.write(terminal).outcome == "committed"
    return first


def test_first_main_is_explicit_and_sub_requires_main(opened):
    s = opened()
    snap = s.snapshot()
    assert snap.character_id == "s1-akari" and snap.selected == "" and snap.conversations == ()
    assert not (s.target.root / "selection.json").exists()
    reject = s.create_sub("s1-akari")
    assert reject.outcome == "conflict" and reject.snapshot is not None
    main = s.create_main("s1-akari")
    assert main.outcome == "committed" and len(main.snapshot.conversations) == 1
    assert main.snapshot.conversations[0].role == "MAIN"
    assert "あかり" in main.snapshot.conversations[0].title
    again = s.create_main("s1-akari")
    assert again.outcome == "conflict" and again.snapshot is not None
    sub = s.create_sub("s1-akari", "synthetic sub")
    assert sub.outcome == "committed" and len(sub.snapshot.conversations) == 2
    selected = next(c for c in sub.snapshot.conversations if c.id == sub.snapshot.selected)
    assert selected.role == "SUB" and selected.main_id == main.snapshot.selected


def test_catalog_sync_never_creates_conversations(opened):
    s = opened()
    snapshot = s.sync_characters((*CHARACTERS, ("new-synthetic", "New", "Synthetic")))
    assert snapshot.conversations == ()
    assert s.select_character("new-synthetic").selected == ""
    assert s.create_main("new-synthetic").outcome == "committed"
    assert len(s.snapshot().conversations) == 1


def test_context_and_last_conversation_are_separate_and_restart(opened):
    s = opened()
    main = s.create_main("s1-akari").snapshot.selected
    first = success_turn(s, "synthetic main")
    sub = s.create_sub("s1-akari", "synthetic sub").snapshot.selected
    assert s.snapshot().history == ()
    second = success_turn(s, "synthetic sub")
    s.snapshot(main)
    assert s.snapshot().turns[0].id == first.turn_id
    assert len(s.snapshot().history) == 1
    s.snapshot(sub)
    other = s.create_main("s1-hikari").snapshot.selected
    assert s.snapshot().history == ()
    assert s.select_character("s1-akari").selected == sub
    root = s.target.root
    assert s.close()
    reloaded = opened(existing=root)
    assert reloaded.snapshot().selected == sub
    assert reloaded.snapshot().turns[0].id == second.turn_id
    assert reloaded.select_character("s1-hikari").selected == other


def test_empty_character_resume_does_not_switch_to_other_char(opened):
    s = opened()
    s.create_main("s1-akari")
    assert s.select_character("s1-hikari").selected == ""
    root = s.target.root
    assert s.close()
    reloaded = opened(existing=root)
    assert reloaded.snapshot().character_id == "s1-hikari"
    assert reloaded.snapshot().selected == "" and reloaded.snapshot().turns == ()


def test_legacy_roles_preserve_turns_notes_and_require_explicit_adoption(tmp_path, opened):
    class OldNormal(MemoryStoreMixin, Store):
        pass
    root = tmp_path / "old-normal"
    old = OldNormal(NormalTarget.prepare(root, create=True))
    try:
        old.open()
        old._initialize_memory()
        cid = old.snapshot().selected
        success_turn(old, "synthetic legacy")
        assert old.save_memory("s1-akari", None, None, "synthetic note", "synthetic memory", True).outcome == "committed"
        turns = old.connection.execute("SELECT * FROM turns").fetchall()
        notes = old.connection.execute("SELECT * FROM normal_memory_notes").fetchall()
    finally:
        assert old.close()
    s = opened(existing=root)
    assert all(c.role == "LEGACY" for c in s.snapshot().conversations)
    assert s.connection.execute("SELECT * FROM turns").fetchall() == turns
    assert s.connection.execute("SELECT * FROM normal_memory_notes").fetchall() == notes
    adopted = s.adopt_main("s1-akari", cid)
    assert adopted.outcome == "committed" and adopted.snapshot.selected == cid
    assert next(c for c in adopted.snapshot.conversations if c.id == cid).role == "MAIN"
    assert s.connection.execute("SELECT * FROM turns").fetchall() == turns
    assert s.connection.execute("SELECT * FROM normal_memory_notes").fetchall() == notes
    assert s.adopt_main("s1-hikari", cid).outcome == "conflict"


@pytest.mark.parametrize("phase, expected", [
    ("conversation_before_commit", "absent"),
    ("conversation_after_commit", "committed"),
])
def test_creation_failure_is_fenced_and_exact_outcome_inspected(opened, phase, expected):
    s = opened()
    failed = [False]
    def hook(stage, command, connection):
        if stage == phase and not failed[0]:
            failed[0] = True
            raise OSError("synthetic")
    s.hook = hook
    opid = identifier()
    result = s.create_main("s1-akari", "stable synthetic", opid)
    assert result.outcome == expected and result.snapshot is not None
    assert s._conversation_pending is None
    count = s.connection.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
    assert count == (1 if expected == "committed" else 0)
    s.hook = lambda *_: None
    if expected == "committed":
        assert s.create_main("s1-akari", "stable synthetic", opid).outcome == "committed"
        assert s.connection.execute("SELECT COUNT(*) FROM conversations").fetchone() == (1,)


def test_pending_fence_blocks_shared_db_until_explicit_reconcile(opened):
    s = opened()
    blocked = [True]
    def hook(stage, command, connection):
        if blocked[0] and stage in ("conversation_after_commit", "conversation_before_fence"):
            raise OSError("synthetic")
    s.hook = hook
    result = s.create_main("s1-akari")
    assert result.outcome == "pending" and s._conversation_pending is not None
    with pytest.raises(StoreProblem):
        s.snapshot()
    assert s.create_backup(s.target.root.parent / "blocked-backup").outcome == "rejected"
    blocked[0] = False
    settled = s.reconcile_conversations()
    assert settled.outcome == "committed" and s._conversation_pending is None
    assert len(settled.snapshot.conversations) == 1


def test_navigation_commit_unknown_can_be_reconciled_without_creation(opened):
    s = opened()
    s.create_main("s1-akari")
    blocked = [True]
    def hook(stage, command, connection):
        if blocked[0] and stage in ("conversation_after_commit", "conversation_before_fence"):
            raise OSError("synthetic")
    s.hook = hook
    with pytest.raises(StoreProblem):
        s.select_character("s1-hikari")
    assert s._conversation_pending is not None
    blocked[0] = False
    result = s.reconcile_conversations()
    assert result.outcome == "committed" and result.snapshot.character_id == "s1-hikari"
    assert result.snapshot.selected == ""
    assert len(result.snapshot.conversations) == 1


def test_backup_restore_preserves_roles_navigation_and_empty_selection(opened, tmp_path):
    s = opened()
    main = s.create_main("s1-akari").snapshot.selected
    sub = s.create_sub("s1-akari", "Synthetic").snapshot.selected
    s.select_character("s1-hikari")
    backup = tmp_path / "backup"
    assert s.create_backup(backup).outcome == "complete"
    assert verify_backup(backup).outcome == "complete"
    restored = tmp_path / "restored"
    assert restore_backup(backup, restored).outcome == "complete"
    fresh = opened(existing=restored)
    assert fresh.snapshot().character_id == "s1-hikari" and fresh.snapshot().selected == ""
    assert fresh.select_character("s1-akari").selected == sub
    assert fresh._conversation_scope("s1-akari", main) == ("MAIN", main)
    assert fresh._conversation_scope("s1-akari", sub) == ("SUB", main)


@pytest.mark.parametrize("corruption", ["partial", "parent", "navigation", "unknown-extension"])
def test_corrupt_roles_refuse_open_and_backup_without_modifying_db(opened, tmp_path, corruption):
    s = opened()
    main = s.create_main("s1-akari").snapshot.selected
    sub = s.create_sub("s1-akari").snapshot.selected
    other = s.create_main("s1-hikari").snapshot.selected
    root = s.target.root
    assert s.close()
    connection = sqlite3.connect(s.target.database)
    if corruption == "partial":
        connection.execute("DROP INDEX normal_conversation_selected")
    elif corruption == "parent":
        connection.execute("UPDATE normal_conversation_roles SET main_id=? WHERE conversation_id=?", (other, sub))
    elif corruption == "navigation":
        connection.execute("UPDATE normal_conversation_navigation SET conversation_id=? WHERE character_id='s1-akari'", (other,))
    else:
        connection.execute("CREATE TABLE unknown_extension (value)")
    connection.commit()
    connection.close()
    before = sha256(s.target.database.read_bytes()).hexdigest()
    rejected = NormalStore(NormalTarget.prepare(root))
    try:
        with pytest.raises(Exception):
            rejected.open()
    finally:
        assert rejected.close()
    assert sha256(s.target.database.read_bytes()).hexdigest() == before


def test_older_store_rejects_extension_without_rewriting(opened):
    s = opened()
    s.create_main("s1-akari")
    root = s.target.root
    assert s.close()
    before = sha256(s.target.database.read_bytes()).hexdigest()
    old = Store(NormalTarget.prepare(root))
    try:
        with pytest.raises(Exception):
            old.open()
    finally:
        assert old.close()
    assert sha256(s.target.database.read_bytes()).hexdigest() == before

def test_empty_normal_store_can_be_backed_up_and_restored_without_initializing_chat(opened, tmp_path):
    s = opened()
    source = tmp_path / "empty-backup"
    assert s.create_backup(source).outcome == "complete"
    assert verify_backup(source).outcome == "complete"
    manifest = json.loads((source / "manifest.json").read_bytes())
    assert "selection.json" not in manifest["files"]
    destination = tmp_path / "empty-restored"
    assert restore_backup(source, destination).outcome == "complete"
    reopened = opened(existing=destination)
    assert reopened.snapshot().selected == ""
    assert reopened.snapshot().conversations == ()


def test_partial_memory_remains_unavailable_but_canonical_text_is_usable(opened):
    s = opened()
    main = s.create_main("s1-akari").snapshot.selected
    root = s.target.root
    assert s.close()
    c = sqlite3.connect(s.target.database)
    c.execute("DROP TABLE normal_memory_notes")
    c.commit()
    c.close()
    reopened = opened(existing=root)
    result = reopened.list_memory("s1-akari", main)
    assert not result.available and result.database_available
    first = success_turn(reopened, "synthetic text survives optional memory failure")
    assert reopened.snapshot().turns[0].id == first.turn_id
    assert reopened.create_backup(root.parent / "unavailable-memory-backup").outcome == "rejected"


@pytest.mark.parametrize("phase", ["memory_schema_before_commit", "memory_schema_after_commit"])
def test_memory_initialization_failure_does_not_disable_explicit_text_chat(opened, phase):
    failed = [False]
    def hook(stage, command, connection):
        if stage == phase and not failed[0]:
            failed[0] = True
            raise OSError("synthetic optional memory failure")
    s = opened(hook=hook)
    main = s.create_main("s1-akari")
    assert main.outcome == "committed"
    first = success_turn(s, "synthetic text with unavailable memory")
    assert s.snapshot().turns[0].id == first.turn_id


@pytest.mark.parametrize("corruption", ["parent", "navigation", "missing-role"])
def test_tampered_role_backup_is_rejected_read_only(opened, tmp_path, corruption):
    s = opened()
    s.create_main("s1-akari")
    sub = s.create_sub("s1-akari").snapshot.selected
    other = s.create_main("s1-hikari").snapshot.selected
    source = tmp_path / "role-backup"
    assert s.create_backup(source).outcome == "complete"
    database = source / "data" / "conversations/conversations.sqlite3"
    c = sqlite3.connect(database)
    if corruption == "parent":
        c.execute("UPDATE normal_conversation_roles SET main_id=? WHERE conversation_id=?", (other, sub))
    elif corruption == "navigation":
        c.execute("UPDATE normal_conversation_navigation SET conversation_id=? WHERE character_id='s1-akari'", (other,))
    else:
        c.execute("DELETE FROM normal_conversation_roles WHERE conversation_id=?", (sub,))
    c.commit()
    c.close()
    manifest_path = source / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    raw = database.read_bytes()
    manifest["files"]["conversations/conversations.sqlite3"] = {"size": len(raw), "sha256": sha256(raw).hexdigest()}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    before = {str(p.relative_to(source)): sha256(p.read_bytes()).hexdigest()
              for p in source.rglob("*") if p.is_file()}
    assert verify_backup(source).outcome == "rejected"
    assert restore_backup(source, tmp_path / "refused").outcome == "rejected"
    assert not (tmp_path / "refused").exists()
    assert before == {str(p.relative_to(source)): sha256(p.read_bytes()).hexdigest()
                      for p in source.rglob("*") if p.is_file()}


def test_worker_returns_structured_creation_result_on_the_existing_owner_thread(tmp_path):
    target = NormalTarget.prepare(tmp_path / "worker", create=True)
    worker = normal_storage(target, CHARACTERS)
    try:
        assert worker.startup.result(timeout=3).conversations == ()
        result = worker.submit("create_main", "s1-akari", "", identifier()).result(timeout=3)
        assert isinstance(result, ConversationResult) and result.outcome == "committed"
        main = result.snapshot.selected
        assert worker.submit("snapshot", main).result(timeout=3).selected == main
        blocked = worker.submit("create_main", "s1-akari").result(timeout=3)
        assert blocked.outcome == "conflict" and blocked.snapshot is not None
    finally:
        assert worker.submit("close").result(timeout=3)
        assert worker.physically_closed

def test_sub_without_a_nonnull_existing_main_is_rejected(opened, tmp_path):
    from app.normal.conversations import verify_conversations
    s=opened()
    main=s.create_main("s1-akari")
    assert main.outcome=="committed"
    s.connection.execute("UPDATE normal_conversation_roles SET role='SUB',main_id=NULL")
    with pytest.raises(StoreProblem):
        verify_conversations(s.connection,s.target.store_id)
    result=s.create_backup(tmp_path/"invalid-orphan-sub-backup")
    assert result.outcome in ("rejected", "partial")
    assert verify_backup(tmp_path/"invalid-orphan-sub-backup").outcome == "rejected"
