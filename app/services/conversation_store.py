"""C1A storage ownership with typed create, initial and terminal writes.

Importing this module has no filesystem, Qt application, thread, or SQLite effect.
The control slot is ``parent(A)/.PuellaPartner.conversations.intent.v1``.  Its
JSON contains only type/version, attempt ID, canonical P, store ID and INTENT.
"""

from __future__ import annotations

from app.models.conversation_initial_v2 import INITIAL_COMMAND_TYPES

from concurrent.futures import Future
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass, field
from enum import Enum
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import sqlite3
from threading import Event, Lock, Thread, current_thread
from time import time_ns
from typing import Callable, TypeVar
from uuid import uuid4

from PySide6.QtCore import QCoreApplication, QEvent, QStandardPaths, QThread
from shiboken6 import isValid

from app.models.conversation import Conversation, ConversationId, ConversationState, PersistedTurn, Turn, TurnId, TurnState
from app.models.conversation_binding import (ConversationRead, ConversationHistoryRead,
                                             ConversationListRead, ConversationSummary)
from app.models.conversation_create import (
    AttemptDurability, AttemptState, CreateConversationCommand, CreateEvidence,
    CreateInterpretation, CreateReason, CreateReceipt, InvalidCreateCommand,
    ObservedState, WriteStage,
)
from app.models.conversation_initial import (
    InitialTurnCommand, InitialCommandKind, InitialEvidence, InitialHistoryInput,
    InitialInterpretation, InitialObservation, InitialReason, InitialReceipt,
    InitialResult, InvalidInitialCommand, ParentObservation, TurnObservation,
)
from app.models.conversation_terminal import (
    InvalidTerminalCommand, TerminalCommandKind, TerminalEvidence,
    TerminalInterpretation, TerminalObservation, TerminalReason, TerminalReceipt,
    TerminalResult, TerminalTurnCommand,
)
from app.models.storage_progress import (
    ResultCollectionDenied, StorageEvidenceMismatch, StorageObservation, TurnAttemptObservation,
    WriteFailureCategory, WriteFailureFacts,
)
from app.models.turn_evidence import (
    HistoryRequirement, history_requirement, validate_initial_history, validate_turn_receipt, validate_turn_result,
    validate_turn_result_agreement,
)
from app.services import conversation_schema_v2 as schema
from app.models.recovery import RecoveryAction, RecoveryResult, RecoverySubmission, StartupFailure, StartupStage
from app.models.conversation_rename import RenameCommand, RenameResult


_NO_DELIVERY = object()


def _startup_failure(exc, target):
    import errno
    if isinstance(exc, _AdmissionFailure) and exc.failure is not StartupFailure.UNKNOWN:
        return exc.failure
    cause = exc
    visited = set()
    while cause.__cause__ is not None and id(cause) not in visited:
        visited.add(id(cause))
        cause = cause.__cause__
    if isinstance(cause, OSError):
        if cause.errno in (errno.EACCES, errno.EPERM) or getattr(cause, "winerror", None) == 5:
            return StartupFailure.PERMISSION
        if cause.errno == errno.ENOSPC or getattr(cause, "winerror", None) in (39, 112):
            return StartupFailure.CAPACITY
        if cause.errno in (errno.EBUSY, errno.EAGAIN, errno.EIO):
            return StartupFailure.TRANSIENT
    if isinstance(cause, sqlite3.Error):
        numeric = getattr(cause, "sqlite_errorcode", None)
        code = numeric & 255 if type(numeric) is int else 0
        if code in (5, 6, 10): return StartupFailure.TRANSIENT
        if code in (8, 23): return StartupFailure.PERMISSION
        if code == 13: return StartupFailure.CAPACITY
        if code in (11, 26): return StartupFailure.CORRUPT
    if isinstance(exc, schema.StoreVerificationError):
        return getattr(exc, "failure", StartupFailure.SCHEMA)
    try:
        if target is not None and Path(target.intent).exists() and not Path(target.database).exists():
            return StartupFailure.MISSING_DATABASE
    except OSError:
        pass  # classification cannot create an unreturned startup obligation
    return StartupFailure.UNKNOWN


def _published_future_result(future):
    """Read standard Future publication without executing subclass accessors.

    Turn ingestion accepts the standard Future publication protocol: its
    original Condition and Future-owned state/result/exception slots. Adapters
    may override public query methods, but those methods are not evidence and
    are never called while a storage/ingestion lock is held. Replacing the
    synchronization primitive or these slots outside that protocol is invalid.
    Base queries plus the owned result slot also bypass __get_result overrides.
    """
    with future._condition:
        if Future.done(future) and not Future.cancelled(future) and future._exception is None:
            return future._result
        return _NO_DELIVERY


class StoragePhase(str, Enum):
    NOT_STARTED = "NOT_STARTED"
    STARTING = "STARTING"
    READY = "READY"
    INSPECTION = "INSPECTION"
    RECOVERY = "RECOVERY"
    UPGRADE_REQUIRED = "UPGRADE_REQUIRED"
    FAILED = "FAILED"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"


class Admission(str, Enum):
    NEW_STORE_ALLOWED = "NEW_STORE_ALLOWED"
    CURRENT_BOOTSTRAP_CONTINUES = "CURRENT_BOOTSTRAP_CONTINUES"
    EXISTING_STORE = "EXISTING_STORE"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    RECOVERY_BLOCKED = "RECOVERY_BLOCKED"


@dataclass(frozen=True, slots=True)
class StartResult:
    admission: Admission
    ready: bool
    detail: str
    stages: tuple[Admission, ...] = ()
    failure: StartupFailure = StartupFailure.NONE
    startup_stage: StartupStage = StartupStage.COMPLETE


class StorageClosedError(RuntimeError):
    pass


class _AdmissionFailure(Exception):
    def __init__(self, admission: Admission, detail: str, failure=StartupFailure.UNKNOWN):
        self.admission = admission
        self.detail = detail
        self.failure = failure
        super().__init__(detail)


@dataclass(frozen=True, slots=True)
class CreateSubmission:
    attempt_id: str
    future: Future[CreateReceipt]


class _CreateFuture(Future[CreateReceipt]):
    """A result is handed off only when a caller actually obtains the value."""

    def __init__(self, acknowledge: Callable[[], None]) -> None:
        super().__init__()
        self._acknowledge = acknowledge

    def result(self, timeout: float | None = None) -> CreateReceipt:
        receipt = super().result(timeout)
        self._acknowledge()
        return receipt


@dataclass(slots=True)
class _CreateAttempt:
    command: CreateConversationCommand
    future: Future[CreateReceipt]
    logical_identity: tuple[object, ConversationId]
    state: AttemptState = AttemptState.ADMITTED
    receipt: CreateReceipt | None = None
    retention_complete: bool = False
    # Diagnostic only: holding/publication failure is not delivery return proof.
    delivery_failure: CreateReason | None = None
    handed_off: bool = False


@dataclass(frozen=True, slots=True)
class InitialSubmission:
    attempt_id: str
    future: Future[InitialResult]


class _InitialFuture(Future[InitialResult]):
    def __init__(self, acknowledge: Callable[[InitialResult, object | None], None]) -> None:
        super().__init__()
        self._acknowledge = acknowledge

    def result(self, timeout: float | None = None, *, result_owner=None) -> InitialResult:
        value = super().result(timeout)
        self._acknowledge(value, result_owner)
        return value


@dataclass(slots=True)
class _InitialAttempt:
    command: InitialTurnCommand
    future: Future[InitialResult]
    logical_identity: tuple[InitialCommandKind, TurnId]
    state: AttemptState = AttemptState.ADMITTED
    result: InitialResult | None = None
    # Acquisition, auxiliary registration and delivery are independent duties.
    tracking_retained: bool = False
    retention_complete: bool = False
    # Diagnostic only: holding/publication failure is not delivery return proof.
    delivery_failure: InitialReason | None = None
    receipt_handed_off: bool = False
    history_handed_off: bool = False
    evidence_mismatch: bool = False
    # Authoritative storage rejection, never a queue/logical reservation.
    admission_rejected: bool = False


@dataclass(frozen=True, slots=True)
class TerminalSubmission:
    attempt_id: str
    future: Future[TerminalResult]


@dataclass(slots=True)
class TurnReconciliationSubmission:
    """Preallocated owner across inspection submission and lost API returns.

    Only a proven unaccepted submission may be redriven. The queue publishes
    acceptance before its accounting/notification can fail. A foreign adapter
    that cannot prove rejection leaves acceptance_uncertain set and retains
    its Future here before accepting any physical work.
    """

    prior_attempt_id: str
    result_owner: object | None = None
    # Positive provenance belongs to this exact obligation, not to a transient
    # registry lookup. Once established, never downgrade it on loss or repair
    # of storage evidence, or when redriving a mechanical submission failure.
    known_attempt: bool = field(default=False, kw_only=True)
    evidence_mismatch: bool = False
    future: Future | None = None
    attempt_id: str | None = None
    accepted: bool = False
    acceptance_uncertain: bool = False
    # Evidence ownership survives a cancelled delivery channel. Release only
    # after exact publication to the canonical Future or validated ingestion.
    pending_result: InitialResult | TerminalResult | None = None


class _TerminalFuture(Future[TerminalResult]):
    def __init__(self, acknowledge: Callable[[TerminalResult, object | None], None]) -> None:
        super().__init__()
        self._acknowledge = acknowledge

    def result(self, timeout: float | None = None, *, result_owner=None) -> TerminalResult:
        result = super().result(timeout)
        self._acknowledge(result, result_owner)
        return result


@dataclass(slots=True)
class _TerminalAttempt:
    command: TerminalTurnCommand
    future: Future[TerminalResult]
    logical_identity: tuple[TerminalCommandKind, str]
    state: AttemptState = AttemptState.ADMITTED
    result: TerminalResult | None = None
    tracking_retained: bool = False
    retention_complete: bool = False
    delivery_failure: TerminalReason | None = None
    handed_off: bool = False
    evidence_mismatch: bool = False
    admission_rejected: bool = False


@dataclass(slots=True)
class _WriteAdmission:
    # This exact owner is registered before any attempt/index/reservation is
    # changed. It survives failed rollback AND failed Future publication.
    attempt_id: str
    attempt: _CreateAttempt | _InitialAttempt | _TerminalAttempt
    attempts: dict
    by_logical: dict
    reservations: tuple[tuple[dict, object], ...]
    queue: _OwnedCommandQueue
    accepted: bool = False
    failure: BaseException | None = None
    cleanup_done: bool = False
    cleanup_failure: BaseException | None = None
    completion_active: bool = False
    completion_settled: bool = False
    completion_failure: BaseException | None = None


_RetiringAttempt = TypeVar("_RetiringAttempt", _CreateAttempt, _InitialAttempt, _TerminalAttempt)
_LogicalKey = TypeVar("_LogicalKey")


def _retire_attempt_locked(attempts: dict[str, _RetiringAttempt],
                           by_logical: dict[_LogicalKey, str],
                           attempt_id: str, logical_identity: _LogicalKey, *,
                           admission_rejected: bool = False) -> None:
    # Both registries are protected by the store lock. Logical key hashing /
    # equality can fail: finish that responsibility while the exact owner and
    # its result are still registered and retryable. A failure must not mark
    # the attempt RETIRED or discard its duplicate-admission reservation.
    attempt = attempts[attempt_id]
    if not attempt.retention_complete:
        raise RuntimeError("storage result retention is incomplete")
    if attempt.state is not AttemptState.DELIVERY_SETTLED:
        raise RuntimeError("storage delivery responsibility is still executing")
    if not admission_rejected and by_logical.get(logical_identity) != attempt_id:
        if type(attempt) is _InitialAttempt or type(attempt) is _TerminalAttempt:
            attempt.evidence_mismatch = True
        raise StorageEvidenceMismatch("storage logical identity ownership mismatch")
    if not admission_rejected:
        del by_logical[logical_identity]
    # Final removal uses an already registered exact str key in a built-in
    # dict: no allocation or user-defined hash/equality runs after index cleanup.
    del attempts[attempt_id]
    attempt.state = AttemptState.RETIRED


@dataclass(slots=True)
class _PrivateInitialHistory:
    # Allocated and registered before the job is accepted. The raw tuple is
    # assigned immediately on capture, before either public wrapper/result is
    # constructed. Only UNKNOWN needs this holder after result retention.
    raw_history: list[PersistedTurn] | tuple[PersistedTurn, ...] | None = None
    pending_row: tuple[object, ...] | None = None
    history: InitialHistoryInput | None = None
    result_handed_off: bool = False
    delivery_settled: bool = False
    physical_settled: bool = False


@dataclass(slots=True)
class _TurnTracking:
    # Volatile, body-free provenance and opaque recipient survive retirement. It never owns
    # a command, Future, result or history and cannot authorize execution.
    logical_identity: tuple[object, object]
    submission_returned: bool = False
    receipt_handed_off: bool = False
    history_handed_off: bool = True
    durability: AttemptDurability | None = None
    result_owner: object | None = None
    evidence_mismatch: bool = False
    admission_rejected: bool = False


@dataclass(frozen=True, slots=True)
class _TurnValidation:
    # Exact source/owner identities, independent of barrier bookkeeping.
    attempt: _InitialAttempt | _TerminalAttempt
    tracking: _TurnTracking
    result: InitialResult | TerminalResult
    future: Future
    published: object
    holder_future: Future
    holder_published: object


def _write_failure_facts(exc: BaseException) -> WriteFailureFacts:
    if not isinstance(exc, sqlite3.Error):
        return WriteFailureFacts(WriteFailureCategory.NON_SQLITE)
    code = getattr(exc, "sqlite_errorcode", None)
    if type(code) is not int or code < 0:
        return WriteFailureFacts(WriteFailureCategory.OTHER_SQLITE)
    primary = code & 0xff
    # SQLite's primary BUSY/LOCKED codes are 5/6. Python 3.10 does not
    # expose the SQLITE_* constants or sqlite_errorcode on native errors.
    category = {5: WriteFailureCategory.BUSY, 6: WriteFailureCategory.LOCKED}.get(
        primary, WriteFailureCategory.OTHER_SQLITE)
    return WriteFailureFacts(category, primary, code)


@dataclass(frozen=True, slots=True)
class _Target:
    app: Path
    conversations: Path
    database: Path
    anchor: Path
    intent: Path


def _production_app_root() -> Path:
    # The fixed application identity is independent of mutable Qt organization
    # and application metadata. On Windows this is the AppLocalDataLocation for
    # the fixed application name PuellaPartner with no organization prefix.
    root = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)
    if not root:
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "Qt app-data root unavailable")
    generic = Path(os.path.abspath(root))
    if os.name != "nt" or generic.name.casefold() != "local" or generic.parent.name.casefold() != "appdata":
        # Qt normally returns .../AppData/Local on Windows. Unexpected layout
        # must not silently select a different conversation store.
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "unexpected Qt app-data layout")
    return generic / "PuellaPartner"


def _reject_reparse_components(path: Path) -> None:
    """Reject aliases in every existing component, including junctions."""
    if os.name != "nt":
        return
    for component in (path, *path.parents):
        try:
            attributes = component.lstat().st_file_attributes
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "path identity unavailable") from exc
        if attributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "reparse alias in managed path")


def _resolve_target(app_root: Path) -> _Target:
    app = Path(os.path.abspath(app_root))
    if app.name.casefold() != "puellapartner":
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "canonical application name unavailable")
    _reject_reparse_components(app / "conversations" / "conversations.sqlite3")
    try:
        anchor = app.parent.resolve(strict=True)
    except OSError as exc:
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "canonical control anchor unavailable") from exc
    if not anchor.is_dir():
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "canonical control anchor unavailable")
    app = anchor / "PuellaPartner"
    # No listing of H or inspection of A here: first evidence discovery follows
    # successful exclusive ownership acquisition in _StorageThread.run().
    conversations = app / "conversations"
    database = conversations / "conversations.sqlite3"
    return _Target(app, conversations, database, anchor,
                   anchor / ".PuellaPartner.conversations.intent.v1")


_local_owner_lock = Lock()
_local_owners: set[str] = set()
# Keep the Python owner and QThread alive even if a caller drops its reference
# while a physical close is still unsettled.
_active_store_lock = Lock()
_active_stores: set[ConversationStore] = set()


class _ExclusiveOwner:
    """A process-local guard plus a cross-process Windows named mutex."""

    def __init__(self, target: _Target) -> None:
        self.key = str(target.database).casefold()
        self.handle: int | None = None
        self._local_acquired = False

    def acquire(self) -> None:
        with _local_owner_lock:
            if self.key in _local_owners:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "store already owned", StartupFailure.TRANSIENT)
            _local_owners.add(self.key)
            self._local_acquired = True
        try:
            if os.name != "nt":
                raise OSError("Windows owner primitive unavailable")
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
            kernel.CreateMutexW.restype = ctypes.c_void_p
            kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
            kernel.WaitForSingleObject.restype = ctypes.c_ulong
            kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
            kernel.CloseHandle.restype = ctypes.c_int
            # Global spans Windows logon sessions that can reach the same A/P.
            name = "Global\\PuellaPartner.Conversations." + sha256(self.key.encode("utf-8")).hexdigest()
            handle = kernel.CreateMutexW(None, 0, name)
            if not handle:
                raise OSError(ctypes.get_last_error(), "CreateMutexW")
            result = kernel.WaitForSingleObject(handle, 0)
            if result != 0:  # WAIT_TIMEOUT/WAIT_ABANDONED/WAIT_FAILED all fail closed.
                if result == 0x80:
                    kernel.ReleaseMutex(ctypes.c_void_p(handle))
                kernel.CloseHandle(ctypes.c_void_p(handle))
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "exclusive ownership unavailable", StartupFailure.TRANSIENT)
            self.handle = handle
        except BaseException:
            if self._local_acquired:
                with _local_owner_lock:
                    _local_owners.discard(self.key)
                self._local_acquired = False
            raise

    def check(self) -> None:
        if self.handle is None or not self._local_acquired or self.key not in _local_owners:
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "ownership lost")

    def release(self) -> None:
        if self.handle is not None:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.ReleaseMutex.argtypes = (ctypes.c_void_p,)
            kernel.ReleaseMutex.restype = ctypes.c_int
            kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
            kernel.CloseHandle.restype = ctypes.c_int
            if not kernel.ReleaseMutex(ctypes.c_void_p(self.handle)):
                raise RuntimeError("storage mutex release failed")
            kernel.CloseHandle(ctypes.c_void_p(self.handle))
            self.handle = None
        if self._local_acquired:
            with _local_owner_lock:
                _local_owners.discard(self.key)
            self._local_acquired = False


def _flush_directory(path: Path) -> None:
    """Flush the parent namespace after exclusive E creation (Windows)."""
    if os.name != "nt":
        raise OSError("directory durability primitive unavailable")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
                                   ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p)
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.FlushFileBuffers.argtypes = (ctypes.c_void_p,)
    kernel.FlushFileBuffers.restype = ctypes.c_int
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel.CloseHandle.restype = ctypes.c_int
    handle = kernel.CreateFileW(str(path), 0x40000000, 7, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_last_error(), "open control directory for flush")
    try:
        if not kernel.FlushFileBuffers(ctypes.c_void_p(handle)):
            raise OSError(ctypes.get_last_error(), "flush control directory")
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def _intent_bytes(target: _Target, attempt_id: str, store_id: str) -> bytes:
    return json.dumps({"type": "puella-conversation-bootstrap", "version": 1,
                       "bootstrap_attempt_id": attempt_id, "target": str(target.database),
                       "store_id": store_id, "phase": "INTENT"},
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


def _read_intent(target: _Target) -> dict[str, object]:
    try:
        raw = target.intent.read_bytes()
        record = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "intent unreadable or malformed") from exc
    keys = {"type", "version", "bootstrap_attempt_id", "target", "store_id", "phase"}
    if (not isinstance(record, dict) or set(record) != keys
            or record["type"] != "puella-conversation-bootstrap"
            or type(record["version"]) is not int or record["version"] != 1
            or record["phase"] != "INTENT" or record["target"] != str(target.database)
            or not isinstance(record["bootstrap_attempt_id"], str)
            or not re.fullmatch("[0-9a-f]{32}", record["bootstrap_attempt_id"])
            or not isinstance(record["store_id"], str)
            or not re.fullmatch("[0-9a-f]{32}", record["store_id"])):
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "intent target/format mismatch")
    if raw != _intent_bytes(target, record["bootstrap_attempt_id"], record["store_id"]):
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "intent serialization mismatch")
    return record


def _write_intent_exclusive(path: Path, body: bytes) -> None:
    with path.open("xb") as output:
        if output.write(body) != len(body):
            raise OSError("short intent write")
        output.flush()
        os.fsync(output.fileno())


def _publish_intent(target: _Target, attempt_id: str, store_id: str) -> None:
    body = _intent_bytes(target, attempt_id, store_id)
    try:
        _write_intent_exclusive(target.intent, body)
        _flush_directory(target.anchor)
        if target.intent.read_bytes() != body or _read_intent(target)["store_id"] != store_id:
            raise OSError("intent readback mismatch")
    except BaseException as exc:
        # Preserve a partial/existing control artifact for recovery inspection.
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "intent publication unverified") from exc


def _list(path: Path) -> tuple[Path, ...]:
    try:
        with os.scandir(path) as entries:
            return tuple(Path(entry.path) for entry in entries)
    except OSError as exc:
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "evidence enumeration failed") from exc


def _identity(path: Path) -> tuple[int, int]:
    try:
        _reject_reparse_components(path)
        stat = path.stat(follow_symlinks=False)
        return stat.st_dev, stat.st_ino
    except OSError as exc:
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "target identity unavailable") from exc


def _discover(target: _Target, unrelated: Callable[[Path], bool], *, created_c: bool = False, maintenance=None, skip_retention=False) -> Admission:
    """Enumerate known canonical control/store locations; unknown means blocked."""
    _reject_reparse_components(target.database)
    anchor_entries = _list(target.anchor)
    for entry in anchor_entries:
        if entry == target.intent:
            continue
        name = entry.name.casefold() if os.name == "nt" else entry.name
        namespace = ".puellapartner.conversations" if os.name == "nt" else ".PuellaPartner.conversations"
        if name.startswith(namespace + "."):
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "unexpected control evidence")
    intent_present = target.intent in anchor_entries
    if intent_present:
        _read_intent(target)
    app_present = target.app in anchor_entries
    if app_present:
        if not target.app.is_dir() or target.app.is_symlink():
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "application root ambiguous")
        for entry in _list(target.app):
            if entry == target.conversations:
                continue
            try:
                accepted = unrelated(entry)
            except BaseException as exc:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "unrelated data unclassifiable") from exc
            if not accepted:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "unknown application artifact")
    c_present = app_present and target.conversations in _list(target.app)
    if c_present:
        if not target.conversations.is_dir() or target.conversations.is_symlink():
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "conversation directory ambiguous")
        contents = _list(target.conversations)
        for entry in contents:
            if entry == target.conversations / "maintenance":
                from app.services.schema_maintenance import classify_inventory
                if not skip_retention:
                    classify_inventory(target.database, request=maintenance)
                continue
            if entry != target.database:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "recovery/journal/migration or unknown evidence")
        p_present = target.database in contents
        if p_present and (not target.database.is_file() or target.database.is_symlink()):
            raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "database target ambiguous")
        if created_c:
            if p_present or not intent_present:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "bootstrap target changed")
            return Admission.CURRENT_BOOTSTRAP_CONTINUES
        if p_present:
            return Admission.EXISTING_STORE
        return Admission.RECOVERY_REQUIRED
    if intent_present:
        return Admission.RECOVERY_REQUIRED
    return Admission.NEW_STORE_ALLOWED


def _inspection_header(target: _Target) -> None:
    """Reject WAL and ambiguous database images before any SQLite access."""
    try:
        with target.database.open("rb") as source:
            header = source.read(100)
    except OSError as exc:
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "inspection image unreadable") from exc
    if len(header) != 100 or header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "inspection image needs recovery or WAL")


def _connect(target: _Target, *, fresh: bool, writable_existing: bool = False,
             immutable_inspection: bool = False) -> sqlite3.Connection:
    if fresh:
        # Exclusive physical creation closes the recheck-to-connect race.
        descriptor = os.open(target.database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
    # mode=rw cannot create a missing P. Verification always uses mode=ro first.
    from urllib.parse import quote
    mode = "rw" if fresh or writable_existing else "ro"
    uri = "file:" + quote(target.database.as_posix(), safe="/:") + f"?mode={mode}"
    if immutable_inspection:
        uri += "&immutable=1"
    return sqlite3.connect(uri, uri=True, isolation_level=None, timeout=1.0)


def _check_existing_binding(target: _Target, owner: _ExclusiveOwner,
                            identities: tuple[tuple[int, int], ...],
                            intent_bytes: bytes, unrelated: Callable[[Path], bool], connection, store) -> None:
    owner.check()
    if (_resolve_target(target.app) != target
            or _discover(target, unrelated, skip_retention=True) is not Admission.EXISTING_STORE
            or tuple(_identity(path) for path in (target.anchor, target.app, target.conversations,
                                                   target.database, target.intent)) != identities
            or target.intent.read_bytes() != intent_bytes):
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "existing target binding changed")

    from app.services.schema_maintenance import database_registration, verify_required
    binding = database_registration(connection) if connection is not None else store._retention_binding
    if binding != store._retention_binding:
        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "database migration binding changed")
    try:
        retained = verify_required(target.database, binding)
    except Exception:
        if store.phase is StoragePhase.STARTING:
            raise
        store.latch_retention_fault()
        # Existing accepted writes retain their original transaction contract.
        # The latch closes new operations; it does not revoke committed data.
    else:
        store._retention_status = retained


def _history(connection: sqlite3.Connection, conversation_id: ConversationId,
             before_turn_seq: int) -> tuple[PersistedTurn, ...]:
    connection.execute("BEGIN")
    try:
        row = connection.execute(f"SELECT {schema._CONVERSATION_COLUMNS} FROM conversations WHERE conversation_id=?",
                                 (conversation_id.value,)).fetchone()
        if row is None:
            connection.commit()
            return ()
        state = schema._validate_conversation(connection, row)
        if state == "DELETED":
            connection.commit()
            return ()
        values = _history_rows(connection, conversation_id, min(before_turn_seq, row[8]))
        connection.commit()
        return values
    except BaseException:
        connection.rollback()
        raise


