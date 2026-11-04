"""S17 synthetic store operations: exact results, tombstones and pointer repair."""
import json
import os

import pytest

from app.normal.backup import restore_backup, verify_backup
from app.normal.conversations import CONVERSATION_DDL, verify_conversations
from app.normal.storage import NormalStore, NormalTarget
from app.s1.model import InitialWrite, TerminalWrite, digest, identifier, now_us, StoreProblem

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows shared owner")


@pytest.fixture
def opened(tmp_path):
    stores = []
    def make(name="normal", existing=None):
        target = NormalTarget.prepare(existing) if existing else NormalTarget.prepare(tmp_path / name, create=True)
        store = NormalStore(target)
        stores.append(store)
        store.open()
        return store
    yield make
    for store in stores:
        store.hook = lambda *_: None
        if store._conversation_pending is not None:
            store.reconcile_conversations()
        assert store.close()


def selected(store):
    snap = store.snapshot()
    return next(item for item in snap.conversations if item.id == snap.selected)


def success_turn(store, text="synthetic searchable turn"):
    current = selected(store)
    initial = InitialWrite(store.target.store_id, current.id, current.character_id, identifier(), current.next_seq,
        text, now_us(), digest("synthetic persona"), digest("synthetic context"))
    assert store.write(initial).outcome == "committed"
    assert store.write(TerminalWrite(initial, identifier(), "SUCCEEDED", "synthetic reply", None,
        max(now_us(), initial.accepted_at))).outcome == "committed"
    return initial


def main_sub(store):
    main = store.create_main("s1-akari").snapshot.selected
    sub = store.create_sub("s1-akari", "synthetic sub").snapshot.selected
    return main, sub


def test_rename_preserves_bodies_notes_roles_and_schema(opened):
    store = opened()
    main, sub = main_sub(store)
    success_turn(store)
    assert store.save_memory("s1-akari", None, None, "synthetic note", "synthetic memory", True, conversation_id=main).outcome == "committed"
    before = selected(store)
    turns = store.connection.execute("SELECT * FROM turns").fetchall()
    notes = store.connection.execute("SELECT rowid,* FROM normal_memory_notes").fetchall()
    roles = store.connection.execute("SELECT * FROM normal_conversation_roles").fetchall()
    ddl = dict(store.connection.execute("SELECT name,sql FROM sqlite_schema WHERE name LIKE 'normal_conversation_%'"))
    opid = identifier()
    result = store.rename_conversation("s1-akari", sub, before.revision, "  合成🌸の会話  ", opid)
    assert result.outcome == "committed" and result.operation_id == opid
    renamed = selected(store)
    assert renamed.title == "  合成🌸の会話  "
    assert (renamed.revision, renamed.title_revision) == (before.revision + 1, before.title_revision + 1)
    assert store.connection.execute("SELECT * FROM turns").fetchall() == turns
    assert store.connection.execute("SELECT rowid,* FROM normal_memory_notes").fetchall() == notes
    assert store.connection.execute("SELECT * FROM normal_conversation_roles").fetchall() == roles
    assert ddl == CONVERSATION_DDL
    assert store.rename_conversation("s1-akari", sub, before.revision, renamed.title, opid).outcome == "committed"
    store.snapshot(main)
    current = selected(store)
    assert store.rename_conversation("s1-akari", main, current.revision, "renamed main", identifier()).outcome == "committed"


@pytest.mark.parametrize("title", ["", " \u3000\t", "x" * 81, "bad\nname", "bad\x7fname", "bad\u2028name", None, 42])
def test_invalid_rename_is_rejected_without_mutation(opened, title):
    store = opened()
    main, sub = main_sub(store)
    before = store.connection.execute("SELECT * FROM conversations").fetchall()
    result = store.rename_conversation("s1-akari", sub, selected(store).revision, title, identifier())
    assert result.outcome == "conflict" and result.code == "conversation_title_invalid"
    assert store.connection.execute("SELECT * FROM conversations").fetchall() == before


