"""Body-free storage facts. Error categories are facts, never retry policy."""

from dataclasses import dataclass
from enum import Enum


class StorageEvidenceMismatch(ValueError):
    """Positive ownership/evidence contradiction, never a retryable fault."""


class ResultCollectionDenied(PermissionError):
    """Only the exact registered recipient may obtain a managed result."""


class WriteFailureCategory(str, Enum):
    BUSY = "BUSY"
    LOCKED = "LOCKED"
    OTHER_SQLITE = "OTHER_SQLITE"
    NON_SQLITE = "NON_SQLITE"
    UNCLASSIFIED = "UNCLASSIFIED"


@dataclass(frozen=True, slots=True)
class WriteFailureFacts:
    category: WriteFailureCategory
    sqlite_primary_code: int | None = None
    sqlite_extended_code: int | None = None


@dataclass(frozen=True, slots=True)
class TurnAttemptObservation:
    owner_session_id: str
    attempt_id: str
    logical_identity: tuple[object, object]
    transaction_settled: bool
    delivery_settled: bool
    receipt_handed_off: bool
    history_handed_off: bool
    private_retention_pending: bool
    retired: bool
    execution_pending: bool
    admission_pending: bool

    @property
    def complete(self) -> bool:
        return (self.transaction_settled and self.delivery_settled
                and self.receipt_handed_off and self.history_handed_off
                and self.retired and not self.private_retention_pending
                and not self.execution_pending and not self.admission_pending)


@dataclass(frozen=True, slots=True)
class StorageObservation:
    owner_session_id: str
    store_id: str | None
    write_admission_open: bool
    pending_physical_work: int
    pending_handoffs: int
    pending_private_retention: int
    physically_closed: bool
    generation: int
