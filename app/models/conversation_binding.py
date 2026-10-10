"""Body-free storage read evidence for explicit product Conversation selection."""

from dataclasses import dataclass

from app.models.conversation import Conversation, ConversationId


@dataclass(frozen=True, slots=True)
class ConversationRead:
    store_id: str
    owner_session_id: str
    read_id: str
    conversation_id: ConversationId
    conversation: Conversation | None
    revision: int | None