def _read_conversation(connection: sqlite3.Connection, conversation_id: ConversationId,
                       store_id: str, owner_session_id: str, read_id: str) -> ConversationRead:
    connection.execute("BEGIN")
    try:
        meta = connection.execute("SELECT singleton, format_tag, store_id, schema_version FROM store_meta").fetchall()
        if meta not in ([(1, schema.FORMAT_TAG, store_id, 1)], [(1, schema.FORMAT_TAG, store_id, 2)]):
            raise schema.StoreVerificationError("store identity changed")
        row = connection.execute(
            f"SELECT {schema._CONVERSATION_COLUMNS} FROM conversations WHERE conversation_id=?",
            (conversation_id.value,)).fetchone()
        conversation = None
        revision = None
        if row is not None:
            state = schema._validate_conversation(connection, row)
            conversation = Conversation(ConversationId(row[0]), row[1], ConversationState(state))
            revision = row[6]
        result = ConversationRead(store_id, owner_session_id, read_id, conversation_id,
                                  conversation, revision, row[2] if row is not None else None)
        connection.commit()
        return result
    except BaseException:
        connection.rollback()
        raise


_TURN_COLUMNS = ("turn_id, conversation_id, turn_seq, status, user_text, user_utf8_bytes, "
                 "assistant_text, assistant_utf8_bytes, accepted_at_us, terminal_at_us, "
                 "terminal_op_id, reason_code, context_policy_version, persona_sha256, context_sha256")


def _product_read(connection, job, store_id, owner_session_id):
    """Read one display snapshot on the storage thread; bounded history pages."""
    connection.execute("BEGIN")
    try:
        meta = connection.execute("SELECT singleton, format_tag, store_id, schema_version FROM store_meta").fetchall()
        if meta not in ([(1, schema.FORMAT_TAG, store_id, 1)], [(1, schema.FORMAT_TAG, store_id, 2)]):
            raise schema.StoreVerificationError("store identity changed")
        where = "character_id=?"
        parameters = (job.character_id,)
        if job.conversation_id is not None:
            where += " AND conversation_id=?"
            parameters += (job.conversation_id.value,)
        order = ("updated_at_us DESC, created_at_us DESC, conversation_id COLLATE BINARY ASC"
                 if job.submission.listing else "conversation_id")
        if job.submission.listing:
            where += " AND state='LIVE'"
        rows = connection.execute(f"SELECT {schema._CONVERSATION_COLUMNS} FROM conversations "
            f"WHERE {where} ORDER BY {order}", parameters).fetchall()
        catalogue = tuple(Conversation(ConversationId(row[0]), row[1],
            ConversationState(schema._validate_conversation(connection, row))) for row in rows)
        if job.submission.listing:
            result = ConversationListRead(store_id, owner_session_id, job.read_id, job.character_id,
                tuple(ConversationSummary(conversation, row[2], row[4], row[5], row[7])
                      for conversation, row in zip(catalogue, rows)))
        elif job.conversation_id is None:
            result = catalogue
        else:
            parent = next((row for row in rows if row[0] == job.conversation_id.value), None)
            if parent is None or parent[3] != "LIVE":
                raise schema.StoreVerificationError("history parent is absent or invalid")
            bodies = connection.execute(f"SELECT {_TURN_COLUMNS} FROM turns WHERE conversation_id=? "
                "AND turn_seq < ? ORDER BY turn_seq DESC LIMIT 101",
                (job.conversation_id.value, job.before_turn_seq)).fetchall()
            turns = []
            for body in reversed(bodies[:100]):
                schema.validate_turn(body)
                schema._require(body[1] == job.conversation_id.value and body[2] < parent[8],
                                "history parent/sequence")
                turns.append(PersistedTurn(Turn(TurnId(body[0]), job.conversation_id, body[2],
                                               TurnState(body[3])), body[4], body[6]))
            metadata = ConversationRead(store_id, owner_session_id, job.read_id, job.conversation_id,
                                        Conversation(job.conversation_id, job.character_id,
                                                     ConversationState.LIVE), parent[6], parent[2])
            result = ConversationHistoryRead(metadata, tuple(turns), len(bodies) > 100)
        connection.commit()
        return result
    except BaseException:
        connection.rollback()
        raise


def _history_rows(connection: sqlite3.Connection, conversation_id: ConversationId,
                  before_turn_seq: int,
                  capture: _PrivateInitialHistory | None = None) -> tuple[PersistedTurn, ...]:
    """Caller owns the read/write transaction and its original snapshot."""
    candidates = connection.execute(
        "SELECT turn_id, turn_seq FROM turns WHERE conversation_id=? AND status='SUCCEEDED' "
        "AND turn_seq < ? ORDER BY turn_seq DESC LIMIT 12",
        (conversation_id.value, before_turn_seq),
    ).fetchall()
    values: list[PersistedTurn] = []
    if capture is not None:
        capture.raw_history = values
    for tid, seq in reversed(candidates):
        if capture is not None:
            capture.pending_row = connection.execute(
                f"SELECT {_TURN_COLUMNS} FROM turns WHERE turn_id=?", (tid,)).fetchone()
            body = capture.pending_row
        else:
            body = connection.execute(f"SELECT {_TURN_COLUMNS} FROM turns WHERE turn_id=?", (tid,)).fetchone()
        if body is None:
            raise schema.StoreVerificationError("history candidate vanished")
        schema.validate_succeeded_turn(body, conversation_id.value, before_turn_seq)
        actual_tid, cid, actual_seq, _, user, _, assistant, *_ = body
        if actual_tid != tid or actual_seq != seq:
            raise schema.StoreVerificationError("untrustworthy history row")
        values.append(PersistedTurn(Turn(TurnId(tid), ConversationId(cid), seq, TurnState.SUCCEEDED),
                                    user, assistant))
        if capture is not None:
            capture.pending_row = None
    return tuple(values)


def _receipt(command: CreateConversationCommand, session_id: str, attempt_id: str,
             durability: AttemptDurability, evidence: CreateEvidence,
             interpretation: CreateInterpretation, observed: ObservedState,
             reason: CreateReason, stage: WriteStage,
             actual_store_id: str | None = None) -> CreateReceipt:
    return CreateReceipt(command.kind, command.logical_identity, command.expected_store_id,
                         actual_store_id, session_id, attempt_id, command.conversation_id,
                         command.character_id, command.created_at_us, durability, evidence,
                         interpretation, observed, reason, stage)


def _settle_rollback(connection: sqlite3.Connection) -> bool:
    try:
        if connection.in_transaction:
            connection.rollback()
        return not connection.in_transaction
    except BaseException:
        return False


@dataclass(slots=True)
class _CreateProgress:
    stage: WriteStage = WriteStage.PRECHECK
    actual_store_id: str | None = None

    def reach(self, stage: WriteStage) -> None:
        # A later error path may report only the furthest write boundary.
        if tuple(WriteStage).index(stage) > tuple(WriteStage).index(self.stage):
            self.stage = stage


def _execute_create(connection: sqlite3.Connection, command: CreateConversationCommand,
                     session_id: str, attempt_id: str,
                     verified_store_id: str, hook: Callable[[str], None],
                     settling: Callable[[], None],
                     progress: _CreateProgress) -> tuple[CreateReceipt, bool]:
    """Return a durable observation and whether ordinary queue execution must stop."""
    began = False
    inspecting_existing = True
    try:
        connection.execute("BEGIN IMMEDIATE")
        began = True
        progress.reach(WriteStage.TRANSACTION_ACTIVE)
        row = connection.execute("SELECT store_id FROM store_meta WHERE singleton=1").fetchone()
        if row is None or type(row[0]) is not str:
            raise schema.StoreVerificationError("store identity unavailable")
        if row[0] != verified_store_id:
            raise schema.StoreVerificationError("store identity changed")
        progress.actual_store_id = row[0]
        if progress.actual_store_id != command.expected_store_id:
            settling()
            if not _settle_rollback(connection):
                raise RuntimeError("store mismatch rollback unconfirmed")
            return (_receipt(command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
                             CreateEvidence.UNDETERMINED, CreateInterpretation.REJECTED,
                             ObservedState.NOT_OBSERVED, CreateReason.STORE_ID_MISMATCH,
                             progress.stage, progress.actual_store_id), False)
        row = connection.execute(
            f"SELECT {schema._CONVERSATION_COLUMNS} FROM conversations WHERE conversation_id=?",
            (command.conversation_id.value,),
        ).fetchone()
        if row is not None:
            state = ObservedState(schema._validate_conversation(connection, row))
            same = row[0] == command.conversation_id.value and row[1] == command.character_id \
                and type(row[4]) is int and row[4] == command.created_at_us
            settling()
            if not _settle_rollback(connection):
                raise RuntimeError("replay rollback unconfirmed")
            if same:
                return (_receipt(command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
                                 CreateEvidence.CONFIRMED, CreateInterpretation.EXACT_PRIOR_COMMIT,
                                 state, CreateReason.EXACT_REPLAY,
                                 progress.stage, progress.actual_store_id), False)
            return (_receipt(command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
                             CreateEvidence.IDENTITY_CONFLICT, CreateInterpretation.CONFLICT,
                             state, CreateReason.IDENTITY_CONFLICT,
                             progress.stage, progress.actual_store_id), False)
        inspecting_existing = False
        hook("before_create_insert")
        connection.execute(
            "INSERT INTO conversations (conversation_id, character_id, title, state, "
            "created_at_us, updated_at_us, revision, title_revision, next_turn_seq, "
            "deleted_at_us, last_rename_op_id, delete_op_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (command.conversation_id.value, command.character_id, "新しい会話", "LIVE",
             command.created_at_us, command.created_at_us, 1, 1, 1, None, None, None),
        )
        progress.reach(WriteStage.MUTATION_APPLIED)
        hook("before_create_commit")
        settling()
        progress.reach(WriteStage.COMMIT_ATTEMPTED)
        connection.commit()
        progress.reach(WriteStage.COMMIT_CONFIRMED)
        return (_receipt(command, session_id, attempt_id, AttemptDurability.COMMITTED,
                         CreateEvidence.CONFIRMED, CreateInterpretation.NEW_COMMIT,
                         ObservedState.LIVE, CreateReason.NEW_COMMIT,
                         progress.stage, progress.actual_store_id), False)
    except BaseException as exc:
        if progress.stage is WriteStage.COMMIT_CONFIRMED:
            return (_receipt(command, session_id, attempt_id, AttemptDurability.COMMITTED,
                             CreateEvidence.CONFIRMED, CreateInterpretation.NEW_COMMIT,
                             ObservedState.LIVE, CreateReason.NEW_COMMIT,
                             progress.stage, progress.actual_store_id), True)
        if progress.stage is WriteStage.COMMIT_ATTEMPTED:
            # Inactive or unreadable transaction state cannot establish whether
            # SQLite committed before the API raised. Only an observed active
            # transaction followed by a completed rollback proves noncommit.
            try:
                active_transaction = connection.in_transaction
            except BaseException:
                active_transaction = None
            if active_transaction is not True:
                return (_receipt(command, session_id, attempt_id, AttemptDurability.UNKNOWN,
                                 CreateEvidence.UNDETERMINED, CreateInterpretation.UNRESOLVED,
                                 ObservedState.NOT_OBSERVED, CreateReason.COMMIT_UNKNOWN,
                                 progress.stage, progress.actual_store_id), True)
        settling()
        rollback_proven = _settle_rollback(connection)
        if not rollback_proven:
            return (_receipt(command, session_id, attempt_id, AttemptDurability.UNKNOWN,
                             CreateEvidence.UNDETERMINED, CreateInterpretation.UNRESOLVED,
                             ObservedState.NOT_OBSERVED, CreateReason.PHYSICAL_SETTLEMENT_FAILED,
                             progress.stage, progress.actual_store_id), True)
        if isinstance(exc, schema.StoreVerificationError) or (began and inspecting_existing):
            return (_receipt(command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
                             CreateEvidence.UNDETERMINED, CreateInterpretation.UNRESOLVED,
                             ObservedState.NOT_OBSERVED, CreateReason.RECOVERY_REQUIRED,
                             progress.stage, progress.actual_store_id), True)
        # A failed BEGIN with no transaction or a confirmed rollback is noncommit.
        return (_receipt(command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
                         CreateEvidence.UNDETERMINED, CreateInterpretation.REJECTED,
                         ObservedState.NOT_OBSERVED, CreateReason.SQLITE_PROVEN_NONCOMMIT,
                         progress.stage, progress.actual_store_id), False)


def _inspect_create(connection: sqlite3.Connection, command: CreateConversationCommand,
                    session_id: str, attempt_id: str, verified_store_id: str) -> CreateReceipt:
    """Read a verified store without mutation; never revise the old UNKNOWN receipt."""
    connection.execute("BEGIN")
    try:
        actual = connection.execute("SELECT store_id FROM store_meta WHERE singleton=1").fetchone()
        if actual != (verified_store_id,) or actual[0] != command.expected_store_id:
            raise schema.StoreVerificationError("reconciliation store identity")
        row = connection.execute(
            f"SELECT {schema._CONVERSATION_COLUMNS} FROM conversations WHERE conversation_id=?",
            (command.conversation_id.value,),
        ).fetchone()
        if row is None:
            result = _receipt(command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
                              CreateEvidence.ABSENT_AT_OBSERVATION,
                              CreateInterpretation.ABSENCE_CONFIRMED, ObservedState.ABSENT,
                              CreateReason.ABSENCE_CONFIRMED, WriteStage.PRECHECK, verified_store_id)
        else:
            state = ObservedState(schema._validate_conversation(connection, row))
            same = row[1] == command.character_id and type(row[4]) is int \
                and row[4] == command.created_at_us
            result = _receipt(command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
                              CreateEvidence.CONFIRMED if same else CreateEvidence.IDENTITY_CONFLICT,
                              CreateInterpretation.EXACT_PRIOR_COMMIT if same else CreateInterpretation.CONFLICT,
                              state, CreateReason.EXACT_REPLAY if same else CreateReason.IDENTITY_CONFLICT,
                              WriteStage.PRECHECK, verified_store_id)
        connection.rollback()
        return result
    except BaseException:
        _settle_rollback(connection)
        raise


def _initial_result(command: InitialTurnCommand, session_id: str, attempt_id: str,
                    durability: AttemptDurability, evidence: InitialEvidence,
                    interpretation: InitialInterpretation, reason: InitialReason,
                    stage: WriteStage, *, actual_store_id: str | None = None,
                    parent: ParentObservation = ParentObservation.NOT_OBSERVED,
                    turn: TurnObservation = TurnObservation.NOT_OBSERVED,
                    seq: int | None = None,
                    history: InitialHistoryInput | None = None,
                    failure: WriteFailureFacts | None = None) -> InitialResult:
    receipt = InitialReceipt(
        command.kind, command.logical_identity, command.expected_store_id,
        actual_store_id, session_id, attempt_id, command.conversation_id,
        command.character_id, command.turn_id, command.accepted_at_us,
        command.user_utf8_bytes, command.context_policy_version,
        command.persona_sha256, seq, seq - 1 if seq is not None else None,
        durability, evidence, interpretation, reason, stage, failure,
    )
    return InitialResult(receipt, InitialObservation(parent, turn), history)


@dataclass(slots=True)
class _InitialProgress:
    private_history: _PrivateInitialHistory
    stage: WriteStage = WriteStage.PRECHECK
    actual_store_id: str | None = None
    prepared_result: InitialResult | None = None
    # The active job owns every acquired result before any fallible helper.
    # prepared_result alone protects only a newly confirmed COMMIT.
    acquired_result: InitialResult | None = None
    captured_history: InitialHistoryInput | None = None
    order_evidence: dict | None = None

    def reach(self, stage: WriteStage) -> None:
        if tuple(WriteStage).index(stage) > tuple(WriteStage).index(self.stage):
            self.stage = stage


class _InitialRejection(Exception):
    def __init__(self, reason: InitialReason, parent: ParentObservation,
                 turn: TurnObservation = TurnObservation.ABSENT):
        self.reason, self.parent, self.turn = reason, parent, turn


def _validated_turn(row: tuple[object, ...], parent: tuple[object, ...]) -> TurnObservation:
    """Validate a durable Turn before any replay/conflict classification."""
    tid, cid, seq, status, user, user_bytes, assistant, assistant_bytes, accepted, terminal, op, reason, policy, persona, context = row
    if (type(tid) is not str or re.fullmatch(r"[0-9a-f]{32}", tid) is None
            or cid != parent[0] or type(seq) is not int or not 1 <= seq < parent[8]
            or type(user) is not str or not user or type(user_bytes) is not int
            or type(accepted) is not int or not 0 <= accepted <= 2**63 - 1
            or policy not in ("recent-pairs-v1", "recent-pairs-v2") or type(persona) is not str
            or re.fullmatch(r"[0-9a-f]{64}", persona) is None
            or (context is not None and (type(context) is not str or re.fullmatch(r"[0-9a-f]{64}", context) is None))):
        raise schema.StoreVerificationError("turn identity/domain")
    try:
        if len(user.encode("utf-8")) != user_bytes:
            raise schema.StoreVerificationError("turn user bytes")
        state = TurnObservation(status)
        if state is TurnObservation.SUCCEEDED:
            if (type(assistant) is not str or not assistant or type(assistant_bytes) is not int
                    or len(assistant.encode("utf-8")) != assistant_bytes or reason is not None):
                raise schema.StoreVerificationError("turn assistant")
        elif assistant is not None or assistant_bytes is not None:
            raise schema.StoreVerificationError("non-success assistant")
    except (UnicodeEncodeError, ValueError) as exc:
        raise schema.StoreVerificationError("turn text/state") from exc
    if state is TurnObservation.PENDING:
        if terminal is not None or op is not None or reason is not None:
            raise schema.StoreVerificationError("pending terminal fields")
    elif (type(terminal) is not int or terminal < accepted or type(op) is not str
          or re.fullmatch(r"[0-9a-f]{32}", op) is None
          or (reason is not None if state is TurnObservation.SUCCEEDED
              else reason not in schema.REASON_CODES.get(status, ()))):
        raise schema.StoreVerificationError("terminal fields")
    return state


def _initial_snapshot(connection: sqlite3.Connection, command: InitialTurnCommand | TerminalTurnCommand,
                      verified_store_id: str) -> tuple[tuple[object, ...] | None,
                                                       tuple[object, ...] | None,
                                                       ParentObservation, TurnObservation]:
    actual = connection.execute("SELECT store_id FROM store_meta WHERE singleton=1").fetchone()
    if actual != (verified_store_id,):
        raise schema.StoreVerificationError("store identity changed")
    parent = connection.execute(
        f"SELECT {schema._CONVERSATION_COLUMNS} FROM conversations WHERE conversation_id=?",
        (command.conversation_id.value,),
    ).fetchone()
    parent_state = ParentObservation.ABSENT if parent is None else ParentObservation(
        schema._validate_conversation(connection, parent))
    # TurnId is store-wide; never scope this query to the requested parent.
    turn = connection.execute(f"SELECT {_TURN_COLUMNS} FROM turns WHERE turn_id=?",
                              (command.turn_id.value,)).fetchone()
    turn_state = TurnObservation.ABSENT
    if turn is not None:
        owning_parent = parent if parent is not None and parent[0] == turn[1] else connection.execute(
            f"SELECT {schema._CONVERSATION_COLUMNS} FROM conversations WHERE conversation_id=?",
            (turn[1],),
        ).fetchone()
        if owning_parent is None:
            raise schema.StoreVerificationError("Turn parent missing")
        schema._validate_conversation(connection, owning_parent)
        turn_state = _validated_turn(turn, owning_parent)
    return parent, turn, parent_state, turn_state


def _classify_initial(connection: sqlite3.Connection, command: InitialTurnCommand,
                      session_id: str, attempt_id: str, verified_store_id: str,
                      stage: WriteStage, *, reconciliation: bool = False) -> InitialResult | None:
    parent, turn, parent_state, turn_state = _initial_snapshot(connection, command, verified_store_id)
    if turn is not None:
        same = (turn[0] == command.turn_id.value and turn[1] == command.conversation_id.value
                and parent is not None and parent[1] == command.character_id
                and turn[8] == command.accepted_at_us and turn[4] == command.user_text
                and turn[5] == command.user_utf8_bytes
                and turn[12] == command.context_policy_version and turn[13] == command.persona_sha256)
        return _initial_result(
            command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
            InitialEvidence.CONFIRMED if same else InitialEvidence.IDENTITY_CONFLICT,
            InitialInterpretation.EXACT_PRIOR_COMMIT if same else InitialInterpretation.CONFLICT,
            InitialReason.EXACT_REPLAY if same else InitialReason.INITIAL_PAYLOAD_CONFLICT,
            stage, actual_store_id=verified_store_id, parent=parent_state, turn=turn_state,
            seq=turn[2] if same else None,
        )
    if parent_state is ParentObservation.ABSENT:
        reason = InitialReason.PARENT_ABSENT
    elif parent[1] != command.character_id:
        reason = InitialReason.OWNER_MISMATCH
    elif parent_state is ParentObservation.DELETED:
        reason = InitialReason.PARENT_DELETED
    elif reconciliation:
        return _initial_result(
            command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
            InitialEvidence.ABSENT_AT_OBSERVATION, InitialInterpretation.ABSENCE_CONFIRMED,
            InitialReason.ABSENCE_CONFIRMED, stage, actual_store_id=verified_store_id,
            parent=parent_state, turn=turn_state,
        )
    else:
        return None
    return _initial_result(
        command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
        InitialEvidence.UNDETERMINED, InitialInterpretation.REJECTED, reason, stage,
        actual_store_id=verified_store_id, parent=parent_state, turn=turn_state,
    )


def _execute_initial(connection: sqlite3.Connection, command: InitialTurnCommand,
                     session_id: str, attempt_id: str, verified_store_id: str,
                     hook: Callable[[str], None], settling: Callable[[], None],
                     progress: _InitialProgress, *, recovery_guard=None) -> tuple[InitialResult, bool]:
    began = False
    inspecting = True
    try:
        connection.execute("BEGIN IMMEDIATE")
        began = True
        progress.reach(WriteStage.TRANSACTION_ACTIVE)
        actual = connection.execute("SELECT store_id FROM store_meta WHERE singleton=1").fetchone()
        if actual is not None and len(actual) == 1 and type(actual[0]) is str:
            progress.actual_store_id = actual[0]
        if actual != (verified_store_id,):
            raise schema.StoreVerificationError("store identity changed")
        if actual[0] != command.expected_store_id:
            raise _InitialRejection(InitialReason.STORE_ID_MISMATCH, ParentObservation.NOT_OBSERVED,
                                    TurnObservation.NOT_OBSERVED)
        classified = _classify_initial(connection, command, session_id, attempt_id,
                                       verified_store_id, progress.stage)
        if classified is not None:
            settling()
            if not _settle_rollback(connection):
                raise RuntimeError("initial classification rollback unconfirmed")
            return classified, False
        inspecting = False
        parent = connection.execute(
            f"SELECT {schema._CONVERSATION_COLUMNS} FROM conversations WHERE conversation_id=?",
            (command.conversation_id.value,),
        ).fetchone()
        assert parent is not None
        seq, revision = parent[8], parent[6]
        if recovery_guard is not None:
            recovery_guard(connection)
        from app.services.recovery_sql import capture_order
        progress.order_evidence = capture_order(connection, command.conversation_id.value, revision, seq)
        if type(seq) is not int or not 1 <= seq <= 2**63 - 1:
            raise schema.StoreVerificationError("next sequence domain")
        if seq == 2**63 - 1:
            raise _InitialRejection(InitialReason.SEQ_EXHAUSTED, ParentObservation.LIVE)
        if type(revision) is not int or not 1 <= revision <= 2**63 - 1:
            raise schema.StoreVerificationError("revision domain")
        if revision == 2**63 - 1:
            raise _InitialRejection(InitialReason.REVISION_EXHAUSTED, ParentObservation.LIVE)
        hook("before_initial_insert")
        now = time_ns() // 1000
        if type(now) is not int or not 0 <= now <= 2**63 - 1:
            raise _InitialRejection(InitialReason.MUTATION_CLOCK_INVALID, ParentObservation.LIVE)
        connection.execute(
            "INSERT INTO turns (turn_id, conversation_id, turn_seq, status, user_text, "
            "user_utf8_bytes, assistant_text, assistant_utf8_bytes, accepted_at_us, terminal_at_us, "
            "terminal_op_id, reason_code, context_policy_version, persona_sha256, context_sha256) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (command.turn_id.value, command.conversation_id.value, seq, "PENDING",
             command.user_text, command.user_utf8_bytes, None, None, command.accepted_at_us,
             None, None, None, command.context_policy_version, command.persona_sha256, None),
        )
        progress.reach(WriteStage.MUTATION_APPLIED)
        changed = connection.execute(
            "UPDATE conversations SET next_turn_seq=?, revision=?, updated_at_us=? "
            "WHERE conversation_id=? AND state='LIVE' AND character_id=? AND next_turn_seq=? AND revision=?",
            (seq + 1, revision + 1, max(parent[5], now), command.conversation_id.value,
             command.character_id, seq, revision),
        )
        if changed.rowcount != 1:
            raise schema.StoreVerificationError("parent changed during initial write")
        hook("before_initial_history")
        progress.private_history.raw_history = _history_rows(
            connection, command.conversation_id, seq, progress.private_history)
        progress.captured_history = InitialHistoryInput(
            verified_store_id, command.conversation_id, command.character_id,
            command.turn_id, attempt_id, seq, seq - 1, revision + 1,
            command.context_policy_version, command.persona_sha256,
            progress.private_history.raw_history,
        )
        progress.private_history.history = progress.captured_history
        progress.private_history.raw_history = None
        progress.private_history.pending_row = None
        # Reserve the complete immutable result before the transaction can
        # commit. The attempt holder already exists from admission.
        progress.prepared_result = _initial_result(
            command, session_id, attempt_id, AttemptDurability.COMMITTED,
            InitialEvidence.CONFIRMED, InitialInterpretation.NEW_COMMIT,
            InitialReason.NEW_COMMIT, WriteStage.COMMIT_CONFIRMED,
            actual_store_id=verified_store_id, parent=ParentObservation.LIVE,
            turn=TurnObservation.PENDING, seq=seq, history=progress.captured_history,
        )
        hook("before_initial_commit")
        settling()
        progress.reach(WriteStage.COMMIT_ATTEMPTED)
        connection.commit()
        progress.stage = WriteStage.COMMIT_CONFIRMED
        return progress.prepared_result, False
    except _InitialRejection as rejected:
        settling()
        if not _settle_rollback(connection):
            return _initial_result(command, session_id, attempt_id, AttemptDurability.UNKNOWN,
                                   InitialEvidence.UNDETERMINED, InitialInterpretation.UNRESOLVED,
                                   InitialReason.PHYSICAL_SETTLEMENT_FAILED, progress.stage,
                                   actual_store_id=progress.actual_store_id), True
        return _initial_result(command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
                               InitialEvidence.UNDETERMINED, InitialInterpretation.REJECTED,
                               rejected.reason, progress.stage,
                               actual_store_id=progress.actual_store_id,
                               parent=rejected.parent, turn=rejected.turn), False
    except BaseException as exc:
        if progress.stage is WriteStage.COMMIT_CONFIRMED:
            assert progress.prepared_result is not None
            return progress.prepared_result, True
        if progress.stage is WriteStage.COMMIT_ATTEMPTED:
            try:
                active = connection.in_transaction
            except BaseException:
                active = None
            if active is not True:
                return _initial_result(command, session_id, attempt_id, AttemptDurability.UNKNOWN,
                                       InitialEvidence.UNDETERMINED, InitialInterpretation.UNRESOLVED,
                                       InitialReason.COMMIT_UNKNOWN, progress.stage,
                                       actual_store_id=progress.actual_store_id,
                                       failure=_write_failure_facts(exc)), True
        settling()
        proven = _settle_rollback(connection)
        if not proven:
            return _initial_result(command, session_id, attempt_id, AttemptDurability.UNKNOWN,
                                   InitialEvidence.UNDETERMINED, InitialInterpretation.UNRESOLVED,
                                   InitialReason.PHYSICAL_SETTLEMENT_FAILED, progress.stage,
                                   actual_store_id=progress.actual_store_id,
                                   failure=_write_failure_facts(exc)), True
        reason = (InitialReason.RECOVERY_REQUIRED if isinstance(exc, schema.StoreVerificationError)
                  or (began and inspecting) else InitialReason.SQLITE_PROVEN_NONCOMMIT)
        return _initial_result(command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
                               InitialEvidence.UNDETERMINED,
                               InitialInterpretation.UNRESOLVED if reason is InitialReason.RECOVERY_REQUIRED
                               else InitialInterpretation.REJECTED, reason, progress.stage,
                               actual_store_id=progress.actual_store_id,
                               failure=_write_failure_facts(exc)), reason is InitialReason.RECOVERY_REQUIRED


