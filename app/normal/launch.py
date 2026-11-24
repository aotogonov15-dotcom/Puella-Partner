"""Explicit startup and resume; no automatic data adoption."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QFileDialog, QLabel, QLineEdit,
    QMessageBox, QPushButton, QVBoxLayout)

from .storage import NormalTarget
from .startup_settings import StartupSettingsPanel


_TARGET_ERROR = "会話保存先を確認できません。既存データは置換しません。新規作成には未作成の保存先を指定してください。"
_STARTUP_NOTE = ("正常に開いた保存先を起動履歴に記録します。保存先は自動では開きません。"
                 "再開時は前回選んだキャラクターと保存済み会話を開きます。"
                 "有料接続・音声は毎回無効で起動します。旧版データの自動取込みはしません。")


class LaunchDialog(QDialog):
    def __init__(self, preferences=None, parent=None):
        super().__init__(parent)
        self.preferences = preferences
        self.action = None
        self.setWindowTitle("Puella Partner — ホーム")
        self.resize(540, 320)
        layout = QVBoxLayout(self)
        title = QLabel("前回の会話を再開するか、保存先を選んでください。")
        title.setWordWrap(True)
        layout.addWidget(title)
        self.recent_path = QLineEdit()
        self.recent_path.setReadOnly(True)
        self.recent_path.setAccessibleName("前回の会話保存先")
        layout.addWidget(self.recent_path)
        self.resume_button = self._button(layout, "前回の会話を再開", "resume")
        self.open_button = self._button(layout, "別の保存先を開く", "open")
        self.create_button = self._button(layout, "新しく会話を始める", "create")
        self.restore_button = self._button(layout, "バックアップから復元", "restore")
        self.forget_button = QPushButton("起動履歴を消去（会話データは残す）")
        self.forget_button.clicked.connect(self.forget)
        layout.addWidget(self.forget_button)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.PlainText)
        layout.addWidget(self.message)
        self.note = QLabel(_STARTUP_NOTE)
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.settings_panel = StartupSettingsPanel(preferences, self)
        layout.addWidget(self.settings_panel)
        self.destination_box = self.settings_panel.destination_box
        self.save_destination_button = self.settings_panel.save_button
        self.settings_panel.reload_button.clicked.connect(self._refresh_recent)
        self.cancel_button = QPushButton("終了")
        self.cancel_button.clicked.connect(self.reject)
        layout.addWidget(self.cancel_button)
        # Enter must never adopt a remembered path by accident.
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self.refresh()

    def _button(self, layout, text, action):
        button = QPushButton(text)
        button.clicked.connect(lambda: self.choose(action))
        layout.addWidget(button)
        return button

    def choose(self, action):
        self.action = action
        self.accept()

    def refresh(self):
        self.settings_panel.refresh()
        self._refresh_recent()

    def _refresh_recent(self):
        recent = self.preferences.recent if self.preferences else None
        self.note.setText(_STARTUP_NOTE)
        self.recent_path.setText(recent.root if recent else "前回の保存先は未登録です")
        self.recent_path.setCursorPosition(0)
        self.resume_button.setEnabled(recent is not None)
        self.forget_button.setEnabled(bool(self.preferences and self.preferences.available
            and (recent or self.preferences.warning)))
        self.message.setText("起動履歴を読み取れません。ファイルは変更していません。"
            "別の保存先を選んで続行できます。再登録する場合だけ起動履歴を消去してください。"
            if self.preferences and self.preferences.warning else "")

        if self.preferences and not self.preferences.available:
            self.message.setText("起動履歴の保存場所を確認できません。今回は起動履歴を読み書きせず、保存先の手動選択で続行できます。")
            self.note.setText("起動履歴は今回使用しません。旧版データの自動取込みはしません。"
                             "有料接続・音声は毎回無効で起動します。")

    def save_destination(self):
        return self.settings_panel.save()

    def forget(self):
        if self.preferences is None:
            return
        answer = QMessageBox.question(self, "起動履歴の消去",
            "前回の保存先の表示だけを消去します。キャラクター・会話・記憶・バックアップは削除しません。続行しますか？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        try:
            self.preferences.forget()
        except Exception:
            self.message.setText("起動履歴を消去できませんでした。会話データは変更していません。")
            return
        self.refresh()


def choose_target(parent=None, *, preferences=None):
    """Return only an explicitly selected normal target; never fallback on failure."""
    while True:
        dialog = LaunchDialog(preferences, parent)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        selected = dialog.action if accepted else None
        if selected == "restore":
            from .data_dialog import DataProtectionDialog
            restore = DataProtectionDialog(parent=parent,
                destination_guard=preferences.check_target if preferences else None)
            if (restore.exec() == QDialog.DialogCode.Accepted and restore.last_result is not None
                    and restore.last_result.outcome == "complete"
                    and restore.last_result.code == "restore_complete"):
                try:
                    if preferences:
                        preferences.check_target(restore.last_result.path)
                    return NormalTarget.prepare(restore.last_result.path)
                except Exception:
                    QMessageBox.warning(parent, "復元先を開けません", _TARGET_ERROR)
            continue
        if selected == "resume":
            recent = preferences.recent if preferences else None
            if recent is None:
                continue
            try:
                preferences.check_target(recent.root)
                target = NormalTarget.prepare(recent.root)
                if target.store_id != recent.store_id:
                    raise ValueError()
                return target
            except Exception:
                QMessageBox.warning(parent, "前回の保存先を再開できません",
                    "前回と同じ保存先であることを確認できません。移動・削除・置換の有無を確認し、"
                    "必要なら「別の保存先を開く」で選び直してください。データは作成・置換しません。")
            continue
        if selected == "create":
            path, _ = QFileDialog.getSaveFileName(parent, "新しい保存先フォルダー名を指定", "", "",
                options=QFileDialog.DontConfirmOverwrite)
            create = True
        elif selected == "open":
            path = QFileDialog.getExistingDirectory(parent, "既存の通常会話の保存先を選択")
            create = False
        else:
            return None
        if not path:
            continue
        try:
            if preferences:
                preferences.check_target(path)
            return NormalTarget.prepare(path, create=create)
        except Exception:
            # Paths and exception messages may contain private text or secrets.
            QMessageBox.warning(parent, "保存先を開けません", _TARGET_ERROR)


def choose_initial_target(parent=None, *, preferences=None, allow_manual=True):
    """Resolve the configured initial route; never substitute another chat."""
    if preferences is None and allow_manual:
        return choose_target(parent, preferences=None), "conversation"
    destination = preferences.destination if preferences is not None else "home"
    usable = preferences is not None and preferences.available and not preferences.warning
    if usable and destination == "home" and allow_manual:
        # HOME keeps the explicit S15 launcher actions. Saving a new destination
        # here affects the next launch, not this already chosen startup route.
        return choose_target(parent, preferences=preferences), "conversation"
    if usable and destination != "home" and preferences.recent is not None:
        recent = preferences.recent
        try:
            preferences.check_target(recent.root)
            target = NormalTarget.prepare(recent.root)
            if target.store_id != recent.store_id:
                raise ValueError()
            return target, destination
        except Exception:
            pass
    if not allow_manual:
        raise ValueError("startup_target_unconfirmed")
    QMessageBox.warning(parent, "起動先を確認できません",
        "設定した起動先の保存先を確認できません。会話を自動では開かず、保存先を選び直します。"
        "会話データの作成・置換は行いません。")
    return choose_target(parent, preferences=preferences), "character_selection"
