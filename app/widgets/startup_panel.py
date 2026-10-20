"""永続製品経路のhome/selection/loading/error表示。authorityは持たない。"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget
from shiboken6 import isValid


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

    def present(self, title, detail, actions, *, is_current=lambda: True):
        # Detach custody before native calls can reenter present(). Cleanup is
        # unconditional, but only touches this frame's old widgets, never the
        # buttons installed by a newer presentation.
        if not is_current():
            return
        old, self.buttons = self.buttons, []
        for button in old:
            self._retire_button(button)
        if not is_current():
            return
        self.title.setText(title)
        if not is_current():
            return
        self.detail.setText(detail)
        if not is_current():
            return
        for label, callback in actions:
            # No parent yet: publish custody before addWidget can synchronously
            # deliver ChildAdded/ParentChange or show/layout notifications.
            button = QPushButton(label)
            if not is_current():
                self._retire_button(button)
                return
            button.clicked.connect(callback)
            self.buttons.append(button)
            self.actions.addWidget(button)
            if not is_current():
                self._retire_button(button)
                return

    def _retire_button(self, button):
        if isValid(button):
            button.deleteLater()
            self.actions.removeWidget(button)
        if isValid(button):
            button.hide()
        if isValid(button):
            button.setEnabled(False)