def _inspect_initial(connection: sqlite3.Connection, command: InitialTurnCommand,
                     session_id: str, attempt_id: str, verified_store_id: str) -> InitialResult:
    connection.execute("BEGIN")
    try:
        result = _classify_initial(connection, command, session_id, attempt_id,
                                   verified_store_id, WriteStage.PRECHECK, reconciliation=True)
        assert result is not None
        connection.rollback()
        return result
    except BaseException:
        _settle_rollback(connection)
        raise


def _terminal_result(command: TerminalTurnCommand, session_id: str, attempt_id: str,
                     durability: AttemptDurability, evidence: TerminalEvidence,
                     interpretation: TerminalInterpretation, reason: TerminalReason,
                     stage: WriteStage, *, actual_store_id: str | None = None,
                     parent: ParentObservation = ParentObservation.NOT_OBSERVED,
                     turn: TurnObservation = TurnObservation.NOT_OBSERVED,
                     failure: WriteFailureFacts | None = None) -> TerminalResult:
    return TerminalResult(TerminalReceipt(
        command.kind, command.logical_identity, command.expected_store_id,
        actual_store_id, session_id, attempt_id, command.conversation_id,
        command.character_id, command.turn_id, command.terminal_op_id,
        command.terminal_state, command.terminal_at_us, command.reason_code,
        command.assistant_utf8_bytes, command.context_sha256, durability, evidence,
        interpretation, reason, stage, failure), TerminalObservation(parent, turn))


@dataclass(slots=True)
class _TerminalProgress:
    stage: WriteStage = WriteStage.PRECHECK
    actual_store_id: str | None = None
    prepared_result: TerminalResult | None = None
    acquired_result: TerminalResult | None = None

    def reach(self, stage: WriteStage) -> None:
        if tuple(WriteStage).index(stage) > tuple(WriteStage).index(self.stage):
            self.stage = stage


class _TerminalRejection(Exception):
    def __init__(self, reason: TerminalReason, parent: ParentObservation,
                 turn: TurnObservation):
        self.reason, self.parent, self.turn = reason, parent, turn


def _classify_terminal(connection: sqlite3.Connection, command: TerminalTurnCommand,
                       session_id: str, attempt_id: str, verified_store_id: str,
                       stage: WriteStage, *, reconciliation: bool = False
                       ) -> tuple[TerminalResult | None, tuple | None, tuple | None]:
    parent, turn, parent_state, turn_state = _initial_snapshot(connection, command, verified_store_id)
    # Validate a store-wide operation binding independently of the requested
    # target. A malformed bound row is recovery, never an ordinary conflict.
    bound = connection.execute(f"SELECT {_TURN_COLUMNS} FROM turns WHERE terminal_op_id=?",
                               (command.terminal_op_id,)).fetchone()
    bound_parent = None
    if bound is not None:
        bound_parent = connection.execute(
            f"SELECT {schema._CONVERSATION_COLUMNS} FROM conversations WHERE conversation_id=?",
            (bound[1],)).fetchone()
        if bound_parent is None:
            raise schema.StoreVerificationError("terminal operation parent missing")
        schema._validate_conversation(connection, bound_parent)
        _validated_turn(bound, bound_parent)

    def result(evidence: TerminalEvidence, interpretation: TerminalInterpretation,
               reason: TerminalReason) -> tuple[TerminalResult, tuple | None, tuple | None]:
        return (_terminal_result(command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
                                 evidence, interpretation, reason, stage,
                                 actual_store_id=verified_store_id, parent=parent_state,
                                 turn=turn_state), parent, turn)

    if bound is not None and (bound[0] != command.turn_id.value
            or bound[1] != command.conversation_id.value or bound_parent[1] != command.character_id):
        return result(TerminalEvidence.OPERATION_CONFLICT, TerminalInterpretation.CONFLICT,
                      TerminalReason.TERMINAL_OP_TARGET_CONFLICT)
    if parent is None:
        return result(TerminalEvidence.UNDETERMINED, TerminalInterpretation.REJECTED,
                      TerminalReason.PARENT_ABSENT)
    if parent[1] != command.character_id or (turn is not None and turn[1] != parent[0]):
        return result(TerminalEvidence.UNDETERMINED, TerminalInterpretation.REJECTED,
                      TerminalReason.OWNER_MISMATCH)
    if parent_state is ParentObservation.DELETED:
        return result(TerminalEvidence.UNDETERMINED, TerminalInterpretation.REJECTED,
                      TerminalReason.PARENT_DELETED)
    if turn is None:
        return result(TerminalEvidence.ABSENT_AT_OBSERVATION if reconciliation else TerminalEvidence.UNDETERMINED,
                      TerminalInterpretation.ABSENCE_CONFIRMED if reconciliation else TerminalInterpretation.REJECTED,
                      TerminalReason.ABSENCE_CONFIRMED if reconciliation else TerminalReason.TARGET_ABSENT)
    if turn_state is not TurnObservation.PENDING:
        if turn[10] != command.terminal_op_id:
            return result(TerminalEvidence.OPERATION_CONFLICT, TerminalInterpretation.CONFLICT,
                          TerminalReason.TERMINAL_DECISION_CONFLICT)
        same = (turn[3] == command.terminal_state.value and turn[9] == command.terminal_at_us
                and turn[11] == command.reason_code and turn[6] == command.assistant_text
                and turn[7] == command.assistant_utf8_bytes and turn[14] == command.context_sha256)
        return result(TerminalEvidence.CONFIRMED if same else TerminalEvidence.OPERATION_CONFLICT,
                      TerminalInterpretation.EXACT_PRIOR_COMMIT if same else TerminalInterpretation.CONFLICT,
                      TerminalReason.EXACT_REPLAY if same else TerminalReason.TERMINAL_PAYLOAD_CONFLICT)
    if reconciliation:
        return result(TerminalEvidence.PENDING_AT_OBSERVATION, TerminalInterpretation.PENDING_OBSERVED,
                      TerminalReason.PENDING_OBSERVED)
    return None, parent, turn


def _execute_terminal(connection: sqlite3.Connection, command: TerminalTurnCommand,
                      session_id: str, attempt_id: str, verified_store_id: str,
                      hook: Callable[[str], None], settling: Callable[[], None],
                      progress: _TerminalProgress, *, recovery_guard=None) -> tuple[TerminalResult, bool]:
    began, inspecting = False, True
    try:
        connection.execute("BEGIN IMMEDIATE")
        began = True
        progress.reach(WriteStage.TRANSACTION_ACTIVE)
        actual = connection.execute("SELECT store_id FROM store_meta WHERE singleton=1").fetchone()
        if actual is not None and len(actual) == 1 and type(actual[0]) is str:
            progress.actual_store_id = actual[0]
        if actual != (verified_store_id,):
            raise schema.StoreVerificationError("store identity changed")
        if actual[0] != command.expected_store_id:
            raise _TerminalRejection(TerminalReason.STORE_ID_MISMATCH, ParentObservation.NOT_OBSERVED,
                                     TurnObservation.NOT_OBSERVED)
        if recovery_guard is not None:
            recovery_guard(connection)
        classified, parent, turn = _classify_terminal(
            connection, command, session_id, attempt_id, verified_store_id, progress.stage)
        if classified is not None:
            settling()
            if not _settle_rollback(connection):
                raise RuntimeError("terminal classification rollback unconfirmed")
            return classified, False
        assert parent is not None and turn is not None
        inspecting = False
        if (command.terminal_at_us < turn[8]
                or (turn[14] is not None and command.context_sha256 != turn[14])
                or (command.terminal_state in (TurnState.SUCCEEDED, TurnState.FAILED)
                    and command.context_sha256 is None)):
            raise _TerminalRejection(TerminalReason.INVALID_COMMAND, ParentObservation.LIVE,
                                     TurnObservation.PENDING)
        revision = parent[6]
        if type(revision) is not int or not 1 <= revision <= 2**63 - 1:
            raise schema.StoreVerificationError("revision domain")
        if revision == 2**63 - 1:
            raise _TerminalRejection(TerminalReason.REVISION_EXHAUSTED, ParentObservation.LIVE,
                                     TurnObservation.PENDING)
        hook("before_terminal_update")
        now = time_ns() // 1000
        if type(now) is not int or not 0 <= now <= 2**63 - 1:
            raise _TerminalRejection(TerminalReason.MUTATION_CLOCK_INVALID, ParentObservation.LIVE,
                                     TurnObservation.PENDING)
        changed = connection.execute(
            "UPDATE turns SET status=?, assistant_text=?, assistant_utf8_bytes=?, terminal_at_us=?, "
            "terminal_op_id=?, reason_code=?, context_sha256=? "
            "WHERE turn_id=? AND conversation_id=? AND status='PENDING'",
            (command.terminal_state.value, command.assistant_text, command.assistant_utf8_bytes,
             command.terminal_at_us, command.terminal_op_id, command.reason_code, command.context_sha256,
             command.turn_id.value, command.conversation_id.value))
        progress.reach(WriteStage.MUTATION_APPLIED)
        if changed.rowcount != 1:
            raise schema.StoreVerificationError("terminal target changed")
        hook("before_terminal_parent_update")
        changed = connection.execute(
            "UPDATE conversations SET revision=?, updated_at_us=? "
            "WHERE conversation_id=? AND character_id=? AND state='LIVE' AND revision=?",
            (revision + 1, max(parent[5], now), command.conversation_id.value,
             command.character_id, revision))
        if changed.rowcount != 1:
            raise schema.StoreVerificationError("parent changed during terminal write")
        # Reserve the complete success value before COMMIT. No allocation after
        # a confirmed commit may lose its durable evidence.
        progress.prepared_result = _terminal_result(
            command, session_id, attempt_id, AttemptDurability.COMMITTED, TerminalEvidence.CONFIRMED,
            TerminalInterpretation.NEW_COMMIT, TerminalReason.NEW_COMMIT, WriteStage.COMMIT_CONFIRMED,
            actual_store_id=verified_store_id, parent=ParentObservation.LIVE,
            turn=TurnObservation(command.terminal_state.value))
        hook("before_terminal_commit")
        settling()
        progress.reach(WriteStage.COMMIT_ATTEMPTED)
        connection.commit()
        progress.stage = WriteStage.COMMIT_CONFIRMED
        return progress.prepared_result, False
    except _TerminalRejection as rejected:
        settling()
        if not _settle_rollback(connection):
            return _terminal_result(command, session_id, attempt_id, AttemptDurability.UNKNOWN,
                                    TerminalEvidence.UNDETERMINED, TerminalInterpretation.UNRESOLVED,
                                    TerminalReason.PHYSICAL_SETTLEMENT_FAILED, progress.stage,
                                    actual_store_id=progress.actual_store_id), True
        return _terminal_result(command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
                                TerminalEvidence.UNDETERMINED, TerminalInterpretation.REJECTED,
                                rejected.reason, progress.stage, actual_store_id=progress.actual_store_id,
                                parent=rejected.parent, turn=rejected.turn), False
    except BaseException as exc:
        if progress.stage is WriteStage.COMMIT_CONFIRMED:
            assert progress.prepared_result is not None
            return progress.prepared_result, True
        if progress.stage is WriteStage.COMMIT_ATTEMPTED:
            try:
                active = connection.in_transaction
            except BaseException:
                active = None
            if active is not True:
                return _terminal_result(command, session_id, attempt_id, AttemptDurability.UNKNOWN,
                                        TerminalEvidence.UNDETERMINED, TerminalInterpretation.UNRESOLVED,
                                        TerminalReason.COMMIT_UNKNOWN, progress.stage,
                                        actual_store_id=progress.actual_store_id,
                                        failure=_write_failure_facts(exc)), True
        settling()
        if not _settle_rollback(connection):
            return _terminal_result(command, session_id, attempt_id, AttemptDurability.UNKNOWN,
                                    TerminalEvidence.UNDETERMINED, TerminalInterpretation.UNRESOLVED,
                                    TerminalReason.PHYSICAL_SETTLEMENT_FAILED, progress.stage,
                                    actual_store_id=progress.actual_store_id,
                                    failure=_write_failure_facts(exc)), True
        recovery = isinstance(exc, schema.StoreVerificationError) or (began and inspecting)
        return _terminal_result(command, session_id, attempt_id, AttemptDurability.NOT_COMMITTED,
                                TerminalEvidence.UNDETERMINED,
                                TerminalInterpretation.UNRESOLVED if recovery else TerminalInterpretation.REJECTED,
                                TerminalReason.RECOVERY_REQUIRED if recovery else TerminalReason.SQLITE_PROVEN_NONCOMMIT,
                                progress.stage, actual_store_id=progress.actual_store_id,
                                failure=_write_failure_facts(exc)), recovery


def _inspect_terminal(connection: sqlite3.Connection, command: TerminalTurnCommand,
                      session_id: str, attempt_id: str, verified_store_id: str) -> TerminalResult:
    connection.execute("BEGIN")
    try:
        result, _, _ = _classify_terminal(connection, command, session_id, attempt_id,
                                         verified_store_id, WriteStage.PRECHECK, reconciliation=True)
        assert result is not None
        connection.rollback()
        return result
    except BaseException:
        _settle_rollback(connection)
        raise


@dataclass(frozen=True, slots=True)
class ConversationReadSubmission:
    store_id: str
    owner_session_id: str
    read_id: str
    conversation_id: ConversationId
    future: Future[ConversationRead] = field(repr=False)


@dataclass(frozen=True, slots=True, eq=False)
class ProductReadSubmission:
    """Caller-retained display read, allocated before the admission call.

    accepted is queue ownership, not Future completion or physical return.
    No write receipt, runtime authority or cancellation permission is granted.
    """
    store_id: str
    owner_session_id: str
    read_id: str
    character_id: str
    conversation_id: ConversationId | None
    before_turn_seq: int
    future: Future = field(repr=False)
    _owner: object = field(repr=False)
    _accepted: bool = field(default=False, repr=False)
    listing: bool = False

    @property
    def accepted(self):
        return self._accepted


@dataclass(frozen=True, slots=True, eq=False)
class RenameSubmission:
    command: RenameCommand
    owner: object = field(repr=False)
    store: object = field(repr=False)
    returned: Event = field(default_factory=Event, repr=False)
    accepted: bool = False
    acknowledged: bool = False
    stage: WriteStage = WriteStage.PRECHECK
    result: RenameResult | None = None


@dataclass(frozen=True, slots=True)
class _RenameJob:
    submission: RenameSubmission


def _execute_rename(connection, submission, store_id, hook):
    """Single transaction, no replay/retry; UNKNOWN retains original result."""
    command = submission.command
    def stage(value):
        object.__setattr__(submission, "stage", value)
    try:
        hook("before_rename_transaction")
        connection.execute("BEGIN IMMEDIATE")
        stage(WriteStage.TRANSACTION_ACTIVE)
        if connection.execute("SELECT store_id FROM store_meta WHERE singleton=1").fetchone() != (store_id,):
            raise schema.StoreVerificationError("rename store identity")
        if command.store_id != store_id:
            raise schema.StoreVerificationError("rename command identity")
        row = connection.execute(f"SELECT {schema._CONVERSATION_COLUMNS} FROM conversations WHERE conversation_id=?",
                                 (command.conversation_id.value,)).fetchone()
        if row is None or schema._validate_conversation(connection, row) != "LIVE" or row[1] != command.character_id:
            connection.rollback()
            return RenameResult(command, AttemptDurability.NOT_COMMITTED, "REJECTED")
        if row[10] == command.operation_id:
            connection.rollback()
            exact = row[2] == command.title and row[7] == command.expected_title_revision + 1
            return RenameResult(command, AttemptDurability.NOT_COMMITTED, "EXACT_PRIOR_COMMIT" if exact else "CONFLICT")
        reused = connection.execute("SELECT 1 FROM conversations WHERE last_rename_op_id=?",
                                    (command.operation_id,)).fetchone()
        if row[7] != command.expected_title_revision or reused:
            connection.rollback()
            return RenameResult(command, AttemptDurability.NOT_COMMITTED, "CONFLICT")
        now = time_ns() // 1000
        if type(now) is not int or not 0 <= now <= 2**63 - 1 or row[6] == 2**63 - 1 or row[7] == 2**63 - 1:
            connection.rollback()
            return RenameResult(command, AttemptDurability.NOT_COMMITTED, "REJECTED")
        hook("before_rename_update")
        connection.execute("UPDATE conversations SET title=?, updated_at_us=?, revision=revision+1, "
            "title_revision=title_revision+1, last_rename_op_id=? WHERE conversation_id=? AND character_id=? AND state='LIVE'",
            (command.title, max(now, row[5]), command.operation_id,
             command.conversation_id.value, command.character_id))
        stage(WriteStage.MUTATION_APPLIED)
        hook("before_rename_commit")
        stage(WriteStage.COMMIT_ATTEMPTED)
        hook("rename_commit_attempted")
        connection.commit()
        stage(WriteStage.COMMIT_CONFIRMED)
        hook("after_rename_commit")
        return RenameResult(command, AttemptDurability.COMMITTED, "CONFIRMED")
    except BaseException:
        if submission.stage is WriteStage.COMMIT_CONFIRMED:
            return RenameResult(command, AttemptDurability.COMMITTED, "CONFIRMED")
        proven = submission.stage is not WriteStage.COMMIT_ATTEMPTED and _settle_rollback(connection)
        return RenameResult(command, AttemptDurability.NOT_COMMITTED if proven else AttemptDurability.UNKNOWN,
                            "FAILED" if proven else "UNKNOWN")


@dataclass(frozen=True, slots=True)
class _ConversationReadJob:
    submission: ConversationReadSubmission
    closed_error: StorageClosedError

    @property
    def future(self):
        return self.submission.future


@dataclass(frozen=True, slots=True)
class _HistoryJob:
    conversation_id: ConversationId
    before_turn_seq: int
    future: Future[tuple[PersistedTurn, ...]]
    closed_error: StorageClosedError


@dataclass(frozen=True, slots=True)
class _ProductReadJob:
    character_id: str
    conversation_id: ConversationId | None
    before_turn_seq: int
    read_id: str
    future: Future
    closed_error: StorageClosedError
    submission: ProductReadSubmission


@dataclass(frozen=True, slots=True)
class _CreateJob:
    command: CreateConversationCommand
    attempt_id: str
    progress: _CreateProgress
    fallback: CreateReceipt
    admission: _WriteAdmission


@dataclass(frozen=True, slots=True)
class _InspectJob:
    command: CreateConversationCommand
    attempt_id: str
    future: Future[CreateReceipt]
    fallback: CreateReceipt


@dataclass(frozen=True, slots=True)
class _InitialJob:
    command: InitialTurnCommand
    attempt_id: str
    progress: _InitialProgress
    fallback: InitialResult
    admission: _WriteAdmission


@dataclass(frozen=True, slots=True)
class _InspectInitialJob:
    command: InitialTurnCommand
    attempt_id: str
    future: Future[InitialResult]
    fallback: InitialResult
    submission_owner: TurnReconciliationSubmission


@dataclass(frozen=True, slots=True)
class _TerminalJob:
    command: TerminalTurnCommand
    attempt_id: str
    progress: _TerminalProgress
    fallback: TerminalResult
    admission: _WriteAdmission


@dataclass(frozen=True, slots=True)
class _InspectTerminalJob:
    command: TerminalTurnCommand
    attempt_id: str
    future: Future[TerminalResult]
    fallback: TerminalResult
    submission_owner: TurnReconciliationSubmission


def _terminal_fallback(job: _TerminalJob, durability: AttemptDurability,
                       reason: TerminalReason) -> TerminalResult:
    # Finalize only the private, pre-admission reservation.
    receipt = job.fallback.receipt
    object.__setattr__(receipt, "attempt_durability", durability)
    object.__setattr__(receipt, "interpretation", TerminalInterpretation.UNRESOLVED)
    object.__setattr__(receipt, "reason", reason)
    object.__setattr__(receipt, "stage", job.progress.stage)
    object.__setattr__(receipt, "actual_store_id", job.progress.actual_store_id)
    return job.fallback


def _initial_fallback(job: _InitialJob, durability: AttemptDurability,
                      reason: InitialReason) -> InitialResult:
    # Admission reserves this body-free result. Finalize only the private,
    # unpublished receipt's scalar slots; never reconstruct it after acceptance
    # or mutate an already held/public result. History remains separately owned.
    receipt = job.fallback.receipt
    object.__setattr__(receipt, "attempt_durability", durability)
    object.__setattr__(receipt, "interpretation", InitialInterpretation.UNRESOLVED)
    object.__setattr__(receipt, "reason", reason)
    object.__setattr__(receipt, "stage", job.progress.stage)
    object.__setattr__(receipt, "actual_store_id", job.progress.actual_store_id)
    return job.fallback


def _create_fallback(job: _CreateJob, durability: AttemptDurability,
                     reason: CreateReason) -> CreateReceipt:
    # As above, this is a private admission reservation until it is held.
    receipt = job.fallback
    object.__setattr__(receipt, "attempt_durability", durability)
    object.__setattr__(receipt, "interpretation", CreateInterpretation.UNRESOLVED)
    object.__setattr__(receipt, "reason", reason)
    object.__setattr__(receipt, "stage", job.progress.stage)
    object.__setattr__(receipt, "actual_store_id", job.progress.actual_store_id)
    if durability is AttemptDurability.COMMITTED:
        object.__setattr__(receipt, "create_evidence", CreateEvidence.CONFIRMED)
        object.__setattr__(receipt, "interpretation", CreateInterpretation.NEW_COMMIT)
        object.__setattr__(receipt, "observed_state", ObservedState.LIVE)
    return receipt


@dataclass(slots=True)
class _RecoveryJob:
    submission: RecoverySubmission


_StorageJob = (_RenameJob | _ProductReadJob | _ConversationReadJob | _HistoryJob | _CreateJob | _InspectJob | _InitialJob | _InspectInitialJob
               | _TerminalJob | _InspectTerminalJob | _RecoveryJob)


class _OwnedCommandQueue(Queue[_StorageJob | None]):
    """Single-consumer FIFO that publishes ownership before physical removal."""

    def __init__(self, worker: _StorageThread) -> None:
        super().__init__()
        self._worker = worker
        self.generation = 0

    def _put(self, job: _StorageJob | None) -> None:
        # The built-in deque append is the acceptance boundary. Publish the
        # transfer before Queue.put's accounting/notify/return can fail. The
        # store lock prevents the worker from executing a write before this
        # admission frame releases it.
        admission = job.admission if isinstance(job, (_CreateJob, _InitialJob, _TerminalJob)) else None
        reconciliation = (job.submission_owner if type(job) is _InspectInitialJob
                          or type(job) is _InspectTerminalJob else None)
        self.queue.append(job)
        if type(job) is _RecoveryJob:
            job.submission.accepted = True
        if type(job) is _RenameJob:
            object.__setattr__(job.submission, "accepted", True)
        if type(job) is _ProductReadJob:
            object.__setattr__(job.submission, "_accepted", True)
        if admission is not None:
            admission.accepted = True
            admission.attempt.state = AttemptState.QUEUED
        if reconciliation is not None:
            reconciliation.accepted = True
        # Updating an integer can allocate. Do it only after exact admission
        # ownership is published, so failure cannot roll back an accepted job.
        self.generation += 1

    def _wake_accepted(self) -> None:
        # A post-append Queue.put failure may precede consumer notification.
        # Retry notification without enqueueing the accepted job a second time.
        with self.not_empty:
            self.not_empty.notify()

    def _get(self) -> _StorageJob | None:
        # Queue.get/get_nowait hold the queue mutex here. Peek and establish
        # the exact owner while the deque still owns the job; only then use
        # the built-in deque removal. No callback/allocation runs between
        # these steps. Queue's notify/return/context-exit can subsequently
        # fail without orphaning the job, and the finalizer can drain it.
        # A successor must never overwrite an unsettled worker-owned job.
        if self._worker._active_job is not None:
            raise RuntimeError("storage dequeue over an active job")
        job = self.queue[0]
        self._worker._active_job = job
        removed = self.queue.popleft()
        self.generation += 1
        return removed


