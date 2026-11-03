"""Memory controls keep explicit drafts and apply only selected, bounded references."""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QMessageBox

from app.normal.memory import (HistoryReference, HistorySearchResult, MemoryNote,
                               MemorySnapshot, MemoryWriteResult)
from app.normal.memory_dialog import MemoryDialog
from test_normal_window import gui, no_live_io
from test_s1_gui import wait


class MemoryController(QObject):
    changed = Signal()
    memory_changed = Signal()
    memory_completed = Signal(str, object)

    def __init__(self):
        super().__init__()
        self.state = "idle"
        self.active = None
        self.closing = False
        self.shutdown_unconfirmed = False
        self.snapshot = SimpleNamespace(selected="conversation-a", conversations=(
            SimpleNamespace(id="conversation-a", character_id="character-a"),
            SimpleNamespace(id="conversation-b", character_id="character-b")))
        self.memory_busy = False
        self.memory_operation = ""
        self.memory_character_id = "character-a"
        self.memory_notice = ""
        self.memory_notes = ()
        self.memory_results = ()
        self.memory_selected_ids = ()
        self.memory_enabled = True
        self.memory_auto_search = False
        self.calls = []

    def idle_boundary(self):
        return self.state == "idle" and self.active is None and not self.closing

    def _begin(self, operation, character_id, *args):
        if self.memory_busy:
            return False
        self.calls.append((operation, character_id, args))
        self.memory_busy = True
        self.memory_operation = operation
        self.memory_character_id = character_id
        self.memory_changed.emit()
        return True

    def memory_list(self, cid):
        return self._begin("list", cid)

    def memory_save(self, cid, **values):
        return self._begin("save", cid, values)

    def memory_delete(self, cid, note_id, revision):
        return self._begin("delete", cid, note_id, revision)

    def memory_search(self, cid, query):
        return self._begin("search", cid, query)

    def finish(self, operation, result):
        self.memory_busy = False
        self.memory_operation = ""
        if isinstance(result, MemorySnapshot):
            self.memory_notes = result.notes
        elif isinstance(result, HistorySearchResult):
            self.memory_results = result.references
        self.memory_completed.emit(operation, result)
        self.memory_changed.emit()

    def memory_apply(self, cid, ids):
        self.calls.append(("apply", cid, ids))
        self.memory_selected_ids = tuple(ids)
        self.memory_changed.emit()
        return True

    def memory_clear_references(self, cid):
        self.calls.append(("clear", cid, ()))
        self.memory_selected_ids = ()
        self.memory_changed.emit()
        return True

    def set_memory_enabled(self, enabled):
        self.memory_enabled = enabled
        self.memory_changed.emit()
        return True

    def set_memory_auto_search(self, enabled):
        self.memory_auto_search = enabled
        self.memory_changed.emit()
        return True


def note(note_id="1" * 32, **values):
    return replace(MemoryNote(note_id, "character-a", 1, "合成の件名", "合成のメモ", True,
                              1_700_000_000_000_000, 1_700_000_000_000_000), **values)


@pytest.fixture
def dialog(qapp, monkeypatch):
    c = MemoryController()
    window = MemoryDialog(c, "character-a", "合成キャラクター")
    yield c, window
    c.memory_busy = False
    window._pending_operation = None
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    window.request_close()
    window.deleteLater()
    qapp.processEvents()


def load(c, window, notes=()):
    c.finish("list", MemorySnapshot("character-a", tuple(notes)))
    assert window.notes_list.count() == len(notes)


def test_draft_is_never_saved_by_edits_render_refresh_or_cancelled_close(dialog, monkeypatch):
    c, window = dialog
    assert c.calls == [("list", "character-a", ())]
    assert window.note_body.isReadOnly() and not window.close_button.isEnabled()
    load(c, window)
    window.note_body.setPlainText("保存しない合成の下書き\n改行🙂")
    c.changed.emit()
    c.memory_changed.emit()
    assert window.dirty and len(c.calls) == 1
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.No)
    assert not window.request_close()
    assert window.note_body.toPlainText() == "保存しない合成の下書き\n改行🙂"
    assert window.refresh_notes()
    load(c, window, [note()])
    assert window.note_body.toPlainText() == "保存しない合成の下書き\n改行🙂"
    assert window.dirty and [call[0] for call in c.calls] == ["list", "list"]
    assert "合成キャラクター" in window.character_label.text()
    assert "8,192" in window.scope_label.text() and "無料とは限りません" in window.scope_label.text()


def test_save_waits_for_completion_and_failure_keeps_exact_draft(dialog):
    c, window = dialog
    load(c, window)
    window.note_title.setText("新しい合成メモ")
    window.note_body.setPlainText("明示保存する合成本文\n🙂")
    assert window.save_note()
    assert c.calls[-1][0:2] == ("save", "character-a")
    assert c.calls[-1][2][0] == {"note_id": None, "expected_revision": None,
        "title": "新しい合成メモ", "body": "明示保存する合成本文\n🙂", "enabled": True}
    assert window.dirty and window.note_body.isReadOnly()
    assert not window.request_close() and not window.new_note()
    c.finish("save", MemoryWriteResult("conflict"))
    assert window.dirty and window.note_body.toPlainText() == "明示保存する合成本文\n🙂"
    assert "別の変更" in window.status.text() and len(c.calls) == 2
    assert window.save_note()
    saved = note(title="新しい合成メモ", body="明示保存する合成本文\n🙂")
    c.finish("save", MemoryWriteResult("committed", saved))
    assert not window.dirty and window.notes_list.count() == 1
    assert window.note_body.toPlainText() == saved.body
    assert window._editing_note.id == saved.id


