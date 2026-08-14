"""Background worker for chat reply generation."""

from __future__ import annotations

from time import perf_counter
from typing import Callable

from PySide6.QtCore import QObject, QRunnable, Signal, Slot

from app.models.chat_timing import ChatTimingMetrics, log_chat_timing
from app.services.openai_chat_service import OpenAIChatService, OpenAIChatServiceError


class ChatWorkerSignals(QObject):
    """Signals emitted by ChatWorker."""

    partial_reply_ready = Signal(str)
    reply_ready = Signal(str, object)
    error_occurred = Signal(str, object)
    finished = Signal()


class ChatWorker(QRunnable):
    """Run chat reply generation outside the UI thread."""

    def __init__(
        self,
        service: OpenAIChatService,
        user_text: str,
        instructions: str | None = None,
        timer: Callable[[], float] = perf_counter,
    ) -> None:
        super().__init__()
        self.service = service
        self.user_text = user_text
        self.instructions = instructions
        self._timer = timer
        self.signals = ChatWorkerSignals()

    @Slot()
    def run(self) -> None:
        log_chat_timing("worker_start")
        worker_started_at = self._timer()
        timing = ChatTimingMetrics()
        reply: str | None = None
        error_message: str | None = None

        try:
            reply, timing = self._generate_reply()
        except OpenAIChatServiceError as exc:
            timing = exc.timing or timing
            error_message = str(exc)
        except Exception:
            error_message = "予期しない問題が発生しました。時間をおいてもう一度お試しください。"

        timing = timing.with_worker_elapsed_seconds(self._timer() - worker_started_at)
        log_chat_timing("worker_complete", elapsed=timing.worker_elapsed_seconds)

        if error_message is not None:
            self.signals.error_occurred.emit(error_message, timing)
        elif reply is not None:
            self.signals.reply_ready.emit(reply, timing)
        self.signals.finished.emit()

    def _generate_reply(self) -> tuple[str, ChatTimingMetrics]:
        if hasattr(self.service, "stream_reply_with_metrics"):
            accumulated_reply = ""

            def handle_delta(delta: str) -> None:
                nonlocal accumulated_reply
                accumulated_reply += delta
                if accumulated_reply:
                    self.signals.partial_reply_ready.emit(accumulated_reply)

            if self.instructions is None:
                result = self.service.stream_reply_with_metrics(  # type: ignore[attr-defined]
                    self.user_text,
                    on_delta=handle_delta,
                )
            else:
                result = self.service.stream_reply_with_metrics(  # type: ignore[attr-defined]
                    self.user_text,
                    instructions=self.instructions,
                    on_delta=handle_delta,
                )
            return result.reply, result.timing

        if hasattr(self.service, "generate_reply_with_metrics"):
            if self.instructions is None:
                result = self.service.generate_reply_with_metrics(self.user_text)
            else:
                result = self.service.generate_reply_with_metrics(
                    self.user_text,
                    instructions=self.instructions,
                )
            return result.reply, result.timing

        if self.instructions is None:
            reply = self.service.generate_reply(self.user_text)
        else:
            reply = self.service.generate_reply(
                self.user_text,
                instructions=self.instructions,
            )
        return reply, ChatTimingMetrics()
