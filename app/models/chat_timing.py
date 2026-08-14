"""Timing and usage metrics for chat reply generation."""

from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class ChatTimingMetrics:
    """Timing and OpenAI response metadata for one chat request."""

    api_elapsed_seconds: float | None = None
    api_first_delta_elapsed_seconds: float | None = None
    worker_elapsed_seconds: float | None = None
    ui_first_display_elapsed_seconds: float | None = None
    ui_total_elapsed_seconds: float | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    total_tokens: int | None = None
    request_id: str | None = None

    def with_worker_elapsed_seconds(self, elapsed_seconds: float) -> ChatTimingMetrics:
        return replace(self, worker_elapsed_seconds=elapsed_seconds)

    def with_first_ui_display_elapsed_seconds(
        self,
        elapsed_seconds: float,
    ) -> ChatTimingMetrics:
        return replace(self, ui_first_display_elapsed_seconds=elapsed_seconds)

    def with_ui_total_elapsed_seconds(self, elapsed_seconds: float) -> ChatTimingMetrics:
        return replace(self, ui_total_elapsed_seconds=elapsed_seconds)


def log_chat_timing(event: str, **fields: object) -> None:
    """Print one concise timing line without conversation content."""
    if set(fields) == {"value"}:
        print(f"[ChatTiming] {event}={_format_timing_value(fields['value'])}")
        return

    parts = [f"[ChatTiming] {event}"]
    for key, value in fields.items():
        parts.append(f"{key}={_format_timing_value(value)}")
    print(" ".join(parts))


def _format_timing_value(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.3f}s"
    return str(value)
