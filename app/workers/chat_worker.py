"""Background worker for chat reply generation."""

from __future__ import annotations

from PySide6.QtCore import QObject, QRunnable, Signal, Slot

from app.services.openai_chat_service import OpenAIChatService, OpenAIChatServiceError


class ChatWorkerSignals(QObject):
    """Signals emitted by ChatWorker."""

    reply_ready = Signal(str)
    error_occurred = Signal(str)
    finished = Signal()


class ChatWorker(QRunnable):
    """Run chat reply generation outside the UI thread."""

    def __init__(
        self,
        service: OpenAIChatService,
        user_text: str,
        instructions: str | None = None,
    ) -> None:
        super().__init__()
        self.service = service
        self.user_text = user_text
        self.instructions = instructions
        self.signals = ChatWorkerSignals()

    @Slot()
    def run(self) -> None:
        try:
            if self.instructions is None:
                reply = self.service.generate_reply(self.user_text)
            else:
                reply = self.service.generate_reply(
                    self.user_text,
                    instructions=self.instructions,
                )
        except OpenAIChatServiceError as exc:
            self.signals.error_occurred.emit(str(exc))
        except Exception:
            self.signals.error_occurred.emit(
                "予期しない問題が発生しました。時間をおいてもう一度お試しください。"
            )
        else:
            self.signals.reply_ready.emit(reply)
        finally:
            self.signals.finished.emit()
