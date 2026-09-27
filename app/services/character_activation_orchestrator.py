"""Cross-subsystem orchestration for one product character activation.

The coordinator remains the product authority, while the session manager and
the chat/speech owners retain their existing lifecycle responsibilities.  This
module only sequences their public barriers and keeps exact attempt/session
correlation across callback re-entry.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import Enum
import logging
from typing import Literal, Protocol

from PySide6.QtCore import QObject, Qt, Signal

from app.models.character_activation import (
    ActivationCleanupStatus,
    ActivationError,
    ActivationId,
    CharacterActivationPlan,
)
from app.models.character_session import (
    CharacterSession,
    CharacterSessionFailure,
    CharacterSessionState,
)
from app.services.assistant_speech_pipeline import SpeechCleanupPending
from app.services.character_activation_coordinator import (
    ActivationAttempt,
    ActivationCommitOutcome,
    ActivationRequestOutcome,
    ActivationRequestResult,
    CharacterActivationCoordinator,
)
from app.services.character_session_manager import (
    CharacterSessionManager,
    CloseRequestResult,
    SessionBeginResult,
)


logger = logging.getLogger(__name__)

_SessionCloseIntent = Literal[
    "app_shutting_down", "character_switch", "session_initialization_failed"
]
_RuntimeCloseReason = Literal["character_switch", "session_initialization_failed"]


def _session_close_reason(reason: _SessionCloseIntent) -> _RuntimeCloseReason:
    """Translate product shutdown into the exact Session/TTS close vocabulary."""

    if reason == "app_shutting_down":
        # TTS has no distinct physical shutdown retirement. This is an
        # ordinary exact Session retirement, not a worker or activation failure.
        return "character_switch"
    if reason == "character_switch":
        return reason
    if reason == "session_initialization_failed":
        return reason
    raise ValueError(f"unsupported Session close intent: {reason}")


class CharacterSwitchStage(str, Enum):
    """Internal cross-owner stage; product snapshots expose its string value."""

    STOPPING_OLD_WORK = "stopping_old_work"
    WAITING_OLD_PLAYBACK_RELEASE = "waiting_old_playback_release"
    CLOSING_OLD_SESSION = "closing_old_session"
    WAITING_OLD_SESSION_TERMINAL = "waiting_old_session_terminal"
    WAITING_OLD_RUNTIME_RETIREMENT = "waiting_old_runtime_retirement"
    RESERVING_TARGET_SESSION = "reserving_target_session"
    INITIALIZING_TARGET_SESSION = "initializing_target_session"
    WAITING_TARGET_READY = "waiting_target_ready"
    COMMITTING_TARGET = "committing_target"


class _CleanupDomainState(str, Enum):
    """One-way lifecycle for one exact activation cleanup domain."""

    REGISTERED = "registered"
    PENDING = "pending"
    COMPLETE = "complete"


@dataclass(frozen=True, slots=True)
class CharacterSwitchSnapshot:
    """Read-only test/diagnostic view of exact orchestration correlation."""

    activation_id: ActivationId
    source_activation_id: ActivationId | None
    old_session_activation_id: ActivationId | None
    old_session_id: str | None
    new_session_id: str | None
    stage: CharacterSwitchStage


class _ChatActivationOwner(Protocol):
    def cancel_chat_requests_for_activation(
        self,
        activation_id: ActivationId,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]: ...

    def bind_chat_activation(self, activation: ActivationAttempt) -> bool: ...


class _SpeechActivationOwner(Protocol):
    def invalidate_activation(
        self,
        activation_id: ActivationId,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]: ...


@dataclass(slots=True)
class _CleanupObligation:
    """Exact activation work retained until every independent barrier settles."""

    attempt: ActivationAttempt
    session: CharacterSession | None = None
    chat_state: _CleanupDomainState = _CleanupDomainState.REGISTERED
    speech_state: _CleanupDomainState = _CleanupDomainState.REGISTERED
    playback_state: _CleanupDomainState = _CleanupDomainState.REGISTERED
    chat_in_flight: bool = False
    speech_in_flight: bool = False
    close_requested: bool = False
    close_in_flight: bool = False

    @property
    def chat_pending(self) -> bool:
        return self.chat_state is _CleanupDomainState.PENDING

    @property
    def speech_pending(self) -> bool:
        return self.speech_state is _CleanupDomainState.PENDING

    @property
    def playback_pending(self) -> bool:
        return self.playback_state is _CleanupDomainState.PENDING


@dataclass(frozen=True, slots=True)
class _CleanupObligationState:
    """Rollback state for a pre-accept cleanup registration."""

    obligation: _CleanupObligation
    session: CharacterSession | None
    chat_state: _CleanupDomainState
    speech_state: _CleanupDomainState
    playback_state: _CleanupDomainState
    close_requested: bool


@dataclass(frozen=True, slots=True)
class _AcceptanceCleanupRegistration:
    """Pre-accept ownership changes that are reversible for a non-accept."""

    source: ActivationAttempt | None
    previous: dict[ActivationId, _CleanupObligationState | None]


@dataclass(slots=True)
class _SwitchOperation:
    attempt: ActivationAttempt
    source: ActivationAttempt | None
    cleanup_activation_ids: tuple[ActivationId, ...]
    stage: CharacterSwitchStage = CharacterSwitchStage.STOPPING_OLD_WORK
    target_session: CharacterSession | None = None


class CharacterActivationOrchestrator(QObject):
    """Sequence a real A-to-B switch without taking subsystem ownership.

    Every callback-capable call is followed by an exact operation/authority
    recheck.  A newer accepted attempt replaces ``_operation`` immediately;
    the newer operation then assumes cleanup of any exact Session the stale
    operation had already reserved.
    """

    stage_changed = Signal(object)

    def __init__(
        self,
        coordinator: CharacterActivationCoordinator,
        session_manager: CharacterSessionManager,
        *,
        chat_owner: _ChatActivationOwner | None = None,
        speech_owner: _SpeechActivationOwner | None = None,
        playback_queue: object | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._coordinator = coordinator
        self._session_manager = session_manager
        attach_start_gate = getattr(
            session_manager, "attach_product_speech_start_gate", None
        )
        if callable(attach_start_gate):
            attach_start_gate(coordinator.speech_start_gate)
        self._chat_owner = chat_owner
        self._speech_owner = speech_owner
        self._playback_queue = playback_queue
        self._cleanup_obligations: dict[ActivationId, _CleanupObligation] = {}
        self._operation: _SwitchOperation | None = None
        self._failed_cleanup: _SwitchOperation | None = None
        self._failed_attempt: ActivationAttempt | None = None
        self._failed_cleanup_reason: str | None = None
        self._failure_handoff_depth = 0
        self._current_activation = coordinator.current
        self._current_session = self._correlate_initial_current()
        if self._current_activation is not None:
            self._merge_cleanup_obligation(
                self._current_activation,
                session=self._current_session,
            )
        self._stage_history_limit = 512
        self._stage_history: deque[CharacterSwitchSnapshot] = deque(
            maxlen=self._stage_history_limit
        )
        self._advancing = False
        self._advance_pending = False
        self._stage_admission_open = True
        self._shutdown_cleanup_started = False
        self._shutdown_sessions: list[CharacterSession] = []

        coordinator.register_work_admission_preparer(self._prepare_work_admission)
        coordinator.register_failure_handoff(
            self._handoff_exact_failure,
            self._drain_handed_off_failure,
        )
        coordinator.state_changed.connect(self._on_product_state_changed)
        session_manager.session_event.connect(self._on_session_event)
        session_manager.current_session_changed.connect(
            self._on_current_session_changed
        )
        if speech_owner is not None:
            cleanup_progress = getattr(speech_owner, "activation_cleanup_progress", None)
            if cleanup_progress is not None and hasattr(cleanup_progress, "connect"):
                cleanup_progress.connect(
                    self._on_speech_cleanup_progress,
                    Qt.ConnectionType.QueuedConnection,
                )
        if playback_queue is not None:
            for signal_name in ("item_released", "item_terminal", "quiescence_changed"):
                signal = getattr(playback_queue, signal_name, None)
                if signal is not None and hasattr(signal, "connect"):
                    signal.connect(self._on_playback_progress)
        coordinator.register_shutdown_admission_closer(
            self._close_stage_admission
        )

    @property
    def operation(self) -> CharacterSwitchSnapshot | None:
        operation = self._operation
        return self._snapshot(operation) if operation is not None else None

    @property
    def stage_history(self) -> tuple[CharacterSwitchSnapshot, ...]:
        return tuple(self._stage_history)

    @property
    def stage_history_limit(self) -> int:
        return self._stage_history_limit

    @property
    def cleanup_obligation_count(self) -> int:
        return len(self._cleanup_obligations)

    @property
    def shutdown_cleanup_complete(self) -> bool:
        """Whether every exact obligation from the started shutdown has settled."""

        return bool(
            self._shutdown_cleanup_started
            and not any(
                self._cleanup_obligation_pending(obligation)
                for obligation in self._cleanup_obligations.values()
            )
        )

    @property
    def shutdown_cleanup_retry_needed(self) -> bool:
        """Observe logical cleanup still requiring a drive, excluding physical waits."""

        if not self._shutdown_cleanup_started:
            return False
        return any(
            obligation.chat_pending
            or obligation.speech_pending
            or (
                obligation.session is not None
                and not obligation.close_requested
                and not obligation.close_in_flight
                and not self._session_manager.is_session_terminal(obligation.session)
            )
            for obligation in self._cleanup_obligations.values()
        )

    def drive_shutdown_cleanup(self) -> bool:
        """Idempotently re-drive retained exact shutdown cleanup ownership.

        Product shutdown remains a one-time coordinator transition. This method
        only progresses obligations already owned by this registry and never
        reconstructs ownership from mutable coordinator pointers.
        """

        if not self._shutdown_cleanup_started:
            return False

        self._refresh_cleanup_obligations()
        for obligation in tuple(self._cleanup_obligations.values()):
            if (
                self._cleanup_obligations.get(obligation.attempt.activation_id)
                is not obligation
            ):
                continue
            self._settle_shutdown_obligation(obligation)

        self._refresh_cleanup_obligations()
        for obligation in tuple(self._cleanup_obligations.values()):
            if (
                self._cleanup_obligations.get(obligation.attempt.activation_id)
                is not obligation
            ):
                continue
            self._close_stale_session(
                obligation.session,
                reason="app_shutting_down",
            )
        self._refresh_cleanup_obligations()
        return self.shutdown_cleanup_complete

    def activate(self, plan: CharacterActivationPlan) -> ActivationRequestResult:
        """Accept the latest valid plan and start or retarget orchestration."""

        registration = self._register_pre_accept_cleanup()
        result = self._coordinator.accept(
            plan,
            stage=CharacterSwitchStage.STOPPING_OLD_WORK.value,
        )
        return self._start_accepted(result, registration)

    def reactivate(self, plan: CharacterActivationPlan) -> ActivationRequestResult:
        """Explicitly replace even the same current target with a fresh attempt."""

        registration = self._register_pre_accept_cleanup()
        result = self._coordinator.reactivate(
            plan,
            stage=CharacterSwitchStage.STOPPING_OLD_WORK.value,
        )
        return self._start_accepted(result, registration)

    def retry(self, failed_attempt: ActivationAttempt) -> ActivationRequestResult:
        """Retry a visible failure with a fresh activation and Runtime barrier."""

        registration = self._register_pre_accept_cleanup()
        result = self._coordinator.retry(
            failed_attempt,
            stage=CharacterSwitchStage.STOPPING_OLD_WORK.value,
        )
        return self._start_accepted(result, registration)

    def _start_accepted(
        self,
        result: ActivationRequestResult,
        registration: _AcceptanceCleanupRegistration,
    ) -> ActivationRequestResult:
        attempt = result.attempt
        if result.outcome is not ActivationRequestOutcome.ACCEPTED:
            self._rollback_cleanup_registration(registration)
            return result
        if (
            attempt is None
            or not self._stage_admission_open
            or not self._coordinator.can_start_activation(attempt)
        ):
            return result

        self._refresh_cleanup_obligations()
        operation = _SwitchOperation(
            attempt=attempt,
            source=registration.source,
            cleanup_activation_ids=tuple(
                activation_id
                for activation_id in self._cleanup_obligations
                if activation_id != attempt.activation_id
            ),
        )
        self._operation = operation
        self._failed_cleanup = None
        self._failed_cleanup_reason = None
        self._failed_attempt = None
        self._record_stage(operation)
        self._request_advance()
        return result

    def _prepare_work_admission(self, attempt: ActivationAttempt) -> None:
        """Establish exact cleanup coverage before admission can be published."""

        self._merge_cleanup_obligation(attempt)

    def _register_pre_accept_cleanup(self) -> _AcceptanceCleanupRegistration:
        """Publish exact predecessor ownership before acceptance can re-enter."""

        self._refresh_cleanup_obligations()
        existing = self._operation
        failed = self._failed_cleanup
        source = (
            self._coordinator.desired
            or self._coordinator.current
            or self._failed_attempt
        )
        previous: dict[ActivationId, _CleanupObligationState | None] = {}
        source_session: CharacterSession | None = None
        if existing is not None and source is existing.attempt:
            source_session = existing.target_session
        elif failed is not None and source is failed.attempt:
            source_session = failed.target_session
        elif source is self._current_activation:
            source_session = self._current_session
        if not self._session_requires_barrier(source_session):
            source_session = None
        if source is not None:
            activation_id = source.activation_id
            obligation = self._cleanup_obligations.get(activation_id)
            if (
                obligation is None
                and source is not self._coordinator.current
                and source is not self._coordinator.desired
            ):
                return _AcceptanceCleanupRegistration(source, previous)
            previous[activation_id] = (
                self._cleanup_obligation_state(obligation)
                if obligation is not None
                else None
            )
            obligation = self._merge_cleanup_obligation(
                source,
                session=source_session,
            )
            self._arm_cleanup_obligation(obligation)

        return _AcceptanceCleanupRegistration(source, previous)

    def _rollback_cleanup_registration(
        self,
        registration: _AcceptanceCleanupRegistration,
    ) -> None:
        """Undo provisional ownership when acceptance has no callback boundary."""

        for activation_id, state in registration.previous.items():
            if state is None:
                self._cleanup_obligations.pop(activation_id, None)
                continue
            obligation = state.obligation
            obligation.session = state.session
            obligation.chat_state = state.chat_state
            obligation.speech_state = state.speech_state
            obligation.playback_state = state.playback_state
            obligation.close_requested = state.close_requested
            self._cleanup_obligations[activation_id] = obligation

    @staticmethod
    def _cleanup_obligation_state(
        obligation: _CleanupObligation,
    ) -> _CleanupObligationState:
        return _CleanupObligationState(
            obligation=obligation,
            session=obligation.session,
            chat_state=obligation.chat_state,
            speech_state=obligation.speech_state,
            playback_state=obligation.playback_state,
            close_requested=obligation.close_requested,
        )

    def _merge_cleanup_obligation(
        self,
        attempt: ActivationAttempt,
        *,
        session: CharacterSession | None = None,
        close_requested: bool = False,
    ) -> _CleanupObligation:
        activation_id = attempt.activation_id
        obligation = self._cleanup_obligations.get(activation_id)
        if obligation is None:
            obligation = _CleanupObligation(
                attempt=attempt,
                session=session,
                close_requested=close_requested,
            )
            self._cleanup_obligations[activation_id] = obligation
            return obligation
        if obligation.attempt is not attempt:
            raise RuntimeError("one ActivationId cannot identify multiple attempts")
        if session is not None:
            if obligation.session is not None and obligation.session is not session:
                raise RuntimeError("one activation cannot own multiple CharacterSessions")
            obligation.session = session
        obligation.close_requested = obligation.close_requested or close_requested
        return obligation

    @staticmethod
    def _arm_cleanup_obligation(obligation: _CleanupObligation) -> None:
        """Make every not-yet-armed domain authoritatively pending once."""

        if obligation.chat_state is _CleanupDomainState.REGISTERED:
            obligation.chat_state = _CleanupDomainState.PENDING
        if obligation.speech_state is _CleanupDomainState.REGISTERED:
            obligation.speech_state = _CleanupDomainState.PENDING
        if obligation.playback_state is _CleanupDomainState.REGISTERED:
            obligation.playback_state = _CleanupDomainState.PENDING

    def _request_advance(self) -> None:
        if self._advancing:
            self._advance_pending = True
            return
        self._advancing = True
        try:
            while True:
                self._advance_pending = False
                progressed = self._advance_once()
                if not progressed and not self._advance_pending:
                    break
        finally:
            self._advancing = False
            self._advance_pending = False

    def _operation_cleanup_obligations(
        self,
        operation: _SwitchOperation,
    ) -> tuple[_CleanupObligation, ...]:
        return tuple(
            obligation
            for activation_id in operation.cleanup_activation_ids
            if (obligation := self._cleanup_obligations.get(activation_id))
            is not None
        )

    def _advance_once(self) -> bool:
        operation = self._operation
        if operation is None or not self._owns(operation):
            return False

        stage = operation.stage
        if stage is CharacterSwitchStage.STOPPING_OLD_WORK:
            return self._stop_old_work(operation)
        if stage is CharacterSwitchStage.WAITING_OLD_PLAYBACK_RELEASE:
            if self._old_playback_responsibility_exists(operation):
                return False
            return self._set_stage(operation, CharacterSwitchStage.CLOSING_OLD_SESSION)
        if stage is CharacterSwitchStage.CLOSING_OLD_SESSION:
            return self._close_old_session(operation)
        if stage is CharacterSwitchStage.WAITING_OLD_SESSION_TERMINAL:
            if any(
                obligation.session is not None
                and not self._session_manager.is_session_terminal(
                    obligation.session
                )
                for obligation in self._operation_cleanup_obligations(operation)
            ):
                return False
            return self._set_stage(
                operation,
                CharacterSwitchStage.WAITING_OLD_RUNTIME_RETIREMENT,
            )
        if stage is CharacterSwitchStage.WAITING_OLD_RUNTIME_RETIREMENT:
            if any(
                obligation.session is not None
                and not self._session_manager.runtime_retirement_complete(
                    obligation.session
                )
                for obligation in self._operation_cleanup_obligations(operation)
            ):
                return False
            return self._after_old_runtime_retired(operation)
        if stage is CharacterSwitchStage.RESERVING_TARGET_SESSION:
            return self._reserve_target(operation)
        if stage is CharacterSwitchStage.INITIALIZING_TARGET_SESSION:
            return self._begin_target(operation)
        if stage is CharacterSwitchStage.WAITING_TARGET_READY:
            return self._observe_target(operation)
        if stage is CharacterSwitchStage.COMMITTING_TARGET:
            return self._commit_target(operation)
        return False

    def _stop_old_work(self, operation: _SwitchOperation) -> bool:
        for obligation in self._operation_cleanup_obligations(operation):
            self._settle_chat_cleanup(obligation, reason="activation_superseded")
            if not self._owns(operation):
                return False
            self._settle_speech_cleanup(obligation, reason="activation_superseded")
            if not self._owns(operation):
                return False

        self._refresh_cleanup_obligations()
        if any(
            obligation.chat_pending or obligation.speech_pending
            for obligation in self._operation_cleanup_obligations(operation)
        ):
            return False
        return self._after_old_work_invalidated(operation)

    def _settle_chat_cleanup(
        self,
        obligation: _CleanupObligation,
        *,
        reason: str,
    ) -> None:
        if (
            obligation.chat_state is not _CleanupDomainState.PENDING
            or obligation.chat_in_flight
        ):
            return
        obligation.chat_in_flight = True
        try:
            if self._chat_owner is not None:
                self._chat_owner.cancel_chat_requests_for_activation(
                    obligation.attempt.activation_id,
                    reason=reason,
                )
        except Exception:
            logger.exception(
                "Exact Chat cleanup failed for activation %s",
                obligation.attempt.activation_id,
            )
        else:
            obligation.chat_state = _CleanupDomainState.COMPLETE
        finally:
            obligation.chat_in_flight = False

    def _settle_speech_cleanup(
        self,
        obligation: _CleanupObligation,
        *,
        reason: str,
    ) -> None:
        if (
            obligation.speech_state is not _CleanupDomainState.PENDING
            or obligation.speech_in_flight
        ):
            return
        obligation.speech_in_flight = True
        try:
            if self._speech_owner is not None:
                self._speech_owner.invalidate_activation(
                    obligation.attempt.activation_id,
                    reason=reason,
                )
        except SpeechCleanupPending:
            logger.debug(
                "Exact Speech cleanup remains pending for activation %s",
                obligation.attempt.activation_id,
            )
        except Exception:
            logger.exception(
                "Exact Speech cleanup failed for activation %s",
                obligation.attempt.activation_id,
            )
        else:
            obligation.speech_state = _CleanupDomainState.COMPLETE
        finally:
            obligation.speech_in_flight = False

    def _after_old_work_invalidated(self, operation: _SwitchOperation) -> bool:
        if self._old_playback_responsibility_exists(operation):
            return self._set_stage(
                operation,
                CharacterSwitchStage.WAITING_OLD_PLAYBACK_RELEASE,
            )
        return self._set_stage(operation, CharacterSwitchStage.CLOSING_OLD_SESSION)

    def _close_old_session(self, operation: _SwitchOperation) -> bool:
        if self._old_playback_responsibility_exists(operation):
            return self._set_stage(
                operation,
                CharacterSwitchStage.WAITING_OLD_PLAYBACK_RELEASE,
            )
        for obligation in self._operation_cleanup_obligations(operation):
            session = obligation.session
            if session is None or self._session_manager.is_session_terminal(session):
                continue
            if obligation.close_requested:
                continue
            close_result = self._request_exact_session_close(
                obligation,
                reason="character_switch",
            )
            if not self._owns(operation):
                return False
            if close_result is None:
                return False
            if close_result is CloseRequestResult.IN_PROGRESS:
                return False
            if close_result is CloseRequestResult.STALE_TARGET:
                self._report_failure(
                    operation,
                    ActivationError(
                        code="old_session_close_rejected",
                        stage=CharacterSwitchStage.CLOSING_OLD_SESSION.value,
                        reason=close_result.value,
                        message="exact old Session close was rejected",
                    ),
                )
                return False
        return self._set_stage(
            operation,
            CharacterSwitchStage.WAITING_OLD_SESSION_TERMINAL,
        )

    def _after_old_runtime_retired(self, operation: _SwitchOperation) -> bool:
        self._refresh_cleanup_obligations()
        if operation.attempt.plan.is_text_only:
            return self._set_stage(operation, CharacterSwitchStage.COMMITTING_TARGET)
        return self._set_stage(
            operation,
            CharacterSwitchStage.RESERVING_TARGET_SESSION,
        )

    def _reserve_target(self, operation: _SwitchOperation) -> bool:
        if operation.target_session is not None:
            return self._set_stage(
                operation,
                CharacterSwitchStage.INITIALIZING_TARGET_SESSION,
            )
        try:
            session = self._session_manager.reserve_session(operation.attempt.plan)
        except Exception as exc:
            self._report_failure(
                operation,
                ActivationError(
                    code="session_reservation_failed",
                    stage=CharacterSwitchStage.RESERVING_TARGET_SESSION.value,
                    reason=type(exc).__name__,
                    message=str(exc),
                ),
            )
            return False
        operation.target_session = session
        obligation = self._merge_cleanup_obligation(
            operation.attempt,
            session=session,
        )
        bind_admission = getattr(
            self._session_manager,
            "bind_work_admission",
            None,
        )
        if callable(bind_admission):
            try:
                admitted = bind_admission(
                    session,
                    operation.attempt,
                )
            except Exception as exc:
                self._report_failure(
                    operation,
                    ActivationError(
                        code="session_admission_bind_failed",
                        stage=CharacterSwitchStage.RESERVING_TARGET_SESSION.value,
                        reason=type(exc).__name__,
                        message=str(exc),
                    ),
                )
                return False
            if not admitted:
                self._report_failure(
                    operation,
                    ActivationError(
                        code="session_admission_bind_failed",
                        stage=CharacterSwitchStage.RESERVING_TARGET_SESSION.value,
                        reason="rejected",
                        message="exact Session work admission was rejected",
                    ),
                )
                return False
        self._bind_voice_authority(operation.attempt, session)
        bind_failure_handoff = getattr(
            self._session_manager,
            "bind_failure_handoff",
            None,
        )
        if callable(bind_failure_handoff):
            try:
                failure_bound = bind_failure_handoff(
                    session,
                    operation.attempt,
                    self._on_session_failure,
                )
            except Exception as exc:
                self._report_failure(
                    operation,
                    ActivationError(
                        code="session_failure_handoff_bind_failed",
                        stage=CharacterSwitchStage.RESERVING_TARGET_SESSION.value,
                        reason=type(exc).__name__,
                        message=str(exc),
                    ),
                )
                return False
            if not failure_bound:
                self._report_failure(
                    operation,
                    ActivationError(
                        code="session_failure_handoff_bind_failed",
                        stage=CharacterSwitchStage.RESERVING_TARGET_SESSION.value,
                        reason="rejected",
                        message="exact Session failure handoff was rejected",
                    ),
                )
                return False
        if operation.attempt.activation_id not in operation.cleanup_activation_ids:
            operation.cleanup_activation_ids += (operation.attempt.activation_id,)
        if not self._owns(operation):
            current = self._operation
            if (
                current is not None
                and operation.attempt.activation_id
                not in current.cleanup_activation_ids
            ):
                current.cleanup_activation_ids += (
                    operation.attempt.activation_id,
                )
            self._close_stale_session(session)
            if self._coordinator.shutdown_started:
                self._settle_shutdown_obligation(obligation)
                self._refresh_cleanup_obligations()
            self._request_advance()
            return False
        self._record_stage(operation)
        return self._set_stage(
            operation,
            CharacterSwitchStage.INITIALIZING_TARGET_SESSION,
        )

    def _begin_target(self, operation: _SwitchOperation) -> bool:
        session = operation.target_session
        if session is None:
            self._report_failure(
                operation,
                ActivationError(
                    code="missing_target_session",
                    stage=CharacterSwitchStage.INITIALIZING_TARGET_SESSION.value,
                    message="target Session correlation is missing",
                ),
            )
            return False
        result = self._session_manager.begin_session(session)
        if not self._owns(operation):
            self._close_stale_session(session)
            return False
        if result not in {
            SessionBeginResult.STARTED,
            SessionBeginResult.ALREADY_STARTED,
        }:
            self._report_failure(
                operation,
                ActivationError(
                    code="session_begin_rejected",
                    stage=CharacterSwitchStage.INITIALIZING_TARGET_SESSION.value,
                    reason=result.value,
                    message="target Session initialization was rejected",
                ),
            )
            return False
        return self._set_stage(
            operation,
            CharacterSwitchStage.WAITING_TARGET_READY,
        )

    def _observe_target(self, operation: _SwitchOperation) -> bool:
        session = operation.target_session
        if session is None:
            return False
        if session.failure is not None:
            failure = session.failure
            self._report_failure(
                operation,
                ActivationError(
                    code=failure.code,
                    stage=failure.stage,
                    reason=failure.reason,
                    message=failure.message,
                ),
            )
            return False
        if session.state in {
            CharacterSessionState.CLOSING,
            CharacterSessionState.CLOSED,
            CharacterSessionState.FAILED,
        }:
            self._report_failure(
                operation,
                ActivationError(
                    code="target_session_not_ready",
                    stage=CharacterSwitchStage.WAITING_TARGET_READY.value,
                    reason=session.state.value,
                    message="target Session became terminal before readiness",
                ),
            )
            return False
        ready = self._session_manager.session_readiness(session)
        if not self._owns(operation):
            self._close_stale_session(session)
            return False
        if not ready:
            return False
        return self._set_stage(operation, CharacterSwitchStage.COMMITTING_TARGET)

    def _commit_target(self, operation: _SwitchOperation) -> bool:
        if not self._owns(operation):
            return False
        session = operation.target_session
        if operation.attempt.plan.is_text_only:
            if session is not None:
                self._report_failure(
                    operation,
                    ActivationError(
                        code="text_only_session_fabricated",
                        stage=CharacterSwitchStage.COMMITTING_TARGET.value,
                        message="text-only activation unexpectedly owns a Session",
                    ),
                )
                return False
        elif session is None:
            return self._set_stage(operation, CharacterSwitchStage.WAITING_TARGET_READY)
        else:
            ready = self._session_manager.session_readiness(session)
            if not self._owns(operation):
                self._close_stale_session(session)
                return False
            if not ready:
                return self._set_stage(
                    operation,
                    CharacterSwitchStage.WAITING_TARGET_READY,
                )
        if not self._owns(operation) or self._coordinator.shutdown_started:
            return False

        # Register the live target before commit publishes a callback-capable
        # product boundary.  REGISTERED is deliberately distinct from COMPLETE:
        # synchronous shutdown can arm and settle this exact responsibility.
        self._merge_cleanup_obligation(
            operation.attempt,
            session=session,
        )
        if operation.attempt.activation_id not in operation.cleanup_activation_ids:
            operation.cleanup_activation_ids += (operation.attempt.activation_id,)
        result = self._coordinator.commit(operation.attempt)
        if result.outcome is not ActivationCommitOutcome.COMMITTED:
            return False
        if (
            self._operation is not operation
            or self._coordinator.current is not operation.attempt
            or not self._coordinator.has_authority(operation.attempt)
        ):
            return False

        self._current_activation = operation.attempt
        self._current_session = session
        self._failed_attempt = None
        self._operation = None
        bound = True
        if self._chat_owner is not None:
            bound = self._chat_owner.bind_chat_activation(operation.attempt)
            if (
                not bound
                and self._coordinator.current is operation.attempt
                and self._coordinator.has_authority(operation.attempt)
                and not self._coordinator.shutdown_started
            ):
                self._report_committed_bind_failure(operation)
                return False
        if (
            bound
            and self._coordinator.current is operation.attempt
            and self._coordinator.has_authority(operation.attempt)
        ):
            # A committed current activation remains registered for its later
            # switch or shutdown cleanup.  Successful bind is not completion.
            self._refresh_cleanup_obligations()
        return False

    def _report_failure(
        self,
        operation: _SwitchOperation,
        error: ActivationError,
    ) -> None:
        if not self._owns(operation):
            self._close_stale_session(operation.target_session)
            return
        self._coordinator.report_failure(
            operation.attempt,
            error,
            cleanup_status=ActivationCleanupStatus.PENDING,
        )

    def _report_committed_bind_failure(self, operation: _SwitchOperation) -> None:
        self._merge_cleanup_obligation(
            operation.attempt,
            session=operation.target_session,
        )
        self._coordinator.report_failure(
            operation.attempt,
            ActivationError(
                code="chat_activation_bind_failed",
                stage=CharacterSwitchStage.COMMITTING_TARGET.value,
                message="chat owner rejected the committed activation",
            ),
            cleanup_status=ActivationCleanupStatus.PENDING,
        )

    def _on_session_failure(
        self,
        attempt: ActivationAttempt,
        session: CharacterSession,
        failure: CharacterSessionFailure,
    ) -> bool:
        """Fence exact admission before Session publishes a failure callback."""

        obligation = self._cleanup_obligations.get(attempt.activation_id)
        if obligation is None or obligation.attempt is not attempt:
            return False
        if obligation.session is not session:
            return False
        return self._coordinator.report_failure(
            attempt,
            ActivationError(
                code=failure.code,
                stage=failure.stage,
                reason=failure.reason,
                message=failure.message,
            ),
            cleanup_status=ActivationCleanupStatus.PENDING,
        )

    def _handoff_exact_failure(
        self,
        attempt: ActivationAttempt,
        error: ActivationError,
        cleanup_status: ActivationCleanupStatus,
    ) -> ActivationCleanupStatus:
        """Route every authoritative failure through the exact registry owner."""

        obligation = self._cleanup_obligations.get(attempt.activation_id)
        if obligation is None or obligation.attempt is not attempt:
            return cleanup_status

        operation = self._operation
        if operation is None or operation.attempt is not attempt:
            cleanup_activation_ids = tuple(self._cleanup_obligations)
            operation = _SwitchOperation(
                attempt=attempt,
                source=None,
                cleanup_activation_ids=cleanup_activation_ids,
                target_session=obligation.session,
            )
        elif attempt.activation_id not in operation.cleanup_activation_ids:
            operation.cleanup_activation_ids += (attempt.activation_id,)

        for activation_id in operation.cleanup_activation_ids:
            owned = self._cleanup_obligations.get(activation_id)
            if owned is not None:
                self._arm_cleanup_obligation(owned)

        if self._operation is operation:
            self._operation = None
        self._failed_attempt = attempt
        self._failed_cleanup = operation
        if self._current_activation is attempt:
            self._current_activation = None
            if self._current_session is obligation.session:
                self._current_session = None

        reason = (
            "activation_superseded"
            if error.code == "chat_activation_bind_failed"
            else "activation_failed"
        )
        self._failed_cleanup_reason = reason
        return self._failure_cleanup_status(operation, obligation.session)

    def _drain_handed_off_failure(
        self,
        attempt: ActivationAttempt,
    ) -> ActivationCleanupStatus | None:
        """Drain the already-handed-off exact failure after its publication."""

        operation = self._failed_cleanup
        if operation is None or operation.attempt is not attempt:
            obligation = self._cleanup_obligations.get(attempt.activation_id)
            if obligation is None:
                # Absence is not authoritative proof that cleanup completed.
                return None
            return (
                ActivationCleanupStatus.PENDING
                if self._cleanup_obligation_pending(obligation)
                else ActivationCleanupStatus.COMPLETE
            )
        reason = self._failed_cleanup_reason or "activation_failed"
        self._failure_handoff_depth += 1
        try:
            self._drain_failure_cleanup(operation, reason=reason)
        finally:
            self._failure_handoff_depth -= 1

        self._refresh_cleanup_obligations()
        pending = any(
            self._cleanup_obligation_pending(owned)
            for owned in self._operation_cleanup_obligations(operation)
        )
        if self._failed_cleanup is operation and not pending:
            self._failed_cleanup = None
            self._failed_cleanup_reason = None
        return (
            ActivationCleanupStatus.PENDING
            if pending
            else ActivationCleanupStatus.COMPLETE
        )

    def _drain_failure_cleanup(
        self,
        operation: _SwitchOperation,
        *,
        reason: str,
    ) -> None:
        """Settle an exact retained failure cohort across reentrant callbacks."""

        for activation_id in operation.cleanup_activation_ids:
            current = self._cleanup_obligations.get(activation_id)
            if current is not None:
                self._settle_chat_cleanup(current, reason=reason)
            current = self._cleanup_obligations.get(activation_id)
            if current is not None:
                self._settle_speech_cleanup(current, reason=reason)
        self._refresh_cleanup_obligations()

        for activation_id in operation.cleanup_activation_ids:
            current = self._cleanup_obligations.get(activation_id)
            if current is None or current.session is None:
                continue
            if self._session_manager.is_session_terminal(current.session):
                continue
            self._close_stale_session(
                current.session,
                (
                    "session_initialization_failed"
                    if current.attempt is operation.attempt
                    else "character_switch"
                ),
            )
        self._refresh_cleanup_obligations()

    def _finish_failed_cleanup_if_ready(self, operation: _SwitchOperation) -> None:
        # Finalization is also the authoritative refresh point for synchronous
        # failures whose obligation became all-COMPLETE before this helper ran.
        self._refresh_cleanup_obligations()
        if self._failure_handoff_depth:
            return
        if self._failed_cleanup is not operation:
            return
        if any(
            self._cleanup_obligation_pending(obligation)
            for obligation in self._operation_cleanup_obligations(operation)
        ):
            return
        # Detach completed failure cleanup authority before the callback-capable
        # product update, so retry/reactivate cannot resurrect this attempt.
        self._failed_cleanup = None
        self._failed_cleanup_reason = None
        self._coordinator.update_cleanup_status(
            operation.attempt,
            ActivationCleanupStatus.COMPLETE,
        )
        self._refresh_cleanup_obligations()

    def _set_stage(
        self,
        operation: _SwitchOperation,
        stage: CharacterSwitchStage,
    ) -> bool:
        if not self._owns(operation):
            return False
        if operation.stage is stage:
            return True
        operation.stage = stage
        self._record_stage(operation)
        updated = self._coordinator.update_stage(operation.attempt, stage.value)
        return updated and self._owns(operation)

    def _record_stage(self, operation: _SwitchOperation) -> None:
        snapshot = self._snapshot(operation)
        if not self._stage_history or self._stage_history[-1] != snapshot:
            self._stage_history.append(snapshot)
        self.stage_changed.emit(snapshot)

    def _snapshot(self, operation: _SwitchOperation) -> CharacterSwitchSnapshot:
        old = next(
            (
                obligation
                for obligation in self._operation_cleanup_obligations(operation)
                if obligation.attempt is not operation.attempt
                and obligation.session is not None
            ),
            None,
        )
        return CharacterSwitchSnapshot(
            activation_id=operation.attempt.activation_id,
            source_activation_id=(
                operation.source.activation_id
                if operation.source is not None
                else None
            ),
            old_session_activation_id=(
                old.attempt.activation_id
                if old is not None
                else None
            ),
            old_session_id=(
                old.session.character_session_id
                if old is not None and old.session is not None
                else None
            ),
            new_session_id=(
                operation.target_session.character_session_id
                if operation.target_session is not None
                else None
            ),
            stage=operation.stage,
        )

    def _owns(self, operation: _SwitchOperation) -> bool:
        return (
            self._stage_admission_open
            and self._operation is operation
            and self._coordinator.can_start_activation(operation.attempt)
            and not self._coordinator.shutdown_started
        )

    def _session_requires_barrier(self, session: CharacterSession | None) -> bool:
        return bool(
            session is not None
            and (
                not self._session_manager.is_session_terminal(session)
                or not self._session_manager.runtime_retirement_complete(session)
            )
        )

    def _cleanup_status(
        self,
        session: CharacterSession | None,
    ) -> ActivationCleanupStatus:
        if session is None:
            return ActivationCleanupStatus.NOT_REQUIRED
        if not self._session_requires_barrier(session):
            return ActivationCleanupStatus.COMPLETE
        return ActivationCleanupStatus.PENDING

    def _failure_cleanup_status(
        self,
        operation: _SwitchOperation,
        session: CharacterSession | None,
    ) -> ActivationCleanupStatus:
        """Report the exact registry obligation, not only Session state."""

        if any(
            self._cleanup_obligation_pending(obligation)
            for obligation in self._operation_cleanup_obligations(operation)
        ):
            return ActivationCleanupStatus.PENDING
        return self._cleanup_status(session)

    def _old_playback_responsibility_exists(
        self,
        operation: _SwitchOperation,
    ) -> bool:
        self._refresh_cleanup_obligations()
        return any(
            obligation.playback_pending
            for obligation in self._operation_cleanup_obligations(operation)
        )

    def _refresh_cleanup_obligations(self) -> None:
        """Refresh physical facts and discard only exactly completed entries."""

        for obligation in tuple(self._cleanup_obligations.values()):
            if (
                obligation.playback_state is _CleanupDomainState.PENDING
                and obligation.speech_state is _CleanupDomainState.COMPLETE
                and not self._activation_has_playback(
                    obligation.attempt.activation_id
                )
            ):
                obligation.playback_state = _CleanupDomainState.COMPLETE
        for activation_id, obligation in tuple(self._cleanup_obligations.items()):
            if (
                self._cleanup_obligations.get(activation_id) is obligation
                and not self._cleanup_obligation_pending(obligation)
            ):
                self._prune_cleanup_obligation(activation_id, obligation)

    def _prune_cleanup_obligation(
        self,
        activation_id: ActivationId,
        obligation: _CleanupObligation,
    ) -> None:
        """Prune once and detach stale mutable references from cleanup routing."""

        if self._cleanup_obligations.get(activation_id) is not obligation:
            return
        del self._cleanup_obligations[activation_id]
        if self._current_activation is obligation.attempt:
            self._current_activation = None
            if self._current_session is obligation.session:
                self._current_session = None
        operation = self._operation
        if operation is not None and operation.source is obligation.attempt:
            operation.source = None

    def _cleanup_obligation_pending(
        self,
        obligation: _CleanupObligation,
    ) -> bool:
        return bool(
            obligation.chat_state is not _CleanupDomainState.COMPLETE
            or obligation.speech_state is not _CleanupDomainState.COMPLETE
            or obligation.playback_state is not _CleanupDomainState.COMPLETE
            or obligation.chat_in_flight
            or obligation.speech_in_flight
            or obligation.close_in_flight
            or self._session_requires_barrier(obligation.session)
        )

    def _activation_has_playback(self, activation_id: ActivationId) -> bool:
        queue = self._playback_queue
        if queue is None:
            return False
        current = getattr(queue, "current", None)
        pending = tuple(getattr(queue, "pending", ()))
        return any(
            self._playback_activation_id(item) == activation_id
            for item in ((current,) if current is not None else ()) + pending
        )

    @staticmethod
    def _playback_activation_id(item: object) -> ActivationId | None:
        artifact = getattr(item, "artifact_ownership", None)
        return getattr(artifact, "activation_id", None)

    def _correlate_initial_current(self) -> CharacterSession | None:
        attempt = self._current_activation
        session = self._session_manager.current_session
        if attempt is None:
            if self._session_requires_barrier(session):
                raise ValueError(
                    "a live CharacterSession has no current activation correlation"
                )
            return None
        if attempt.plan.is_text_only:
            if self._session_requires_barrier(session):
                raise ValueError(
                    "text-only current activation cannot own a live Session"
                )
            return None
        if session is None:
            raise ValueError(
                "voice current activation requires an exact CharacterSession"
            )
        if session.spec.character_id != attempt.plan.character_id:
            raise ValueError("current activation and CharacterSession do not match")
        self._bind_voice_authority(attempt, session)
        return session

    def _bind_voice_authority(
        self, attempt: ActivationAttempt, session: CharacterSession
    ) -> None:
        """Bind one exact plan to the existing Session owner's live readiness."""

        voice = attempt.plan.voice_profile
        if (
            voice is None
            or session.spec.character_id != attempt.plan.character_id
            or session.spec.voice_profile_id != voice.voice_profile_id
            or session.spec.voice_profile_revision != voice.revision
        ):
            raise ValueError("voice authority Session does not match activation plan")
        if attempt.voice_authority.has_readiness:
            return
        attempt.voice_authority.bind_readiness(
            lambda: self._coordinator.current is attempt
            and self._session_manager.current_session is session
            and self._session_manager.session_readiness(session)
        )

    def _close_stale_session(
        self,
        session: CharacterSession | None,
        reason: _SessionCloseIntent = "character_switch",
    ) -> None:
        if session is None or self._session_manager.is_session_terminal(session):
            return
        close_reason = _session_close_reason(reason)
        obligation = next(
            (
                candidate
                for candidate in self._cleanup_obligations.values()
                if candidate.session is session
            ),
            None,
        )
        if obligation is not None:
            self._request_exact_session_close(obligation, reason=close_reason)
            return
        try:
            self._session_manager.close_session(session, close_reason)
        except Exception:
            logger.exception(
                "Unregistered exact Session close failed for session %s",
                session.character_session_id,
            )

    def _request_exact_session_close(
        self,
        obligation: _CleanupObligation,
        *,
        reason: str,
    ) -> CloseRequestResult | None:
        """Request one exact Session close, retaining ownership on failure."""

        session = obligation.session
        if (
            session is None
            or self._session_manager.is_session_terminal(session)
            or obligation.close_requested
            or obligation.close_in_flight
        ):
            return None
        obligation.close_in_flight = True
        try:
            result = self._session_manager.close_session(session, reason)
        except Exception:
            logger.exception(
                "Exact Session close failed for activation %s",
                obligation.attempt.activation_id,
            )
            return None
        else:
            obligation.close_requested = result in {
                CloseRequestResult.ACCEPTED,
                CloseRequestResult.ALREADY_CLOSING,
                CloseRequestResult.ALREADY_TERMINAL,
            }
            return result
        finally:
            obligation.close_in_flight = False

    def _on_product_state_changed(self, _snapshot: object) -> None:
        if self._coordinator.shutdown_started:
            self._close_stage_admission()

    def _on_session_event(self, _event: object) -> None:
        self._refresh_cleanup_obligations()
        failed = self._failed_cleanup
        if failed is not None:
            self._finish_failed_cleanup_if_ready(failed)
        self._request_advance()

    def _on_current_session_changed(self, _session: object) -> None:
        self._refresh_cleanup_obligations()
        self._request_advance()

    def _on_playback_progress(self, *_args: object) -> None:
        self._refresh_cleanup_obligations()
        failed = self._failed_cleanup
        if failed is not None:
            self._finish_failed_cleanup_if_ready(failed)
        self._request_advance()

    def _pending_owned_speech_cleanup(
        self, activation_id: ActivationId
    ) -> _CleanupObligation | None:
        """Cleanup ownership does not depend on current Product authority."""

        obligation = self._cleanup_obligations.get(activation_id)
        if obligation is None or not obligation.speech_pending:
            return None
        return obligation

    def _on_speech_cleanup_progress(self, activation_id: ActivationId) -> None:
        """Record exact owned cleanup, then recheck any live Product waiter."""

        obligation = self._pending_owned_speech_cleanup(activation_id)
        if obligation is None:
            return
        failed = self._failed_cleanup
        failed_owner = bool(
            failed is not None and activation_id in failed.cleanup_activation_ids
        )
        reason = "activation_superseded"
        if failed_owner:
            reason = self._failed_cleanup_reason or "activation_failed"
        self._settle_speech_cleanup(
            obligation,
            reason=reason,
        )
        self._refresh_cleanup_obligations()
        if failed_owner and failed is not None:
            self._finish_failed_cleanup_if_ready(failed)
        operation = self._operation
        if (
            operation is not None
            and operation.stage is CharacterSwitchStage.STOPPING_OLD_WORK
            and activation_id in operation.cleanup_activation_ids
        ):
            self._request_advance()

    def _close_stage_admission(self) -> None:
        """Synchronously close target-work admission before shutdown publication."""

        if not self._stage_admission_open:
            return
        self._stage_admission_open = False
        self._begin_shutdown_cleanup()

    def _begin_shutdown_cleanup(self) -> None:
        if self._shutdown_cleanup_started:
            return
        self._shutdown_cleanup_started = True
        self._operation = None
        self._shutdown_sessions = [
            obligation.session
            for obligation in self._cleanup_obligations.values()
            if obligation.session is not None
        ]
        self.drive_shutdown_cleanup()

    def _settle_shutdown_obligation(
        self,
        obligation: _CleanupObligation,
    ) -> None:
        self._arm_cleanup_obligation(obligation)
        self._settle_chat_cleanup(obligation, reason="app_shutting_down")
        self._settle_speech_cleanup(obligation, reason="app_shutting_down")
