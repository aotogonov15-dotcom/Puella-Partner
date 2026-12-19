"""OpenAI Responses API integration for chat replies."""

from __future__ import annotations

from dataclasses import dataclass
import os
from time import perf_counter
from typing import Any, Callable

from app.models.chat_timing import ChatTimingMetrics, log_chat_timing
from app.models.chat_context import ChatContextSnapshot
from app.models.chat_context_v2 import ChatContextSnapshotV2
from app.models.chat_execution import ResponseCompleteness
from app.models.model_capacity import CAPACITY, CAPACITY_CLOCK, CapacityRejected, CapacityReason, admit_content


DEFAULT_MODEL = "gpt-5-mini"
DEFAULT_INSTRUCTIONS = (
    "あなたはPuella Partnerのキャラクター「あかり」です。"
    "利用者に寄り添い、自然で簡潔な日本語で返答してください。"
)
OPENAI_REASONING_EFFORT_ENV = "OPENAI_REASONING_EFFORT"
SUPPORTED_REASONING_EFFORTS = {"minimal"}
REAL_API_NOT_AUTHORIZED = "Real API Not Authorized：通常チャットの実LLM利用は未認可です。入力は保持しています。"


def _never_cancelled() -> bool:
    return False


class OpenAIChatServiceError(Exception):
    """A user-facing error raised when a reply cannot be generated."""

    def __init__(
        self,
        message: str,
        *,
        timing: ChatTimingMetrics | None = None,
        capacity_reason: CapacityReason | None = None,
    ) -> None:
        super().__init__(message)
        self.timing = timing
        self.capacity_reason = capacity_reason


class OpenAIChatServiceCancelled(Exception):
    """Raised when a streaming reply cooperatively observes cancellation."""

    def __init__(self, *, timing: ChatTimingMetrics | None = None) -> None:
        super().__init__("OpenAI streaming request was cancelled")
        self.timing = timing


