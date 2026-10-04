"""Immutable initial Turn commands and detached durable observations.

Persistent IDs in these values never confer runtime execution authority.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re

from app.models.conversation import ConversationId, PersistedTurn, TurnId
from app.models.conversation_create import AttemptDurability, WriteStage
from app.models.storage_progress import WriteFailureFacts


class InvalidInitialCommand(ValueError):
    pass


class InitialCommandKind(str, Enum):
    INITIAL_TURN = "INITIAL_TURN"


@dataclass(frozen=True, slots=True)
class InitialTurnCommand:
    expected_store_id: str
    conversation_id: ConversationId
    character_id: str
    turn_id: TurnId
    accepted_at_us: int
    user_text: str
    user_utf8_bytes: int
    context_policy_version: str
    persona_sha256: str
    kind: InitialCommandKind = InitialCommandKind.INITIAL_TURN

    def validate(self) -> None:
        if self.kind is not InitialCommandKind.INITIAL_TURN:
            raise InvalidInitialCommand("invalid command kind")
        if type(self.expected_store_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", self.expected_store_id):
            raise InvalidInitialCommand("invalid expected store identity")
        if type(self.conversation_id) is not ConversationId or type(self.turn_id) is not TurnId:
            raise InvalidInitialCommand("invalid persistent identity")
        if type(self.character_id) is not str or not self.character_id:
            raise InvalidInitialCommand("invalid character identity")
        try:
            self.character_id.encode("utf-8")
            body = self.user_text.encode("utf-8") if type(self.user_text) is str else b""
        except UnicodeEncodeError as exc:
            raise InvalidInitialCommand("invalid UTF-8 text") from exc
        if type(self.accepted_at_us) is not int or not 0 <= self.accepted_at_us <= 2**63 - 1:
            raise InvalidInitialCommand("invalid accepted timestamp")
        if not 1 <= len(body) <= 16_384 or type(self.user_utf8_bytes) is not int \
                or self.user_utf8_bytes != len(body):
            raise InvalidInitialCommand("invalid user body or byte count")
        if type(self.context_policy_version) is not str or self.context_policy_version != "recent-pairs-v1":
            raise InvalidInitialCommand("invalid context policy")
        if type(self.persona_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", self.persona_sha256):
            raise InvalidInitialCommand("invalid persona digest")

    @property
    def logical_identity(self) -> tuple[InitialCommandKind, TurnId]:
        return self.kind, self.turn_id


class InitialEvidence(str, Enum):
    CONFIRMED = "CONFIRMED"
    ABSENT_AT_OBSERVATION = "ABSENT_AT_OBSERVATION"
    IDENTITY_CONFLICT = "IDENTITY_CONFLICT"
    UNDETERMINED = "UNDETERMINED"


class InitialInterpretation(str, Enum):
    NEW_COMMIT = "NEW_COMMIT"
    EXACT_PRIOR_COMMIT = "EXACT_PRIOR_COMMIT"
    CONFLICT = "CONFLICT"
    REJECTED = "REJECTED"
    UNRESOLVED = "UNRESOLVED"
    ABSENCE_CONFIRMED = "ABSENCE_CONFIRMED"


class InitialReason(str, Enum):
    NEW_COMMIT = "NEW_COMMIT"
    EXACT_REPLAY = "EXACT_REPLAY"
    INVALID_COMMAND = "INVALID_COMMAND"
    ADMISSION_CLOSED = "ADMISSION_CLOSED"
    STORE_ID_MISMATCH = "STORE_ID_MISMATCH"
    DUPLICATE_UNRESOLVED = "DUPLICATE_UNRESOLVED"
    INITIAL_PAYLOAD_CONFLICT = "INITIAL_PAYLOAD_CONFLICT"
    PARENT_ABSENT = "PARENT_ABSENT"
    OWNER_MISMATCH = "OWNER_MISMATCH"
    PARENT_DELETED = "PARENT_DELETED"
    SEQ_EXHAUSTED = "SEQ_EXHAUSTED"
    REVISION_EXHAUSTED = "REVISION_EXHAUSTED"
    MUTATION_CLOCK_INVALID = "MUTATION_CLOCK_INVALID"
    SQLITE_PROVEN_NONCOMMIT = "SQLITE_PROVEN_NONCOMMIT"
    COMMIT_UNKNOWN = "COMMIT_UNKNOWN"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    RECOVERY_BLOCKED = "RECOVERY_BLOCKED"
    RESULT_HOLDING_FAILED = "RESULT_HOLDING_FAILED"
    RESULT_DELIVERY_FAILED = "RESULT_DELIVERY_FAILED"
    PHYSICAL_SETTLEMENT_FAILED = "PHYSICAL_SETTLEMENT_FAILED"
    ABSENCE_CONFIRMED = "ABSENCE_CONFIRMED"


class ParentObservation(str, Enum):
    LIVE = "LIVE"
    DELETED = "DELETED"
    ABSENT = "ABSENT"
    NOT_OBSERVED = "NOT_OBSERVED"


class TurnObservation(str, Enum):
    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"
    CANCELLED = "CANCELLED"
    INTERRUPTED = "INTERRUPTED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"
    ABSENT = "ABSENT"
    NOT_OBSERVED = "NOT_OBSERVED"


@dataclass(frozen=True, slots=True)
class InitialObservation:
    parent: ParentObservation
    turn: TurnObservation


@dataclass(frozen=True, slots=True)
class InitialReceipt:
    kind: InitialCommandKind
    logical_identity: tuple[InitialCommandKind, TurnId]
    expected_store_id: str
    actual_store_id: str | None
    owner_session_id: str
    attempt_id: str
    conversation_id: ConversationId
    character_id: str
    turn_id: TurnId
    accepted_at_us: int
    user_utf8_bytes: int
    context_policy_version: str
    persona_sha256: str
    confirmed_turn_seq: int | None
    history_upper_seq: int | None
    attempt_durability: AttemptDurability
    initial_evidence: InitialEvidence
    interpretation: InitialInterpretation
    reason: InitialReason
    stage: WriteStage
    failure: WriteFailureFacts | None = None


@dataclass(frozen=True, slots=True)
class InitialHistoryInput:
    store_id: str
    conversation_id: ConversationId
    character_id: str
    turn_id: TurnId
    attempt_id: str
    turn_seq: int
    history_upper_seq: int
    snapshot_revision: int
    context_policy_version: str
    persona_sha256: str
    prior_turns: tuple[PersistedTurn, ...]


@dataclass(frozen=True, slots=True)
class InitialResult:
    receipt: InitialReceipt
    observation: InitialObservation
    history_input: InitialHistoryInput | None
