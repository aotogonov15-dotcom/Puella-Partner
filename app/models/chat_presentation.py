"""Volatile UI projection, distinct from a durable Turn or Speech authority."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.models.persistence import TerminalDecision

if TYPE_CHECKING:
    from app.services.activation_owned_chat import ActivationOwnedChatRequest
    from app.services.conversation_binding import ConversationSelection


@dataclass(frozen=True, slots=True)
class ChatPresentation:
    selection: ConversationSelection = field(repr=False)
    request: ActivationOwnedChatRequest = field(repr=False)
    user_text: str = field(repr=False)
    preview_version: int
    text: str = field(repr=False)
    decision: TerminalDecision | None = None
