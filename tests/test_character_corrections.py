"""Astra反例と、読込障害・UTF-16編集位置・未編集長文の回帰。"""

from contextlib import contextmanager
from copy import deepcopy
import os
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QMimeData, QPointF, Qt
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QInputMethodEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPlainTextEdit, QPushButton

from app.services.character_profiles import SaveState, profile_filename
from app.widgets.character_editor import CharacterEditor, ExactTextEdit, LIST_FIELDS, STEPS
from test_character_editing import character_product, named, repository
from test_persistent_startup import wait_for


def deny_scan(monkeypatch, root, error=PermissionError, *, partial=False):
    scan = os.scandir

    @contextmanager
    def faulty(target):
        if Path(target) != root:
            with scan(target) as entries:
                yield entries
            return
        if not partial:
            raise error("synthetic enumeration failure")
        with scan(target) as entries:
            def interrupted():
                yield next(entries)
                raise error("synthetic partial enumeration failure")
            yield interrupted()

    monkeypatch.setattr(os, "scandir", faulty)


@pytest.mark.parametrize("error,partial", [(PermissionError, False), (OSError, False), (OSError, True)])
def test_scan_failure_never_falls_back_or_overwrites(tmp_path, monkeypatch, error, partial):
    repo = repository(tmp_path)
    bundled = repo.entries["test"]
    saved = repo.save(bundled, named(bundled, "User override"))
    other = repo.new_snapshot("other")
    assert repo.save(other, named(other)).state is SaveState.CONFIRMED
    before = {p: p.read_bytes() for p in repo.root.iterdir()}
    deny_scan(monkeypatch, repo.root, error, partial=partial)
    # Cached bundled/new snapshots cannot bypass the lock-time scan either.
    for snapshot in (bundled, saved.snapshot, repo.new_snapshot("new")):
        assert repo.save(snapshot, named(snapshot, "Unconfirmed")).state is SaveState.FAILED
    with pytest.raises(error):
        repo.inspect("test")
    repo.reload()
    assert not repo.available and not repo.profiles and repo.diagnostics
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert not (repo.root / profile_filename("new")).exists()


def test_root_stat_failure_is_not_absence(tmp_path, monkeypatch):
    repo = repository(tmp_path)
    stat = Path.stat

    def denied(path, *args, **kwargs):
        if path == repo.root:
            raise PermissionError("synthetic stat denial")
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", denied)
    repo.reload()
    assert not repo.available and not repo.entries


@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize("when", ["startup", "open", "save", "unknown"])
def test_public_ui_scan_failure_preserves_override(character_product, tmp_path, monkeypatch, persistent, when):
    root = tmp_path / "isolated-profile"
    repo = repository(root)
    first = repo.save(repo.entries["test"], named(repo.entries["test"], "User override"))
    repo.reload()
    path = repo.root / profile_filename("test")
    original = path.read_bytes()
    if when == "startup":
        deny_scan(monkeypatch, repo.root)
        repo.reload()
    env = character_product(persistent, repo=repo)
    next(b for b in env.s.panel.findChildren(QPushButton) if b.text() == "キャラクターを選択").click()
    if when == "startup":
        assert not env.window.character_profiles and "停止" in env.s.panel.detail.text()
        env.editor.open()
        assert env.editor.dialog is None
    else:
        if when == "open":
            deny_scan(monkeypatch, repo.root)
        next(b for b in env.s.panel.findChildren(QPushButton) if b.text() == "User overrideを編集").click()
        dialog = env.editor.dialog
        if when == "open":
            assert dialog is None and "開けません" in env.window.statusBar().currentMessage()
        else:
            dialog.fields["summary"].setPlainText("Intended edit")
            dialog.go(3)
            if when == "save":
                deny_scan(monkeypatch, repo.root)
            else:
                def failed_publish(*_args):
                    raise OSError("synthetic publication failure")
                monkeypatch.setattr(repo, "_publish", failed_publish)
            dialog.save.click()
            wait_for(lambda: not dialog.busy)
            assert env.editor.dialog is dialog and dialog.dirty
            if when == "unknown":
                assert dialog.uncertain
                deny_scan(monkeypatch, repo.root)
                dialog.inspect.click()
                wait_for(lambda: not dialog.busy)
                assert dialog.uncertain and "不明" in dialog.message.text()
            else:
                assert "保存できません" in dialog.message.text()
    assert path.read_bytes() == original and not env.provider.calls
    assert repo.entries.get("test", first.snapshot).profile.display_name == "User override"


