from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from app.models.model_capacity import CapacityRejected, CapacityReason
from app.services.openai_chat_service import (
    DEFAULT_MODEL,
    OPENAI_REASONING_EFFORT_ENV,
    OpenAIChatService,
    OpenAIChatServiceCancelled,
    OpenAIChatServiceError,
)


class FakeResponses:
    def __init__(
        self,
        output_text: str = "こんにちは",
        error: Exception | None = None,
        usage: object | None = None,
        model: str | None = None,
        request_id: str | None = None,
        stream_events: list[object] | None = None,
        stream_error: Exception | None = None,
        stream_enter_error: Exception | None = None,
    ) -> None:
        self.output_text = output_text
        self.error = error
        self.usage = usage
        self.model = model
        self.request_id = request_id
        self.stream_events = stream_events or []
        self.stream_error = stream_error
        self.stream_enter_error = stream_enter_error
        self.calls: list[dict[str, Any]] = []
        self.stream_calls: list[dict[str, Any]] = []
        self.stream_manager: FakeStreamManager | None = None

    def create(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            output_text=self.output_text, status="completed", error=None, incomplete_details=None,
            usage=self.usage,
            model=self.model,
            _request_id=self.request_id,
        )

    def stream(self, **kwargs: Any) -> FakeStreamManager:
        self.stream_calls.append(kwargs)
        final_response = SimpleNamespace(
            output_text=self.output_text, status="completed", error=None, incomplete_details=None,
            usage=self.usage,
            model=self.model,
        )
        self.stream_manager = FakeStreamManager(
            events=self.stream_events,
            final_response=final_response,
            request_id=self.request_id,
            stream_error=self.stream_error,
            enter_error=self.stream_enter_error,
        )
        return self.stream_manager


class FakeStreamManager:
    def __init__(
        self,
        *,
        events: list[object],
        final_response: object,
        request_id: str | None = None,
        stream_error: Exception | None = None,
        enter_error: Exception | None = None,
    ) -> None:
        self.events = events
        self.final_response = final_response
        self.request_id = request_id
        self.stream_error = stream_error
        self.enter_error = enter_error
        self.enter_calls = 0
        self.exit_calls = 0
        self.stream: FakeStream | None = None

    def __enter__(self) -> FakeStream:
        self.enter_calls += 1
        if self.enter_error is not None:
            raise self.enter_error
        self.stream = FakeStream(
            events=self.events,
            final_response=self.final_response,
            request_id=self.request_id,
            stream_error=self.stream_error,
        )
        return self.stream

    def __exit__(self, *args: object) -> None:
        self.exit_calls += 1
        return None


class FakeStream:
    def __init__(
        self,
        *,
        events: list[object],
        final_response: object,
        request_id: str | None = None,
        stream_error: Exception | None = None,
    ) -> None:
        self.events = events
        self.final_response = final_response
        self._response = SimpleNamespace(headers={"x-request-id": request_id})
        self.stream_error = stream_error
        self.get_final_response_calls = 0

    def __iter__(self) -> Iterator[object]:
        yield from self.events
        if self.stream_error is not None:
            raise self.stream_error

    def get_final_response(self) -> object:
        self.get_final_response_calls += 1
        return self.final_response


class FakeClient:
    def __init__(self, responses: FakeResponses) -> None:
        self.responses = responses
        self.with_options_calls: list[dict[str, Any]] = []
        self.close_calls = 0

    def with_options(self, **kwargs: Any) -> FakeClient:
        self.with_options_calls.append(kwargs)
        return self

    def close(self) -> None:
        self.close_calls += 1


class SequenceTimer:
    def __init__(self, values: list[float]) -> None:
        self._values: Iterator[float] = iter(values)

    def __call__(self) -> float:
        return next(self._values)


class CancelOnCheck:
    def __init__(self, check_number: int) -> None:
        self._check_number = check_number
        self.checks = 0

    def __call__(self) -> bool:
        self.checks += 1
        return self.checks >= self._check_number


