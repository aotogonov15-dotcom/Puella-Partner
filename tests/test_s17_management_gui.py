"""S17 normal GUI management with synthetic storage and resource-free spies."""
from concurrent.futures import Future
from dataclasses import replace
from threading import Event
import json
import sqlite3

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox
from app.normal.conversation_dialog import ConversationManagementDialog
from app.normal.conversations import ConversationResult
from app.normal.storage import NormalTarget
from app.s1.model import TerminalWrite
from test_normal_window import gui, no_live_io
from test_s1_gui import wait
from test_s8_window import SpyAudio


def settle(qapp, c):
    wait(qapp, lambda: c.state == "idle" and not c.conversation_busy
         and c.active is None and c._pending is None and not c.memory_busy, timeout=6)


def sub(qapp, c, title="合成の整理対象"):
    assert c.create_sub(title)
    settle(qapp, c)
    return c.selected_conversation


def dialog(qapp, w):
    assert w.open_conversation_management()
    qapp.processEvents()
    assert w._management_dialog is not None
    return w._management_dialog


def live_rows(c, cid):
    with sqlite3.connect(c.storage.target.database.as_uri() + "?mode=ro", uri=True) as db:
        return db.execute("SELECT status,user_text,assistant_text FROM turns WHERE conversation_id=? ORDER BY turn_seq",
                          (cid,)).fetchall()


def observe(c):
    result = []
    c.management_finished.connect(lambda *args: result.append(args))
    return result


@pytest.mark.parametrize("role", ["MAIN", "SUB"])
def test_rename_preserves_current_body_draft_settings_and_restart(qapp, gui, role):
    c, w = gui()
    if role == "SUB":
        sub(qapp, c)
    original = c.selected_conversation
    w.editor.setPlainText("改名前に保存する合成会話")
    w.send_button.click()
    settle(qapp, c)
    saved = live_rows(c, original.id)
    assert saved and saved[-1][0] == "SUCCEEDED"
    original = c.selected_conversation
    w.editor.setPlainText("改名後も保持する未送信入力")
    w.tokens_spin.setValue(101)
    w.character_name.setText("未保存の合成キャラクター名")
    events = observe(c)
    d = dialog(qapp, w)
    d.title_edit.setText("<b>合成の新しい会話名</b>")
    d.rename_button.click()
    settle(qapp, c)
    current = c.selected_conversation
    assert current.id == original.id and current.role == role
    assert current.title == "<b>合成の新しい会話名</b>"
    assert current.revision == original.revision + 1
    assert current.title_revision == original.title_revision + 1
    assert live_rows(c, original.id) == saved
    assert w.editor.toPlainText() == "改名後も保持する未送信入力"
    assert w.tokens_spin.value() == 101 and w._preferences_dirty()
    assert w.character_name.text() == "未保存の合成キャラクター名" and w._character_dirty
    assert events == [("rename_conversation", "committed", original)]
    assert d.target == current and d.title_edit.text() == current.title
    assert "<b>" in d.description.text() and d.description.textFormat() == Qt.PlainText
    d.close_button.click()
    target = c.storage.target
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    restarted, _ = gui(target=NormalTarget.prepare(target.root))
    assert restarted.selected_conversation.title == current.title
    assert live_rows(restarted, original.id) == saved
    assert not restarted.api_enabled and not restarted.audio.enabled


def test_main_delete_is_rejected_by_controller_and_gui(qapp, gui):
    c, w = gui()
    main = c.selected_conversation
    d = dialog(qapp, w)
    assert main.role == "MAIN" and not c.can_delete_conversation
    assert not d.delete_button.isEnabled()
    assert not c.delete_conversation(expected=main)
    assert not d.delete()
    assert c.selected_conversation == main and not c.conversation_busy


