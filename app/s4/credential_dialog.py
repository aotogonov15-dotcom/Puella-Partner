"""Masked session entry component. The live entry checks the unchanged gate first."""
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QLineEdit, QVBoxLayout
from PySide6.QtCore import Qt

from app.llm.responses import LLMFailure
from .credentials import SessionCredentials, prepare_live_trial


class SessionCredentialDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("限定試験の資格情報")
        self._source = None
        layout = QVBoxLayout(self)
        notice = QLabel("本人が選んだキーを、この試験のメモリ内だけで使います。通常の設定・DB・ログへ保存しません。")
        notice.setWordWrap(True)
        layout.addWidget(notice)
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.Password)
        self.key_edit.setMaxLength(1024)
        self.key_edit.setContextMenuPolicy(Qt.NoContextMenu)
        self.key_edit.setAccessibleName("APIキー（非表示・試験中のみ）")
        layout.addWidget(self.key_edit)
        self.error_label = QLabel()
        layout.addWidget(self.error_label)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def accept(self):
        if self._source is not None:
            return
        try:
            self._source = SessionCredentials(self.key_edit.text())
        except LLMFailure:
            self.key_edit.setText("")
            self.error_label.setText("資格情報を確認できません。入力内容は表示・保存しません。")
            return
        self.key_edit.setText("")  # setText also resets Qt's edit/undo history.
        self.error_label.setText("")
        super().accept()

    def take_source(self):
        source, self._source = self._source, None
        return source

    def reject(self):
        self.key_edit.setText("")
        if self._source is not None:
            self._source.close()
            self._source = None
        super().reject()

    def closeEvent(self, event):
        self.reject()
        event.accept()


def request_live_session_credentials(parent=None):
    # This raises before even constructing a dialog in this preparation build.
    prepare_live_trial(None)
    raise LLMFailure("not_authorized")