def test_missing_empty_and_valid_override_remain_distinct(tmp_path):
    repo = repository(tmp_path)
    assert repo.available and not repo.root.exists() and repo.entries["test"].revision is None
    repo.root.mkdir()
    repo.reload()
    assert repo.available and repo.entries["test"].revision is None
    saved = repo.save(repo.entries["test"], named(repo.entries["test"], "Override"))
    assert saved.state is SaveState.CONFIRMED
    repo.reload()
    assert repo.entries["test"].data == saved.snapshot.data
    assert repo.entries["test"].revision == saved.snapshot.revision


@pytest.mark.parametrize("raw,position,key,expected", [
    ("\u00a0 ", 0, Qt.Key_Delete, " "),
    (" \u00a0", 0, Qt.Key_Delete, "\u00a0"),
    ("\r\n\n", 0, Qt.Key_Delete, "\n"),
    ("\n\r\n", 0, Qt.Key_Delete, "\r\n"),
    ("\r\n\r", 0, Qt.Key_Delete, "\r"),
    ("\r\n\r\n", 1, Qt.Key_Backspace, "\r\n"),
    ("\r\n", 0, Qt.Key_Delete, ""),
    ("\u2028\n", 0, Qt.Key_Delete, "\n"),
    ("\u2029\n", 0, Qt.Key_Delete, "\n"),
    ("🌸\u00a0 ", 2, Qt.Key_Delete, "🌸 "),
    ("e\u0301\u00a0 ", 2, Qt.Key_Delete, "e\u0301 "),
    ("\t\u00a0 ", 1, Qt.Key_Delete, "\t "),
    ("\u00a0 ", 1, Qt.Key_Backspace, " "),
    ("\r\n\n", 1, Qt.Key_Backspace, "\n"),
    ("🌸\r\n\n", 3, Qt.Key_Backspace, "🌸\n"),
    ("🌸\u00a0 ", 2, Qt.Key_Backspace, "\u00a0 "),
    ("\u00a0 \u00a0 ", 2, Qt.Key_Delete, "\u00a0  "),
    ("\r\n\n\r\n\n", 2, Qt.Key_Delete, "\r\n\n\n"),
])
def test_native_edit_positions_and_undo_redo(qapp, raw, position, key, expected):
    widget = ExactTextEdit()
    try:
        widget.setPlainText(raw)
        cursor = widget.textCursor()
        cursor.setPosition(position)
        widget.setTextCursor(cursor)
        QTest.keyClick(widget, key)
        assert widget.toPlainText() == expected
        widget.undo()
        assert widget.toPlainText() == raw
        widget.redo()
        assert widget.toPlainText() == expected
        widget.selectAll()
        assert widget.createMimeDataFromSelection().text() == expected
    finally:
        widget.deleteLater()


