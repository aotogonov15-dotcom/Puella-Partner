"""タイトルの明示的な入口と、次回起動に適用するアプリ共通設定。"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFormLayout,
                              QLabel, QPushButton, QVBoxLayout, QWidget)

from app.services.user_settings import StartupDestination


DESTINATIONS = {
    StartupDestination.HOME: "ホーム画面",
    StartupDestination.LAST_CHARACTER_MAIN: "前回キャラクターのメインチャット",
    StartupDestination.LAST_CONVERSATION: "前回開いたチャット",
    StartupDestination.CHARACTER_SELECTION: "キャラクター選択画面",
}


class _TitleButton(QPushButton):
    def keyPressEvent(self, event):  # noqa: N802
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            if not event.isAutoRepeat():
                self.click()
            event.accept()
        else:
            super().keyPressEvent(event)


class TitleScreen(QWidget):
    continued = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._used = False
        layout = QVBoxLayout(self)
        self.enter = _TitleButton("Puella Partner\n\nクリック・タップ、または Enter / Space で進む", self)
        self.enter.setStyleSheet("font-size: 24px; border: none; padding: 40px;")
        self.enter.clicked.connect(self.proceed)
        layout.addWidget(self.enter, 1)
        self.setFocusProxy(self.enter)

    def proceed(self):
        if self._used or not self.isEnabled():
            return
        self._used = True  # latch before the synchronous notification
        self.enter.setEnabled(False)
        self.continued.emit()


class StartupSettingsDialog(QDialog):
    save_requested = Signal(bool, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("アプリ設定")
        layout = QVBoxLayout(self)
        self.show_title = QCheckBox("起動時にタイトル画面を表示", self)
        self.destination = QComboBox(self)
        for value, label in DESTINATIONS.items():
            self.destination.addItem(label, value)
        layout.addWidget(self.show_title)
        form = QFormLayout()
        form.addRow("タイトル通過後の起動先", self.destination)
        layout.addLayout(form)
        self.message = QLabel("変更は次回起動から反映されます。", self)
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        self.save = QPushButton("保存", self)
        self.save.clicked.connect(self._save)
        layout.addWidget(self.save)
        done = QPushButton("閉じる", self)
        done.clicked.connect(self.hide)
        layout.addWidget(done)

    def present(self, settings):
        self.show_title.setChecked(settings.show_title)
        self.destination.setCurrentIndex(self.destination.findData(settings.destination))
        self.message.setText("変更は次回起動から反映されます。")
        self.set_busy(False)
        self.show()
        self.raise_()

    def set_busy(self, busy):
        for widget in (self.show_title, self.destination, self.save):
            widget.setEnabled(not busy)

    def _save(self):
        self.set_busy(True)
        self.message.setText("保存を確認しています…")
        self.save_requested.emit(self.show_title.isChecked(), StartupDestination(self.destination.currentData()))

    def completed(self, success):
        self.set_busy(False)
        self.message.setText("保存しました。次回起動から反映されます。" if success else
                             "保存結果を確認できません。設定を開き直して確認してください。")
