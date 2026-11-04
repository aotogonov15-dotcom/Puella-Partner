"""S16 memory role boundaries on synthetic SQLite and Qt controls."""
from dataclasses import replace
from types import SimpleNamespace
import json

import pytest
from PySide6.QtWidgets import QMessageBox

from app.normal.memory import MemoryContext, MemoryNote, MemorySnapshot
from app.normal.memory_context import pack_memory
from app.normal.memory_dialog import MemoryDialog
from app.normal.storage import NormalStore, NormalTarget
from app.s1.model import InitialWrite, TerminalWrite, digest, identifier, now_us
from test_normal_window import no_live_io
from test_s12_memory_gui import MemoryController


def saved_turn(store, conversation, word, status="SUCCEEDED"):
    item = next(c for c in store.snapshot(conversation).conversations if c.id == conversation)
    command = InitialWrite(store.target.store_id, item.id, item.character_id, identifier(),
        item.next_seq, "memory-key " + word, now_us(), digest("synthetic-persona"), digest("synthetic-context"))
    assert store.write(command).outcome == "committed"
    final = TerminalWrite(command, identifier(), status,
        "synthetic answer " + word if status == "SUCCEEDED" else None,
        None if status == "SUCCEEDED" else "user_cancelled", max(command.accepted_at, now_us()))
    assert store.write(final).outcome == "committed"
    return command.turn_id


@pytest.fixture
def scoped(tmp_path, qapp):
    target = NormalTarget.prepare(tmp_path / "synthetic-memory", create=True)
    store = NormalStore(target)
    store.open()
    def create(method, cid, title):
        result = getattr(store, method)(cid, title)
        assert result.outcome == "committed", result
        return result.snapshot.selected
    main = create("create_main", "s1-akari", "Main")
    sub = create("create_sub", "s1-akari", "Sub")
    sibling = create("create_sub", "s1-akari", "Other sub")
    other = create("create_main", "s1-hikari", "Other character")
    legacy = identifier()
    stamp = now_us()
    store.connection.execute("INSERT INTO conversations VALUES (?, ?, ?, 'LIVE', ?, ?, 1, 1, 1, NULL, NULL, NULL)",
        (legacy, "s1-akari", "Legacy preserved", stamp, stamp))
    store.connection.execute("INSERT INTO normal_conversation_roles VALUES (?, ?, 'LEGACY', NULL)",
        (legacy, "s1-akari"))
    ids = {"main":main, "sub":sub, "sibling":sibling, "legacy":legacy, "other":other}
    turns = {key:saved_turn(store, value, key) for key,value in ids.items()}
    yield store, ids, turns
    store.hook = lambda *_: None
    assert store.close()


def test_main_memo_is_readable_but_not_editable_from_sub_or_legacy(scoped):
    store, ids, _ = scoped
    result = store.save_memory("s1-akari", title="Synthetic note", body="main-owned",
                               conversation_id=ids["main"])
    assert result.outcome == "committed"
    before = store.connection.execute("SELECT * FROM normal_memory_notes").fetchall()
    for key in ("sub", "sibling", "legacy"):
        read = store.list_memory("s1-akari", ids[key])
        assert read.available and read.notes == (result.note,) and read.conversation_id == ids[key]
        assert read.role == ("LEGACY" if key == "legacy" else "SUB")
        assert store.save_memory("s1-akari", result.note.id, result.note.revision, "",
            "sub rewrite", True, ids[key]).outcome == "readonly"
        assert store.delete_memory("s1-akari", result.note.id, result.note.revision,
                                   ids[key]).outcome == "readonly"
    assert store.connection.execute("SELECT * FROM normal_memory_notes").fetchall() == before
    updated = store.save_memory("s1-akari", result.note.id, result.note.revision, "",
                                "explicit main edit", True, ids["main"])
    assert updated.outcome == "committed" and updated.note.revision == 2


