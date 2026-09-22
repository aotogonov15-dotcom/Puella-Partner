"""Background worker for chat reply generation."""

from __future__ import annotations

from enum import Enum
from threading import Event, RLock
from time import perf_counter
from typing import Callable
from uuid import uuid4

from PySide6.QtCore import QObject, QRunnable, Signal, Slot

from app.models.character_activation import ActivationId, ExactActivationAdmission
from app.models.chat_timing import ChatTimingMetrics, log_chat_timing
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
        self._terminal_kind: ChatWorkerTerminalKind | None = None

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

    def claim_terminal(
        self, terminal_kind: ChatWorkerTerminalKind
    ) -> ChatWorkerTerminalKind:
        """Return the first terminal state claimed by stop, success, or error."""
        with self._state_lock:
            if self._terminal_kind is None:
                self._terminal_kind = terminal_kind
            return self._terminal_kind

    def begin_provider_entry(self, authorization: Callable[[], bool]) -> bool:
        """Linearize provider entry against cancellation and gate closure."""

        with self._state_lock:
            if (
                self._provider_entry_committed
                or self._terminal_kind is not None
                or self._stop_requested.is_set()
            ):
                return False
            committed_by_this_call = False

            def commit_this_call() -> None:
                nonlocal committed_by_this_call
                committed_by_this_call = self._commit_provider_entry()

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

            if not self._provider_entry_gate.commit(
                authorize_exact_start,
                commit_this_call,
            ):
                return False
            return committed_by_this_call

    def _commit_provider_entry(self) -> bool:
        # The authorization callback may re-enter request_stop() through the
        # same-thread RLock. Re-read every request-local monotonic blocker at
        # the actual commit point instead of trusting the pre-callback check.
        if (
            self._provider_entry_committed
            or self._terminal_kind is not None
            or self._stop_requested.is_set()
        ):
            return False
        self._provider_entry_committed = True
        return True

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


class ChatWorkerSignals(QObject):
    """Signals emitted by ChatWorker."""

    raw_delta_ready = Signal(str, str)
    partial_reply_ready = Signal(str, str)
    reply_ready = Signal(str, str, object)
    error_occurred = Signal(str, str, object)
    cancelled = Signal(str, object)
    finished = Signal(str)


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
    ) -> None:
        super().__init__()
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
            except OpenAIChatServiceError as exc:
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
        return reply, ChatTimingMetrics()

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