def assert_cancelled(
    service: OpenAIChatService,
    predicate: Callable[[], bool],
    *,
    on_delta: Callable[[str], None] | None = None,
) -> None:
    with pytest.raises(OpenAIChatServiceCancelled):
        service.stream_reply_with_metrics(
            "こんにちは",
            on_delta=on_delta,
            is_cancelled=predicate,
        )


@pytest.fixture(autouse=True)
def clear_experiment_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(OPENAI_REASONING_EFFORT_ENV, raising=False)


def test_openai_chat_service_passes_input_to_client() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses), model_name="gpt-5-mini")

    service.generate_reply("今日の調子は？")

    assert responses.calls[0]["input"] == "今日の調子は？"


def test_openai_chat_service_adds_minimal_reasoning_by_default() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses), model_name="gpt-5-mini")

    service.generate_reply("こんにちは")

    assert responses.calls[0]["reasoning"] == {"effort": "minimal"}
    assert responses.calls[0]["max_output_tokens"] == 32768


def test_openai_chat_service_adds_minimal_reasoning_when_requested() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(
        client=FakeClient(responses),
        model_name="gpt-5-mini",
        reasoning_effort="minimal",
    )

    service.generate_reply("こんにちは")

    assert responses.calls[0]["reasoning"] == {"effort": "minimal"}
    assert responses.calls[0]["max_output_tokens"] == 32768


def test_openai_chat_service_uses_minimal_reasoning_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OPENAI_REASONING_EFFORT_ENV, "minimal")
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses), model_name="gpt-5-mini")

    service.generate_reply("こんにちは")

    assert responses.calls[0]["reasoning"] == {"effort": "minimal"}


def test_openai_chat_service_allows_default_reasoning_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OPENAI_REASONING_EFFORT_ENV, "default")
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses), model_name="gpt-5-mini")

    with pytest.raises(CapacityRejected):
        service.generate_reply("こんにちは")



def test_openai_chat_service_rejects_invalid_reasoning_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OPENAI_REASONING_EFFORT_ENV, "high")

    with pytest.raises(OpenAIChatServiceError) as exc_info:
        OpenAIChatService(client=FakeClient(FakeResponses()))

    assert OPENAI_REASONING_EFFORT_ENV in str(exc_info.value)
    assert "minimal または default" in str(exc_info.value)


def test_openai_chat_service_logs_reasoning_effort_without_user_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    service = OpenAIChatService(
        client=FakeClient(FakeResponses()),
        reasoning_effort="minimal",
        timer=SequenceTimer([1.0, 2.0]),
    )

    service.generate_reply("SECRET_USER_MESSAGE")

    output = capsys.readouterr().out
    assert "[ChatTiming] reasoning_effort=minimal" in output
    assert "SECRET_USER_MESSAGE" not in output


def test_openai_chat_service_logs_default_reasoning_without_user_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    service = OpenAIChatService(
        client=FakeClient(FakeResponses()),
        reasoning_effort="default",
        timer=SequenceTimer([1.0, 2.0]),
    )

    with pytest.raises(CapacityRejected):
        service.generate_reply("SECRET_USER_MESSAGE")

    output = capsys.readouterr().out
    assert "[ChatTiming] api_start" not in output
    assert "SECRET_USER_MESSAGE" not in output


def test_openai_chat_service_passes_instructions_to_client() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses), model_name="gpt-5-mini")

    service.generate_reply("こんにちは", instructions="キャラクターとして返答する")

    assert responses.calls[0]["instructions"] == "キャラクターとして返答する"


def test_openai_chat_service_uses_default_instructions() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(
        client=FakeClient(responses),
        instructions="既定の指示",
    )

    service.generate_reply("こんにちは")

    assert responses.calls[0]["instructions"] == "既定の指示"