def test_role_aware_store_rejects_unscoped_write_and_context(scoped):
    store, ids, _ = scoped
    assert store.save_memory("s1-akari", body="not scoped").outcome == "readonly"
    memo = store.save_memory("s1-akari", body="main", conversation_id=ids["main"]).note
    assert store.delete_memory("s1-akari", memo.id, memo.revision).outcome == "readonly"
    context = store.memory_context("s1-akari", "memory-key")
    assert not context.snapshot.available and not context.references
    assert context.code == "memory_scope_required"


@pytest.mark.parametrize("role,expected", [
    ("main", {"main"}), ("sub", {"main","sub"}), ("sibling", {"main","sibling"}),
    ("legacy", {"legacy"}), ("other", {"other"})])
def test_automatic_search_uses_only_current_and_allowed_main(scoped, role, expected):
    store, ids, turns = scoped
    cid = "s1-hikari" if role == "other" else "s1-akari"
    context = store.memory_context(cid, "memory-key", conversation_id=ids[role])
    assert context.search_available
    assert {r.turn_id for r in context.references} == {turns[key] for key in expected}
    assert context.conversation_id == ids[role] == context.snapshot.conversation_id


def test_manual_sub_reference_is_explicit_and_not_promoted_to_main_search(scoped):
    store, ids, turns = scoped
    found = store.search_memory_history("s1-akari", "memory-key", 5, ids["main"])
    assert found.available and found.conversation_id == ids["main"]
    assert {r.turn_id for r in found.references} == {turns[key] for key in ("main","sub","sibling","legacy")}
    explicit = store.memory_context("s1-akari", selected_turn_ids=(turns["sub"],),
                                   selected_query="memory-key", conversation_id=ids["main"])
    assert [ref.turn_id for ref in explicit.references] == [turns["sub"]]
    later = store.memory_context("s1-akari", "memory-key", conversation_id=ids["main"])
    assert [ref.turn_id for ref in later.references] == [turns["main"]]
    assert not store.list_memory("s1-akari", ids["main"]).notes


@pytest.mark.parametrize("bad", ["unknown", "other-character"])
def test_wrong_conversation_scope_never_reads_notes_or_references(scoped, bad):
    store, ids, _ = scoped
    store.save_memory("s1-akari", body="main private synthetic", conversation_id=ids["main"])
    conversation = "0"*32 if bad == "unknown" else ids["other"]
    context = store.memory_context("s1-akari", "memory-key", conversation_id=conversation)
    assert not context.snapshot.available and not context.references
    assert not store.list_memory("s1-akari", conversation).available
    assert not store.search_memory_history("s1-akari", "memory-key", 5, conversation).available
    assert store.save_memory("s1-akari", body="wrong", conversation_id=conversation).outcome == "unavailable"


def test_manual_other_character_or_cancelled_turn_is_rejected(scoped):
    store, ids, turns = scoped
    cancelled = saved_turn(store, ids["sub"], "cancelled", "CANCELLED")
    for selected in (turns["other"], cancelled):
        context = store.memory_context("s1-akari", selected_turn_ids=(selected,),
                                        conversation_id=ids["main"])
        assert not context.search_available and not context.references


def test_scoped_context_packer_rejects_same_character_wrong_conversation(scoped):
    store, ids, _ = scoped
    store.save_memory("s1-akari", body="synthetic note", conversation_id=ids["main"])
    context = store.memory_context("s1-akari", conversation_id=ids["sub"])
    good = pack_memory(context, "s1-akari", conversation_id=ids["sub"])
    assert good.notes == 1 and json.loads(good.payload)["character_id"] == "s1-akari"
    bad = pack_memory(context, "s1-akari", conversation_id=ids["main"])
    assert not bad.payload and bad.warning


def test_main_memo_survives_restart_without_sub_write(scoped):
    store, ids, _ = scoped
    created = store.save_memory("s1-akari", body="restart synthetic", conversation_id=ids["main"]).note
    assert store.close()
    reopened = NormalStore(NormalTarget.prepare(store.target.root))
    try:
        reopened.open()
        assert reopened.list_memory("s1-akari", ids["sub"]).notes == (created,)
        assert reopened.save_memory("s1-akari", body="sub", conversation_id=ids["sub"]).outcome == "readonly"
    finally:
        assert reopened.close()


