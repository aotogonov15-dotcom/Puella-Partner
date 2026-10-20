"""4段階の手動Character編集。保存はcontrollerへ明示的に引き渡す。"""

from copy import deepcopy
from array import array
from bisect import bisect_right
import re

from PySide6.QtCore import QMimeData, Qt, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QStackedWidget, QVBoxLayout, QWidget)

from app.models.chat_context import MAX_PERSONA_UTF8_BYTES
from app.services.character_profile_loader import CharacterProfileLoader, CharacterProfileError
from app.services.character_profiles import encode_profile, ProfileCapacityError, MAX_PROFILE_FILE_BYTES


_WRAP_LIMIT = 100_000  # Display policy only; never a text/storage limit.


def _wrap_text(widget, length, *, before=False):
    # Wrapping a multi-MiB paragraph in a visible QPlainTextEdit can stall for
    # tens of seconds. Keep large documents horizontally scrollable. Switch
    # back only after replacement, so an old huge paragraph is never rewrapped.
    if before and length <= _WRAP_LIMIT:
        return
    mode = QPlainTextEdit.NoWrap if length > _WRAP_LIMIT else QPlainTextEdit.WidgetWidth
    if widget.lineWrapMode() != mode:
        widget.setLineWrapMode(mode)


def _crlf_boundaries(text):
    """Qt UTF-16 boundaries immediately after each contracted CRLF.

    All other source code units map one-to-one, including surrogate pairs,
    NBSP and Unicode separators. Store only CRLF exceptions, not one Python
    integer per character. Separate insertions of CR then LF stay separate.
    """
    boundaries = array("I")
    delta = 0
    for match in re.finditer(r"\r\n|[\U00010000-\U0010ffff]", text):
        if match[0] == "\r\n":
            delta -= 1
            boundaries.append(match.end() + delta)
        else:
            delta += 1
    return boundaries