def test_rename_allows_schema_title_boundary_and_legacy(opened):
    store = opened()
    main = store.create_main("s1-akari").snapshot.selected
    store.connection.execute("UPDATE normal_conversation_roles SET role='LEGACY',main_id=NULL")
    before = selected(store)
    assert store.rename_conversation("s1-akari", main, before.revision, "界" * 80, identifier()).outcome == "committed"
    assert selected(store).role == "LEGACY"


@pytest.mark.parametrize("operation", ["rename", "delete"])
@pytest.mark.parametrize("bad", ["character", "missing-character", "revision", "boolean", "opid", "id"])
def test_management_rejects_stale_scope_and_invalid_identity(opened, operation, bad):
    store = opened()
    main, sub = main_sub(store)
    before = store.connection.execute("SELECT * FROM conversations").fetchall()
    character, cid, revision, opid = "s1-akari", sub, selected(store).revision, identifier()
    if bad == "character": character = "s1-hikari"
    elif bad == "missing-character": character = "unavailable-synthetic-character"
    elif bad == "revision": revision += 1
    elif bad == "boolean": revision = True
    elif bad == "opid": opid = "invalid"
    elif bad == "id": cid = "invalid"
    result = (store.rename_conversation(character, cid, revision, "new title", opid) if operation == "rename"
              else store.delete_conversation(character, cid, revision, opid))
    assert result.outcome == "conflict"
    assert store.connection.execute("SELECT * FROM conversations").fetchall() == before


def test_sub_delete_erases_only_target_turns_and_excludes_search_preserving_notes(opened, tmp_path):
    store = opened()
    main, sub = main_sub(store)
    deleted_turn = success_turn(store)
    assert store.save_memory("s1-akari", None, None, "synthetic note", "independent synthetic note", True, conversation_id=main).outcome == "committed"
    notes = store.connection.execute("SELECT rowid,* FROM normal_memory_notes").fetchall()
    sibling = store.create_sub("s1-akari", "sibling").snapshot.selected
    kept_turn = success_turn(store, "synthetic sibling searchable")
    other = store.create_main("s1-hikari").snapshot.selected
    other_turn = success_turn(store, "synthetic other character")
    store.snapshot(sub)
    target = selected(store)
    opid = identifier()
    result = store.delete_conversation("s1-akari", sub, target.revision, opid)
    assert result.outcome == "committed" and result.operation_id == opid and result.snapshot.selected == main
    assert sub not in {item.id for item in result.snapshot.conversations}
    tombstone = store.connection.execute("SELECT state,title,revision,delete_op_id FROM conversations WHERE conversation_id=?", (sub,)).fetchone()
    assert tombstone == ("DELETED", None, target.revision + 1, opid)
    assert store.connection.execute("SELECT role,main_id FROM normal_conversation_roles WHERE conversation_id=?", (sub,)).fetchone() == ("LEGACY", None)
    assert store.connection.execute("SELECT turn_id FROM turns ORDER BY turn_id").fetchall() == sorted([(kept_turn.turn_id,), (other_turn.turn_id,)])
    assert store.connection.execute("SELECT rowid,* FROM normal_memory_notes").fetchall() == notes
    found = store.search_memory_history("s1-akari", "searchable")
    assert found.available and deleted_turn.turn_id not in {item.turn_id for item in found.references}
    verify_conversations(store.connection, store.target.store_id)
    assert store.delete_conversation("s1-akari", sub, target.revision, opid).outcome == "committed"
    assert store.delete_conversation("s1-akari", sub, target.revision, identifier()).outcome == "conflict"
    assert store.select_character("s1-hikari").selected == other
    source, destination = tmp_path / "deleted-sub-backup", tmp_path / "deleted-sub-restored"
    assert store.create_backup(source).outcome == "complete"
    assert restore_backup(source, destination).outcome == "complete"
    fresh = opened(existing=destination)
    assert fresh.connection.execute("SELECT rowid,* FROM normal_memory_notes").fetchall() == notes
    assert sub not in {item.id for item in fresh.snapshot().conversations}
    assert fresh.connection.execute("SELECT turn_id FROM turns ORDER BY turn_id").fetchall() == sorted([(kept_turn.turn_id,), (other_turn.turn_id,)])