@pytest.mark.parametrize("paste", [False, True])
def test_selection_replacement_uses_utf16_and_preserves_surrounding_source(qapp, paste):
    widget = ExactTextEdit()
    left, selected, right = "🌸e\u0301\t\r\n", "\u00a0 \u2028\n", "\u00a0 \r\n\n🌸"
    raw = left + selected + right
    inserted = "日🌸\u00a0\r\n\u2028\u2029" if paste else "日🌸\u00a0"
    try:
        widget.setPlainText(raw)
        start = len(left.replace("\r\n", "\n").encode("utf-16-le")) // 2
        cursor = widget.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(start + len(selected), QTextCursor.KeepAnchor)
        widget.setTextCursor(cursor)
        assert widget.createMimeDataFromSelection().text() == selected
        if paste:
            mime = QMimeData()
            mime.setText(inserted)
            widget.insertFromMimeData(mime)
        else:
            cursor.insertText(inserted)
        assert widget.toPlainText() == left + inserted + right
        widget.undo()
        assert widget.toPlainText() == raw
        widget.redo()
        assert widget.toPlainText() == left + inserted + right
        widget.undo()
        widget.textCursor().insertText("branch")
        branched = widget.toPlainText()
        widget.redo()
        assert widget.toPlainText() == branched
    finally:
        widget.deleteLater()


@pytest.mark.parametrize("key", ["display_name", "first_person"])
@pytest.mark.parametrize("value", ["a" * 32767, "a" * 32768, "🌸" * 16384, "🌸" * 32768],
                         ids=["ascii-32767", "ascii-32768", "emoji-32768-units", "emoji-65536-units"])
def test_unedited_single_line_above_qt_default_retained(qapp, tmp_path, key, value):
    repo = repository(tmp_path)
    data = named(repo.entries["test"])
    data[key] = value
    saved = repo.save(repo.entries["test"], data)
    assert saved.state is SaveState.CONFIRMED
    dialog = CharacterEditor(saved.snapshot)
    try:
        assert dialog.fields[key].text() == value and not dialog.dirty
        expected = dialog.data()
        expected["summary"] = "Only intended edit"
        dialog.fields["summary"].setPlainText("Only intended edit")
        assert dialog.data() == expected
        result = repo.save(saved.snapshot, dialog.data())
        assert result.state is SaveState.CONFIRMED
        assert repository(tmp_path).entries["test"].data == expected
    finally:
        dialog.deleteLater()


def test_other_fields_keep_long_unicode_lists_and_future_data(qapp, tmp_path):
    repo = repository(tmp_path)
    raw = "🌸e\u0301\u00a0 \r\n\n\t\u2028\u2029" * 3000
    data = named(repo.entries["test"])
    for _title, fields in STEPS:
        for key, _label, _multi in fields:
            data[key] = [raw, "", "x\r\ny"] if key in LIST_FIELDS else raw
    data["future"] = {"preserved": ["synthetic"]}
    saved = repo.save(repo.entries["test"], data)
    assert saved.state is SaveState.CONFIRMED
    dialog = CharacterEditor(saved.snapshot)
    try:
        assert not dialog.dirty and dialog.data() == data
        dialog.fields["summary"].setPlainText("Intended summary")
        expected = dict(data, summary="Intended summary")
        assert dialog.data() == expected
        result = repo.save(saved.snapshot, dialog.data())
        assert result.state is SaveState.CONFIRMED
        assert repository(tmp_path).entries["test"].data == expected
    finally:
        dialog.deleteLater()


def test_large_visible_editor_wrap_policy_preserves_text_and_undo(qapp, tmp_path):
    repo = repository(tmp_path)
    dialog = CharacterEditor(repo.new_snapshot("large-visible"))
    raw = "a" * 100_001 + "🌸\r\n\u00a0 \n"
    try:
        dialog.fields["display_name"].setText("Large")
        dialog.go(2)
        dialog.show()
        widget = dialog.fields["detailed_prompt"]
        mime = QMimeData()
        mime.setText(raw)
        widget.insertFromMimeData(mime)
        assert widget.toPlainText() == raw
        assert widget.lineWrapMode() == QPlainTextEdit.NoWrap
        dialog.go(3)
        assert dialog.review.lineWrapMode() == QPlainTextEdit.NoWrap
        assert len(dialog.review.toPlainText()) > 100_000
        assert dialog.data()["detailed_prompt"] == raw
        widget.undo()
        assert widget.toPlainText() == "" and widget.lineWrapMode() == QPlainTextEdit.WidgetWidth
        widget.redo()
        assert widget.toPlainText() == raw and widget.lineWrapMode() == QPlainTextEdit.NoWrap
        widget.setPlainText("Short")
        dialog.go(3)
        assert dialog.review.lineWrapMode() == QPlainTextEdit.WidgetWidth
        assert widget.toPlainText() == "Short"
    finally:
        dialog.deleteLater()