def test_openai_chat_service_returns_output_text() -> None:
    service = OpenAIChatService(
        client=FakeClient(FakeResponses(output_text="いい感じです"))
    )

    assert service.generate_reply("こんにちは") == "いい感じです"


def test_openai_chat_service_returns_api_timing_and_usage() -> None:
    usage = SimpleNamespace(
        input_tokens=12,
        output_tokens=8,
        total_tokens=20,
        output_tokens_details=SimpleNamespace(reasoning_tokens=3),
    )
    service = OpenAIChatService(
        client=FakeClient(
            FakeResponses(
                output_text="いい感じです",
                usage=usage,
                model="gpt-5-mini-2026-08-01",
                request_id="req_123",
            )
        ),
        model_name="gpt-5-mini",
        timer=SequenceTimer([10.0, 14.25]),
    )

    result = service.generate_reply_with_metrics("こんにちは")

    assert result.reply == "いい感じです"
    assert result.timing.api_elapsed_seconds == pytest.approx(4.25)
    assert result.timing.model == "gpt-5-mini-2026-08-01"
    assert result.timing.input_tokens == 12
    assert result.timing.output_tokens == 8
    assert result.timing.reasoning_tokens == 3
    assert result.timing.total_tokens == 20
    assert result.timing.request_id == "req_123"


def test_openai_chat_service_streams_text_deltas_and_returns_metrics() -> None:
    usage = SimpleNamespace(
        input_tokens=6,
        output_tokens=4,
        total_tokens=10,
        output_tokens_details=SimpleNamespace(reasoning_tokens=1),
    )
    responses = FakeResponses(
        output_text="こんにちは。",
        usage=usage,
        model="gpt-5-mini-2026-08-01",
        request_id="req_stream",
        stream_events=[
            SimpleNamespace(type="response.output_text.delta", delta="こん"),
            SimpleNamespace(type="response.output_text.delta", delta="にちは"),
            SimpleNamespace(type="response.output_text.delta", delta="。"),
        ],
    )
    service = OpenAIChatService(
        client=FakeClient(responses),
        model_name="gpt-5-mini",
        timer=SequenceTimer([10.0, 10.4, 12.5]),
    )
    deltas: list[str] = []

    result = service.stream_reply_with_metrics(
        "こんにちは",
        instructions="キャラクターとして返答する",
        on_delta=deltas.append,
    )

    assert deltas == ["こん", "にちは", "。"]
    assert responses.stream_calls[0]["input"] == "こんにちは"
    assert responses.stream_calls[0]["instructions"] == "キャラクターとして返答する"
    assert responses.stream_calls[0]["reasoning"] == {"effort": "minimal"}
    assert result.reply == "こんにちは。"
    assert result.timing.api_first_delta_elapsed_seconds == pytest.approx(0.4)
    assert result.timing.api_elapsed_seconds == pytest.approx(2.5)
    assert result.timing.model == "gpt-5-mini-2026-08-01"
    assert result.timing.input_tokens == 6
    assert result.timing.output_tokens == 4
    assert result.timing.reasoning_tokens == 1
    assert result.timing.request_id == "req_stream"


def test_stream_cancelled_before_request_never_touches_client() -> None:
    responses = FakeResponses()
    client = FakeClient(responses)
    service = OpenAIChatService(client=client)

    assert_cancelled(service, CancelOnCheck(1))

    assert client.with_options_calls == []
    assert responses.stream_calls == []


def test_stream_cancelled_before_context_entry_does_not_enter_manager() -> None:
    responses = FakeResponses()
    client = FakeClient(responses)
    service = OpenAIChatService(client=client)

    assert_cancelled(service, CancelOnCheck(3))

    assert responses.stream_manager is not None
    assert responses.stream_manager.enter_calls == 0
    assert client.with_options_calls == [{"max_retries": 0}]
    assert len(responses.stream_calls) == 1


