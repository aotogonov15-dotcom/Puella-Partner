"""Inert persistent conversation and turn values.

These values identify saved data. They do not grant runtime execution authority.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


def _validate_uuid_hex(value: str, name: str) -> None:
    if not isinstance(value, str) or len(value) != 32 or any(
        character not in "0123456789abcdef" for character in value
    ):
        raise ValueError(f"{name} must be 32 lowercase hexadecimal characters")


@dataclass(frozen=True, slots=True)
class ConversationId:
    value: str

    def __post_init__(self) -> None:
        _validate_uuid_hex(self.value, "conversation_id")


@dataclass(frozen=True, slots=True)
class TurnId:
    value: str

    def __post_init__(self) -> None:
        _validate_uuid_hex(self.value, "turn_id")


class ConversationState(str, Enum):
    LIVE = "LIVE"
    DELETED = "DELETED"


class TurnState(str, Enum):
    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"
    CANCELLED = "CANCELLED"
    INTERRUPTED = "INTERRUPTED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"


@dataclass(frozen=True, slots=True)
class Conversation:
    conversation_id: ConversationId
    character_id: str
    state: ConversationState

    def __post_init__(self) -> None:
        if not isinstance(self.conversation_id, ConversationId):
            raise TypeError("conversation_id must be a ConversationId")
        if not isinstance(self.character_id, str) or not self.character_id:
            raise ValueError("character_id must be a nonempty string")
        if not isinstance(self.state, ConversationState):
            raise TypeError("state must be a ConversationState")


@dataclass(frozen=True, slots=True)
class Turn:
    turn_id: TurnId
    conversation_id: ConversationId
    turn_seq: int
    state: TurnState

    def __post_init__(self) -> None:
        if not isinstance(self.turn_id, TurnId):
            raise TypeError("turn_id must be a TurnId")
        if not isinstance(self.conversation_id, ConversationId):
            raise TypeError("conversation_id must be a ConversationId")
        if type(self.turn_seq) is not int or self.turn_seq < 1:
            raise ValueError("turn_seq must be a positive integer")
        if not isinstance(self.state, TurnState):
            raise TypeError("state must be a TurnState")


@dataclass(frozen=True, slots=True)
class PersistedTurn:
    """A committed history row supplied by storage, with no storage handle."""

    turn: Turn
    user_text: str
    assistant_text: str | None

    def __post_init__(self) -> None:
        if not isinstance(self.turn, Turn):
            raise TypeError("turn must be a Turn")
        if not isinstance(self.user_text, str):
            raise TypeError("user_text must be a string")
        if self.assistant_text is not None and not isinstance(self.assistant_text, str):
            raise TypeError("assistant_text must be a string or None")