def test_main_delete_is_refused_even_without_sub(opened):
    store = opened()
    main = store.create_main("s1-akari").snapshot.selected
    before = store.connection.execute("SELECT * FROM conversations").fetchall()
    result = store.delete_conversation("s1-akari", main, selected(store).revision, identifier())
    assert result.outcome == "conflict" and result.code == "conversation_main_delete_unsupported"
    assert store.connection.execute("SELECT * FROM conversations").fetchall() == before


def test_last_legacy_delete_removes_pointer_and_backup_restores_empty_without_creating_main(opened, tmp_path):
    store = opened()
    cid = store.create_main("s1-akari").snapshot.selected
    success_turn(store)
    store.connection.execute("UPDATE normal_conversation_roles SET role='LEGACY',main_id=NULL")
    assert (store.target.root / "selection.json").exists()
    result = store.delete_conversation("s1-akari", cid, selected(store).revision, identifier())
    assert result.outcome == "committed" and result.snapshot.selected == "" and result.snapshot.turns == ()
    assert not result.snapshot.selection_repair_needed and not (store.target.root / "selection.json").exists()
    source, destination = tmp_path / "backup", tmp_path / "restored"
    assert store.create_backup(source).outcome == "complete"
    assert verify_backup(source).outcome == "complete"
    assert restore_backup(source, destination).outcome == "complete"
    fresh = opened(existing=destination)
    assert fresh.snapshot().conversations == () and fresh.snapshot().selected == ""
    assert fresh.connection.execute("SELECT role FROM normal_conversation_roles").fetchall() == [("LEGACY",)]


@pytest.mark.parametrize("kind", ["rename", "delete"])
@pytest.mark.parametrize("phase,expected", [("conversation_before_commit", "absent"), ("conversation_after_commit", "committed")])
def test_management_failures_reconcile_exact_operation_without_repeating_mutation(opened, kind, phase, expected):
    store = opened()
    main, sub = main_sub(store)
    success_turn(store)
    before = selected(store)
    original_turns = store.connection.execute("SELECT * FROM turns").fetchall()
    opid, fired = identifier(), []
    def hook(stage, command, _):
        if stage == phase and not fired:
            fired.append(True)
            raise OSError("synthetic failure")
    store.hook = hook
    result = (store.rename_conversation("s1-akari", sub, before.revision, "renamed", opid) if kind == "rename"
              else store.delete_conversation("s1-akari", sub, before.revision, opid))
    assert result.outcome == expected and result.operation_id == opid and result.snapshot is not None
    assert not store.conversation_status() and store.connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert store.connection.execute("SELECT revision FROM conversations WHERE conversation_id=?", (sub,)).fetchone() == (before.revision + (expected == "committed"),)
    if kind == "rename" or expected == "absent":
        assert store.connection.execute("SELECT * FROM turns").fetchall() == original_turns
    else:
        assert store.connection.execute("SELECT * FROM turns").fetchall() == []


def test_pending_delete_retains_same_intent_and_blocks_shared_database(opened, tmp_path):
    store = opened()
    main, sub = main_sub(store)
    success_turn(store)
    revision, opid, blocked = selected(store).revision, identifier(), [True]
    def hook(stage, command, _):
        if blocked[0] and stage in ("conversation_after_commit", "conversation_before_fence"):
            raise OSError("synthetic uncertain boundary")
    store.hook = hook
    result = store.delete_conversation("s1-akari", sub, revision, opid)
    assert result.outcome == "pending" and result.operation_id == opid
    assert store.delete_conversation("s1-akari", sub, revision, identifier()).operation_id == opid
    with pytest.raises(StoreProblem): store.snapshot()
    assert store.create_backup(tmp_path / "refused").outcome == "rejected"
    blocked[0] = False
    settled = store.reconcile_conversations()
    assert settled.outcome == "committed" and settled.operation_id == opid and settled.snapshot.selected == main
    assert store.connection.execute("SELECT revision FROM conversations WHERE conversation_id=?", (sub,)).fetchone() == (revision + 1,)
    assert store.reconcile_conversations().operation_id is None


