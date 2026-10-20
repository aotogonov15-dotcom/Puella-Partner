from __future__ import annotations

from app.models.chat_execution import ResponseCompleteness

from collections.abc import Iterator
from threading import Thread
from typing import Callable

import pytest
from PySide6.QtWidgets import QApplication

from app.models.chat_timing import ChatTimingMetrics
from app.services.openai_chat_service import (
    OpenAIChatResult,
    OpenAIChatServiceError,
)
from app.workers.chat_worker import (
    ChatProviderEntryGate,
    ChatWorker,
    ChatWorkerControl,
    ChatWorkerTerminalKind,
)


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
            completeness=ResponseCompleteness.COMPLETE,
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
        is_cancelled: object | None = None,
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
            completeness=ResponseCompleteness.COMPLETE,
        )


class ErrorChatService:
    def generate_reply_with_metrics(
        self,
        user_text: str,
        instructions: str | None = None,
    ) -> OpenAIChatResult:
        raise OpenAIChatServiceError(f"failed: {user_text}: {instructions}")


class HookedStreamingChatService:
    def __init__(self, hook: Callable[[], None], *, fail: bool = False) -> None:
        self.hook = hook
        self.fail = fail
        self.requests = 0

    def stream_reply_with_metrics(
        self,
        user_text: str,
        instructions: str | None = None,
        on_delta: Callable[[str], None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> OpenAIChatResult:
        self.requests += 1
        self.hook()
        if self.fail:
            raise OpenAIChatServiceError("transport closed")
        return OpenAIChatResult("late success", ChatTimingMetrics(), completeness=ResponseCompleteness.COMPLETE)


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
    assert worker.terminal_kind is ChatWorkerTerminalKind.SUCCESS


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
    assert worker.terminal_kind is ChatWorkerTerminalKind.SUCCESS


def test_stop_before_run_skips_service_and_emits_cancelled_then_finished_once(
    qapp: QApplication,
) -> None:
    service = MetricsChatService()
    worker = ChatWorker(service, "stop")  # type: ignore[arg-type]
    cancelled: list[str] = []
    errors: list[str] = []
    replies: list[str] = []
    finished: list[str] = []
    worker.signals.cancelled.connect(
        lambda interaction_id, _timing: cancelled.append(interaction_id)
    )
    worker.signals.error_occurred.connect(
        lambda _interaction_id, message, _timing: errors.append(message)
    )
    worker.signals.reply_ready.connect(
        lambda _interaction_id, reply, _timing: replies.append(reply)
    )
    worker.signals.finished.connect(finished.append)

    assert worker.request_stop()
    assert worker.request_stop()
    worker.run()
    worker.run()

    assert service.requests == []
    assert cancelled == [worker.interaction_id]
    assert errors == []
    assert replies == []
    assert finished == [worker.interaction_id]
    assert worker.terminal_kind is ChatWorkerTerminalKind.CANCELLED


def test_provider_start_revalidates_after_request_acceptance(
    qapp: QApplication,
) -> None:
    service = MetricsChatService()
    authorization_checks: list[bool] = []
    worker = ChatWorker(
        service,  # type: ignore[arg-type]
        "accepted before shutdown",
        provider_start_authorized=lambda: (
            authorization_checks.append(True) or False
        ),
    )
    cancelled: list[str] = []
    finished: list[str] = []
    worker.signals.cancelled.connect(
        lambda interaction_id, _timing: cancelled.append(interaction_id)
    )
    worker.signals.finished.connect(finished.append)

    worker.run()

    assert authorization_checks == [True]
    assert service.requests == []
    assert cancelled == [worker.interaction_id]
    assert finished == [worker.interaction_id]
    assert worker.terminal_kind is ChatWorkerTerminalKind.CANCELLED


def test_f3_e_reentrant_stop_during_authorization_prevents_provider_commit(
    qapp: QApplication,
) -> None:
    control = ChatWorkerControl()
    authorization_calls = 0

    def stop_then_authorize() -> bool:
        nonlocal authorization_calls
        authorization_calls += 1
        assert control.request_stop()
        return True

    assert not control.begin_provider_entry(stop_then_authorize)
    assert authorization_calls == 1
    assert control.is_stop_requested()
    assert control.terminal_kind is ChatWorkerTerminalKind.CANCELLED
    assert not control.provider_entry_committed
    assert not control.begin_provider_entry(lambda: True)


def test_f3_e_terminal_during_authorization_prevents_provider_commit(
    qapp: QApplication,
) -> None:
    control = ChatWorkerControl()

    def finish_then_authorize() -> bool:
        assert (
            control.claim_terminal(ChatWorkerTerminalKind.ERROR)
            is ChatWorkerTerminalKind.ERROR
        )
        return True

    assert not control.begin_provider_entry(finish_then_authorize)
    assert control.terminal_kind is ChatWorkerTerminalKind.ERROR
    assert not control.provider_entry_committed


def test_f3_g_gate_close_during_authorization_and_duplicate_entry_are_denied(
    qapp: QApplication,
) -> None:
    gate = ChatProviderEntryGate()
    denied = ChatWorkerControl(gate)

    assert not denied.begin_provider_entry(lambda: gate.close() or True)
    assert gate.closed
    assert not denied.provider_entry_committed

    committed = ChatWorkerControl()
    assert committed.begin_provider_entry(lambda: True)
    assert committed.provider_entry_committed
    assert not committed.begin_provider_entry(lambda: True)


def test_nested_provider_entry_preserves_outer_invocation_owner(
    qapp: QApplication,
) -> None:
    control = ChatWorkerControl()
    inner_results: list[bool] = []

    def authorize_outer() -> bool:
        inner_results.append(control.begin_provider_entry(lambda: True))
        return True

    outer_result = control.begin_provider_entry(authorize_outer)

    assert inner_results == [False]
    assert outer_result
    assert control.provider_entry_committed
    assert sum((outer_result, *inner_results)) == 1


def test_nested_runtime_entry_keeps_legacy_worker_provider_invocation(qapp: QApplication) -> None:
    service = StreamingChatService()
    control = ChatWorkerControl()
    nested = []

    def authorize():
        nested.append(control.begin_provider_entry(lambda: True))
        return True

    worker = ChatWorker(service, "synthetic input", control=control, provider_start_authorized=authorize)
    worker.run()
    worker.run()
    assert nested == [False]
    assert service.requests == ["synthetic input"]
    assert control.provider_entry_committed
    assert control.terminal_kind is ChatWorkerTerminalKind.SUCCESS


def test_f4_sequential_duplicate_provider_entry_reports_false(
    qapp: QApplication,
) -> None:
    control = ChatWorkerControl()

    assert control.begin_provider_entry(lambda: True)
    assert not control.begin_provider_entry(lambda: True)
    assert control.provider_entry_committed


def test_delta_callback_stop_blocks_partial_late_delta_and_success(
    qapp: QApplication,
) -> None:
    service = StreamingChatService()
    worker = ChatWorker(service, "stop on delta")  # type: ignore[arg-type]
    raw: list[str] = []
    partials: list[str] = []
    replies: list[str] = []
    errors: list[str] = []
    cancelled: list[str] = []
    finished: list[str] = []

    def stop_from_raw(_interaction_id: str, delta: str) -> None:
        raw.append(delta)
        worker.request_stop()

    worker.signals.raw_delta_ready.connect(stop_from_raw)
    worker.signals.partial_reply_ready.connect(
        lambda _interaction_id, partial: partials.append(partial)
    )
    worker.signals.reply_ready.connect(
        lambda _interaction_id, reply, _timing: replies.append(reply)
    )
    worker.signals.error_occurred.connect(
        lambda _interaction_id, message, _timing: errors.append(message)
    )
    worker.signals.cancelled.connect(
        lambda interaction_id, _timing: cancelled.append(interaction_id)
    )
    worker.signals.finished.connect(finished.append)

    worker.run()

    assert raw == ["こん"]
    assert partials == []
    assert replies == []
    assert errors == []
    assert cancelled == [worker.interaction_id]
    assert finished == [worker.interaction_id]
    assert worker.terminal_kind is ChatWorkerTerminalKind.CANCELLED


@pytest.mark.parametrize("fail", [False, True])
def test_stop_wins_over_late_service_success_or_close_error(
    qapp: QApplication,
    fail: bool,
) -> None:
    worker: ChatWorker
    service = HookedStreamingChatService(lambda: worker.request_stop(), fail=fail)
    worker = ChatWorker(service, "late")  # type: ignore[arg-type]
    replies: list[str] = []
    errors: list[str] = []
    cancelled: list[str] = []
    finished: list[str] = []
    worker.signals.reply_ready.connect(
        lambda _interaction_id, reply, _timing: replies.append(reply)
    )
    worker.signals.error_occurred.connect(
        lambda _interaction_id, message, _timing: errors.append(message)
    )
    worker.signals.cancelled.connect(
        lambda interaction_id, _timing: cancelled.append(interaction_id)
    )
    worker.signals.finished.connect(finished.append)

    worker.run()

    assert replies == []
    assert errors == []
    assert cancelled == [worker.interaction_id]
    assert finished == [worker.interaction_id]
    assert worker.terminal_kind is ChatWorkerTerminalKind.CANCELLED


def test_real_error_claimed_before_reentrant_stop_remains_error(
    qapp: QApplication,
) -> None:
    worker = ChatWorker(ErrorChatService(), "error")  # type: ignore[arg-type]
    errors: list[str] = []
    cancelled: list[str] = []
    finished: list[str] = []

    def stop_from_error(
        _interaction_id: str,
        message: str,
        _timing: ChatTimingMetrics,
    ) -> None:
        errors.append(message)
        worker.request_stop()

    worker.signals.error_occurred.connect(stop_from_error)
    worker.signals.cancelled.connect(
        lambda interaction_id, _timing: cancelled.append(interaction_id)
    )
    worker.signals.finished.connect(finished.append)

    worker.run()

    assert len(errors) == 1
    assert cancelled == []
    assert finished == [worker.interaction_id]
    assert worker.is_stop_requested()
    assert worker.terminal_kind is ChatWorkerTerminalKind.ERROR


def test_request_stop_is_thread_safe_monotonic_and_idempotent(
    qapp: QApplication,
) -> None:
    worker = ChatWorker(MetricsChatService(), "threaded stop")  # type: ignore[arg-type]
    results: list[bool] = []
    callers = [Thread(target=lambda: results.append(worker.request_stop())) for _ in range(16)]

    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join()

    assert results == [True] * 16
    assert worker.is_stop_requested()
    assert worker.terminal_kind is ChatWorkerTerminalKind.CANCELLED


def test_cancel_callback_can_run_new_worker_without_old_success_or_error(
    qapp: QApplication,
) -> None:
    old = ChatWorker(MetricsChatService(), "old")  # type: ignore[arg-type]
    new = ChatWorker(MetricsChatService(), "new")  # type: ignore[arg-type]
    events: list[tuple[str, str]] = []
    old.signals.reply_ready.connect(
        lambda _interaction_id, _reply, _timing: events.append(("old", "success"))
    )
    old.signals.error_occurred.connect(
        lambda _interaction_id, _message, _timing: events.append(("old", "error"))
    )
    old.signals.cancelled.connect(
        lambda _interaction_id, _timing: (events.append(("old", "cancelled")), new.run())
    )
    old.signals.finished.connect(
        lambda _interaction_id: events.append(("old", "finished"))
    )
    new.signals.reply_ready.connect(
        lambda _interaction_id, _reply, _timing: events.append(("new", "success"))
    )
    new.signals.finished.connect(
        lambda _interaction_id: events.append(("new", "finished"))
    )

    old.request_stop()
    old.run()

    assert events == [
        ("old", "cancelled"),
        ("new", "success"),
        ("new", "finished"),
        ("old", "finished"),
    ]