@pytest.mark.parametrize("mutation", ["revision", "id", "character_id"])
def test_stale_or_foreign_target_cannot_rename_or_delete(qapp, gui, mutation):
    c, _ = gui()
    target = sub(qapp, c)
    values = {"revision": target.revision + 1, "id": "f" * 32, "character_id": "e" * 32}
    stale = replace(target, **{mutation: values[mutation]})
    events = observe(c)
    assert not c.rename_conversation("対象違い", expected=stale)
    assert not c.delete_conversation(expected=stale)
    assert c.selected_conversation == target and not events and not c.conversation_busy


def test_delete_no_keeps_text_and_unsubmitted_draft(qapp, gui, monkeypatch):
    c, w = gui()
    target = sub(qapp, c)
    w.editor.setPlainText("保持する合成入力")
    d = dialog(qapp, w)
    prompts = []
    monkeypatch.setattr(ConversationManagementDialog, "_confirm", lambda self, title, text:
                        prompts.append((title, text)) or False)
    d.delete_button.click()
    assert c.selected_conversation == target and not c.conversation_busy
    assert w.editor.toPlainText() == "保持する合成入力"
    assert len(prompts) == 1 and target.title in prompts[0][1]
    assert "未送信入力" in prompts[0][1] and "表示範囲外" in prompts[0][1]


def test_destructive_confirmation_is_plaintext_default_and_escape_no(qapp, gui, monkeypatch):
    c, w = gui()
    sub(qapp, c, "<b>削除と誤認させない合成名</b>")
    d = dialog(qapp, w)
    seen = []
    def close_no(box):
        seen.append((box.textFormat(), box.standardButtons(), box.text()))
        assert box.defaultButton() is box.button(QMessageBox.No)
        assert box.escapeButton() is box.button(QMessageBox.No)
        return QMessageBox.No
    monkeypatch.setattr(QMessageBox, "exec", close_no)
    assert not d.delete()
    assert len(seen) == 1 and seen[0][0] == Qt.PlainText
    assert seen[0][1] == QMessageBox.Yes | QMessageBox.No
    assert "<b>削除" in seen[0][2]


def test_committed_delete_discards_only_target_draft_and_keeps_other_edits(qapp, gui, monkeypatch):
    c, w = gui()
    main = c.selected_conversation
    w.editor.setPlainText("メインの未送信入力")
    target = sub(qapp, c)
    w.editor.setPlainText("削除対象の保存済み合成会話")
    w.send_button.click()
    settle(qapp, c)
    target = c.selected_conversation
    assert live_rows(c, target.id)
    w.editor.setPlainText("削除するサブの未送信入力")
    w.tokens_spin.setValue(103)
    w.character_name.setText("未保存の合成設定")
    d = dialog(qapp, w)
    events = observe(c)
    monkeypatch.setattr(ConversationManagementDialog, "_confirm", lambda *_: True)
    d.delete_button.click()
    settle(qapp, c)
    assert events == [("delete_conversation", "committed", target)]
    assert c.snapshot.selected == main.id and all(v.id != target.id for v in c.snapshot.conversations)
    assert not live_rows(c, target.id)
    assert w.editor.toPlainText() == "メインの未送信入力"
    assert target.id not in w._drafts and w._draft_context == main.id
    assert w.tokens_spin.value() == 103 and w._preferences_dirty()
    assert w.character_name.text() == "未保存の合成設定" and w._character_dirty
    assert w._management_dialog is None


@pytest.mark.parametrize("change", ["selection", "draft"])
def test_delete_confirmation_rechecks_target_and_draft_after_modal_events(qapp, gui, monkeypatch, change):
    c, w = gui()
    main = c.selected_conversation
    target = sub(qapp, c)
    w.editor.setPlainText("確認時の合成入力")
    d = dialog(qapp, w)
    def during_confirmation(*_):
        if change == "selection":
            assert c.switch(main.id)
            settle(qapp, c)
        else:
            w.editor.setPlainText("確認中に変更した合成入力")
        return True
    monkeypatch.setattr(ConversationManagementDialog, "_confirm", during_confirmation)
    assert not d.delete()
    assert any(v.id == target.id for v in c.snapshot.conversations)
    assert not c.conversation_busy and "変わりました" in d.status.text()


