"""Volatile Turn lifecycle values, separate from storage and runtime authority."""

from dataclasses import dataclass, field
from enum import Enum

from app.models.conversation import ConversationId, TurnId, TurnState
from app.models.conversation_initial import InitialReceipt, InitialTurnCommand
from app.models.conversation_terminal import TerminalReceipt, TerminalTurnCommand
from app.models.storage_progress import TurnAttemptObservation


class Materialization(str, Enum):
    UNCONFIRMED = "UNCONFIRMED"
    CONFIRMED = "CONFIRMED"
    PROVEN_ABSENT = "PROVEN_ABSENT"


class PersistenceProgress(str, Enum):
    INITIAL = "INITIAL"
    SNAPSHOT = "SNAPSHOT"
    RESULT = "RESULT"
    TERMINAL = "TERMINAL"
    RETRY = "RETRY"
    RECONCILIATION = "RECONCILIATION"
    BLOCKED = "BLOCKED"
    RESOLVED = "RESOLVED"


class LogicalOutcome(str, Enum):
    UNRESOLVED = "UNRESOLVED"
    TERMINAL_COMMITTED = "TERMINAL_COMMITTED"
    NOT_MATERIALIZED = "NOT_MATERIALIZED"
    RESOLVED_BY_DISCARD = "RESOLVED_BY_DISCARD"


class PersistenceOperation(str, Enum):
    INITIAL = "INITIAL"
    TERMINAL = "TERMINAL"


class PersistenceBlock(str, Enum):
    STORAGE_GATE = "STORAGE_GATE"
    EVIDENCE_MISMATCH = "EVIDENCE_MISMATCH"
    SUBMISSION_FAILED = "SUBMISSION_FAILED"
    HANDOFF_FAILED = "HANDOFF_FAILED"
    SNAPSHOT_FAILED = "SNAPSHOT_FAILED"
    UNKNOWN = "UNKNOWN"
    WRITE_FAILED = "WRITE_FAILED"


class StopCause(str, Enum):
    ACTIVATION_FAILED = "activation_failed"
    ACTIVATION_REVOKED = "activation_revoked"
    USER_CANCELLED = "user_cancelled"
    SUPERSEDED = "superseded"
    CONVERSATION_SWITCHED = "conversation_switched"
    CHARACTER_SWITCHED = "character_switched"
    CONVERSATION_DELETED = "conversation_deleted"


class PreparationFailure(str, Enum):
    PROVIDER_ENTRY_REJECTED = "provider_entry_rejected"
    WORKER_ALLOCATION_FAILED = "worker_allocation_failed"
    WORKER_DISPATCH_FAILED = "worker_dispatch_failed"
    PREPARATION_FAILED = "preparation_failed"


class ProviderFailure(str, Enum):
    ERROR = "provider_error"
    INCOMPLETE = "provider_incomplete"
    INVALID = "provider_result_invalid"
    EMPTY = "provider_empty_result"


@dataclass(frozen=True, slots=True)
class TurnTicket:
    orchestration_session_id: str
    ticket_id: str
    store_id: str
    conversation_id: ConversationId
    character_id: str
    turn_id: TurnId


@dataclass(frozen=True, slots=True)
class TerminalDecision:
    state: TurnState
    reason_code: str | None
    terminal_op_id: str
    terminal_at_us: int
    assistant_utf8_bytes: int | None
    context_sha256: str | None


@dataclass(frozen=True, slots=True, eq=False)
class FinalReplyReceipt:
    """Body-free identity of one canonical accepted final handoff."""

    ticket: TurnTicket
    decision: TerminalDecision


@dataclass(frozen=True, slots=True, eq=False)
class AcceptedFinalReply:
    receipt: FinalReplyReceipt
    request_owner: object = field(repr=False)
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class TicketObservation:
    ticket: TurnTicket
    materialization: Materialization
    semantic: TerminalDecision | None
    progress: PersistenceProgress
    logical_outcome: LogicalOutcome
    retired: bool
    initial_receipts: tuple[InitialReceipt, ...]
    terminal_receipts: tuple[TerminalReceipt, ...]
    initial_additional_retries: int
    terminal_additional_retries: int
    block: PersistenceBlock | None
    physical_attempts: tuple[TurnAttemptObservation, ...]
    initial_reconciliation_receipts: tuple[InitialReceipt, ...]
    terminal_reconciliation_receipts: tuple[TerminalReceipt, ...]


@dataclass(frozen=True, slots=True)
class PersistenceObservation:
    new_admission_closed: bool
    unresolved_logical_tickets: int
    pending_physical_work: int
    pending_handoffs: int
    pending_private_retention: int
    retry_or_reconciliation_pending: bool
    storage_physically_closed: bool
    obligation_generation: int

    @property
    def drained(self) -> bool:
        """保存義務の close 前条件。physical close は別の責任。"""
        return (self.new_admission_closed and not self.unresolved_logical_tickets
                and not self.pending_physical_work and not self.pending_handoffs
                and not self.pending_private_retention and not self.retry_or_reconciliation_pending)

    @property
    def settled(self) -> bool:
        return self.drained and self.storage_physically_closed


@dataclass(frozen=True, slots=True)
class UnsavedTurnData:
    ticket: TurnTicket
    initial_command: InitialTurnCommand
    instructions: str


@dataclass(frozen=True, slots=True)
class UnsavedDataReceipt:
    owner_session_id: str
    ticket: TurnTicket


@dataclass(frozen=True, slots=True)
class RetainedTurnBody:
    """Private recovery projection; no write, discard or execution authority."""

    ticket: TurnTicket
    user_text: str = field(repr=False)
    assistant_text: str | None = field(repr=False)
    result_unknown: bool
    save_failed: bool
    retry_pending: bool
    initial_command: InitialTurnCommand | None = field(default=None, repr=False)
    terminal_command: TerminalTurnCommand | None = field(default=None, repr=False)
    request_id: str | None = field(default=None, repr=False)
    order: dict | None = field(default=None, repr=False)
