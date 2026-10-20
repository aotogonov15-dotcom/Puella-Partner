"""4段階の手動Character編集。保存はcontrollerへ明示的に引き渡す。"""

from copy import deepcopy

from PySide6.QtCore import QMimeData, Qt, Signal
from PySide6.QtWidgets import (QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QStackedWidget, QVBoxLayout, QWidget)

from app.models.chat_context import MAX_PERSONA_UTF8_BYTES
from app.services.character_profile_loader import CharacterProfileLoader, CharacterProfileError
from app.services.character_profiles import encode_profile, ProfileCapacityError


def _boundaries(raw):
    """Map Qt's plain text boundaries back to the unnormalized source."""
    positions = [0]
    index = 0
    while index < len(raw):
        index += 2 if raw[index:index + 2] == "\r\n" else 1
        positions.append(index)
    return positions


class ExactTextEdit(QPlainTextEdit):
    """Keep source line endings/Unicode that QTextDocument renders normalized.

    Prefix/suffix splicing retains untouched source during native edits. Paste
    and copy explicitly carry the original text, including CRLF and NBSP.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._source = self._canonical = ""
        self._positions = [0]
        self._setting = False
        self._history, self._redo = [], []
        self._undo_steps = 0
        self._new_command = False
        self.document().undoCommandAdded.connect(self._command_added)
        self.textChanged.connect(self._sync_source)

    def _command_added(self):
        self._new_command = True

    def setPlainText(self, text):  # noqa: N802
        self._source = text
        self._positions = _boundaries(text)
        self._setting = True
        try:
            super().setPlainText(text)
            self._canonical = super().toPlainText()
            self._history, self._redo = [], []
            self._undo_steps = self.document().availableUndoSteps()
            self._new_command = False
        finally:
            self._setting = False

    def toPlainText(self):  # noqa: N802
        return self._source

    def _selection(self):
        cursor = self.textCursor()
        raw_utf16 = self._canonical.encode("utf-16-le")
        start = len(raw_utf16[:cursor.selectionStart() * 2].decode("utf-16-le"))
        end = len(raw_utf16[:cursor.selectionEnd() * 2].decode("utf-16-le"))
        return start, end

    def _splice(self, start, end, text, inserted_positions=None):
        positions = self._positions
        left, right = positions[start], positions[end]
        removed = self._source[left:right]
        removed_positions = [p - left for p in positions[start:end + 1]]
        inserted_positions = inserted_positions if inserted_positions is not None else _boundaries(text)
        self._source = self._source[:left] + text + self._source[right:]
        delta = len(text) - (right - left)
        self._positions = (positions[:start + 1]
            + [left + p for p in inserted_positions[1:]]
            + [p + delta for p in positions[end + 1:]])
        return start, removed, text, removed_positions, inserted_positions

    def _record(self, edit):
        steps = self.document().availableUndoSteps()
        self._redo.clear()
        if self._history and self._history[-1][1] == steps:
            self._history[-1][2].append(edit)  # Qt coalesces consecutive typing
        else:
            self._history.append((self._undo_steps, steps, [edit]))
        self._undo_steps = steps
        self._new_command = False

    def _restore_history(self, after):
        steps = self.document().availableUndoSteps()
        restored = False
        if steps < self._undo_steps:
            while self._history and self._history[-1][1] > steps:
                group = self._history.pop()
                for start, removed, inserted, old_positions, new_positions in reversed(group[2]):
                    self._splice(start, start + len(new_positions) - 1, removed, old_positions)
                self._redo.append(group)
                restored = True
        elif not self._new_command and self._redo and steps > self._undo_steps:
            while self._redo and self._redo[-1][1] <= steps:
                group = self._redo.pop()
                for start, removed, inserted, old_positions, new_positions in group[2]:
                    self._splice(start, start + len(old_positions) - 1, inserted, new_positions)
                self._history.append(group)
                restored = True
        if restored:
            self._canonical = after
            self._undo_steps = steps
            self._new_command = False
        return restored

    def insertPlainText(self, text):  # noqa: N802
        start, end = self._selection()
        edit = self._splice(start, end, text)
        self._setting = True
        try:
            super().insertPlainText(text)
            self._canonical = super().toPlainText()
            self._record(edit)
        finally:
            self._setting = False

    def insertFromMimeData(self, source):  # noqa: N802
        if source.hasText():
            self.insertPlainText(source.text())

    def createMimeDataFromSelection(self):  # noqa: N802
        start, end = self._selection()
        mime = QMimeData()
        mime.setText(self._source[self._positions[start]:self._positions[end]])
        return mime

    def _sync_source(self):
        if self._setting:
            return
        after, before = super().toPlainText(), self._canonical
        if self._restore_history(after):
            return
        left = 0
        while left < min(len(after), len(before)) and after[left] == before[left]:
            left += 1
        right = 0
        while (right < min(len(after), len(before)) - left
               and after[len(after) - right - 1] == before[len(before) - right - 1]):
            right += 1
        edit = self._splice(left, len(before) - right,
                            after[left:len(after) - right if right else len(after)])
        self._canonical = after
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
        note = QLabel("名前以外は任意です。未入力の設定は追加指示に使いません。保存するまで登録・変更されません。")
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
            self.review.setPlainText(instructions)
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
