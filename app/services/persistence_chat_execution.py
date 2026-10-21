"""独立した保存対応 Chat execution。default composition からは使用しない。

呼出し側は accepted request/input、READY store、LIVE Conversation と解決済み
predecessor dependency を渡す。advance() は event loop から繰り返し呼ぶ。
retry deadline は core の値をそのまま公開し、write retry/照合は core が所有する。
この adapter は store close、Session/TTS、AppClose を所有しない。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from threading import RLock
from typing import Callable

from app.models.chat_context import ChatContextSnapshot
from app.models.chat_execution import ChatExecutionEventKind as E, ResponseCompleteness as C
from app.models.chat_submission import ChatSubmission
from app.models.conversation import Conversation, ConversationState, TurnState
from app.models.persistence import PreparationFailure as P, ProviderFailure as F, StopCause, TurnTicket
from app.services.activation_owned_chat import ActivationOwnedChatRequest, ActivationOwnedChatRequestRegistry
from app.services.openai_chat_service import OpenAIChatResult, OpenAIChatService, OpenAIChatServiceCancelled
from app.services.turn_persistence import PreparationAcceptance, PersistenceAdmissionClosed, TurnPersistenceOwner, TurnPreparationRegistration
from app.workers.chat_worker import ChatProviderEntryGate, ChatWorker, ChatWorkerAllocation, ChatWorkerControl, ChatWorkerTerminalKind, ProviderEntryAcceptance
from app.workers.chat_worker_runner import ChatWorkerDispatchRejected, ChatWorkerExecutionHandle, ChatWorkerRunner, ChatWorkerRegistration, ChatWorkerRegistrationPending
from app.workers.chat_action_lifecycle import ExternalCall, call_external


class _CoordinationLock:
    """Run requested progress only after the final recursive acquisition exits."""

    def __init__(self, after_unlock):
        self._lock = RLock()
        self._after_unlock = after_unlock

    def acquire(self, *args, **kwargs):
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        self._lock.release()
        if not self._lock._is_owned():
            self._after_unlock()

    def _is_owned(self):
        return self._lock._is_owned()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


class ChatExecutionFence:
    """呼出し側が Conversation/selection/delete binding を一方向に失効させる。"""

    def __init__(self, *, coordination_lock=None) -> None:
        # A product selection owner shares its pure coordination lock with
        # every captured fence. Entry callbacks can then reenter selection
        # without an owner-lock/fence-lock inversion across threads.
        self._lock = coordination_lock if coordination_lock is not None else RLock()
        self._revoked = False
        self._stop_cause: StopCause | None = None
        self._shutdown = False

    def revoke(self, *, cause: StopCause | None = None, shutdown: bool = False) -> None:
        if cause is not None and type(cause) is not StopCause:
            raise TypeError("fence stop cause must be typed")
        with self._lock:
            self._revoked = True
            self._stop_cause = self._stop_cause or cause
            self._shutdown = self._shutdown or shutdown


class PreparationPhase(str, Enum):
    UNACCEPTED = "unaccepted"
    IN_PROGRESS = "in_progress"
    ACCEPTED = "accepted"
    UNCERTAIN = "uncertain"


class EntryPhase(str, Enum):
    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    COMMITTED = "committed"
    INVOKED = "invoked"
    REJECTED = "rejected"
    UNCERTAIN = "uncertain"


class AllocationPhase(str, Enum):
    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    ALLOCATED = "allocated"
    REGISTERED = "registered"
    UNCERTAIN = "uncertain"


class InvocationPhase(str, Enum):
    NOT_ASSIGNED = "not_assigned"
    ASSIGNED = "assigned"
    STARTED = "started"
    RETURNED = "returned"


@dataclass(slots=True)
class ChatPreparationHandoff:
    """Exact caller-owned registration evidence, including prepare return loss."""

    request: ActivationOwnedChatRequest = field(repr=False)
    adapter: object | None = field(default=None, repr=False)
    execution: PersistenceChatExecution | None = field(default=None, repr=False)
    completed: bool = False


@dataclass(frozen=True, slots=True)
class ChatExecutionShutdownObservation:
    """Body-free read-only aggregate; no runnable or execution authority."""

    new_admission_closed: bool
    pending_preparations: int
    pending_workers: int
    pending_actions: int
    pending_invocations: int
    pending_semantic_events: int
    pending_callback_acknowledgements: int
    pending_cleanup: int
    pending_registry_retirements: int
    obligation_generation: int
    pending_executor_deliveries: int = 0
    pending_executor_handoffs: int = 0
    pending_executor_cleanup: int = 0
    executor_conflicts: int = 0
    executor_generation: int = 0
    pending_registry_release_retries: int = 0
    pending_presentations: int = 0

    @property
    def settled(self) -> bool:
        return self.new_admission_closed and not any((
            self.pending_preparations, self.pending_workers, self.pending_actions,
            self.pending_invocations, self.pending_semantic_events,
            self.pending_callback_acknowledgements, self.pending_cleanup,
            self.pending_registry_retirements,
            self.pending_executor_deliveries, self.pending_executor_handoffs,
            self.pending_executor_cleanup, self.executor_conflicts,
            self.pending_presentations,
        ))

    @property
    def progress_pending(self) -> bool:
        return bool(self.pending_preparations or self.pending_workers or self.pending_actions
                    or self.pending_invocations or self.pending_semantic_events
                    or self.pending_callback_acknowledgements or self.pending_cleanup
                    or self.pending_registry_release_retries
                    or self.pending_executor_deliveries or self.pending_executor_handoffs
                    or self.pending_executor_cleanup or self.executor_conflicts or self.pending_presentations)


@dataclass(eq=False)
class _ExecutionAction:
    """Reserved under coordination; executed after releasing all authority locks."""

    kind: str
    execution: PersistenceChatExecution
    decision: object = None
    started: bool = False
    returned: bool = False
    call: ExternalCall = field(default_factory=ExternalCall, repr=False)
    frame_owner: list = field(default_factory=lambda: [None], repr=False)
    invalidated: bytearray = field(default_factory=lambda: bytearray(1), repr=False)
    allocation_start_commit: bytearray = field(default_factory=lambda: bytearray(1), repr=False)
    prepared_call: tuple | None = field(default=None, repr=False)
    reserved_handle: list = field(default_factory=lambda: [None], repr=False)

    @property
    def frame_active(self):
        frame = self.frame_owner[0]
        return frame is not None and not frame[0]


@dataclass(eq=False)
class PersistenceChatExecution:
    request: ActivationOwnedChatRequest
    submission: ChatSubmission | None
    conversation: Conversation
    fence: ChatExecutionFence
    control: ChatWorkerControl
    accepted_at_us: int | None = None
    preparation_phase: PreparationPhase = PreparationPhase.UNACCEPTED
    entry_phase: EntryPhase = EntryPhase.NOT_STARTED
    entry_coordinating: bool = False
    entry_evidence_confirmed: bool = False
    allocation_phase: AllocationPhase = AllocationPhase.NOT_STARTED
    invocation_phase: InvocationPhase = InvocationPhase.NOT_ASSIGNED
    invocation_failed: bool = False
    invocation_continuation_pending: bool = False
    invocation_owner: ChatWorker | None = field(default=None, repr=False)
    invocation_call: ExternalCall = field(default_factory=lambda: ExternalCall(capture=False), repr=False)
    invocation_frame_owner: list = field(default_factory=lambda: [None], repr=False)
    allocation: ChatWorkerAllocation = field(default_factory=ChatWorkerAllocation, repr=False)
    runner_registration: ChatWorkerRegistration = field(default_factory=ChatWorkerRegistration, repr=False)
    allocation_cleanup_completed: bool = False
    cleaning_allocation: bool = False
    ticket: TurnTicket | None = None
    worker: ChatWorker | None = None
    handle: ChatWorkerExecutionHandle | None = None
    stop_cause: StopCause | None = None
    preparation_failure: P | None = None
    capacity_rejection: object = None
    dispatch_attempted: bool = False
    dispatch_returned: bool = False
    retired: bool = False
    _registry_release_pending: bool = field(default=False, repr=False)
    notified: bool = False
    notifying: bool = False
    consuming_events: bool = False
    pending_action: _ExecutionAction | None = field(default=None, repr=False)
    registration: TurnPreparationRegistration | None = field(default=None, repr=False)
    _snapshot: ChatContextSnapshot | None = field(default=None, repr=False)
    presentation_completed: bool = True

    @property
    def snapshot(self) -> ChatContextSnapshot | None:
        return self._snapshot

    @property
    def physical_returned(self) -> bool:
        if self.runner_registration.acceptance_uncertain or self.runner_registration.frame_active:
            return False
        if self.invocation_continuation_pending:
            return False
        if self.pending_action is not None and self.pending_action.kind in ("allocate", "dispatch", "registration_recovery", "continuation", "cleanup", "reject_unstarted"):
            return False
        if (self.control.provider_entry_attempt.acceptance is ProviderEntryAcceptance.ACCEPTED
                and not self.entry_evidence_confirmed):
            return False
        if self.handle is not None and self.handle.invocation_continuation_pending:
            return False
        if self.control.provider_entry_attempt.acceptance is ProviderEntryAcceptance.UNCERTAIN:
            return False
        if self.control.provider_entry_committed and self.invocation_phase is InvocationPhase.NOT_ASSIGNED:
            return False  # a runtime bit can block settlement, never prove it
        if self.invocation_phase in (InvocationPhase.ASSIGNED, InvocationPhase.STARTED):
            return False
        if not self.dispatch_attempted:
            if self.handle is not None and not self.handle.is_return_settled():
                return False
            return (self.allocation_phase is AllocationPhase.NOT_STARTED and self.allocation.worker is None
                    or self.allocation_cleanup_completed)
        if self.handle is not None and self.handle.dispatch_rejected:
            return (self.dispatch_returned and self.handle.is_return_settled()
                    and self.allocation_cleanup_completed)
        if self.handle is not None and self.handle.worker_proven_unstarted:
            return self.runner_returned and self.allocation_cleanup_completed
        return self.runner_returned

    @property
    def runner_returned(self) -> bool:
        """Runner return evidence, independent of invocation/cleanup obligations."""
        return (self.dispatch_returned and self.handle is not None
                and not self.handle.dispatch_rejected and self.handle.is_return_settled())


class PersistenceChatExecutionAdapter:
    """Execution/event ownership only; persistence responsibility stays in core.

    Lock order: adapter → fence → registry → control/global gate → core →
    storage → exact admission. Callback-capable checks precede the pure entry
    leaf; no provider or external UI callback executes inside that leaf.
    Injected runners must retain exact registration acceptance in the supplied
    receipt before handle publication, and the handle until physical settlement.
    on_terminal runs from advance() after claim and must tolerate redelivery.
    """

    def __init__(
        self, owner: TurnPersistenceOwner, registry: ActivationOwnedChatRequestRegistry,
        service: OpenAIChatService, runner: ChatWorkerRunner, *,
        provider_entry_gate: ChatProviderEntryGate | None = None,
        worker_factory: Callable[..., ChatWorker] = ChatWorker,
        on_terminal: Callable[[PersistenceChatExecution, object], None] | None = None,
    ) -> None:
        self.owner, self.registry, self.service, self.runner = owner, registry, service, runner
        self._gate = provider_entry_gate or ChatProviderEntryGate()
        self._factory, self._on_terminal = worker_factory, on_terminal
        self._lock = _CoordinationLock(self._after_unlock)
        self._observation_lock = self._lock._lock
        self._executions: dict[ActivationOwnedChatRequest, PersistenceChatExecution] = {}
        self._shutdown = False
        self._drive_owner = [None]
        self._advance_requested = False
        self._observation_generation = 0
        self._result_recipient = None
        self._input_admission = None

    def attach_input_admission(self, admission: object) -> None:
        """Record the dedicated input progress owner, without execution authority."""
        with self._observation_lock:
            if (admission is None or self._shutdown or self._input_admission is not None
                    or any(not execution.retired for execution in self._executions.values())):
                raise ValueError("a fresh dedicated adapter and exact input admission are required")
            self._input_admission = admission
            self._observation_generation += 1

    def shutdown_composition_matches(self, admission: object | None, recipient: object | None) -> bool:
        """Read-only exact composition check; no body, drive or authority handoff."""
        with self._observation_lock:
            return (self._input_admission is admission
                    and (admission is None or self._result_recipient is recipient))

    def attach_result_recipient(self, recipient: object) -> None:
        """Opt in before preparation; one dedicated continuous presentation owner."""
        with self._lock:
            if recipient is None or self._shutdown or self._executions or self._result_recipient is not None:
                raise ValueError("a fresh dedicated adapter and exact recipient are required")
            self._result_recipient = recipient
            self._observation_generation += 1

    def presentation_executions(self, recipient: object) -> tuple[PersistenceChatExecution, ...]:
        with self._observation_lock:
            if recipient is None or self._result_recipient is not recipient:
                raise ValueError("exact presentation recipient required")
            return tuple(e for e in self._executions.values() if not e.presentation_completed)

    def acknowledge_presentation(self, execution: PersistenceChatExecution, recipient: object) -> None:
        """UI applied/fenced and Speech logically ended; physical cleanup stays in Speech."""
        with self._lock:
            self._exact(execution)
            if recipient is None or self._result_recipient is not recipient:
                raise ValueError("exact presentation recipient required")
            decision = self.owner.inspect(execution.ticket).semantic
            if decision is None or (decision.state is TurnState.SUCCEEDED
                    and not self.owner.final_handoff_completed(execution.ticket, recipient)):
                raise ValueError("terminal and final body acknowledgement required")
            if not execution.presentation_completed:
                execution.presentation_completed = True
                self._observation_generation += 1

    @property
    def _driving(self):
        frame = self._drive_owner[0]
        return frame is not None and not frame[0]

    def _after_unlock(self):
        if self._advance_requested and not self._driving:
            self._advance_requested = False
            try:
                self.advance()
            except Exception:
                # Progress failure must not replace the outer operation's
                # result. The same owned duty remains for the event loop.
                self._advance_requested = True

    def prepare(
        self, request: ActivationOwnedChatRequest, submission: ChatSubmission,
        conversation: Conversation, *, predecessor_resolved: bool,
        fence: ChatExecutionFence, accepted_at_us: int | None = None,
        handoff: ChatPreparationHandoff | None = None,
    ) -> PersistenceChatExecution:
        with self._lock:
            if handoff is not None and (type(handoff) is not ChatPreparationHandoff
                    or handoff.request is not request or handoff.adapter is not self):
                raise ValueError("exact preparation handoff required")
            if self._shutdown:
                raise PersistenceAdmissionClosed("adapter shutdown is latched")
            self._observation_generation += 1
            if predecessor_resolved is not True:
                raise ValueError("predecessor persistence dependency must already be resolved")
            if (type(request) is not ActivationOwnedChatRequest or type(submission) is not ChatSubmission
                    or type(conversation) is not Conversation or type(fence) is not ChatExecutionFence
                    or conversation.state is not ConversationState.LIVE
                    or conversation.character_id != request.character_id):
                raise ValueError("accepted request/input/LIVE binding is required")
            binding = request._conversation_binding
            if request._conversation_selection is not None and binding is None:
                raise ValueError("product request requires its verified binding")
            if binding is not None:
                # Product bindings cannot be bypassed via the standalone API.
                # Use captured objects, never the current selected Conversation.
                if (binding.request is not request or binding.conversation is not conversation
                        or binding.fence is not fence or binding.registry is not self.registry
                        or binding.store is not self.owner.preparation_store):
                    raise ValueError("exact product Conversation binding mismatch")
                with binding.fence._lock:
                    if not binding.selection._owner._current_locked(binding):
                        raise PersistenceAdmissionClosed("product Conversation binding is no longer current")
            execution = self._executions.get(request)
            if execution is not None:
                if execution.preparation_phase is not PreparationPhase.UNACCEPTED:
                    raise ValueError("request already has an execution owner")
                if (execution.submission != submission or execution.conversation != conversation
                        or execution.fence is not fence or execution.accepted_at_us != accepted_at_us):
                    raise ValueError("redrive must preserve the exact accepted input/binding")
            else:
                execution = PersistenceChatExecution(
                    request, submission, conversation, fence,
                    ChatWorkerControl(self._gate, request.admission, request.activation_id, request.request_id),
                    accepted_at_us=accepted_at_us,
                    presentation_completed=self._result_recipient is None,
                )
                self._executions[request] = execution
            if handoff is not None:
                handoff.execution = execution
            # Reserve before *any* callback-capable admission observation.
            execution.registration = TurnPreparationRegistration(request)
            execution.preparation_phase = PreparationPhase.IN_PROGRESS
            core_called = False
            try:
                with fence._lock, self.registry._lock:
                    if not self._live(execution):
                        raise PersistenceAdmissionClosed("exact request/binding is no longer live")
                core_called = True
                execution.ticket = self.owner.prepare(
                    conversation_id=conversation.conversation_id, character_id=request.character_id,
                    user_text=submission.user_text, instructions=request.instructions, request_owner=request,
                    accepted_at_us=accepted_at_us,
                    registration=execution.registration,
                    final_recipient=self._result_recipient,
                )
            except Exception:
                # Acceptance facts survive return loss and core retirement.
                # Lookup absence alone cannot prove nonacceptance: retirement
                # deliberately releases the core's request-owner reference.
                execution.preparation_phase = PreparationPhase.UNCERTAIN
                execution.ticket = execution.ticket or self._registered_ticket(execution)
                if execution.ticket is not None:
                    execution.preparation_phase = PreparationPhase.ACCEPTED
                else:
                    try:
                        execution.ticket = self.owner.ticket_for_request(request)
                    except Exception:
                        pass
                    else:
                        if execution.ticket is not None:
                            execution.preparation_phase = PreparationPhase.ACCEPTED
                    if (execution.ticket is None and (not core_called
                            or (execution.registration.owner is self.owner
                                and execution.registration.acceptance is PreparationAcceptance.UNACCEPTED))):
                        execution.preparation_phase = PreparationPhase.UNACCEPTED
                if execution.preparation_phase is not PreparationPhase.UNACCEPTED:
                    execution.preparation_failure = P.PREPARATION_FAILED
                    execution.control.request_stop()
                raise
            execution.preparation_phase = PreparationPhase.ACCEPTED
            self._known_stop(execution)
            return execution

    def prepare_bound(self, binding, submission: ChatSubmission, *, predecessor_resolved: bool,
                      accepted_at_us: int | None = None,
                      handoff: ChatPreparationHandoff | None = None) -> PersistenceChatExecution:
        """Explicit opt-in handoff; default application never calls this API."""
        from app.services.conversation_binding import ConversationRequestBinding
        if handoff is not None:
            if (type(handoff) is not ChatPreparationHandoff or type(binding) is not ConversationRequestBinding
                    or handoff.request is not binding.request or handoff.adapter is not None):
                raise ValueError("fresh exact preparation handoff required")
            handoff.adapter = self
        try:
            if (type(binding) is not ConversationRequestBinding
                    or not binding.selection._owner.is_current(binding)):
                raise PersistenceAdmissionClosed("product Conversation binding is not current")
            return self.prepare(binding.request, submission, binding.conversation,
                                predecessor_resolved=predecessor_resolved, fence=binding.fence,
                                accepted_at_us=accepted_at_us, handoff=handoff)
        finally:
            if handoff is not None:
                handoff.completed = True

    def retire_unprepared(self, execution: PersistenceChatExecution, submission: ChatSubmission) -> bool:
        """Caller has retained the exact unsaved input; release only proven unaccepted work.

        Input admission calls this after its separate data-owner acknowledgement.
        UNCERTAIN/IN_PROGRESS and all ticket/worker duties stay with this adapter.
        """
        with self._lock:
            self._exact(execution)
            if execution.retired:
                return True
            if (execution.preparation_phase is not PreparationPhase.UNACCEPTED
                    or execution.ticket is not None or execution.worker is not None
                    or execution.submission is not submission
                    or not execution.control.is_stop_requested()):
                return False
            self.registry.release(execution.request)
            if self.registry._is_authoritative_locked(execution.request):
                return False
            execution.retired = True
            execution.presentation_completed = True
            execution.submission = None
            self._observation_generation += 1
            return True

    @staticmethod
    def _registered_ticket(execution):
        registration = execution.registration
        if registration is None:
            return None
        return (registration.registered_ticket if registration.acceptance is PreparationAcceptance.ACCEPTED
                else registration.ticket)

    def _exact(self, execution: PersistenceChatExecution) -> None:
        if self._executions.get(execution.request) is not execution:
            raise ValueError("not the exact execution")

    def execution_for(self, request: ActivationOwnedChatRequest) -> PersistenceChatExecution | None:
        """Read an owned execution, including an uncertain preparation return."""
        with self._lock:
            return self._executions.get(request)

    def _live(self, execution: PersistenceChatExecution) -> bool:
        # The coordinator observation can call application code in test adapters.
        valid = self.registry.is_authoritative(execution.request)
        return valid and self._live_leaf(execution)

    def _live_leaf(self, execution: PersistenceChatExecution) -> bool:
        return (not self._shutdown and not execution.retired and execution.stop_cause is None
                and not execution.fence._revoked and not execution.control.is_stop_requested()
                and self.registry._is_authoritative_locked(execution.request)
                and execution.request.admission.is_open)

    def _authority_valid(self, execution: PersistenceChatExecution) -> bool:
        # A cooperative worker stop flag has no semantic cause. Only the
        # registry/activation/fence owners can prove authority invalidation.
        valid = self.registry.is_authoritative(execution.request)
        return (valid and not execution.fence._revoked
                and self.registry._is_authoritative_locked(execution.request)
                and execution.request.admission.is_open)

    def _known_stop(self, execution: PersistenceChatExecution) -> bool:
        ticket = execution.ticket
        if ticket is None:
            return self._shutdown or execution.stop_cause is not None
        if self.owner.inspect(ticket).semantic is not None:
            return True
        if self._shutdown or execution.fence._shutdown:
            self.owner.shutdown()
            return True
        cause = execution.stop_cause or execution.fence._stop_cause
        if cause is None and execution.preparation_failure is not None:
            return False  # preserve the known typed failure during claim redrive
        if cause is None and not self._authority_valid(execution):
            cause = StopCause.ACTIVATION_REVOKED
        # Authority observation may itself latch a typed stop or shutdown.
        if self._shutdown or execution.fence._shutdown:
            self.owner.shutdown()
            return True
        cause = execution.stop_cause or execution.fence._stop_cause or cause
        if cause is not None:
            execution.stop_cause = cause
            execution.control.request_stop()
            self.owner.cancel(ticket, cause)
            return True
        return False

    def enter(self, execution: PersistenceChatExecution) -> bool:
        with self._lock, execution.fence._lock, self.registry._lock:
            self._observation_generation += 1
            self._exact(execution)
            if not self._worker_bound(execution):
                return False
            if execution.entry_phase is not EntryPhase.NOT_STARTED:
                return False
            # One coordinator owns the whole callback-capable entry attempt.
            # Nested/competing calls neither commit nor reject the outer duty.
            attempt = execution.control.provider_entry_attempt
            if (attempt.control is not execution.control
                    or attempt.activation_id != execution.request.activation_id
                    or attempt.operation_id != execution.request.request_id
                    or (attempt.responsibility is not None and attempt.responsibility is not execution)):
                raise ValueError("runtime commit responsibility mismatch")
            attempt.responsibility = execution
            execution.entry_phase = EntryPhase.IN_PROGRESS
            execution.entry_coordinating = True
            try:
                if self._known_stop(execution):
                    return False
                from app.models.model_capacity import CapacityRejected
                try:
                    if hasattr(self.service, "validate_capacity"):
                        self.service.validate_capacity(execution.request.capacity)
                except CapacityRejected as exc:
                    execution.capacity_rejection = exc.reason
                    execution.preparation_failure = P.PREPARATION_FAILED
                    self.owner.reject_preparation(execution.ticket, execution.preparation_failure)
                    return False

                def evidence_commit(runtime_commit):
                    def commit_with_invocation_owner(fresh, entered):
                        execution.invocation_owner = execution.worker
                        def accepted():
                            try:
                                entered()
                            finally:
                                self._publish_entry_assignment(execution)
                        try:
                            return runtime_commit(
                                final_acceptance=lambda: (fresh() and self._worker_bound_leaf(execution)
                                                          and self._live_leaf(execution)),
                                on_accepted=accepted,
                            )
                        finally:
                            if attempt.acceptance is ProviderEntryAcceptance.ACCEPTED:
                                self._recover_entry_assignment(execution)
                            elif attempt.acceptance is ProviderEntryAcceptance.UNACCEPTED:
                                execution.invocation_owner = None
                    return self.owner.commit_provider_entry(
                        execution.ticket, execution.request, execution.snapshot,
                        commit_with_invocation_owner,
                        commit_accepted=lambda: attempt.acceptance is ProviderEntryAcceptance.ACCEPTED,
                    )

                entered = execution.control.begin_provider_entry(
                    lambda: self._live(execution) and bool(getattr(self.service, "accepts_new_requests", True)),
                    entry_commit=evidence_commit,
                )
                if not entered and attempt.acceptance is ProviderEntryAcceptance.UNACCEPTED:
                    if not self._known_stop(execution):
                        execution.preparation_failure = P.PROVIDER_ENTRY_REJECTED
                        self.owner.reject_preparation(execution.ticket, execution.preparation_failure)
                return attempt.acceptance is ProviderEntryAcceptance.ACCEPTED
            except Exception:
                # Paired commit may have succeeded before a guard's return
                # was lost. The exact worker still owns the invocation.
                if attempt.acceptance is ProviderEntryAcceptance.ACCEPTED:
                    self._recover_entry_assignment(execution)
                    return True
                raise
            finally:
                execution.entry_coordinating = False
                if attempt.acceptance is ProviderEntryAcceptance.ACCEPTED:
                    self._recover_entry_evidence(execution)
                if (attempt.acceptance is ProviderEntryAcceptance.UNACCEPTED
                        and execution.control.provider_entry_committed):
                    # A broken/lost authoritative receipt cannot be normalized
                    # to unaccepted or successful from the bit alone.
                    attempt.acceptance = ProviderEntryAcceptance.UNCERTAIN
                if execution.entry_phase is EntryPhase.IN_PROGRESS:
                    execution.entry_phase = (EntryPhase.UNCERTAIN
                        if attempt.acceptance is ProviderEntryAcceptance.UNCERTAIN else EntryPhase.REJECTED)

    def _publish_entry_assignment(self, execution):
        self._recover_entry_assignment(execution)

    @staticmethod
    def _recover_entry_assignment(execution):
        # Pure recovery from the exact prebound acceptance slot. This is not a
        # new admission decision and cannot roll back nested invocation progress.
        execution.invocation_owner = execution.worker
        if execution.invocation_phase is InvocationPhase.NOT_ASSIGNED:
            execution.invocation_phase = InvocationPhase.ASSIGNED
        if execution.entry_phase is EntryPhase.IN_PROGRESS:
            execution.entry_phase = EntryPhase.COMMITTED

    def _recover_entry_evidence(self, execution) -> bool:
        attempt = execution.control.provider_entry_attempt
        if attempt.acceptance is not ProviderEntryAcceptance.ACCEPTED or attempt.responsibility is not execution:
            return True  # no accepted evidence handoff
        if not execution.entry_evidence_confirmed:
            try:
                if not self.owner.provider_entered(execution.ticket):
                    self.owner.record_provider_entry(execution.ticket, execution.request)
                execution.entry_evidence_confirmed = self.owner.provider_entered(execution.ticket)
            except Exception:
                pass  # same exact evidence obligation is redriven by advance
        return execution.entry_evidence_confirmed

    @staticmethod
    def _worker_bound_leaf(execution):
        worker, handle = execution.worker, execution.handle
        return (execution.allocation_phase is AllocationPhase.REGISTERED
                and execution.dispatch_attempted and worker is not None and handle is not None
                and (execution.dispatch_returned or execution.control._run_started)
                and worker.control is execution.control and handle.control is execution.control
                and handle.identity.worker_identity == id(worker)
                and handle.identity.interaction_id == execution.request.request_id
                and not handle._completed.is_set())

    def _invoke(self, execution: PersistenceChatExecution, invocation: Callable[[], object]) -> object:
        if self._authority_scope_owned(execution):
            # A callback inside coordination may deliver a worker on this same
            # stack. Leave its accepted handoff pending for unlocked delivery.
            raise OpenAIChatServiceCancelled()
        frame = bytearray(1)  # this exact delivery's physical return, before owner publication
        owned = False
        try:
            with self._lock:
                self._exact(execution)
                if execution.entry_phase is EntryPhase.NOT_STARTED:
                    try:
                        self.enter(execution)
                    except Exception:
                        if execution.invocation_phase is not InvocationPhase.ASSIGNED:
                            raise
                self._recover_invocation_return(execution)
                previous = execution.invocation_frame_owner[0]
                if (execution.invocation_phase is not InvocationPhase.ASSIGNED
                        or execution.control.provider_entry_attempt.invocation_started
                        or (previous is not None and not previous[0])
                        or execution.entry_coordinating
                        or execution.invocation_owner is not execution.worker):
                    raise OpenAIChatServiceCancelled()
                # Protection already covers this guard's exit. Stop cannot
                # erase the accepted duty, including a proven uncalled delivery.
                execution.invocation_frame_owner[0] = frame
                owned = True
            with self._lock:
                execution.entry_phase = EntryPhase.INVOKED
                execution.control.provider_entry_attempt.invocation_started = True
                execution.invocation_phase = InvocationPhase.STARTED
            return call_external(execution.invocation_call, invocation)
        except BaseException:
            if owned:
                with self._lock:
                    execution.invocation_failed = True
            raise
        finally:
            if owned:
                # No lock, publication, or callback precedes this fixed slot.
                # Cleanup failure leaves a returned owner, never a fake active one.
                frame[0] = 1
                with self._lock:
                    if execution.invocation_frame_owner[0] is frame:
                        try:
                            self._recover_invocation_return(execution)
                        except Exception:
                            pass  # advance recovers the same physical facts

    @staticmethod
    def _recover_invocation_return(execution):
        facts = execution.invocation_call.facts
        frame = execution.invocation_frame_owner[0]
        if frame is not None and not frame[0]:
            return
        if facts[1]:
            execution.invocation_failed = not bool(facts[2])
            execution.invocation_phase = InvocationPhase.RETURNED
        elif frame is not None and frame[0] and not facts[0]:
            # Only a frame that positively never reached the provider call
            # can restore this already accepted exact invocation handoff.
            execution.control.provider_entry_attempt.invocation_started = False
            execution.invocation_phase = InvocationPhase.ASSIGNED
            execution.entry_phase = EntryPhase.COMMITTED
        execution.invocation_frame_owner[0] = None

    @staticmethod
    def _worker_bound(execution: PersistenceChatExecution) -> bool:
        worker, handle = execution.worker, execution.handle
        return (execution.allocation_phase is AllocationPhase.REGISTERED
                and execution.dispatch_attempted and worker is not None and handle is not None
                and (execution.dispatch_returned or execution.control.run_started)
                and worker.control is execution.control and handle.control is execution.control
                and handle.identity.worker_identity == id(worker)
                and handle.identity.interaction_id == execution.request.request_id
                and not handle.is_completed())

    def cancel(self, execution: PersistenceChatExecution, cause: StopCause = StopCause.USER_CANCELLED) -> None:
        if type(cause) is not StopCause:
            raise TypeError("stop cause must be typed")
        with self._lock:
            self._observation_generation += 1
            self._exact(execution)
            if execution.stop_cause is None:
                execution.stop_cause = cause
            execution.control.request_stop()
            if execution.ticket is not None:
                self.owner.cancel(execution.ticket, cause)

    def latch_shutdown(self) -> None:
        with self._observation_lock:
            first_shutdown = not self._shutdown
            self._shutdown = True
            self._gate.close()
            self.owner.latch_shutdown()
            self.runner.close_new_admission()
            if first_shutdown:
                self._observation_generation += 1

    def shutdown(self) -> None:
        self.latch_shutdown()
        with self._lock:
            for execution in self._executions.values():
                execution.control.request_stop()
            self.owner.shutdown()

    def _consume_events(self, execution: PersistenceChatExecution) -> None:
        with self._lock:
            if execution.consuming_events:
                return
            execution.consuming_events = True
            try:
                self._drain_events(execution)
            finally:
                execution.consuming_events = False

    def _authority_scope_owned(self, execution) -> bool:
        return any(lock._is_owned() for lock in (
            self._lock, execution.fence._lock, self.registry._lock,
            execution.control._state_lock, self._gate._state_lock,
            self.owner._lock, execution.request.admission._lock,
        ))

    def _semantic_event_ready(self, execution) -> None:
        # A guard/registration callback may have delivered a worker on an outer
        # authority stack. Retain its mailbox and avoid a reverse lock edge.
        if not self._authority_scope_owned(execution):
            with self._lock:
                self._observation_generation += 1
            self._consume_events(execution)
        elif self._lock._is_owned() and not self._driving:
            self._advance_requested = True

    def _drain_events(self, execution: PersistenceChatExecution) -> None:
        with self._lock, execution.fence._lock, self.registry._lock:
            worker = execution.worker
            if worker is None:
                return
            for event in worker.pending_semantic_events():
                if not self._known_stop(execution):
                    if not self._recover_entry_evidence(execution):
                        return  # retain event; never downgrade an accepted entry
                    entered = self.owner.provider_entered(execution.ticket)
                    if event.kind in (E.CANCELLED, E.FINISHED):
                        self.owner.worker_finished(execution.ticket, execution.request,
                                                   authority_valid=self._authority_valid(execution))
                    elif not entered:
                        self.owner.reject_preparation(execution.ticket, execution.preparation_failure or P.PREPARATION_FAILED)
                    elif event.kind is E.FAILURE:
                        self.owner.provider_failed(execution.ticket, execution.request, event.failure)
                    else:
                        result = event.result
                        fact = result.completeness if type(result) is OpenAIChatResult else C.INVALID
                        failure = {C.INCOMPLETE: F.INCOMPLETE, C.INVALID: F.INVALID,
                                   C.UNVERIFIED: F.INVALID, C.EMPTY: F.EMPTY, C.ERROR: F.ERROR}.get(fact)
                        if fact is C.COMPLETE:
                            with execution.request.admission._scoped_start_guard(execution.request.activation_id):
                                text = result.reply
                                if type(text) is str and not text.strip():
                                    failure = F.EMPTY
                                else:
                                    decision = self.owner.complete_final(
                                        execution.ticket, execution.request, text, complete=True,
                                        exact_live=self._live_leaf(execution),
                                        final_acceptance=lambda: self._live_leaf(execution),
                                    )
                                    if decision is None:
                                        if not self._known_stop(execution):
                                            if not execution.control.is_stop_requested():
                                                return
                                            self.owner.worker_finished(
                                                execution.ticket, execution.request,
                                                authority_valid=self._authority_valid(execution),
                                            )
                        elif failure is None:
                            failure = F.INVALID
                        if failure is not None:
                            self.owner.provider_failed(execution.ticket, execution.request, failure)
                if self.owner.inspect(execution.ticket).semantic is None:
                    return
                execution.control.claim_terminal(
                    ChatWorkerTerminalKind.SUCCESS
                    if self.owner.inspect(execution.ticket).semantic.state is TurnState.SUCCEEDED
                    else ChatWorkerTerminalKind.ERROR,
                )
                worker.acknowledge_semantic_event(event)

    def _dispatch(self, execution: PersistenceChatExecution, performed: set[str]):
        if (execution.dispatch_attempted or execution.allocation_phase not in
                (AllocationPhase.NOT_STARTED, AllocationPhase.IN_PROGRESS, AllocationPhase.ALLOCATED, AllocationPhase.REGISTERED)
                or self._known_stop(execution)):
            return
        if execution.allocation_phase in (AllocationPhase.NOT_STARTED, AllocationPhase.IN_PROGRESS):
            return self._allocate(execution, performed) if "allocate" not in performed else None
        if execution.allocation_phase not in (AllocationPhase.ALLOCATED, AllocationPhase.REGISTERED):
            return
        return self._continue_allocated(execution, performed) if "dispatch" not in performed else None

    def _allocate(self, execution: PersistenceChatExecution, performed=()):
        snapshot = self.owner.snapshot_for_execution(execution.ticket, execution.request)
        if snapshot is None:
            return
        if execution._snapshot is None:
            execution._snapshot = snapshot
        elif execution.snapshot is not snapshot:
            raise ValueError("original snapshot was replaced")
        try:
            admitted = self._admit_allocation(execution, snapshot)
        except Exception:
            # A lost pure reservation return precedes the factory call. The
            # allocated-worker slot cannot yet contain an unobserved side effect.
            if execution.allocation_phase is AllocationPhase.IN_PROGRESS and execution.allocation.worker is None:
                execution.allocation_phase = AllocationPhase.NOT_STARTED
            raise
        if not admitted:
            if execution.control.is_stop_requested() or self._gate.closed:
                return self._stop_undispatched(execution, performed)
            return
        return self._reserve_action("allocate", execution)

    def _continue_allocated(self, execution: PersistenceChatExecution, performed=()):
        snapshot = execution.snapshot
        self._consume_events(execution)
        if self._known_stop(execution) or not self._live(execution):
            return self._stop_undispatched(execution, performed)
        # Factory callbacks may invalidate authority or claim a terminal. The
        # allocated worker remains owned through retirement without dispatch.
        if (self._known_stop(execution)
                or self.owner.snapshot_for_execution(execution.ticket, execution.request) is not snapshot
                or self._known_stop(execution)
                or not self.owner.commit_execution_admission(
                    execution.ticket, execution.request, snapshot,
                    lambda fresh: fresh() and self._live_leaf(execution) and not self._gate.closed)):
            return self._stop_undispatched(execution, performed)
        # Reservation is visible even if start raises after accepted dispatch.
        action = self._reserve_action("dispatch", execution)
        execution.dispatch_returned = False
        return action

    def _stop_undispatched(self, execution: PersistenceChatExecution, performed=()):
        execution.control.request_stop()
        if not self._known_stop(execution):
            execution.preparation_failure = P.PROVIDER_ENTRY_REJECTED
            self.owner.reject_preparation(execution.ticket, execution.preparation_failure)
        return self._cleanup_allocation(execution, performed)

    def _cleanup_allocation(self, execution: PersistenceChatExecution, performed=()):
        # A returned original delivery can prove worker.run was uncalled while
        # the runtime already assigned an invocation to this exact worker.
        # Keep its snapshot/resources through that duty's canonical recovery.
        if (execution.control.provider_entry_attempt.acceptance is ProviderEntryAcceptance.ACCEPTED
                and execution.invocation_phase in (InvocationPhase.ASSIGNED, InvocationPhase.STARTED)):
            return
        if (not execution.dispatch_attempted and execution.handle is not None
                and self.runner.owns_execution(execution.handle)):
            # Only reserve here: rejection can emit a synchronous completion
            # callback, including reentry and cross-thread stop/advance.
            if "reject_unstarted" not in performed:
                return self._reserve_action("reject_unstarted", execution, execution.handle)
            return
        if (execution.worker is None or execution.allocation_cleanup_completed or execution.cleaning_allocation
                or (execution.dispatch_attempted and
                    (execution.handle is None or not
                     (execution.handle.dispatch_rejected or execution.handle.worker_proven_unstarted)))):
            return
        action = self._reserve_action("cleanup", execution, execution.worker)
        execution.cleaning_allocation = True
        return action

    def _admit_allocation(self, execution: PersistenceChatExecution, snapshot: ChatContextSnapshot,
                          *, start_action: _ExecutionAction | None = None) -> bool:
        if self._known_stop(execution) or not self._live(execution):
            return False
        if execution.allocation.proven_unallocated:
            execution.allocation = ChatWorkerAllocation()
        with (execution.fence._lock, self.registry._lock, execution.control._state_lock,
              self._gate._state_lock, self.owner._lock):
            if (not self._live_leaf(execution) or self._gate.closed
                    or self.owner.snapshot_for_execution(execution.ticket, execution.request) is not snapshot):
                return False
            def reserve_allocation(fresh):
                with execution.request.admission._scoped_start_guard(execution.request.activation_id) as allowed:
                    if not allowed or not fresh() or not self._live_leaf(execution) or self._gate.closed:
                        return False
                    if start_action is not None and (
                            start_action.execution is not execution or start_action.kind != "allocate"
                            or execution.pending_action is not start_action or execution.snapshot is not snapshot
                            or start_action.invalidated[0] or start_action.call.started):
                        return False
                    if start_action is None:
                        execution.allocation_phase = AllocationPhase.IN_PROGRESS
                    else:
                        # ADR-0004: authoritative start, distinct from actual
                        # factory entry/return. No fallible publication follows
                        # fresh validation before this preallocated slot write.
                        start_action.allocation_start_commit[0] = 1
                    return True
            return self.owner.commit_execution_admission(
                execution.ticket, execution.request, snapshot, reserve_allocation)

    def _commit_allocation_start(self, action, snapshot):
        with self._lock:
            self._exact(action.execution)
            return self._admit_allocation(action.execution, snapshot, start_action=action)

    def _reserve(self, execution, handle):
        # Runner calls this without its lock. Publish/validate under adapter
        # coordination, then return before any external pool submission.
        with self._lock:
            self._exact(execution)
            self._reserve_locked(execution, handle)

    def _reserve_locked(self, execution, handle):
        if (handle.control is not execution.control or handle.identity.worker_identity != id(execution.worker)
                or handle.identity.interaction_id != execution.request.request_id):
            raise ValueError("runner reservation identity mismatch")
        if execution.handle is not None and execution.handle is not handle:
            raise ValueError("runner reservation replaced")
        execution.handle = handle
        if self._known_stop(execution) or not self._live(execution) or self._known_stop(execution):
            execution.control.request_stop()
            raise ChatWorkerDispatchRejected("exact execution became stale before dispatch")
        with (execution.fence._lock, self.registry._lock, execution.control._state_lock,
              self._gate._state_lock, self.owner._lock):
            if self.owner.snapshot_for_execution(execution.ticket, execution.request) is not execution.snapshot:
                raise ChatWorkerDispatchRejected("exact registration has no ready snapshot")
            def register(fresh):
                with execution.request.admission._scoped_start_guard(execution.request.activation_id) as allowed:
                    if not allowed or not fresh() or not self._live_leaf(execution) or self._gate.closed:
                        return False
                    if execution.allocation_phase is not AllocationPhase.REGISTERED:
                        execution.allocation_phase = AllocationPhase.REGISTERED
                    return True
            if not self.owner.commit_execution_admission(
                    execution.ticket, execution.request, execution.snapshot, register):
                raise ChatWorkerDispatchRejected("exact registration is no longer live")

    def advance(self) -> None:
        """Nonblocking progress, also after shutdown; no retry policy here."""
        self.runner.recover_executor_resources()
        if self._lock._is_owned():
            if not self._driving:
                self._advance_requested = True
            return
        reservation = bytearray(1)
        owned = False
        try:
            with self._lock:
                if self._driving:
                    return
                if (any(not e.retired for e in self._executions.values())
                        or self._drive_owner[0] is not None or self._advance_requested):
                    self._observation_generation += 1
                self._drive_owner[0] = reservation
                owned = True
            with self._lock:
                self.owner.advance()
                executions = tuple(self._executions.values())
            for execution in executions:
                performed: set[str] = set()
                try:
                    with self._lock:
                        if execution.retired:
                            continue
                        if execution.ticket is None:
                            execution.ticket = self._registered_ticket(execution)
                            if execution.ticket is None:
                                execution.ticket = self.owner.ticket_for_request(execution.request)
                            if execution.ticket is None:
                                continue
                            execution.preparation_phase = PreparationPhase.ACCEPTED
                    while True:
                        with self._lock:
                            action = self._advance_execution(execution, performed)
                        if action is None:
                            break
                        performed.add(action.kind)
                        if self._run_action(action) is False:
                            break  # deferred by an outer authority scope
                except Exception:
                    # Keep exact mailbox/claim/handle and redrive that same
                    # responsibility. Other records and core recovery run on.
                    continue
            with self._lock:
                self.owner.advance()
        finally:
            if owned:
                # The progress frame returned even if its owner-clear lock
                # acquisition/publication fails. A later drive may replace
                # this stale token, but a live frame still owns progress.
                reservation[0] = 1
                with self._lock:
                    if self._drive_owner[0] is reservation:
                        self._drive_owner[0] = None
                self.runner.recover_executor_resources()

    @staticmethod
    def _reserve_action(kind, execution, decision=None):
        action = _ExecutionAction(kind, execution, decision)
        if execution.pending_action is not None:
            raise ValueError("execution already has an external action")
        execution.pending_action = action
        return action

    def _run_action(self, action: _ExecutionAction) -> bool | None:
        if self._authority_scope_owned(action.execution):
            return False
        frame = bytearray(1)
        owned = False
        try:
            with self._lock:
                self._exact(action.execution)
                if (action.execution.pending_action is not action or action.frame_active
                        or action.call.started):
                    return
                # Owner publication and the guard's potentially failing exit
                # are both inside the guaranteed physical-return scope.
                action.frame_owner[0] = frame
                owned = True
            with self._lock:
                # Field publication is not call-start evidence. Canonical
                # frame ownership was reserved before any fallible assignment.
                if action.kind == "dispatch":
                    action.execution.dispatch_returned = False
                elif action.kind == "cleanup":
                    action.execution.cleaning_allocation = True
                elif action.kind == "terminal":
                    action.execution.notifying = True
                action.started = True
            self._execute_action(action)
        except Exception:
            if (not owned or not action.call.physically_returned
                    or action.kind not in ("allocate", "dispatch")):
                raise
            # These typed outcomes are handled by settlement below. Continue
            # the same drive to cleanup, preserving the existing failure path.
        finally:
            if owned:
                frame[0] = 1
                with self._lock:
                    # An old returned frame cannot publish over or release a
                    # replacement that reentered during cleanup acquisition.
                    if action.frame_owner[0] is frame:
                        if action.invalidated[0]:
                            self._settle_invalidated_allocation(action)
                        elif not action.call.started:
                            action.started = False
                            if action.kind == "dispatch":
                                action.execution.dispatch_attempted = False
                        elif action.call.physically_returned:
                            action.returned = True
                            if action.execution.pending_action is action:
                                self._settle_action(action)
                        action.frame_owner[0] = None

    def _settle_invalidated_allocation(self, action):
        """Settle a proven uncalled reservation; retain it on publication loss."""
        execution = action.execution
        self._stop_undispatched(execution)
        action.prepared_call = None
        execution.allocation_phase = AllocationPhase.NOT_STARTED
        execution.pending_action = None
        action.frame_owner[0] = None

    def _settle_action(self, action):
        """Publish an owned physical outcome; never call the external target."""
        execution = action.execution
        success = action.call.succeeded
        result, error = action.call.outcome
        if action.kind == "allocate":
            worker = result if success else execution.allocation.worker
            if worker is not None:
                execution.worker = worker
                if execution.allocation.worker is None:
                    execution.allocation.accept(worker)
                elif execution.allocation.worker is not worker:
                    raise ValueError("allocation slot replaced the exact worker")
                execution.allocation_phase = AllocationPhase.ALLOCATED
            elif execution.allocation.proven_unallocated:
                execution.allocation_phase = AllocationPhase.NOT_STARTED
            else:
                execution.allocation_phase = AllocationPhase.UNCERTAIN
            if not success and not execution.allocation.proven_unallocated:
                execution.preparation_failure = P.WORKER_ALLOCATION_FAILED
                self.owner.reject_preparation(execution.ticket, execution.preparation_failure)
            action.prepared_call = None  # returned calls no longer need duplicate input/snapshot references
        elif action.kind == "dispatch":
            handle = execution.runner_registration.registered_handle or action.reserved_handle[0]
            if handle is not None:
                if (handle.control is not execution.control or handle.identity.worker_identity != id(execution.worker)
                        or handle.identity.interaction_id != execution.request.request_id
                        or execution.handle is not None and execution.handle is not handle):
                    raise ValueError("dispatch receipt replaced the exact execution handle")
                execution.handle = handle
            if success:
                if result is not execution.handle:
                    raise ValueError("runner replaced the reserved exact execution")
            elif isinstance(error, ChatWorkerRegistrationPending):
                execution.dispatch_attempted = False
                if execution.handle is None:
                    execution.handle = error.handle
            elif (not isinstance(error, ChatWorkerDispatchRejected)
                  and execution.runner_registration._binding[0] is self.runner
                  and (execution.handle is None
                       or (not execution.handle._submission_call.started
                           and not execution.handle.rejection_confirmed))):
                # Registration return/publication loss is not dispatch rejection.
                # Uncertainty retains the observation duty; a proven absent map
                # permits redrive, and a registered candidate permits only resume.
                execution.dispatch_attempted = execution.runner_registration.acceptance_uncertain
            else:
                execution.control.request_stop()
                if isinstance(error, ChatWorkerDispatchRejected) and error.handle is not None:
                    handle = error.handle
                    if (handle.control is not execution.control or handle.identity.worker_identity != id(execution.worker)
                            or handle.identity.interaction_id != execution.request.request_id
                            or execution.handle is not None and execution.handle is not handle):
                        raise ValueError("rejection replaced the exact execution handle")
                    execution.handle = handle
                if isinstance(error, ChatWorkerDispatchRejected) and execution.handle is None:
                    execution.dispatch_attempted = False
                known_stop = self._known_stop(execution)
                if execution.control.provider_entry_attempt.acceptance is not ProviderEntryAcceptance.ACCEPTED:
                    execution.preparation_failure = P.WORKER_DISPATCH_FAILED
                    if not known_stop and not self.owner.provider_entered(execution.ticket):
                        self.owner.reject_preparation(execution.ticket, execution.preparation_failure)
                elif (not known_stop and self._recover_entry_evidence(execution)
                      and self.owner.inspect(execution.ticket).semantic is None):
                    self.owner.provider_failed(execution.ticket, execution.request, F.ERROR)
        elif action.kind == "cleanup" and success:
            execution.allocation_cleanup_completed = True
        elif action.kind == "terminal" and success:
            execution.notified = True
        elif action.kind == "continuation_cleanup":
            execution.invocation_continuation_pending = self.runner.owns_invocation_continuation(execution.handle)
        elif action.kind == "registration_recovery":
            handle = execution.runner_registration.registered_handle
            if handle is not None:
                if (handle.control is not execution.control or handle.identity.worker_identity != id(execution.worker)
                        or handle.identity.interaction_id != execution.request.request_id
                        or execution.handle is not None and execution.handle is not handle):
                    raise ValueError("registration recovery replaced the exact handle")
                execution.handle = handle
            if not execution.runner_registration.acceptance_uncertain:
                execution.dispatch_attempted = handle is not None and handle._submission_call.started
        self._publish_action_return(action)

    @staticmethod
    def _publish_action_return(action):
        execution = action.execution
        if action.kind == "dispatch":
            execution.dispatch_returned = True
        elif action.kind == "cleanup":
            execution.cleaning_allocation = False
        elif action.kind == "terminal":
            execution.notifying = False
        execution.pending_action = None
        action.frame_owner[0] = None

    def _execute_action(self, action: _ExecutionAction) -> None:
        execution = action.execution
        # _driving is a progress reservation, not a lock: cancel/shutdown and
        # callbacks remain available during synchronous dispatch or provider IO.
        if action.kind == "allocate":
            if action.prepared_call is None:
                snapshot = execution.snapshot
                # Bind the callable and all arguments before accepting start.
                # A committed-but-unentered action retains this exact call.
                invoke = self._factory
                args = (self.service, snapshot.current_user_text)
                options = dict(instructions=snapshot.instructions,
                               interaction_id=execution.request.request_id, control=execution.control,
                               context_snapshot=snapshot, snapshot_entry=lambda: self.enter(execution),
                               snapshot_invocation=lambda call: self._invoke(execution, call),
                               semantic_event_ready=lambda: self._semantic_event_ready(execution),
                               allocation=execution.allocation)
                if self._result_recipient is not None:
                    options["retain_stream_preview"] = True
                action.prepared_call = (invoke, args, options, snapshot)
            invoke, args, options, snapshot = action.prepared_call
            if not action.allocation_start_commit[0]:
                self._commit_allocation_start(action, snapshot)
                if not action.allocation_start_commit[0]:
                    action.invalidated[0] = 1
                    return
            # The exact action owns an accepted invocation duty after commit;
            # later revoke cannot erase it. All authority locks are released.
            call_external(action.call, invoke, *args, **options)
        elif action.kind == "dispatch":
            def reserved(handle):
                # First retain the exact reservation without allocation or
                # fallible adapter publication. Typed rejection construction
                # and callback/helper return loss cannot hide this owner.
                action.reserved_handle[0] = handle
                self._reserve(execution, handle)
            if execution.handle is None:
                invoke, target = self.runner.start, execution.worker
                execution.runner_registration.bind(self.runner, execution.worker)
                options = {"on_reserved": reserved, "retain_registration": True,
                           "registration": execution.runner_registration}
            else:
                invoke, target = self.runner.resume, execution.handle
                options = {"on_reserved": reserved}
            execution.dispatch_attempted = True
            call_external(action.call, invoke, target, **options)
        elif action.kind == "registration_recovery":
            call_external(action.call, self.runner.recover_registration, execution.runner_registration)
        elif action.kind == "continuation":
            call_external(action.call, self.runner.continue_invocation, execution.worker, execution.handle,
                          can_run=lambda: not self._authority_scope_owned(execution))
        elif action.kind == "continuation_cleanup":
            call_external(action.call, self.runner.recover_invocation_continuation, execution.handle)
        elif action.kind == "runner_cleanup":
            call_external(action.call, self.runner.recover_execution_return, execution.handle)
        elif action.kind == "reject_unstarted":
            if execution.handle is not action.decision:
                raise ValueError("unstarted rejection replaced the exact handle")
            call_external(action.call, self.runner.reject_unstarted, action.decision)
        elif action.kind == "cleanup":
            if execution.worker is not action.decision:
                raise ValueError("cleanup replaced the exact worker")
            execution.control.request_stop()
            call_external(action.call, action.decision.dispose_unstarted)
        elif action.kind == "terminal":
            call_external(action.call, self._on_terminal or (lambda *a: None), execution, action.decision)

    def _advance_execution(self, execution: PersistenceChatExecution, performed: set[str]):
        if execution.pending_action is not None:
            action = execution.pending_action
            if action.frame_active:
                return None  # the exact wrapper is still executing, even after call return
            if action.invalidated[0]:
                self._settle_invalidated_allocation(action)
            elif action.call.physically_returned:
                action.returned = True
                self._settle_action(action)
            elif not action.call.started:
                action.started = False
                if action.kind == "dispatch":
                    execution.dispatch_attempted = False
                return action
            else:
                return None  # exact call/frame is still active or uncertain
        if execution.runner_registration.acceptance_uncertain:
            if "registration_recovery" not in performed:
                return self._reserve_action("registration_recovery", execution)
            return None
        self._recover_invocation_return(execution)
        attempt = execution.control.provider_entry_attempt
        if attempt.acceptance is ProviderEntryAcceptance.ACCEPTED and attempt.responsibility is execution:
            self._recover_entry_assignment(execution)
        evidence_ready = self._recover_entry_evidence(execution)
        if (execution.allocation.worker is not None and execution.allocation_phase in
                (AllocationPhase.NOT_STARTED, AllocationPhase.IN_PROGRESS, AllocationPhase.UNCERTAIN)):
            if execution.worker is not None and execution.worker is not execution.allocation.worker:
                raise ValueError("allocation slot replaced the exact worker")
            execution.worker = execution.allocation.worker
            execution.allocation_phase = AllocationPhase.ALLOCATED
        if (not execution.dispatch_attempted and execution.worker is not None
                and (execution.control.is_stop_requested() or self._gate.closed or not self._live(execution))):
            action = self._stop_undispatched(execution, performed) if "cleanup" not in performed else None
            if action is not None:
                return action
        if execution.preparation_failure is not None or self.owner.inspect(execution.ticket).semantic is not None:
            action = self._cleanup_allocation(execution, performed) if "cleanup" not in performed else None
            if action is not None:
                return action
        if (execution.handle is not None
                and (execution.invocation_continuation_pending or execution.handle.invocation_continuation_pending
                     or self.runner.owns_invocation_continuation(execution.handle))
                and "continuation_cleanup" not in performed):
            return self._reserve_action("continuation_cleanup", execution)
        if (execution.handle is not None and self.runner.owns_execution(execution.handle)
                and "runner_cleanup" not in performed):
            return self._reserve_action("runner_cleanup", execution)
        self._known_stop(execution)
        if (execution.preparation_failure is not None and evidence_ready
                and attempt.acceptance is not ProviderEntryAcceptance.ACCEPTED
                and not self.owner.provider_entered(execution.ticket)):
            self.owner.reject_preparation(execution.ticket, execution.preparation_failure)
        self._consume_events(execution)
        if (execution.invocation_phase is InvocationPhase.ASSIGNED and not execution.entry_coordinating
                and execution.runner_returned and execution.worker.snapshot_invocation_pending()
                and self.runner.invocation_continuation_needs_submission(execution.handle)
                and "continuation" not in performed):
            execution.invocation_continuation_pending = True
            return self._reserve_action("continuation", execution)
        if (execution.dispatch_attempted and execution.runner_returned
                and evidence_ready
                and self.owner.inspect(execution.ticket).semantic is None
                and not execution.worker.pending_semantic_events()):
            # Physical return can expose a worker with no semantic/finished
            # event. Known stop/shutdown was evaluated before this fallback.
            self.owner.worker_finished(execution.ticket, execution.request,
                                       authority_valid=self._authority_valid(execution))
        action = self._dispatch(execution, performed)
        if action is not None:
            return action
        decision = self.owner.inspect(execution.ticket).semantic
        if (decision is not None and not execution.notified and not execution.notifying
                and "terminal" not in performed):
            action = self._reserve_action("terminal", execution, decision)
            execution.notifying = True
            return action
        if (self.owner.inspect(execution.ticket).retired and execution.physical_returned
                and (attempt.acceptance is not ProviderEntryAcceptance.ACCEPTED
                     or self.owner.provider_entered(execution.ticket))
                and execution.notified
                and execution.presentation_completed
                and (execution.worker is None or not execution.worker.pending_semantic_events())):
            execution._registry_release_pending = True  # before fallible lock/release/publication
            with self.registry._lock:
                self.registry.release(execution.request)
                if self.registry._is_authoritative_locked(execution.request):
                    return
            execution.retired = True
            execution._registry_release_pending = False
            execution._snapshot = None
            execution.submission = None
            if execution.worker is not None:
                execution.worker.context_snapshot = None
                execution.worker.user_text = ""
                execution.worker.instructions = None
                execution.worker.release_stream_preview()

    def next_retry_at(self) -> float | None:
        return self.owner.next_retry_at()

    def pending_worker_count(self) -> int:
        with self._lock:
            return sum(not execution.physical_returned for execution in self._executions.values())

    def observe_shutdown(self) -> ChatExecutionShutdownObservation:
        # Bypass coordination's after-unlock progress hook: observation must
        # never drive actions, acknowledge a mailbox or call external code.
        with self._observation_lock:
            active = tuple(e for e in self._executions.values() if not e.retired)
            executors = self.runner.observe_executor_shutdown()
            # A returned worker/retired registry entry does not prove that its
            # provider's owned HTTP resources were physically reclaimed.
            clients, client_generation = (self.service.observe_client_cleanup()
                if isinstance(self.service, OpenAIChatService) else (0, 0))
            return ChatExecutionShutdownObservation(
                self._shutdown and self._gate.closed,
                sum(e.ticket is None or e.preparation_phase in
                    (PreparationPhase.IN_PROGRESS, PreparationPhase.UNCERTAIN) for e in active),
                sum(e.handle is not None and not e.handle.is_return_settled() for e in active),
                sum(e.pending_action is not None or e.runner_registration.frame_active
                    or e.runner_registration.acceptance_uncertain for e in active)
                + int(self._drive_owner[0] is not None or self._advance_requested),
                sum(e.invocation_phase in (InvocationPhase.ASSIGNED, InvocationPhase.STARTED)
                    or e.invocation_continuation_pending
                    or e.control.provider_entry_attempt.acceptance is ProviderEntryAcceptance.UNCERTAIN
                    or (e.control.provider_entry_attempt.acceptance is ProviderEntryAcceptance.ACCEPTED
                        and not e.entry_evidence_confirmed)
                    or (e.handle is not None and e.handle.invocation_continuation_pending) for e in active),
                sum(len(e.worker.pending_semantic_events()) if e.worker is not None else 0 for e in active),
                sum(not e.notified or e.notifying for e in active),
                sum(not e.physical_returned for e in active) + clients,
                len(active),
                self._observation_generation + client_generation,
                sum(o.pending_deliveries for o in executors),
                sum(o.pending_handoffs for o in executors),
                sum(o.pending_cleanup for o in executors),
                sum(o.conflicts for o in executors),
                sum(o.generation for o in executors),
                sum(e._registry_release_pending for e in active),
                sum(not e.presentation_completed for e in active),
            )
