"""Main desktop chat window for Irodori Partner."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PORTRAIT_PATH = (
    PROJECT_ROOT / "assets" / "private" / "madoka" / "portrait_neutral.png"
)


class PortraitLabel(QLabel):
    """A label that keeps the source portrait scaled to the available space."""

    def __init__(self, image_path: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._source_pixmap: QPixmap | None = None

        self.setAlignment(Qt.AlignCenter)
        self.setMinimumWidth(360)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setStyleSheet(
            """
            QLabel {
                background: #f6f1eb;
                border-right: 1px solid #d7d1c9;
                color: #5c554c;
                font-size: 16px;
            }
            """
        )

        self.load_portrait(image_path)

    def load_portrait(self, image_path: Path) -> None:
        if not image_path.exists():
            self._source_pixmap = None
            self.setPixmap(QPixmap())
            self.setText("立ち絵が見つかりません")
            return

        pixmap = QPixmap(str(image_path))
        if pixmap.isNull():
            self._source_pixmap = None
            self.setPixmap(QPixmap())
            self.setText("立ち絵が見つかりません")
            return

        self._source_pixmap = pixmap
        self.setText("")
        self._update_scaled_pixmap()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override name
        super().resizeEvent(event)
        self._update_scaled_pixmap()

    def _update_scaled_pixmap(self) -> None:
        if self._source_pixmap is None:
            return

        scaled = self._source_pixmap.scaled(
            self.size(),
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
        self.setPixmap(scaled)


class MainWindow(QMainWindow):
    def __init__(
        self,
        portrait_path: Path = DEFAULT_PORTRAIT_PATH,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        self.setWindowTitle("Irodori Partner")
        self.resize(1100, 720)

        self.portrait_label = PortraitLabel(portrait_path)
        self.history_edit = QTextEdit()
        self.message_input = QLineEdit()
        self.send_button = QPushButton("送信")

        self._build_ui()
        self._connect_signals()

    def send_current_message(self) -> None:
        message = self.message_input.text().strip()
        if not message:
            return

        self.history_edit.append(f"あなた: {message}")
        self.message_input.clear()

    def _build_ui(self) -> None:
        central_widget = QWidget()
        root_layout = QHBoxLayout(central_widget)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        chat_area = QWidget()
        chat_layout = QVBoxLayout(chat_area)
        chat_layout.setContentsMargins(24, 24, 24, 24)
        chat_layout.setSpacing(16)

        self.history_edit.setReadOnly(True)
        self.history_edit.setPlaceholderText("会話履歴")
        self.history_edit.setStyleSheet(
            """
            QTextEdit {
                background: #ffffff;
                border: 1px solid #ddd7cf;
                border-radius: 6px;
                color: #2f2d2a;
                font-size: 15px;
                padding: 12px;
            }
            """
        )

        input_row = QWidget()
        input_layout = QHBoxLayout(input_row)
        input_layout.setContentsMargins(0, 0, 0, 0)
        input_layout.setSpacing(12)

        self.message_input.setPlaceholderText("メッセージを入力")
        self.message_input.setMinimumHeight(40)
        self.message_input.setStyleSheet(
            """
            QLineEdit {
                background: #ffffff;
                border: 1px solid #cfc8bf;
                border-radius: 6px;
                color: #2f2d2a;
                font-size: 15px;
                padding: 8px 10px;
            }
            QLineEdit:focus {
                border-color: #8a7562;
            }
            """
        )

        self.send_button.setMinimumHeight(40)
        self.send_button.setMinimumWidth(88)
        self.send_button.setStyleSheet(
            """
            QPushButton {
                background: #5f6f52;
                border: none;
                border-radius: 6px;
                color: #ffffff;
                font-size: 15px;
                padding: 8px 16px;
            }
            QPushButton:hover {
                background: #526247;
            }
            QPushButton:pressed {
                background: #46533d;
            }
            """
        )

        input_layout.addWidget(self.message_input)
        input_layout.addWidget(self.send_button)

        chat_layout.addWidget(self.history_edit)
        chat_layout.addWidget(input_row)

        root_layout.addWidget(self.portrait_label, 4)
        root_layout.addWidget(chat_area, 6)

        self.setCentralWidget(central_widget)

    def _connect_signals(self) -> None:
        self.send_button.clicked.connect(self.send_current_message)
        self.message_input.returnPressed.connect(self.send_current_message)
