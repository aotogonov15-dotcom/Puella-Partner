"""Manual whole-store backup/restore, without replacing an existing target."""
from concurrent.futures import Future
from threading import Thread
from time import monotonic

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QVBoxLayout)

from .backup import BackupResult, verify_backup, restore_backup
from .data_protection import _MESSAGES, _REASONS


class DataProtectionDialog(QDialog):
    def __init__(self, controller=None, parent=None, *, destination_guard=None):
        super().__init__(parent)
        self.controller = controller
        self._destination_guard = destination_guard
        self.last_result = None
        self._worker = None
        self._future = None
        self._started = None
        self.setWindowTitle("データのバックアップ・復元")
        self.setWindowModality(Qt.WindowModal)
        available = self.screen().availableGeometry()
        self.resize(min(660, max(320, available.width()-40)), 490)
        layout = QVBoxLayout(self)
        text = QLabel(
            "保存済みの会話履歴・キャラクター設定・記憶メモ・設定・使用量記録を一式で保管します。\n"
            "復元は未作成の新しいフォルダーだけに行います。現在のデータは上書きしません。\n"
            "バックアップは暗号化されません。信頼できる別の保存媒体にも保管してください。")
        text.setWordWrap(True)
        layout.addWidget(text)
        scope = QLabel(
            "未送信入力・未保存の設定、APIキー、有料接続の同意、モデル・外部の参照音声、音声キャッシュは含めません。\n"
            "このアプリの通常会話と、記憶機能追加前の通常データに対応します。"
            "旧経路・未知の形式・破損したデータは自動変換や初期化をしません。")
        scope.setWordWrap(True)
        layout.addWidget(scope)
        actions = QHBoxLayout()
        self.backup_button = QPushButton("新しくバックアップ")
        self.verify_button = QPushButton("バックアップを検証")
        self.restore_button = QPushButton("新しい保存先に復元")
        for button in (self.backup_button, self.verify_button, self.restore_button):
            actions.addWidget(button)
            button.setAutoDefault(False)
        layout.addLayout(actions)
        self.status = QLabel("会話・保存・音声処理を終了してから操作してください。")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setAccessibleName("データ保護の処理状態")
        layout.addWidget(self.status)
        self.result_path = QLineEdit()
        self.result_path.setReadOnly(True)
        self.result_path.setAccessibleName("処理対象の保存先")
        layout.addWidget(self.result_path)
        self.next_step = QLabel()
        self.next_step.setWordWrap(True)
        layout.addWidget(self.next_step)
        self.open_button = QPushButton("復元した保存先を開く")
        self.open_button.setVisible(controller is None)
        self.open_button.setEnabled(False)
        self.open_button.clicked.connect(self.accept)
        layout.addWidget(self.open_button)
        self.close_button = QPushButton("閉じる")
        self.close_button.clicked.connect(self.reject)
        layout.addWidget(self.close_button)
        self.backup_button.clicked.connect(self._choose_backup)
        self.verify_button.clicked.connect(self._choose_verify)
        self.restore_button.clicked.connect(self._choose_restore)
        self.timer = QTimer(self)
        self.timer.setInterval(25)
        self.timer.timeout.connect(self._poll)
        if controller is not None:
            controller.protection_completed.connect(self._completed)
            controller.changed.connect(self._refresh)
        self.finished.connect(self._disconnect)
        self._refresh()

    @property
    def busy(self):
        if self.controller is not None:
            return self.controller.protection_busy
        return self._worker is not None

    def _refresh(self):
        allowed = not self.busy and (self.controller is None or self.controller.can_protect_data)
        self.backup_button.setEnabled(allowed and self.controller is not None)
        self.verify_button.setEnabled(allowed)
        self.restore_button.setEnabled(allowed)
        self.close_button.setEnabled(not self.busy)
        self.open_button.setEnabled(not self.busy and self.last_result is not None
            and self.last_result.outcome == "complete" and self.last_result.code == "restore_complete")

    def _new_destination(self, title):
        path, _ = QFileDialog.getSaveFileName(self, title, "", "",
            options=QFileDialog.DontConfirmOverwrite)
        return path

    def _choose_backup(self):
        path = self._new_destination("未作成のバックアップフォルダー名を指定")
        if path:
            self.start("create_backup", path)

    def _choose_verify(self):
        source = QFileDialog.getExistingDirectory(self, "バックアップフォルダーを選択")
        if source:
            self.start("verify_backup", source)

    def _choose_restore(self):
        source = QFileDialog.getExistingDirectory(self, "復元するバックアップフォルダーを選択")
        if not source:
            return
        destination = self._new_destination("未作成の新しい復元先フォルダー名を指定")
        if destination:
            self.start("restore_backup", source, destination)

    def start(self, operation, *paths):
        if self.busy or operation not in ("create_backup", "verify_backup", "restore_backup"):
            return False
        if self.controller is None and operation == "create_backup":
            return False
        if operation in ("create_backup", "restore_backup") and self._destination_guard is not None:
            try:
                self._destination_guard(paths[1] if operation == "restore_backup" else paths[0])
            except Exception:
                self._completed(BackupResult("rejected", "backup_destination_related", None))
                return False
        if self.controller is not None:
            if not self.controller.protect_data(operation, *paths):
                return False
        else:
            future = Future()
            action = verify_backup if operation == "verify_backup" else restore_backup
            def run():
                try:
                    future.set_result(action(*paths))
                except Exception:
                    future.set_result(BackupResult("unknown", "operation_unknown", None))
            self._future = future
            worker = Thread(target=run, name="puella-restore", daemon=False)
            try:
                worker.start()
            except RuntimeError:
                self._future = None
                self._completed(BackupResult("rejected", "backup_worker_unavailable", None))
                return False
            self._worker = worker
        self.last_result = None
        self.result_path.clear()
        self.next_step.clear()
        self.status.setText("データを検証・処理しています。完了まで待ってください。")
        self._started = monotonic()
        self.timer.start()
        self._refresh()
        return True

    def _poll(self):
        if self.controller is None and self._worker is not None:
            if self._future.done() and not self._worker.is_alive():
                self._worker.join(0)
                result = self._future.result()
                self._worker = self._future = None
                self._completed(result)
        if self.busy and self._started is not None and monotonic()-self._started > 10:
            self.status.setText("処理の終了はまだ確認できません。処理担当の帰還を待っています。"
                                "強制終了した場合は出力を成功扱いにしないでください。")

    def _completed(self, result):
        self.timer.stop()
        self.last_result = result
        self.result_path.clear()
        self.next_step.clear()
        if result.path is not None:
            self.result_path.setText(str(result.path))
        if result.outcome == "complete":
            self.status.setText(_MESSAGES.get(result.code, "検証が完了しました。"))
            if result.code == "restore_complete":
                self.next_step.setText("復元先の内容を確認してください。"
                    + ("このウィンドウを閉じ、アプリを再起動して新しい保存先を選択できます。"
                       if self.controller is not None else "「復元した保存先を開く」で続行できます。"))
        else:
            self.status.setText({
                "rejected": "処理を拒否しました。破損・非対応の形式や、既に存在する保存先を確認してください。",
                "partial": "処理は完了していません。新しい出力先に途中のファイルが残る場合があります。",
                "unknown": "処理結果を確認できません。出力を成功扱いにしないでください。",
            }.get(result.outcome, "処理結果を確認できません。"))
            if result.code in _REASONS:
                self.status.setText(self.status.text() + "\n" + _REASONS[result.code])
            self.next_step.setText("既存データは上書きしていません。出力先を確認し、自動的に再実行しないでください。")
        self._refresh()

    def request_close(self):
        if self.busy:
            self.status.setText("処理の終了を待っています。完了するまで閉じられません。")
            return False
        super().reject()
        return True

    def reject(self):
        self.request_close()

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
            self.status.setText("処理の終了は未確認です。完了まで待ってください。")
        else:
            super().closeEvent(event)

    def _disconnect(self, *_):
        self.timer.stop()
        if self.controller is not None:
            for signal, slot in ((self.controller.protection_completed, self._completed),
                                 (self.controller.changed, self._refresh)):
                try:
                    signal.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