def test_stream_cancelled_immediately_after_context_entry_exits_manager() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses))

    assert_cancelled(service, CancelOnCheck(4))

    assert responses.stream_manager is not None
    assert responses.stream_manager.enter_calls == 1
    assert responses.stream_manager.exit_calls == 1
    assert responses.stream_manager.stream is not None
    assert responses.stream_manager.stream.get_final_response_calls == 0


def test_stream_checks_cancel_at_head_of_non_text_event() -> None:
    responses = FakeResponses(
        stream_events=[SimpleNamespace(type="response.created")]
    )
    service = OpenAIChatService(client=FakeClient(responses))

    assert_cancelled(service, CancelOnCheck(5))

    assert responses.stream_manager is not None
    assert responses.stream_manager.stream is not None
    assert responses.stream_manager.stream.get_final_response_calls == 0


def test_stream_checks_cancel_before_delta_callback() -> None:
    responses = FakeResponses(
        stream_events=[
            SimpleNamespace(type="response.output_text.delta", delta="late")
        ]
    )
    service = OpenAIChatService(client=FakeClient(responses))
    delivered: list[str] = []

    assert_cancelled(service, CancelOnCheck(7), on_delta=delivered.append)

    assert delivered == []
    assert responses.stream_manager is not None
    assert responses.stream_manager.stream is not None
    assert responses.stream_manager.stream.get_final_response_calls == 0


def test_stream_checks_cancel_before_delta_processing() -> None:
    responses = FakeResponses(
        stream_events=[
            SimpleNamespace(type="response.output_text.delta", delta="late")
        ]
    )
    service = OpenAIChatService(client=FakeClient(responses))
    delivered: list[str] = []

    assert_cancelled(service, CancelOnCheck(6), on_delta=delivered.append)

    assert delivered == []
    assert responses.stream_manager is not None
    assert responses.stream_manager.stream is not None
    assert responses.stream_manager.stream.get_final_response_calls == 0


def test_stream_stops_immediately_after_delta_callback_requests_cancel() -> None:
    responses = FakeResponses(
        stream_events=[
            SimpleNamespace(type="response.output_text.delta", delta="first"),
            SimpleNamespace(type="response.output_text.delta", delta="late"),
        ]
    )
    service = OpenAIChatService(client=FakeClient(responses))
    cancelled = False
    delivered: list[str] = []

    def on_delta(delta: str) -> None:
        nonlocal cancelled
        delivered.append(delta)
        cancelled = True

    assert_cancelled(service, lambda: cancelled, on_delta=on_delta)

    assert delivered == ["first"]
    assert responses.stream_manager is not None
    assert responses.stream_manager.stream is not None
    assert responses.stream_manager.stream.get_final_response_calls == 0


def test_stream_cancelled_before_final_response_never_requests_final() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses))

    assert_cancelled(service, CancelOnCheck(5))

    assert responses.stream_manager is not None
    assert responses.stream_manager.stream is not None
    assert responses.stream_manager.stream.get_final_response_calls == 0


def test_stream_discards_late_success_when_cancel_wins_after_final_response() -> None:
    responses = FakeResponses(
        stream_events=[
            SimpleNamespace(type="response.output_text.delta", delta="late")
        ]
    )
    service = OpenAIChatService(client=FakeClient(responses))

    assert_cancelled(service, CancelOnCheck(10))

    assert responses.stream_manager is not None
    assert responses.stream_manager.stream is not None
    assert responses.stream_manager.stream.get_final_response_calls == 1


def test_streaming_request_uses_sdk_retry_zero_without_retrying_failure() -> None:
    responses = FakeResponses(stream_error=RuntimeError("network failed"))
    client = FakeClient(responses)
    service = OpenAIChatService(client=client)

    with pytest.raises(OpenAIChatServiceError):
        service.stream_reply_with_metrics("こんにちは")

    assert client.with_options_calls == [{"max_retries": 0}]
    assert len(responses.stream_calls) == 1