def test_dialog_cannot_rename_original_revision_after_external_change(qapp, gui):
    c, w = gui()
    original = sub(qapp, c)
    d = dialog(qapp, w)
    assert c.rename_conversation("先に保存された合成名", expected=original)
    settle(qapp, c)
    d.target = original
    d.title_edit.setText("古い画面からの上書き")
    assert not d.rename()
    assert c.selected_conversation.title == "先に保存された合成名"


@pytest.mark.parametrize("after_commit", [False, True])
@pytest.mark.parametrize("close", [False, True])
def test_unknown_delete_keeps_draft_until_exact_reconciliation_and_holds_exit(qapp, gui, after_commit, close):
    fault = [False]
    gui.faults.append(fault)
    def hook(stage, command, connection):
        write_stage = "conversation_after_commit" if after_commit else "conversation_before_commit"
        if fault[0] and stage in (write_stage, "conversation_before_fence"):
            raise OSError("synthetic management uncertainty")
    c, w = gui(hook=hook)
    target = sub(qapp, c)
    w.editor.setPlainText("UNKNOWNの間は保持する合成入力")
    events = observe(c)
    fault[0] = True
    assert c.delete_conversation(expected=target)
    wait(qapp, lambda: c._conversation_unconfirmed and c._conversation_job is None)
    try:
        assert not events and w.editor.toPlainText() == "UNKNOWNの間は保持する合成入力"
        assert w.editor.isReadOnly() and not c.can_send
        assert not c.create_sub("保留中に作らない") and not c.rename_conversation("保留中に変えない")
        if close:
            c.begin_close()
            assert c.state != "closed" and not c.storage.physically_closed
    finally:
        fault[0] = False
        assert c.retry()
        if close:
            wait(qapp, lambda: c.state == "closed")
        else:
            settle(qapp, c)
    outcome = "committed" if after_commit else "absent"
    assert events == [("delete_conversation", outcome, target)]
    if after_commit:
        assert target.id not in w._drafts and w._draft_context != target.id
    else:
        assert w.editor.toPlainText() == "UNKNOWNの間は保持する合成入力"
        assert c.selected_conversation.id == target.id
    if close:
        assert c.storage.physically_closed


def test_future_in_flight_cannot_close_dialog_or_window(qapp, gui, monkeypatch):
    entered, release = Event(), Event()
    gui.releases.append(release)
    hold = [False]
    def hook(stage, command, connection):
        if hold[0] and stage == "conversation_before_commit":
            entered.set()
            assert release.wait(4)
    c, w = gui(hook=hook)
    sub(qapp, c)
    d = dialog(qapp, w)
    monkeypatch.setattr(ConversationManagementDialog, "_confirm", lambda *_: True)
    hold[0] = True
    d.delete_button.click()
    wait(qapp, entered.is_set)
    try:
        assert not d.request_close() and not d.close()
        assert not w.close() and not c.closing
        assert not d.close_button.isEnabled()
    finally:
        release.set()
        settle(qapp, c)


def test_unknown_dialog_may_close_without_releasing_controller_barrier(qapp, gui, monkeypatch):
    fault = [False]
    gui.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and stage in ("conversation_after_commit", "conversation_before_fence"):
            raise OSError("synthetic unknown")
    c, w = gui(hook=hook)
    sub(qapp, c)
    d = dialog(qapp, w)
    monkeypatch.setattr(ConversationManagementDialog, "_confirm", lambda *_: True)
    fault[0] = True
    d.delete_button.click()
    wait(qapp, lambda: c._conversation_unconfirmed and c._conversation_job is None)
    try:
        assert d.retry_button.isEnabled() and d.request_close()
        assert w._management_dialog is None and not c.can_send and c._management_intent
        assert w.retry_button.isEnabled()
    finally:
        fault[0] = False
        assert c.retry()
        settle(qapp, c)