class _StorageThread(QThread):
    def __init__(self, owner: ConversationStore) -> None:
        super().__init__()
        self._owner = owner
        # The queue establishes this owner before removing the accepted job.
        # Keep it until completion so finalization/close can retry on this thread.
        self._active_job: _StorageJob | None = None
        self.commands = _OwnedCommandQueue(self)
        self._settlement_retry = Event()
        self._maintenance_connections = []

    def _release_active_job(self) -> None:
        with self.commands.mutex:
            job = self._active_job
            self._active_job = None
            self.commands.generation += 1
            if type(job) in (_RecoveryJob, _RenameJob):
                job.submission.returned.set()

    def run(self) -> None:
        owner = self._owner
        connection: sqlite3.Connection | None = None
        exclusive: _ExclusiveOwner | None = None
        startup_stage = StartupStage.RESOLVE
        try:
            target = _resolve_target(owner._app_root or _production_app_root())
            with owner._lock:
                owner._storage_location = target.database
            exclusive = _ExclusiveOwner(target)
            startup_stage = StartupStage.OWNERSHIP
            exclusive.acquire()
            owner._startup_guard()
            startup_stage = StartupStage.DISCOVERY
            anchor_identity = _identity(target.anchor)
            state = _discover(target, owner._unrelated, maintenance=owner._maintenance_request)
            if owner._maintenance_request is not None:
                from app.services.schema_maintenance import run as run_maintenance
                if state is not Admission.EXISTING_STORE:
                    raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "maintenance requires exact existing source")
                _inspection_header(target)
                if _read_intent(target)["store_id"] != owner._maintenance_request.store_id:
                    raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "maintenance store mismatch")
                def maintenance_check():
                    exclusive.check()
                    if owner.phase is StoragePhase.CLOSING or owner._maintenance_cancel.is_set():
                        raise OSError("maintenance deferred for close")
                    _discover(target, owner._unrelated, maintenance=owner._maintenance_request)
                run_maintenance(target.database, owner._maintenance_request,
                    connections=self._maintenance_connections, owner_check=maintenance_check,
                    hook=owner._hook, file_call=owner._maintenance_file_call,
                    file_session=owner._maintenance_file_session)
                state = _discover(target, owner._unrelated)
            if owner._recovery_expected_store is not None and state is not Admission.EXISTING_STORE:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "fixed recovery requires existing database")
            stages = (state,)
            if owner._inspection_source is not None and state is not Admission.EXISTING_STORE:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "inspection requires existing store")
            if state == Admission.NEW_STORE_ALLOWED:
                app_initial_identity = _identity(target.app) if target.app.exists() else None
                owner._hook("after_discovery")
                exclusive.check()
                if (_identity(target.anchor) != anchor_identity
                        or (None if not target.app.exists() else _identity(target.app)) != app_initial_identity):
                    raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "target changed before intent")
                attempt_id, store_id = uuid4().hex, uuid4().hex
                _publish_intent(target, attempt_id, store_id)
                owner._hook("after_evidence")
                if app_initial_identity is None:
                    target.app.mkdir()
                elif _identity(target.app) != app_initial_identity:
                    raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "application root changed")
                app_identity = _identity(target.app)
                # exist_ok=False is required even for an empty existing C.
                target.conversations.mkdir()
                c_identity = _identity(target.conversations)
                exclusive.check()
                if (_identity(target.anchor) != anchor_identity
                        or _identity(target.app) != app_identity
                        or _resolve_target(target.app) != target
                        or _discover(target, owner._unrelated, created_c=True) != Admission.CURRENT_BOOTSTRAP_CONTINUES
                        or _identity(target.conversations) != c_identity
                        or target.intent.read_bytes() != _intent_bytes(target, attempt_id, store_id)):
                    raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "bootstrap identity/evidence changed")
                owner._hook("before_sqlite")
                exclusive.check()
                if (_identity(target.anchor) != anchor_identity
                        or _identity(target.app) != app_identity
                        or _identity(target.conversations) != c_identity
                        or target.intent.read_bytes() != _intent_bytes(target, attempt_id, store_id)
                        or _discover(target, owner._unrelated, created_c=True) != Admission.CURRENT_BOOTSTRAP_CONTINUES):
                    raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "unexpected pre-SQLite artifact")
                stages += (Admission.CURRENT_BOOTSTRAP_CONTINUES,)
                startup_stage = StartupStage.OPEN
                connection = _connect(target, fresh=True)
                schema.configure(connection)
                schema.bootstrap(connection, store_id)
            elif state == Admission.EXISTING_STORE:
                intent = _read_intent(target)
                with open(target.database, "rb") as primary:
                    if primary.read(16) != b"SQLite format 3\x00":
                        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "invalid primary header", StartupFailure.CORRUPT)
                if owner._inspection_source is not None and str(intent["store_id"]) != owner._inspection_source:
                    raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "inspection store identity changed")
                if owner._inspection_source is not None:
                    # _discover rejects all sidecars and recovery/maintenance
                    # artifacts. The header also excludes a WAL image whose
                    # sidecars are missing. immutable=1 cannot create sidecars.
                    if _discover(target, owner._unrelated) is not Admission.EXISTING_STORE:
                        raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "inspection evidence changed")
                    _inspection_header(target)
                    startup_stage = StartupStage.OPEN
                    connection = _connect(target, fresh=False, immutable_inspection=True)
                else:
                    startup_stage = StartupStage.OPEN
                    connection = _connect(target, fresh=False)
                store_id = str(intent["store_id"])
                if owner._recovery_expected_store is not None and store_id != owner._recovery_expected_store:
                    raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "recovery store identity changed")
            else:
                raise _AdmissionFailure(state, "conversation evidence requires recovery")
            startup_stage = StartupStage.VERIFY
            if owner._inspection_source is not None:
                version = schema.verify_known(connection, store_id, read_only=True)
            else:
                version = schema.verify_known(connection, store_id, read_only=True)
            owner._schema_version = version
            if state is not Admission.EXISTING_STORE and version == 2:
                connection.execute("PRAGMA query_only=OFF")
            if version == 1:
                from app.services.schema_maintenance import data_digest
                owner._maintenance_source_digest = data_digest(connection)
            from app.services.schema_maintenance import verify_complete
            owner._retention_binding = verify_complete(connection, target.database)
            has_pending = connection.execute("SELECT 1 FROM turns WHERE status='PENDING' LIMIT 1").fetchone() is not None
            if has_pending and owner._inspection_source is None and not owner._recovery_enabled:
                raise _AdmissionFailure(Admission.RECOVERY_REQUIRED, "startup PENDING recovery deferred", StartupFailure.RECOVERY_REQUIRED)
            if owner._inspection_source is not None and not has_pending:
                raise _AdmissionFailure(Admission.RECOVERY_BLOCKED, "inspection needs residual PENDING")
            exclusive.check()
            identities = tuple(_identity(path) for path in (
                target.anchor, target.app, target.conversations, target.database, target.intent))
            intent_bytes = target.intent.read_bytes()
            if state == Admission.EXISTING_STORE and owner._inspection_source is None and (version == 2 or owner._recovery_enabled):
                owner._hook("after_existing_verification")
                _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                # A close failure leaves the verification connection owned by this
                # thread; no writable connection is opened until close succeeds.
                connection.close()
                connection = None
                owner._hook("after_verification_close")
                _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                startup_stage = StartupStage.OPEN
                connection = _connect(target, fresh=False, writable_existing=True)
                _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                startup_stage = StartupStage.VERIFY
                schema.verify_known(connection, store_id)
                if connection.execute("SELECT 1 FROM turns WHERE status='PENDING' LIMIT 1").fetchone() and not owner._recovery_enabled:
                    raise _AdmissionFailure(Admission.RECOVERY_REQUIRED, "startup PENDING recovery deferred", StartupFailure.RECOVERY_REQUIRED)
            _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
            owner._startup_guard()
            with owner._lock:
                owner._advance_obligation_generation_locked()
                closing = owner._phase == StoragePhase.CLOSING
                if not closing:
                    owner._phase = (StoragePhase.INSPECTION if owner._inspection_source is not None
                                    else StoragePhase.RECOVERY if owner._recovery_expected_store is not None or has_pending and owner._recovery_enabled
                                    else StoragePhase.UPGRADE_REQUIRED if version == 1 else StoragePhase.READY)
                    owner._store_id = store_id
            owner._start_future.set_result(StartResult(
                Admission.RECOVERY_REQUIRED if owner._inspection_source is not None else stages[-1],
                not closing and version == 2 and owner._inspection_source is None and not has_pending and owner._recovery_expected_store is None,
                "verified residual PENDING inspection" if owner._inspection_source is not None else "upgrade required" if version == 1 else "verified v2",
                stages, StartupFailure.RECOVERY_REQUIRED if has_pending else StartupFailure.VERSION if version == 1 else StartupFailure.NONE))
            while True:
                command = self.commands.get()
                if command is None:
                    break
                if isinstance(command, _RenameJob):
                    submission = command.submission
                    _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                    object.__setattr__(submission, "result", _execute_rename(connection, submission, store_id, owner._hook))
                    if submission.result.code in ("FAILED", "UNKNOWN"):
                        owner._fail_closed()
                        self._release_active_job()
                        self._drain_unexecuted(owner)
                        break
                elif isinstance(command, _RecoveryJob):
                    submission = command.submission
                    if submission.result is None:
                        _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                        submission.result = self._execute_recovery(connection, submission, store_id)
                    self._publish_recovery(submission)
                    if owner.phase is StoragePhase.FAILED:
                        self._release_active_job()
                        self._drain_unexecuted(owner)
                        break
                elif isinstance(command, _ConversationReadJob):
                    if not command.future.set_running_or_notify_cancel():
                        self._release_active_job()
                        continue
                    try:
                        _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                        submission = command.submission
                        owner._hook("before_conversation_read")
                        result = _read_conversation(connection, submission.conversation_id,
                                                    store_id, owner._owner_session_id, submission.read_id)
                        _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                        command.future.set_result(result)
                    except BaseException as exc:
                        command.future.set_exception(exc)
                        owner._fail_closed()
                        self._release_active_job()
                        self._drain_unexecuted(owner)
                        break
                elif isinstance(command, _ProductReadJob):
                    if not command.future.set_running_or_notify_cancel():
                        self._release_active_job()
                        continue
                    try:
                        _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                        owner._hook("before_product_read")
                        result = _product_read(connection, command, store_id, owner._owner_session_id)
                        _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                        command.future.set_result(result)
                    except BaseException as exc:
                        command.future.set_exception(exc)
                        owner._fail_closed()
                        self._release_active_job()
                        self._drain_unexecuted(owner)
                        break
                elif isinstance(command, _HistoryJob):
                    if not command.future.set_running_or_notify_cancel():
                        self._release_active_job()
                        continue
                    try:
                        command.future.set_result(_history(connection, command.conversation_id,
                                                          command.before_turn_seq))
                    except BaseException as exc:
                        command.future.set_exception(exc)
                        owner._fail_closed()
                        self._release_active_job()
                        self._drain_unexecuted(owner)
                        break
                elif isinstance(command, _CreateJob):
                    owner._mark_create_state(command.attempt_id, AttemptState.EXECUTING)
                    progress = command.progress
                    try:
                        _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                        receipt, incident = _execute_create(connection, command.command,
                                                            owner._owner_session_id, command.attempt_id,
                                                            store_id, owner._hook,
                                                            lambda: owner._mark_create_state(
                                                                command.attempt_id, AttemptState.SETTLING),
                                                            progress)
                    except BaseException:
                        if progress.stage is WriteStage.COMMIT_CONFIRMED:
                            durability = AttemptDurability.COMMITTED
                            reason = CreateReason.NEW_COMMIT
                        elif progress.stage is WriteStage.COMMIT_ATTEMPTED:
                            durability = AttemptDurability.UNKNOWN
                            reason = CreateReason.COMMIT_UNKNOWN
                        else:
                            # No COMMIT was attempted. A started transaction
                            # still needs positive rollback proof.
                            proven = (progress.stage is WriteStage.PRECHECK
                                      or _settle_rollback(connection))
                            durability = (AttemptDurability.NOT_COMMITTED if proven
                                          else AttemptDurability.UNKNOWN)
                            reason = (CreateReason.RECOVERY_BLOCKED if proven
                                      else CreateReason.PHYSICAL_SETTLEMENT_FAILED)
                        receipt = _create_fallback(command, durability, reason)
                        incident = True
                    incident = self._retain_create_result(owner, command.attempt_id, receipt) or incident
                    if incident:
                        owner._fail_closed()
                    owner._deliver_create_result(command.attempt_id)
                    self._release_active_job()
                    if incident:
                        self._drain_unexecuted(owner)
                        break
                elif isinstance(command, _InitialJob):
                    incident = self._process_initial_job(owner, command, connection, target, exclusive,
                                                         identities, intent_bytes, store_id)
                    # The loop variable otherwise retains this job's prepared
                    # result and history for the whole worker idle period.
                    command = None
                    self._release_active_job()
                    if incident:
                        self._drain_unexecuted(owner)
                        break
                elif isinstance(command, _TerminalJob):
                    incident = self._process_terminal_job(owner, command, connection, target, exclusive,
                                                          identities, intent_bytes, store_id)
                    command = None
                    self._release_active_job()
                    if incident:
                        self._drain_unexecuted(owner)
                        break
                elif isinstance(command, _InspectTerminalJob):
                    if command.future.cancelled():
                        self._release_active_job()
                        continue
                    try:
                        _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                        # Transfer acquisition directly into the preallocated
                        # active owner before entering any fallible helper.
                        command.submission_owner.pending_result = _inspect_terminal(
                            connection, command.command, owner._owner_session_id, command.attempt_id, store_id)
                    except BaseException:
                        command.submission_owner.pending_result = command.fallback
                        owner._fail_closed()
                        self._complete_terminal_inspection(command.future, command.fallback, command.submission_owner)
                        self._release_active_job()
                        self._drain_unexecuted(owner)
                        break
                    self._complete_terminal_inspection(
                        command.future, command.submission_owner.pending_result, command.submission_owner)
                elif isinstance(command, _InspectInitialJob):
                    if command.future.cancelled():
                        self._release_active_job()
                        continue
                    try:
                        _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                        command.submission_owner.pending_result = _inspect_initial(
                            connection, command.command, owner._owner_session_id, command.attempt_id, store_id)
                    except BaseException:
                        command.submission_owner.pending_result = command.fallback
                        owner._fail_closed()
                        self._complete_initial_inspection(command.future, command.fallback, command.submission_owner)
                        self._release_active_job()
                        self._drain_unexecuted(owner)
                        break
                    self._complete_initial_inspection(
                        command.future, command.submission_owner.pending_result, command.submission_owner)
                else:
                    if command.future.cancelled():
                        self._release_active_job()
                        continue
                    try:
                        _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
                        receipt = _inspect_create(connection, command.command, owner._owner_session_id,
                                                  command.attempt_id, store_id)
                    except BaseException:
                        self._complete_inspection(command.future, command.fallback)
                        owner._fail_closed()
                        self._release_active_job()
                        self._drain_unexecuted(owner)
                        break
                    else:
                        self._complete_inspection(command.future, receipt)
                self._release_active_job()
                command = None
        except BaseException as exc:
            from app.services.schema_maintenance import MaintenanceBlocked
            if isinstance(exc, MaintenanceBlocked):
                owner.latch_retention_fault()
            classification = exc.admission if isinstance(exc, _AdmissionFailure) else Admission.RECOVERY_BLOCKED
            with owner._lock:
                owner._advance_obligation_generation_locked()
                if owner._phase != StoragePhase.CLOSING:
                    owner._phase = StoragePhase.FAILED
            if not owner._start_future.done():
                owner._start_future.set_result(StartResult(classification, False, type(exc).__name__,
                    failure=_startup_failure(exc, target if 'target' in locals() else None), startup_stage=startup_stage))
        finally:
            command = None  # only _active_job owns an escaped execution frame
            with owner._lock:
                # Seal registration before any resource can be released. A
                # worker registered earlier remains strongly owned even when
                # its registration/completion caller loses its return.
                owner._owner_release_sealed = True
                owner._advance_obligation_generation_locked()
            # A failed physical close retains the connection, this QThread and
            # the exclusive owner. A later close() explicitly re-drives the
            # settlement on this same thread.
            while True:
                self._settlement_retry.clear()
                try:
                    # This also recovers the exact dequeued job if either the
                    # execution frame or an earlier drain escaped. No business
                    # transaction is retried after the incident.
                    try:
                        self._drain_unexecuted(owner)
                    finally:
                        # Mechanical retention/delivery failure keeps the job
                        # and logical barrier, but must not hold SQLite resources
                        # that can already be settled on this owner QThread.
                        if connection is not None:
                            if connection.in_transaction:
                                connection.rollback()
                            connection.close()
                            connection = None
                        for resource in tuple(self._maintenance_connections):
                            if resource.in_transaction:
                                resource.rollback()
                            resource.close()
                            self._maintenance_connections.remove(resource)
                        # SQLite settlement must precede external worker wait.
                        # The acquiring QThread keeps the native mutex until
                        # Settings' thread (including Future callbacks) returns.
                        owner._settle_owner_release_workers(self._settlement_retry)
                        if exclusive is not None:
                            exclusive.release()
                            exclusive = None
                        with owner._lock:
                            owner._settle_private_initial_history_locked()
                    with owner._lock:
                        owner._advance_obligation_generation_locked()
                        owner._physical_error = None
                        owner._physical_closed = True
                    owner._settlement_attempt.set()
                    break
                except BaseException as exc:
                    with owner._lock:
                        owner._advance_obligation_generation_locked()
                        owner._physical_error = exc
                    owner._settlement_attempt.set()
                    # A retry signal is separate from the work queue: waiting
                    # must not dequeue a successor over the still-owned job.
                    self._settlement_retry.wait()

    def _execute_recovery(self, connection, submission, store_id):
        from app.services.emergency_files import initial_command, terminal_command
        from app.services.recovery_sql import compare_entry, require_tail, require_absent_order
        entry = json.loads(submission.payload)
        action = submission.action
        seq, initial_receipt, terminal_receipt = None, None, None
        changed = False
        def result(code):
            return RecoveryResult(code, store_id, self._owner._owner_session_id, submission.operation_id,
                submission.entry_digest, seq, changed, initial_receipt, terminal_receipt)
        def check(db):
            try:
                schema.verify_known(db, store_id, read_only=True)
            finally:
                db.execute("PRAGMA query_only=OFF")
            return compare_entry(db, entry, store_id)
        try:
            connection.execute("BEGIN IMMEDIATE")
            code, seq = check(connection)
            if action is RecoveryAction.CHECK_INTERRUPTION:
                terminal = terminal_command(json.loads(submission.auxiliary))
                terminal.validate()
                original = initial_command(entry["initial"])
                if (terminal.turn_id != original.turn_id or terminal.conversation_id != original.conversation_id
                        or terminal.expected_store_id != store_id or terminal.character_id != original.character_id
                        or terminal.terminal_state is not TurnState.INTERRUPTED or terminal.reason_code != "unclean_exit"):
                    connection.rollback()
                    return result("NEEDS_REVIEW")
                prior, seq = compare_entry(connection, dict(entry, terminal=json.loads(submission.auxiliary), assistant=None), store_id)
                connection.rollback()
                return result("ABANDONED" if prior == "DB_ALREADY_SAVED" else code)
            if action is RecoveryAction.OPEN_NORMAL:
                if submission.inventory_authorization is not submission.owner:
                    connection.rollback()
                    return result("INVENTORY_UNCONFIRMED")
                pending = connection.execute("SELECT 1 FROM turns WHERE status='PENDING' LIMIT 1").fetchone()
                connection.rollback()
                if pending is not None:
                    return result("PENDING")
                self._owner._hook("before_recovery_promote")
                with self._owner._lock:
                    if (self._owner._phase is not StoragePhase.RECOVERY
                            or submission.shutdown_gate is not None and submission.shutdown_gate.is_set()):
                        return result("ADMISSION_CLOSED")
                    if self._owner._schema_version == 1:
                        from app.services.schema_maintenance import data_digest
                        self._owner._maintenance_source_digest = data_digest(connection)
                        self._owner._phase = StoragePhase.UPGRADE_REQUIRED
                        self._owner._advance_obligation_generation_locked()
                        return result("UPGRADE_REQUIRED")
                    self._owner._phase = StoragePhase.READY
                    self._owner._advance_obligation_generation_locked()
                return result("READY")
            if code == "DB_ALREADY_SAVED":
                connection.rollback()
                return result(code)
            if action is RecoveryAction.CHECK:
                connection.rollback()
                return result(code)
            if action is RecoveryAction.ABANDON:
                if code == "DRAFT" and connection.execute("SELECT 1 FROM turns WHERE status='PENDING' LIMIT 1").fetchone():
                    code = "NEEDS_REVIEW"
                if code == "ABSENT" and not submission.proven_nonmaterialization and (entry.get("order") is None or entry["order"]["materialization"] != "PROVEN_NONCOMMIT"):
                    code = "NEEDS_REVIEW"
                if code == "PENDING":
                    require_tail(connection, entry)
                    with self._owner._lock:
                        if self._owner._phase is not StoragePhase.CLOSING:
                            self._owner._phase = StoragePhase.RECOVERY
                            self._owner._advance_obligation_generation_locked()
                connection.rollback()
                return result("ABANDON_AUTHORIZED" if code == "PENDING" else "ABANDONED" if code in ("ABSENT", "DRAFT") else code)
            connection.rollback()
            if action is RecoveryAction.INTERRUPT:
                terminal = terminal_command(json.loads(submission.auxiliary))
                terminal.validate()
                original = initial_command(entry["initial"])
                if (terminal.turn_id != original.turn_id or terminal.conversation_id != original.conversation_id
                        or terminal.expected_store_id != store_id or terminal.character_id != original.character_id
                        or terminal.terminal_state is not TurnState.INTERRUPTED or terminal.reason_code != "unclean_exit"):
                    return result("NEEDS_REVIEW")
                interrupted = dict(entry, terminal=json.loads(submission.auxiliary), assistant=None)
                connection.execute("BEGIN IMMEDIATE")
                prior, seq = compare_entry(connection, interrupted, store_id)
                connection.rollback()
                if prior == "DB_ALREADY_SAVED":
                    return result("ABANDONED")
                if code != "PENDING":
                    return result("NEEDS_REVIEW")
            elif action is RecoveryAction.RESTORE:
                if entry["kind"] != "turn" or entry["terminal"] is None:
                    return result("NEEDS_REVIEW")
                terminal = terminal_command(entry["terminal"])
                if code == "ABSENT":
                    progress = _InitialProgress(_PrivateInitialHistory())
                    submission.initial_progress = progress
                    initial, incident = _execute_initial(connection, initial_command(entry["initial"]),
                        self._owner._owner_session_id, submission.operation_id, store_id, self._owner._hook,
                        lambda: None, progress, recovery_guard=lambda db: require_absent_order(db, entry))
                    initial_receipt = initial.receipt
                    if incident or initial.receipt.initial_evidence is not InitialEvidence.CONFIRMED:
                        if incident: self._owner._fail_closed()
                        return result("UNKNOWN" if incident else "NEEDS_REVIEW")
                    changed = initial.receipt.attempt_durability is AttemptDurability.COMMITTED
                    seq = initial.receipt.confirmed_turn_seq
                    self._owner._hook("after_recovery_initial")
                    code = "PENDING"
                if code != "PENDING":
                    return result(code)
            else:
                return result("NEEDS_REVIEW")
            def guard(db):
                current, _ = check(db)
                if current != "PENDING":
                    raise ValueError("recovery initial changed")
                require_tail(db, entry)
            submission.terminal_progress = _TerminalProgress()
            terminal_result, incident = _execute_terminal(connection, terminal, self._owner._owner_session_id,
                submission.operation_id, store_id, self._owner._hook, lambda: None, submission.terminal_progress, recovery_guard=guard)
            terminal_receipt = terminal_result.receipt
            if incident or terminal_receipt.terminal_evidence is not TerminalEvidence.CONFIRMED:
                if incident: self._owner._fail_closed()
                return result("UNKNOWN" if incident else "NEEDS_REVIEW")
            changed |= terminal_receipt.attempt_durability is AttemptDurability.COMMITTED
            return result("ABANDONED" if action is RecoveryAction.INTERRUPT else "RESTORED")
        except ValueError:
            _settle_rollback(connection)
            return result("NEEDS_REVIEW")
        except BaseException:
            _settle_rollback(connection)
            self._owner._fail_closed()
            progress = submission.terminal_progress
            if progress is not None and progress.stage is WriteStage.COMMIT_CONFIRMED and progress.prepared_result is not None:
                terminal_receipt = progress.prepared_result.receipt
                changed = True
                return result("ABANDONED" if action is RecoveryAction.INTERRUPT else "RESTORED")
            return result("UNKNOWN")

    @staticmethod
    def _publish_recovery(submission):
        if not Future.done(submission.future):
            try:
                submission.future.set_result(submission.result)
            except BaseException:
                if not Future.done(submission.future):
                    raise

    def _process_initial_job(self, owner: ConversationStore, job: _InitialJob,
                             connection: sqlite3.Connection, target: _Target,
                             exclusive: _ExclusiveOwner, identities: tuple[object, ...],
                             intent_bytes: bytes, store_id: str) -> bool:
        # A separate call frame releases result/progress history references as
        # soon as delivery and handoff finish, even while this thread stays idle.
        owner._mark_initial_state(job.attempt_id, AttemptState.EXECUTING)
        progress = job.progress
        try:
            _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
            # Acquisition goes directly into this preallocated, worker-owned
            # slot, including replay and typed noncommit evidence.
            progress.acquired_result, incident = _execute_initial(
                connection, job.command, owner._owner_session_id, job.attempt_id,
                store_id, owner._hook,
                lambda: owner._mark_initial_state(job.attempt_id, AttemptState.SETTLING),
                progress)
        except BaseException:
            if progress.acquired_result is None:
                if progress.stage is WriteStage.COMMIT_CONFIRMED:
                    assert progress.prepared_result is not None
                    progress.acquired_result = progress.prepared_result
                else:
                    proven = progress.stage is WriteStage.PRECHECK or (
                        progress.stage is not WriteStage.COMMIT_ATTEMPTED
                        and _settle_rollback(connection))
                    progress.acquired_result = _initial_fallback(
                        job, AttemptDurability.NOT_COMMITTED if proven else AttemptDurability.UNKNOWN,
                        InitialReason.RECOVERY_BLOCKED if proven else InitialReason.COMMIT_UNKNOWN)
            incident = True
        result = progress.acquired_result
        assert result is not None
        if progress.order_evidence is not None:
            with owner._lock:
                owner._initial_order_evidence[job.attempt_id] = progress.order_evidence
        incident = self._retain_initial_result(owner, job.attempt_id, result) or incident
        # A confirmed public result owns its wrapper, and a proven rollback
        # ends the raw body's responsibility. UNKNOWN keeps its pre-registered
        # private holder across delivery, rollback and physical close.
        if result.receipt.attempt_durability is not AttemptDurability.UNKNOWN or (
                progress.private_history.history is None
                and progress.private_history.raw_history is None
                and progress.private_history.pending_row is None):
            with owner._lock:
                owner._advance_obligation_generation_locked()
                owner._private_initial_history.pop(job.attempt_id, None)
        if incident:
            owner._fail_closed()
        owner._deliver_initial_result(job.attempt_id)
        return incident

    def _process_terminal_job(self, owner: ConversationStore, job: _TerminalJob,
                              connection: sqlite3.Connection, target: _Target,
                              exclusive: _ExclusiveOwner, identities: tuple[object, ...],
                              intent_bytes: bytes, store_id: str) -> bool:
        owner._mark_terminal_state(job.attempt_id, AttemptState.EXECUTING)
        progress = job.progress
        try:
            _check_existing_binding(target, exclusive, identities, intent_bytes, owner._unrelated, connection, owner)
            progress.acquired_result, incident = _execute_terminal(
                connection, job.command, owner._owner_session_id, job.attempt_id,
                store_id, owner._hook,
                lambda: owner._mark_terminal_state(job.attempt_id, AttemptState.SETTLING), progress)
        except BaseException:
            if progress.acquired_result is None:
                if progress.stage is WriteStage.COMMIT_CONFIRMED:
                    assert progress.prepared_result is not None
                    progress.acquired_result = progress.prepared_result
                else:
                    proven = progress.stage is WriteStage.PRECHECK or (
                        progress.stage is not WriteStage.COMMIT_ATTEMPTED and _settle_rollback(connection))
                    progress.acquired_result = _terminal_fallback(
                        job, AttemptDurability.NOT_COMMITTED if proven else AttemptDurability.UNKNOWN,
                        TerminalReason.RECOVERY_BLOCKED if proven else TerminalReason.COMMIT_UNKNOWN)
            incident = True
        result = progress.acquired_result
        assert result is not None
        incident = self._retain_terminal_result(owner, job.attempt_id, result) or incident
        if incident:
            owner._fail_closed()
        owner._deliver_terminal_result(job.attempt_id)
        return incident

    def _fail_unexecuted(self, owner: ConversationStore, job: _StorageJob) -> None:
        if isinstance(job, _RenameJob):
            submission = job.submission
            if submission.result is None:
                committed = submission.stage is WriteStage.COMMIT_CONFIRMED
                untouched = submission.stage is WriteStage.PRECHECK
                object.__setattr__(submission, "result", RenameResult(submission.command,
                    AttemptDurability.COMMITTED if committed else AttemptDurability.NOT_COMMITTED if untouched else AttemptDurability.UNKNOWN,
                    "CONFIRMED" if committed else "REJECTED" if untouched else "UNKNOWN"))
        elif isinstance(job, _RecoveryJob):
            submission = job.submission
            if submission.result is None:
                terminal = submission.terminal_progress
                initial = submission.initial_progress
                known_terminal = terminal.prepared_result if terminal is not None and terminal.stage is WriteStage.COMMIT_CONFIRMED else None
                known_initial = initial.prepared_result if initial is not None and initial.stage is WriteStage.COMMIT_CONFIRMED else None
                submission.result = RecoveryResult(
                    ("ABANDONED" if submission.action is RecoveryAction.INTERRUPT else "RESTORED") if known_terminal is not None else "UNKNOWN",
                    owner._store_id or "", owner._owner_session_id, submission.operation_id, submission.entry_digest,
                    known_initial.receipt.confirmed_turn_seq if known_initial is not None else None,
                    known_initial is not None or known_terminal is not None,
                    known_initial.receipt if known_initial is not None else None,
                    known_terminal.receipt if known_terminal is not None else None)
            self._publish_recovery(submission)
        elif isinstance(job, (_ProductReadJob, _ConversationReadJob, _HistoryJob)):
            if not job.future.done():
                job.future.set_exception(job.closed_error)
        elif isinstance(job, _CreateJob):
            with owner._lock:
                owner._advance_obligation_generation_locked()
                attempt = owner._create_attempts.get(job.attempt_id)
                if attempt is None:
                    return
                receipt = attempt.receipt
                if attempt.retention_complete and attempt.state is AttemptState.DELIVERY_SETTLED:
                    return
            if not attempt.retention_complete:
                if receipt is None:
                    receipt = job.fallback
                    if job.progress.stage is not WriteStage.PRECHECK:
                        committed = job.progress.stage is WriteStage.COMMIT_CONFIRMED
                        receipt = _create_fallback(
                            job, AttemptDurability.COMMITTED if committed else AttemptDurability.UNKNOWN,
                            CreateReason.NEW_COMMIT if committed else CreateReason.COMMIT_UNKNOWN)
                self._retain_create_result(owner, job.attempt_id, receipt)
            owner._deliver_create_result(job.attempt_id)
        elif isinstance(job, _InitialJob):
            with owner._lock:
                owner._advance_obligation_generation_locked()
                attempt = owner._initial_attempts.get(job.attempt_id)
                if attempt is None:
                    return
                result = attempt.result
                if attempt.retention_complete and attempt.state is AttemptState.DELIVERY_SETTLED:
                    return
            if result is None:
                result = job.progress.acquired_result
                if result is None:
                    result = job.fallback
                    if job.progress.stage is WriteStage.COMMIT_CONFIRMED:
                        result = job.progress.prepared_result
                        assert result is not None
                    elif job.progress.stage is not WriteStage.PRECHECK:
                        result = _initial_fallback(job, AttemptDurability.UNKNOWN,
                                                   InitialReason.COMMIT_UNKNOWN)
                    job.progress.acquired_result = result
            if not attempt.retention_complete:
                self._retain_initial_result(owner, job.attempt_id, result)
            with owner._lock:
                owner._advance_obligation_generation_locked()
                if result.receipt.attempt_durability is not AttemptDurability.UNKNOWN:
                    owner._private_initial_history.pop(job.attempt_id, None)
            owner._deliver_initial_result(job.attempt_id)
        elif isinstance(job, _TerminalJob):
            with owner._lock:
                owner._advance_obligation_generation_locked()
                attempt = owner._terminal_attempts.get(job.attempt_id)
                if attempt is None or (attempt.retention_complete
                                       and attempt.state is AttemptState.DELIVERY_SETTLED):
                    return
                result = attempt.result
            if result is None:
                result = job.progress.acquired_result
                if result is None:
                    result = job.fallback
                    if job.progress.stage is WriteStage.COMMIT_CONFIRMED:
                        result = job.progress.prepared_result
                        assert result is not None
                    elif job.progress.stage is not WriteStage.PRECHECK:
                        result = _terminal_fallback(job, AttemptDurability.UNKNOWN, TerminalReason.COMMIT_UNKNOWN)
                    job.progress.acquired_result = result
            if not attempt.retention_complete:
                self._retain_terminal_result(owner, job.attempt_id, result)
            owner._deliver_terminal_result(job.attempt_id)
        elif isinstance(job, (_InspectInitialJob, _InspectTerminalJob)):
            result = job.submission_owner.pending_result
            if result is None:
                # A previously completed publication/cancellation has already
                # ended delivery. Do not reintroduce a fallback after releasing
                # its recovery slot, even if active-job release itself failed.
                if Future.done(job.future):
                    return
                result = job.fallback
                job.submission_owner.pending_result = result
            if isinstance(job, _InspectInitialJob):
                self._complete_initial_inspection(job.future, result, job.submission_owner)
            else:
                self._complete_terminal_inspection(job.future, result, job.submission_owner)
        else:
            self._complete_inspection(job.future, job.fallback)

    @staticmethod
    def _complete_inspection(future: Future[CreateReceipt], receipt: CreateReceipt) -> None:
        # Inspection has no mutation or write receipt to retire. A cancelled
        # read must never prevent later admitted writes from being settled.
        if not future.done():
            try:
                future.set_result(receipt)
            except BaseException:
                # Callback failure after publication is already complete.
                # Failure before publication must keep the active job for retry.
                if not future.done():
                    raise

    @staticmethod
    def _complete_initial_inspection(future: Future[InitialResult], result: InitialResult,
                                     submission: TurnReconciliationSubmission | None = None) -> None:
        _StorageThread._complete_turn_inspection(future, result, submission)

    @staticmethod
    def _complete_terminal_inspection(future: Future[TerminalResult], result: TerminalResult,
                                      submission: TurnReconciliationSubmission | None = None) -> None:
        _StorageThread._complete_turn_inspection(future, result, submission)

    @staticmethod
    def _complete_turn_inspection(future, result, submission) -> None:
        # Acquisition already reserved the result before helper entry. Retain
        # it through publication/callback return and repeated finalizer drives.
        if submission is not None:
            if submission.pending_result is None:
                submission.pending_result = result
            result = submission.pending_result
        if not Future.done(future):
            try:
                future.set_result(result)
            except BaseException:
                if not Future.done(future):
                    raise
        if submission is not None:
            with future._condition:
                # Cancellation settles delivery only. A canonical publication
                # owns the exact object; otherwise the acquisition slot does.
                if _published_future_result(future) is result:
                    submission.pending_result = None

    def _retain_terminal_result(self, owner: ConversationStore,
                                attempt_id: str, result: TerminalResult) -> bool:
        try:
            owner._hold_terminal_result(attempt_id, result)
            return False
        except BaseException:
            with owner._lock:
                owner._advance_obligation_generation_locked()
                attempt = owner._terminal_attempts[attempt_id]
                attempt.delivery_failure = TerminalReason.RESULT_HOLDING_FAILED
                owner._retain_turn_result_locked(attempt_id, result)
            owner._fail_closed()
            return True

    def _retain_initial_result(self, owner: ConversationStore,
                               attempt_id: str, result: InitialResult) -> bool:
        try:
            owner._hold_initial_result(attempt_id, result)
            return False
        except BaseException:
            with owner._lock:
                owner._advance_obligation_generation_locked()
                attempt = owner._initial_attempts[attempt_id]
                attempt.delivery_failure = InitialReason.RESULT_HOLDING_FAILED
                owner._retain_turn_result_locked(attempt_id, result)
            owner._fail_closed()
            return True

    def _retain_create_result(self, owner: ConversationStore,
                              attempt_id: str, receipt: CreateReceipt) -> bool:
        try:
            owner._hold_create_result(attempt_id, receipt)
            return False
        except BaseException:
            # Keep the locally determined DB result even when the normal
            # holder path fails. Never turn a confirmed COMMIT into DB failure.
            with owner._lock:
                owner._advance_obligation_generation_locked()
                attempt = owner._create_attempts[attempt_id]
                attempt.delivery_failure = CreateReason.RESULT_HOLDING_FAILED
                owner._retain_create_receipt_locked(attempt_id, receipt)
            owner._fail_closed()
            return True

    def _drain_unexecuted(self, owner: ConversationStore) -> None:
        while True:
            if self._active_job is None:
                try:
                    self.commands.get_nowait()  # _get already established _active_job
                except Empty:
                    # Empty can also escape fallible post-removal processing.
                    # An already transferred job still needs completion before
                    # this drain (especially the finalizer) may claim success.
                    if self._active_job is None:
                        return
            if self._active_job is not None:
                self._fail_unexecuted(owner, self._active_job)
                self._release_active_job()


