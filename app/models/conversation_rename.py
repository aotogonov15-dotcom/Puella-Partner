"""本文を含まない、exact metadata更新のcommandと結果。"""

from dataclasses import dataclass

from app.models.conversation import ConversationId
from app.models.conversation_create import AttemptDurability


@dataclass(frozen=True, slots=True)
class RenameCommand:
    store_id: str
    owner_session_id: str
    operation_id: str
    character_id: str
    conversation_id: ConversationId
    title: str
    expected_title_revision: int


@dataclass(frozen=True, slots=True)
class RenameResult:
    command: RenameCommand
    durability: AttemptDurability
    # CONFIRMED / EXACT_PRIOR_COMMIT / CONFLICT / REJECTED / FAILED / UNKNOWN.
    code: str