@dataclass(frozen=True)
class OpenAIChatResult:
    """Generated reply and related timing metrics."""

    reply: str
    timing: ChatTimingMetrics
    completeness: ResponseCompleteness = ResponseCompleteness.UNVERIFIED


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
        timer: Callable[[], float] = perf_counter,
        reasoning_effort: str | None = None,
        store: bool | None = None,
        max_output_tokens: int | None = None,
        before_send: Callable[[], None] | None = None,
        capacity_clock=CAPACITY_CLOCK,
    ) -> None:
        self._client = client
        # Keep the legacy argument compatible without retaining a credential.
        # It cannot authorize client construction.
        self._timeout = timeout
        self._timer = timer
        self.model_name = model_name or os.getenv("OPENAI_MODEL") or DEFAULT_MODEL
        self.instructions = instructions
        self.reasoning_effort = self._resolve_reasoning_effort(reasoning_effort)
        self._accepts_new_requests = True
        if store is not None and type(store) is not bool:
            raise ValueError("store must be boolean")
        if max_output_tokens is not None and (type(max_output_tokens) is not int or max_output_tokens <= 0):
            raise ValueError("max_output_tokens must be positive")
        self._response_controls = {}
        if store is not None:
            self._response_controls["store"] = store
        if max_output_tokens is not None:
            self._response_controls["max_output_tokens"] = max_output_tokens
        self._before_send = before_send
        self.capacity_clock = capacity_clock

    def validate_capacity(self, captured=CAPACITY):
        self.capacity_clock.validate(captured, model=self.model_name)
        if (self.reasoning_effort != captured.reasoning_effort
                or self._response_controls.get("max_output_tokens", captured.output_reservation) != captured.output_reservation):
            raise CapacityRejected(CapacityReason.REVISION)

    def admit_content(self, instructions, user):
        self.validate_provider_admission()
        self.validate_capacity()
        return admit_content(instructions, user, model=self.model_name, clock=self.capacity_clock)

    def validate_provider_admission(self):
        # Injected clients are the explicit offline test boundary. Production
        # real execution must use the separately sealed transport, never a key
        # argument, environment value, or this legacy SDK constructor.
        if self._client is None:
            raise OpenAIChatServiceError(REAL_API_NOT_AUTHORIZED)

    def validate_product_configuration(self):
        # Arbitrary client injection remains a library test boundary. A normal
        # GUI may use only the fixed offline client through this base service;
        # an already-created SDK client must not bypass the sealed transport.
        from app.services.offline_responses import FakeClient
        if self._client is not None and type(self._client) is not FakeClient:
            raise OpenAIChatServiceError(REAL_API_NOT_AUTHORIZED)

    @classmethod
    def offline_fake(cls, *, first_tts_trial=False):
        """Explicit fixed Fake on the same Responses parser/worker/UI path."""
        from app.services.offline_responses import FakeClient
        service = cls(client=FakeClient(record_requests=False, first_tts_trial=first_tts_trial), model_name=CAPACITY.model,
                      reasoning_effort="minimal", store=False,
                      max_output_tokens=CAPACITY.output_reservation)
        service.provider_label = "Fake / Offline"
        if first_tts_trial:service._before_send=service.close_admission
        return service

    @property
    def accepts_new_requests(self) -> bool:
        return self._accepts_new_requests

    def close_admission(self) -> None:
        """Permanently reject requests not admitted before app shutdown."""

        self._accepts_new_requests = False

    def observe_client_cleanup(self) -> tuple[int, int]:
        """Body-free pending owned-client duties and their monotonic generation."""
        return 0, 0

    def _raise_if_admission_closed(self) -> None:
        if not self._accepts_new_requests:
            raise OpenAIChatServiceCancelled()

    def generate_reply(self, user_text: str, instructions: str | None = None) -> str:
        """Send user text to OpenAI and return the generated reply."""
        result = self.generate_reply_with_metrics(user_text, instructions=instructions)
        if result.completeness is not ResponseCompleteness.COMPLETE:
            raise OpenAIChatServiceError("OpenAIから完成した応答本文を取得できませんでした。", timing=result.timing)
        return result.reply

    def generate_reply_with_metrics(
        self,
        user_text: str,
        instructions: str | None = None,
    ) -> OpenAIChatResult:
        """Send user text to OpenAI and return the generated reply with metrics."""
        self._raise_if_admission_closed()
        if not user_text.strip():
            raise OpenAIChatServiceError("メッセージを入力してください。")
        self.admit_content(instructions if instructions is not None else self.instructions, user_text)

        client, owns_client = self._acquire_client()
        selected_instructions = instructions if instructions is not None else self.instructions

        log_chat_timing("reasoning_effort", value=self.reasoning_effort or "default")
        log_chat_timing("api_start")
        api_started_at = self._timer()
        try:
            if self._before_send is not None:
                client = client.with_options(max_retries=0)
                self._before_send()
            response = client.responses.create(
                **self._build_response_create_kwargs(user_text, selected_instructions)
            )
        except (OpenAIChatServiceError, CapacityRejected):
            raise
        except Exception as exc:
            timing = ChatTimingMetrics(
                api_elapsed_seconds=self._timer() - api_started_at,
                model=self.model_name,
            )
            log_chat_timing("api_error", elapsed=timing.api_elapsed_seconds)
            raise OpenAIChatServiceError(
                "OpenAIへの接続中に問題が発生しました。APIキーや通信状況を確認してください。",
                timing=timing,
                capacity_reason=CapacityReason.PROVIDER if getattr(exc, "code", None) == "context_length_exceeded" else None,
            ) from exc
        finally:
            if owns_client:
                self._close_client(client)

        timing = self._build_timing_metrics(
            response,
            api_elapsed_seconds=self._timer() - api_started_at,
        )
        log_chat_timing("api_complete", elapsed=timing.api_elapsed_seconds)
        self._log_response_metrics(timing)

        reply = self._read_value(response, "output_text")
        return OpenAIChatResult(reply if type(reply) is str else "", timing,
                                self._response_completeness(response, reply))

    def stream_reply_with_metrics(
        self,
        user_text: str,
        instructions: str | None = None,
        on_delta: Callable[[str], None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> OpenAIChatResult:
        """Stream a reply through the Responses API and report text deltas."""
        return self._stream_with_metrics(user_text, instructions, on_delta, is_cancelled)

    def stream_snapshot_with_metrics(
        self,
        snapshot: ChatContextSnapshot,
        *,
        on_delta: Callable[[str], None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> OpenAIChatResult:
        """Execute only the captured context; never rebuild or fall back."""
        if type(snapshot) not in (ChatContextSnapshot, ChatContextSnapshotV2):
            raise TypeError("an immutable ChatContextSnapshot is required")
        return self._stream_with_metrics(
            snapshot.current_user_text, snapshot.instructions, on_delta, is_cancelled,
            snapshot=snapshot,
        )

    def _stream_with_metrics(
        self, user_text, instructions, on_delta, is_cancelled,
        *, snapshot: ChatContextSnapshot | None = None,
    ) -> OpenAIChatResult:
        self._raise_if_admission_closed()
        if not user_text.strip():
            raise OpenAIChatServiceError("メッセージを入力してください。")
        self.admit_content(instructions if instructions is not None else self.instructions, user_text)

        cancellation_requested = is_cancelled or _never_cancelled
        self._raise_if_cancelled(cancellation_requested)
        client, owns_client = self._acquire_client()
        selected_instructions = instructions if instructions is not None else self.instructions

        log_chat_timing("reasoning_effort", value=self.reasoning_effort or "default")
        log_chat_timing("api_start")
        api_started_at = self._timer()
        first_delta_elapsed: float | None = None
        request_id: str | None = None

        try:
            self._raise_if_cancelled(cancellation_requested)
            streaming_client = client.with_options(max_retries=0)
            if self._before_send is not None:
                self._before_send()
            stream_manager = streaming_client.responses.stream(
                **(self._build_snapshot_create_kwargs(snapshot) if snapshot is not None
                   else self._build_response_create_kwargs(user_text, selected_instructions))
            )
            self._raise_if_cancelled(cancellation_requested)
            with stream_manager as stream:
                self._raise_if_cancelled(cancellation_requested)
                request_id = self._read_stream_request_id(stream)
                for event in stream:
                    self._raise_if_cancelled(cancellation_requested)
                    if self._read_string(event, "type") != "response.output_text.delta":
                        continue

                    delta = self._read_string(event, "delta")
                    if not delta:
                        continue
                    self._raise_if_cancelled(cancellation_requested)

                    if first_delta_elapsed is None:
                        first_delta_elapsed = self._timer() - api_started_at
                        log_chat_timing("first_delta", elapsed=first_delta_elapsed)

                    self._raise_if_cancelled(cancellation_requested)
                    if on_delta is not None:
                        on_delta(delta)
                    self._raise_if_cancelled(cancellation_requested)

                self._raise_if_cancelled(cancellation_requested)
                response = stream.get_final_response()
                self._raise_if_cancelled(cancellation_requested)
        except OpenAIChatServiceCancelled as exc:
            if exc.timing is None:
                exc.timing = ChatTimingMetrics(
                    api_elapsed_seconds=self._timer() - api_started_at,
                    api_first_delta_elapsed_seconds=first_delta_elapsed,
                    model=self.model_name,
                    request_id=request_id,
                )
            log_chat_timing("api_cancelled", elapsed=exc.timing.api_elapsed_seconds)
            raise
        except (OpenAIChatServiceError, CapacityRejected):
            raise
        except Exception as exc:
            timing = ChatTimingMetrics(
                api_elapsed_seconds=self._timer() - api_started_at,
                api_first_delta_elapsed_seconds=first_delta_elapsed,
                model=self.model_name,
            )
            if cancellation_requested():
                log_chat_timing("api_cancelled", elapsed=timing.api_elapsed_seconds)
                raise OpenAIChatServiceCancelled(timing=timing) from exc
            log_chat_timing("api_error", elapsed=timing.api_elapsed_seconds)
            raise OpenAIChatServiceError(
                "OpenAIへの接続中に問題が発生しました。APIキーや通信状況を確認してください。",
                timing=timing,
                capacity_reason=CapacityReason.PROVIDER if getattr(exc, "code", None) == "context_length_exceeded" else None,
            ) from exc
        finally:
            if owns_client:
                self._close_client(client)

        timing = self._build_timing_metrics(
            response,
            api_elapsed_seconds=self._timer() - api_started_at,
            api_first_delta_elapsed_seconds=first_delta_elapsed,
            request_id=request_id,
        )
        log_chat_timing("api_complete", elapsed=timing.api_elapsed_seconds)
        self._log_response_metrics(timing)

        self._raise_if_cancelled(cancellation_requested, timing=timing)
        reply = self._read_value(response, "output_text")
        return OpenAIChatResult(reply if type(reply) is str else "", timing,
                                self._response_completeness(response, reply))

    def _build_snapshot_create_kwargs(self, snapshot: ChatContextSnapshot) -> dict[str, Any]:
        self.validate_capacity()
        CAPACITY.check_cost(snapshot.used_units)
        messages = []
        for pair in snapshot.historical_pairs:
            messages.append({"role": "user", "content": pair.user_text})
            messages.append({"role": "assistant", "content": pair.assistant_text})
        messages.append({"role": "user", "content": snapshot.current_user_text})
        kwargs = {"model": CAPACITY.model, "instructions": snapshot.instructions, "input": messages,
                  "max_output_tokens": CAPACITY.output_reservation, "truncation": CAPACITY.truncation}
        kwargs.update(self._response_controls)
        if self.reasoning_effort == "minimal":
            kwargs["reasoning"] = {"effort": "minimal"}
        return kwargs

    def _response_completeness(self, response: Any, reply: object) -> ResponseCompleteness:
        # Provider schema facts, never exception/message parsing. Missing status
        # is not affirmative completeness, including on compatibility fixtures.
        status = self._read_string(response, "status")
        if self._read_value(response, "error") is not None or status in {"failed", "cancelled"}:
            return ResponseCompleteness.ERROR
        if status in {"incomplete", "in_progress", "queued"}:
            return ResponseCompleteness.INCOMPLETE
        if status != "completed" or self._read_value(response, "incomplete_details") is not None:
            return ResponseCompleteness.INVALID
        if type(reply) is not str:
            return ResponseCompleteness.INVALID
        try:
            reply.encode("utf-8")
        except UnicodeEncodeError:
            return ResponseCompleteness.INVALID
        return ResponseCompleteness.COMPLETE if reply.strip() else ResponseCompleteness.EMPTY

    def _acquire_client(self) -> tuple[Any, bool]:
        if self._client is not None:
            return self._client, False
        return self._create_client(), True

    def _close_client(self, client: Any) -> None:
        close = getattr(client, "close", None)
        if not callable(close):
            return
        try:
            close()
        except Exception:
            log_chat_timing("client_close_error")

    def _raise_if_cancelled(
        self,
        is_cancelled: Callable[[], bool],
        *,
        timing: ChatTimingMetrics | None = None,
    ) -> None:
        if is_cancelled():
            raise OpenAIChatServiceCancelled(timing=timing)

    def _create_client(self) -> Any:
        raise OpenAIChatServiceError(REAL_API_NOT_AUTHORIZED)

    def _build_text_input(self, user_text: str) -> str:
        return user_text

    def _build_response_create_kwargs(
        self,
        user_text: str,
        instructions: str,
    ) -> dict[str, Any]:
        self.admit_content(instructions, user_text)
        kwargs: dict[str, Any] = {
            "model": CAPACITY.model,
            "instructions": instructions,
            "input": self._build_text_input(user_text),
            "max_output_tokens": CAPACITY.output_reservation,
            "truncation": CAPACITY.truncation,
        }
        kwargs.update(self._response_controls)
        if self.reasoning_effort == "minimal":
            kwargs["reasoning"] = {"effort": "minimal"}
        return kwargs

    def _resolve_reasoning_effort(
        self,
        reasoning_effort: str | None,
    ) -> str | None:
        raw_effort = reasoning_effort
        if raw_effort is None:
            raw_effort = os.getenv(OPENAI_REASONING_EFFORT_ENV)
        if raw_effort is None:
            return "minimal"

        normalized_effort = raw_effort.strip().lower()
        if normalized_effort in {"", "default"}:
            return None
        if normalized_effort in SUPPORTED_REASONING_EFFORTS:
            return normalized_effort
        raise OpenAIChatServiceError(
            f"{OPENAI_REASONING_EFFORT_ENV}は minimal または default を指定してください。"
        )

    def _build_timing_metrics(
        self,
        response: Any,
        *,
        api_elapsed_seconds: float,
        api_first_delta_elapsed_seconds: float | None = None,
        request_id: str | None = None,
    ) -> ChatTimingMetrics:
        usage = self._read_value(response, "usage")
        output_details = self._read_value(usage, "output_tokens_details")
        completion_details = self._read_value(usage, "completion_tokens_details")

        return ChatTimingMetrics(
            api_elapsed_seconds=api_elapsed_seconds,
            api_first_delta_elapsed_seconds=api_first_delta_elapsed_seconds,
            model=self._read_string(response, "model") or self.model_name,
            input_tokens=self._read_int(usage, "input_tokens"),
            output_tokens=self._read_int(usage, "output_tokens"),
            reasoning_tokens=self._first_present_int(
                self._read_int(output_details, "reasoning_tokens"),
                self._read_int(completion_details, "reasoning_tokens"),
                self._read_int(usage, "reasoning_tokens"),
            ),
            total_tokens=self._read_int(usage, "total_tokens"),
            request_id=(
                request_id
                or self._read_string(response, "_request_id")
                or self._read_string(response, "request_id")
            ),
        )

    def _log_response_metrics(self, timing: ChatTimingMetrics) -> None:
        log_chat_timing("model", value=timing.model)
        log_chat_timing("input_tokens", value=timing.input_tokens)
        log_chat_timing("output_tokens", value=timing.output_tokens)
        log_chat_timing("reasoning_tokens", value=timing.reasoning_tokens)
        log_chat_timing("total_tokens", value=timing.total_tokens)
        log_chat_timing("request_id", value=timing.request_id)

    def _read_int(self, source: Any, name: str) -> int | None:
        value = self._read_value(source, name)
        return value if isinstance(value, int) else None

    def _first_present_int(self, *values: int | None) -> int | None:
        return next((value for value in values if value is not None), None)

    def _read_string(self, source: Any, name: str) -> str | None:
        value = self._read_value(source, name)
        return value if isinstance(value, str) else None

    def _read_stream_request_id(self, stream: Any) -> str | None:
        response = self._read_value(stream, "_response")
        headers = self._read_value(response, "headers")
        if headers is None:
            return None

        get_header = getattr(headers, "get", None)
        if not callable(get_header):
            return None

        value = get_header("x-request-id")
        return value if isinstance(value, str) else None

    def _read_value(self, source: Any, name: str) -> Any:
        if source is None:
            return None
        if isinstance(source, dict):
            return source.get(name)
        return getattr(source, name, None)