def test_select_cancel_preserves_target_toggle_requires_save_and_delete_is_explicit(dialog, monkeypatch):
    c, window = dialog
    first, second = note(), note("2" * 32, title="二つ目", body="別の合成メモ")
    load(c, window, [first, second])
    window.notes_list.setCurrentRow(0)
    assert window.note_body.toPlainText() == first.body
    window.note_enabled.setChecked(False)
    assert window.dirty and [call[0] for call in c.calls] == ["list"]
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.No)
    window.notes_list.setCurrentRow(1)
    assert window._editing_note.id == first.id and not window.note_enabled.isChecked()
    assert window.notes_list.currentRow() == 0
    assert not window.delete_note() and len(c.calls) == 1
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    assert window.save_note()
    assert c.calls[-1][2][0]["expected_revision"] == 1
    c.finish("save", MemoryWriteResult("committed", replace(first, enabled=False, revision=2)))
    assert not window.dirty and not window.note_enabled.isChecked()
    assert window.delete_note()
    assert c.calls[-1] == ("delete", "character-a", (first.id, 2))
    c.finish("delete", MemoryWriteResult("committed"))
    assert window.notes_list.count() == 1 and window._editing_note is None
    assert not window.note_body.toPlainText() and not window.dirty


def test_reference_search_is_read_only_and_explicit_apply_has_source_date_excerpt(dialog):
    c, window = dialog
    load(c, window)
    assert not window.search_history() and len(c.calls) == 1
    window.search_edit.setText("合成検索")
    assert window.search_history() and c.calls[-1][0] == "search"
    reference = HistoryReference("character-a", "conversation-a", "3" * 32, 3,
        "合成検索を含む過去の入力", "合成の保存済み返答", "合成の過去会話", 1_700_000_000_000_000, True)
    c.finish("search", HistorySearchResult("character-a", "合成検索", (reference,), scanned=7))
    assert "合成の過去会話" in window.reference_source.text()
    assert "2023-" in window.reference_source.text() and "抜粋" in window.reference_source.text()
    assert reference.user in window.reference_preview.toPlainText()
    assert reference.assistant in window.reference_preview.toPlainText()
    assert not c.memory_selected_ids
    window.results_list.item(0).setCheckState(Qt.Checked)
    assert not c.memory_selected_ids and window.apply_references_button.isEnabled()
    assert window.apply_references()
    assert c.memory_selected_ids == (reference.turn_id,)
    assert "次の1回" in window.status.text() and "メモには登録されません" in window.status.text()
    assert "適用済み：1件" in window.selection_label.text()
    assert [call[0] for call in c.calls] == ["list", "search", "apply"]
    assert window.clear_references() and not c.memory_selected_ids


def test_failed_new_search_cannot_apply_old_results(dialog):
    c, window = dialog
    load(c, window)
    window.search_edit.setText("合成検索")
    assert window.search_history()
    reference = HistoryReference("character-a", "conversation-a", "3" * 32, 1,
        "合成入力", "合成返答", "合成会話", 1_700_000_000_000_000)
    c.finish("search", HistorySearchResult("character-a", "合成検索", (reference,)))
    window.results_list.item(0).setCheckState(Qt.Checked)
    window.search_edit.setText("別の合成検索")
    assert window.search_history()
    c.finish("search", HistorySearchResult("character-a", "別の合成検索", available=False))
    assert window.results_list.count() == 1
    assert not window.apply_references_button.isEnabled() and not window.apply_references()
    assert not c.memory_selected_ids


def test_switch_or_generation_disables_mutation_without_losing_editor(dialog):
    c, window = dialog
    load(c, window)
    window.note_body.setPlainText("切替で失わない合成下書き")
    c.state, c.active = "generating", object()
    c.changed.emit()
    assert window.note_body.isReadOnly() and not window.save_note()
    assert not window.search_history() and not window.new_note()
    assert not window.memory_auto_search.isEnabled()
    c.state, c.active = "idle", None
    c.snapshot.selected = "conversation-b"
    c.changed.emit()
    assert not window.save_note() and not window.save_note_button.isEnabled()
    assert window.note_body.toPlainText() == "切替で失わない合成下書き"
    assert "キャラクターが変わりました" in window.status.text()
    assert [call[0] for call in c.calls] == ["list"]


def test_session_opt_in_controls_do_not_register_memory(dialog):
    c, window = dialog
    load(c, window)
    assert window.memory_enabled.isChecked() and not window.memory_auto_search.isChecked()
    window.memory_enabled.click()
    window.memory_auto_search.click()
    assert not c.memory_enabled and c.memory_auto_search
    assert "登録メモは使わない" in window.scope_label.text()
    assert "自動検索して追加" in window.scope_label.text()
    assert [call[0] for call in c.calls] == ["list"]