def test_snapshot_failure_retains_committed_delete_witness_for_reconcile(opened, monkeypatch):
    store = opened()
    main, sub = main_sub(store)
    revision, opid = selected(store).revision, identifier()
    original = store._snapshot_data
    def fail(*args, **kwargs): raise OSError("synthetic snapshot failure")
    monkeypatch.setattr(store, "_snapshot_data", fail)
    result = store.delete_conversation("s1-akari", sub, revision, opid)
    assert result.outcome == "pending" and result.operation_id == opid and store.conversation_status()
    monkeypatch.setattr(store, "_snapshot_data", original)
    result = store.reconcile_conversations()
    assert result.outcome == "committed" and result.operation_id == opid and result.snapshot.selected == main
    assert store.connection.execute("SELECT revision FROM conversations WHERE conversation_id=?", (sub,)).fetchone() == (revision + 1,)


@pytest.mark.parametrize("kind", ["rename", "delete"])
def test_management_rejects_pending_turn(opened, kind):
    store = opened()
    main, sub = main_sub(store)
    current = selected(store)
    initial = InitialWrite(store.target.store_id, sub, "s1-akari", identifier(), current.next_seq,
        "synthetic pending", now_us(), digest("persona"), digest("context"))
    assert store.write(initial).outcome == "committed"
    revision = selected(store).revision
    result = (store.rename_conversation("s1-akari", sub, revision, "name", identifier()) if kind == "rename"
              else store.delete_conversation("s1-akari", sub, revision, identifier()))
    assert result.outcome == "conflict" and result.code == "conversation_turn_pending"
    assert store.connection.execute("SELECT status FROM turns").fetchall() == [("PENDING",)]


@pytest.mark.parametrize("broken", [b"{broken", b'{"conversation_id":"missing"}', b'{"conversation_id":"00000000000000000000000000000000","extra":1}'])
def test_broken_selection_is_preserved_until_explicit_repair(opened, tmp_path, broken):
    store = opened()
    main, sub = main_sub(store)
    pointer = store.target.root / "selection.json"
    revision = selected(store).revision
    pointer.write_bytes(broken)
    result = store.delete_conversation("s1-akari", sub, revision, identifier())
    assert result.outcome == "committed" and result.snapshot.selection_repair_needed
    assert pointer.read_bytes() == broken
    assert store.create_backup(tmp_path / "refused").outcome != "complete"
    repaired = store.repair_selection()
    assert repaired.outcome == "committed" and not repaired.snapshot.selection_repair_needed
    assert json.loads(pointer.read_bytes()) == {"conversation_id": main}
    assert store.create_backup(tmp_path / "valid").outcome == "complete"


def test_selection_publish_failure_keeps_database_success_and_explicit_repair(opened, tmp_path):
    store = opened()
    main, sub = main_sub(store)
    revision, opid = selected(store).revision, identifier()
    def hook(stage, *_):
        if stage == "selection_before_publish": raise OSError("synthetic auxiliary failure")
    store.hook = hook
    result = store.delete_conversation("s1-akari", sub, revision, opid)
    assert result.outcome == "committed" and result.operation_id == opid
    assert result.snapshot.selection_repair_needed and result.snapshot.warning
    assert store.connection.execute("SELECT state FROM conversations WHERE conversation_id=?", (sub,)).fetchone() == ("DELETED",)
    assert store.repair_selection().outcome == "conflict"
    store.hook = lambda *_: None
    assert store.repair_selection().outcome == "committed"
    assert json.loads((store.target.root / "selection.json").read_bytes()) == {"conversation_id": main}
    assert store.create_backup(tmp_path / "valid").outcome == "complete"


def test_empty_selection_repair_removes_broken_pointer_only_after_explicit_request(opened):
    store = opened()
    pointer = store.target.root / "selection.json"
    pointer.write_bytes(b"synthetic broken pointer")
    assert store.snapshot().selection_repair_needed and pointer.exists()
    assert store.repair_selection().outcome == "committed"
    assert not pointer.exists()


