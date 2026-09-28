"""Pure recent-pairs-v1 context selection and immutable request snapshot."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
from collections.abc import Iterable

from app.models.conversation import (
    Conversation,
    ConversationId,
    ConversationState,
    PersistedTurn,
    Turn,
    TurnId,
    TurnState,
)


POLICY_VERSION = "recent-pairs-v1"
MAX_HISTORICAL_PAIRS = 12
TOTAL_BUDGET_UNITS = 65_536
MAX_PERSONA_UTF8_BYTES = 16_384
MAX_CURRENT_USER_UTF8_BYTES = 16_384
MESSAGE_OVERHEAD_UNITS = 64


class ContextValidationError(ValueError):
    """An input cannot produce a context under the frozen policy."""


def _utf8_bytes(value: str, name: str) -> bytes:
    if not isinstance(value, str):
        raise ContextValidationError(f"{name} must be a string")
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ContextValidationError(f"{name} is not valid UTF-8 text") from exc


def _message_cost(value: str, name: str) -> int:
    return len(_utf8_bytes(value, name)) + MESSAGE_OVERHEAD_UNITS


@dataclass(frozen=True, slots=True)
class HistoricalPair:
    turn_id: TurnId
    turn_seq: int
    user_text: str
    assistant_text: str

    def __post_init__(self) -> None:
        if not isinstance(self.turn_id, TurnId):
            raise ContextValidationError("historical turn_id must be a TurnId")
        if type(self.turn_seq) is not int or self.turn_seq < 1:
            raise ContextValidationError("historical turn_seq must be positive")
        if not _utf8_bytes(self.user_text, "historical user_text"):
            raise ContextValidationError("historical user_text must be nonempty")
        if not _utf8_bytes(self.assistant_text, "historical assistant_text"):
            raise ContextValidationError("historical assistant_text must be nonempty")

    @property
    def cost_units(self) -> int:
        return _message_cost(self.user_text, "historical user_text") + _message_cost(
            self.assistant_text, "historical assistant_text"
        )


@dataclass(frozen=True, slots=True)
class ChatContextSnapshot:
    conversation_id: ConversationId
    character_id: str
    turn_id: TurnId
    turn_seq: int
    current_user_text: str
    instructions: str
    historical_pairs: tuple[HistoricalPair, ...]
    conversation_revision: int
    history_upper_seq: int
    policy_version: str = field(init=False, default=POLICY_VERSION)
    budget_units: int = field(init=False, default=TOTAL_BUDGET_UNITS)
    used_units: int = field(init=False)
    persona_sha256: str = field(init=False)
    context_sha256: str = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.conversation_id, ConversationId):
            raise ContextValidationError("conversation_id must be a ConversationId")
        if not isinstance(self.character_id, str) or not self.character_id:
            raise ContextValidationError("character_id must be nonempty")
        _utf8_bytes(self.character_id, "character_id")
        if not isinstance(self.turn_id, TurnId):
            raise ContextValidationError("turn_id must be a TurnId")
        if type(self.turn_seq) is not int or self.turn_seq < 1:
            raise ContextValidationError("turn_seq must be positive")
        if type(self.conversation_revision) is not int or self.conversation_revision < 0:
            raise ContextValidationError("conversation_revision must be nonnegative")
        if self.history_upper_seq != self.turn_seq - 1:
            raise ContextValidationError("history_upper_seq must equal turn_seq - 1")

        persona_bytes = _utf8_bytes(self.instructions, "instructions")
        user_bytes = _utf8_bytes(self.current_user_text, "current_user_text")
        if len(persona_bytes) > MAX_PERSONA_UTF8_BYTES:
            raise ContextValidationError("persona exceeds 16384 UTF-8 bytes")
        if not user_bytes or len(user_bytes) > MAX_CURRENT_USER_UTF8_BYTES:
            raise ContextValidationError("current user must be 1..16384 UTF-8 bytes")

        pairs = tuple(self.historical_pairs)
        if len(pairs) > MAX_HISTORICAL_PAIRS or any(
            not isinstance(pair, HistoricalPair) for pair in pairs
        ):
            raise ContextValidationError("historical pairs must be at most 12 HistoricalPair values")
        if any(pair.turn_seq > self.history_upper_seq for pair in pairs):
            raise ContextValidationError("historical pair is not before current turn")
        if any(left.turn_seq >= right.turn_seq for left, right in zip(pairs, pairs[1:])):
            raise ContextValidationError("historical pairs must be oldest-first with unique sequences")
        object.__setattr__(self, "historical_pairs", pairs)

        used = len(persona_bytes) + MESSAGE_OVERHEAD_UNITS + len(user_bytes) + MESSAGE_OVERHEAD_UNITS
        used += sum(pair.cost_units for pair in pairs)
        if used > TOTAL_BUDGET_UNITS:
            raise ContextValidationError("context exceeds 65536 units")
        object.__setattr__(self, "used_units", used)
        object.__setattr__(self, "persona_sha256", sha256(persona_bytes).hexdigest())
        object.__setattr__(self, "context_sha256", sha256(self.canonical_bytes()).hexdigest())

    def canonical_bytes(self) -> bytes:
        """The policy-versioned digest payload, without BOM or insignificant space."""
        value = [
            self.policy_version,
            self.character_id,
            self.conversation_id.value,
            self.turn_id.value,
            self.turn_seq,
            self.conversation_revision,
            self.instructions,
            [[pair.turn_id.value, pair.turn_seq, pair.user_text, pair.assistant_text]
             for pair in self.historical_pairs],
            self.current_user_text,
        ]
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def build_recent_pairs_context(
    *,
    conversation: Conversation,
    current_turn: Turn,
    current_user_text: str,
    instructions: str,
    conversation_revision: int,
    persisted_turns: Iterable[PersistedTurn],
) -> ChatContextSnapshot:
    """Select complete committed successes from newest back, stopping at first miss."""
    if not isinstance(conversation, Conversation) or conversation.state is not ConversationState.LIVE:
        raise ContextValidationError("conversation must be LIVE")
    if not isinstance(current_turn, Turn) or current_turn.state is not TurnState.PENDING:
        raise ContextValidationError("current turn must be PENDING")
    if current_turn.conversation_id != conversation.conversation_id:
        raise ContextValidationError("current turn belongs to another conversation")

    # Validate mandatory content before selecting history. Snapshot validation also
    # enforces these bounds for direct construction.
    persona_bytes = _utf8_bytes(instructions, "instructions")
    user_bytes = _utf8_bytes(current_user_text, "current_user_text")
    if len(persona_bytes) > MAX_PERSONA_UTF8_BYTES:
        raise ContextValidationError("persona exceeds 16384 UTF-8 bytes")
    if not user_bytes or len(user_bytes) > MAX_CURRENT_USER_UTF8_BYTES:
        raise ContextValidationError("current user must be 1..16384 UTF-8 bytes")
    used = len(persona_bytes) + len(user_bytes) + 2 * MESSAGE_OVERHEAD_UNITS
    if used > TOTAL_BUDGET_UNITS:
        raise ContextValidationError("mandatory content exceeds 65536 units")

    candidates: list[PersistedTurn] = []
    seen_sequences: set[int] = set()
    for row in persisted_turns:
        if not isinstance(row, PersistedTurn):
            raise ContextValidationError("persisted_turns must contain PersistedTurn values")
        turn = row.turn
        if turn.conversation_id != conversation.conversation_id or turn.turn_seq >= current_turn.turn_seq:
            continue
        if turn.turn_seq in seen_sequences:
            raise ContextValidationError("duplicate historical turn_seq")
        seen_sequences.add(turn.turn_seq)
        if turn.state is TurnState.SUCCEEDED and row.user_text and row.assistant_text:
            candidates.append(row)

    selected: list[HistoricalPair] = []
    for row in sorted(candidates, key=lambda item: item.turn.turn_seq, reverse=True):
        if len(selected) == MAX_HISTORICAL_PAIRS:
            break
        pair = HistoricalPair(row.turn.turn_id, row.turn.turn_seq, row.user_text, row.assistant_text)  # type: ignore[arg-type]
        if used + pair.cost_units > TOTAL_BUDGET_UNITS:
            break
        selected.append(pair)
        used += pair.cost_units

    return ChatContextSnapshot(
        conversation_id=conversation.conversation_id,
        character_id=conversation.character_id,
        turn_id=current_turn.turn_id,
        turn_seq=current_turn.turn_seq,
        current_user_text=current_user_text,
        instructions=instructions,
        historical_pairs=tuple(reversed(selected)),
        conversation_revision=conversation_revision,
        history_upper_seq=current_turn.turn_seq - 1,
    )