def test_native_drop_paste_is_applied_once_and_undo_keeps_source(qapp):
    widget = ExactTextEdit()
    raw, inserted = "🌸\r\n\u00a0 \n", "X\r\n日🌸\u00a0"
    try:
        widget.setPlainText(raw)
        widget.resize(500, 200)
        widget.show()
        widget.moveCursor(QTextCursor.End)
        qapp.processEvents()
        point = widget.cursorRect().center()
        mime = QMimeData()
        mime.setText(inserted)
        enter = QDragEnterEvent(point, Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        QCoreApplication.sendEvent(widget.viewport(), enter)
        drop = QDropEvent(QPointF(point), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        QCoreApplication.sendEvent(widget.viewport(), drop)
        assert drop.isAccepted() and widget.toPlainText() == raw + inserted
        widget.undo()
        assert widget.toPlainText() == raw
        widget.redo()
        assert widget.toPlainText() == raw + inserted
    finally:
        widget.deleteLater()


@pytest.mark.parametrize("select,replacement", [(False, False), (True, False), (False, True)])
def test_ime_preedit_commit_cancel_and_undo_preserve_raw(qapp, select, replacement):
    widget = ExactTextEdit()
    raw = "🌸\r\n\u00a0 \r\n\n"
    try:
        widget.setPlainText(raw)
        cursor = widget.textCursor()
        cursor.setPosition(3 if replacement else 2)
        if select:
            cursor.setPosition(3, QTextCursor.KeepAnchor)
        widget.setTextCursor(cursor)
        QCoreApplication.sendEvent(widget, QInputMethodEvent("み", []))
        preedit_raw = "🌸\u00a0 \r\n\n" if select else raw
        assert widget.toPlainText() == preedit_raw
        QCoreApplication.sendEvent(widget, QInputMethodEvent())  # cancel preedit
        assert widget.toPlainText() == preedit_raw
        event = QInputMethodEvent()
        event.setCommitString("日本🌸", -1 if replacement else 0, 1 if replacement else 0)
        QCoreApplication.sendEvent(widget, event)
        expected = ("🌸日本🌸\u00a0 \r\n\n" if select or replacement
                    else "🌸日本🌸\r\n\u00a0 \r\n\n")
        assert widget.toPlainText() == expected
        widget.undo()
        assert widget.toPlainText() == preedit_raw
        widget.redo()
        assert widget.toPlainText() == expected
    finally:
        widget.deleteLater()


@pytest.mark.parametrize("count", [10000, 50000])
def test_long_unicode_native_edit_save_and_reload_exact(qapp, tmp_path, count):
    repo = repository(tmp_path)
    unit = "日🌸e\u0301\r\n\n\u00a0 \t\u2028\u2029"
    raw = (unit * (count // len(unit) + 1))[:count]
    data = named(repo.entries["test"])
    data["detailed_prompt"] = raw
    saved = repo.save(repo.entries["test"], data)
    dialog = CharacterEditor(saved.snapshot)
    try:
        initial = dialog.data()
        widget = dialog.fields["detailed_prompt"]
        widget.moveCursor(QTextCursor.Start)
        QTest.keyClick(widget, Qt.Key_Delete)
        expected = deepcopy(initial)
        expected["detailed_prompt"] = raw[1:]
        assert dialog.data() == expected
        widget.undo()
        assert dialog.data() == initial
        widget.redo()
        result = repo.save(saved.snapshot, dialog.data())
        assert result.state is SaveState.CONFIRMED
        assert repository(tmp_path).entries["test"].data == expected
    finally:
        dialog.deleteLater()
