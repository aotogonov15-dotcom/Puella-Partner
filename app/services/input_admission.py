"""独立した製品 input admission。default UI/Speech には接続しない。

同じ event-loop thread で capture/submit/advance を駆動する。callback 再入は
予約済み intent に合流する。保存・semantic winner・worker は既存 adapter/core
の authority に残す。本文は private な input/data handle 以外へ公開しない。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from threading import get_ident
from time import time_ns
from uuid import uuid4

from app.models.chat_context_v2 import MAX_CURRENT_USER_UTF8_BYTES, MAX_PERSONA_UTF8_BYTES
from app.models.model_capacity import CapacityRejected, admit_content
from app.models.chat_submission import ChatSubmission
from app.models.conversation import TurnState
from app.models.persistence import LogicalOutcome, Materialization, StopCause
from app.services.character_activation_coordinator import ActivationAttempt
from app.services.openai_chat_service import OpenAIChatServiceError
from app.services.conversation_binding import (
    ConversationBindingOwner, ConversationRequestBinding, ConversationSelection,
)
from app.services.persistence_chat_execution import (
    ChatPreparationHandoff, PersistenceChatExecution, PersistenceChatExecutionAdapter, PreparationPhase,
)


class InputDisposition(str, Enum):
    ACCEPTED = "accepted"
    DRAFT = "draft"
    REJECTED = "rejected"
    IN_PROGRESS = "in_progress"


class InputReason(str, Enum):
    INVALID = "invalid"
    OVERSIZE = "oversize"
    NOT_READY = "not_ready"
    CLOSED = "closed"
    STALE = "stale"
    MODEL = "unsupported_model"
    REVISION = "capacity_revision_mismatch"
    EXPIRED = "capacity_information_expired"
    CLOCK = "clock_invalid"
    CONTEXT = "context_capacity"


class InputPhase(str, Enum):
    READY_TO_PREPARE = "ready_to_prepare"
    WAIT_PREDECESSOR_STORAGE = "wait_predecessor_storage"
    PREPARING = "preparing"
    PREPARATION_UNCERTAIN = "preparation_uncertain"
    ADAPTER_OWNED = "adapter_owned"
    NOT_MATERIALIZED = "not_materialized"


@dataclass(frozen=True, slots=True, eq=False)
class InputIntent:
    submission: ChatSubmission = field(repr=False)
    activation: ActivationAttempt | None = field(repr=False)
    selection: ConversationSelection | None = field(repr=False)
    _owner: InputAdmissionOwner = field(repr=False)
    _receipt: InputReceipt | None = field(default=None, init=False, repr=False)
    _acknowledged: bool = field(default=False, init=False, repr=False)
    _resubmission: InputIntent | None = field(default=None, init=False, repr=False)

    @property
    def receipt(self) -> InputReceipt | None:
        """Canonical receipt survives submit caller return/notification loss."""
        return self._receipt

    @property
    def resubmission(self) -> InputIntent | None:
        return self._resubmission


@dataclass(frozen=True, slots=True, eq=False)
class InputReceipt:
    intent: InputIntent = field(repr=False)
    disposition: InputDisposition
    reason: InputReason | None = None
    accepted: AcceptedInput | None = field(default=None, repr=False)


@dataclass(slots=True, eq=False)
class AcceptedInput:
    """Canonical input handle. Progress fields are mutated only by its owner."""
    intent: InputIntent = field(repr=False)
    binding: ConversationRequestBinding = field(repr=False)
    phase: InputPhase
    accepted_at_us: int
    execution: PersistenceChatExecution | None = field(default=None, repr=False)
    handoff: ChatPreparationHandoff | None = field(default=None, repr=False)
    stop_cause: StopCause | None = None
    interrupted: bool = False
    live_terminal: TurnState | None = None
    unsaved: UnsavedInputData | None = field(default=None, repr=False)
    data_receipt: UnsavedInputReceipt | None = field(default=None, repr=False)
    _stop_delivered: bool = field(default=False, repr=False)
    _handoff_active: bool = field(default=False, repr=False)
    _released: bool = field(default=False, repr=False)

    @property
    def request(self):
        return self.binding.request


@dataclass(frozen=True, slots=True, eq=False)
class UnsavedInputData:
    """No TurnId/ticket: preparation outcome only, with exact original input."""
    accepted: AcceptedInput = field(repr=False)
    submission: ChatSubmission = field(repr=False)
    binding: ConversationRequestBinding = field(repr=False)


@dataclass(frozen=True, slots=True, eq=False)
class UnsavedInputReceipt:
    owner_session_id: str
    data: UnsavedInputData = field(repr=False)


class NonMaterializedInputOwner:
    """Explicit volatile recipient; retention remains an exit obligation.

    No discard/consent, write, resend or legacy fallback API is provided.
    """
    def __init__(self):
        self.owner_session_id = uuid4().hex
        self._data: dict[UnsavedInputData, UnsavedInputReceipt] = {}
        self._generation = 0

    def accept(self, data: UnsavedInputData) -> UnsavedInputReceipt:
        prior = self._data.get(data)
        if prior is not None:
            return prior
        receipt = UnsavedInputReceipt(self.owner_session_id, data)
        self._data[data] = receipt
        self._generation += 1
        return receipt

    def owns(self, data: UnsavedInputData, receipt: UnsavedInputReceipt) -> bool:
        return self._data.get(data) is receipt

    def retained(self) -> tuple[UnsavedInputData, ...]:
        return tuple(self._data)

    def observe(self) -> tuple[int, int]:
        return len(self._data), self._generation

    def _release_recovered(self, data, receipt):
        if not self.owns(data, receipt):
            raise ValueError("exact retained input receipt required")
        del self._data[data]
        self._generation += 1


@dataclass(frozen=True, slots=True)
class InputAdmissionObservation:
    new_admission_closed: bool
    held_requests: int
    unaccepted_drafts: int
    pending_preparations: int
    pending_stops: int
    pending_handoffs: int
    pending_private_retention: int
    pending_acknowledgements: int
    obligation_generation: int

    @property
    def settled(self) -> bool:
        # Composition must ALSO observe binding/adapter/core/runtime owners.
        return self.new_admission_closed and not any((
            self.held_requests, self.unaccepted_drafts, self.pending_preparations,
            self.pending_stops, self.pending_handoffs, self.pending_private_retention,
            self.pending_acknowledgements,
        ))

    @property
    def progress_pending(self) -> bool:
        # Ack, latest draft and recipient retention require an explicit owner
        # action/policy. Poll only recoverable mechanical duties.
        return bool(self.held_requests or self.pending_preparations
                    or self.pending_stops or self.pending_handoffs)


class InputEditorBuffer:
    """Independent editor contract; no Qt/UI bridge or implicit text transform."""
    def __init__(self):
        self._thread_id = get_ident()
        self.text = ""
        self.revision = 0
        self._next_submission_id = 1
        self._captured: InputIntent | None = None

    def edit(self, text: str) -> None:
        self._thread()
        if type(text) is not str:
            raise TypeError("editor text must be a string")
        self.text = text
        self.revision += 1
        self._captured = None

    def capture(self, owner: InputAdmissionOwner, activation: ActivationAttempt | None,
                selection: ConversationSelection | None, *, new_attempt: bool = False) -> InputIntent:
        self._thread()
        prior = self._captured
        if (prior is not None and prior._owner is owner and prior.activation is activation
                and prior.selection is selection):
            # Explicit draft resends already own this exact editor revision.
            # Receipt/ack loss must recover their intent, even before submit returns.
            prior = owner._canonical_intent(prior)
            self._captured = prior
            if (not new_attempt or prior.receipt is None
                    or prior.receipt.disposition is InputDisposition.ACCEPTED):
                return prior
            self._captured = owner._capture_retry(prior)
            return self._captured
        submission = ChatSubmission(self._next_submission_id, self.text, self.revision)
        self._next_submission_id += 1
        self._captured = owner.capture(submission, activation, selection)
        return self._captured

    def acknowledge(self, receipt: InputReceipt) -> bool:
        """Ack exact acceptance first; clear only the still-current editor value."""
        self._thread()
        intent = receipt.intent
        if not intent._owner.acknowledge(receipt):
            return False
        captured = self._captured
        if (captured is None or captured.submission is not intent.submission
                or captured._owner is not intent._owner or captured.activation is not intent.activation
                or captured.selection is not intent.selection or self.revision != intent.submission.input_revision
                or self.text != intent.submission.user_text):
            return False
        self.edit("")
        return True

    def _thread(self):
        if get_ident() != self._thread_id:
            raise RuntimeError("editor buffer must run on its owning event-loop thread")


class InputAdmissionOwner:
    def __init__(self, binding: ConversationBindingOwner, adapter: PersistenceChatExecutionAdapter,
                 *, unsaved_owner: NonMaterializedInputOwner | None = None):
        if binding.registry is not adapter.registry or binding.store is not adapter.owner.preparation_store:
            raise ValueError("same exact binding/adapter registry and preparation store required")
        with adapter._observation_lock:
            if adapter._shutdown or any(not execution.retired for execution in adapter._executions.values()):
                raise ValueError("input admission requires a fresh dedicated adapter")
        self.binding, self.adapter = binding, adapter
        self.unsaved_owner = unsaved_owner if unsaved_owner is not None else NonMaterializedInputOwner()
        self._thread_id = get_ident()
        self._closed = False
        self._operating = False
        self._driving = False
        self._shutdown_delivered = False
        self._shutdown_fenced = False
        self._generation = 0
        self._held: AcceptedInput | None = None
        self._current_accepted: AcceptedInput | None = None
        self._draft: InputIntent | None = None
        self._records: list[AcceptedInput] = []
        self._unsaved: list[AcceptedInput] = []
        self._acks: set[InputIntent] = set()
        self._candidate_retirements: list = []
        self._inventory_gate = None  # opt-in product's existing EmergencyBackup
        adapter.attach_input_admission(self)

    def _thread(self):
        if get_ident() != self._thread_id:
            raise RuntimeError("input admission must run on its owning event-loop thread")

    @property
    def held(self) -> AcceptedInput | None:
        return self._held

    @property
    def draft(self) -> InputIntent | None:
        return self._draft

    def current_accepted(self, activation) -> AcceptedInput | None:
        """Read the newest canonical accepted input for the exact live view.

        Editor intents/drafts are not stop targets. Stopped records remain
        observable until their existing owner retires them; never fall back to
        an older request merely because the newest one was stopped.
        """
        self._thread()
        selection = self.binding.selection
        if self._closed or selection is None or activation is None:
            return None
        record = self._current_accepted
        if (record is not None and record.intent.activation is activation
                and record.binding.selection is selection and not record._released
                and (record.execution is None or not record.execution.retired)):
            return record
        return None

    def protected_inputs(self) -> tuple[InputIntent, ...]:
        """Read exact draft/accepted custody, including handoff return loss.

        Prepared requests are projected by the core instead. No resubmission,
        acknowledgement or recipient transfer is performed here.
        """
        self._thread()
        intents = []
        if self._draft is not None:
            intents.append(self._draft)
        records = (*self._records, *self._unsaved, *((self._held,) if self._held is not None else ()))
        for record in records:
            execution = record.execution
            if execution is not None and execution.retired:
                continue
            if execution is None or (execution.ticket is None
                                     and self.adapter.owner.ticket_for_request(record.request) is None):
                intents.append(record.intent)
        intents.extend(data.accepted.intent for data in self.unsaved_owner.retained())
        return tuple(dict.fromkeys(intents))

    def abandon_recovered(self, core, recovery_record):
        """ADR-0007 handoff; no resend, Turn creation or physical shortcut."""
        self._thread()
        source = core.recovery_source(recovery_record)
        if source is None or source["kind"] != "input" or recovery_record["disposition"]["state"] != "ABANDONED":
            return False
        def matches(intent):
            selection = intent.selection
            target = None if selection is None else dict(store=selection.store_id,
                character=selection.conversation.character_id, conversation=selection.conversation.conversation_id.value)
            return (intent.submission.submission_id == source["request"]["submission"]
                and intent.submission.input_revision == source["request"]["revision"]
                and intent.submission.user_text == source["user"] and target == source["target"])
        if self._draft is not None and matches(self._draft):
            if self._draft.receipt is None or self._draft.receipt.disposition is not InputDisposition.DRAFT:
                return False
            self._draft = None
            self._generation += 1
        for data in self.unsaved_owner.retained():
            if not matches(data.accepted.intent): continue
            record = data.accepted
            if (not record._released or record._handoff_active or record.execution is not None and not record.execution.retired
                    or source["state"] == "ACCEPTED_WAIT" and (source["request"]["request_id"] != record.request.request_id
                        or source["request"]["accepted_at_us"] != record.accepted_at_us)):
                return False
            self.unsaved_owner._release_recovered(data, record.data_receipt)
        # Any still-unreturned preparation or handoff keeps the same source duty.
        return not any(matches(intent) for intent in self.protected_inputs())

    def can_withdraw_draft(self, intent):
        """Read-only eligibility shared by the explicit UX and final disposition."""
        self._thread()
        if (self._operating or intent is not self._draft or intent is None
                or intent._owner is not self
                or intent.receipt is None or intent.receipt.disposition is not InputDisposition.DRAFT):
            return False
        latest = self._canonical_intent(intent)
        return (latest.receipt is not None and latest.receipt.disposition in
                (InputDisposition.DRAFT, InputDisposition.REJECTED))

    def withdraw_draft(self, intent):
        """Exact explicit UNSENT disposition only; accepted duties are untouched."""
        if not self.can_withdraw_draft(intent):
            return False
        self._draft = None
        self._generation += 1
        return True

    def capture(self, submission: ChatSubmission, activation: ActivationAttempt | None,
                selection: ConversationSelection | None) -> InputIntent:
        self._thread()
        if (type(submission) is not ChatSubmission
                or (activation is not None and type(activation) is not ActivationAttempt)
                or (selection is not None and type(selection) is not ConversationSelection)):
            raise TypeError("typed input, exact activation and selection required")
        return InputIntent(submission, activation, selection, self)

    @staticmethod
    def _canonical_intent(intent: InputIntent) -> InputIntent:
        while intent.resubmission is not None:
            intent = intent.resubmission
        return intent

    def _capture_retry(self, intent: InputIntent) -> InputIntent:
        """Both explicit resend paths reserve the same retry before any callbacks."""
        self._thread()
        if type(intent) is not InputIntent or intent._owner is not self:
            raise ValueError("exact owned input intent required")
        latest = self._canonical_intent(intent)
        if (latest is not intent or latest.receipt is None
                or latest.receipt.disposition is InputDisposition.ACCEPTED):
            return latest
        fresh = self.capture(intent.submission, intent.activation, intent.selection)
        object.__setattr__(intent, "_resubmission", fresh)
        return fresh

    def _validate(self, intent: InputIntent) -> InputReason | None:
        s = intent.submission
        if (type(s.submission_id) is not int or s.submission_id < 1
                or type(s.input_revision) is not int or s.input_revision < 0
                or type(s.user_text) is not str or not s.user_text.strip()):
            return InputReason.INVALID
        try:
            body = s.user_text.encode("utf-8")
            persona = intent.activation.plan.instructions.encode("utf-8") if intent.activation is not None else b""
        except (UnicodeError, AttributeError):
            return InputReason.INVALID
        if len(body) > MAX_CURRENT_USER_UTF8_BYTES or len(persona) > MAX_PERSONA_UTF8_BYTES:
            return InputReason.OVERSIZE
        try:
            service = self.adapter.service
            if hasattr(service, "admit_content"):
                service.admit_content(intent.activation.plan.instructions, s.user_text)
            else:
                admit_content(intent.activation.plan.instructions, s.user_text,
                              model=getattr(service, "model_name", "gpt-5-mini"))
        except CapacityRejected as exc:
            return InputReason(exc.reason.value)
        except OpenAIChatServiceError:
            # A proven pre-admission provider refusal (including the isolated
            # trial quota) is rejection, not an uncertain submitted operation.
            # Publish the normal receipt so the editor retains text without
            # an unresolvable acknowledgement duty at AppClose.
            return InputReason.NOT_READY
        return None

    @contextmanager
    def _admission_guard(self, intent: InputIntent, bound=None, *, inventory_required=True):
        """Pure publication under binding → registry → core → storage → admission."""
        b, selection, activation = self.binding, intent.selection, intent.activation
        if selection is None or activation is None:
            yield False
            return
        with b._lock, b.registry._lock, self.adapter.owner._lock:
            with b.store.conversation_binding_guard(selection.store_id, selection.owner_session_id) as ready:
                with activation.admission._scoped_start_guard(activation.activation_id) as admitted:
                    current = (not self._closed and ready and admitted and b._selected_locked(selection)
                               and selection.conversation.character_id == activation.plan.character_id)
                    if inventory_required and self._inventory_gate is not None:
                        current = current and self._inventory_gate.admission_current(intent)
                    if bound is not None:
                        current = (current and bound.selection is selection and bound in b._active
                                   and not bound.fence._revoked and bound.store is b.store
                                   and bound.registry is b.registry and bound.request.activation is activation
                                   and bound.request._conversation_binding is bound
                                   and b.registry._is_authoritative_locked(bound.request))
                    yield bool(current)

    def _dependencies(self, intent: InputIntent) -> list[AcceptedInput]:
        result = []
        for record in self._records:
            selection = record.binding.selection
            if (record.binding.store is not self.binding.store
                    or selection.store_id != intent.selection.store_id
                    or selection.owner_session_id != intent.selection.owner_session_id
                    or selection.conversation.conversation_id != intent.selection.conversation.conversation_id
                    or record.request.character_id != intent.activation.plan.character_id):
                continue
            execution = record.execution
            if execution is None or execution.ticket is None:
                result.append(record)
                continue
            observation = self.adapter.owner.inspect(execution.ticket)
            if observation.logical_outcome is LogicalOutcome.UNRESOLVED or observation.block is not None:
                result.append(record)
        return result

    def _route(self, intent: InputIntent) -> InputDisposition:
        if self._held is not None:
            return InputDisposition.DRAFT
        dependencies = self._dependencies(intent)
        if not dependencies:
            return InputDisposition.ACCEPTED
        if len(dependencies) == 1:
            record = dependencies[0]
            execution = record.execution
            if execution is not None and execution.ticket is not None:
                observation = self.adapter.owner.inspect(execution.ticket)
                if (record.stop_cause is None and not record.interrupted and not record.binding.fence._revoked
                        and observation.materialization is Materialization.CONFIRMED
                        and observation.semantic is None and observation.block is None
                        and self.adapter.owner.provider_entered(execution.ticket)):
                    return InputDisposition.ACCEPTED
        return InputDisposition.DRAFT

    def _supersession_targets(self, intent: InputIntent, dependencies) -> tuple[AcceptedInput, ...]:
        # Storage dependencies decide preparation order, not live presentation
        # eligibility. A saved predecessor may still own Speech or an undelivered
        # final. Revoke its exact fence at formal acceptance, before callbacks.
        return tuple(record for record in self._records
                     if record in dependencies or record.binding.selection is intent.selection)

    def _publish(self, intent, disposition, reason=None, accepted=None):
        receipt = InputReceipt(intent, disposition, reason, accepted)
        object.__setattr__(intent, "_receipt", receipt)
        if disposition in (InputDisposition.ACCEPTED, InputDisposition.DRAFT):
            self._generation += 1
        return receipt

    def submit(self, intent: InputIntent, *, draft_only: bool = False) -> InputReceipt:
        """One-shot intent; duplicate/reentrant calls never admit it twice.

        draft_only updates an existing latest draft without promoting it after ack.
        Explicit resubmit_draft is required to send a previously unaccepted draft.
        """
        self._thread()
        if type(intent) is not InputIntent or intent._owner is not self:
            raise ValueError("exact owned input intent required")
        if intent.receipt is not None:
            return intent.receipt
        if self._operating:
            return InputReceipt(intent, InputDisposition.IN_PROGRESS)
        if (self._inventory_gate is not None and not draft_only and not self._closed
                and self._validate(intent) is None and intent.selection is not None and intent.activation is not None):
            ready = self._inventory_gate.request_admission(intent)
            # Queue publication may synchronously reenter and settle this exact
            # intent. Never replace its canonical receipt with the outer return.
            if intent.receipt is not None:
                return intent.receipt
            if ready is None:
                return InputReceipt(intent, InputDisposition.IN_PROGRESS)
            if not ready:
                return self._publish(intent, InputDisposition.REJECTED, InputReason.NOT_READY)
        self._operating = True  # before callback-capable activation/selection observations
        candidate = None
        candidate_id = None
        committed = False
        try:
            reason = self._validate(intent)
            if reason is not None:
                return self._publish(intent, InputDisposition.REJECTED, reason)
            if self._closed:
                return self._publish(intent, InputDisposition.REJECTED, InputReason.CLOSED)
            generation = self._generation
            if (draft_only and (self._draft is None or self._draft.selection is not intent.selection
                               or self._draft.activation is not intent.activation)):
                return self._publish(intent, InputDisposition.REJECTED, InputReason.STALE)
            if not self.binding.registry.can_accept(intent.activation):
                return self._publish(intent, InputDisposition.REJECTED, InputReason.NOT_READY)
            with self._admission_guard(intent, inventory_required=not draft_only) as ready:
                if not ready or generation != self._generation:
                    return self._publish(intent, InputDisposition.REJECTED, InputReason.NOT_READY)
                route = InputDisposition.DRAFT if draft_only else self._route(intent)
                if route is InputDisposition.DRAFT:
                    self._draft = intent
                    if not draft_only:
                        if self._held is not None:
                            self._stop(self._held, StopCause.SUPERSEDED)
                        for record in self._dependencies(intent):
                            self._stop(record, StopCause.SUPERSEDED)
                    # Pure stop/fence/unsaved duties precede receipt visibility.
                    # Adapter delivery remains outside the admission guard.
                    return self._publish(intent, route)
            candidate_id = uuid4().hex
            request = self.binding.registry.accept(intent.activation, request_id=candidate_id,
                                                   conversation_selection=intent.selection)
            if request is None:
                return self._publish(intent, InputDisposition.REJECTED, InputReason.NOT_READY)
            candidate = request
            bound = self.binding.bind(request, intent.selection)
            reason = self._validate(intent)  # coordinator/bind callbacks may cross expiry
            if reason is not None:
                return self._publish(intent, InputDisposition.REJECTED, reason)
            # Both registry acceptance and bind may call coordinator callbacks.
            # Final publication is pure under the existing exact binding guards.
            with self._admission_guard(intent, bound) as ready:
                if (generation != self._generation or not ready or self._route(intent) is not route):
                    return self._publish(intent, InputDisposition.REJECTED, InputReason.STALE)
                dependencies = self._dependencies(intent)
                predecessors = self._supersession_targets(intent, dependencies)
                record = AcceptedInput(intent, bound,
                    InputPhase.WAIT_PREDECESSOR_STORAGE if dependencies else InputPhase.READY_TO_PREPARE,
                    time_ns() // 1000)
                self._held = record
                # Identity projection only: all stop/save/physical facts remain
                # on the canonical record. Never search older outstanding work
                # after this newest accepted input has completed.
                self._current_accepted = record
                self._acks.add(intent)
                self._draft = None
                committed = True
                for predecessor in predecessors:
                    self._stop(predecessor, StopCause.SUPERSEDED)
                return self._publish(intent, InputDisposition.ACCEPTED, accepted=record)
        except Exception:
            # No formal input acceptance occurred; preserve the editor and other requests.
            if intent.receipt is not None:
                return intent.receipt
            return self._publish(intent, InputDisposition.REJECTED, InputReason.NOT_READY)
        finally:
            if candidate is None and candidate_id is not None:
                # Registry's canonical exact map survives accept caller return loss.
                with self.binding.registry._lock:
                    registered = self.binding.registry._requests.get(candidate_id)
                    if (registered is not None and registered.activation is intent.activation
                            and registered._conversation_selection is intent.selection):
                        candidate = registered
            if candidate is not None and not committed:
                bound = candidate._conversation_binding
                if bound is not None:
                    bound.fence.revoke(cause=StopCause.ACTIVATION_REVOKED)
                self._candidate_retirements.append(candidate)
                self._generation += 1
            self._operating = False
            self._drive_stops()

    def resubmit_draft(self, intent: InputIntent) -> InputReceipt:
        """Explicit user send; never called by storage completion/advance."""
        self._thread()
        if (type(intent) is not InputIntent or intent._owner is not self
                or intent.receipt is None or intent.receipt.disposition is not InputDisposition.DRAFT):
            raise ValueError("exact owned draft required")
        if intent.resubmission is not None:
            return self.submit(self._canonical_intent(intent))
        if self._draft is not intent:
            raise ValueError("only the exact latest draft can be resubmitted")
        return self.submit(self._capture_retry(intent))

    def acknowledge(self, receipt: InputReceipt) -> bool:
        self._thread()
        intent = receipt.intent
        if (intent._owner is not self or intent.receipt is not receipt
                or receipt.disposition is not InputDisposition.ACCEPTED):
            return False
        if not intent._acknowledged:
            object.__setattr__(intent, "_acknowledged", True)
            self._acks.discard(intent)
            self._generation += 1
        return True

    def acknowledged(self, receipt: InputReceipt) -> bool:
        """Canonical custody fact after acknowledgement caller return loss."""
        self._thread()
        if type(receipt) is not InputReceipt:
            return False
        intent = receipt.intent
        return (intent._owner is self and intent.receipt is receipt
                and receipt.disposition is InputDisposition.ACCEPTED and intent._acknowledged)

    def _stop(self, record: AcceptedInput, cause: StopCause, *, shutdown=False):
        if record.stop_cause is None and not record.interrupted:
            record.stop_cause = None if shutdown else cause
            record.interrupted = shutdown
        record.binding.fence.revoke(cause=record.stop_cause, shutdown=record.interrupted)
        if self._held is record:
            self._held = None
        if record.handoff is None and record.execution is None:
            self._retain_unsaved(record)
        self._generation += 1

    def _retain_unsaved(self, record):
        if record.unsaved is not None:
            return
        record.phase = InputPhase.NOT_MATERIALIZED
        record.live_terminal = TurnState.INTERRUPTED if record.interrupted else TurnState.CANCELLED
        record.unsaved = UnsavedInputData(record, record.intent.submission, record.binding)
        self._unsaved.append(record)
        self._generation += 1

    def cancel(self, record: AcceptedInput, cause: StopCause = StopCause.USER_CANCELLED):
        self._thread()
        if (type(record) is not AcceptedInput or record.intent._owner is not self
                or record.intent.receipt is None or record.intent.receipt.accepted is not record
                or type(cause) is not StopCause):
            raise ValueError("exact owned accepted input and typed stop required")
        self._stop(record, cause)
        self._drive_stops()

    def selection_changed(self, cause: StopCause = StopCause.CONVERSATION_SWITCHED, *, expected=None):
        """Caller fences before open/character switch; draft keeps its old target."""
        self._thread()
        if type(cause) is not StopCause:
            raise TypeError("typed selection stop required")
        cleared = self.binding.clear(cause, expected=expected)
        if self._held is not None:
            self._stop(self._held, cause)
        for record in tuple(self._records):
            self._stop(record, cause)
        self._generation += 1
        self._drive_stops()
        return cleared  # inert pre-callback Binding state, not execution permission

    def latch_shutdown(self):
        """Callback-free admission closure; existing duties remain owned."""
        self._thread()
        if not self._closed:
            self._closed = True
            self._generation += 1
        self.binding.begin_shutdown()
        self.adapter.latch_shutdown()

    def begin_shutdown(self):
        self.latch_shutdown()
        if self._shutdown_fenced:
            return
        if self._held is not None:
            self._stop(self._held, StopCause.USER_CANCELLED, shutdown=True)
        for record in tuple(self._records):
            self._stop(record, StopCause.USER_CANCELLED, shutdown=True)
        self._shutdown_fenced = True
        self._generation += 1

    def _drive_stops(self):
        if self._operating or self._driving:
            return
        self._driving = True
        try:
            self._stops()
        finally:
            self._driving = False

    def _stops(self):
        for candidate in tuple(self._candidate_retirements):
            try:
                self.binding.registry.release(candidate)
                with self.binding.registry._lock:
                    if self.binding.registry._is_authoritative_locked(candidate):
                        continue
                self._candidate_retirements.remove(candidate)
                self._generation += 1
            except Exception:
                continue
        for record in tuple(self._records):
            if record.execution is not None and not record._stop_delivered and record.stop_cause is not None:
                try:
                    self.adapter.cancel(record.execution, record.stop_cause)
                except Exception:
                    continue
                record._stop_delivered = True
                self._generation += 1

    def _prepare(self, record):
        record.phase = InputPhase.PREPARING
        record.handoff = ChatPreparationHandoff(record.request)
        self._generation += 1
        try:
            self.adapter.prepare_bound(record.binding, record.intent.submission, predecessor_resolved=True,
                                       accepted_at_us=record.accepted_at_us, handoff=record.handoff)
        except Exception:
            pass  # canonical handoff, never exception type/empty lookup, decides responsibility
        finally:
            handoff = record.handoff
            if handoff.execution is not None:
                record.execution = handoff.execution
                record.phase = InputPhase.ADAPTER_OWNED
                if record.execution.preparation_phase is PreparationPhase.UNACCEPTED:
                    record.phase = InputPhase.READY_TO_PREPARE
                    if record.stop_cause is not None or record.interrupted:
                        self._retain_unsaved(record)
            elif handoff.completed and handoff.adapter is self.adapter:
                # Supported adapter proves it returned without registering any execution.
                self._stop(record, StopCause.ACTIVATION_REVOKED)
                self._retain_unsaved(record)
            else:
                record.phase = InputPhase.PREPARATION_UNCERTAIN
            self._generation += 1

    def _handoff_unsaved(self):
        for record in tuple(self._unsaved):
            if record._handoff_active:
                continue
            record._handoff_active = True
            try:
                data = record.unsaved
                receipt = record.data_receipt or self.unsaved_owner.accept(data)
                if (type(receipt) is not UnsavedInputReceipt or receipt.data is not data
                        or receipt.owner_session_id != self.unsaved_owner.owner_session_id
                        or not self.unsaved_owner.owns(data, receipt)):
                    continue
                record.data_receipt = receipt
                if record.execution is None:
                    self.binding.registry.release(record.request)
                    with self.binding.registry._lock:
                        if self.binding.registry._is_authoritative_locked(record.request):
                            continue
                elif not self.adapter.retire_unprepared(record.execution, record.intent.submission):
                    continue
                record._released = True
                if self._current_accepted is record:
                    self._current_accepted = None
                self._unsaved.remove(record)
                if record in self._records:
                    self._records.remove(record)
                self._generation += 1
            except Exception:
                continue  # same exact data/receipt, including recipient acceptance return loss
            finally:
                record._handoff_active = False

    def advance(self):
        self._thread()
        if self._operating or self._driving:
            return
        self._driving = True
        try:
            if self._closed and not self._shutdown_fenced:
                self.begin_shutdown()
            if self._closed and not self._shutdown_delivered:
                self.adapter.shutdown()
                self._shutdown_delivered = True
                self._generation += 1
            self._stops()
            self.adapter.advance()
            self.binding.advance()
            for record in tuple(self._records):
                execution = record.execution
                if execution is not None and execution.retired:
                    self._records.remove(record)
                    if self._current_accepted is record:
                        self._current_accepted = None
                    self._generation += 1
                elif (execution is not None and execution.preparation_phase is PreparationPhase.UNACCEPTED
                      and record.unsaved is None):
                    if record.stop_cause is not None or record.interrupted:
                        self._retain_unsaved(record)
                    elif self.binding.is_current(record.binding):
                        self._prepare(record)  # same exact adapter execution/input, positive nonacceptance only
                    else:
                        self._stop(record, StopCause.ACTIVATION_REVOKED)
                        self._retain_unsaved(record)
            record = self._held
            if record is not None:
                current = self.binding.is_current(record.binding)
                # Callback-capable currentness check may have replaced/stopped this slot.
                if self._held is record:
                    if self._closed or not current:
                        self._stop(record, record.binding.fence._stop_cause or StopCause.ACTIVATION_REVOKED,
                                   shutdown=self._closed)
                    elif not self._dependencies(record.intent):
                        self._held = None
                        self._records.append(record)  # register ownership before adapter callbacks
                        self._prepare(record)
            self._stops()
            self._handoff_unsaved()
        finally:
            self._driving = False

    def observe(self) -> InputAdmissionObservation:
        """Body-free, read-only local obligations. No global safe-exit claim."""
        self._thread()
        retained, recipient_generation = self.unsaved_owner.observe()
        if any(type(value) is not int or value < 0 for value in (retained, recipient_generation)):
            raise RuntimeError("input retention observation unavailable")
        return InputAdmissionObservation(
            self._closed, int(self._held is not None), int(self._draft is not None),
            int(self._operating) + int(self._driving) + sum(r.execution is None or r.execution.preparation_phase in
                (PreparationPhase.UNACCEPTED, PreparationPhase.IN_PROGRESS, PreparationPhase.UNCERTAIN)
                for r in self._records),
            int(self._closed and (not self._shutdown_fenced or not self._shutdown_delivered))
            + len(self._candidate_retirements)
            + sum(r.stop_cause is not None and not r._stop_delivered
                                                 for r in self._records),
            len(self._unsaved), retained + len(self._unsaved) + int(self._draft is not None)
            + int(self._held is not None) + sum(r.unsaved is None and (r.execution is None
                or r.execution.preparation_phase is PreparationPhase.UNACCEPTED) for r in self._records),
            len(self._acks), self._generation + recipient_generation,
        )