def make_dialog(qapp, role):
    controller = MemoryController()
    controller.snapshot = SimpleNamespace(selected="conversation-a", conversations=(
        SimpleNamespace(id="conversation-a", character_id="character-a", role=role, title="Synthetic "+role),
        SimpleNamespace(id="conversation-b", character_id="character-a", role="MAIN", title="Other")))
    controller.memory_can_edit = role == "MAIN"
    controller.memory_conversation_id = "conversation-a"
    dialog = MemoryDialog(controller, "character-a", "Synthetic character")
    note = MemoryNote("1"*32, "character-a", 1, "Synthetic", "saved body", True, 1, 1)
    controller.finish("list", MemorySnapshot("character-a", (note,), conversation_id="conversation-a", role=role))
    return controller, dialog, note


@pytest.mark.parametrize("role", ["SUB","LEGACY"])
def test_sub_and_legacy_gui_only_reads_main_memos(qapp, role):
    c, dialog, note = make_dialog(qapp, role)
    try:
        assert dialog.note_title.isReadOnly() and dialog.note_body.isReadOnly()
        assert not dialog.new_note_button.isEnabled() and not dialog.save_note_button.isEnabled()
        assert not dialog.delete_note_button.isEnabled()
        assert "メイン会話" in dialog.notes_hint.text() and "参照" in dialog.notes_hint.text()
        assert dialog.notes_list.count() == 1 and dialog.refresh_notes_button.isEnabled()
        before = list(c.calls)
        assert not dialog.new_note() and not dialog.save_note() and not dialog.delete_note()
        assert c.calls == before
    finally:
        dialog._pending_operation = None
        c.memory_busy = False
        dialog.request_close()
        dialog.deleteLater()


def test_same_character_dialog_cannot_apply_after_conversation_switch(qapp):
    c, dialog, note = make_dialog(qapp, "MAIN")
    try:
        dialog.note_body.setPlainText("keep synthetic draft")
        c.snapshot.selected = "conversation-b"
        c.memory_conversation_id = "conversation-b"
        c.changed.emit()
        assert not dialog.save_note_button.isEnabled()
        before = list(c.calls)
        assert not dialog.save_note()
        assert c.calls == before
        dialog._pending_operation = "list"
        c.finish("list", MemorySnapshot("character-a", (replace(note,body="other conversation"),),
                                        conversation_id="conversation-b", role="MAIN"))
        assert dialog.note_body.toPlainText() == "keep synthetic draft"
        assert dialog._pending_operation is None
    finally:
        dialog._pending_operation = None
        c.memory_busy = False
        dialog._original = dialog._values()
        dialog.request_close()
        dialog.deleteLater()

@pytest.fixture
def controller(qapp, tmp_path):
    from app.normal.controller import NormalController
    from test_s1_gui import wait
    controllers, releases = [], []
    def make(*, hook=None, backend_factory=None):
        from app.normal.catalog import Catalog
        from app.normal.storage import normal_storage
        target = NormalTarget.prepare(tmp_path / ("controller-"+str(len(controllers))), create=True)
        catalog = Catalog(target.root/"characters")
        owner = normal_storage(target, catalog.characters, hook=hook)
        c = NormalController(target, mode="http-offline", catalog=catalog, storage=owner,
            backend_factory=backend_factory, close_timeout=.05)
        controllers.append(c)
        wait(qapp, lambda: c.idle_boundary())
        assert c.create_main()
        wait(qapp, lambda: c.idle_boundary())
        return c
    make.releases = releases
    yield make
    for release in releases:
        release.set()
    for c in controllers:
        if c.storage._store:
            c.storage._store.hook = lambda *_: None
        c.begin_close()
        wait(qapp, lambda: c.state == "closed", timeout=8)


