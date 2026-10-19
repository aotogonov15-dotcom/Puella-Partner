"""Body-free storage read evidence for explicit product Conversation selection."""

from dataclasses import dataclass

from app.models.conversation import Conversation, ConversationId, PersistedTurn


@dataclass(frozen=True, slots=True)
class ConversationRead:
    store_id: str
    owner_session_id: str
    read_id: str
    conversation_id: ConversationId
    conversation: Conversation | None
    revision: int | None
    title: str | None = None


@dataclass(frozen=True, slots=True)
class ConversationHistoryRead:
    """Display-only page; never the original transaction's provider history."""
    metadata: ConversationRead
    turns: tuple[PersistedTurn, ...]
    has_older: bool


@dataclass(frozen=True, slots=True)
class ConversationSummary:
    """Body-free list row; no selection or execution authority."""
    conversation: Conversation
    title: str
    created_at_us: int
    updated_at_us: int
    title_revision: int = 1


@dataclass(frozen=True, slots=True)
class ConversationListRead:
    store_id: str
    owner_session_id: str
    read_id: str
    character_id: str
    conversations: tuple[ConversationSummary, ...]
