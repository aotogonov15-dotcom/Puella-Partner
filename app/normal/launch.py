"""Explicit first-launch destination selection; no automatic data adoption."""
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

from .storage import NormalTarget


_TARGET_ERROR = "会話保存先を確認できません。既存データは置換しません。新規作成には未作成の保存先を指定してください。"


def choose_target(parent=None):
    """Return only a user-selected, validated normal target, or None on cancel."""
    while True:
        dialog = QMessageBox(parent)
        dialog.setWindowTitle("Puella Partner — 会話の保存先")
        dialog.setText("新しい通常会話の保存先を選んでください。旧版のデータは自動的に取り込みません。")
        create_button = dialog.addButton("新規作成", QMessageBox.ActionRole)
        open_button = dialog.addButton("既存の通常会話を開く", QMessageBox.ActionRole)
        restore_button = dialog.addButton("バックアップから復元", QMessageBox.ActionRole)
        cancel_button = dialog.addButton("キャンセル", QMessageBox.RejectRole)
        dialog.setDefaultButton(cancel_button)
        dialog.setEscapeButton(cancel_button)
        dialog.exec()
        selected = dialog.clickedButton()
        if selected is restore_button:
            from .data_dialog import DataProtectionDialog
            restore = DataProtectionDialog(parent=parent)
            if (restore.exec() == QDialog.DialogCode.Accepted and restore.last_result is not None
                    and restore.last_result.outcome == "complete"
                    and restore.last_result.code == "restore_complete"):
                try:
                    return NormalTarget.prepare(restore.last_result.path)
                except Exception:
                    QMessageBox.warning(parent, "復元先を開けません", _TARGET_ERROR)
            continue
        if selected is create_button:
            path, _ = QFileDialog.getSaveFileName(parent, "新しい保存先フォルダー名を指定", "", "",
                options=QFileDialog.DontConfirmOverwrite)
            create = True
        elif selected is open_button:
            path = QFileDialog.getExistingDirectory(parent, "既存の通常会話の保存先を選択")
            create = False
        else:
            return None
        if not path:
            continue
        try:
            return NormalTarget.prepare(path, create=create)
        except Exception:
            # Paths and exception messages may contain private text or secrets.
            QMessageBox.warning(parent, "保存先を開けません", _TARGET_ERROR)