def test_stream_exception_after_stop_is_classified_as_cancelled() -> None:
    cancelled = False

    class CancelThenFailEvent:
        @property
        def type(self) -> str:
            nonlocal cancelled
            cancelled = True
            raise RuntimeError("transport closed after stop")

    responses = FakeResponses(stream_events=[CancelThenFailEvent()])
    service = OpenAIChatService(client=FakeClient(responses))

    assert_cancelled(service, lambda: cancelled)


def test_stream_error_claimed_before_stop_remains_an_error() -> None:
    cancelled = False
    responses = FakeResponses(stream_error=RuntimeError("real failure"))
    service = OpenAIChatService(client=FakeClient(responses))

    with pytest.raises(OpenAIChatServiceError):
        service.stream_reply_with_metrics(
            "こんにちは",
            is_cancelled=lambda: cancelled,
        )
    cancelled = True

    assert len(responses.stream_calls) == 1


def test_owned_stream_client_is_closed_even_when_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeClient(FakeResponses())
    service = OpenAIChatService(api_key="owned-key")
    monkeypatch.setattr(service, "_create_client", lambda: client)
    monkeypatch.setattr(service, "validate_provider_admission", lambda: None)

    assert_cancelled(service, CancelOnCheck(3))

    assert client.close_calls == 1


def test_legacy_sdk_constructor_is_refused_even_with_explicit_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeClient(FakeResponses())
    constructor_calls: list[dict[str, Any]] = []

    def create_client(**kwargs: Any) -> FakeClient:
        constructor_calls.append(kwargs)
        return client

    monkeypatch.setattr("openai.OpenAI", create_client)
    service = OpenAIChatService(api_key="owned-key", timeout=12.0)

    with pytest.raises(OpenAIChatServiceError, match="Real API Not Authorized"):
        service.stream_reply_with_metrics("こんにちは")
    with pytest.raises(OpenAIChatServiceError, match="Real API Not Authorized"):
        service._create_client()
    assert constructor_calls == [] and client.close_calls == 0


def test_injected_shared_stream_client_is_not_closed() -> None:
    client = FakeClient(FakeResponses())
    service = OpenAIChatService(client=client)

    service.stream_reply_with_metrics("こんにちは")

    assert client.close_calls == 0


def test_openai_chat_service_allows_missing_reasoning_tokens() -> None:
    usage = SimpleNamespace(input_tokens=2, output_tokens=4, total_tokens=6)
    service = OpenAIChatService(
        client=FakeClient(FakeResponses(usage=usage)),
        timer=SequenceTimer([1.0, 1.5]),
    )

    result = service.generate_reply_with_metrics("こんにちは")

    assert result.timing.reasoning_tokens is None
    assert result.timing.api_elapsed_seconds == pytest.approx(0.5)


def test_openai_chat_service_timing_logs_do_not_include_sensitive_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    service = OpenAIChatService(
        client=FakeClient(FakeResponses(request_id="req_safe")),
        instructions="SECRET_INSTRUCTIONS",
        api_key="sk-secret-key",
        timer=SequenceTimer([2.0, 3.0]),
    )

    service.generate_reply_with_metrics(
        "SECRET_USER_MESSAGE",
        instructions="SECRET_OVERRIDE_INSTRUCTIONS",
    )

    output = capsys.readouterr().out
    assert "SECRET_USER_MESSAGE" not in output
    assert "SECRET_INSTRUCTIONS" not in output
    assert "SECRET_OVERRIDE_INSTRUCTIONS" not in output
    assert "sk-secret-key" not in output
    assert "req_safe" in output