def test_delete_restart_excludes_tombstone_without_schema_upgrade(opened):
    store = opened()
    main, sub = main_sub(store)
    success_turn(store)
    assert store.delete_conversation("s1-akari", sub, selected(store).revision, identifier()).outcome == "committed"
    root = store.target.root
    assert store.close()
    fresh = opened(existing=root)
    assert fresh.snapshot().selected == main
    assert {item.id for item in fresh.snapshot().conversations} == {main}
    assert fresh.connection.execute("PRAGMA user_version").fetchone() == (2,)
    assert fresh.connection.execute("SELECT schema_version FROM normal_conversation_meta").fetchone() == (1,)


@pytest.mark.parametrize("kind", ["rename", "delete"])
def test_operation_id_cannot_be_reused_for_another_target_or_action(opened, kind):
    store = opened()
    main, sub = main_sub(store)
    opid = identifier()
    current = selected(store)
    assert store.rename_conversation("s1-akari", sub, current.revision, "first name", opid).outcome == "committed"
    main_row = next(item for item in store.snapshot().conversations if item.id == main)
    assert store.rename_conversation("s1-akari", main, main_row.revision, "other name", opid).code == "conversation_operation_id_conflict"
    current = next(item for item in store.snapshot().conversations if item.id == sub)
    result = (store.rename_conversation("s1-akari", sub, current.revision, "second name", opid) if kind == "rename"
              else store.delete_conversation("s1-akari", sub, current.revision, opid))
    assert result.outcome == "conflict" and result.code == "conversation_operation_id_conflict"


@pytest.mark.parametrize("kind", ["rename", "delete"])
def test_revision_rechecked_inside_sqlite_transaction(opened, kind):
    store = opened()
    main, sub = main_sub(store)
    current, fired = selected(store), []
    def hook(stage, command, connection):
        if stage == "conversation_before_begin" and not fired:
            fired.append(True)
            connection.execute("UPDATE conversations SET title='synthetic newer title',revision=revision+1,title_revision=title_revision+1 WHERE conversation_id=?", (sub,))
    store.hook = hook
    result = (store.rename_conversation("s1-akari", sub, current.revision, "old intent", identifier()) if kind == "rename"
              else store.delete_conversation("s1-akari", sub, current.revision, identifier()))
    assert result.outcome == "conflict" and store.conversation_status()
    assert store.connection.execute("SELECT state,title,revision FROM conversations WHERE conversation_id=?", (sub,)).fetchone() == ("LIVE", "synthetic newer title", current.revision + 1)


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("kind", ["extra", "oversize", "duplicate", "utf16", "bom"])
def test_invalid_selection_on_restart_is_preserved_before_legacy_snapshot(opened, kind, restart):
    store = opened()
    main, sub = main_sub(store)
    root = store.target.root
    before = store.connection.execute("SELECT * FROM conversations").fetchall()
    if restart:
        assert store.close()
    if kind == "extra":
        raw = json.dumps({"conversation_id": sub, "unrecognized": True}).encode()
    elif kind == "oversize":
        raw = b" " * 4096 + json.dumps({"conversation_id": sub}).encode()
    elif kind == "duplicate":
        raw = ('{"conversation_id":"' + main + '","conversation_id":"' + sub + '"}').encode()
    elif kind == "utf16":
        raw = json.dumps({"conversation_id": sub}).encode("utf-16")
    else:
        raw = json.dumps({"conversation_id": sub}).encode("utf-8-sig")
    pointer = root / "selection.json"
    pointer.write_bytes(raw)
    fresh = opened(existing=root) if restart else store
    snapshot = fresh.snapshot()
    assert pointer.read_bytes() == raw
    assert snapshot.selection_repair_needed and snapshot.warning
    assert snapshot.selected == sub
    assert fresh.connection.execute("SELECT * FROM conversations").fetchall() == before
    assert fresh.repair_selection().outcome == "committed"
    assert not fresh.snapshot().selection_repair_needed
    assert json.loads(pointer.read_bytes()) == {"conversation_id": sub}
