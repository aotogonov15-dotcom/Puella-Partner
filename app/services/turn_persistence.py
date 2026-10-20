"""Continuous, volatile Turn ownership above the C1C storage primitives.

No provider, UI, timer thread or SQL runs here. A caller drives ``advance``;
``next_retry_at`` is a monotonic deadline for its event loop. Observations are
read-only. Snapshot data and entry observations never confer runtime authority.
"""

from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass, field
from enum import Enum
from hashlib import sha256
from threading import RLock, Event
from time import monotonic, time_ns
from typing import Callable
from uuid import uuid4

from app.models.chat_context import ChatContextSnapshot, ContextValidationError
from app.models.chat_context_v2 import build_recent_pairs_context, MAX_PERSONA_UTF8_BYTES
from app.models.conversation_initial_v2 import InitialTurnCommandV2
from app.models.model_capacity import CapacityRejected, admit_content
from app.models.conversation import Conversation, ConversationId, ConversationState, Turn, TurnId, TurnState
from app.models.conversation_create import AttemptDurability as D, WriteStage
from app.models.conversation_initial import (
    InitialEvidence, InitialHistoryInput, InitialInterpretation, InitialReceipt,
    InitialReason, InitialResult, InitialTurnCommand, ParentObservation, TurnObservation,
)
from app.models.conversation_terminal import (
    TerminalEvidence, TerminalInterpretation, TerminalReceipt, TerminalResult, TerminalTurnCommand,
)
from app.models.persistence import (
    AcceptedFinalReply, FinalReplyReceipt, LogicalOutcome, Materialization, PersistenceBlock, PersistenceObservation,
    PersistenceOperation, PersistenceProgress, PreparationFailure, ProviderFailure,
    StopCause, TerminalDecision, TicketObservation, TurnTicket, UnsavedDataReceipt, UnsavedTurnData, RetainedTurnBody,
)
from app.models.storage_progress import StorageEvidenceMismatch as _EvidenceMismatch, TurnAttemptObservation, WriteFailureCategory
from app.models.turn_evidence import (
    HistoryRequirement, history_requirement, validate_initial_history, validate_turn_receipt,
    validate_turn_result, validate_turn_result_agreement,
)
from app.services.conversation_store import (
    ConversationStore, InitialSubmission, TerminalSubmission, TurnReconciliationSubmission,
    _NO_DELIVERY, _published_future_result,
)


class PersistenceAdmissionClosed(RuntimeError):
    pass


class PersistenceObservationUnavailable(RuntimeError):
    """Owners changed during collection; unknown is never normalized to zero."""


class PreparationAcceptance(str, Enum):
    UNACCEPTED = "proven_unaccepted"
    ACCEPTED = "accepted"
    UNCERTAIN = "uncertain"


@dataclass(slots=True)
class TurnPreparationRegistration:
    """Caller-owned acceptance facts for one synchronous preparation attempt.

    Core retains an exact candidate before registration and acceptance before
    receipt publication. Completion is only call-return progress, never proof.
    These facts grant neither storage write nor runtime execution authority.
    """

    request_owner: object = field(repr=False)
    owner: object | None = field(default=None, repr=False)
    ticket: TurnTicket | None = None
    completed: bool = False
    acceptance: PreparationAcceptance = PreparationAcceptance.UNCERTAIN
    registered_ticket: TurnTicket | None = field(default=None, repr=False)


def _advance_generation_locked(owner) -> None:
    # Preserve registered duties and frozen claims when observation allocation
    # fails. Progress retries the generation; observation cannot use it meanwhile.
    try:
        owner._generation += 1
    except MemoryError:
        owner._generation_pending = True
    else:
        owner._generation_pending = False


class NonMaterializedDataOwner:
    """Explicit volatile recipient. Retained data remains an exit obligation.

    This core intentionally provides no discard/consent or UI action. A future
    data owner may take over through a separately authorized handoff.
    """

    def __init__(self) -> None:
        self.owner_session_id = uuid4().hex
        self._lock = RLock()
        self._data: dict[TurnTicket, tuple[UnsavedTurnData, UnsavedDataReceipt]] = {}
        self._generation = 0
        self._generation_pending = False

    def accept(self, data: UnsavedTurnData) -> UnsavedDataReceipt:
        with self._lock:
            if self._generation_pending:
                _advance_generation_locked(self)
            prior = self._data.get(data.ticket)
            if prior is not None:
                if prior[0] is not data:
                    raise ValueError("unsaved data ownership conflict")
                return prior[1]
            receipt = UnsavedDataReceipt(self.owner_session_id, data.ticket)
            self._data[data.ticket] = data, receipt
            _advance_generation_locked(self)
            return receipt

    def owns(self, data: UnsavedTurnData, receipt: UnsavedDataReceipt) -> bool:
        with self._lock:
            prior = self._data.get(data.ticket)
            return prior is not None and prior[0] is data and prior[1] is receipt

    def retained(self, ticket: TurnTicket) -> UnsavedTurnData:
        with self._lock:
            return self._data[ticket][0]

    def retained_data(self) -> tuple[UnsavedTurnData, ...]:
        with self._lock:
            return tuple(data for data, _receipt in self._data.values())

    def observe(self) -> tuple[int, int]:
        with self._lock:
            if self._generation_pending:
                raise PersistenceObservationUnavailable("data owner generation update pending")
            return len(self._data), self._generation


@dataclass(slots=True)
class _Write:
    store: ConversationStore
    result_owner: object = field(default_factory=object)
    submission: InitialSubmission | TerminalSubmission | None = None
    receipt: InitialReceipt | TerminalReceipt | None = None
    result: InitialResult | TerminalResult | None = None
    physical: TurnAttemptObservation | None = None
    submission_failed: bool = False
    ingested: bool = False
    history_required: bool = False
    history_received: bool = False
    complete: bool = False
    validation: object = None


@dataclass(slots=True)
class _Reconciliation:
    store: ConversationStore
    prior: _Write
    submission_owner: TurnReconciliationSubmission
    submitting: bool = False
    future: Future | None = None
    result: InitialResult | TerminalResult | None = None
    ingested: bool = False
    failed: bool = False
    complete: bool = False
    validated: bool = False
    validation: tuple | None = None


@dataclass(slots=True)
class _Operation:
    writes: list[_Write] = field(default_factory=list)
    reconciliations: list[_Reconciliation] = field(default_factory=list)
    additional_retries: int = 0
    retry_at: float | None = None
    confirmed: bool = False
    reconciliation_required: bool = False


@dataclass(slots=True)
class _Ticket:
    ticket: TurnTicket
    data: UnsavedTurnData | None
    request_owner: object | None
    store: ConversationStore
    initial: _Operation = field(default_factory=_Operation)
    terminal: _Operation = field(default_factory=_Operation)
    terminal_command: TerminalTurnCommand | None = None
    recovery_terminal: TerminalTurnCommand | None = field(default=None, repr=False)
    recovery_request_id: str | None = field(default=None, repr=False)
    semantic: TerminalDecision | None = None
    snapshot: ChatContextSnapshot | None = None
    raw_history: InitialHistoryInput | None = None
    confirmed_seq: int | None = None
    entered: bool = False
    entry_commit_accepted: Callable[[], bool] | None = field(default=None, repr=False)
    entry_coordinating: bool = False
    saving_stopped: bool = False
    handoff_active: bool = False
    materialization: Materialization = Materialization.UNCONFIRMED
    outcome: LogicalOutcome = LogicalOutcome.UNRESOLVED
    progress: PersistenceProgress = PersistenceProgress.INITIAL
    block: PersistenceBlock | None = None
    retired: bool = False
    ingesting: _Write | _Reconciliation | None = None
    evidence_mismatch: bool = False
    final_recipient: object | None = field(default=None, repr=False)
    final_reply: AcceptedFinalReply | None = field(default=None, repr=False)
    final_receipt: FinalReplyReceipt | None = None
    final_acknowledged: bool = False


def _set_block(record: _Ticket, block: PersistenceBlock | None) -> None:
    # Mechanical recovery and later observations cannot erase a contradiction.
    if record.evidence_mismatch or record.block is PersistenceBlock.EVIDENCE_MISMATCH:
        record.evidence_mismatch = True
        record.block = PersistenceBlock.EVIDENCE_MISMATCH
    else:
        record.block = block