def test_reconcile_snapshot_without_operation_proof_cannot_discard_deleted_draft(qapp, gui, monkeypatch):
    fault = [False]
    gui.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and stage in ("conversation_after_commit", "conversation_before_fence"):
            raise OSError("synthetic unknown")
    c, w = gui(hook=hook)
    target = sub(qapp, c)
    w.editor.setPlainText("証拠のない確定通知では消さない合成入力")
    events = observe(c)
    fault[0] = True
    assert c.delete_conversation(expected=target)
    wait(qapp, lambda: c._conversation_unconfirmed and c._conversation_job is None)
    original_submit = c.storage.submit
    def unrelated_result(operation, *args):
        if operation == "reconcile_conversations":
            result = Future()
            result.set_result(ConversationResult("committed", c.snapshot))
            return result
        return original_submit(operation, *args)
    try:
        monkeypatch.setattr(c.storage, "submit", unrelated_result)
        assert c.retry()
        wait(qapp, lambda: c._conversation_unconfirmed and c._conversation_job is None)
        assert not events and c._management_intent
        assert w.editor.toPlainText() == "証拠のない確定通知では消さない合成入力"
    finally:
        monkeypatch.setattr(c.storage, "submit", original_submit)
        fault[0] = False
        assert c.retry()
        settle(qapp, c)
    assert events == [("delete_conversation", "committed", target)]


@pytest.mark.parametrize("blocked", ["busy", "cleanup", "llm_return"])
def test_delete_waits_for_voice_or_llm_resources_while_ready_idle_is_allowed(qapp, gui, blocked):
    from types import SimpleNamespace
    c, _ = gui()
    target = sub(qapp, c)
    original_audio = c.audio
    audio = SpyAudio()
    audio.enable(target.character_id)
    c.audio = audio
    try:
        assert audio.ready and c.can_delete_conversation
        if blocked == "busy":
            audio.busy = True
        elif blocked == "cleanup":
            audio.cleanup_unconfirmed = True
        else:
            c._jobs[999] = SimpleNamespace(backend=None)
        assert not c.can_delete_conversation and not c.delete_conversation(expected=target)
        assert not c.conversation_busy and c.selected_conversation == target
    finally:
        c._jobs.pop(999, None)
        c.audio = original_audio


def test_unsaved_final_prevents_management_and_preserves_complete_text(qapp, gui):
    fault = [False]
    gui.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and stage == "before_commit" and isinstance(command, TerminalWrite):
            raise OSError("synthetic final fault")
    c, w = gui(hook=hook)
    target = sub(qapp, c)
    fault[0] = True
    w.editor.setPlainText("保存失敗の合成会話")
    w.send_button.click()
    wait(qapp, lambda: c.state == "unsaved")
    try:
        completed = w.unsaved.toPlainText()
        assert completed and not c.rename_conversation("保存失敗中", expected=target)
        assert not c.delete_conversation(expected=target) and not c.repair_selection()
        assert not w.open_conversation_management() and not w.manage_button.isEnabled()
        assert w.unsaved.toPlainText() == completed
    finally:
        fault[0] = False
        assert c.retry()
        settle(qapp, c)


def test_explicit_selection_repair_uses_current_db_without_changing_history(qapp, gui, monkeypatch):
    c, _ = gui()
    target = c.storage.target
    selected = c.snapshot.selected
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    pointer = target.root / "selection.json"
    pointer.write_bytes(b"{synthetic-invalid-selection}")
    c, w = gui(target=NormalTarget.prepare(target.root))
    assert c.snapshot.selection_repair_needed and c.snapshot.selected == selected
    assert pointer.read_bytes() == b"{synthetic-invalid-selection}"
    before = tuple(c.snapshot.conversations), tuple(c.snapshot.turns)
    d = dialog(qapp, w)
    events = observe(c)
    assert d.repair_button.isEnabled()
    monkeypatch.setattr(ConversationManagementDialog, "_confirm", lambda *_: True)
    d.repair_button.click()
    settle(qapp, c)
    assert not c.snapshot.selection_repair_needed and not d.repair_button.isVisible()
    assert json.loads(pointer.read_text("utf-8")) == {"conversation_id": selected}
    assert (tuple(c.snapshot.conversations), tuple(c.snapshot.turns)) == before
    assert events == [("repair_selection", "committed", None)]
    assert c.can_send and not c.api_enabled


