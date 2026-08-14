from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.openai_chat_service import (
    DEFAULT_MODEL,
    OpenAIChatService,
    OpenAIChatServiceError,
)


class FakeResponses:
    def __init__(self, output_text: str = "こんにちは", error: Exception | None = None) -> None:
        self.output_text = output_text
        self.error = error
        self.calls: list[dict[str, str]] = []

    def create(self, **kwargs: str) -> SimpleNamespace:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(output_text=self.output_text)


class FakeClient:
    def __init__(self, responses: FakeResponses) -> None:
        self.responses = responses


def test_openai_chat_service_passes_input_to_client() -> None:
    responses = FakeResponses()
    service = OpenAIChatService(client=FakeClient(responses), model_name="test-model")

    service.generate_reply("今日の調子は？")

    assert responses.calls[0]["input"] == "今日の調子は？"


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
