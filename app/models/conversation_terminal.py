"""Immutable terminal payloads and inert, body-free durable receipts."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re

from app.models.conversation import ConversationId, TurnId, TurnState
from app.models.conversation_create import AttemptDurability, WriteStage
from app.models.conversation_initial import ParentObservation, TurnObservation
from app.models.storage_progress import WriteFailureFacts
from app.services.conversation_schema import REASON_CODES


class InvalidTerminalCommand(ValueError):
    pass


class TerminalCommandKind(str, Enum):
    TERMINAL_TURN = "TERMINAL_TURN"


@dataclass(frozen=True, slots=True)
class TerminalTurnCommand:
    expected_store_id: str
    conversation_id: ConversationId
    character_id: str
    turn_id: TurnId
    terminal_op_id: str
    terminal_state: TurnState
    terminal_at_us: int
    reason_code: str | None
    assistant_text: str | None
    assistant_utf8_bytes: int | None
    context_sha256: str | None
    kind: TerminalCommandKind = TerminalCommandKind.TERMINAL_TURN

    def validate(self) -> None:
        # New-write digest requirements depend on the durable source row.
        # Historical v1 terminal rows with NULL digest remain replayable.
        if self.kind is not TerminalCommandKind.TERMINAL_TURN:
            raise InvalidTerminalCommand("invalid command kind")
        for identity in (self.expected_store_id, self.terminal_op_id):
            if type(identity) is not str or re.fullmatch(r"[0-9a-f]{32}", identity) is None:
                raise InvalidTerminalCommand("invalid store/operation identity")
        if type(self.conversation_id) is not ConversationId or type(self.turn_id) is not TurnId:
            raise InvalidTerminalCommand("invalid persistent identity")
        if type(self.character_id) is not str or not self.character_id:
            raise InvalidTerminalCommand("invalid character identity")
        if type(self.terminal_state) is not TurnState or self.terminal_state is TurnState.PENDING:
            raise InvalidTerminalCommand("invalid terminal state")
        if type(self.terminal_at_us) is not int or not 0 <= self.terminal_at_us <= 2**63 - 1:
            raise InvalidTerminalCommand("invalid terminal timestamp")
        if self.context_sha256 is not None and (type(self.context_sha256) is not str
                or re.fullmatch(r"[0-9a-f]{64}", self.context_sha256) is None):
            raise InvalidTerminalCommand("invalid context digest")
        try:
            self.character_id.encode("utf-8")
            if self.terminal_state is TurnState.SUCCEEDED:
                if (type(self.assistant_text) is not str or not self.assistant_text
                        or type(self.assistant_utf8_bytes) is not int
                        or self.assistant_utf8_bytes != len(self.assistant_text.encode("utf-8"))
                        or not 1 <= self.assistant_utf8_bytes <= 2**63 - 1
                        or self.reason_code is not None):
                    raise InvalidTerminalCommand("invalid successful payload")
            elif (self.assistant_text is not None or self.assistant_utf8_bytes is not None
                  or type(self.reason_code) is not str
                  or self.reason_code not in REASON_CODES[self.terminal_state.value]):
                raise InvalidTerminalCommand("invalid non-success payload/reason")
        except UnicodeEncodeError as exc:
            raise InvalidTerminalCommand("invalid UTF-8 text") from exc

    @property
    def logical_identity(self) -> tuple[TerminalCommandKind, str]:
        return self.kind, self.terminal_op_id


class TerminalEvidence(str, Enum):
    CONFIRMED = "CONFIRMED"
    PENDING_AT_OBSERVATION = "PENDING_AT_OBSERVATION"
    ABSENT_AT_OBSERVATION = "ABSENT_AT_OBSERVATION"
    OPERATION_CONFLICT = "OPERATION_CONFLICT"
    UNDETERMINED = "UNDETERMINED"


class TerminalInterpretation(str, Enum):
    NEW_COMMIT = "NEW_COMMIT"
    EXACT_PRIOR_COMMIT = "EXACT_PRIOR_COMMIT"
    CONFLICT = "CONFLICT"
    REJECTED = "REJECTED"
    UNRESOLVED = "UNRESOLVED"
    ABSENCE_CONFIRMED = "ABSENCE_CONFIRMED"
    PENDING_OBSERVED = "PENDING_OBSERVED"


class TerminalReason(str, Enum):
    NEW_COMMIT = "NEW_COMMIT"
    EXACT_REPLAY = "EXACT_REPLAY"
    INVALID_COMMAND = "INVALID_COMMAND"
    ADMISSION_CLOSED = "ADMISSION_CLOSED"
    STORE_ID_MISMATCH = "STORE_ID_MISMATCH"
    DUPLICATE_UNRESOLVED = "DUPLICATE_UNRESOLVED"
    TERMINAL_OP_TARGET_CONFLICT = "TERMINAL_OP_TARGET_CONFLICT"
    TERMINAL_PAYLOAD_CONFLICT = "TERMINAL_PAYLOAD_CONFLICT"
    TERMINAL_DECISION_CONFLICT = "TERMINAL_DECISION_CONFLICT"
    PARENT_ABSENT = "PARENT_ABSENT"
    OWNER_MISMATCH = "OWNER_MISMATCH"
    PARENT_DELETED = "PARENT_DELETED"
    TARGET_ABSENT = "TARGET_ABSENT"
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
    PENDING_OBSERVED = "PENDING_OBSERVED"


@dataclass(frozen=True, slots=True)
class TerminalReceipt:
    kind: TerminalCommandKind
    logical_identity: tuple[TerminalCommandKind, str]
    expected_store_id: str
    actual_store_id: str | None
    owner_session_id: str
    attempt_id: str
    conversation_id: ConversationId
    character_id: str
    turn_id: TurnId
    terminal_op_id: str
    terminal_state: TurnState
    terminal_at_us: int
    reason_code: str | None
    assistant_utf8_bytes: int | None
    context_sha256: str | None
    attempt_durability: AttemptDurability
    terminal_evidence: TerminalEvidence
    interpretation: TerminalInterpretation
    reason: TerminalReason
    stage: WriteStage
    failure: WriteFailureFacts | None = None


@dataclass(frozen=True, slots=True)
class TerminalObservation:
    parent: ParentObservation
    turn: TurnObservation


@dataclass(frozen=True, slots=True)
class TerminalResult:
    receipt: TerminalReceipt
    observation: TerminalObservation