def test_rename_keeps_explicit_memory_references_and_current_audio_tail(qapp, gui):
    c, w = gui()
    w.editor.setPlainText("琥珀色の合成流星について記録する")
    w.send_button.click()
    settle(qapp, c)
    cid = c.selected_character_id
    assert c.memory_search(cid, "琥珀")
    settle(qapp, c)
    assert c.memory_results
    turn_id = c.memory_results[0].turn_id
    assert c.memory_apply(cid, (turn_id,))
    target = c.selected_conversation
    old_audio = c.audio
    audio = SpyAudio()
    audio.enable(cid)
    audio.busy = True
    calls = tuple(audio.calls)
    c.audio = audio
    try:
        assert c.rename_conversation("音声と参照を保持する改名", expected=target)
        settle(qapp, c)
        assert c.memory_selected_ids == (turn_id,) and c._memory_selected_query == "琥珀"
        assert c.memory_results[0].turn_id == turn_id
        assert audio.busy and tuple(audio.calls) == calls
    finally:
        c.audio = old_audio


def test_last_legacy_gui_delete_returns_to_explicit_empty_main_without_pointer(qapp, gui, monkeypatch):
    c, _ = gui()
    target = c.storage.target
    original = c.selected_conversation
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    # This isolated synthetic DB represents a pre-S16, unadopted conversation.
    with sqlite3.connect(target.database) as db:
        db.execute("UPDATE normal_conversation_roles SET role='LEGACY',main_id=NULL WHERE conversation_id=?", (original.id,))
    c, w = gui(target=NormalTarget.prepare(target.root))
    legacy = c.selected_conversation
    assert legacy.role == "LEGACY" and legacy.id == original.id
    w.editor.setPlainText("削除対象の未送信合成入力")
    d = dialog(qapp, w)
    assert d.delete_button.isEnabled()
    monkeypatch.setattr(ConversationManagementDialog, "_confirm", lambda *_: True)
    d.delete_button.click()
    settle(qapp, c)
    assert c.selected_conversation is None and c.snapshot.selected == ""
    assert c.selected_character_id == legacy.character_id
    assert w.main_button.isEnabled() and not w.send_button.isEnabled()
    assert not w.editor.toPlainText() and legacy.id not in w._drafts
    assert not (target.root / "selection.json").exists()
    assert not c.snapshot.selection_repair_needed
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    c, w = gui(target=NormalTarget.prepare(target.root))
    assert c.selected_conversation is None and c.selected_character_id == legacy.character_id
    assert w.main_button.isEnabled() and not w.send_button.isEnabled()


@pytest.mark.parametrize("failure", ["raise", "busy"])
def test_delete_rechecks_resource_boundary_after_audio_cancel(qapp, gui, failure):
    c, w = gui()
    target = sub(qapp, c)
    w.editor.setPlainText("synthetic retained draft")
    original = c.audio
    audio = SpyAudio()
    audio.enable(target.character_id)
    c.audio = audio
    c.memory_selected_ids = ("synthetic-reference",)
    def cancel():
        if failure == "raise":
            raise RuntimeError("synthetic cancellation uncertainty")
        audio.busy = True
    audio.cancel = cancel
    try:
        assert c.can_delete_conversation
        assert not c.delete_conversation(expected=target)
        assert c._management_intent is None and c._conversation_job is None
        assert c.selected_conversation == target
        assert w.editor.toPlainText() == "synthetic retained draft" and not w.editor.isReadOnly()
        assert c.memory_selected_ids == ("synthetic-reference",)
        assert not c.can_delete_conversation
    finally:
        c.audio = original
        c._audio_fault = ""
        c.changed.emit()
