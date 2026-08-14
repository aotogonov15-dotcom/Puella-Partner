"""OpenAI Responses API integration for chat replies."""

from __future__ import annotations

import os
from typing import Any


DEFAULT_MODEL = "gpt-5-mini"
DEFAULT_INSTRUCTIONS = (
    "あなたはIrodori Partnerのキャラクター「まどか」です。"
    "利用者に寄り添い、自然で簡潔な日本語で返答してください。"
)


class OpenAIChatServiceError(Exception):
    """A user-facing error raised when a reply cannot be generated."""


class OpenAIChatService:
    """Generate text replies through the OpenAI Responses API."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        model_name: str | None = None,
        instructions: str = DEFAULT_INSTRUCTIONS,
        api_key: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._client = client
        self._api_key = api_key
        self._timeout = timeout
        self.model_name = model_name or os.getenv("OPENAI_MODEL") or DEFAULT_MODEL
        self.instructions = instructions

    def generate_reply(self, user_text: str, instructions: str | None = None) -> str:
        """Send user text to OpenAI and return the generated reply."""
        if not user_text.strip():
            raise OpenAIChatServiceError("メッセージを入力してください。")

        client = self._client or self._create_client()
        selected_instructions = instructions if instructions is not None else self.instructions

        try:
            response = client.responses.create(
                model=self.model_name,
                instructions=selected_instructions,
                input=self._build_text_input(user_text),
            )
        except OpenAIChatServiceError:
            raise
        except Exception as exc:
            raise OpenAIChatServiceError(
                "OpenAIへの接続中に問題が発生しました。APIキーや通信状況を確認してください。"
            ) from exc

        reply = getattr(response, "output_text", None)
        if not isinstance(reply, str) or not reply.strip():
            raise OpenAIChatServiceError(
                "OpenAIから応答本文を取得できませんでした。時間をおいてもう一度お試しください。"
            )

        return reply.strip()

    def _create_client(self) -> Any:
        api_key = self._api_key or os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise OpenAIChatServiceError(
                "OpenAI APIキーが設定されていません。OPENAI_API_KEYを設定してから送信してください。"
            )

        from openai import OpenAI

        return OpenAI(api_key=api_key, timeout=self._timeout)

    def _build_text_input(self, user_text: str) -> str:
        return user_text