class ExactTextEdit(QPlainTextEdit):
    """Keep source line endings/Unicode that QTextDocument renders normalized.

    QTextDocument change positions/counts and the source both use UTF-16 units.
    Sparse CRLF offsets preserve untouched source; displayed text is never
    searched to infer an edit position. Paste/copy carry the original text.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._source = b""
        self._text = ""
        self._breaks = array("I")
        self._setting = False
        self._history, self._redo = [], []
        self._undo_steps = 0
        self._new_command = False
        self.document().undoCommandAdded.connect(self._command_added)
        self.document().contentsChange.connect(self._sync_source)

    def _command_added(self):
        self._new_command = True

    def setPlainText(self, text):  # noqa: N802
        self._source = text.encode("utf-16-le", errors="surrogatepass")
        self._text = text
        self._breaks = _crlf_boundaries(text)
        self._setting = True
        try:
            _wrap_text(self, len(self._source) // 2, before=True)
            super().setPlainText(text)
            _wrap_text(self, len(self._source) // 2)
            self._history, self._redo = [], []
            self._undo_steps = self.document().availableUndoSteps()
            self._new_command = False
        finally:
            self._setting = False

    def toPlainText(self):  # noqa: N802
        if self._text is None:
            self._text = self._source.decode("utf-16-le", errors="surrogatepass")
        return self._text

    def _selection(self):
        cursor = self.textCursor()
        return cursor.selectionStart(), cursor.selectionEnd()

    def _offset(self, position):
        return 2 * (position + bisect_right(self._breaks, position))

    def _splice(self, start, end, inserted, inserted_breaks):
        left, right = self._offset(start), self._offset(end)
        removed = self._source[left:right]
        first, last = bisect_right(self._breaks, start), bisect_right(self._breaks, end)
        removed_breaks = array("I", (p - start for p in self._breaks[first:last]))
        self._source = self._source[:left] + inserted + self._source[right:]
        self._text = None
        delta = len(inserted) // 2 - len(inserted_breaks) - (end - start)
        self._breaks = (self._breaks[:first]
            + array("I", (start + p for p in inserted_breaks))
            + array("I", (p + delta for p in self._breaks[last:])))
        return start, removed, inserted, removed_breaks, inserted_breaks

    def _record(self, edit):
        steps = self.document().availableUndoSteps()
        self._redo.clear()
        if self._history and self._history[-1][1] == steps:
            self._history[-1][2].append(edit)  # Qt coalesces consecutive typing
        else:
            self._history.append((self._undo_steps, steps, [edit]))
        self._undo_steps = steps
        self._new_command = False

    def _restore_history(self):
        steps = self.document().availableUndoSteps()
        restored = False
        if steps < self._undo_steps:
            while self._history and self._history[-1][1] > steps:
                group = self._history.pop()
                for start, removed, inserted, old_breaks, new_breaks in reversed(group[2]):
                    self._splice(start, start + len(inserted) // 2 - len(new_breaks), removed, old_breaks)
                self._redo.append(group)
                restored = True
        elif not self._new_command and self._redo and steps > self._undo_steps:
            while self._redo and self._redo[-1][1] <= steps:
                group = self._redo.pop()
                for start, removed, inserted, old_breaks, new_breaks in group[2]:
                    self._splice(start, start + len(removed) // 2 - len(old_breaks), inserted, new_breaks)
                self._history.append(group)
                restored = True
        if restored:
            self._undo_steps = steps
            self._new_command = False
        return restored

    def insertPlainText(self, text):  # noqa: N802
        if self._setting:
            return super().insertPlainText(text)
        start, end = self._selection()
        if start == end and not text:
            return
        edit = self._splice(start, end, text.encode("utf-16-le", errors="surrogatepass"), _crlf_boundaries(text))
        self._setting = True
        try:
            _wrap_text(self, len(self._source) // 2, before=True)
            super().insertPlainText(text)
            _wrap_text(self, len(self._source) // 2)
            self._record(edit)
        finally:
            self._setting = False

    def insertFromMimeData(self, source):  # noqa: N802
        if source.hasText():
            self.insertPlainText(source.text())

    def inputMethodEvent(self, event):  # noqa: N802
        if self.isReadOnly():
            return super().inputMethodEvent(event)
        # IME preedit/layout notifications can cover an entire unchanged block.
        # Use the event's explicit UTF-16 selection/replacement operation rather
        # than treating that display invalidation as a replacement of raw text.
        cursor = self.textCursor()
        text = event.commitString()
        getting_input = (bool(text) or event.replacementLength() > 0
                         or event.preeditString() != cursor.block().layout().preeditAreaText())
        start, end = self._selection()
        position = start if getting_input else cursor.position()
        length = len(self._source) // 2 - len(self._breaks)
        if getting_input:
            length -= end - start
        replace_start = position + event.replacementStart()
        replace_end = replace_start + event.replacementLength()
        if (text or event.replacementLength()) and not 0 <= replace_start <= replace_end <= length:
            event.ignore()
            return
        edits = []
        if getting_input and start != end:
            edits.append(self._splice(start, end, b"", array("I")))
        if text or event.replacementLength():
            edits.append(self._splice(replace_start, replace_end,
                text.encode("utf-16-le", errors="surrogatepass"), _crlf_boundaries(text)))
        self._setting = True
        try:
            _wrap_text(self, len(self._source) // 2, before=True)
            super().inputMethodEvent(event)
            _wrap_text(self, len(self._source) // 2)
            for edit in edits:
                self._record(edit)
        finally:
            self._setting = False

    def dropEvent(self, event):  # noqa: N802
        if self.isReadOnly() or not event.mimeData().hasText():
            return super().dropEvent(event)
        # Qt wraps drop removal/insertion in one edit block. Its delayed,
        # aggregate contentsChange must not apply our raw paste a second time.
        position = self.cursorForPosition(event.position().toPoint()).position()
        before = self._source, self._breaks, self._text
        edits = []
        if event.dropAction() == Qt.MoveAction and event.source() is self.viewport():
            start, end = self._selection()
            edits.append(self._splice(start, end, b"", array("I")))
            position = position if position < start else max(start, position - (end - start))
        text = event.mimeData().text()
        edits.append(self._splice(position, position,
            text.encode("utf-16-le", errors="surrogatepass"), _crlf_boundaries(text)))
        self._setting = True
        try:
            _wrap_text(self, len(self._source) // 2, before=True)
            super().dropEvent(event)
            if event.isAccepted():
                for edit in edits:
                    self._record(edit)
            else:
                self._source, self._breaks, self._text = before
            _wrap_text(self, len(self._source) // 2)
        finally:
            self._setting = False

    def createMimeDataFromSelection(self):  # noqa: N802
        start, end = self._selection()
        mime = QMimeData()
        mime.setText(self._source[self._offset(start):self._offset(end)].decode("utf-16-le", errors="surrogatepass"))
        return mime

    def _sync_source(self, position, removed, added):
        if self._setting:
            return
        self._setting = True
        try:
            self._apply_change(position, removed, added)
            _wrap_text(self, len(self._source) // 2)
        finally:
            self._setting = False

    def _apply_change(self, position, removed, added):
        if self._restore_history():
            return
        # Read only the inserted range. selectedText preserves NBSP and U+2028;
        # Qt's paragraph boundaries represent newly typed LF here.
        cursor = QTextCursor(self.document())
        cursor.setPosition(position)
        cursor.setPosition(min(position + added, self.document().characterCount() - 1),
                           QTextCursor.MoveMode.KeepAnchor)
        text = cursor.selectedText().replace("\u2029", "\n")
        end = min(position + removed, len(self._source) // 2 - len(self._breaks))
        edit = self._splice(position, end, text.encode("utf-16-le", errors="surrogatepass"), _crlf_boundaries(text))
        self._record(edit)


STEPS = (
    ("基本情報", (("display_name", "キャラクター名（必須）", False),
                ("first_person", "一人称（空欄時は「わたし」）", False),
                ("user_address", "ユーザーの呼び方", True),
                ("summary", "基本プロフィール・概要", True))),
    ("性格・口調", (("personality", "性格（1行に1項目）", True),
                  ("speaking_style", "話し方・口調（1行に1項目）", True),
                  ("conversation_traits", "感情表現・会話の特徴", True),
                  ("dialogue_examples", "セリフ例", True),
                  ("response_rules", "避けたい表現・会話ルール（1行に1項目）", True))),
    ("世界観・詳細設定", (("world_setting", "世界観・背景", True),
                       ("backstory", "キャラクターの生い立ち", True),
                       ("relationship", "ユーザーとの関係性", True),
                       ("other_relationships", "他の登場人物との関係", True),
                       ("timeline", "時間軸・独自設定", True),
                       ("detailed_prompt", "詳細プロンプト（長文を原文のまま貼り付けできます）", True))),
)
LIST_FIELDS = {"personality", "speaking_style", "response_rules"}


class CharacterEditor(QDialog):
    save_requested = Signal(object)
    inspect_requested = Signal()

    def __init__(self, snapshot, *, creating=False, parent=None):
        super().__init__(parent)
        self.snapshot = snapshot
        self.creating = creating
        self.busy = False
        self.uncertain = False
        self.saving_allowed = True
        self._confirming = False
        self.setWindowTitle("キャラクターを作成" if creating else "キャラクターを編集")
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.resize(760, 780)
        self.fields = {}
        layout = QVBoxLayout(self)
        self.heading = QLabel()
        layout.addWidget(self.heading)
        note = QLabel("名前以外は任意です。未入力の設定は追加指示に使いません。保存するまで登録・変更されません。\n"
                      "長文欄・確認欄は長い本文を横スクロールで表示します。非常に長い文章は処理に時間がかかります。")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.pages = QStackedWidget(self)
        for title, fields in STEPS:
            form = QFormLayout()
            for key, label, multiline in fields:
                widget = ExactTextEdit() if multiline else QLineEdit()
                value = snapshot.data.get(key, [] if key in LIST_FIELDS else "")
                value = "\n".join(value) if key in LIST_FIELDS else value
                if multiline:
                    widget.setPlainText(value)
                    widget.setMinimumHeight(200 if key == "detailed_prompt" else 72)
                else:
                    # Every valid <=8 MiB JSON field fits within this UTF-16
                    # capacity. Qt's default 32767 silently truncates setText.
                    widget.setMaxLength(MAX_PROFILE_FILE_BYTES)
                    widget.setText(value)
                self.fields[key] = widget
                form.addRow(label, widget)
            content = QWidget()
            content.setLayout(form)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(content)
            self.pages.addWidget(scroll)
        review = QWidget()
        review_layout = QVBoxLayout(review)
        links = QHBoxLayout()
        for index, (title, _) in enumerate(STEPS):
            button = QPushButton(f"{title}を修正")
            button.clicked.connect(lambda _checked=False, index=index: self.go(index))
            links.addWidget(button)
        review_layout.addLayout(links)
        self.review = QPlainTextEdit()
        self.review.setReadOnly(True)
        review_layout.addWidget(self.review)
        self.pages.addWidget(review)
        layout.addWidget(self.pages)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setMinimumHeight(80)
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.message)
        buttons = QHBoxLayout()
        self.cancel = QPushButton("キャンセル")
        self.back = QPushButton("戻る")
        self.next = QPushButton("次へ（任意項目はスキップ可）")
        self.save = QPushButton("保存")
        self.inspect = QPushButton("保存状態を再確認")
        for button in (self.cancel, self.back, self.next, self.save, self.inspect):
            button.setAutoDefault(False)
            buttons.addWidget(button)
        self.cancel.clicked.connect(self.reject)
        self.back.clicked.connect(lambda: self.go(self.pages.currentIndex() - 1))
        self.next.clicked.connect(lambda: self.go(self.pages.currentIndex() + 1))
        self.save.clicked.connect(self.request_save)
        self.inspect.clicked.connect(self.inspect_requested)
        layout.addLayout(buttons)
        self.go(0)

    def data(self):
        result = deepcopy(self.snapshot.data)
        for key, widget in self.fields.items():
            text = widget.toPlainText() if isinstance(widget, ExactTextEdit) else widget.text()
            if key in LIST_FIELDS:
                original = self.snapshot.data.get(key, [])
                result[key] = original if text == "\n".join(original) else text.split("\n") if text else []
            else:
                result[key] = text
        if not result["first_person"].strip():
            result["first_person"] = "わたし"
        return result

    @property
    def dirty(self):
        # Empty optional defaults do not make an untouched existing file dirty.
        original = deepcopy(self.snapshot.data)
        for key in self.fields:
            original.setdefault(key, [] if key in LIST_FIELDS else "")
        return self.data() != original

    def go(self, index):
        if self.busy or not 0 <= index <= 3:
            return
        if index > 0 and not self.fields["display_name"].text().strip():
            self.message.setText("キャラクター名を入力してください。ほかの項目は任意です。")
            return
        self.pages.setCurrentIndex(index)
        self.heading.setText(f"STEP {index + 1} / 4 — {STEPS[index][0] if index < 3 else '確認・保存'}")
        self.back.setEnabled(index > 0)
        self.next.setVisible(index < 3)
        self.save.setVisible(index == 3)
        self.inspect.setVisible(self.uncertain)
        if index == 3:
            data = self.data()
            try:
                profile = CharacterProfileLoader.from_data(data, "editor")
                instructions = profile.build_instructions()
                size = len(instructions.encode("utf-8"))
                encode_profile(data)
            except (CharacterProfileError, UnicodeError, ValueError):
                self.message.setText("保存形式を確認してください。UTF-8のCharacter JSON全体は8 MiBまでです。原文は保持しています。")
                self.save.setEnabled(False)
                return
            self.save.setEnabled(not self.uncertain and self.saving_allowed)
            _wrap_text(self.review, len(instructions), before=True)
            self.review.setPlainText(instructions)
            _wrap_text(self.review, len(instructions))
            self.message.setText(
                f"JSON保存は全体8 MiBまでです。会話への投入上限は別に {MAX_PERSONA_UTF8_BYTES:,} UTF-8 bytes。現在 {size:,} bytes。\n"
                + ("この設定は上限超過のため会話で利用できません。原文の保存は可能です。"
                   if size > MAX_PERSONA_UTF8_BYTES else "保存後、次のキャラクター選択から反映します。"))

    def set_busy(self, value):
        self.busy = value  # before native callbacks
        self.pages.setEnabled(not value)
        for button in (self.cancel, self.back, self.next, self.save, self.inspect):
            button.setEnabled(not value)
        if not value:
            self.back.setEnabled(self.pages.currentIndex() > 0)
            self.save.setEnabled(not self.uncertain and self.saving_allowed)
            self.inspect.setEnabled(self.saving_allowed)

    def request_save(self):
        if self.busy or self.uncertain or not self.saving_allowed or self.pages.currentIndex() != 3:
            return
        try:
            data = self.data()
            CharacterProfileLoader.from_data(data, "editor").build_instructions().encode("utf-8")
            encode_profile(data)
        except ProfileCapacityError:
            self.message.setText("Character JSON全体の保存上限8 MiBを超えています。保存せず原文を保持しています。内容をコピーして退避できます。")
            return
        except (CharacterProfileError, UnicodeError):
            self.message.setText("設定を保存できません。名前・文字列の形式を確認してください。")
            return
        self.set_busy(True)
        self.message.setText("保存中です。完了確認までこの画面を保持します。")
        self.save_requested.emit(data)

    def reject(self):
        if self.busy or self._confirming:
            return
        self._confirming = True
        try:
            if self.dirty and QMessageBox.question(self, "未保存のCharacter設定",
                    "未保存の入力を破棄して閉じますか？", QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No) != QMessageBox.Yes:
                return
            super().reject()
        finally:
            self._confirming = False

    def accept(self):
        pass  # Only the controller's confirmed receipt may finish a save.

    def finish_saved(self):
        super().accept()

    def closeEvent(self, event):  # noqa: N802
        event.ignore()
        self.reject()
