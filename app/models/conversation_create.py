"""Inert, create-specific storage commands and durable observations."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re

from app.models.conversation import ConversationId


class InvalidCreateCommand(ValueError):
    """The immutable create payload is outside the canonical domain."""


class CreateCommandKind(str, Enum):
    CREATE_CONVERSATION = "CREATE_CONVERSATION"


@dataclass(frozen=True, slots=True)
class CreateConversationCommand:
    expected_store_id: str
    conversation_id: ConversationId
    character_id: str
    created_at_us: int
    kind: CreateCommandKind = CreateCommandKind.CREATE_CONVERSATION

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if self.kind is not CreateCommandKind.CREATE_CONVERSATION:
            raise InvalidCreateCommand("invalid create command kind")
        if type(self.expected_store_id) is not str or not re.fullmatch("[0-9a-f]{32}", self.expected_store_id):
            raise InvalidCreateCommand("invalid expected store identity")
        if type(self.conversation_id) is not ConversationId:
            raise InvalidCreateCommand("invalid conversation identity")
        if type(self.character_id) is not str or not self.character_id:
            raise InvalidCreateCommand("invalid character identity")
        try:
            self.character_id.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise InvalidCreateCommand("invalid character encoding") from exc
        if type(self.created_at_us) is not int or not 0 <= self.created_at_us <= 2**63 - 1:
            raise InvalidCreateCommand("invalid creation timestamp")

    @property
    def logical_identity(self) -> tuple[CreateCommandKind, ConversationId]:
        return self.kind, self.conversation_id


class AttemptDurability(str, Enum):
    COMMITTED = "COMMITTED"
    NOT_COMMITTED = "NOT_COMMITTED"
    UNKNOWN = "UNKNOWN"


class CreateEvidence(str, Enum):
    CONFIRMED = "CONFIRMED"
    ABSENT_AT_OBSERVATION = "ABSENT_AT_OBSERVATION"
    IDENTITY_CONFLICT = "IDENTITY_CONFLICT"
    UNDETERMINED = "UNDETERMINED"


class CreateInterpretation(str, Enum):
    NEW_COMMIT = "NEW_COMMIT"
    EXACT_PRIOR_COMMIT = "EXACT_PRIOR_COMMIT"
    CONFLICT = "CONFLICT"
    REJECTED = "REJECTED"
    UNRESOLVED = "UNRESOLVED"
    ABSENCE_CONFIRMED = "ABSENCE_CONFIRMED"


class ObservedState(str, Enum):
    LIVE = "LIVE"
    DELETED = "DELETED"
    ABSENT = "ABSENT"
    NOT_OBSERVED = "NOT_OBSERVED"


class CreateReason(str, Enum):
    NEW_COMMIT = "NEW_COMMIT"
    EXACT_REPLAY = "EXACT_REPLAY"
    IDENTITY_CONFLICT = "IDENTITY_CONFLICT"
    INVALID_COMMAND = "INVALID_COMMAND"
    ADMISSION_CLOSED = "ADMISSION_CLOSED"
    STORE_ID_MISMATCH = "STORE_ID_MISMATCH"
    DUPLICATE_UNRESOLVED = "DUPLICATE_UNRESOLVED"
    SQLITE_PROVEN_NONCOMMIT = "SQLITE_PROVEN_NONCOMMIT"
    COMMIT_UNKNOWN = "COMMIT_UNKNOWN"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    RECOVERY_BLOCKED = "RECOVERY_BLOCKED"
    RESULT_HOLDING_FAILED = "RESULT_HOLDING_FAILED"
    RESULT_DELIVERY_FAILED = "RESULT_DELIVERY_FAILED"
    PHYSICAL_SETTLEMENT_FAILED = "PHYSICAL_SETTLEMENT_FAILED"
    ABSENCE_CONFIRMED = "ABSENCE_CONFIRMED"


class WriteStage(str, Enum):
    ADMISSION = "ADMISSION"
    PRECHECK = "PRECHECK"
    TRANSACTION_ACTIVE = "TRANSACTION_ACTIVE"
    MUTATION_APPLIED = "MUTATION_APPLIED"
    COMMIT_ATTEMPTED = "COMMIT_ATTEMPTED"
    COMMIT_CONFIRMED = "COMMIT_CONFIRMED"


@dataclass(frozen=True, slots=True)
class CreateReceipt:
    kind: CreateCommandKind
    logical_identity: tuple[CreateCommandKind, ConversationId]
    expected_store_id: str
    actual_store_id: str | None
    owner_session_id: str
    attempt_id: str
    conversation_id: ConversationId
    character_id: str
    created_at_us: int
    attempt_durability: AttemptDurability
    create_evidence: CreateEvidence
    interpretation: CreateInterpretation
    observed_state: ObservedState
    reason: CreateReason
    stage: WriteStage


class AttemptState(str, Enum):
    ADMITTED = "ADMITTED"
    QUEUED = "QUEUED"
    EXECUTING = "EXECUTING"
    SETTLING = "SETTLING"
    RESULT_HELD = "RESULT_HELD"
    DELIVERY_PENDING = "DELIVERY_PENDING"
    # Worker hooks and Future publication/callbacks returned, successfully or
    # with failure. Result/history handoff is a separate retirement condition.
    DELIVERY_SETTLED = "DELIVERY_SETTLED"
    RETIRED = "RETIRED"
