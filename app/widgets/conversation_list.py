"""保存済みConversationのprojection。選択・作成authorityは持たない。"""

from datetime import datetime, timedelta, timezone

from PySide6.QtCore import Qt, Signal, QSignalBlocker
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton,
                              QTreeWidget, QTreeWidgetItem, QVBoxLayout)


class ConversationListDialog(QDialog):
    refresh_requested = Signal()
    conversation_requested = Signal(object, object)
    create_requested = Signal(object)
    rename_requested = Signal(object, object, str)

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("保存済みConversation")
        self._projection = None
        self._revision = 0
        self._editing = None
        self.resize(920, 420)
        layout = QVBoxLayout(self)
        self.detail = QLabel(self)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        self.rows = QTreeWidget(self)
        self.rows.setHeaderLabels(["会話", "種類", "更新日時", "Conversation ID"])
        self.rows.setRootIsDecorated(False)
        self.rows.setSortingEnabled(False)
        self.rows.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3):
            self.rows.header().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.rows)
        edit = QHBoxLayout()
        self.title_input = QLineEdit(self)
        self.title_input.setPlaceholderText("会話タイトル（1〜80文字）")
        self.save_title_button = QPushButton("タイトルを保存", self)
        self.cancel_title_button = QPushButton("編集をキャンセル", self)
        for widget in (self.title_input, self.save_title_button, self.cancel_title_button):
            edit.addWidget(widget)
            widget.hide()
        layout.addLayout(edit)
        buttons = QHBoxLayout()
        self.refresh_button = QPushButton("再読み込み", self)
        self.create_button = QPushButton("新しいサブConversationを作成", self)
        self.create_button.setEnabled(False)
        self.open_button = QPushButton("選択した会話を開く", self)
        self.rename_button = QPushButton("タイトルを変更…", self)
        self.rename_button.setEnabled(False)
        self.open_button.setEnabled(False)
        self.close_button = QPushButton("閉じる", self)
        for button in (self.refresh_button, self.create_button, self.rename_button, self.open_button, self.close_button):
            buttons.addWidget(button)
        # Enter in the inline editor commits once through returnPressed. It
        # must not also activate a QDialog implicit default navigation button.
        for button in (self.refresh_button, self.create_button, self.rename_button, self.open_button,
                       self.close_button, self.save_title_button, self.cancel_title_button):
            button.setAutoDefault(False)
        layout.addLayout(buttons)
        self.refresh_button.clicked.connect(self.refresh_requested)
        self.create_button.clicked.connect(lambda: self.create_requested.emit(self._projection))
        self.close_button.clicked.connect(self.reject)
        self.rows.itemSelectionChanged.connect(self._selection_changed)
        self.rows.itemDoubleClicked.connect(lambda *_: self._open())
        self.open_button.clicked.connect(self._open)
        self.rename_button.clicked.connect(self._edit_title)
        self.save_title_button.clicked.connect(self._save_title)
        self.title_input.returnPressed.connect(self._save_title)
        self.cancel_title_button.clicked.connect(self._cancel_title)

    def _cancel_title(self):
        self._editing = None
        for widget in (self.title_input, self.save_title_button, self.cancel_title_button):
            widget.hide()

    def _edit_title(self):
        item = self.rows.currentItem()
        if not self.rename_button.isEnabled() or item is None:
            return
        self._editing = (self._projection, item.data(0, Qt.ItemDataRole.UserRole))
        self.title_input.setText(item.text(0))
        for widget in (self.title_input, self.save_title_button, self.cancel_title_button):
            widget.show()
        self.title_input.setFocus()
        self.title_input.selectAll()

    def _save_title(self):
        target = self._editing
        if target is not None and target[0] is self._projection and self.rows.isEnabled():
            self.rename_requested.emit(*target, self.title_input.text())

    def _selection_changed(self):
        self.open_button.setEnabled(self.rows.isEnabled() and self.rows.currentItem() is not None)
        self.rename_button.setEnabled(self.rows.isEnabled() and self.rows.currentItem() is not None)

    def _open(self):
        item = self.rows.currentItem()
        if self.open_button.isEnabled() and item is not None:
            self.conversation_requested.emit(self._projection, item.data(0, Qt.ItemDataRole.UserRole))

    def message(self, text, *, retry=False):
        self._projection = None
        self._revision += 1
        self._cancel_title()
        self.rows.setEnabled(False)
        self.open_button.setEnabled(False)
        self.rename_button.setEnabled(False)
        self.create_button.setEnabled(False)
        self.refresh_button.setEnabled(retry)
        self.detail.setText(text)
        with QSignalBlocker(self.rows):
            self.rows.clear()

    def present(self, projection, name, summaries, main_id, current_id, *, can_create=False):
        self.message(f"{name}の保存済みConversation（{len(summaries)}件）", retry=True)
        revision = self._revision
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        items = []
        for summary in summaries:
            cid = summary.conversation.conversation_id
            role = "メインチャット" if cid == main_id else "サブConversation"
            if cid == current_id:
                role += "・現在"
            try:
                updated = (epoch + timedelta(microseconds=summary.updated_at_us)).astimezone().strftime("%Y-%m-%d %H:%M")
            except (OverflowError, OSError, ValueError):
                updated = "日時表示範囲外"
            item = QTreeWidgetItem([summary.title, role, updated, cid.value])
            item.setData(0, Qt.ItemDataRole.UserRole, cid)
            item.setToolTip(0, summary.title)
            item.setToolTip(3, cid.value)
            items.append(item)
        with QSignalBlocker(self.rows):
            self.rows.addTopLevelItems(items)
        if self._revision != revision:
            return False
        if not summaries:
            self.detail.setText(f"{name}の保存済みConversationはありません。初回メインチャットは明示作成してください。")
        self.rows.setEnabled(True)
        if self._revision != revision:
            return False
        self._projection = projection
        self.create_button.setEnabled(can_create)
        return True
