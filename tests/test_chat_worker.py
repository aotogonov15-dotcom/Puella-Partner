from __future__ import annotations

from collections.abc import Iterator

import pytest
from PySide6.QtWidgets import QApplication

from app.models.chat_timing import ChatTimingMetrics
from app.services.openai_chat_service import OpenAIChatResult
from app.workers.chat_worker import ChatWorker


class SequenceTimer:
    def __init__(self, values: list[float]) -> None:
        self._values: Iterator[float] = iter(values)

    def __call__(self) -> float:
        return next(self._values)


class MetricsChatService:
    def __init__(self) -> None:
        self.requests: list[str] = []
        self.instructions: list[str | None] = []

    def generate_reply_with_metrics(
        self,
        user_text: str,
        instructions: str | None = None,
    ) -> OpenAIChatResult:
        self.requests.append(user_text)
        self.instructions.append(instructions)
        return OpenAIChatResult(
            reply="計測できました",
            timing=ChatTimingMetrics(
                api_elapsed_seconds=1.25,
                input_tokens=5,
                output_tokens=7,
                reasoning_tokens=2,
                total_tokens=14,
                request_id="req_worker",
            ),
        )


class StreamingChatService:
    def __init__(self) -> None:
        self.requests: list[str] = []
        self.instructions: list[str | None] = []

    def stream_reply_with_metrics(
        self,
        user_text: str,
        instructions: str | None = None,
        on_delta: object | None = None,
    ) -> OpenAIChatResult:
        self.requests.append(user_text)
        self.instructions.append(instructions)
        if callable(on_delta):
            on_delta("こん")
            on_delta("にちは")
            on_delta("。")
        return OpenAIChatResult(
            reply="こんにちは。",
            timing=ChatTimingMetrics(
                api_elapsed_seconds=1.5,
                api_first_delta_elapsed_seconds=0.25,
                request_id="req_stream_worker",
            ),
        )


def test_chat_worker_emits_reply_with_timing(qapp: QApplication) -> None:
    service = MetricsChatService()
    worker = ChatWorker(
        service,  # type: ignore[arg-type]
        "こんにちは",
        instructions="短く返答する",
        timer=SequenceTimer([10.0, 12.5]),
    )
    replies: list[tuple[str, ChatTimingMetrics]] = []
    raw_deltas: list[tuple[str, str]] = []
    finished: list[bool] = []

    worker.signals.raw_delta_ready.connect(
        lambda interaction_id, delta: raw_deltas.append((interaction_id, delta))
    )
    worker.signals.reply_ready.connect(
        lambda _interaction_id, reply, timing: replies.append((reply, timing))
    )
    worker.signals.finished.connect(lambda _interaction_id: finished.append(True))

    worker.run()

    assert service.requests == ["こんにちは"]
    assert service.instructions == ["短く返答する"]
    assert replies[0][0] == "計測できました"
    assert replies[0][1].api_elapsed_seconds == pytest.approx(1.25)
    assert replies[0][1].worker_elapsed_seconds == pytest.approx(2.5)
    assert replies[0][1].reasoning_tokens == 2
    assert replies[0][1].request_id == "req_worker"
    assert raw_deltas == [(worker.interaction_id, "計測できました")]
    assert finished == [True]


def test_chat_worker_accumulates_stream_deltas_for_partial_signal(
    qapp: QApplication,
) -> None:
    service = StreamingChatService()
    worker = ChatWorker(
        service,  # type: ignore[arg-type]
        "こんにちは",
        instructions="キャラクターとして返答する",
        timer=SequenceTimer([20.0, 23.0]),
    )
    raw_deltas: list[tuple[str, str]] = []
    partials: list[tuple[str, str]] = []
    replies: list[tuple[str, ChatTimingMetrics]] = []
    finished: list[bool] = []

    worker.signals.raw_delta_ready.connect(
        lambda interaction_id, delta: raw_deltas.append((interaction_id, delta))
    )
    worker.signals.partial_reply_ready.connect(
        lambda interaction_id, partial: partials.append((interaction_id, partial))
    )
    worker.signals.reply_ready.connect(
        lambda _interaction_id, reply, timing: replies.append((reply, timing))
    )
    worker.signals.finished.connect(lambda _interaction_id: finished.append(True))

    worker.run()

    assert service.requests == ["こんにちは"]
    assert service.instructions == ["キャラクターとして返答する"]
    assert raw_deltas == [
        (worker.interaction_id, "こん"),
        (worker.interaction_id, "にちは"),
        (worker.interaction_id, "。"),
    ]
    assert partials == [
        (worker.interaction_id, "こん"),
        (worker.interaction_id, "こんにちは"),
        (worker.interaction_id, "こんにちは。"),
    ]
    assert replies[0][0] == "こんにちは。"
    assert replies[0][1].api_first_delta_elapsed_seconds == pytest.approx(0.25)
    assert replies[0][1].worker_elapsed_seconds == pytest.approx(3.0)
    assert finished == [True]
