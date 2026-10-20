"""Background worker for chat reply generation."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from threading import Event, RLock
from time import perf_counter
from typing import Callable
from uuid import uuid4

from PySide6.QtCore import QObject, QRunnable, Signal, Slot

from app.models.character_activation import ActivationId, ExactActivationAdmission
from app.models.chat_timing import ChatTimingMetrics, log_chat_timing
from app.models.chat_context import ChatContextSnapshot
from app.models.chat_execution import ChatExecutionEvent, ChatExecutionEventKind, ResponseCompleteness
from app.models.model_capacity import CAPACITY, CapacityRejected
from app.models.persistence import ProviderFailure
from app.services.openai_chat_service import (
    OpenAIChatService,
    OpenAIChatServiceCancelled,
    OpenAIChatServiceError,
)


class ChatWorkerTerminalKind(str, Enum):
    """Mutually exclusive terminal classifications for a chat worker."""

    SUCCESS = "success"
    ERROR = "error"
    CANCELLED = "cancelled"


class ProviderEntryAcceptance(str, Enum):
    UNACCEPTED = "proven_unaccepted"
    UNCERTAIN = "uncertain"
    ACCEPTED = "accepted"


@dataclass(eq=False, slots=True)
class ChatProviderEntryAttempt:
    """Preallocated exact commit facts; call return is never acceptance proof."""

    control: object
    activation_id: ActivationId | None
    operation_id: str | None
    responsibility: object | None = field(default=None, repr=False)
    acceptance: ProviderEntryAcceptance = ProviderEntryAcceptance.UNACCEPTED
    invocation_started: bool = False


class ChatProviderEntryGate:
    """One-way shared boundary ordering provider entry against shutdown."""

    def __init__(self) -> None:
        self._state_lock = RLock()
        self._closed = False

    def close(self) -> bool:
        """Permanently prevent new provider-entry commitments."""

        with self._state_lock:
            if self._closed:
                return False
            self._closed = True
            return True

    def commit(
        self,
        authorization: Callable[[], bool],
        commitment: Callable[[], None],
    ) -> bool:
        """Atomically authorize and commit one entry while the gate is open."""

        with self._state_lock:
            if self._closed:
                return False
            try:
                authorized = bool(authorization())
            except Exception:
                return False
            if not authorized or self._closed:
                return False
            commitment()
            return True

    @property
    def closed(self) -> bool:
        with self._state_lock:
            return self._closed


class ChatWorkerControl:
    """Thread-safe control state that can outlive the QRunnable wrapper."""

    def __init__(
        self,
        provider_entry_gate: ChatProviderEntryGate | None = None,
        provider_entry_admission: ExactActivationAdmission | None = None,
        activation_id: ActivationId | None = None,
        provider_operation_id: str | None = None,
    ) -> None:
        self._stop_requested = Event()
        self._state_lock = RLock()
        self._provider_entry_gate = provider_entry_gate or ChatProviderEntryGate()
        if (provider_entry_admission is None) != (activation_id is None):
            raise ValueError("exact provider admission requires an ActivationId")
        self._provider_entry_admission = provider_entry_admission
        self._activation_id = activation_id
        self._provider_operation_id = provider_operation_id
        self._run_started = False
        self._provider_entry_committed = False
        self._provider_entry_in_progress = False
        self._terminal_kind: ChatWorkerTerminalKind | None = None
        self.provider_entry_attempt = ChatProviderEntryAttempt(self, activation_id, provider_operation_id)

    def request_stop(self) -> bool:
        """Request monotonic cooperative stop and claim cancellation if possible."""
        with self._state_lock:
            self._stop_requested.set()
            if self._terminal_kind is None:
                self._terminal_kind = ChatWorkerTerminalKind.CANCELLED
            return self._terminal_kind is ChatWorkerTerminalKind.CANCELLED

    def is_stop_requested(self) -> bool:
        return self._stop_requested.is_set()

    def begin_run(self) -> bool:
        with self._state_lock:
            if self._run_started:
                return False
            self._run_started = True
            return True

    @property
    def run_started(self) -> bool:
        with self._state_lock:
            return self._run_started

    def claim_terminal(
        self, terminal_kind: ChatWorkerTerminalKind
    ) -> ChatWorkerTerminalKind:
        """Return the first terminal state claimed by stop, success, or error."""
        with self._state_lock:
            if self._terminal_kind is None:
                self._terminal_kind = terminal_kind
            return self._terminal_kind

    def begin_provider_entry(
        self, authorization: Callable[[], bool], *,
        entry_commit: Callable[[Callable[[], bool]], bool] | None = None,
    ) -> bool:
        """Linearize provider entry against cancellation and gate closure."""

        with self._state_lock:
            if (
                self._provider_entry_committed
                or self.provider_entry_attempt.acceptance is not ProviderEntryAcceptance.UNACCEPTED
                or self._provider_entry_in_progress
                or self._terminal_kind is not None
                or self._stop_requested.is_set()
            ):
                return False
            committed_by_this_call = False

            def commit_this_call() -> None:
                nonlocal committed_by_this_call
                committed_by_this_call = (
                    self._commit_provider_entry() if entry_commit is None
                    else entry_commit(self._commit_provider_entry)
                )

            def authorize_exact_start() -> bool:
                try:
                    if not bool(authorization()):
                        return False
                except Exception:
                    return False
                admission = self._provider_entry_admission
                activation_id = self._activation_id
                if admission is None or activation_id is None:
                    # Explicit compatibility adapter for non-activation workers.
                    return True
                return admission.try_commit_start(
                    activation_id,
                    self._provider_operation_id or "chat-provider-entry",
                )

            # RLock permits same-thread callbacks; reserve before authorization
            # so a nested control call cannot steal this call's runtime commit.
            self._provider_entry_in_progress = True
            try:
                if not self._provider_entry_gate.commit(
                    authorize_exact_start,
                    commit_this_call,
                ):
                    return False
                return committed_by_this_call
            finally:
                self._provider_entry_in_progress = False

    def _commit_provider_entry(self, *, final_acceptance: Callable[[], bool] | None = None,
                               on_accepted: Callable[[], None] | None = None) -> bool:
        # The authorization callback may re-enter request_stop() through the
        # same-thread RLock. Re-read every request-local monotonic blocker at
        # the actual commit point instead of trusting the pre-callback check.
        def current():
            return (not self._provider_entry_committed
                    and self.provider_entry_attempt.acceptance is ProviderEntryAcceptance.UNACCEPTED
                    and self._terminal_kind is None and not self._stop_requested.is_set()
                    and not self._provider_entry_gate._closed)

        def accept():
            # The guard's acquisition can reenter any of the composing owners.
            if (not current()
                    or (self._provider_entry_admission is not None
                        and (self._provider_entry_admission._state != "open"
                             or self._provider_entry_admission.activation_id != self._activation_id))
                    or (final_acceptance is not None and not final_acceptance()) or not current()):
                return False
            attempt = self.provider_entry_attempt
            attempt.acceptance = ProviderEntryAcceptance.UNCERTAIN
            self._provider_entry_committed = True
            attempt.acceptance = ProviderEntryAcceptance.ACCEPTED
            if on_accepted is not None:
                on_accepted()  # pure prebound field publication, before guard exit
            return True

        if not current():
            return False
        admission = self._provider_entry_admission
        if admission is not None:
            # Composition may run callbacks after the original authorization.
            # Keep the exact activation closed/open fact protected at the leaf.
            with admission._scoped_start_guard(self._activation_id) as allowed:
                if not allowed:
                    return False
                return accept()
        return accept()

    def deliver_if_active(self, callback: Callable[[], None]) -> bool:
        """Linearize a callback against stop acceptance and terminal claims."""
        with self._state_lock:
            if self._terminal_kind is not None or self._stop_requested.is_set():
                return False
            callback()
            return (
                self._terminal_kind is None and not self._stop_requested.is_set()
            )

    @property
    def terminal_kind(self) -> ChatWorkerTerminalKind | None:
        with self._state_lock:
            return self._terminal_kind

    @property
    def provider_entry_committed(self) -> bool:
        with self._state_lock:
            return self._provider_entry_committed

    @property
    def provider_entry_in_progress(self) -> bool:
        """Coordination progress only; never an entry permit."""
        with self._state_lock:
            return self._provider_entry_in_progress


class ChatWorkerSignals(QObject):
    """Signals emitted by ChatWorker."""

    raw_delta_ready = Signal(str, str)
    partial_reply_ready = Signal(str, str)
    reply_ready = Signal(str, str, object)
    error_occurred = Signal(str, str, object)
    cancelled = Signal(str, object)
    finished = Signal(str)


class ChatWorkerAllocation:
    """Preexisting owner slot; factories publish side effects before callbacks.

    A generic factory exception proves nothing. An injected factory can prove
    pre-allocation rejection explicitly, or retain the exact worker here even
    when its receipt/callback/return is lost. No dispatch is allowed in a factory.
    """

    def __init__(self) -> None:
        self.worker: ChatWorker | None = None
        self.proven_unallocated = False

    def accept(self, worker: ChatWorker) -> None:
        if self.proven_unallocated or (self.worker is not None and self.worker is not worker):
            raise ValueError("allocation owner already settled or bound")
        self.worker = worker

    def reject_unallocated(self) -> None:
        if self.worker is not None:
            raise ValueError("an allocated worker cannot be rejected as unallocated")
        self.proven_unallocated = True


class ChatWorker(QRunnable):
    """Run chat reply generation outside the UI thread."""

    def __init__(
        self,
        service: OpenAIChatService,
        user_text: str,
        instructions: str | None = None,
        timer: Callable[[], float] = perf_counter,
        interaction_id: str | None = None,
        control: ChatWorkerControl | None = None,
        provider_entry_gate: ChatProviderEntryGate | None = None,
        provider_entry_admission: ExactActivationAdmission | None = None,
        activation_id: ActivationId | None = None,
        provider_start_authorized: Callable[[], bool] | None = None,
        context_snapshot: ChatContextSnapshot | None = None,
        snapshot_entry: Callable[[], bool] | None = None,
        snapshot_invocation: Callable[[Callable[[], object]], object] | None = None,
        semantic_event_ready: Callable[[], None] | None = None,
        allocation: ChatWorkerAllocation | None = None,
        retain_stream_preview: bool = False,
        model_capacity=CAPACITY,
    ) -> None:
        super().__init__()
        if allocation is not None:
            allocation.accept(self)
        self.service = service
        self.user_text = user_text
        self.instructions = instructions
        self.interaction_id = interaction_id or uuid4().hex
        self._timer = timer
        if control is not None and provider_entry_gate is not None:
            raise ValueError(
                "provider_entry_gate must be supplied through ChatWorkerControl"
            )
        self.control = control or ChatWorkerControl(
            provider_entry_gate,
            provider_entry_admission=provider_entry_admission,
            activation_id=activation_id,
            provider_operation_id=self.interaction_id,
        )
        self._provider_start_authorized = provider_start_authorized or (lambda: True)
        self.signals = ChatWorkerSignals()
        if context_snapshot is not None and (snapshot_entry is None or semantic_event_ready is None):
            raise ValueError("bound execution requires entry and semantic owners")
        self.context_snapshot = context_snapshot
        self._snapshot_entry = snapshot_entry
        self._semantic_event_ready = semantic_event_ready
        self._event_lock = RLock()
        self._semantic_events: list[ChatExecutionEvent] = []
        self._retain_stream_preview = retain_stream_preview
        self._stream_preview = (0, "")
        self._snapshot_invocation = snapshot_invocation
        self.model_capacity = model_capacity
        self.capacity_rejection = None

    def dispose_unstarted(self) -> None:
        """Settle an exact, never-run allocation; injected resources override this.

        Cleanup must tolerate redelivery after callback return loss. Runner
        rejection alone settles its handle, not these worker-owned references.
        """
        if hasattr(self, "control") and self.control.run_started:
            raise RuntimeError("cannot dispose a worker whose run was invoked")
        if hasattr(self, "control"):
            self.control.request_stop()
        self.context_snapshot = None
        self.user_text = ""
        self.instructions = None

    def pending_semantic_events(self) -> tuple[ChatExecutionEvent, ...]:
        if not hasattr(self, "_event_lock"):
            return ()  # allocation captured before constructor publication
        with self._event_lock:
            return tuple(self._semantic_events)

    def acknowledge_semantic_event(self, event: ChatExecutionEvent) -> None:
        with self._event_lock:
            if self._semantic_events and self._semantic_events[0] is event:
                self._semantic_events.pop(0)

    def stream_preview(self) -> tuple[int, str]:
        """Latest provisional prefix; never evidence of an accepted final."""
        with self._event_lock:
            return self._stream_preview

    def release_stream_preview(self) -> None:
        if hasattr(self, "_event_lock"):
            with self._event_lock:
                self._stream_preview = (0, "")

    def _publish_semantic_event(self, event: ChatExecutionEvent) -> None:
        with self._event_lock:
            self._semantic_events.append(event)
        try:
            self._semantic_event_ready()
        except Exception:
            # The mailbox owns the exact event until the adapter accepts it.
            # A callback failure must not become a different semantic failure.
            pass

    def _run_snapshot(self) -> None:
        try:
            def invoke():
                return self.service.stream_snapshot_with_metrics(
                    self.context_snapshot,
                    is_cancelled=self.is_stop_requested,
                    on_delta=self._snapshot_delta,
                )

            if self._snapshot_invocation is not None:
                result = self._snapshot_invocation(invoke)
            else:
                self._raise_if_stopped()
                if not self._snapshot_entry():
                    raise OpenAIChatServiceCancelled()
                result = invoke()
            self._publish_semantic_event(ChatExecutionEvent(ChatExecutionEventKind.FINAL, result))
        except OpenAIChatServiceCancelled:
            # A generic service cancellation cannot prove a user stop cause.
            self._publish_semantic_event(ChatExecutionEvent(ChatExecutionEventKind.CANCELLED))
        except Exception:
            self._publish_semantic_event(ChatExecutionEvent(
                ChatExecutionEventKind.FAILURE, failure=ProviderFailure.ERROR,
            ))
        finally:
            self._publish_semantic_event(ChatExecutionEvent(ChatExecutionEventKind.FINISHED))
            self.signals.finished.emit(self.interaction_id)

    def snapshot_invocation_pending(self) -> bool:
        attempt = self.control.provider_entry_attempt
        return (self.context_snapshot is not None and attempt.responsibility is not None
                and attempt.acceptance is ProviderEntryAcceptance.ACCEPTED and not attempt.invocation_started)

    def continue_snapshot_invocation(self) -> None:
        """Deliver the same committed handoff; never begin another worker.run."""
        if self.snapshot_invocation_pending():
            self._run_snapshot()

    def _snapshot_delta(self, delta: str) -> None:
        self._raise_if_stopped()
        if self._retain_stream_preview and type(delta) is str:
            with self._event_lock:
                version, text = self._stream_preview
                self._stream_preview = (version + 1, text + delta)
        # Do not carry the control lock into an external Qt callback that may
        # re-enter the adapter. Speech still needs its own exact start authority.
        self.signals.raw_delta_ready.emit(self.interaction_id, delta)
        self._raise_if_stopped()

    def request_stop(self) -> bool:
        """Request cooperative stop from any thread."""
        return self.control.request_stop()

    def is_stop_requested(self) -> bool:
        return self.control.is_stop_requested()

    @property
    def terminal_kind(self) -> ChatWorkerTerminalKind | None:
        return self.control.terminal_kind

    @Slot()
    def run(self) -> None:
        if not self.control.begin_run():
            return
        if self.context_snapshot is not None:
            self._run_snapshot()
            return
        try:
            log_chat_timing("worker_start")
            worker_started_at = self._timer()
            timing = ChatTimingMetrics()
            reply: str | None = None
            error_message: str | None = None

            try:
                self._raise_if_stopped()
                reply, timing = self._generate_reply()
                terminal_kind = self.control.claim_terminal(
                    ChatWorkerTerminalKind.SUCCESS
                )
            except OpenAIChatServiceCancelled as exc:
                timing = exc.timing or timing
                self.request_stop()
                terminal_kind = self.control.claim_terminal(
                    ChatWorkerTerminalKind.CANCELLED
                )
            except CapacityRejected as exc:
                self.capacity_rejection = exc.reason
                error_message = "モデル容量情報を再確認してください。受理済みの入力を保持しています。"
                terminal_kind = self.control.claim_terminal(ChatWorkerTerminalKind.ERROR)
            except OpenAIChatServiceError as exc:
                self.capacity_rejection = exc.capacity_reason
                timing = exc.timing or timing
                error_message = str(exc)
                terminal_kind = self.control.claim_terminal(ChatWorkerTerminalKind.ERROR)
            except Exception:
                error_message = (
                    "予期しない問題が発生しました。時間をおいてもう一度お試しください。"
                )
                terminal_kind = self.control.claim_terminal(ChatWorkerTerminalKind.ERROR)

            timing = timing.with_worker_elapsed_seconds(
                self._timer() - worker_started_at
            )
            log_chat_timing("worker_complete", elapsed=timing.worker_elapsed_seconds)

            if terminal_kind is ChatWorkerTerminalKind.CANCELLED:
                self.signals.cancelled.emit(self.interaction_id, timing)
            elif terminal_kind is ChatWorkerTerminalKind.ERROR:
                self.signals.error_occurred.emit(
                    self.interaction_id,
                    error_message
                    or "予期しない問題が発生しました。時間をおいてもう一度お試しください。",
                    timing,
                )
            elif reply is not None:
                self.signals.reply_ready.emit(self.interaction_id, reply, timing)
        finally:
            self.signals.finished.emit(self.interaction_id)

    def _generate_reply(self) -> tuple[str, ChatTimingMetrics]:
        self._raise_if_stopped()
        if isinstance(self.service, OpenAIChatService):
            self.service.validate_capacity(self.model_capacity)
        self._raise_if_provider_entry_rejected()
        if hasattr(self.service, "stream_reply_with_metrics"):
            accumulated_reply = ""

            def handle_delta(delta: str) -> None:
                nonlocal accumulated_reply
                self._raise_if_stopped()
                accumulated_reply += delta
                self._raise_if_stopped()
                if not self.control.deliver_if_active(
                    lambda: self.signals.raw_delta_ready.emit(
                        self.interaction_id, delta
                    )
                ):
                    self._raise_cancelled()
                if accumulated_reply:
                    if not self.control.deliver_if_active(
                        lambda: self.signals.partial_reply_ready.emit(
                            self.interaction_id, accumulated_reply
                        )
                    ):
                        self._raise_cancelled()

            if self.instructions is None:
                result = self.service.stream_reply_with_metrics(  # type: ignore[attr-defined]
                    self.user_text,
                    on_delta=handle_delta,
                    is_cancelled=self.is_stop_requested,
                )
            else:
                result = self.service.stream_reply_with_metrics(  # type: ignore[attr-defined]
                    self.user_text,
                    instructions=self.instructions,
                    on_delta=handle_delta,
                    is_cancelled=self.is_stop_requested,
                )
            self._raise_if_stopped()
            self._validate_final(result)
            return result.reply, result.timing

        if hasattr(self.service, "generate_reply_with_metrics"):
            self._raise_if_stopped()
            if self.instructions is None:
                result = self.service.generate_reply_with_metrics(self.user_text)
            else:
                result = self.service.generate_reply_with_metrics(
                    self.user_text,
                    instructions=self.instructions,
                )
            self._raise_if_stopped()
            self._validate_final(result)
            if not self.control.deliver_if_active(
                lambda: self.signals.raw_delta_ready.emit(
                    self.interaction_id, result.reply
                )
            ):
                self._raise_cancelled()
            return result.reply, result.timing

        self._raise_if_stopped()
        if self.instructions is None:
            reply = self.service.generate_reply(self.user_text)
        else:
            reply = self.service.generate_reply(
                self.user_text,
                instructions=self.instructions,
            )
        self._raise_if_stopped()
        if not self.control.deliver_if_active(
            lambda: self.signals.raw_delta_ready.emit(self.interaction_id, reply)
        ):
            self._raise_cancelled()
        raise OpenAIChatServiceError("応答の完成状態を確認できません。")

    @staticmethod
    def _validate_final(result):
        if getattr(result, "completeness", None) is not ResponseCompleteness.COMPLETE:
            raise OpenAIChatServiceError("OpenAIの応答が完成していません。", timing=getattr(result, "timing", None))
        reply = getattr(result, "reply", None)
        try:
            valid = type(reply) is str and bool(reply.strip()) and bool(reply.encode("utf-8"))
        except UnicodeError:
            valid = False
        if not valid:
            raise OpenAIChatServiceError("応答本文を確認できません。", timing=getattr(result, "timing", None))

    def _raise_if_stopped(self) -> None:
        if self.is_stop_requested():
            self._raise_cancelled()

    def _raise_if_provider_entry_rejected(self) -> None:
        if not self.control.begin_provider_entry(
            self._provider_start_authorized
        ):
            self._raise_cancelled()

    def _raise_cancelled(self) -> None:
        raise OpenAIChatServiceCancelled()
