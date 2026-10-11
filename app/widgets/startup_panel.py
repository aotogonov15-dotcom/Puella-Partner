"""永続製品経路のhome/selection/loading/error表示。authorityは持たない。"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget


class StartupPanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(40, 40, 40, 40)
        self.title = QLabel()
        self.title.setStyleSheet("font-size: 24px; font-weight: bold; margin-bottom: 12px;")
        self.detail = QLabel()
        self.detail.setWordWrap(True)
        self.location = QLabel()
        self.location.setWordWrap(True)
        # Long absolute paths must wrap within the user's window, rather than
        # make QStackedWidget's hidden startup page widen the chat window.
        self.location.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.detail.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.location.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        for label in (self.title, self.detail, self.location):
            label.setTextFormat(Qt.TextFormat.PlainText)
        self.layout.addWidget(self.title)
        self.layout.addWidget(self.detail)
        self.actions = QVBoxLayout()
        self.layout.addLayout(self.actions)
        self.layout.addStretch()
        self.layout.addWidget(self.location)
        self.buttons = []

    def present(self, title, detail, actions):
        # Removing old widgets disconnects their callbacks at native deletion.
        # Controller callbacks also capture exact navigation tokens.
        for button in self.buttons:
            self.actions.removeWidget(button)
            button.setEnabled(False)
            button.deleteLater()
        self.buttons = []
        self.title.setText(title)
        self.detail.setText(detail)
        for label, callback in actions:
            button = QPushButton(label, self)
            button.clicked.connect(callback)
            self.actions.addWidget(button)
            self.buttons.append(button)
