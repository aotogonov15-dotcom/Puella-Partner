from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.openai_chat_service import (
    DEFAULT_MODEL,
    OPENAI_REASONING_EFFORT_ENV,
    OpenAIChatService,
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

    def create(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            output_text=self.output_text,
            usage=self.usage,
            model=self.model,
            _request_id=self.request_id,
        )

    def stream(self, **kwargs: Any) -> FakeStreamManager:
        self.stream_calls.append(kwargs)
        final_response = SimpleNamespace(
            output_text=self.output_text,
            usage=self.usage,
            model=self.model,
        )
        return FakeStreamManager(
            events=self.stream_events,
            final_response=final_response,
            request_id=self.request_id,
            stream_error=self.stream_error,
            enter_error=self.stream_enter_error,
        )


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

    def __enter__(self) -> FakeStream:
        if self.enter_error is not None:
            raise self.enter_error
        return FakeStream(
            events=self.events,
            final_response=self.final_response,
            request_id=self.request_id,
            stream_error=self.stream_error,
        )

    def __exit__(self, *args: object) -> None:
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

    def __iter__(self) -> Iterator[object]:
        yield from self.events
        if self.stream_error is not None:
            raise self.stream_error

    def get_final_response(self) -> object:
        return self.final_response


class FakeClient:
    def __init__(self, responses: FakeResponses) -> None:
        self.responses = responses


class SequenceTimer:
    def __init__(self, values: list[float]) -> None:
        self._values: Iterator[float] = iter(values)

    def __call__(self) -> float:
        return next(self._values)


@pytest.fixture(autouse=True)
def clear_experiment_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(OPENAI_REASONING_EFFORT_ENV, raising=False)


def test_openai_chat_service_passes_input_to_client() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses), model_name="test-model")

    service.generate_reply("今日の調子は？")

    assert responses.calls[0]["input"] == "今日の調子は？"


def test_openai_chat_service_adds_minimal_reasoning_by_default() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses), model_name="test-model")

    service.generate_reply("こんにちは")

    assert responses.calls[0]["reasoning"] == {"effort": "minimal"}
    assert "max_output_tokens" not in responses.calls[0]


def test_openai_chat_service_adds_minimal_reasoning_when_requested() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(
        client=FakeClient(responses),
        model_name="test-model",
        reasoning_effort="minimal",
    )

    service.generate_reply("こんにちは")

    assert responses.calls[0]["reasoning"] == {"effort": "minimal"}
    assert "max_output_tokens" not in responses.calls[0]


def test_openai_chat_service_uses_minimal_reasoning_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OPENAI_REASONING_EFFORT_ENV, "minimal")
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses), model_name="test-model")

    service.generate_reply("こんにちは")

    assert responses.calls[0]["reasoning"] == {"effort": "minimal"}


def test_openai_chat_service_allows_default_reasoning_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OPENAI_REASONING_EFFORT_ENV, "default")
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses), model_name="test-model")

    service.generate_reply("こんにちは")

    assert "reasoning" not in responses.calls[0]
    assert "max_output_tokens" not in responses.calls[0]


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

    service.generate_reply("SECRET_USER_MESSAGE")

    output = capsys.readouterr().out
    assert "[ChatTiming] reasoning_effort=default" in output
    assert "SECRET_USER_MESSAGE" not in output


def test_openai_chat_service_passes_instructions_to_client() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses), model_name="test-model")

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

    service.generate_reply("こんにちは")

    assert responses.calls[0]["model"] == "custom-model"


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

    service.generate_reply("こんにちは")

    assert responses.calls[0]["model"] == "env-model"


def test_openai_chat_service_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    service = OpenAIChatService()

    with pytest.raises(OpenAIChatServiceError) as exc_info:
        service.generate_reply("こんにちは")

    assert "OPENAI_API_KEY" in str(exc_info.value)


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