def test_invalid_utf8_size_does_not_issue_write_or_discard_input(dialog):
    c, window = dialog
    load(c, window)
    text = "合" * 1366
    window.note_body.setPlainText(text)
    assert not window.save_note() and window.dirty
    assert window.note_body.toPlainText() == text and len(c.calls) == 1


def test_normal_window_opens_selected_character_dialog_and_persists_explicit_note(qapp, gui):
    c, window = gui()
    window.show()
    qapp.processEvents()
    assert window.memory_button.isEnabled() and window.open_memory()
    dialog = window._memory_dialog
    assert dialog.windowModality() == Qt.WindowModal
    assert not window.memory_button.isEnabled()
    wait(qapp, lambda: not c.memory_busy and dialog._pending_operation is None)
    cid = window._selected_character_id()
    assert dialog.character_id == cid
    dialog.note_title.setText("合成の保存メモ")
    dialog.note_body.setPlainText("通常画面から明示保存した合成メモ")
    dialog.save_note_button.click()
    wait(qapp, lambda: not c.memory_busy and dialog._pending_operation is None)
    assert not dialog.dirty and dialog.notes_list.count() == 1
    dialog.close_button.click()
    assert window._memory_dialog is None and window.memory_button.isEnabled()
    assert window.open_memory()
    reopened = window._memory_dialog
    wait(qapp, lambda: not c.memory_busy and reopened._pending_operation is None)
    assert reopened.notes_list.count() == 1
    reopened.notes_list.setCurrentRow(0)
    assert reopened.note_body.toPlainText() == "通常画面から明示保存した合成メモ"
    assert reopened.request_close()


def test_normal_parent_close_keeps_dirty_memory_dialog(qapp, gui, monkeypatch):
    c, window = gui()
    window.show()
    assert window.open_memory()
    dialog = window._memory_dialog
    wait(qapp, lambda: not c.memory_busy and dialog._pending_operation is None)
    dialog.note_body.setPlainText("終了で失わない合成下書き")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.No)
    window.close()
    assert not c.closing and window._memory_dialog is dialog
    assert dialog.note_body.toPlainText() == "終了で失わない合成下書き"
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    assert dialog.request_close()


def test_refresh_keeps_dirty_editor_and_explicit_revert_loads_latest_revision(dialog, monkeypatch):
    c, window = dialog
    original = note()
    load(c, window, [original])
    window.notes_list.setCurrentRow(0)
    window.note_body.setPlainText("保持する合成編集中本文")
    assert window.refresh_notes()
    newest = replace(original, body="別の変更の合成本文", revision=2)
    load(c, window, [newest])
    assert window.note_body.toPlainText() == "保持する合成編集中本文"
    assert window._editing_note.revision == 1
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.No)
    assert not window.revert_note()
    assert window.dirty
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    assert window.revert_note()
    assert window.note_body.toPlainText() == newest.body
    assert window._editing_note.revision == 2 and not window.dirty


def test_close_event_confirms_dirty_draft_once(dialog, monkeypatch):
    c, window = dialog
    load(c, window)
    window.open()
    window.note_body.setPlainText("終了前の合成メモ")
    prompts = []
    def answer(*args):
        prompts.append(args)
        return QMessageBox.Yes
    monkeypatch.setattr(QMessageBox, "question", answer)
    window.close()
    assert not window.isVisible() and len(prompts) == 1
    assert not window._connected


def test_different_character_completion_is_not_applied_and_does_not_trap_dialog(dialog):
    c, window = dialog
    c.memory_character_id = "character-b"
    c.finish("list", MemorySnapshot("character-b", (note(character_id="character-b"),)))
    assert not window.notes_list.count()
    assert window._pending_operation is None and window.close_button.isEnabled()
    assert "異なる" in window.status.text()
    assert window.refresh_notes()
    load(c, window, [note()])
    assert window.notes_list.count() == 1


def test_memory_layout_fits_screen_and_shows_both_tabs(qapp, dialog, tmp_path):
    c, window = dialog
    load(c, window, [note(title="長い合成キャラクターのメモの件名" * 4)])
    window.open()
    window.notes_list.setCurrentRow(0)
    qapp.processEvents()
    available = window.screen().availableGeometry()
    assert window.width() <= available.width() and window.height() <= available.height()
    assert window.grab().save(str(tmp_path / "memory-notes.png"))
    window.tabs.setCurrentIndex(1)
    window.search_edit.setText("合成検索")
    assert window.search_history()
    reference = HistoryReference("character-a", "conversation-a", "3" * 32, 3,
        "合成検索の過去入力\n改行を含む合成本文", "保存済みの合成返答\n🙂", "合成の過去会話",
        1_700_000_000_000_000, True)
    c.finish("search", HistorySearchResult("character-a", "合成検索", (reference,), scanned=7))
    qapp.processEvents()
    assert window.grab().save(str(tmp_path / "memory-history.png"))