class ConversationStore:
    """One-shot storage owner. SQL handles remain on its QThread."""

    def __init__(self, *, app_root: Path | None = None,
                 unrelated_app_data: Callable[[Path], bool] | None = None,
                 startup_guard: Callable[[], None] | None = None,
                 _test_hook: Callable[[str], None] | None = None) -> None:
        self._app_root = app_root
        self._storage_location: Path | None = None
        self._unrelated = unrelated_app_data or (lambda path: False)
        self._hook = _test_hook or (lambda event: None)
        # Optional trial identity check, before discovery/SQLite adoption and
        # again before READY. It must not wait for Store or another worker.
        self._startup_guard = startup_guard or (lambda: None)
        self._lock = Lock()
        self._phase = StoragePhase.NOT_STARTED
        self._thread: _StorageThread | None = None
        self._thread_construction_failed = False
        self._start_future: Future[StartResult] = Future()
        self._physical_error: BaseException | None = None
        self._physical_closed = False
        self._settlement_attempt = Event()
        self._close_serial = Lock()
        self._owner_session_id = uuid4().hex
        self._obligation_generation = 0
        self._obligation_generation_pending = False
        self._thread_returned = False
        self._owner_release_workers: dict[Thread, Callable[[], None]] = {}
        self._owner_release_sealed = False
        self._qt_dispose_started = False
        self._turn_tracking: dict[str, _TurnTracking] = {}
        # Auxiliary body-free memory. The preallocated attempt/tracking slots
        # below are authoritative even when growing this set fails.
        self._turn_evidence_mismatches: set[str] = set()
        self._store_id: str | None = None
        self._create_attempts: dict[str, _CreateAttempt] = {}
        self._create_by_logical: dict[tuple[object, ConversationId], str] = {}
        self._unknown_receipts: dict[str, CreateReceipt | None] = {}
        self._initial_attempts: dict[str, _InitialAttempt] = {}
        self._initial_by_logical: dict[tuple[InitialCommandKind, TurnId], str] = {}
        self._unknown_initial_receipts: dict[str, InitialReceipt | None] = {}
        self._unknown_initial_commands: dict[str, InitialTurnCommand | None] = {}
        self._private_initial_history: dict[str, _PrivateInitialHistory] = {}
        self._terminal_attempts: dict[str, _TerminalAttempt] = {}
        self._terminal_by_logical: dict[tuple[TerminalCommandKind, str], str] = {}
        self._unknown_terminal_receipts: dict[str, TerminalReceipt | None] = {}
        self._unknown_terminal_commands: dict[str, TerminalTurnCommand | None] = {}
        self._write_admissions: dict[str, _WriteAdmission] = {}
        self._inspection_source: str | None = None
        self._recovery_enabled = False
        self._recovery_expected_store = None
        self._recovery_submissions = {}
        self._rename_submissions = {}
        self._rename_commands = {}
        self._unknown_rename_results = {}
        self._initial_order_evidence = {}
        self._recovery_candidates = {}
        self._schema_version = None
        self._maintenance_request = None
        self._maintenance_source_digest = None
        self._maintenance_file_call = lambda call: call()
        self._maintenance_file_session = None
        self._maintenance_cancel = Event()
        self._retention_binding = None
        self._retention_fault = False
        self._retention_status = None

    @property
    def retention_healthy(self):
        with self._lock:
            return not self._retention_fault

    @property
    def terminal_admission_open(self):
        """Original accepted Turn settlement survives a retention-only fault."""
        with self._lock:
            return self._phase is StoragePhase.READY

    def latch_retention_fault(self):
        with self._lock:
            self._retention_fault = True
            self._advance_obligation_generation_locked()

    def verify_retention(self):
        """File-worker boundary. No second SQLite connection or GUI I/O."""
        from app.services.schema_maintenance import verify_required
        with self._lock:
            binding, database = self._retention_binding, self._storage_location
            if self._retention_fault or binding is None or database is None:
                return False
        try:
            retained = verify_required(database, binding)
        except Exception:
            self.latch_retention_fault()
            return False
        with self._lock:
            self._retention_status = retained
            return not self._retention_fault and self._retention_binding == binding

    @property
    def retention_message(self):
        with self._lock:
            record, failed = self._retention_status, self._retention_fault
        if failed:
            location = record["backup"] if record else str(self._storage_location.parent / "maintenance") if self._storage_location else "未確認"
            size = f"{record['size']:,} bytes" if record else "容量未検証"
            return f"移行前backupの検証に失敗しました。新規操作を停止し、確定済み会話と保存責任を保持しています。\n保管先: {location}\n{size}"
        if record is None:
            return ""
        return f"移行前backupを正式保管済み（検証済み・自動処分なし）: {record['backup']} / {record['size']:,} bytes"

    @property
    def storage_location(self) -> Path | None:
        """Resolved diagnostic destination; filesystem discovery stays on QThread."""
        with self._lock:
            return self._storage_location

    @property
    def emergency_location(self) -> Path:
        """Inert sibling namespace, independent of SQLite admission/bootstrap."""
        return Path(os.path.abspath(self._app_root or _production_app_root())).parent / "PuellaPartnerEmergency"

    @property
    def phase(self) -> StoragePhase:
        with self._lock:
            return self._phase

    @property
    def store_id(self) -> str | None:
        """The identity observed at READY, never a value inferred from a command."""
        with self._lock:
            return self._store_id

    @property
    def owner_session_id(self) -> str:
        return self._owner_session_id

    def register_owner_release_worker(self, thread: Thread, close: Callable[[], None]) -> bool:
        """Register before accepting a write; close is thread-safe/nonblocking.

        This is physical custody, not write authority. The exact READY/session
        guard still governs writes. No callback or I/O runs under the Store lock.
        A false result permits only an unowned read-only Settings worker.
        """
        if type(thread) is not Thread or not callable(close):
            raise TypeError("exact worker thread and admission closer required")
        with self._lock:
            if thread in self._owner_release_workers:
                if self._owner_release_workers[thread] != close:
                    raise ValueError("worker admission closer changed")
                return True
            if self._owner_release_sealed or self._phase is not StoragePhase.READY:
                return False
            if not Thread.is_alive(thread):
                raise ValueError("owner-release worker must already be running")
            self._owner_release_workers[thread] = close
            self._advance_obligation_generation_locked()
            return True

    def _settle_owner_release_workers(self, progress: Event) -> None:
        # Registration is already sealed; retain the canonical registry through
        # physical return, even if closing admission raises or loses its return.
        with self._lock:
            workers = tuple(self._owner_release_workers.items())
        for thread, close in workers:
            close()
        while any(Thread.is_alive(thread) for thread, close in workers):
            # Observe from outside the worker's run frame. A completed Future,
            # callback or worker finally cannot certify Thread return. This
            # bounded worker-only wait progresses without GUI notification.
            progress.wait(0.05)
            progress.clear()

    def observe(self) -> StorageObservation:
        """Read-only barrier facts; never collect, retry, close or admit work."""
        with self._lock:
            if self._obligation_generation_pending:
                raise RuntimeError("storage observation generation update pending")
            queued, active, queue_generation = self._queue_observation_locked()
            attempts = {**self._create_attempts, **self._initial_attempts, **self._terminal_attempts}
            extra_jobs = sum(getattr(job, "attempt_id", None) not in attempts for job in queued)
            extra_jobs += int(active is not None and getattr(active, "attempt_id", None) not in attempts)
            handoffs = sum(not a.handed_off for a in self._create_attempts.values())
            handoffs += sum(not s.acknowledged for s in self._recovery_submissions.values())
            handoffs += sum(not s.acknowledged for s in self._rename_submissions.values())
            handoffs += sum(not a.handed_off for a in self._terminal_attempts.values())
            handoffs += sum(int(not a.receipt_handed_off) + int(
                a.result is not None and history_requirement(a.command, a.result) is HistoryRequirement.REQUIRED
                and not a.history_handed_off)
                for a in self._initial_attempts.values())
            private = sum(h.history is not None or h.raw_history is not None or h.pending_row is not None
                          for h in self._private_initial_history.values())
            private += sum(not s.acknowledged and s.initial_progress is not None for s in self._recovery_submissions.values())
            private += sum(command is not None for command in self._unknown_initial_commands.values())
            private += sum(command is not None for command in self._unknown_terminal_commands.values())
            closed = self._physically_closed_locked()
            closing_work = int(self._phase in (StoragePhase.STARTING, StoragePhase.CLOSING, StoragePhase.FAILED)
                               and not closed)
            return StorageObservation(
                self._owner_session_id, self._store_id, self._phase is StoragePhase.READY and not self._retention_fault,
                len(attempts) + len(self._write_admissions) + extra_jobs + closing_work,
                handoffs, private, closed, self._obligation_generation + queue_generation)

    def _advance_obligation_generation_locked(self) -> None:
        # Observation bookkeeping cannot interrupt an accepted physical duty.
        # A later lifecycle drive retries the increment; meanwhile observation
        # fails closed so an old barrier generation cannot authorize completion.
        try:
            self._obligation_generation += 1
        except MemoryError:
            self._obligation_generation_pending = True
        else:
            self._obligation_generation_pending = False

    def _physically_closed_locked(self) -> bool:
        return ((self._thread is None and self._phase is StoragePhase.CLOSED)
                or (self._physical_closed and self._thread_returned))

    def _queue_observation_locked(self) -> tuple[tuple[_StorageJob, ...], _StorageJob | None, int]:
        if self._thread is None:
            return (), None, 0
        if self._thread_construction_failed and self._phase in (StoragePhase.NOT_STARTED, StoragePhase.CLOSED):
            return (), None, 0  # no worker or command could have been admitted
        queue = self._thread.commands
        with queue.mutex:
            return tuple(job for job in queue.queue if job is not None), self._thread._active_job, queue.generation

    def observe_turn_attempt(self, attempt_id: str) -> TurnAttemptObservation:
        with self._lock:
            tracking = self._require_turn_tracking_locked(attempt_id)
            attempt = self._turn_attempt_locked(attempt_id)
            admission = self._write_admissions.get(attempt_id)
            if attempt is not None and (admission is None or admission.accepted):
                self._validate_turn_owner_locked(attempt_id, attempt)
            queued, active, _ = self._queue_observation_locked()
            executing = (any(getattr(job, "attempt_id", None) == attempt_id for job in queued)
                         or (active is not None and getattr(active, "attempt_id", None) == attempt_id))
            retired = tracking.submission_returned and attempt is None and not admission
            delivery = retired or (attempt is not None and attempt.state is AttemptState.DELIVERY_SETTLED)
            settled = (delivery and not executing and not admission and
                       (tracking.durability is not AttemptDurability.UNKNOWN or self._physically_closed_locked()))
            return TurnAttemptObservation(
                self._owner_session_id, attempt_id, tracking.logical_identity, settled, delivery,
                tracking.receipt_handed_off, tracking.history_handed_off,
                attempt_id in self._private_initial_history, retired, executing, admission is not None)

    def _require_turn_tracking_locked(self, attempt_id: str, *, known_attempt=False, mismatch_state=None):
        # Missing canonical tracking is contradictory only for an exact known
        # attempt. Retained UNKNOWN evidence survives retirement; the lifecycle
        # caller can also attest an attempt already owned by its ticket. A bare
        # unknown ID, including a reconciliation caller's ID, proves neither.
        tracking = self._turn_tracking.get(attempt_id)
        if tracking is None:
            if (known_attempt or self._turn_attempt_locked(attempt_id) is not None
                    or attempt_id in self._unknown_initial_receipts or attempt_id in self._unknown_initial_commands
                    or attempt_id in self._unknown_terminal_receipts or attempt_id in self._unknown_terminal_commands
                    or attempt_id in self._private_initial_history or attempt_id in self._turn_evidence_mismatches):
                self._latch_turn_evidence_mismatch_locked(attempt_id, mismatch_state=mismatch_state)
                raise StorageEvidenceMismatch("known Turn attempt tracking is missing")
            raise LookupError("Turn result is not held")
        return tracking

    def _require_result_owner_locked(self, attempt_id: str, result_owner, *,
                                     known_attempt=False, mismatch_state=None) -> None:
        tracking = self._require_turn_tracking_locked(
            attempt_id, known_attempt=known_attempt, mismatch_state=mismatch_state)
        if tracking.result_owner is not result_owner:
            if known_attempt and mismatch_state is not None:
                # An established exact owner is checking its immutable token;
                # this is changed provenance, not a competing collector's read.
                self._latch_turn_evidence_mismatch_locked(attempt_id, mismatch_state=mismatch_state)
                raise StorageEvidenceMismatch("known Turn attempt recipient changed")
            raise ResultCollectionDenied("result belongs to an exact lifecycle recipient")
        attempt = self._turn_attempt_locked(attempt_id)
        if (tracking.evidence_mismatch or (attempt is not None and attempt.evidence_mismatch)
                or attempt_id in self._turn_evidence_mismatches):
            self._latch_turn_evidence_mismatch_locked(attempt_id, mismatch_state=mismatch_state)
            raise StorageEvidenceMismatch("Turn attempt has contradictory evidence")

    def _turn_attempt_locked(self, attempt_id, *, expected_type=None):
        # All evidence entry points resolve the same exact owner, including an
        # admission whose normal registration is incomplete. Tracking carries
        # provenance/latches after retirement, never a replacement attempt.
        attempt = self._initial_attempts.get(attempt_id) or self._terminal_attempts.get(attempt_id)
        if attempt is None:
            admission = self._write_admissions.get(attempt_id)
            if admission is not None and (type(admission.attempt) is _InitialAttempt
                                          or type(admission.attempt) is _TerminalAttempt):
                attempt = admission.attempt
        return attempt if expected_type is None or type(attempt) is expected_type else None

    def turn_evidence_mismatch(self, attempt_id: str) -> bool:
        """Read existing contradiction slots without constructing an exception.

        This reports a positive fact only, including partial admission and
        post-retirement tracking. It neither validates evidence nor grants any
        semantic/physical completion; check_turn_evidence remains required.
        """
        with self._lock:
            attempt = self._turn_attempt_locked(attempt_id)
            tracking = self._turn_tracking.get(attempt_id)
            return bool((attempt is not None and attempt.evidence_mismatch)
                        or (tracking is not None and tracking.evidence_mismatch)
                        or attempt_id in self._turn_evidence_mismatches)

    @contextmanager
    def provider_entry_guard(self, store_id: str, attempts: tuple, *, mismatch_state):
        """Protect READY and existing evidence during a pure composed entry.

        The caller may only commit local runtime/evidence fields in this scope;
        no callback, SQL, observation, or authority restoration belongs here.
        """
        with self._lock:
            allowed = self._phase is StoragePhase.READY and not self._retention_fault and self._store_id == store_id
            if allowed:
                for aid, identity, recipient in attempts:
                    self._require_result_owner_locked(
                        aid, recipient, known_attempt=True, mismatch_state=mismatch_state,
                    )
                    tracking = self._require_turn_tracking_locked(aid, known_attempt=True, mismatch_state=mismatch_state)
                    if tracking.logical_identity != identity:
                        self._latch_turn_evidence_mismatch_locked(aid, mismatch_state=mismatch_state)
                        raise StorageEvidenceMismatch("entry attempt identity changed")
            yield allowed

    def _execution_admission_open_locked(self, store_id: str) -> bool:
        """Pure predicate; caller must hold provider_entry_guard's storage lock."""
        return self._phase is StoragePhase.READY and not self._retention_fault and self._store_id == store_id

    def execution_admission_current_locked(self, store_id: str, attempts: tuple, *, mismatch_state) -> bool:
        """Fresh canonical gate/provenance/latch predicate inside entry guard.

        No lock acquisition or observer callback: composed final leaves already
        hold the storage lock. Values are not reusable execution capabilities.
        """
        if not self._execution_admission_open_locked(store_id) or mismatch_state.evidence_mismatch:
            return False
        for aid, identity, recipient in attempts:
            self._require_result_owner_locked(
                aid, recipient, known_attempt=True, mismatch_state=mismatch_state)
            tracking = self._turn_tracking[aid]
            if tracking.logical_identity != identity:
                self._latch_turn_evidence_mismatch_locked(aid, mismatch_state=mismatch_state)
                raise StorageEvidenceMismatch("entry attempt identity changed")
        return not mismatch_state.evidence_mismatch

    def _latch_turn_evidence_mismatch_locked(self, attempt_id: str, *, mismatch_state=None) -> None:
        # Set preallocated slots FIRST. No subsequent allocation, diagnostic or
        # generation failure may downgrade the contradiction or allow repair to
        # erase it. The exact attempt covers a missing tracking registration;
        # tracking continues to own this fact after physical retirement.
        if mismatch_state is not None:
            mismatch_state.evidence_mismatch = True
        attempt = self._turn_attempt_locked(attempt_id)
        if attempt is not None:
            attempt.evidence_mismatch = True
        tracking = self._turn_tracking.get(attempt_id)
        if tracking is not None:
            tracking.evidence_mismatch = True
        try:
            self._turn_evidence_mismatches.add(attempt_id)
        except MemoryError:
            pass
        self._advance_obligation_generation_locked()

    def check_turn_evidence(self, attempt_id, logical_identity, *, result_owner=None,
                            known_attempt=False, mismatch_state=None) -> None:
        """Validate canonical provenance, latching before typed propagation.

        known_attempt is supplied only by the exact lifecycle owner with a
        previously owned submission/physical observation/receipt, never from
        arbitrary IDs. Its preallocated mismatch_state survives missing storage
        slots and allocation failure. Lookup failure alone is not a mismatch.
        """
        with self._lock:
            self._require_result_owner_locked(attempt_id, result_owner,
                known_attempt=known_attempt, mismatch_state=mismatch_state)
            if self._turn_tracking[attempt_id].logical_identity != logical_identity:
                self._latch_turn_evidence_mismatch_locked(attempt_id, mismatch_state=mismatch_state)
                raise StorageEvidenceMismatch("Turn tracking provenance changed")
            attempt = self._turn_attempt_locked(attempt_id)
            admission = self._write_admissions.get(attempt_id)
            if attempt is not None and (admission is None or admission.accepted):
                self._validate_turn_owner_locked(attempt_id, attempt)

    def _validate_turn_owner_locked(self, attempt_id: str, attempt) -> None:
        tracking = self._turn_tracking.get(attempt_id)
        try:
            index = self._initial_by_logical if type(attempt) is _InitialAttempt else self._terminal_by_logical
            if (tracking is None or tracking.logical_identity != attempt.logical_identity
                    or attempt.command.logical_identity != attempt.logical_identity
                    or type(attempt.admission_rejected) is not bool
                    or attempt.admission_rejected is not tracking.admission_rejected
                    or (not attempt.admission_rejected and index.get(attempt.logical_identity) != attempt_id)):
                attempt.evidence_mismatch = True
                raise StorageEvidenceMismatch("storage logical identity ownership mismatch")
            if attempt.result is not None:
                expected = InitialResult if type(attempt) is _InitialAttempt else TerminalResult
                if type(attempt.result) is not expected:
                    attempt.evidence_mismatch = True
                    raise StorageEvidenceMismatch("storage result type mismatch")
                validate_turn_receipt(attempt.command, attempt.result.receipt, self._owner_session_id, attempt_id,
                                      mismatch_state=attempt, admission_rejected=attempt.admission_rejected)
            if attempt.admission_rejected:
                receipt = None if attempt.result is None else attempt.result.receipt
                initial = type(attempt) is _InitialAttempt
                reason = InitialReason if initial else TerminalReason
                if (receipt is None or receipt.attempt_durability is not AttemptDurability.NOT_COMMITTED
                        or receipt.stage is not WriteStage.ADMISSION
                        or receipt.interpretation is not (InitialInterpretation.REJECTED if initial
                                                          else TerminalInterpretation.REJECTED)
                        or (receipt.initial_evidence if initial else receipt.terminal_evidence)
                            is not (InitialEvidence.UNDETERMINED if initial else TerminalEvidence.UNDETERMINED)
                        or type(receipt.reason) is not reason
                        or receipt.reason not in (reason.INVALID_COMMAND, reason.ADMISSION_CLOSED,
                                                  reason.STORE_ID_MISMATCH, reason.DUPLICATE_UNRESOLVED)):
                    attempt.evidence_mismatch = True
                    raise StorageEvidenceMismatch("unaccepted completion evidence mismatch")
        except StorageEvidenceMismatch:
            self._latch_turn_evidence_mismatch_locked(attempt_id)
            raise

    def _validate_turn_handoff_locked(self, attempt_id: str, attempt, delivered=_NO_DELIVERY,
                                      *, additional_sources=(), history=_NO_DELIVERY) -> None:
        """Validate all available sources before any handoff/retirement effect.

        The base Future read observes publication without acknowledging it.
        An unfinished/cancelled/failed publication leaves held-result recovery
        available. Contradictions remain latched after either source is repaired.
        Standalone primitives still report their typed conflict/domain results;
        lifecycle-managed results additionally satisfy the ingestion contract.
        """
        tracking = self._turn_tracking.get(attempt_id)
        if tracking is None:
            self._latch_turn_evidence_mismatch_locked(attempt_id)
            raise StorageEvidenceMismatch("unknown Turn attempt provenance")
        if tracking.evidence_mismatch or attempt.evidence_mismatch or attempt_id in self._turn_evidence_mismatches:
            self._latch_turn_evidence_mismatch_locked(attempt_id)
            raise StorageEvidenceMismatch("Turn attempt has contradictory evidence")
        try:
            self._validate_turn_owner_locked(attempt_id, attempt)
            held = attempt.result
            if held is None:
                raise LookupError("Turn result is not held")
            if not attempt.retention_complete:
                # A missing auxiliary registration during a mechanical failure
                # is pending work, not contradictory evidence.
                raise RuntimeError("Turn result retention is incomplete")
            sources = [held]
            if delivered is not _NO_DELIVERY:
                sources.append(delivered)
            sources.extend(additional_sources)
            future = attempt.future
            published = _published_future_result(future)
            if published is not _NO_DELIVERY:
                sources.append(published)
            for result in sources:
                if type(result) is not type(held):
                    attempt.evidence_mismatch = True
                    raise StorageEvidenceMismatch("publication result type mismatch")
                validate_turn_receipt(attempt.command, result.receipt, self._owner_session_id, attempt_id,
                                      mismatch_state=attempt, admission_rejected=attempt.admission_rejected)
                if tracking.result_owner is not None:
                    validate_turn_result(attempt.command, result, mismatch_state=attempt)
                validate_turn_result_agreement(held, result, mismatch_state=attempt)
            if history is not _NO_DELIVERY:
                validate_initial_history(attempt.command, held, history, mismatch_state=attempt)
        except StorageEvidenceMismatch:
            self._latch_turn_evidence_mismatch_locked(attempt_id)
            raise

    def validate_turn_result_sources(self, attempt_id: str, sources, *,
                                     result_owner=None, history=_NO_DELIVERY, submission=None) -> _TurnValidation:
        """Compare staged collection/cache values without acknowledging them."""
        with self._lock:
            self._require_result_owner_locked(attempt_id, result_owner)
            attempt = self._turn_attempt_locked(attempt_id)
            if attempt is None:
                raise LookupError("Turn result is not held")
            if submission is not None:
                expected = InitialSubmission if type(attempt) is _InitialAttempt else TerminalSubmission
                if type(submission) is not expected or submission.attempt_id != attempt_id:
                    self._latch_turn_evidence_mismatch_locked(attempt_id)
                    raise StorageEvidenceMismatch("submission provenance mismatch")
                future = submission.future
                published = _published_future_result(future)
                if published is not _NO_DELIVERY:
                    sources = (*sources, published)
            self._validate_turn_handoff_locked(attempt_id, attempt,
                                               additional_sources=sources, history=history)
            return self._turn_validation_locked(attempt_id, attempt, submission)

    def _turn_validation_locked(self, attempt_id, attempt, submission):
        future = attempt.future if submission is None else submission.future
        return _TurnValidation(attempt, self._turn_tracking[attempt_id], attempt.result,
                               future, _published_future_result(future),
                               attempt.future, _published_future_result(attempt.future))

    @contextmanager
    def turn_result_ingestion(self, submission, result, validation, *, result_owner=None,
                              history=_NO_DELIVERY):
        """Final freshness check and callback-free semantic commit share a lock.

        The caller may only assign precomputed owner fields inside this scope:
        no clocks, adapters, observers, generation updates or external callbacks.
        Delivery/queue progress does not invalidate immutable evidence. Source
        replacement and a persistent contradiction do, even after repair.
        """
        with self._lock:
            aid = submission.attempt_id
            self._require_result_owner_locked(aid, result_owner)
            attempt = self._turn_attempt_locked(aid)
            if attempt is None:
                self._latch_turn_evidence_mismatch_locked(aid)
                raise StorageEvidenceMismatch("validated Turn holder disappeared")
            # Publication itself is separately synchronized from the store.
            with attempt.future._condition, submission.future._condition:
                sources = (result,)
                future = submission.future
                published = _published_future_result(future)
                if published is not _NO_DELIVERY:
                    sources = (*sources, published)
                self._validate_turn_handoff_locked(aid, attempt, additional_sources=sources, history=history)
                current = self._turn_validation_locked(aid, attempt, submission)
                if (type(validation) is not _TurnValidation or current.attempt is not validation.attempt
                        or current.tracking is not validation.tracking or current.result is not validation.result
                        or current.future is not validation.future
                        or current.holder_future is not validation.holder_future
                        or (validation.published is not _NO_DELIVERY
                            and current.published is not validation.published)
                        or (validation.holder_published is not _NO_DELIVERY
                            and current.holder_published is not validation.holder_published)):
                    self._latch_turn_evidence_mismatch_locked(aid)
                    raise StorageEvidenceMismatch("validated Turn source set changed")
                yield

    def read_turn_result(self, submission: InitialSubmission | TerminalSubmission, *,
                         result_owner=None, handoff=True):
        """Read publication; managed ingestion can defer acknowledgement."""
        with self._lock:
            if submission.attempt_id not in self._turn_tracking:
                if self._turn_attempt_locked(submission.attempt_id) is not None:
                    self._latch_turn_evidence_mismatch_locked(submission.attempt_id)
                raise StorageEvidenceMismatch("unknown submission provenance")
            self._require_result_owner_locked(submission.attempt_id, result_owner)
        result = _published_future_result(submission.future)
        if result is _NO_DELIVERY:
            raise LookupError("Turn publication is unavailable")
        if not handoff:
            self.validate_turn_result_sources(submission.attempt_id, (result,), result_owner=result_owner)
            return result
        if type(submission) is InitialSubmission:
            self._acknowledge_initial_receipt(submission.attempt_id, result, result_owner)
        elif type(submission) is TerminalSubmission:
            self._acknowledge_terminal_result(submission.attempt_id, result, result_owner)
        else:
            with self._lock:
                self._latch_turn_evidence_mismatch_locked(submission.attempt_id)
            raise StorageEvidenceMismatch("unknown submission type")
        return result

    def recover_turn_result_retention(self, submission: InitialSubmission | TerminalSubmission, *,
                                      result_owner=None) -> None:
        """Redrive the same holder; never enqueue another business write.

        Accepted work is resumed on its owner QThread. Unaccepted completion
        holders have no worker job and can finish their registration here.
        Publication/callbacks always run outside the storage lock.
        """
        rejected = False
        with self._lock:
            aid = submission.attempt_id
            self._require_result_owner_locked(aid, result_owner)
            attempt = self._turn_attempt_locked(aid)
            if attempt is None or attempt.retention_complete:
                return
            self._validate_turn_owner_locked(aid, attempt)
            if attempt.admission_rejected:
                if attempt.result is None:
                    return
                self._retain_turn_result_locked(aid, attempt.result)
                rejected = True
            elif self._thread is not None and not self._thread_returned:
                self._thread._settlement_retry.set()
        if rejected:
            try:
                if type(submission) is InitialSubmission:
                    self._deliver_initial_result(aid)
                else:
                    self._deliver_terminal_result(aid)
            finally:
                with self._lock:
                    if attempt.state is AttemptState.RESULT_HELD:
                        # A delivery-helper entry failure has no worker job to
                        # finalize it. Settle that failed delivery, preserving
                        # the fully retained holder for explicit collection.
                        attempt.state = AttemptState.DELIVERY_SETTLED
                        attempt.delivery_failure = (InitialReason.RESULT_DELIVERY_FAILED
                            if type(submission) is InitialSubmission else TerminalReason.RESULT_DELIVERY_FAILED)
                        self._advance_obligation_generation_locked()

    def acknowledge_turn_result(self, submission: InitialSubmission | TerminalSubmission, result, *,
                                result_owner=None, history=_NO_DELIVERY) -> None:
        """Acknowledge already validated ingestion, then redrive retirement.

        No adapter collection is performed here: its returned value was compared
        while the canonical holder still existed. Mechanical cleanup exceptions
        remain retryable; typed contradictions keep the persistent latch.
        """
        with self._lock:
            self._require_result_owner_locked(submission.attempt_id, result_owner)
            attempt = self._turn_attempt_locked(submission.attempt_id)
            if attempt is None:
                raise LookupError("Turn result is not held")
            sources = [result]
            future = submission.future
            published = _published_future_result(future)
            if published is not _NO_DELIVERY:
                sources.append(published)
            self._validate_turn_handoff_locked(submission.attempt_id, attempt,
                                               additional_sources=sources, history=history)
            self._advance_obligation_generation_locked()
            if type(attempt) is _InitialAttempt:
                self._handoff_initial_receipt_locked(attempt)
                if history is not _NO_DELIVERY:
                    self._handoff_initial_history_locked(attempt)
            else:
                self._handoff_terminal_result_locked(attempt)

    def release_unknown_turn_command(self, receipt: InitialReceipt | TerminalReceipt, *, result_owner=None) -> None:
        """Release replay payload only after the lifecycle owner resolved it.

        The detached UNKNOWN receipt is preserved. This grants no write or
        recovery authority and is deliberately separate from result collection.
        """
        if type(receipt) not in (InitialReceipt, TerminalReceipt) or receipt.attempt_durability is not AttemptDurability.UNKNOWN:
            raise TypeError("a typed original UNKNOWN receipt is required")
        with self._lock:
            self._require_result_owner_locked(receipt.attempt_id, result_owner)
            if receipt.owner_session_id != self._owner_session_id:
                self._latch_turn_evidence_mismatch_locked(receipt.attempt_id)
                raise StorageEvidenceMismatch("unknown receipt owner mismatch")
            if self._phase is not StoragePhase.CLOSED:
                raise ValueError("original owner is not physically closed")
            receipts = self._unknown_initial_receipts if type(receipt) is InitialReceipt else self._unknown_terminal_receipts
            commands = self._unknown_initial_commands if type(receipt) is InitialReceipt else self._unknown_terminal_commands
            if receipts.get(receipt.attempt_id) != receipt:
                self._latch_turn_evidence_mismatch_locked(receipt.attempt_id)
                raise StorageEvidenceMismatch("unknown receipt provenance mismatch")
            commands.pop(receipt.attempt_id, None)
            self._advance_obligation_generation_locked()

    def _fail_closed(self) -> None:
        with self._lock:
            self._advance_obligation_generation_locked()
            if self._phase != StoragePhase.CLOSING:
                self._phase = StoragePhase.FAILED

    def _register_write_admission_locked(self, admission: _WriteAdmission,
                                         job: _CreateJob | _InitialJob | _TerminalJob) -> None:
        # If this first allocation fails, no registration has started. After
        # it succeeds, every exit has an exact store-owned retry path.
        attempt_id = admission.attempt_id
        self._write_admissions[attempt_id] = admission
        try:
            admission.attempts[attempt_id] = admission.attempt
            admission.by_logical[admission.attempt.logical_identity] = attempt_id
            for registry, value in admission.reservations:
                registry[attempt_id] = value
            admission.queue.put(job)
        except BaseException as exc:
            if not admission.accepted:
                admission.failure = exc
                admission.attempt.state = AttemptState.SETTLING
            else:
                # The queue already owns this job; rollback would orphan it.
                admission.cleanup_failure = exc
        else:
            del self._write_admissions[attempt_id]

    def _retry_write_admission(self, admission: _WriteAdmission) -> None:
        publish = False
        with self._lock:
            self._advance_obligation_generation_locked()
            attempt_id = admission.attempt_id
            if self._write_admissions.get(attempt_id) is not admission:
                return
            if admission.accepted:
                try:
                    admission.queue._wake_accepted()
                except BaseException as exc:
                    admission.cleanup_failure = exc
                else:
                    del self._write_admissions[attempt_id]
                return
            try:
                if not admission.cleanup_done:
                    # Hash/equality and removal can fail, even after removal.
                    # Repeat exact-owner checks; never remove a successor's
                    # logical reservation when retrying an older admission.
                    logical_identity = admission.attempt.logical_identity
                    if admission.by_logical.get(logical_identity) == attempt_id:
                        admission.by_logical.pop(logical_identity)
                    for registry, _ in admission.reservations:
                        registry.pop(attempt_id, None)
                    admission.attempts.pop(attempt_id, None)
                    admission.cleanup_done = True
                    admission.cleanup_failure = None
            except BaseException as exc:
                admission.cleanup_failure = exc
            # Cleanup failure must not skip Future completion. Callbacks run
            # outside the store lock; an in-flight publisher is itself owned.
            if not admission.completion_settled and not admission.completion_active:
                admission.completion_active = True
                publish = True
        if publish:
            failure = None
            try:
                if not admission.attempt.future.done():
                    assert admission.failure is not None
                    admission.attempt.future.set_exception(admission.failure)
            except BaseException as exc:
                failure = exc
            finally:
                with self._lock:
                    admission.completion_active = False
                    admission.completion_settled = Future.done(admission.attempt.future)
                    admission.completion_failure = failure
                    self._advance_obligation_generation_locked()
        with self._lock:
            self._advance_obligation_generation_locked()
            if (self._write_admissions.get(attempt_id) is admission
                    and admission.cleanup_done and admission.completion_settled):
                admission.attempt.state = AttemptState.RETIRED
                del self._write_admissions[attempt_id]

    def _retry_pending_write_admissions(self) -> None:
        with self._lock:
            self._advance_obligation_generation_locked()
            pending = tuple(self._write_admissions.values())
        for admission in pending:
            self._retry_write_admission(admission)

    def retry_admission_rollbacks(self) -> None:
        """Re-drive partial write admission cleanup and failure publication."""
        self._retry_pending_write_admissions()
        with self._lock:
            self._advance_obligation_generation_locked()
            if self._write_admissions:
                admission = next(iter(self._write_admissions.values()))
                raise RuntimeError("storage admission rollback pending") from (
                    admission.cleanup_failure or admission.completion_failure)

    def _mark_create_state(self, attempt_id: str, state: AttemptState) -> None:
        with self._lock:
            self._advance_obligation_generation_locked()
            self._create_attempts[attempt_id].state = state

    def _mark_initial_state(self, attempt_id: str, state: AttemptState) -> None:
        with self._lock:
            self._advance_obligation_generation_locked()
            self._initial_attempts[attempt_id].state = state

    def _hold_initial_result(self, attempt_id: str, result: InitialResult) -> None:
        with self._lock:
            self._advance_obligation_generation_locked()
            self._retain_turn_result_locked(attempt_id, result)

    def _retain_turn_result_locked(self, attempt_id, result) -> None:
        attempt = self._turn_attempt_locked(attempt_id)
        if attempt.result is not None and attempt.result is not result:
            self._latch_turn_evidence_mismatch_locked(attempt_id)
            raise StorageEvidenceMismatch("acquired Turn result changed during retention")
        # Own the exact result before any auxiliary registration can fail.
        attempt.result = result
        if attempt.retention_complete:
            return
        attempt.state = AttemptState.RESULT_HELD
        if not attempt.tracking_retained:
            self._track_turn_result_locked(attempt_id, result)
        initial = type(attempt) is _InitialAttempt
        receipts = self._unknown_initial_receipts if initial else self._unknown_terminal_receipts
        commands = self._unknown_initial_commands if initial else self._unknown_terminal_commands
        if result.receipt.attempt_durability is AttemptDurability.UNKNOWN:
            # Existing reserved None slots are pending registrations. Exact
            # successful entries are left alone, including a write that raised
            # after installing its value. Conflicts retain the persistent latch.
            self._register_retained_turn_evidence_locked(attempt_id, receipts, result.receipt)
            self._register_retained_turn_evidence_locked(attempt_id, commands, attempt.command)
        else:
            receipts.pop(attempt_id, None)
            commands.pop(attempt_id, None)
        attempt.retention_complete = True
        self._advance_obligation_generation_locked()

    def _register_retained_turn_evidence_locked(self, attempt_id, registry, value) -> None:
        retained = registry.get(attempt_id)
        if retained is value:
            return
        if retained is not None:
            self._latch_turn_evidence_mismatch_locked(attempt_id)
            raise StorageEvidenceMismatch("conflicting retained Turn evidence")
        registry[attempt_id] = value

    def _settle_private_initial_history_locked(self) -> None:
        # Called only after the connection and exclusive owner are released.
        for attempt_id, holder in tuple(self._private_initial_history.items()):
            holder.physical_settled = True
            self._release_private_initial_history_locked(attempt_id)

    def _release_private_initial_history_locked(self, attempt_id: str) -> None:
        holder = self._private_initial_history.get(attempt_id)
        if (holder is not None and holder.physical_settled
                and holder.delivery_settled and holder.result_handed_off):
            del self._private_initial_history[attempt_id]

    def _settle_private_initial_delivery_locked(self, attempt_id: str) -> None:
        holder = self._private_initial_history.get(attempt_id)
        if holder is not None:
            holder.delivery_settled = True
            self._release_private_initial_history_locked(attempt_id)

    def _retire_initial_locked(self, attempt_id: str) -> None:
        attempt = self._turn_attempt_locked(attempt_id, expected_type=_InitialAttempt)
        if attempt is None:
            raise KeyError(attempt_id)
        assert attempt.result is not None
        self._validate_turn_handoff_locked(attempt_id, attempt)
        try:
            _retire_attempt_locked(self._initial_attempts, self._initial_by_logical,
                                   attempt.result.receipt.attempt_id, attempt.logical_identity,
                                   admission_rejected=attempt.admission_rejected)
        except StorageEvidenceMismatch:
            self._latch_turn_evidence_mismatch_locked(attempt_id)
            raise

    def _try_retire_initial_locked(self, attempt_id: str, *,
                                   receipt_handoff: bool = False,
                                   history_handoff: bool = False) -> None:
        attempt = self._turn_attempt_locked(attempt_id, expected_type=_InitialAttempt)
        if attempt is None:
            raise KeyError(attempt_id)
        # Proposed handoffs make this call eligible for retirement; they are
        # not successful handoffs until its fallible logical cleanup returns.
        if (attempt.state is AttemptState.DELIVERY_SETTLED
                and (attempt.receipt_handed_off or receipt_handoff)
                and (attempt.result is None or attempt.result.history_input is None
                     or attempt.history_handed_off or history_handoff)):
            self._retire_initial_locked(attempt_id)

    def _handoff_initial_receipt_locked(self, attempt: _InitialAttempt) -> None:
        assert attempt.result is not None
        # Bind the holder and canonical str ID while the exact owner is still
        # registered. Never run a caller-supplied ID's hash after retirement.
        attempt_id = attempt.result.receipt.attempt_id
        holder = self._private_initial_history.get(attempt_id)
        self._try_retire_initial_locked(attempt_id, receipt_handoff=True)
        # From here to return, only slot assignments and built-in dict removal
        # with the registered str key remain. A failed retirement reaches none
        # of these successful-handoff effects, leaving result/history retryable.
        attempt.receipt_handed_off = True
        self._turn_tracking[attempt_id].receipt_handed_off = True
        if holder is not None:
            holder.result_handed_off = True
            if holder.physical_settled and holder.delivery_settled:
                del self._private_initial_history[attempt_id]

    def _acknowledge_initial_receipt(self, attempt_id: str, result: InitialResult, result_owner=None) -> None:
        with self._lock:
            self._require_result_owner_locked(attempt_id, result_owner)
            self._advance_obligation_generation_locked()
            attempt = self._turn_attempt_locked(attempt_id, expected_type=_InitialAttempt)
            if attempt is not None:
                self._validate_turn_handoff_locked(attempt_id, attempt, result)
                self._handoff_initial_receipt_locked(attempt)
            elif attempt_id in self._turn_tracking:
                self._turn_tracking[attempt_id].receipt_handed_off = True

    def _deliver_initial_result(self, attempt_id: str) -> None:
        with self._lock:
            self._advance_obligation_generation_locked()
            attempt = self._initial_attempts[attempt_id]
            if not attempt.retention_complete:
                raise RuntimeError("initial result retention is incomplete")
            attempt.state = AttemptState.DELIVERY_PENDING
            result, future = attempt.result, attempt.future
        assert result is not None
        try:
            self._hook("initial_result_held")
            self._hook("initial_delivery_pending")
            future.set_result(result)
        except BaseException:
            with self._lock:
                self._advance_obligation_generation_locked()
                attempt.delivery_failure = InitialReason.RESULT_DELIVERY_FAILED
        finally:
            # Only the worker returning from hooks/publication/callbacks can
            # settle delivery, including failure. Collection is independent.
            with self._lock:
                attempt.state = AttemptState.DELIVERY_SETTLED
                self._advance_obligation_generation_locked()
                self._settle_private_initial_delivery_locked(attempt_id)
                self._try_retire_initial_locked(attempt_id)

    def collect_initial_result(self, attempt_id: str, *, result_owner=None, handoff=True) -> InitialResult:
        """Recover held evidence; handoff=False stages it without retirement."""
        with self._lock:
            self._require_result_owner_locked(attempt_id, result_owner)
            if handoff:
                self._advance_obligation_generation_locked()
            attempt = self._turn_attempt_locked(attempt_id, expected_type=_InitialAttempt)
            if attempt is None or attempt.result is None:
                raise LookupError("initial result is not held")
            self._validate_turn_handoff_locked(attempt_id, attempt)
            if not handoff:
                return attempt.result
            if not (attempt.state is AttemptState.DELIVERY_SETTLED or
                    (attempt.state is AttemptState.DELIVERY_PENDING
                     and attempt.delivery_failure is InitialReason.RESULT_HOLDING_FAILED)):
                raise RuntimeError("initial delivery is still executing")
            result = attempt.result
            self._handoff_initial_receipt_locked(attempt)
            return result

    def _handoff_initial_history_locked(self, attempt: _InitialAttempt) -> None:
        self._try_retire_initial_locked(attempt.result.receipt.attempt_id, history_handoff=True)
        attempt.history_handed_off = True
        self._turn_tracking[attempt.result.receipt.attempt_id].history_handed_off = True

    def collect_initial_history_input(self, attempt_id: str, *, result_owner=None, handoff=True) -> InitialHistoryInput:
        """Obtain original history, with optional deferred acknowledgement."""
        with self._lock:
            self._require_result_owner_locked(attempt_id, result_owner)
            if handoff:
                self._advance_obligation_generation_locked()
            attempt = self._turn_attempt_locked(attempt_id, expected_type=_InitialAttempt)
            if attempt is None or attempt.result is None:
                raise LookupError("original history input is not held")
            self._validate_turn_handoff_locked(attempt_id, attempt)
            if attempt.result.history_input is None:
                raise LookupError("original history input is not held")
            if not handoff:
                return attempt.result.history_input
            if (attempt.state is not AttemptState.DELIVERY_SETTLED
                    and not attempt.receipt_handed_off):
                raise RuntimeError("initial result delivery is unsettled")
            history = attempt.result.history_input
            self._handoff_initial_history_locked(attempt)
            return history

    def initial_attempt_status(self, attempt_id: str) -> tuple[AttemptState, InitialReason | None] | None:
        with self._lock:
            attempt = self._initial_attempts.get(attempt_id)
            return None if attempt is None else (attempt.state, attempt.delivery_failure)

    def pending_initial_results(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(aid for aid, attempt in self._initial_attempts.items()
                         if attempt.result is not None)

    def _hold_create_result(self, attempt_id: str, receipt: CreateReceipt) -> None:
        with self._lock:
            self._advance_obligation_generation_locked()
            self._retain_create_receipt_locked(attempt_id, receipt)

    def _retain_create_receipt_locked(self, attempt_id, receipt) -> None:
        attempt = self._create_attempts[attempt_id]
        if attempt.receipt is not None and attempt.receipt is not receipt:
            raise StorageEvidenceMismatch("acquired create receipt changed during retention")
        attempt.receipt = receipt
        if attempt.retention_complete:
            return
        attempt.state = AttemptState.RESULT_HELD
        if receipt.attempt_durability is AttemptDurability.UNKNOWN:
            if self._unknown_receipts.get(attempt_id) is not receipt:
                self._unknown_receipts[attempt_id] = receipt
        else:
            self._unknown_receipts.pop(attempt_id, None)
        attempt.retention_complete = True

    def _mark_terminal_state(self, attempt_id: str, state: AttemptState) -> None:
        with self._lock:
            self._advance_obligation_generation_locked()
            self._terminal_attempts[attempt_id].state = state

    def _hold_terminal_result(self, attempt_id: str, result: TerminalResult) -> None:
        with self._lock:
            self._advance_obligation_generation_locked()
            self._retain_turn_result_locked(attempt_id, result)

    def _retire_terminal_locked(self, attempt_id: str) -> None:
        attempt = self._turn_attempt_locked(attempt_id, expected_type=_TerminalAttempt)
        if attempt is None:
            raise KeyError(attempt_id)
        assert attempt.result is not None
        self._validate_turn_handoff_locked(attempt_id, attempt)
        try:
            _retire_attempt_locked(self._terminal_attempts, self._terminal_by_logical,
                                   attempt.result.receipt.attempt_id, attempt.logical_identity,
                                   admission_rejected=attempt.admission_rejected)
        except StorageEvidenceMismatch:
            self._latch_turn_evidence_mismatch_locked(attempt_id)
            raise

    def _handoff_terminal_result_locked(self, attempt: _TerminalAttempt) -> None:
        assert attempt.result is not None
        if attempt.state is AttemptState.DELIVERY_SETTLED:
            self._retire_terminal_locked(attempt.result.receipt.attempt_id)
        attempt.handed_off = True
        self._turn_tracking[attempt.result.receipt.attempt_id].receipt_handed_off = True

    def _acknowledge_terminal_result(self, attempt_id: str, result: TerminalResult, result_owner=None) -> None:
        with self._lock:
            self._require_result_owner_locked(attempt_id, result_owner)
            self._advance_obligation_generation_locked()
            attempt = self._turn_attempt_locked(attempt_id, expected_type=_TerminalAttempt)
            if attempt is not None:
                self._validate_turn_handoff_locked(attempt_id, attempt, result)
                self._handoff_terminal_result_locked(attempt)
            elif attempt_id in self._turn_tracking:
                self._turn_tracking[attempt_id].receipt_handed_off = True

    def _track_turn_result_locked(self, attempt_id: str, result: InitialResult | TerminalResult) -> None:
        tracking = self._turn_tracking[attempt_id]
        tracking.durability = result.receipt.attempt_durability
        if (isinstance(result, InitialResult) and history_requirement(
                self._initial_attempts[attempt_id].command, result) is HistoryRequirement.REQUIRED):
            tracking.history_handed_off = False
        self._turn_attempt_locked(attempt_id).tracking_retained = True

    def _deliver_terminal_result(self, attempt_id: str) -> None:
        with self._lock:
            self._advance_obligation_generation_locked()
            attempt = self._terminal_attempts[attempt_id]
            if not attempt.retention_complete:
                raise RuntimeError("terminal result retention is incomplete")
            attempt.state = AttemptState.DELIVERY_PENDING
            result, future = attempt.result, attempt.future
        assert result is not None
        try:
            self._hook("terminal_result_held")
            self._hook("terminal_delivery_pending")
            future.set_result(result)
        except BaseException:
            with self._lock:
                self._advance_obligation_generation_locked()
                attempt.delivery_failure = TerminalReason.RESULT_DELIVERY_FAILED
        finally:
            with self._lock:
                attempt.state = AttemptState.DELIVERY_SETTLED
                self._advance_obligation_generation_locked()
                if attempt.handed_off:
                    self._retire_terminal_locked(attempt_id)

    def collect_terminal_result(self, attempt_id: str, *, result_owner=None, handoff=True) -> TerminalResult:
        """Recover held evidence; handoff=False stages it without retirement."""
        with self._lock:
            self._require_result_owner_locked(attempt_id, result_owner)
            if handoff:
                self._advance_obligation_generation_locked()
            attempt = self._turn_attempt_locked(attempt_id, expected_type=_TerminalAttempt)
            if attempt is None or attempt.result is None:
                raise LookupError("terminal result is not held")
            self._validate_turn_handoff_locked(attempt_id, attempt)
            if not handoff:
                return attempt.result
            if not (attempt.state is AttemptState.DELIVERY_SETTLED or
                    (attempt.state is AttemptState.DELIVERY_PENDING
                     and attempt.delivery_failure is TerminalReason.RESULT_HOLDING_FAILED)):
                raise RuntimeError("terminal delivery is still executing")
            result = attempt.result
            self._handoff_terminal_result_locked(attempt)
            return result

    def terminal_attempt_status(self, attempt_id: str) -> tuple[AttemptState, TerminalReason | None] | None:
        with self._lock:
            attempt = self._terminal_attempts.get(attempt_id)
            return None if attempt is None else (attempt.state, attempt.delivery_failure)

    def pending_terminal_results(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(aid for aid, attempt in self._terminal_attempts.items() if attempt.result is not None)

    def _retire_create_locked(self, attempt_id: str) -> None:
        attempt = self._create_attempts[attempt_id]
        assert attempt.receipt is not None
        _retire_attempt_locked(self._create_attempts, self._create_by_logical,
                               attempt.receipt.attempt_id, attempt.logical_identity)

    def _acknowledge_create_result(self, attempt_id: str) -> None:
        with self._lock:
            self._advance_obligation_generation_locked()
            attempt = self._create_attempts.get(attempt_id)
            if attempt is None:
                return
            self._handoff_create_result_locked(attempt)

    def _handoff_create_result_locked(self, attempt: _CreateAttempt) -> None:
        if not attempt.retention_complete:
            raise RuntimeError("create result retention is incomplete")
        assert attempt.receipt is not None
        if attempt.state is AttemptState.DELIVERY_SETTLED:
            self._retire_create_locked(attempt.receipt.attempt_id)
        # Preserve retryability if the fallible retirement above did not finish.
        attempt.handed_off = True

    def _deliver_create_result(self, attempt_id: str) -> None:
        with self._lock:
            self._advance_obligation_generation_locked()
            attempt = self._create_attempts[attempt_id]
            if not attempt.retention_complete:
                raise RuntimeError("create result retention is incomplete")
            attempt.state = AttemptState.DELIVERY_PENDING
            receipt = attempt.receipt
            future = attempt.future
        assert receipt is not None
        try:
            self._hook("create_result_held")
            self._hook("create_delivery_pending")
            future.set_result(receipt)
        except BaseException:
            with self._lock:
                self._advance_obligation_generation_locked()
                attempt.delivery_failure = CreateReason.RESULT_DELIVERY_FAILED
        finally:
            with self._lock:
                attempt.state = AttemptState.DELIVERY_SETTLED
                self._advance_obligation_generation_locked()
                if attempt.handed_off:
                    self._retire_create_locked(attempt_id)

    def collect_create_result(self, attempt_id: str) -> CreateReceipt:
        """Explicit handoff when the public Future was cancelled or delivery failed."""
        with self._lock:
            self._advance_obligation_generation_locked()
            attempt = self._create_attempts.get(attempt_id)
            if attempt is None or attempt.receipt is None:
                raise LookupError("create result is not held")
            if not attempt.retention_complete:
                raise RuntimeError("create result retention is incomplete")
            if not (attempt.state is AttemptState.DELIVERY_SETTLED or
                    (attempt.state is AttemptState.DELIVERY_PENDING
                     and attempt.delivery_failure is CreateReason.RESULT_HOLDING_FAILED)):
                raise RuntimeError("create delivery is still executing")
            receipt = attempt.receipt
            self._handoff_create_result_locked(attempt)
            return receipt

    def create_attempt_status(self, attempt_id: str) -> tuple[AttemptState, CreateReason | None] | None:
        with self._lock:
            attempt = self._create_attempts.get(attempt_id)
            return None if attempt is None else (attempt.state, attempt.delivery_failure)

    def pending_create_results(self) -> tuple[str, ...]:
        """Owner-visible held receipts, including results whose Future was dropped."""
        with self._lock:
            return tuple(attempt_id for attempt_id, attempt in self._create_attempts.items()
                         if attempt.receipt is not None)

    def prepare_qt_resources(self) -> None:
        """Allocate the GUI-owned wrapper without starting I/O or admission."""
        with self._lock:
            if self._phase is not StoragePhase.NOT_STARTED:
                raise RuntimeError("storage already started or closed")
            if self._thread_construction_failed:
                raise RuntimeError("storage wrapper construction failed")
            if self._thread is None:
                self._allocate_thread_locked()
            elif QThread.currentThread() != self._thread.thread():
                raise RuntimeError("storage preparation requires its Qt owner thread")

    def _allocate_thread_locked(self):
        thread = _StorageThread.__new__(_StorageThread)
        self._thread = thread  # custody precedes even the Qt constructor
        try:
            _StorageThread.__init__(thread, self)
        except BaseException:
            self._thread_construction_failed = True
            raise

    def start(self, *, recovery=False) -> Future[StartResult]:
        with self._lock:
            self._advance_obligation_generation_locked()
            if self._phase != StoragePhase.NOT_STARTED:
                raise RuntimeError("storage already started or closed")
            if self._thread_construction_failed:
                raise RuntimeError("storage wrapper construction failed")
            if self._thread is not None and QThread.currentThread() != self._thread.thread():
                raise RuntimeError("storage start requires its prepared Qt owner thread")
            if self._thread is None:
                self._allocate_thread_locked()
            self._phase = StoragePhase.STARTING
            self._recovery_enabled = bool(recovery) and self._inspection_source is None
            with _active_store_lock:
                _active_stores.add(self)
            try:
                self._thread.start()
            except BaseException:
                # Native launch may have succeeded before the caller lost its
                # return. Positive Qt lifecycle evidence keeps the exact owner
                # and its Future; an exception is not physical-close evidence.
                if QThread.isRunning(self._thread) or QThread.isFinished(self._thread):
                    return self._start_future
                with _active_store_lock:
                    _active_stores.discard(self)
                self._phase = StoragePhase.FAILED
                self._physical_closed = True
                self._settlement_attempt.set()
                self._start_future.set_result(StartResult(Admission.RECOVERY_BLOCKED, False, "thread start failed"))
        return self._start_future

    def start_recovery(self, expected_store_id: str) -> Future[StartResult]:
        if type(expected_store_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", expected_store_id):
            raise ValueError("invalid fixed recovery store")
        self._recovery_expected_store = expected_store_id
        return self.start(recovery=True)

    @property
    def maintenance_source_digest(self):
        return self._maintenance_source_digest

    def start_maintenance(self, request, *, file_call=None, file_session=None):
        """Explicit isolated 1→2 startup, never ordinary Startup/inspection."""
        from app.services.schema_maintenance import MaintenanceRequest
        if type(request) is not MaintenanceRequest or self._app_root is None:
            raise ValueError("exact isolated maintenance request required")
        request.validate()
        if str(Path(self._app_root).absolute() / "conversations" / "conversations.sqlite3") != request.database:
            raise ValueError("maintenance target mismatch")
        with self._lock:
            if self._phase is not StoragePhase.NOT_STARTED or self._inspection_source is not None:
                raise RuntimeError("maintenance owner already used")
            self._maintenance_request = request
            self._maintenance_file_call = file_call or (lambda call: call())
            self._maintenance_file_session = file_session
        return self.start()

    def defer_maintenance(self):
        """Monotonic shutdown veto; settlement/evidence publication still run."""
        self._maintenance_cancel.set()

    def original_order_evidence(self, attempt_id):
        with self._lock:
            value = self._initial_order_evidence.get(attempt_id)
            return None if value is None else dict(value)

    def prepare_recovery(self, action, entry, result_owner, *, source_entry=None):
        from app.services.emergency_files import encode, validate_entry
        if type(action) is not RecoveryAction:
            raise TypeError("typed recovery action required")
        validate_entry(entry)
        payload = encode(entry)
        source = encode(source_entry or entry)
        submission = RecoverySubmission(result_owner, action, payload, sha256(source).hexdigest(),
            source_payload=source, store=self)
        with self._lock:
            self._recovery_candidates[submission.operation_id] = submission
        return submission

    def submit_recovery(self, submission):
        if type(submission) is not RecoverySubmission:
            raise TypeError("exact historical submission required")
        with self._lock:
            if (submission.store is not self or self._recovery_candidates.get(submission.operation_id) is not submission
                    or submission.source_authorization is not submission.owner):
                raise ValueError("unsealed recovery source")
            if submission.accepted:
                if self._recovery_submissions.get(submission.operation_id) is not submission:
                    raise ValueError("foreign recovery operation")
                return submission
            if self._phase not in (StoragePhase.READY, StoragePhase.RECOVERY):
                raise StorageClosedError("limited recovery admission closed")
            if self._inspection_source is not None:
                raise StorageClosedError("inspection remains read-only")
            self._recovery_submissions[submission.operation_id] = submission
            self._advance_obligation_generation_locked()
            try:
                self._thread.commands.put(_RecoveryJob(submission))
            except BaseException:
                if submission.accepted:
                    self._thread.commands._wake_accepted()
                else:
                    self._recovery_submissions.pop(submission.operation_id, None)
                raise
        return submission

    def collect_recovery(self, submission, result_owner, *, acknowledge=False):
        with self._lock:
            if (self._recovery_submissions.get(submission.operation_id) is not submission
                    or submission.owner is not result_owner or not submission.returned.is_set()
                    or submission.result is None):
                raise RuntimeError("recovery result not physically available to exact owner")
            result = submission.result
            if acknowledge:
                if result.code == "UNKNOWN" and not self._physically_closed_locked():
                    raise RuntimeError("UNKNOWN recovery requires physical settlement")
                submission.acknowledged = True
                submission.payload = b""
                submission.source_payload = b""
                submission.initial_progress = None
                submission.terminal_progress = None
                self._advance_obligation_generation_locked()
            return result

    def start_initial_inspection(self, prior_store: ConversationStore,
                                 prior_receipt: InitialReceipt) -> Future[StartResult]:
        """Open a separate owner only for a settled UNKNOWN initial operation."""
        if (prior_store is self or prior_store.phase is not StoragePhase.CLOSED
                or prior_store._unknown_initial_receipts.get(prior_receipt.attempt_id) != prior_receipt
                or self._app_root != prior_store._app_root):
            raise ValueError("prior initial operation is not settled UNKNOWN")
        with self._lock:
            self._advance_obligation_generation_locked()
            if self._phase is not StoragePhase.NOT_STARTED:
                raise RuntimeError("storage already started")
            self._inspection_source = prior_receipt.expected_store_id
        return self.start()

    def start_terminal_inspection(self, prior_store: ConversationStore,
                                  prior_receipt: TerminalReceipt) -> Future[StartResult]:
        """Inspect residual PENDING after an exact UNKNOWN terminal settles."""
        if (prior_store is self or prior_store.phase is not StoragePhase.CLOSED
                or prior_store._unknown_terminal_receipts.get(prior_receipt.attempt_id) != prior_receipt
                or self._app_root != prior_store._app_root):
            raise ValueError("prior terminal operation is not settled UNKNOWN")
        with self._lock:
            self._advance_obligation_generation_locked()
            if self._phase is not StoragePhase.NOT_STARTED:
                raise RuntimeError("storage already started")
            self._inspection_source = prior_receipt.expected_store_id
        return self.start()

    @contextmanager
    def conversation_binding_guard(self, store_id: str, owner_session_id: str, *, existing=False):
        """Serialize a local binding commit with one-shot store admission close.

        The caller performs only pure identity checks/local publication inside.
        This guard grants no SQL, provider or runtime authority.
        """
        with self._lock:
            yield ((self._execution_admission_open_locked(store_id) if not existing else
                    self._phase is StoragePhase.READY and self._store_id == store_id)
                   and self._owner_session_id == owner_session_id)

    def read_conversation(self, conversation_id: ConversationId) -> ConversationReadSubmission:
        """Explicit metadata read; absent and DELETED are distinct observations.

        No create, resume, history-to-context handoff or runtime action occurs.
        The accepted job is included in the existing storage physical barrier.
        """
        if type(conversation_id) is not ConversationId:
            raise TypeError("conversation_id must be ConversationId")
        with self._lock:
            self._advance_obligation_generation_locked()
            if self._retention_fault or self._phase is not StoragePhase.READY or self._thread is None:
                raise StorageClosedError("storage is not ready for Conversation reads")
            submission = ConversationReadSubmission(
                self._store_id, self._owner_session_id, uuid4().hex, conversation_id, Future())
            self._thread.commands.put(_ConversationReadJob(
                submission, StorageClosedError("storage admission closed")))
            return submission

    def read_context_history(self, conversation_id: ConversationId,
                             *, before_turn_seq: int) -> Future[tuple[PersistedTurn, ...]]:
        if not isinstance(conversation_id, ConversationId):
            raise TypeError("conversation_id must be ConversationId")
        if type(before_turn_seq) is not int or before_turn_seq < 1:
            raise ValueError("before_turn_seq must be positive")
        with self._lock:
            self._advance_obligation_generation_locked()
            if self._retention_fault or self._phase != StoragePhase.READY or self._thread is None:
                raise StorageClosedError("storage is not ready for reads")
            future: Future[tuple[PersistedTurn, ...]] = Future()
            self._thread.commands.put(_HistoryJob(
                conversation_id, before_turn_seq, future,
                StorageClosedError("storage admission closed")))
            return future

    def read_product_conversations(self, character_id: str, *,
                                   submission: ProductReadSubmission | None = None) -> Future[tuple[Conversation, ...]]:
        """Body-free catalogue, including tombstones. No role inference."""
        return self._submit_product_read(character_id, None, 2**63 - 1, submission)

    def read_product_conversation_list(self, character_id: str, *,
                                      submission: ProductReadSubmission | None = None) -> Future[ConversationListRead]:
        """Validated LIVE summaries in product order, on the existing owner."""
        return self._submit_product_read(character_id, None, 2**63 - 1, submission, listing=True)

    def read_product_history(self, conversation_id: ConversationId, *, character_id: str,
                             before_turn_seq: int = 2**63 - 1,
                             submission: ProductReadSubmission | None = None) -> Future[ConversationHistoryRead]:
        if type(conversation_id) is not ConversationId:
            raise TypeError("exact ConversationId required")
        return self._submit_product_read(character_id, conversation_id, before_turn_seq, submission)

    def prepare_product_read(self, character_id: str, conversation_id: ConversationId | None = None,
                             before_turn_seq: int = 2**63 - 1, *, listing: bool = False) -> ProductReadSubmission:
        """Allocate identity/Future without starting work or extending admission."""
        if type(character_id) is not str or not character_id:
            raise ValueError("CharacterId required")
        if type(before_turn_seq) is not int or not 1 <= before_turn_seq <= 2**63 - 1:
            raise ValueError("invalid history bound")
        if conversation_id is not None and type(conversation_id) is not ConversationId:
            raise TypeError("exact ConversationId required")
        if type(listing) is not bool or listing and conversation_id is not None:
            raise ValueError("list read requires a Character only")
        with self._lock:
            return ProductReadSubmission(self._store_id, self._owner_session_id, uuid4().hex,
                character_id, conversation_id, before_turn_seq, Future(), self, listing=listing)

    def _submit_product_read(self, character_id, conversation_id, before_turn_seq, submission=None, *, listing=False):
        submission = submission or self.prepare_product_read(character_id, conversation_id, before_turn_seq, listing=listing)
        with self._lock:
            if (type(submission) is not ProductReadSubmission or submission._owner is not self
                    or submission.store_id != self._store_id or submission.owner_session_id != self._owner_session_id
                    or submission.listing is not listing
                    or (submission.character_id, submission.conversation_id, submission.before_turn_seq)
                    != (character_id, conversation_id, before_turn_seq)):
                raise ValueError("exact prepared display read required")
            if submission.accepted:
                return submission.future  # join the exact admitted read; never enqueue twice
            if Future.done(submission.future):
                raise ValueError("rejected display read requires a fresh explicit submission")
            self._advance_obligation_generation_locked()
            try:
                if self._retention_fault or self._phase is not StoragePhase.READY or self._thread is None:
                    raise StorageClosedError("storage is not ready for product reads")
                self._thread.commands.put(_ProductReadJob(character_id, conversation_id, before_turn_seq,
                    submission.read_id, submission.future, StorageClosedError("storage admission closed"), submission))
            except BaseException as exc:
                if submission.accepted:
                    self._thread.commands._wake_accepted()
                else:
                    submission.future.set_exception(exc)
                raise
            return submission.future

    def prepare_rename(self, character_id, conversation_id, title, result_owner, *, expected_title_revision):
        """Allocate before admission; existing v1 title policy, bounded raw input."""
        if (type(character_id) is not str or not character_id
                or type(conversation_id) is not ConversationId or result_owner is None):
            raise ValueError("exact rename identity required")
        if type(title) is not str or len(title) > 4096 or not schema._valid_title(title):
            raise ValueError("invalid title")
        title.encode("utf-8")  # Reject unpaired surrogates before SQLite admission.
        title = title.strip(schema._TITLE_TRIM_CHARS)
        if type(expected_title_revision) is not int or not 1 <= expected_title_revision <= 2**63 - 1:
            raise ValueError("invalid expected title revision")
        with self._lock:
            command = RenameCommand(self._store_id, self._owner_session_id, uuid4().hex,
                                    character_id, conversation_id, title, expected_title_revision)
            return RenameSubmission(command, result_owner, self)

    def submit_rename(self, submission):
        if type(submission) is not RenameSubmission:
            raise TypeError("exact prepared rename required")
        with self._lock:
            command = submission.command
            if (type(command) is not RenameCommand or submission.store is not self or command.store_id != self._store_id
                    or command.owner_session_id != self._owner_session_id):
                raise ValueError("foreign rename")
            if (type(command.character_id) is not str or not command.character_id
                    or type(command.conversation_id) is not ConversationId
                    or type(command.title) is not str or len(command.title) > 80
                    or not schema._valid_title(command.title)
                    or type(command.expected_title_revision) is not int
                    or not 1 <= command.expected_title_revision <= 2**63 - 1
                    or command.title != command.title.strip(schema._TITLE_TRIM_CHARS)):
                raise ValueError("invalid rename command")
            ConversationId(command.operation_id)
            command.title.encode("utf-8")
            command.character_id.encode("utf-8")
            prior = self._rename_commands.get(command.operation_id)
            if prior is not None and prior != command:
                raise ValueError("rename operation identity reused with different payload")
            if submission.accepted:
                if self._rename_submissions.get(command.operation_id) is not submission:
                    raise ValueError("retired rename cannot be resubmitted")
                return submission
            if submission.result is not None or self._phase is not StoragePhase.READY or self._retention_fault:
                raise StorageClosedError("rename admission closed")
            if command.operation_id in self._rename_submissions:
                raise ValueError("rename operation already has an outstanding owner")
            try:
                self._rename_submissions[command.operation_id] = submission
                self._rename_commands[command.operation_id] = command
                self._advance_obligation_generation_locked()
                self._thread.commands.put(_RenameJob(submission))
            except BaseException:
                if submission.accepted:
                    self._thread.commands._wake_accepted()
                else:
                    self._rename_submissions.pop(command.operation_id, None)
                raise
        return submission

    def collect_rename(self, submission, result_owner):
        """Read the exact retained result; caller must retain it before ack."""
        with self._lock:
            if (self._rename_submissions.get(submission.command.operation_id) is not submission
                    or submission.owner is not result_owner or not submission.returned.is_set()
                    or submission.result is None):
                raise RuntimeError("rename not available to exact owner")
            return submission.result

    def acknowledge_rename(self, submission, result_owner, result):
        """Retire only after the exact recipient has retained this publication."""
        with self._lock:
            if (self._rename_submissions.get(submission.command.operation_id) is not submission
                    or submission.owner is not result_owner or not submission.returned.is_set()
                    or result is None or submission.result is not result):
                raise RuntimeError("exact retained rename result required")
            if result.durability is AttemptDurability.UNKNOWN:
                # Handoff of an immutable UNKNOWN observation is not logical
                # success or physical return of the storage thread. As with
                # create receipts, existing close owns mandatory settlement.
                self._unknown_rename_results[submission.command.operation_id] = result
            object.__setattr__(submission, "acknowledged", True)
            self._rename_submissions.pop(submission.command.operation_id)
            self._advance_obligation_generation_locked()

    def create_conversation(self, command: CreateConversationCommand) -> CreateSubmission:
        if type(command) is not CreateConversationCommand:
            raise InvalidCreateCommand("command must be CreateConversationCommand")
        command.validate()
        self._retry_pending_write_admissions()
        attempt_id = uuid4().hex
        future: Future[CreateReceipt] = _CreateFuture(
            lambda: self._acknowledge_create_result(attempt_id))
        submission = CreateSubmission(attempt_id, future)
        logical_identity = command.logical_identity
        admission_failure: BaseException | None = None
        pending_admission: _WriteAdmission | None = None
        with self._lock:
            self._advance_obligation_generation_locked()
            if self._retention_fault or self._phase != StoragePhase.READY or self._thread is None or self._store_id is None:
                reason = CreateReason.ADMISSION_CLOSED
            elif command.expected_store_id != self._store_id:
                reason = CreateReason.STORE_ID_MISMATCH
            elif logical_identity in self._create_by_logical:
                reason = CreateReason.DUPLICATE_UNRESOLVED
            else:
                try:
                    fallback = _receipt(
                        command, self._owner_session_id, attempt_id,
                        AttemptDurability.NOT_COMMITTED, CreateEvidence.UNDETERMINED,
                        CreateInterpretation.REJECTED, ObservedState.NOT_OBSERVED,
                        CreateReason.RECOVERY_REQUIRED, WriteStage.ADMISSION)
                    attempt = _CreateAttempt(command, future, logical_identity)
                    admission = _WriteAdmission(
                        attempt_id, attempt, self._create_attempts, self._create_by_logical,
                        ((self._unknown_receipts, None),), self._thread.commands)
                    job = _CreateJob(command, attempt_id, _CreateProgress(), fallback, admission)
                    self._register_write_admission_locked(admission, job)
                except BaseException as exc:
                    admission_failure = exc
                else:
                    if attempt_id not in self._write_admissions:
                        return submission
                    pending_admission = admission
            actual = (self._store_id if pending_admission is None and admission_failure is None
                      and reason is CreateReason.STORE_ID_MISMATCH else None)
        if pending_admission is not None:
            self._retry_write_admission(pending_admission)
            return submission
        if admission_failure is not None:
            future.set_exception(admission_failure)
            return submission
        future.set_result(_receipt(command, self._owner_session_id, attempt_id,
                                   AttemptDurability.NOT_COMMITTED, CreateEvidence.UNDETERMINED,
                                   CreateInterpretation.REJECTED, ObservedState.NOT_OBSERVED,
                                   reason, WriteStage.ADMISSION, actual))
        return submission

    def write_initial_turn(self, command: InitialTurnCommand, *, result_owner=None) -> InitialSubmission:
        if type(command) not in INITIAL_COMMAND_TYPES:
            raise InvalidInitialCommand("invalid command type")
        attempt_id = uuid4().hex
        tracking = _TurnTracking(command.logical_identity, result_owner=result_owner)
        with self._lock:
            self._turn_tracking[attempt_id] = tracking
            self._advance_obligation_generation_locked()
        try:
            return self._submit_initial_turn(command, attempt_id)
        finally:
            with self._lock:
                tracking.submission_returned = True
                self._advance_obligation_generation_locked()

    def _publish_turn_rejection(self, command, submission, reason, *, actual_store_id=None) -> None:
        """Own an authoritative unaccepted receipt through ingestion/handoff.

        No queue job or duplicate-admission reservation exists for this holder.
        Publication failure/cancellation still leaves exact collection available.
        """
        initial = type(submission) is InitialSubmission
        attempt_type = _InitialAttempt if initial else _TerminalAttempt
        attempt = attempt_type(command, submission.future, command.logical_identity,
                               admission_rejected=True)
        aid = submission.attempt_id
        with self._lock:
            attempts = self._initial_attempts if initial else self._terminal_attempts
            attempts[aid] = attempt
            self._turn_tracking[aid].admission_rejected = True
            # Preallocate/register ownership BEFORE canonical acquisition. No
            # helper/allocation boundary separates its return from this slot.
            result_type = _initial_result if initial else _terminal_result
            attempt.result = result_type(
                command, self._owner_session_id, aid, AttemptDurability.NOT_COMMITTED,
                InitialEvidence.UNDETERMINED if initial else TerminalEvidence.UNDETERMINED,
                InitialInterpretation.REJECTED if initial else TerminalInterpretation.REJECTED,
                reason, WriteStage.ADMISSION, actual_store_id=actual_store_id)
            result = attempt.result
            try:
                self._retain_turn_result_locked(aid, result)
            except StorageEvidenceMismatch:
                raise
            except BaseException:
                # No queue job exists, so keep the exact completion holder and
                # return its submission for later owner-driven registration.
                attempt.delivery_failure = (InitialReason.RESULT_HOLDING_FAILED if initial
                                            else TerminalReason.RESULT_HOLDING_FAILED)
                self._advance_obligation_generation_locked()
                return
            attempt.state = AttemptState.DELIVERY_PENDING
            self._advance_obligation_generation_locked()
        try:
            submission.future.set_result(result)
        except BaseException:
            with self._lock:
                attempt.delivery_failure = (InitialReason.RESULT_DELIVERY_FAILED if initial
                                            else TerminalReason.RESULT_DELIVERY_FAILED)
        finally:
            with self._lock:
                attempt.state = AttemptState.DELIVERY_SETTLED
                self._advance_obligation_generation_locked()
                if initial:
                    self._try_retire_initial_locked(aid)
                elif attempt.handed_off:
                    self._retire_terminal_locked(aid)

    def _submit_initial_turn(self, command: InitialTurnCommand,
                             attempt_id: str) -> InitialSubmission:
        if type(command) not in INITIAL_COMMAND_TYPES:
            raise InvalidInitialCommand("command must be InitialTurnCommand")
        self._retry_pending_write_admissions()
        future: Future[InitialResult] = _InitialFuture(
            lambda result, recipient: self._acknowledge_initial_receipt(attempt_id, result, recipient))
        submission = InitialSubmission(attempt_id, future)
        try:
            command.validate()
        except InvalidInitialCommand:
            self._publish_turn_rejection(command, submission, InitialReason.INVALID_COMMAND)
            return submission
        logical_identity = command.logical_identity
        admission_failure: BaseException | None = None
        pending_admission: _WriteAdmission | None = None
        with self._lock:
            self._advance_obligation_generation_locked()
            if self._retention_fault or self._phase is not StoragePhase.READY or self._thread is None or self._store_id is None:
                reason = InitialReason.ADMISSION_CLOSED
            elif command.expected_store_id != self._store_id:
                reason = InitialReason.STORE_ID_MISMATCH
            elif logical_identity in self._initial_by_logical:
                reason = InitialReason.DUPLICATE_UNRESOLVED
            else:
                try:
                    private_history = _PrivateInitialHistory()
                    progress = _InitialProgress(private_history)
                    fallback = _initial_result(
                        command, self._owner_session_id, attempt_id,
                        AttemptDurability.NOT_COMMITTED, InitialEvidence.UNDETERMINED,
                        InitialInterpretation.REJECTED, InitialReason.RECOVERY_REQUIRED,
                        WriteStage.ADMISSION)
                    attempt = _InitialAttempt(command, future, logical_identity)
                    # Reserve reconciliation slots too: later UNKNOWN retention
                    # only replaces values in existing entries, never grows maps.
                    admission = _WriteAdmission(
                        attempt_id, attempt, self._initial_attempts, self._initial_by_logical,
                        ((self._private_initial_history, private_history),
                         (self._unknown_initial_receipts, None),
                         (self._unknown_initial_commands, None)), self._thread.commands)
                    job = _InitialJob(command, attempt_id, progress, fallback, admission)
                    self._register_write_admission_locked(admission, job)
                except BaseException as exc:
                    admission_failure = exc
                else:
                    if attempt_id not in self._write_admissions:
                        return submission
                    pending_admission = admission
            actual = (self._store_id if pending_admission is None and admission_failure is None
                      and reason is InitialReason.STORE_ID_MISMATCH else None)
        if pending_admission is not None:
            self._retry_write_admission(pending_admission)
            return submission
        if admission_failure is not None:
            future.set_exception(admission_failure)
            return submission
        self._publish_turn_rejection(command, submission, reason, actual_store_id=actual)
        return submission

    def write_terminal_turn(self, command: TerminalTurnCommand, *, result_owner=None) -> TerminalSubmission:
        if type(command) is not TerminalTurnCommand:
            raise InvalidTerminalCommand("invalid command type")
        attempt_id = uuid4().hex
        tracking = _TurnTracking(command.logical_identity, result_owner=result_owner)
        with self._lock:
            self._turn_tracking[attempt_id] = tracking
            self._advance_obligation_generation_locked()
        try:
            return self._submit_terminal_turn(command, attempt_id)
        finally:
            with self._lock:
                tracking.submission_returned = True
                self._advance_obligation_generation_locked()

    def _submit_terminal_turn(self, command: TerminalTurnCommand,
                              attempt_id: str) -> TerminalSubmission:
        if type(command) is not TerminalTurnCommand:
            raise InvalidTerminalCommand("command must be TerminalTurnCommand")
        self._retry_pending_write_admissions()
        future: Future[TerminalResult] = _TerminalFuture(
            lambda result, recipient: self._acknowledge_terminal_result(attempt_id, result, recipient))
        submission = TerminalSubmission(attempt_id, future)
        try:
            command.validate()
        except InvalidTerminalCommand:
            self._publish_turn_rejection(command, submission, TerminalReason.INVALID_COMMAND)
            return submission
        logical_identity = command.logical_identity
        admission_failure: BaseException | None = None
        pending_admission: _WriteAdmission | None = None
        with self._lock:
            self._advance_obligation_generation_locked()
            if self._phase is not StoragePhase.READY or self._thread is None or self._store_id is None:
                reason = TerminalReason.ADMISSION_CLOSED
            elif command.expected_store_id != self._store_id:
                reason = TerminalReason.STORE_ID_MISMATCH
            elif logical_identity in self._terminal_by_logical:
                reason = TerminalReason.DUPLICATE_UNRESOLVED
            else:
                try:
                    fallback = _terminal_result(
                        command, self._owner_session_id, attempt_id,
                        AttemptDurability.NOT_COMMITTED, TerminalEvidence.UNDETERMINED,
                        TerminalInterpretation.REJECTED, TerminalReason.RECOVERY_REQUIRED, WriteStage.ADMISSION)
                    attempt = _TerminalAttempt(command, future, logical_identity)
                    admission = _WriteAdmission(
                        attempt_id, attempt, self._terminal_attempts, self._terminal_by_logical,
                        ((self._unknown_terminal_receipts, None),
                         (self._unknown_terminal_commands, None)), self._thread.commands)
                    job = _TerminalJob(command, attempt_id, _TerminalProgress(), fallback, admission)
                    self._register_write_admission_locked(admission, job)
                except BaseException as exc:
                    admission_failure = exc
                else:
                    if attempt_id not in self._write_admissions:
                        return submission
                    pending_admission = admission
            actual = (self._store_id if pending_admission is None and admission_failure is None
                      and reason is TerminalReason.STORE_ID_MISMATCH else None)
        if pending_admission is not None:
            self._retry_write_admission(pending_admission)
            return submission
        if admission_failure is not None:
            future.set_exception(admission_failure)
            return submission
        self._publish_turn_rejection(command, submission, reason, actual_store_id=actual)
        return submission

    def reconcile_unknown_terminal(self, command: TerminalTurnCommand,
                                   prior_store: ConversationStore,
                                   prior_receipt: TerminalReceipt, *,
                                   submission_owner: TurnReconciliationSubmission | None = None) -> Future[TerminalResult]:
        return self._reconcile_unknown_turn(command, prior_store, prior_receipt, initial=False,
                                            submission_owner=submission_owner)

    def reconcile_unknown_initial(self, command: InitialTurnCommand,
                                  prior_store: ConversationStore,
                                  prior_receipt: InitialReceipt, *,
                                  submission_owner: TurnReconciliationSubmission | None = None) -> Future[InitialResult]:
        return self._reconcile_unknown_turn(command, prior_store, prior_receipt, initial=True,
                                            submission_owner=submission_owner)

    def _validate_unknown_turn_reconciliation(self, command, prior_store, prior_receipt,
                                              submission, *, initial) -> None:
        # Resolve the original accepted owner using the reserved ID, not a
        # possibly corrupted receipt. Tracking survives retirement; the exact
        # reconciliation slot also survives missing/repaired registries.
        aid = submission.prior_attempt_id
        with prior_store._lock:
            try:
                if submission.evidence_mismatch:
                    prior_store._latch_turn_evidence_mismatch_locked(aid, mismatch_state=submission)
                    raise StorageEvidenceMismatch("original reconciliation owner provenance is contradictory")
                prior_store._require_result_owner_locked(aid, submission.result_owner,
                    known_attempt=submission.known_attempt, mismatch_state=submission)
                # Standalone callers can establish known provenance here too.
                # Save it before receipt validation or any later allocation can
                # fail; the same obligation may be redriven after registry loss.
                submission.known_attempt = True
                validate_turn_receipt(command, prior_receipt, prior_store._owner_session_id, aid,
                                      mismatch_state=submission)
                receipts = prior_store._unknown_initial_receipts if initial else prior_store._unknown_terminal_receipts
                commands = prior_store._unknown_initial_commands if initial else prior_store._unknown_terminal_commands
                tracking = prior_store._turn_tracking.get(aid)
                if (tracking is None or tracking.logical_identity != command.logical_identity
                        or receipts.get(aid) != prior_receipt or commands.get(aid) != command
                        or prior_receipt.attempt_durability is not AttemptDurability.UNKNOWN
                        or self._app_root != prior_store._app_root):
                    submission.evidence_mismatch = True
                    raise StorageEvidenceMismatch("unknown receipt does not bind to original Turn command/target")
            finally:
                # Validators latch before typed exception construction, even
                # when that construction raises MemoryError. Use the same
                # admission-aware lookup/latch as normal write/result paths.
                if submission.evidence_mismatch:
                    prior_store._latch_turn_evidence_mismatch_locked(aid)

    def _reconcile_unknown_turn(self, command, prior_store, prior_receipt, *, initial,
                                submission_owner):
        submission = submission_owner
        if submission is None:
            submission = TurnReconciliationSubmission(prior_receipt.attempt_id)
        if submission.accepted or (submission.acceptance_uncertain and submission.future is not None):
            return submission.future
        # Entry into this implementation proves that no job has been accepted
        # yet. All validation/allocation below precedes the queue boundary.
        submission.acceptance_uncertain = False
        expected = INITIAL_COMMAND_TYPES if initial else (TerminalTurnCommand,)
        if type(command) not in expected:
            error = InvalidInitialCommand if initial else InvalidTerminalCommand
            raise error("invalid Turn command type")
        if prior_store is self or prior_store.phase is not StoragePhase.CLOSED:
            raise RuntimeError("original Turn owner is not physically closed")
        self._validate_unknown_turn_reconciliation(command, prior_store, prior_receipt, submission, initial=initial)
        command.validate()
        attempt_id = uuid4().hex
        future = Future()
        result = _initial_result if initial else _terminal_result
        evidence = InitialEvidence if initial else TerminalEvidence
        interpretation = InitialInterpretation if initial else TerminalInterpretation
        reason = InitialReason if initial else TerminalReason
        job_type = _InspectInitialJob if initial else _InspectTerminalJob
        with self._lock:
            self._advance_obligation_generation_locked()
            if (self._phase in (StoragePhase.READY, StoragePhase.INSPECTION)
                    and self._thread is not None and self._store_id == command.expected_store_id):
                job = job_type(command, attempt_id, future, result(
                    command, self._owner_session_id, attempt_id, AttemptDurability.UNKNOWN,
                    evidence.UNDETERMINED, interpretation.UNRESOLVED,
                    reason.RECOVERY_REQUIRED, WriteStage.PRECHECK), submission)
                submission.future = future
                submission.attempt_id = attempt_id
                submission.acceptance_uncertain = True
                queue = self._thread.commands
                try:
                    queue.put(job)
                except BaseException:
                    if submission.accepted:
                        # Append already transferred ownership. Wake the exact
                        # accepted job without another submission.
                        queue._wake_accepted()
                    else:
                        # _OwnedCommandQueue stamps acceptance immediately
                        # after deque append, before any fallible bookkeeping.
                        submission.acceptance_uncertain = False
                        submission.future = None
                    raise
                submission.acceptance_uncertain = False
                return future
        submission.future = future
        submission.attempt_id = attempt_id
        # There is proven no physical job, but acquired rejection evidence still
        # belongs to this slot before any fallible publication/helper boundary.
        submission.acceptance_uncertain = False
        try:
            submission.pending_result = result(
                command, self._owner_session_id, attempt_id, AttemptDurability.UNKNOWN,
                evidence.UNDETERMINED, interpretation.UNRESOLVED,
                reason.RECOVERY_BLOCKED, WriteStage.PRECHECK)
        except BaseException:
            # Proven no job AND no acquired evidence: keep presubmission
            # redrive available. Publication/helper failures below cannot do it.
            submission.future = None
            raise
        _StorageThread._complete_turn_inspection(future, submission.pending_result, submission)
        return future

    def recover_reconciliation_submission(self, submission: TurnReconciliationSubmission) -> None:
        """Re-notify accepted/uncertain inspection work without enqueueing."""
        with self._lock:
            if ((submission.accepted or submission.acceptance_uncertain)
                    and self._thread is not None and not self._thread_returned):
                self._thread.commands._wake_accepted()

    def reconcile_unknown_create(self, command: CreateConversationCommand,
                                 prior_store: ConversationStore, prior_receipt: CreateReceipt) -> Future[CreateReceipt]:
        """Inspect only after the prior owner's physical close and result handoff."""
        if type(command) is not CreateConversationCommand:
            raise InvalidCreateCommand("command must be CreateConversationCommand")
        command.validate()
        if prior_store is self or prior_store.phase is not StoragePhase.CLOSED:
            raise RuntimeError("prior create attempt is not physically settled")
        if (prior_store._unknown_receipts.get(prior_receipt.attempt_id) != prior_receipt
                or prior_receipt.expected_store_id != command.expected_store_id
                or prior_receipt.conversation_id != command.conversation_id
                or prior_receipt.character_id != command.character_id
                or prior_receipt.created_at_us != command.created_at_us):
            raise ValueError("unknown receipt does not bind to original command")
        attempt_id = uuid4().hex
        future: Future[CreateReceipt] = Future()
        with self._lock:
            self._advance_obligation_generation_locked()
            if self._phase is StoragePhase.READY and self._thread is not None \
                    and self._store_id == command.expected_store_id:
                self._thread.commands.put(_InspectJob(command, attempt_id, future, _receipt(
                    command, self._owner_session_id, attempt_id, AttemptDurability.UNKNOWN,
                    CreateEvidence.UNDETERMINED, CreateInterpretation.UNRESOLVED,
                    ObservedState.NOT_OBSERVED, CreateReason.RECOVERY_REQUIRED, WriteStage.PRECHECK)))
                return future
        future.set_result(_receipt(command, self._owner_session_id, attempt_id,
                                   AttemptDurability.UNKNOWN, CreateEvidence.UNDETERMINED,
                                   CreateInterpretation.UNRESOLVED, ObservedState.NOT_OBSERVED,
                                   CreateReason.RECOVERY_BLOCKED, WriteStage.PRECHECK))
        return future

    def require_qt_owner_thread(self) -> None:
        """Composition/Qt cleanupのcallerがstart済みnative owner threadか検証する。"""
        with self._lock:
            thread = self._thread
        if thread is None or not isValid(thread):
            raise RuntimeError("storage Qt lifetime owner is unavailable")
        if QThread.currentThread() != thread.thread():
            raise RuntimeError("storage Qt cleanup requires its owner thread")

    def dispose_qt_resources(self) -> bool:
        """Physical close後、QThread wrapperをそのQt owner threadで明示回収する。

        Connection/SQL/thread returnの証明はclose/observeが所有する。この操作は
        それらを代替せず、同じwrapperのDeferredDeleteとreturn lossだけを回収する。
        """
        observation = self.observe()
        if (not observation.physically_closed or observation.pending_physical_work
                or observation.pending_handoffs or observation.pending_private_retention):
            raise RuntimeError("storage physical ownership remains")
        thread = self._thread
        if thread is None:
            return True
        if not isValid(thread):
            if self._thread_construction_failed and self._phase is StoragePhase.CLOSED:
                return True  # retained constructor never reached a live native
            if not self._qt_dispose_started:
                raise RuntimeError("storage Qt lifetime evidence unavailable")
            return True
        self.require_qt_owner_thread()
        self._qt_dispose_started = True
        thread.deleteLater()
        QCoreApplication.sendPostedEvents(thread, QEvent.Type.DeferredDelete)
        return not isValid(thread)

    def close(self) -> None:
        if self._thread is not None and QThread.currentThread() == self._thread:
            raise RuntimeError("close must be called outside the storage thread")
        with self._lock:
            if current_thread() in self._owner_release_workers:
                raise RuntimeError("close cannot wait for its own owner-release worker")
            self._advance_obligation_generation_locked()
            if self._phase not in (StoragePhase.NOT_STARTED, StoragePhase.CLOSED):
                self._phase = StoragePhase.CLOSING
        # Publication can invoke caller callbacks, so re-drive it before taking
        # the close-serialization lock, after latching admission closed. Active
        # publication remains a barrier, including a callback's reentrant close.
        self._retry_pending_write_admissions()
        with self._close_serial:
            with self._lock:
                self._advance_obligation_generation_locked()
                if self._phase == StoragePhase.CLOSED:
                    return
                if self._phase == StoragePhase.NOT_STARTED:
                    self._phase = StoragePhase.CLOSED
                    self._physical_closed = self._thread_returned = True
                    self._settlement_attempt.set()
                    return
                self._phase = StoragePhase.CLOSING
                thread = self._thread
                if thread is not None and not self._physical_closed:
                    self._settlement_attempt.clear()
                    thread.commands.put(None)
                    thread._settlement_retry.set()
            self._hook("closing_admitted")
            if thread is not None:
                self._settlement_attempt.wait()
                with self._lock:
                    self._advance_obligation_generation_locked()
                    error = self._physical_error
                if error is not None:
                    raise RuntimeError("storage physical close failed") from error
                if not thread.wait():
                    raise RuntimeError("storage thread did not retire")
                with self._lock:
                    self._thread_returned = True
                    self._advance_obligation_generation_locked()
            with self._lock:
                self._advance_obligation_generation_locked()
                if self._write_admissions:
                    raise RuntimeError("storage admission rollback pending")
                if self._create_attempts or self._initial_attempts or self._terminal_attempts:
                    raise RuntimeError("storage result delivery pending")
                if self._create_by_logical or self._initial_by_logical or self._terminal_by_logical:
                    raise RuntimeError("storage logical identity retirement pending")
                if self._private_initial_history:
                    raise RuntimeError("private initial history ownership pending")
                self._phase = StoragePhase.CLOSED
            with _active_store_lock:
                _active_stores.discard(self)