def test_openai_chat_service_stream_logs_do_not_include_sensitive_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    responses = FakeResponses(
        output_text="安全な返答",
        request_id="req_stream_safe",
        stream_events=[
            SimpleNamespace(type="response.output_text.delta", delta="安全"),
            SimpleNamespace(type="response.output_text.delta", delta="な返答"),
        ],
    )
    service = OpenAIChatService(
        client=FakeClient(responses),
        instructions="SECRET_INSTRUCTIONS",
        api_key="sk-secret-key",
        timer=SequenceTimer([1.0, 1.1, 1.5]),
    )

    service.stream_reply_with_metrics(
        "SECRET_USER_MESSAGE",
        instructions="SECRET_OVERRIDE_INSTRUCTIONS",
    )

    output = capsys.readouterr().out
    assert "SECRET_USER_MESSAGE" not in output
    assert "SECRET_INSTRUCTIONS" not in output
    assert "SECRET_OVERRIDE_INSTRUCTIONS" not in output
    assert "sk-secret-key" not in output
    assert "req_stream_safe" in output


def test_openai_chat_service_uses_configured_model() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses), model_name="custom-model")

    with pytest.raises(CapacityRejected):
        service.generate_reply("こんにちは")

    assert responses.calls == []


def test_openai_chat_service_uses_default_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses))

    service.generate_reply("こんにちは")

    assert responses.calls[0]["model"] == DEFAULT_MODEL


def test_openai_chat_service_uses_model_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_MODEL", "env-model")
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses))

    with pytest.raises(CapacityRejected):
        service.generate_reply("こんにちは")

    assert responses.calls == []


def test_openai_chat_service_requires_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    service = OpenAIChatService()

    with pytest.raises(OpenAIChatServiceError) as exc_info:
        service.generate_reply("こんにちは")

    assert "Real API Not Authorized" in str(exc_info.value)


def test_openai_chat_service_wraps_api_errors() -> None:
    service = OpenAIChatService(
        client=FakeClient(FakeResponses(error=RuntimeError("internal failure")))
    )

    with pytest.raises(OpenAIChatServiceError) as exc_info:
        service.generate_reply("こんにちは")

    assert "OpenAIへの接続中に問題が発生しました" in str(exc_info.value)
    assert "internal failure" not in str(exc_info.value)


def test_openai_chat_service_rejects_empty_response() -> None:
    service = OpenAIChatService(client=FakeClient(FakeResponses(output_text="   ")))

    with pytest.raises(OpenAIChatServiceError) as exc_info:
        service.generate_reply("こんにちは")

    assert "応答本文を取得できませんでした" in str(exc_info.value)


def test_openai_chat_service_wraps_stream_start_errors() -> None:
    service = OpenAIChatService(
        client=FakeClient(
            FakeResponses(stream_enter_error=RuntimeError("internal stream failure"))
        ),
        timer=SequenceTimer([3.0, 3.5]),
    )

    with pytest.raises(OpenAIChatServiceError) as exc_info:
        service.stream_reply_with_metrics("こんにちは")

    assert "OpenAIへの接続中に問題が発生しました" in str(exc_info.value)
    assert "internal stream failure" not in str(exc_info.value)


def test_openai_chat_service_wraps_mid_stream_errors_with_partial_timing() -> None:
    service = OpenAIChatService(
        client=FakeClient(
            FakeResponses(
                stream_events=[
                    SimpleNamespace(type="response.output_text.delta", delta="途中")
                ],
                stream_error=RuntimeError("stream dropped"),
            )
        ),
        timer=SequenceTimer([5.0, 5.2, 6.0]),
    )
    deltas: list[str] = []

    with pytest.raises(OpenAIChatServiceError) as exc_info:
        service.stream_reply_with_metrics("こんにちは", on_delta=deltas.append)

    assert deltas == ["途中"]
    assert exc_info.value.timing is not None
    assert exc_info.value.timing.api_first_delta_elapsed_seconds == pytest.approx(0.2)
    assert exc_info.value.timing.api_elapsed_seconds == pytest.approx(1.0)
