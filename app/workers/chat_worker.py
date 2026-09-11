"""Background worker for chat reply generation."""

from __future__ import annotations

from time import perf_counter
from typing import Callable
from uuid import uuid4

from PySide6.QtCore import QObject, QRunnable, Signal, Slot

from app.models.chat_timing import ChatTimingMetrics, log_chat_timing
from app.services.openai_chat_service import OpenAIChatService, OpenAIChatServiceError


class ChatWorkerSignals(QObject):
    """Signals emitted by ChatWorker."""

    raw_delta_ready = Signal(str, str)
    partial_reply_ready = Signal(str, str)
    reply_ready = Signal(str, str, object)
    error_occurred = Signal(str, str, object)
    finished = Signal(str)


class ChatWorker(QRunnable):
    """Run chat reply generation outside the UI thread."""

    def __init__(
        self,
        service: OpenAIChatService,
        user_text: str,
        instructions: str | None = None,
        timer: Callable[[], float] = perf_counter,
        interaction_id: str | None = None,
    ) -> None:
        super().__init__()
        self.service = service
        self.user_text = user_text
        self.instructions = instructions
        self.interaction_id = interaction_id or uuid4().hex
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
            self.signals.error_occurred.emit(self.interaction_id, error_message, timing)
        elif reply is not None:
            self.signals.reply_ready.emit(self.interaction_id, reply, timing)
        self.signals.finished.emit(self.interaction_id)

    def _generate_reply(self) -> tuple[str, ChatTimingMetrics]:
        if hasattr(self.service, "stream_reply_with_metrics"):
            accumulated_reply = ""

            def handle_delta(delta: str) -> None:
                nonlocal accumulated_reply
                accumulated_reply += delta
                self.signals.raw_delta_ready.emit(self.interaction_id, delta)
                if accumulated_reply:
                    self.signals.partial_reply_ready.emit(
                        self.interaction_id, accumulated_reply
                    )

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
            self.signals.raw_delta_ready.emit(self.interaction_id, result.reply)
            return result.reply, result.timing

        if self.instructions is None:
            reply = self.service.generate_reply(self.user_text)
        else:
            reply = self.service.generate_reply(
                self.user_text,
                instructions=self.instructions,
            )
        self.signals.raw_delta_ready.emit(self.interaction_id, reply)
        return reply, ChatTimingMetrics()
