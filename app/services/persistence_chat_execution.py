"""独立した保存対応 Chat execution。default composition からは使用しない。

呼出し側は accepted request/input、READY store、LIVE Conversation と解決済み
predecessor dependency を渡す。advance() は event loop から繰り返し呼ぶ。
retry deadline は core の値をそのまま公開し、write retry/照合は core が所有する。
この adapter は store close、Session/TTS、AppClose を所有しない。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import RLock
from typing import Callable

from app.models.chat_context import ChatContextSnapshot
from app.models.chat_execution import ChatExecutionEventKind as E, ResponseCompleteness as C
from app.models.chat_submission import ChatSubmission
from app.models.conversation import Conversation, ConversationState, TurnState
from app.models.persistence import PreparationFailure as P, ProviderFailure as F, StopCause, TurnTicket
from app.services.activation_owned_chat import ActivationOwnedChatRequest, ActivationOwnedChatRequestRegistry
from app.services.openai_chat_service import OpenAIChatResult, OpenAIChatService
from app.services.turn_persistence import PersistenceAdmissionClosed, TurnPersistenceOwner
from app.workers.chat_worker import ChatProviderEntryGate, ChatWorker, ChatWorkerControl, ChatWorkerTerminalKind
from app.workers.chat_worker_runner import ChatWorkerDispatchRejected, ChatWorkerExecutionHandle, ChatWorkerRunner


class ChatExecutionFence:
    """呼出し側が Conversation/selection/delete binding を一方向に失効させる。"""

    def __init__(self) -> None:
        self._lock = RLock()
        self._revoked = False

    def revoke(self) -> None:
        with self._lock:
            self._revoked = True


@dataclass(eq=False)
class PersistenceChatExecution:
    request: ActivationOwnedChatRequest
    submission: ChatSubmission | None
    conversation: Conversation
    fence: ChatExecutionFence
    control: ChatWorkerControl
    ticket: TurnTicket | None = None
    worker: ChatWorker | None = None
    handle: ChatWorkerExecutionHandle | None = None
    stop_cause: StopCause | None = None
    preparation_failure: P | None = None
    dispatch_attempted: bool = False
    dispatch_returned: bool = False
    retired: bool = False
    notified: bool = False
    notifying: bool = False
    _snapshot: ChatContextSnapshot | None = field(default=None, repr=False)

    @property
    def snapshot(self) -> ChatContextSnapshot | None:
        return self._snapshot

    @property
    def physical_returned(self) -> bool:
        if not self.dispatch_attempted:
            return True
        return self.dispatch_returned and self.handle is not None and self.handle.is_completed()


class PersistenceChatExecutionAdapter:
    """Execution/event ownership only; persistence responsibility stays in core.

    Lock order: adapter → fence → registry → control/global gate → core →
    storage → exact admission. Callback-capable checks precede the pure entry
    leaf; no provider or external UI callback executes inside that leaf.
    Injected runners must publish an exact handle through on_reserved before
    dispatch and maintain that handle until physical return, including errors.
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
        self._lock = RLock()
        self._executions: dict[ActivationOwnedChatRequest, PersistenceChatExecution] = {}
        self._shutdown = False
        self._driving = False

    def prepare(
        self, request: ActivationOwnedChatRequest, submission: ChatSubmission,
        conversation: Conversation, *, predecessor_resolved: bool,
        fence: ChatExecutionFence, accepted_at_us: int | None = None,
    ) -> PersistenceChatExecution:
        with self._lock:
            if self._shutdown:
                raise PersistenceAdmissionClosed("adapter shutdown is latched")
            if predecessor_resolved is not True:
                raise ValueError("predecessor persistence dependency must already be resolved")
            if (type(request) is not ActivationOwnedChatRequest or type(submission) is not ChatSubmission
                    or type(conversation) is not Conversation or type(fence) is not ChatExecutionFence
                    or conversation.state is not ConversationState.LIVE
                    or conversation.character_id != request.character_id):
                raise ValueError("accepted request/input/LIVE binding is required")
            if request in self._executions:
                raise ValueError("request already has an execution owner")
            with fence._lock:
                if fence._revoked or not self.registry.is_authoritative(request) or self._shutdown:
                    raise PersistenceAdmissionClosed("exact request/binding is no longer live")
            execution = PersistenceChatExecution(
                request, submission, conversation, fence,
                ChatWorkerControl(self._gate, request.admission, request.activation_id, request.request_id),
            )
            # Register execution ownership before initial submission can re-enter.
            self._executions[request] = execution
            try:
                execution.ticket = self.owner.prepare(
                    conversation_id=conversation.conversation_id, character_id=request.character_id,
                    user_text=submission.user_text, instructions=request.instructions, request_owner=request,
                    accepted_at_us=accepted_at_us,
                )
            except Exception:
                # An API exception is not proof of non-registration. Recover
                # only the exact existing ticket; never prepare a second one.
                execution.preparation_failure = P.PREPARATION_FAILED
                try:
                    execution.ticket = self.owner.ticket_for_request(request)
                except Exception:
                    pass
                execution.control.request_stop()
                raise
            self._known_stop(execution)
            return execution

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

    def _known_stop(self, execution: PersistenceChatExecution) -> bool:
        ticket = execution.ticket
        if ticket is None:
            return self._shutdown or execution.stop_cause is not None
        if self.owner.inspect(ticket).semantic is not None:
            return True
        if self._shutdown:
            self.owner.shutdown()
            return True
        cause = execution.stop_cause
        if cause is None and execution.preparation_failure is not None:
            return False  # preserve the known typed failure during claim redrive
        if cause is None and execution.control.is_stop_requested():
            cause = StopCause.USER_CANCELLED
        if cause is None and not self._live(execution):
            cause = StopCause.ACTIVATION_REVOKED
        if cause is not None:
            execution.stop_cause = cause
            execution.control.request_stop()
            self.owner.cancel(ticket, cause)
            return True
        return False

    def enter(self, execution: PersistenceChatExecution) -> bool:
        with self._lock, execution.fence._lock, self.registry._lock:
            self._exact(execution)
            if not self._worker_bound(execution):
                return False
            if self._known_stop(execution):
                return False

            def evidence_commit(runtime_commit):
                return self.owner.commit_provider_entry(
                    execution.ticket, execution.request, execution.snapshot,
                    lambda: self._worker_bound(execution) and self._live_leaf(execution) and runtime_commit(),
                )

            entered = execution.control.begin_provider_entry(
                lambda: self._live(execution) and bool(getattr(self.service, "accepts_new_requests", True)),
                entry_commit=evidence_commit,
            )
            if not entered and not self.owner.provider_entered(execution.ticket):
                if not self._known_stop(execution):
                    execution.preparation_failure = P.PROVIDER_ENTRY_REJECTED
                    self.owner.reject_preparation(execution.ticket, execution.preparation_failure)
            return entered

    @staticmethod
    def _worker_bound(execution: PersistenceChatExecution) -> bool:
        worker, handle = execution.worker, execution.handle
        return (execution.dispatch_attempted and worker is not None and handle is not None
                and worker.control is execution.control and handle.control is execution.control
                and handle.identity.worker_identity == id(worker)
                and handle.identity.interaction_id == execution.request.request_id
                and not handle.is_completed())

    def cancel(self, execution: PersistenceChatExecution, cause: StopCause = StopCause.USER_CANCELLED) -> None:
        if type(cause) is not StopCause:
            raise TypeError("stop cause must be typed")
        with self._lock:
            self._exact(execution)
            if execution.stop_cause is None:
                execution.stop_cause = cause
            execution.control.request_stop()
            if execution.ticket is not None:
                self.owner.cancel(execution.ticket, cause)

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            self._gate.close()
            for execution in self._executions.values():
                execution.control.request_stop()
            self.owner.shutdown()

    def _consume_events(self, execution: PersistenceChatExecution) -> None:
        with self._lock, execution.fence._lock, self.registry._lock:
            worker = execution.worker
            if worker is None:
                return
            for event in worker.pending_semantic_events():
                if not self._known_stop(execution):
                    entered = self.owner.provider_entered(execution.ticket)
                    if event.kind is E.CANCELLED:
                        if entered:
                            self.cancel(execution)
                        else:
                            self.owner.reject_preparation(execution.ticket, execution.preparation_failure or P.PROVIDER_ENTRY_REJECTED)
                    elif event.kind is E.FINISHED:
                        self.owner.worker_finished(execution.ticket, execution.request, authority_valid=self._live(execution))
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
                                            return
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

    def _dispatch(self, execution: PersistenceChatExecution) -> None:
        if execution.dispatch_attempted or execution.worker is not None or self._known_stop(execution):
            return
        snapshot = self.owner.snapshot_for_execution(execution.ticket, execution.request)
        if snapshot is None:
            return
        if execution._snapshot is None:
            execution._snapshot = snapshot
        elif execution.snapshot is not snapshot:
            raise ValueError("original snapshot was replaced")
        try:
            execution.worker = self._factory(
                self.service, snapshot.current_user_text, instructions=snapshot.instructions,
                interaction_id=execution.request.request_id, control=execution.control,
                context_snapshot=snapshot, snapshot_entry=lambda: self.enter(execution),
                semantic_event_ready=lambda: self._consume_events(execution),
            )
        except Exception:
            execution.preparation_failure = P.WORKER_ALLOCATION_FAILED
            self.owner.reject_preparation(execution.ticket, execution.preparation_failure)
            return
        if self._known_stop(execution):
            return
        # Reservation is visible even if start raises after accepted dispatch.
        execution.dispatch_attempted = True
        try:
            handle = self.runner.start(execution.worker, on_reserved=lambda h: self._reserve(execution, h))
            if handle is not execution.handle:
                raise ValueError("runner replaced the reserved exact execution")
        except Exception as exc:
            execution.control.request_stop()
            if isinstance(exc, ChatWorkerDispatchRejected) and execution.handle is None:
                execution.dispatch_attempted = False
            execution.preparation_failure = P.WORKER_DISPATCH_FAILED
            if not self.owner.provider_entered(execution.ticket):
                self.owner.reject_preparation(execution.ticket, execution.preparation_failure)
            elif self.owner.inspect(execution.ticket).semantic is None:
                self.owner.provider_failed(execution.ticket, execution.request, F.ERROR)
        finally:
            execution.dispatch_returned = True

    @staticmethod
    def _reserve(execution, handle):
        if handle.control is not execution.control or handle.identity.worker_identity != id(execution.worker):
            raise ValueError("runner reservation identity mismatch")
        if execution.handle is not None and execution.handle is not handle:
            raise ValueError("runner reservation replaced")
        execution.handle = handle

    def advance(self) -> None:
        """Nonblocking progress, also after shutdown; no retry policy here."""
        with self._lock:
            if self._driving:
                return
            self._driving = True
            try:
                self.owner.advance()
                for execution in tuple(self._executions.values()):
                    if execution.retired:
                        continue
                    try:
                        if execution.ticket is None:
                            execution.ticket = self.owner.ticket_for_request(execution.request)
                            if execution.ticket is None:
                                continue
                        self._advance_execution(execution)
                    except Exception:
                        # Keep exact mailbox/claim/handle and redrive that same
                        # responsibility. Other records and core recovery run on.
                        continue
                self.owner.advance()
            finally:
                self._driving = False

    def _advance_execution(self, execution: PersistenceChatExecution) -> None:
        self._known_stop(execution)
        if execution.preparation_failure is not None and not self.owner.provider_entered(execution.ticket):
            self.owner.reject_preparation(execution.ticket, execution.preparation_failure)
        self._consume_events(execution)
        if (execution.dispatch_attempted and execution.physical_returned
                and self.owner.inspect(execution.ticket).semantic is None
                and not execution.worker.pending_semantic_events()):
            # Physical return can expose a worker with no semantic/finished
            # event. Known stop/shutdown was evaluated before this fallback.
            self.owner.worker_finished(execution.ticket, execution.request, authority_valid=self._live(execution))
        self._dispatch(execution)
        decision = self.owner.inspect(execution.ticket).semantic
        if decision is not None and not execution.notified and not execution.notifying:
            execution.notifying = True
            try:
                if self._on_terminal is not None:
                    self._on_terminal(execution, decision)
                execution.notified = True
            except Exception:
                pass
            finally:
                execution.notifying = False
        if (self.owner.inspect(execution.ticket).retired and execution.physical_returned
                and execution.notified
                and (execution.worker is None or not execution.worker.pending_semantic_events())):
            with self.registry._lock:
                self.registry.release(execution.request)
                if self.registry._is_authoritative_locked(execution.request):
                    return
            execution.retired = True
            execution._snapshot = None
            execution.submission = None
            if execution.worker is not None:
                execution.worker.context_snapshot = None
                execution.worker.user_text = ""
                execution.worker.instructions = None

    def next_retry_at(self) -> float | None:
        return self.owner.next_retry_at()

    def pending_worker_count(self) -> int:
        with self._lock:
            return sum(not execution.physical_returned for execution in self._executions.values())