def settle(qapp, c):
    from test_s1_gui import wait
    wait(qapp, lambda: c.idle_boundary() and not c.memory_busy, timeout=8)


def test_controller_passes_scope_and_sub_reference_is_one_send_only(qapp, controller):
    from app.normal.controller import synthetic_backend
    requests = []
    def backend(request, control):
        requests.append(request)
        return synthetic_backend(request, control)
    c = controller(backend_factory=backend)
    main = c.snapshot.selected
    cid = c.selected_character_id
    assert c.memory_save(cid, title="Synthetic note", body="main synthetic memory")
    settle(qapp, c)
    assert c.create_sub("Synthetic sub")
    settle(qapp, c)
    sub = c.snapshot.selected
    assert not c.memory_can_edit
    assert not c.memory_save(cid, body="sub must not overwrite")
    assert c.send("subfact unique synthetic event")
    settle(qapp, c)
    assert requests[-1].conversation_id == sub
    assert json.loads(requests[-1].memory_context)["items"][0]["text"] == "main synthetic memory"
    assert c.open_main()
    settle(qapp, c)
    assert c.snapshot.selected == main and c.memory_can_edit
    assert c.memory_search(cid, "subfact")
    settle(qapp, c)
    assert c.memory_results and c.memory_conversation_id == main
    assert all(ref.conversation_id == sub for ref in c.memory_results)
    assert c.memory_apply(cid, [c.memory_results[0].turn_id])
    assert c.send("use selected synthetic reference")
    settle(qapp, c)
    first = json.loads(requests[-1].memory_context)
    assert sum(item["kind"] == "past_conversation" for item in first["items"]) == 1
    assert not c.memory_selected_ids
    assert c.send("next synthetic message")
    settle(qapp, c)
    following = json.loads(requests[-1].memory_context)
    assert all(item["kind"] == "user_note" for item in following["items"])


def test_same_character_switch_discards_delayed_memory_context_without_generation(qapp, controller):
    from threading import Event
    from app.normal.controller import synthetic_backend
    from test_s1_gui import wait
    entered, release = Event(), Event()
    enabled = [False]
    def hook(stage, command, connection):
        if enabled[0] and stage == "memory_before_read":
            entered.set()
            release.wait(5)
    requests = []
    def backend(request, control):
        requests.append(request)
        return synthetic_backend(request, control)
    c = controller(hook=hook, backend_factory=backend)
    main = c.snapshot.selected
    cid = c.selected_character_id
    assert c.memory_save(cid, body="main-note")
    settle(qapp, c)
    assert c.create_sub("Other synthetic conversation")
    settle(qapp, c)
    sub = c.snapshot.selected
    assert c.open_main()
    settle(qapp, c)
    enabled[0] = True
    controller.releases.append(release)
    assert c.send("cancel before acceptance")
    wait(qapp, entered.is_set)
    assert c.switch(sub)
    enabled[0] = False
    release.set()
    wait(qapp, lambda: c.idle_boundary() and c.snapshot.selected == sub, timeout=8)
    assert requests == []
    assert not c.memory_selected_ids and c.memory_conversation_id == ""
    assert c.send("new sub send")
    settle(qapp, c)
    assert len(requests) == 1 and requests[0].conversation_id == sub


def test_scoped_memory_unknown_requires_refresh_and_preserves_main_note(qapp, controller):
    fault = [True]
    def hook(stage, command, connection):
        if fault[0] and stage == "memory_after_commit":
            raise OSError("synthetic post-commit ambiguity")
    c = controller(hook=hook)
    cid, conversation = c.selected_character_id, c.snapshot.selected
    assert c.memory_save(cid, body="durable synthetic note")
    settle(qapp, c)
    assert "未確認" in c.memory_notice
    fault[0] = False
    assert c.memory_list(cid)
    settle(qapp, c)
    assert c.memory_conversation_id == conversation
    assert [note.body for note in c.memory_notes] == ["durable synthetic note"]