class TurnPersistenceOwner:
    """One exact owner from pre-submission registration through retirement."""

    def __init__(self, store: ConversationStore, *, monotonic_clock=monotonic,
                 utc_clock=lambda: time_ns() // 1000) -> None:
        self.orchestration_session_id = uuid4().hex
        self._lock = RLock()
        self._store = store
        self._stores = {store}
        self._tickets: dict[str, _Ticket] = {}
        self._turns: set[tuple[str, TurnId]] = set()
        self._data_owners: set[NonMaterializedDataOwner] = set()
        self._recovery_records = {}
        self._closed = False
        self._shutdown = False
        self._recovery_shutdown_gate = Event()
        self._driving = False
        self._generation = 0
        self._generation_pending = False
        self._monotonic = monotonic_clock
        self._utc = utc_clock

    @property
    def preparation_store(self) -> ConversationStore:
        """Exact store for new preparation, distinct from inspection owners."""
        return self._store

    def prepare(self, *, conversation_id: ConversationId, character_id: str,
                user_text: str, instructions: str, request_owner: object,
                accepted_at_us: int | None = None,
                registration: TurnPreparationRegistration | None = None,
                final_recipient: object | None = None) -> TurnTicket:
        with self._lock:
            if registration is not None:
                if (type(registration) is not TurnPreparationRegistration
                        or registration.request_owner is not request_owner
                        or registration.owner is not None or registration.completed
                        or registration.ticket is not None or registration.registered_ticket is not None
                        or registration.acceptance is not PreparationAcceptance.UNCERTAIN):
                    raise ValueError("preparation registration must be fresh and exact")
                registration.owner = self
                registration.acceptance = PreparationAcceptance.UNACCEPTED
            try:
                return self._prepare(
                    conversation_id=conversation_id, character_id=character_id,
                    user_text=user_text, instructions=instructions, request_owner=request_owner,
                    accepted_at_us=accepted_at_us, registration=registration, final_recipient=final_recipient,
                )
            finally:
                if registration is not None:
                    registration.completed = True

    def _prepare(self, *, conversation_id: ConversationId, character_id: str,
                 user_text: str, instructions: str, request_owner: object,
                 accepted_at_us: int | None, registration: TurnPreparationRegistration | None,
                 final_recipient: object | None = None) -> TurnTicket:
        with self._lock:
            gate = self._store.observe()
            if self._closed or not gate.write_admission_open or gate.store_id is None:
                raise PersistenceAdmissionClosed("new durable preparation is closed")
            if request_owner is None or type(instructions) is not str or len(instructions.encode("utf-8")) > MAX_PERSONA_UTF8_BYTES:
                raise ValueError("accepted owner/persona is invalid")
            admit_content(instructions, user_text, model=getattr(getattr(request_owner, "capacity", None), "model", "gpt-5-mini"))
            turn_id = TurnId(uuid4().hex)
            command = InitialTurnCommandV2(
                gate.store_id, conversation_id, character_id, turn_id,
                self._utc() if accepted_at_us is None else accepted_at_us,
                user_text, len(user_text.encode("utf-8")), "recent-pairs-v2",
                sha256(instructions.encode("utf-8")).hexdigest())
            command.validate()
            # The injected clock may close admission before any responsibility
            # is registered. Recheck the gate after all input preparation.
            current_gate = self._store.observe()
            if self._closed or not current_gate.write_admission_open or current_gate.store_id != gate.store_id:
                raise PersistenceAdmissionClosed("new durable preparation is closed")
            ticket = TurnTicket(self.orchestration_session_id, uuid4().hex, gate.store_id,
                                conversation_id, character_id, turn_id)
            if (gate.store_id, turn_id) in self._turns or ticket.ticket_id in self._tickets:
                raise ValueError("volatile identity collision")
            data = UnsavedTurnData(ticket, command, instructions)
            record = _Ticket(ticket, data, request_owner, self._store, final_recipient=final_recipient)
            # Complete registration and the physical reservation before any
            # adapter call. A reentrant stop sees this continuous owner.
            self._turns.add((gate.store_id, turn_id))
            if registration is not None:
                # These preallocated facts precede the side effect. A lost
                # publication cannot turn a possibly registered duty absent.
                registration.registered_ticket = ticket
                registration.acceptance = PreparationAcceptance.UNCERTAIN
            self._tickets[ticket.ticket_id] = record
            if registration is not None:
                registration.acceptance = PreparationAcceptance.ACCEPTED
                registration.ticket = ticket
            _advance_generation_locked(self)
            try:
                self._submit(record, PersistenceOperation.INITIAL)
            except Exception:
                # Even a failure before the first physical reservation cannot
                # erase the accepted logical initial responsibility.
                _set_block(record, PersistenceBlock.SUBMISSION_FAILED)
                self._refresh_progress(record)
                raise
            return ticket

    def _record(self, ticket: TurnTicket) -> _Ticket:
        record = self._tickets[ticket.ticket_id]
        if record.ticket is not ticket:
            raise ValueError("not the exact registered ticket")
        return record

    @staticmethod
    def _op(record: _Ticket, operation: PersistenceOperation) -> _Operation:
        if type(operation) is not PersistenceOperation:
            raise TypeError("operation must be typed")
        return record.initial if operation is PersistenceOperation.INITIAL else record.terminal

    @staticmethod
    def _command(record: _Ticket, operation: PersistenceOperation):
        if operation is PersistenceOperation.INITIAL:
            return None if record.data is None else record.data.initial_command
        return record.terminal_command

    def _submit(self, record: _Ticket, operation: PersistenceOperation) -> None:
        if not self._check_ticket_evidence(record):
            return
        op = self._op(record, operation)
        command = self._command(record, operation)
        assert command is not None
        run = _Write(record.store)
        op.writes.append(run)
        _advance_generation_locked(self)
        try:
            run.submission = (record.store.write_initial_turn(command, result_owner=run.result_owner)
                              if operation is PersistenceOperation.INITIAL else
                              record.store.write_terminal_turn(command, result_owner=run.result_owner))
        except _EvidenceMismatch:
            run.submission_failed = True
            _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
        except Exception:
            # An adapter exception is not proof of non-admission/noncommit.
            # The reserved obligation remains; no automatic resubmission.
            run.submission_failed = True
            _set_block(record, PersistenceBlock.SUBMISSION_FAILED)
        _advance_generation_locked(self)

    def initial_command(self, ticket: TurnTicket) -> InitialTurnCommand | None:
        with self._lock:
            return self._command(self._record(ticket), PersistenceOperation.INITIAL)

    def ticket_for_request(self, request_owner: object) -> TurnTicket | None:
        """Read exact registration after a lost prepare return; no admission."""
        with self._lock:
            matches = [record.ticket for record in self._tickets.values()
                       if record.request_owner is request_owner]
            if len(matches) > 1:
                raise ValueError("request has ambiguous ticket ownership")
            return matches[0] if matches else None

    def terminal_payload(self, ticket: TurnTicket) -> TerminalTurnCommand | None:
        with self._lock:
            return self._record(ticket).terminal_command

    def retained_bodies(self) -> tuple[RetainedTurnBody, ...]:
        """Read current unsaved canonical bodies without advancing/acknowledging.

        Presentation acknowledgement never substitutes for terminal COMMIT.
        Recipient retention remains visible after NOT_MATERIALIZED retirement.
        """
        with self._lock:
            bodies = {}
            for record in self._tickets.values():
                if record.data is None or (record.outcome is LogicalOutcome.TERMINAL_COMMITTED
                                           and record.block is not PersistenceBlock.EVIDENCE_MISMATCH):
                    continue
                operations = (record.initial, record.terminal)
                bodies[record.ticket] = RetainedTurnBody(
                    record.ticket, record.data.initial_command.user_text,
                    record.terminal_command.assistant_text if record.terminal_command is not None else None,
                    any(op.reconciliation_required for op in operations),
                    record.block is not None,
                    any(op.retry_at is not None for op in operations),
                    record.data.initial_command, record.terminal_command,
                    getattr(record.request_owner, "request_id", None),
                    self._original_order(record),
                )
            for recipient in self._data_owners:
                for data in recipient.retained_data():
                    record = self._record(data.ticket)
                    terminal = record.recovery_terminal
                    bodies.setdefault(data.ticket, RetainedTurnBody(
                        data.ticket, data.initial_command.user_text, terminal.assistant_text if terminal is not None else None,
                        False, True, False, data.initial_command, terminal, record.recovery_request_id, self._original_order(record)))
            return tuple(bodies.values())

    def _original_order(self, record):
        for run in record.initial.writes:
            if run.submission is None or not hasattr(run.store, "original_order_evidence"):
                continue
            order = run.store.original_order_evidence(run.submission.attempt_id)
            if order is not None:
                noncommit = (not record.initial.confirmed and not record.evidence_mismatch
                    and all(w.complete and w.receipt is not None and w.receipt.attempt_durability is D.NOT_COMMITTED
                            and w.receipt.initial_evidence is InitialEvidence.UNDETERMINED for w in record.initial.writes))
                return dict(order, materialization="CONFIRMED" if record.initial.confirmed else "PROVEN_NONCOMMIT" if noncommit else "UNCONFIRMED")
        return None

    def prepare_recovery(self, action, entry, store=None, *, source_entry=None, source_key=None):
        """Register a historical duty without reconstructing a runtime ticket."""
        from app.services.emergency_files import encode, initial_command, terminal_command
        with self._lock:
            if self._shutdown or self._closed:
                raise PersistenceAdmissionClosed("recovery after AppClose prohibited")
            store = store or self._store
            live = None
            from app.models.recovery import RecoveryAction
            if action is not RecoveryAction.OPEN_NORMAL and entry["kind"] == "turn" and entry["request"]["session"] == self.orchestration_session_id:
                live = self._tickets.get(entry["request"]["ticket"])
                if live is not None and live.retired and not live.evidence_mismatch:
                    live = None
                elif (live is None or live.data is None or live.ticket.turn_id.value != entry["request"]["turn"]
                        or live.data.initial_command != initial_command(entry["initial"])
                        or live.terminal_command != (terminal_command(entry["terminal"]) if entry["terminal"] is not None else None)
                        or any(not w.complete for op in (live.initial, live.terminal) for w in op.writes)
                        or live.handoff_active or live.evidence_mismatch):
                    raise ValueError("live recovery has unresolved physical or conflicting duties")
            from hashlib import sha256
            source_digest = sha256(encode(source_entry or entry)).hexdigest()
            for pending in self._recovery_records.values():
                if (not pending["done"] and pending["submission"].entry_digest == source_digest
                        and (source_key is None or pending.get("source_key") == source_key)):
                    if pending["submission"].action is action or action is RecoveryAction.CHECK:
                        return pending
                    raise ValueError("another operation owns this recovery source")
            key = (action, source_key or source_digest)
            prior = self._recovery_records.get(key)
            if prior is not None and not prior["done"]:
                return prior
            token = object()
            submission = store.prepare_recovery(action, entry, token, source_entry=source_entry)
            submission.shutdown_gate = self._recovery_shutdown_gate
            if live is not None and action is RecoveryAction.ABANDON:
                submission.proven_nonmaterialization = self._nonmaterialization_proven(live) and self._check_ticket_evidence(live)
            elif entry["kind"] == "turn" and entry["request"]["session"] == self.orchestration_session_id and action is RecoveryAction.ABANDON:
                old = self._tickets.get(entry["request"]["ticket"])
                submission.proven_nonmaterialization = (old is not None and old.retired
                    and old.materialization is Materialization.PROVEN_ABSENT and not old.evidence_mismatch
                    and old.ticket.turn_id.value == entry["request"]["turn"]
                    and old.recovery_terminal == (terminal_command(entry["terminal"]) if entry["terminal"] is not None else None)
                    and any(data.ticket is old.ticket and data.initial_command == initial_command(entry["initial"])
                            for recipient in self._data_owners for data in recipient.retained_data()))
            record = dict(submission=submission, store=store, token=token, live=live, done=False, source_key=source_key)
            self._recovery_records[key] = record
            self._stores.add(store)
            _advance_generation_locked(self)
            return record

    def cancel_unaccepted_recovery(self, record):
        with self._lock:
            if record["submission"].accepted:
                return False
            record["done"] = True
            record["submission"].payload = b""
            record["submission"].source_payload = b""
            _advance_generation_locked(self)
            return True

    def seal_recovery(self, record, files, path, source_entry):
        """Require a fresh, complete source under EmergencyFiles' process lock."""
        from app.services.emergency_files import encode
        from app.services.emergency_disposition import file_mutex, state_key
        with file_mutex(files):
            actual = files.read(path)
            context = files.identity_context()
            if (path.parent != record["store"].emergency_location or source_entry not in actual["entries"]
                    or not context.observation.complete or context.observation.issues
                    or encode(source_entry) != record["submission"].source_payload):
                raise ValueError("recovery source unavailable or changed")
            with self._lock:
                key = state_key(path, source_entry)
                if record.get("source_key") not in (None, key):
                    raise ValueError("recovery source scope changed")
                if self._shutdown or self._closed:
                    raise PersistenceAdmissionClosed("recovery after AppClose prohibited")
                record["submission"].source_authorization = record["token"]
                record["source_key"] = key
                record["source_session"] = actual["session"]

    def submit_recovery(self, record):
        with self._lock:
            if self._shutdown or self._closed or not any(r is record for r in self._recovery_records.values()):
                raise PersistenceAdmissionClosed("recovery admission closed")
            return record["store"].submit_recovery(record["submission"])

    def seal_recovery_inventory(self, record, files, session, refs, certificate):
        """OPEN_NORMAL requires current whole-inventory/disposition coverage.

        The existing file worker retains the outer process mutex through SQL
        acceptance/return. Store never performs file I/O or waits for that worker.
        """
        from app.models.recovery import RecoveryAction
        from app.services.recovery_workflow import inventory_certificate
        with files.locked():
            if (certificate is None or inventory_certificate(files, session, refs) != certificate
                    or files.root != record["store"].emergency_location):
                raise ValueError("recovery inventory not current")
            with self._lock:
                if self._shutdown or self._closed or record["submission"].action is not RecoveryAction.OPEN_NORMAL:
                    raise PersistenceAdmissionClosed("recovery promotion closed")
                record["submission"].inventory_authorization = record["token"]

    def seal_empty_recovery(self, record, files):
        """C1AX retry with no historical body; fresh namespace proof, no file capability."""
        from app.models.recovery import RecoveryAction
        context = files.identity_context()
        with self._lock:
            if (self._shutdown or self._closed or record["submission"].action is not RecoveryAction.OPEN_NORMAL
                    or files.root != record["store"].emergency_location or not context.observation.complete
                    or context.observation.issues or any(value["entries"] for _, value in context.records)):
                raise ValueError("empty recovery namespace is not proven")
            record["submission"].source_authorization = record["token"]
            record["submission"].inventory_authorization = record["token"]

    def finish_recovery(self, record, *, disposition_confirmed):
        with self._lock:
            if not any(r is record for r in self._recovery_records.values()):
                raise ValueError("foreign recovery record")
            if record["done"]:
                return True
            result = record["store"].collect_recovery(record["submission"], record["token"])
            from app.models.recovery import RecoveryAction
            source = self.recovery_source(record)
            if not disposition_confirmed or (record["submission"].action is not RecoveryAction.OPEN_NORMAL and source is None):
                return False
            live = record["live"]
            if live is not None and not live.retired and result.code in ("RESTORED", "DB_ALREADY_SAVED", "ABANDONED", "ABANDON_AUTHORIZED"):
                if any(not w.complete for op in (live.initial, live.terminal) for w in op.writes) or live.handoff_active or live.evidence_mismatch:
                    return False
                for op in (live.initial, live.terminal):
                    op.retry_at = None
                    op.reconciliation_required = False
                if result.code in ("RESTORED", "DB_ALREADY_SAVED"):
                    live.initial.confirmed = True
                    live.terminal.confirmed = True
                    live.materialization = Materialization.CONFIRMED
                    live.outcome = LogicalOutcome.TERMINAL_COMMITTED
                else:
                    live.outcome = LogicalOutcome.RESOLVED_BY_DISCARD
                    live.saving_stopped = True
                _set_block(live, None)
                self._finish(live)
                if not live.retired:
                    return False
            if source is not None and source["kind"] == "turn" and result.code in ("RESTORED", "DB_ALREADY_SAVED", "ABANDONED"):
                from app.services.emergency_files import initial_command
                for recipient in self._data_owners:
                    with recipient._lock:
                        for ticket, (data, receipt) in tuple(recipient._data.items()):
                            if (ticket.orchestration_session_id == source["request"]["session"] and ticket.ticket_id == source["request"]["ticket"]
                                    and data.initial_command == initial_command(source["initial"])):
                                del recipient._data[ticket]
                                _advance_generation_locked(recipient)
                                old = self._record(ticket)
                                old.recovery_terminal = None
                                old.recovery_request_id = None
                                old.outcome = LogicalOutcome.TERMINAL_COMMITTED if result.code in ("RESTORED", "DB_ALREADY_SAVED") else LogicalOutcome.RESOLVED_BY_DISCARD
            record["store"].collect_recovery(record["submission"], record["token"], acknowledge=True)
            record["done"] = True
            _advance_generation_locked(self)
            return True

    def recovery_source(self, record):
        """Exact held result plus durable, source-bound disposition readback."""
        import json
        from app.services.emergency_disposition import entry_digest
        with self._lock:
            if not any(r is record for r in self._recovery_records.values()) or record["done"]:
                return None
            result = record["store"].collect_recovery(record["submission"], record["token"])
            proof = record.get("disposition")
            if (proof is None or proof["entry_digest"] != result.entry_digest
                    or proof["key"] != record.get("source_key")):
                return None
            source = json.loads(record["submission"].source_payload)
            if proof["entry_digest"] != entry_digest(source) or proof["target"] != source["target"]:
                return None
            expected = {"RESTORED": {"RESTORED", "DB_ALREADY_SAVED"}, "DB_ALREADY_SAVED": {"RESTORED", "DB_ALREADY_SAVED", "ABANDONED"},
                "ABANDONED": {"ABANDONED"}, "ABANDON_AUTHORIZED": {"ABANDON_AUTHORIZED"}}
            if result.code in expected and proof["state"] not in expected[result.code]:
                return None
            return source

    def snapshot_for(self, ticket: TurnTicket, request_owner: object) -> ChatContextSnapshot | None:
        """Data bound to the accepted exact request; this is no entry permit."""
        with self._lock:
            record = self._record(ticket)
            if record.request_owner is not request_owner:
                raise ValueError("snapshot request ownership mismatch")
            return None if record.semantic is not None else record.snapshot

    def record_provider_entry(self, ticket: TurnTicket, request_owner: object) -> bool:
        """Record an external owner's entry evidence, never call a provider.

        The runtime integration must separately order its exact authority/fence
        gate with actual entry. A saved ID or this return value cannot do that.
        """
        with self._lock:
            record = self._record(ticket)
            if record.request_owner is not request_owner:
                return False
            if record.entry_commit_accepted is not None:
                # Prebound at the composing leaf, before runtime acceptance.
                # This records an existing fact, even after stop/semantic claim;
                # it neither rechecks nor restores execution/write authority.
                if not record.entry_commit_accepted():
                    return False
                if not record.entered:
                    record.entered = True
                    if not record.entry_coordinating:
                        _advance_generation_locked(self)
                return True
            if (record.request_owner is not request_owner or record.semantic is not None or self._shutdown
                    or not record.initial.confirmed or record.snapshot is None or record.block is not None):
                return False
            gate = record.store.observe()
            if (record.request_owner is not request_owner or record.semantic is not None or self._shutdown
                    or not record.initial.confirmed or record.snapshot is None or record.block is not None
                    or not gate.write_admission_open or not self._check_ticket_evidence(record)):
                return False
            if not record.entered:
                record.entered = True
                _advance_generation_locked(self)
            return True

    def _claim(self, record: _Ticket, state: TurnState, reason: str | None,
               assistant: str | None = None, *, final_acceptance=None) -> TerminalDecision | None:
        if record.semantic is not None:
            return record.semantic
        if (state is TurnState.REJECTED and record.entry_commit_accepted is not None
                and record.entry_commit_accepted()):
            raise RuntimeError("accepted entry evidence handoff is pending")
        assert record.data is not None
        try:
            now = self._utc()
        except Exception:
            # A reentrant claim may have completed even when the outer clock
            # subsequently fails. That winner, including its payload, survives.
            if record.semantic is not None:
                return record.semantic
            raise
        if record.semantic is not None:
            return record.semantic
        if type(now) is not int or not 0 <= now <= 2**63 - 1:
            raise ValueError("invalid semantic clock")
        command = TerminalTurnCommand(
            record.ticket.store_id, record.ticket.conversation_id, record.ticket.character_id,
            record.ticket.turn_id, uuid4().hex, state, max(record.data.initial_command.accepted_at_us, now),
            reason, assistant, len(assistant.encode("utf-8")) if assistant is not None else None,
            record.snapshot.context_sha256 if record.snapshot is not None else None)
        command.validate()
        if state in (TurnState.SUCCEEDED, TurnState.FAILED) and command.context_sha256 is None:
            raise ValueError("result requires original snapshot")
        decision = TerminalDecision(state, reason, command.terminal_op_id, command.terminal_at_us,
                                    command.assistant_utf8_bytes, command.context_sha256)
        # Allocate the retained handoff before the authoritative claim leaf.
        # No callback or allocation separates command, body and winner publication.
        final = (AcceptedFinalReply(FinalReplyReceipt(record.ticket, decision), record.request_owner, assistant)
                 if state is TurnState.SUCCEEDED and record.final_recipient is not None else None)
        if record.semantic is not None:
            return record.semantic
        if state is TurnState.SUCCEEDED and not self._check_ticket_evidence(record):
            if record.block is PersistenceBlock.EVIDENCE_MISMATCH:
                record.evidence_mismatch = True
                raise _EvidenceMismatch("result acceptance has contradictory evidence")
            raise RuntimeError("result evidence temporarily unavailable")
        if record.semantic is not None:
            return record.semantic
        if final_acceptance is not None and not final_acceptance():
            return None
        if (state is TurnState.REJECTED and record.entry_commit_accepted is not None
                and record.entry_commit_accepted()):
            raise RuntimeError("accepted entry cannot become a preparation rejection")
        # Freeze the entire command before exposing any decision. Subsequent
        # late snapshots and events cannot add a digest or change the winner.
        record.terminal_command = command
        record.final_reply = final
        record.final_receipt = final.receipt if final is not None else None
        record.semantic = decision
        record.snapshot = None
        _advance_generation_locked(self)
        self._refresh_progress(record)
        return decision

    def final_reply_for(self, ticket: TurnTicket, recipient: object) -> AcceptedFinalReply | None:
        """Read retained accepted text; terminal notifications are only hints."""
        with self._lock:
            record = self._record(ticket)
            if recipient is None or record.final_recipient is not recipient:
                raise ValueError("exact final recipient required")
            return record.final_reply

    def acknowledge_final_reply(self, ticket: TurnTicket, recipient: object,
                                final: AcceptedFinalReply) -> None:
        with self._lock:
            record = self._record(ticket)
            if (recipient is None or record.final_recipient is not recipient
                    or type(final) is not AcceptedFinalReply or final.receipt is not record.final_receipt
                    or (not record.final_acknowledged and final is not record.final_reply)):
                raise ValueError("exact retained final handoff required")
            if not record.final_acknowledged:
                record.final_acknowledged = True
                record.final_reply = None
                _advance_generation_locked(self)

    def final_reply_acknowledged(self, ticket: TurnTicket, recipient: object,
                                 receipt: FinalReplyReceipt) -> bool:
        with self._lock:
            record = self._record(ticket)
            return (record.final_recipient is recipient and recipient is not None
                    and record.final_receipt is receipt and record.final_acknowledged)

    def final_handoff_completed(self, ticket: TurnTicket, recipient: object) -> bool:
        with self._lock:
            record = self._record(ticket)
            return (recipient is not None and record.final_recipient is recipient
                    and record.final_receipt is not None and record.final_acknowledged)

    def commit_provider_entry(self, ticket: TurnTicket, request_owner: object,
                              snapshot: ChatContextSnapshot, runtime_commit, *, commit_accepted=None) -> bool:
        """Compose evidence with the existing runtime owner's pure entry leaf.

        Validation can re-enter stop/shutdown. Only after validation, under the
        storage READY/evidence guard, may the runtime commit run. A rejection
        leaves neither side entered. This method never grants runtime authority.
        """
        with self._lock:
            record = self._record(ticket)

            def current():
                return (record.request_owner is request_owner and record.snapshot is snapshot
                        and record.initial.confirmed and record.materialization is Materialization.CONFIRMED
                        and record.semantic is None and not record.entered and not self._shutdown
                        and record.block is None and not record.evidence_mismatch)

            if not current() or not self._check_ticket_evidence(record, propagate_failure=True) or not current():
                return False
            attempts = tuple((run.receipt.attempt_id, run.receipt.logical_identity, run.result_owner)
                             for run in record.initial.writes if run.receipt is not None)
            def fresh():
                return (current() and record.store.execution_admission_current_locked(
                    ticket.store_id, attempts, mismatch_state=record) and current())

            def entered():
                if commit_accepted is None:
                    record.entered = True  # compatibility: synchronous evidence callback
                else:
                    self.record_provider_entry(ticket, request_owner)

            try:
                with record.store.provider_entry_guard(ticket.store_id, attempts, mismatch_state=record) as allowed:
                    if not allowed or not fresh():
                        return False
                    # Retain the exact acceptance probe before any runtime side
                    # effect. A lost evidence publication keeps a handoff barrier.
                    record.entry_coordinating = True
                    try:
                        record.entry_commit_accepted = commit_accepted
                        if not runtime_commit(fresh, entered):
                            return False
                    finally:
                        # Acceptance facts survive the runtime guard/callback's
                        # return loss; never infer this from the runtime bit.
                        if commit_accepted is not None and commit_accepted():
                            self.record_provider_entry(ticket, request_owner)
                        else:
                            record.entry_commit_accepted = None
            except _EvidenceMismatch:
                record.evidence_mismatch = True
                _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
                return False
            finally:
                record.entry_coordinating = False
                if record.entered:
                    _advance_generation_locked(self)
            return True

    def snapshot_for_execution(self, ticket: TurnTicket, request_owner: object) -> ChatContextSnapshot | None:
        """Validated preparation data; still no runtime entry permit."""
        with self._lock:
            record = self._record(ticket)
            snapshot = record.snapshot
            if (record.request_owner is not request_owner or record.semantic is not None or self._shutdown
                    or not record.initial.confirmed or snapshot is None or record.block is not None
                    or record.evidence_mismatch):
                return None
            gate = record.store.observe()
            if (not gate.write_admission_open or gate.store_id != ticket.store_id
                    or not self._check_ticket_evidence(record, propagate_failure=True)
                    or record.request_owner is not request_owner or record.semantic is not None or self._shutdown
                    or record.snapshot is not snapshot or record.block is not None):
                return None
            attempts = tuple((run.receipt.attempt_id, run.receipt.logical_identity, run.result_owner)
                             for run in record.initial.writes if run.receipt is not None)
            with record.store.provider_entry_guard(ticket.store_id, attempts, mismatch_state=record) as allowed:
                return (snapshot if allowed and not record.evidence_mismatch and record.block is None
                        and record.semantic is None and not self._shutdown and record.snapshot is snapshot
                        and record.request_owner is request_owner else None)

    def commit_execution_admission(self, ticket: TurnTicket, request_owner: object,
                                   snapshot: ChatContextSnapshot, acceptance) -> bool:
        """Protect persistence eligibility through a pure allocation/registration leaf.

        Snapshot reads can invoke callbacks. Revalidate the canonical ticket and
        storage gate after those reads, in the same scope as responsibility
        reservation. This supplies data eligibility, never runtime authority.
        """
        with self._lock:
            record = self._record(ticket)
            def current():
                return (record.request_owner is request_owner and record.snapshot is snapshot
                        and record.initial.confirmed and record.materialization is Materialization.CONFIRMED
                        and record.semantic is None and not record.entered and not self._shutdown
                        and not record.retired and record.block is None and not record.evidence_mismatch)
            if not current() or not self._check_ticket_evidence(record, propagate_failure=True) or not current():
                return False
            attempts = tuple((run.receipt.attempt_id, run.receipt.logical_identity, run.result_owner)
                             for run in record.initial.writes if run.receipt is not None)
            with record.store.provider_entry_guard(ticket.store_id, attempts, mismatch_state=record) as allowed:
                def fresh():
                    return (current() and record.store.execution_admission_current_locked(
                        ticket.store_id, attempts, mismatch_state=record) and current())
                return bool(allowed and fresh() and acceptance(fresh))

    def provider_entered(self, ticket: TurnTicket) -> bool:
        with self._lock:
            return self._record(ticket).entered

    def cancel(self, ticket: TurnTicket, cause: StopCause = StopCause.USER_CANCELLED) -> TerminalDecision:
        if type(cause) is not StopCause:
            raise TypeError("stop cause must be typed")
        with self._lock:
            return self._claim(self._record(ticket), TurnState.CANCELLED, cause.value)

    def reject_preparation(self, ticket: TurnTicket, failure: PreparationFailure) -> TerminalDecision:
        if type(failure) is not PreparationFailure:
            raise TypeError("preparation failure must be typed")
        with self._lock:
            record = self._record(ticket)
            if record.semantic is not None:
                return record.semantic
            if record.entered:
                raise ValueError("preparation rejection after entry")
            return self._claim(record, TurnState.REJECTED, failure.value)

    def complete_final(self, ticket: TurnTicket, request_owner: object, text: str,
                       *, complete: bool, exact_live: bool, final_acceptance=None) -> TerminalDecision | None:
        if type(complete) is not bool or type(exact_live) is not bool:
            raise TypeError("result acceptance facts must be bool")
        with self._lock:
            record = self._record(ticket)
            if record.semantic is not None:
                return record.semantic
            if record.request_owner is not request_owner or not exact_live or not record.entered:
                return None
            if self._shutdown:
                return self._claim(record, TurnState.INTERRUPTED, "app_shutdown")
            if not complete:
                return self._claim(record, TurnState.FAILED, ProviderFailure.INCOMPLETE.value)
            if type(text) is not str:
                return self._claim(record, TurnState.FAILED, ProviderFailure.INVALID.value)
            try:
                text.encode("utf-8")
            except UnicodeEncodeError:
                return self._claim(record, TurnState.FAILED, ProviderFailure.INVALID.value)
            if not text:
                return self._claim(record, TurnState.FAILED, ProviderFailure.EMPTY.value)
            return self._claim(record, TurnState.SUCCEEDED, None, text, final_acceptance=final_acceptance)

    def provider_failed(self, ticket: TurnTicket, request_owner: object, failure: ProviderFailure):
        if type(failure) is not ProviderFailure:
            raise TypeError("provider failure must be typed")
        with self._lock:
            record = self._record(ticket)
            if record.semantic is not None:
                return record.semantic
            if record.request_owner is not request_owner or not record.entered:
                raise ValueError("failure has no exact entered owner")
            if self._shutdown:
                return self._claim(record, TurnState.INTERRUPTED, "app_shutdown")
            return self._claim(record, TurnState.FAILED, failure.value)

    def worker_finished(self, ticket: TurnTicket, request_owner: object, *, authority_valid: bool,
                        stop_cause: StopCause | None = None) -> TerminalDecision:
        if type(authority_valid) is not bool:
            raise TypeError("authority observation must be bool")
        with self._lock:
            record = self._record(ticket)
            if record.semantic is not None:
                return record.semantic
            if record.request_owner is not request_owner:
                raise ValueError("worker ownership mismatch")
            if self._shutdown:
                return self._claim(record, TurnState.INTERRUPTED, "app_shutdown")
            if stop_cause is not None:
                if type(stop_cause) is not StopCause:
                    raise TypeError("stop cause must be typed")
                return self._claim(record, TurnState.CANCELLED, stop_cause.value)
            if not authority_valid:
                return self._claim(record, TurnState.CANCELLED, StopCause.ACTIVATION_REVOKED.value)
            return self._claim(record, TurnState.FAILED if record.entered else TurnState.REJECTED,
                               "worker_finished_without_result" if record.entered else "worker_finished_before_entry")

    def latch_shutdown(self) -> None:
        """Callback-free admission latch, before semantic claim/close actions."""
        with self._lock:
            if not self._shutdown:
                self._recovery_shutdown_gate.set()
                self._closed = self._shutdown = True
                _advance_generation_locked(self)

    def shutdown(self) -> None:
        self.latch_shutdown()
        with self._lock:
            for record in self._tickets.values():
                if record.semantic is None and not record.retired:
                    self._claim(record, TurnState.INTERRUPTED, "app_shutdown")

    def storage_owners(self) -> tuple[ConversationStore, ...]:
        """Exact storage lifecycle owners, including later inspection owners.

        No ticket, payload, connection or execution authority is exposed.
        """
        with self._lock:
            return tuple(self._stores)

    def _validate_receipt(self, record: _Ticket, operation: PersistenceOperation, receipt,
                          store: ConversationStore, attempt_id: str | None) -> None:
        command = self._command(record, operation)
        if command is None:
            record.evidence_mismatch = True
            record.block = PersistenceBlock.EVIDENCE_MISMATCH
            raise _EvidenceMismatch("completion command is unavailable")
        validate_turn_receipt(command, receipt, store.owner_session_id, attempt_id, mismatch_state=record)

    def _validate_result(self, record: _Ticket, operation: PersistenceOperation, result,
                         run: _Write) -> None:
        expected = InitialResult if operation is PersistenceOperation.INITIAL else TerminalResult
        if type(result) is not expected:
            record.evidence_mismatch = True
            record.block = PersistenceBlock.EVIDENCE_MISMATCH
            raise _EvidenceMismatch("completion result type mismatch")
        self._validate_receipt(record, operation, result.receipt, run.store, run.submission.attempt_id)
        validate_turn_result(self._command(record, operation), result, mismatch_state=record)
        if run.receipt is not None:
            validate_turn_result_agreement(run.result, result, mismatch_state=record)

    def _observe_write(self, record: _Ticket, operation: PersistenceOperation,
                       run: _Write) -> TurnAttemptObservation:
        physical = run.store.observe_turn_attempt(run.submission.attempt_id)
        command = self._command(record, operation)
        if (type(physical) is not TurnAttemptObservation or physical.owner_session_id != run.store.owner_session_id
                or (run.receipt is not None and physical.owner_session_id != run.receipt.owner_session_id)
                or physical.attempt_id != run.submission.attempt_id
                or physical.logical_identity != command.logical_identity):
            record.evidence_mismatch = True
            record.block = PersistenceBlock.EVIDENCE_MISMATCH
            raise _EvidenceMismatch("physical observation mismatch")
        return physical

    @staticmethod
    def _collect_write(operation: PersistenceOperation, run: _Write) -> InitialResult | TerminalResult:
        return (run.store.collect_initial_result(run.submission.attempt_id, result_owner=run.result_owner, handoff=False)
                if operation is PersistenceOperation.INITIAL else
                run.store.collect_terminal_result(run.submission.attempt_id, result_owner=run.result_owner, handoff=False))

    def _apply_evidence(self, record: _Ticket, operation: PersistenceOperation, result) -> None:
        # Keep this final check inside the ingestion entry point: an adapter or
        # reentrant callback can run after the outer validation returns.
        if not self._check_ticket_evidence(record):
            if record.block is PersistenceBlock.EVIDENCE_MISMATCH:
                record.evidence_mismatch = True
                record.block = PersistenceBlock.EVIDENCE_MISMATCH
                raise _EvidenceMismatch("ticket has contradictory attempt evidence")
            raise RuntimeError("ticket evidence temporarily unavailable")
        run = record.ingesting
        if isinstance(run, _Write):
            kwargs = {"history": result.history_input} if run.history_required else {}
            with run.store.turn_result_ingestion(run.submission, result, run.validation,
                                                result_owner=run.result_owner, **kwargs):
                self._ingest_evidence(record, operation, result)
                run.ingested = True
        elif isinstance(run, _Reconciliation):
            # Acquisition and publication are independent evidence sources.
            # Cancellation cannot end the acquisition slot's responsibility.
            with run.future._condition:
                pending = run.submission_owner.pending_result
                published = _published_future_result(run.future)
                current = pending if pending is not None else published
                if current is _NO_DELIVERY:
                    raise RuntimeError("inspection evidence temporarily unavailable")
                if (run.validation is None or run.future is not run.validation[0]
                        or current is not run.validation[1]
                        or (run.validation[2] is not _NO_DELIVERY and published is not run.validation[2])):
                    record.evidence_mismatch = True
                    record.block = PersistenceBlock.EVIDENCE_MISMATCH
                    raise _EvidenceMismatch("validated inspection source changed")
                validate_turn_result_agreement(result, current, mismatch_state=record)
                if published is not _NO_DELIVERY:
                    validate_turn_result_agreement(current, published, mismatch_state=record)
                self._ingest_evidence(record, operation, result)
                run.ingested = True
        else:
            record.evidence_mismatch = True
            record.block = PersistenceBlock.EVIDENCE_MISMATCH
            raise _EvidenceMismatch("ingestion has no validated source owner")

    def _ingest_evidence(self, record: _Ticket, operation: PersistenceOperation, result) -> None:
        # Only validation of immutable typed values and assignments belong here.
        # In particular UNKNOWN's semantic clock runs AFTER this commit scope.
        if record.block is PersistenceBlock.EVIDENCE_MISMATCH:
            record.evidence_mismatch = True
            record.block = PersistenceBlock.EVIDENCE_MISMATCH
            raise _EvidenceMismatch("ticket already has contradictory evidence")
        op = self._op(record, operation)
        receipt = result.receipt
        new_commit = (receipt.attempt_durability is D.COMMITTED
                      and receipt.stage is WriteStage.COMMIT_CONFIRMED and receipt.reason.value == "NEW_COMMIT")
        prior_commit = (receipt.attempt_durability is D.NOT_COMMITTED and receipt.reason.value == "EXACT_REPLAY"
                        and receipt.stage in (WriteStage.PRECHECK, WriteStage.TRANSACTION_ACTIVE))
        if operation is PersistenceOperation.INITIAL:
            if receipt.initial_evidence is InitialEvidence.CONFIRMED:
                if (receipt.actual_store_id != record.ticket.store_id
                        or type(receipt.confirmed_turn_seq) is not int or receipt.confirmed_turn_seq < 1
                        or receipt.history_upper_seq != receipt.confirmed_turn_seq - 1
                        or not ((new_commit and receipt.interpretation is InitialInterpretation.NEW_COMMIT)
                                or (prior_commit and receipt.interpretation is InitialInterpretation.EXACT_PRIOR_COMMIT))
                        or result.observation.turn in (TurnObservation.ABSENT, TurnObservation.NOT_OBSERVED)
                        or (record.confirmed_seq is not None and record.confirmed_seq != receipt.confirmed_turn_seq)):
                    record.evidence_mismatch = True
                    record.block = PersistenceBlock.EVIDENCE_MISMATCH
                    raise _EvidenceMismatch("inconsistent logical initial commit")
                op.confirmed = True
                op.reconciliation_required = False
                record.confirmed_seq = receipt.confirmed_turn_seq
                record.materialization = Materialization.CONFIRMED
            elif receipt.initial_evidence is InitialEvidence.IDENTITY_CONFLICT:
                record.evidence_mismatch = True
                record.block = PersistenceBlock.EVIDENCE_MISMATCH
                raise _EvidenceMismatch("initial identity conflict")
            elif op.confirmed and receipt.initial_evidence is InitialEvidence.ABSENT_AT_OBSERVATION:
                record.evidence_mismatch = True
                record.block = PersistenceBlock.EVIDENCE_MISMATCH
                raise _EvidenceMismatch("absence contradicts confirmed initial commit")
        else:
            if receipt.terminal_evidence is TerminalEvidence.CONFIRMED:
                if (receipt.actual_store_id != record.ticket.store_id
                        or not ((new_commit and receipt.interpretation is TerminalInterpretation.NEW_COMMIT)
                                or (prior_commit and receipt.interpretation is TerminalInterpretation.EXACT_PRIOR_COMMIT))
                        or result.observation.turn.value != record.semantic.state.value):
                    record.evidence_mismatch = True
                    record.block = PersistenceBlock.EVIDENCE_MISMATCH
                    raise _EvidenceMismatch("inconsistent logical terminal commit")
                op.confirmed = True
                op.reconciliation_required = False
                record.outcome = LogicalOutcome.TERMINAL_COMMITTED
            elif receipt.terminal_evidence is TerminalEvidence.OPERATION_CONFLICT:
                record.evidence_mismatch = True
                record.block = PersistenceBlock.EVIDENCE_MISMATCH
                raise _EvidenceMismatch("terminal decision conflict")
            elif op.confirmed and receipt.terminal_evidence in (TerminalEvidence.ABSENT_AT_OBSERVATION,
                                                               TerminalEvidence.PENDING_AT_OBSERVATION):
                record.evidence_mismatch = True
                record.block = PersistenceBlock.EVIDENCE_MISMATCH
                raise _EvidenceMismatch("observation contradicts confirmed terminal commit")
        if receipt.attempt_durability is D.UNKNOWN and not op.confirmed:
            op.reconciliation_required = True
            _set_block(record, PersistenceBlock.UNKNOWN)

    def _consume_write(self, record: _Ticket, operation: PersistenceOperation, run: _Write) -> None:
        if run.submission is None:
            return
        try:
            if record.block is not PersistenceBlock.EVIDENCE_MISMATCH:
                recover = getattr(run.store, "recover_turn_result_retention", None)
                if recover is not None:
                    recover(run.submission, result_owner=run.result_owner)
            physical = self._observe_write(record, operation, run)
            if record.block is PersistenceBlock.EVIDENCE_MISMATCH:
                # Observe physical settlement after a contradiction, without
                # acknowledging evidence or granting any semantic progression.
                if physical != run.physical:
                    run.physical = physical
                    run.complete = physical.complete
                    _advance_generation_locked(self)
                return
            if physical.retired:
                if not run.ingested or run.result is None:
                    record.evidence_mismatch = True
                    record.block = PersistenceBlock.EVIDENCE_MISMATCH
                    raise _EvidenceMismatch("attempt retired before validated ingestion")
                future = run.submission.future
                if future.done() and not future.cancelled() and future.exception(0) is None:
                    result = Future.result(future, 0)
                    self._validate_result(record, operation, result, run)
                    validate_turn_result_agreement(run.result, result, mismatch_state=record)
            else:
                sources = []
                if run.result is not None:
                    sources.append(run.result)
                if run.submission.future.done():
                    try:
                        result = run.store.read_turn_result(run.submission, result_owner=run.result_owner, handoff=False)
                    except _EvidenceMismatch:
                        raise
                    except Exception:
                        # Unavailable publication never defeats held recovery.
                        pass
                    else:
                        if run.result is None:
                            run.result = result  # own before fallible allocation
                        sources.append(result)
                elif not physical.delivery_settled:
                    return
                result = self._collect_write(operation, run)
                if run.result is None:
                    run.result = result
                sources.append(result)
                # Adapters can change their returned value. Compare it and the
                # cache while storage still retains every canonical source.
                run.validation = run.store.validate_turn_result_sources(run.submission.attempt_id, sources,
                    result_owner=run.result_owner, submission=run.submission)
                for source in sources:
                    self._validate_result(record, operation, source, run)
                    validate_turn_result_agreement(run.result, source, mismatch_state=record)
                run.history_required = (history_requirement(self._command(record, operation), run.result)
                                        is HistoryRequirement.REQUIRED)
                if run.history_required:
                    history = run.store.collect_initial_history_input(run.submission.attempt_id,
                        result_owner=run.result_owner, handoff=False)
                    run.validation = run.store.validate_turn_result_sources(run.submission.attempt_id, sources,
                        result_owner=run.result_owner, history=history, submission=run.submission)
                    validate_initial_history(self._command(record, operation), run.result, history, mismatch_state=record)
                    if not run.history_received:
                        record.raw_history = history
                        run.history_received = True
                run.receipt = run.result.receipt
                _advance_generation_locked(self)
        except _EvidenceMismatch:
            _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
            return
        except Exception:
            _set_block(record, PersistenceBlock.HANDOFF_FAILED)
            self._check_ticket_evidence(record)
            return
        # Every drive, including cached allocation/retirement recovery, has now
        # validated current sources and required history before semantic effects.
        if not run.ingested:
            if record.block is PersistenceBlock.EVIDENCE_MISMATCH:
                return
            try:
                record.ingesting = run
                try:
                    self._apply_evidence(record, operation, run.result)
                finally:
                    record.ingesting = None
                _advance_generation_locked(self)
            except _EvidenceMismatch:
                _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
                return
            except Exception:
                _set_block(record, PersistenceBlock.HANDOFF_FAILED)
                self._check_ticket_evidence(record)
                return
        if operation is PersistenceOperation.INITIAL and self._op(record, operation).reconciliation_required:
            try:
                self._claim(record, TurnState.REJECTED, "initial_save_failed")
            except Exception:
                _set_block(record, PersistenceBlock.HANDOFF_FAILED)
                return
        if operation is PersistenceOperation.INITIAL and record.raw_history is not None:
            try:
                self._build_snapshot(record, run)
                record.raw_history = None
                if record.block in (PersistenceBlock.HANDOFF_FAILED, PersistenceBlock.SNAPSHOT_FAILED):
                    _set_block(record, None)
                _advance_generation_locked(self)
            except _EvidenceMismatch:
                _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
                return
            except Exception:
                _set_block(record, PersistenceBlock.SNAPSHOT_FAILED)
                self._check_ticket_evidence(record)
                return
        try:
            if not physical.retired:
                kwargs = {"history": run.result.history_input} if run.history_required else {}
                run.store.acknowledge_turn_result(run.submission, run.result,
                                                 result_owner=run.result_owner, **kwargs)
                physical = self._observe_write(record, operation, run)
            if physical != run.physical:
                run.physical = physical
                _advance_generation_locked(self)
            if physical.complete:
                run.complete = True
                run.result = None
                # Future's public result can contain history; release it as soon
                # as its physical/delivery/handoff responsibilities end.
                run.submission = None
                run.validation = None
                if record.block is PersistenceBlock.HANDOFF_FAILED:
                    _set_block(record, None)
                _advance_generation_locked(self)
        except _EvidenceMismatch:
            _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
        except Exception:
            _set_block(record, PersistenceBlock.HANDOFF_FAILED)
            self._check_ticket_evidence(record)

    def _build_snapshot(self, record: _Ticket, run: _Write) -> None:
        history, receipt = record.raw_history, run.receipt
        if type(history) is not InitialHistoryInput or type(receipt) is not InitialReceipt or record.data is None:
            record.evidence_mismatch = True
            record.block = PersistenceBlock.EVIDENCE_MISMATCH
            raise _EvidenceMismatch("original history ownership mismatch")
        command = record.data.initial_command
        if run.result is None:
            record.evidence_mismatch = True
            record.block = PersistenceBlock.EVIDENCE_MISMATCH
            raise _EvidenceMismatch("original result is unavailable")
        validate_initial_history(command, run.result, history, mismatch_state=record)
        if record.semantic is not None:
            return  # already frozen; a late snapshot must not change its digest
        try:
            snapshot = build_recent_pairs_context(
                conversation=Conversation(command.conversation_id, command.character_id, ConversationState.LIVE),
                current_turn=Turn(command.turn_id, command.conversation_id, history.turn_seq, TurnState.PENDING),
                current_user_text=command.user_text, instructions=record.data.instructions,
                conversation_revision=history.snapshot_revision, persisted_turns=history.prior_turns)
        except CapacityRejected:
            # Original initial COMMIT still owns terminal persistence. This is
            # ordinary preparation rejection, never contradictory evidence.
            self._claim(record, TurnState.REJECTED, "preparation_failed")
            return
        except ContextValidationError as exc:
            record.evidence_mismatch = True
            record.block = PersistenceBlock.EVIDENCE_MISMATCH
            raise _EvidenceMismatch("invalid snapshot evidence") from exc
        if (snapshot.conversation_id != command.conversation_id or snapshot.character_id != command.character_id
                or snapshot.turn_id != command.turn_id or snapshot.turn_seq != history.turn_seq
                or snapshot.history_upper_seq != history.history_upper_seq
                or snapshot.conversation_revision != history.snapshot_revision
                or snapshot.persona_sha256 != command.persona_sha256 or snapshot.policy_version != command.context_policy_version):
            record.evidence_mismatch = True
            record.block = PersistenceBlock.EVIDENCE_MISMATCH
            raise _EvidenceMismatch("snapshot binding mismatch")
        if record.snapshot is not None and record.snapshot != snapshot:
            record.evidence_mismatch = True
            record.block = PersistenceBlock.EVIDENCE_MISMATCH
            raise _EvidenceMismatch("snapshot is already bound")
        kwargs = {"history": history} if run.history_required else {}
        with run.store.turn_result_ingestion(run.submission, run.result, run.validation,
                                            result_owner=run.result_owner, **kwargs):
            if record.block is PersistenceBlock.EVIDENCE_MISMATCH:
                record.evidence_mismatch = True
                record.block = PersistenceBlock.EVIDENCE_MISMATCH
                raise _EvidenceMismatch("ticket already has contradictory evidence")
            if record.semantic is None:
                record.snapshot = snapshot

    def _retry_allowed(self, record: _Ticket, operation: PersistenceOperation) -> bool:
        gate = record.store.observe()
        write_open = (record.store.terminal_admission_open if operation is PersistenceOperation.TERMINAL
                      else gate.write_admission_open)
        op = self._op(record, operation)
        if (record.retired or (record.saving_stopped and operation is PersistenceOperation.INITIAL)
                or op.confirmed or op.reconciliation_required
                or op.additional_retries >= 2 or not op.writes or self._command(record, operation) is None
                or record.block in (PersistenceBlock.EVIDENCE_MISMATCH, PersistenceBlock.SNAPSHOT_FAILED,
                                    PersistenceBlock.SUBMISSION_FAILED)
                or not write_open or not self._check_ticket_evidence(record)):
            return False
        for run in op.writes:
            if not run.complete or run.receipt is None or run.receipt.attempt_durability is not D.NOT_COMMITTED:
                return False
            if run.receipt.reason.value != "SQLITE_PROVEN_NONCOMMIT":
                return False
        failure = op.writes[-1].receipt.failure
        if failure is None:
            return False
        # Reject inconsistent/partial typed evidence too. Detail/error-name is
        # deliberately never examined (including on Python 3.10).
        return ((failure.category is WriteFailureCategory.BUSY and failure.sqlite_primary_code == 5)
                or (failure.category is WriteFailureCategory.LOCKED and failure.sqlite_primary_code == 6)) \
            and type(failure.sqlite_extended_code) is int \
            and failure.sqlite_extended_code & 0xff == failure.sqlite_primary_code

    def _check_ticket_evidence(self, record: _Ticket, *, propagate_failure=False) -> bool:
        if record.evidence_mismatch or record.block is PersistenceBlock.EVIDENCE_MISMATCH:
            _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
            return False
        try:
            for operation, op in ((PersistenceOperation.INITIAL, record.initial),
                                  (PersistenceOperation.TERMINAL, record.terminal)):
                for reconciliation in op.reconciliations:
                    if reconciliation.submission_owner.evidence_mismatch:
                        record.evidence_mismatch = True
                        _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
                        return False
                for run in op.writes:
                    aid = (run.submission.attempt_id if run.submission is not None else
                           run.physical.attempt_id if run.physical is not None else
                           run.receipt.attempt_id if run.receipt is not None else None)
                    if aid is not None:
                        if run.store.turn_evidence_mismatch(aid):
                            _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
                            return False
                        command = self._command(record, operation)
                        run.store.check_turn_evidence(aid, command.logical_identity, result_owner=run.result_owner,
                            known_attempt=True, mismatch_state=record)
        except _EvidenceMismatch:
            _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
            return False
        except Exception:
            if propagate_failure:
                # Execution observations have not accepted any new side effect.
                # Preserve the existing worker and retry this same check.
                raise
            _set_block(record, PersistenceBlock.HANDOFF_FAILED)
            return False
        return record.block is not PersistenceBlock.EVIDENCE_MISMATCH

    def _drive_operation(self, record: _Ticket, operation: PersistenceOperation) -> None:
        op = self._op(record, operation)
        for run in op.writes:
            if not run.complete:
                self._consume_write(record, operation, run)
        for reconciliation in op.reconciliations:
            self._consume_reconciliation(record, operation, reconciliation)
        if record.block is PersistenceBlock.EVIDENCE_MISMATCH:
            op.retry_at = None
            return
        if op.confirmed:
            op.retry_at = None
            return
        if not op.writes or not all(run.complete for run in op.writes):
            return
        allowed = self._retry_allowed(record, operation)
        if allowed:
            now = self._monotonic()
            # The injected clock can stop saving, clear the deadline or close
            # storage. Evaluate the complete retry predicate after it returns.
            allowed = self._retry_allowed(record, operation)
        if op.retry_at is not None:
            if not allowed:
                op.retry_at = None
                _set_block(record, PersistenceBlock.WRITE_FAILED)
                _advance_generation_locked(self)
            elif now >= op.retry_at:
                op.retry_at = None
                op.additional_retries += 1
                _set_block(record, None)
                self._submit(record, operation)
            return
        if allowed:
            op.retry_at = now + (0.1 if op.additional_retries == 0 else 0.5)
            _advance_generation_locked(self)
        elif not op.reconciliation_required:
            if record.block is None:
                _set_block(record, PersistenceBlock.WRITE_FAILED)
            if operation is PersistenceOperation.INITIAL:
                self._claim(record, TurnState.REJECTED, "initial_save_failed")

    def advance(self) -> None:
        """Explicit result/handoff/retirement and deadline processing, no waits."""
        with self._lock:
            if self._driving:
                return
            if self._generation_pending:
                _advance_generation_locked(self)
            self._driving = True
            try:
                for record in tuple(self._tickets.values()):
                    if record.retired:
                        continue
                    self._drive_operation(record, PersistenceOperation.INITIAL)
                    if (record.block is not PersistenceBlock.EVIDENCE_MISMATCH
                            and record.initial.confirmed and record.snapshot is None and record.semantic is None
                            and all(run.complete for run in record.initial.writes)):
                        self._claim(record, TurnState.REJECTED, "preparation_failed")
                    if record.initial.confirmed and record.semantic is not None and not record.terminal.writes:
                        if record.block in (PersistenceBlock.EVIDENCE_MISMATCH, PersistenceBlock.SUBMISSION_FAILED):
                            pass
                        elif record.store.terminal_admission_open:
                            self._submit(record, PersistenceOperation.TERMINAL)
                        else:
                            _set_block(record, PersistenceBlock.STORAGE_GATE)
                    self._drive_operation(record, PersistenceOperation.TERMINAL)
                    self._finish(record)
                    self._refresh_progress(record)
            finally:
                self._driving = False

    def request_reconciliation(self, ticket: TurnTicket, operation: PersistenceOperation,
                               inspection_store: ConversationStore) -> None:
        with self._lock:
            record = self._record(ticket)
            op = self._op(record, operation)
            if (record.retired or record.block is PersistenceBlock.EVIDENCE_MISMATCH
                    or not op.reconciliation_required):
                raise ValueError("no unowned reconciliation obligation")
            pending = next((r for r in op.reconciliations if not r.complete), None)
            if pending is not None:
                if pending.store is not inspection_store:
                    raise ValueError("reconciliation already belongs to another inspection owner")
                self._submit_reconciliation(record, operation, pending)
                return
            prior = next((run for run in reversed(op.writes)
                          if run.receipt is not None and run.receipt.attempt_durability is D.UNKNOWN), None)
            if prior is None or not prior.complete or not prior.store.observe().physically_closed:
                raise ValueError("original attempt settlement/handoff/physical close is incomplete")
            gate = inspection_store.observe()
            if inspection_store is prior.store or gate.store_id != ticket.store_id:
                raise ValueError("inspection store binding mismatch")
            reconciliation = _Reconciliation(inspection_store, prior,
                TurnReconciliationSubmission(prior.physical.attempt_id, prior.result_owner, known_attempt=True))
            self._stores.add(inspection_store)
            op.reconciliations.append(reconciliation)
            _advance_generation_locked(self)
            self._submit_reconciliation(record, operation, reconciliation)

    def _submit_reconciliation(self, record: _Ticket, operation: PersistenceOperation,
                               reconciliation: _Reconciliation) -> None:
        submission = reconciliation.submission_owner
        if (reconciliation.complete or reconciliation.submitting or submission.accepted
                or submission.acceptance_uncertain or reconciliation.future is not None
                or not self._check_ticket_evidence(record)):
            return
        reconciliation.submitting = True
        try:
            prior = reconciliation.prior
            command = self._command(record, operation)
            self._validate_receipt(record, operation, prior.receipt, prior.store, submission.prior_attempt_id)
            # The adapter must publish an owned Future before acceptance and
            # explicitly prove pre-submission failure. A lost/uncertain API
            # return alone can never justify duplicate submission.
            submit = (reconciliation.store.reconcile_unknown_initial if operation is PersistenceOperation.INITIAL
                      else reconciliation.store.reconcile_unknown_terminal)
            submission.acceptance_uncertain = True
            future = submit(command, prior.store, prior.receipt, submission_owner=submission)
            if not isinstance(future, Future) or (submission.future is not None and future is not submission.future):
                submission.evidence_mismatch = True
                record.evidence_mismatch = True
                _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
                raise _EvidenceMismatch("inspection submission changed its owned Future")
            submission.future = future
            reconciliation.future = future
            reconciliation.failed = False
        except _EvidenceMismatch:
            reconciliation.failed = True
            _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
        except Exception:
            reconciliation.failed = True
            _set_block(record, PersistenceBlock.HANDOFF_FAILED)
        finally:
            # Preserve accepted work even when queue/API return raises. The
            # positive latch is read without typed exception allocation.
            reconciliation.future = submission.future
            reconciliation.submitting = False
            if submission.evidence_mismatch:
                record.evidence_mismatch = True
                _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
            self._check_ticket_evidence(record)
            _advance_generation_locked(self)

    def _consume_reconciliation(self, record: _Ticket, operation: PersistenceOperation,
                                reconciliation: _Reconciliation) -> None:
        if reconciliation.complete or reconciliation.submitting:
            return
        if reconciliation.future is None:
            self._submit_reconciliation(record, operation, reconciliation)
            if reconciliation.future is None:
                return
        try:
            submission = reconciliation.submission_owner
            if (not reconciliation.future.done()
                    and (submission.pending_result is None or submission.accepted or submission.acceptance_uncertain)):
                reconciliation.store.recover_reconciliation_submission(reconciliation.submission_owner)
                return
            with reconciliation.future._condition:
                pending = reconciliation.submission_owner.pending_result
                published = _published_future_result(reconciliation.future)
                current = pending if pending is not None else published
            if current is _NO_DELIVERY:
                raise RuntimeError("inspection evidence is unavailable")
            if reconciliation.result is None:
                reconciliation.result = (current if pending is not None
                                         else reconciliation.future.result(0))
            # Compare acquisition, publication and cache before every ingestion.
            sources = (reconciliation.result, current)
            if published is not _NO_DELIVERY:
                sources = (*sources, published)
            for result in sources:
                expected = InitialResult if operation is PersistenceOperation.INITIAL else TerminalResult
                if type(result) is not expected:
                    record.evidence_mismatch = True
                    record.block = PersistenceBlock.EVIDENCE_MISMATCH
                    raise _EvidenceMismatch("inspection result type mismatch")
                self._validate_receipt(record, operation, result.receipt, reconciliation.store,
                                       reconciliation.submission_owner.attempt_id)
                validate_turn_result(self._command(record, operation), result, reconciliation=True, mismatch_state=record)
                if result.receipt.attempt_id == reconciliation.prior.receipt.attempt_id:
                    record.evidence_mismatch = True
                    record.block = PersistenceBlock.EVIDENCE_MISMATCH
                    raise _EvidenceMismatch("inspection reused original attempt provenance")
                if isinstance(result, InitialResult) and result.history_input is not None:
                    record.evidence_mismatch = True
                    record.block = PersistenceBlock.EVIDENCE_MISMATCH
                    raise _EvidenceMismatch("inspection cannot supply original history")
                validate_turn_result_agreement(reconciliation.result, result, mismatch_state=record)
            reconciliation.validated = True
            reconciliation.failed = False
            reconciliation.validation = (reconciliation.future, current, published)
            if not reconciliation.ingested:
                record.ingesting = reconciliation
                try:
                    self._apply_evidence(record, operation, reconciliation.result)
                finally:
                    record.ingesting = None
                record.store = reconciliation.store
                # INSPECTION retains a terminal obligation without any write
                # recovery authority. Even confirmed initial rows cannot open it.
                if record.block is not PersistenceBlock.EVIDENCE_MISMATCH:
                    _set_block(record, (None if self._op(record, operation).confirmed
                                    and (operation is PersistenceOperation.TERMINAL
                                         or record.store.observe().write_admission_open)
                                    else PersistenceBlock.STORAGE_GATE))
                _advance_generation_locked(self)
            if operation is PersistenceOperation.INITIAL and self._op(record, operation).reconciliation_required:
                self._claim(record, TurnState.REJECTED, "initial_save_failed")
            if reconciliation.store.observe().pending_physical_work == 0:
                # Validated semantic ingestion transfers canonical responsibility
                # to this record. Physical delivery/cleanup has also returned.
                reconciliation.submission_owner.pending_result = None
                reconciliation.future = None
                reconciliation.submission_owner.future = None
                reconciliation.validation = None
                reconciliation.complete = True
                _advance_generation_locked(self)
        except Exception as exc:
            reconciliation.failed = True
            _set_block(record, (PersistenceBlock.EVIDENCE_MISMATCH if isinstance(exc, _EvidenceMismatch)
                               else PersistenceBlock.HANDOFF_FAILED))
            self._check_ticket_evidence(record)
            if isinstance(exc, _EvidenceMismatch) or reconciliation.result is not None:
                # An allocation/acknowledgement/observation failure does not
                # consume a valid inspection result. Retry its exact evidence
                # without starting another read or inventing write authority.
                return
            # Only cancellation/failure BEFORE acquisition loses a read. Recheck
            # evidence after physical observation: acquisition can race it.
            if reconciliation.store.observe().pending_physical_work == 0:
                with reconciliation.future._condition:
                    if (reconciliation.submission_owner.pending_result is not None
                            or _published_future_result(reconciliation.future) is not _NO_DELIVERY):
                        return
                reconciliation.future = None
                reconciliation.submission_owner.future = None
                reconciliation.validation = None
                reconciliation.complete = True
                _advance_generation_locked(self)

    def next_retry_at(self) -> float | None:
        with self._lock:
            deadlines = [op.retry_at for record in self._tickets.values()
                         for op in (record.initial, record.terminal) if op.retry_at is not None]
            return min(deadlines) if deadlines else None

    def stop_saving(self, ticket: TurnTicket) -> None:
        """End initial-save continuation explicitly, never discard consent.

        A late COMMIT still creates the frozen terminal obligation.
        """
        with self._lock:
            record = self._record(ticket)
            if record.initial.confirmed or record.retired:
                raise ValueError("initial continuation has already ended")
            record.saving_stopped = True
            record.initial.retry_at = None
            self._claim(record, TurnState.REJECTED, "initial_save_failed")
            _advance_generation_locked(self)

    def _nonmaterialization_proven(self, record: _Ticket) -> bool:
        # TurnId was allocated fresh by this owner before any submission. All
        # its writes must be positively noncommitting and physically retired.
        # UNKNOWN, conflicts, replay and deletion evidence never prove absence.
        if (not record.saving_stopped or record.initial.confirmed or record.retired
                or record.block is PersistenceBlock.EVIDENCE_MISMATCH
                or record.initial.reconciliation_required or record.initial.retry_at is not None
                or not record.initial.writes or record.terminal.writes or record.handoff_active):
            return False
        return all(run.complete and run.receipt is not None
                   and run.receipt.attempt_durability is D.NOT_COMMITTED
                   and run.receipt.initial_evidence is InitialEvidence.UNDETERMINED
                   and run.receipt.reason in (InitialReason.SQLITE_PROVEN_NONCOMMIT, InitialReason.SEQ_EXHAUSTED,
                                              InitialReason.REVISION_EXHAUSTED, InitialReason.MUTATION_CLOCK_INVALID,
                                              InitialReason.ADMISSION_CLOSED)
                   for run in record.initial.writes)

    def resolve_not_materialized(self, ticket: TurnTicket, recipient: NonMaterializedDataOwner) -> bool:
        if not isinstance(recipient, NonMaterializedDataOwner):
            raise TypeError("an explicit data owner is required")
        with self._lock:
            record = self._record(ticket)
            if not self._nonmaterialization_proven(record):
                return False
            data = record.data
            assert data is not None
            self._data_owners.add(recipient)  # include even an interrupted handoff in the barrier
            record.handoff_active = True
            _advance_generation_locked(self)
        success = False
        try:
            receipt = recipient.accept(data)
            success = type(receipt) is UnsavedDataReceipt and recipient.owns(data, receipt)
        except Exception:
            pass
        finally:
            with self._lock:
                record.handoff_active = False
                success = success and self._nonmaterialization_proven(record) and self._check_ticket_evidence(record)
                if success:
                    record.recovery_terminal = record.terminal_command
                    record.recovery_request_id = getattr(record.request_owner, "request_id", None)
                    record.materialization = Materialization.PROVEN_ABSENT
                    record.outcome = LogicalOutcome.NOT_MATERIALIZED
                    _set_block(record, None)
                    self._finish(record)
                else:
                    _set_block(record, PersistenceBlock.HANDOFF_FAILED)
                self._refresh_progress(record)
                _advance_generation_locked(self)
        return success

    def _finish(self, record: _Ticket) -> None:
        if (record.outcome is LogicalOutcome.UNRESOLVED or record.handoff_active or record.raw_history is not None
                or record.final_reply is not None
                or (record.entry_commit_accepted is not None and not record.entered)
                or record.block is PersistenceBlock.EVIDENCE_MISMATCH
                or any(not run.complete for op in (record.initial, record.terminal) for run in op.writes)
                or any(op.retry_at is not None or op.reconciliation_required
                       or any(not r.complete for r in op.reconciliations)
                       for op in (record.initial, record.terminal))):
            return
        try:
            for op in (record.initial, record.terminal):
                for run in op.writes:
                    if run.receipt is not None and run.receipt.attempt_durability is D.UNKNOWN:
                        run.store.release_unknown_turn_command(run.receipt, result_owner=run.result_owner)
        except _EvidenceMismatch:
            _set_block(record, PersistenceBlock.EVIDENCE_MISMATCH)
            return
        except Exception:
            _set_block(record, PersistenceBlock.HANDOFF_FAILED)
            self._check_ticket_evidence(record)
            return
        if not self._check_ticket_evidence(record):
            return
        record.retired = True
        record.data = None
        record.terminal_command = None
        record.snapshot = None
        record.request_owner = None
        record.entry_commit_accepted = None
        _set_block(record, None)
        _advance_generation_locked(self)

    def _refresh_progress(self, record: _Ticket) -> None:
        before = record.progress
        if record.block is PersistenceBlock.EVIDENCE_MISMATCH:
            record.progress = PersistenceProgress.BLOCKED
        elif record.outcome is not LogicalOutcome.UNRESOLVED:
            record.progress = PersistenceProgress.RESOLVED
        elif record.block is not None:
            record.progress = PersistenceProgress.BLOCKED
        elif record.initial.retry_at is not None or record.terminal.retry_at is not None:
            record.progress = PersistenceProgress.RETRY
        elif record.initial.reconciliation_required or record.terminal.reconciliation_required:
            record.progress = PersistenceProgress.RECONCILIATION
        elif not record.initial.confirmed:
            record.progress = PersistenceProgress.INITIAL
        elif record.semantic is not None:
            record.progress = PersistenceProgress.TERMINAL
        elif record.snapshot is None:
            record.progress = PersistenceProgress.SNAPSHOT
        else:
            record.progress = PersistenceProgress.RESULT
        if record.progress is not before:
            _advance_generation_locked(self)

    def inspect(self, ticket: TurnTicket) -> TicketObservation:
        with self._lock:
            record = self._record(ticket)
            return TicketObservation(ticket, record.materialization, record.semantic, record.progress,
                record.outcome, record.retired, tuple(r.receipt for r in record.initial.writes if r.receipt is not None),
                tuple(r.receipt for r in record.terminal.writes if r.receipt is not None),
                record.initial.additional_retries, record.terminal.additional_retries, record.block,
                tuple(r.physical for op in (record.initial, record.terminal) for r in op.writes if r.physical is not None),
                tuple(r.result.receipt for r in record.initial.reconciliations if r.validated),
                tuple(r.result.receipt for r in record.terminal.reconciliations if r.validated))

    def observe(self) -> PersistenceObservation:
        with self._lock:
            if self._generation_pending:
                raise PersistenceObservationUnavailable("persistence generation update pending")
            # No acknowledgement, refresh, callbacks, deadlines or implicit close.
            store_owners = tuple(self._stores)
            data_owners = tuple(self._data_owners)
            # A double collect of monotonic generations gives a common stable
            # interval across owners without acquiring their locks in a new
            # order. Under ongoing changes, fail closed instead of mixing epochs.
            for _ in range(3):
                stores = tuple(store.observe() for store in store_owners)
                recipients = tuple(owner.observe() for owner in data_owners)
                if (stores == tuple(store.observe() for store in store_owners)
                        and recipients == tuple(owner.observe() for owner in data_owners)):
                    break
            else:
                raise PersistenceObservationUnavailable("owner observations did not stabilize")
            admission = stores[store_owners.index(self._store)]
            active = [record for record in self._tickets.values() if not record.retired]
            operations = [op for record in active for op in (record.initial, record.terminal)]
            return PersistenceObservation(
                self._closed or not admission.write_admission_open,
                sum(not r["done"] for r in self._recovery_records.values())
                + sum(record.outcome is LogicalOutcome.UNRESOLVED or record.block is PersistenceBlock.EVIDENCE_MISMATCH
                    for record in active),
                sum(s.pending_physical_work for s in stores)
                + sum(record.handoff_active for record in active)
                + sum(run.submission is None and not run.complete for op in operations for run in op.writes)
                + sum(r.future is None and not r.complete
                      and (r.submitting or r.submission_owner.accepted or r.submission_owner.acceptance_uncertain)
                      for op in operations for r in op.reconciliations),
                sum(s.pending_handoffs for s in stores) + sum(record.handoff_active for record in active)
                + sum(record.entry_commit_accepted is not None and not record.entered for record in active)
                + sum(record.raw_history is not None for record in active)
                + sum(record.final_reply is not None for record in active)
                + sum(run.result is not None and not run.ingested for op in operations for run in op.writes)
                + sum(not r.ingested and (r.result is not None or r.submission_owner.pending_result is not None)
                      for op in operations for r in op.reconciliations)
                + sum(record.semantic is not None and record.initial.confirmed and not record.terminal.writes
                      and not record.terminal.confirmed for record in active),
                sum(s.pending_private_retention for s in stores) + sum(count for count, _ in recipients)
                + sum(record.data is not None or record.terminal_command is not None for record in active),
                any(op.retry_at is not None or op.reconciliation_required
                    or any(not r.complete for r in op.reconciliations) for op in operations),
                all(s.physically_closed for s in stores),
                self._generation + sum(s.generation for s in stores) + sum(g for _, g in recipients))
