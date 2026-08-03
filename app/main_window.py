"""Main desktop chat window for Irodori Partner."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QHBoxLayout, QMainWindow, QWidget

from app.services.openai_chat_service import OpenAIChatService
from app.widgets.character_panel import CharacterPanel, DEFAULT_PORTRAIT_PATH
from app.widgets.chat_panel import ChatPanel
from app.workers.chat_worker import ChatWorker


class ChatWorkerRunner(Protocol):
    def start(self, worker: ChatWorker) -> None: ...


class MainWindow(QMainWindow):
    def __init__(
        self,
        portrait_path: Path = DEFAULT_PORTRAIT_PATH,
        chat_service: OpenAIChatService | None = None,
        thread_pool: ChatWorkerRunner | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        self.setWindowTitle("Irodori Partner")
        self.resize(1100, 720)

        self.character_panel = CharacterPanel(portrait_path)
        self.chat_panel = ChatPanel()
        self._chat_service = chat_service or OpenAIChatService()
        self._thread_pool = thread_pool or QThreadPool.globalInstance()
        self._chat_worker: ChatWorker | None = None

        self.portrait_label = self.character_panel
        self.history_edit = self.chat_panel.history_edit
        self.message_input = self.chat_panel.message_input
        self.send_button = self.chat_panel.send_button

        self._build_ui()
        self._connect_signals()

    def send_current_message(self) -> None:
        self.chat_panel.submit_current_message()

    def _build_ui(self) -> None:
        central_widget = QWidget()
        root_layout = QHBoxLayout(central_widget)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        root_layout.addWidget(self.character_panel, 4)
        root_layout.addWidget(self.chat_panel, 6)

        self.setCentralWidget(central_widget)

    def _connect_signals(self) -> None:
        self.chat_panel.message_submitted.connect(self._on_message_submitted)

    def _on_message_submitted(self, message: str) -> None:
        if self._chat_worker is not None:
            return

        self.chat_panel.set_submitting(True)
        worker = ChatWorker(self._chat_service, message)
        self._chat_worker = worker
        worker.signals.reply_ready.connect(self._on_reply_ready)
        worker.signals.error_occurred.connect(self._on_reply_error)
        worker.signals.finished.connect(self._on_worker_finished)
        self._thread_pool.start(worker)

    def _on_reply_ready(self, reply: str) -> None:
        self.chat_panel.add_message("まどか", reply)

    def _on_reply_error(self, message: str) -> None:
        self.chat_panel.add_message("まどか", message)

    def _on_worker_finished(self) -> None:
        self._chat_worker = None
        self.chat_panel.set_submitting(False)
