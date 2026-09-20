"""Cross-subsystem orchestration for one product character activation.

The coordinator remains the product authority, while the session manager and
the chat/speech owners retain their existing lifecycle responsibilities.  This
module only sequences their public barriers and keeps exact attempt/session
correlation across callback re-entry.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from PySide6.QtCore import QObject, Signal

from app.models.character_activation import (
    ActivationCleanupStatus,
    ActivationError,
    ActivationId,
    CharacterActivationPlan,
)
from app.models.character_session import CharacterSession, CharacterSessionState
from app.services.character_activation_coordinator import (
    ActivationAttempt,
    ActivationCommitOutcome,
    ActivationRequestResult,
    CharacterActivationCoordinator,
)
from app.services.character_session_manager import (
    CharacterSessionManager,
    CloseRequestResult,
    SessionBeginResult,
)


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
class _Predecessor:
    source: ActivationAttempt | None
    old_session_owner: ActivationAttempt | None
    old_session: CharacterSession | None
    cleanup_activation_ids: tuple[ActivationId, ...]


@dataclass(slots=True)
class _SwitchOperation:
    attempt: ActivationAttempt
    source: ActivationAttempt | None
    old_session_owner: ActivationAttempt | None
    old_session: CharacterSession | None
    cleanup_activation_ids: tuple[ActivationId, ...]
    stage: CharacterSwitchStage = CharacterSwitchStage.STOPPING_OLD_WORK
    target_session: CharacterSession | None = None
    old_work_invalidated: bool = False
    old_close_requested: bool = False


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
        self._chat_owner = chat_owner
        self._speech_owner = speech_owner
        self._playback_queue = playback_queue
        self._operation: _SwitchOperation | None = None
        self._failed_cleanup: _SwitchOperation | None = None
        self._failed_attempt: ActivationAttempt | None = None
        self._current_activation = coordinator.current
        self._current_session = self._correlate_initial_current()
        self._stage_history: list[CharacterSwitchSnapshot] = []
        self._advancing = False
        self._advance_pending = False
        self._shutdown_cleanup_started = False
        self._shutdown_sessions: list[CharacterSession] = []

        coordinator.state_changed.connect(self._on_product_state_changed)
        session_manager.session_event.connect(self._on_session_event)
        session_manager.current_session_changed.connect(
            self._on_current_session_changed
        )
        if playback_queue is not None:
            for signal_name in ("item_released", "item_terminal", "quiescence_changed"):
                signal = getattr(playback_queue, signal_name, None)
                if signal is not None and hasattr(signal, "connect"):
                    signal.connect(self._on_playback_progress)

    @property
    def operation(self) -> CharacterSwitchSnapshot | None:
        operation = self._operation
        return self._snapshot(operation) if operation is not None else None

    @property
    def stage_history(self) -> tuple[CharacterSwitchSnapshot, ...]:
        return tuple(self._stage_history)

    def activate(self, plan: CharacterActivationPlan) -> ActivationRequestResult:
        """Accept the latest valid plan and start or retarget orchestration."""

        predecessor = self._capture_predecessor()
        result = self._coordinator.accept(
            plan,
            stage=CharacterSwitchStage.STOPPING_OLD_WORK.value,
        )
        return self._start_accepted(result, predecessor)

    def reactivate(self, plan: CharacterActivationPlan) -> ActivationRequestResult:
        """Explicitly replace even the same current target with a fresh attempt."""

        predecessor = self._capture_predecessor()
        result = self._coordinator.reactivate(
            plan,
            stage=CharacterSwitchStage.STOPPING_OLD_WORK.value,
        )
        return self._start_accepted(result, predecessor)

    def retry(self, failed_attempt: ActivationAttempt) -> ActivationRequestResult:
        """Retry a visible failure with a fresh activation and Runtime barrier."""

        predecessor = self._capture_predecessor()
        result = self._coordinator.retry(
            failed_attempt,
            stage=CharacterSwitchStage.STOPPING_OLD_WORK.value,
        )
        return self._start_accepted(result, predecessor)

    def _start_accepted(
        self,
        result: ActivationRequestResult,
        predecessor: _Predecessor,
    ) -> ActivationRequestResult:
        attempt = result.attempt
        if attempt is None or not self._coordinator.can_start_activation(attempt):
            return result

        operation = _SwitchOperation(
            attempt=attempt,
            source=predecessor.source,
            old_session_owner=predecessor.old_session_owner,
            old_session=predecessor.old_session,
            cleanup_activation_ids=predecessor.cleanup_activation_ids,
        )
        self._operation = operation
        self._failed_cleanup = None
        self._failed_attempt = None
        self._record_stage(operation)
        self._request_advance()
        return result

    def _capture_predecessor(self) -> _Predecessor:
        existing = self._operation
        failed = self._failed_cleanup
        source = (
            self._coordinator.desired
            or self._coordinator.current
            or self._failed_attempt
        )
        old_owner: ActivationAttempt | None = None
        old_session: CharacterSession | None = None

        if existing is not None:
            if self._session_requires_barrier(existing.target_session):
                old_owner = existing.attempt
                old_session = existing.target_session
            elif self._session_requires_barrier(existing.old_session):
                old_owner = existing.old_session_owner
                old_session = existing.old_session
        if old_session is None and failed is not None:
            if self._session_requires_barrier(failed.target_session):
                old_owner = failed.attempt
                old_session = failed.target_session
            elif self._session_requires_barrier(failed.old_session):
                old_owner = failed.old_session_owner
                old_session = failed.old_session
        if old_session is None and self._session_requires_barrier(
            self._current_session
        ):
            old_owner = self._current_activation
            old_session = self._current_session

        activation_ids: list[ActivationId] = []
        for attempt in (source, old_owner):
            if attempt is not None and attempt.activation_id not in activation_ids:
                activation_ids.append(attempt.activation_id)
        return _Predecessor(
            source=source,
            old_session_owner=old_owner,
            old_session=old_session,
            cleanup_activation_ids=tuple(activation_ids),
        )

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
            session = operation.old_session
            if session is not None and not self._session_manager.is_session_terminal(
                session
            ):
                return False
            return self._set_stage(
                operation,
                CharacterSwitchStage.WAITING_OLD_RUNTIME_RETIREMENT,
            )
        if stage is CharacterSwitchStage.WAITING_OLD_RUNTIME_RETIREMENT:
            session = operation.old_session
            if (
                session is not None
                and not self._session_manager.runtime_retirement_complete(session)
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
        if operation.old_work_invalidated:
            return self._after_old_work_invalidated(operation)

        for activation_id in operation.cleanup_activation_ids:
            if self._chat_owner is not None:
                self._chat_owner.cancel_chat_requests_for_activation(
                    activation_id,
                    reason="activation_superseded",
                )
                if not self._owns(operation):
                    return False
            if self._speech_owner is not None:
                self._speech_owner.invalidate_activation(
                    activation_id,
                    reason="activation_superseded",
                )
                if not self._owns(operation):
                    return False

        operation.old_work_invalidated = True
        return self._after_old_work_invalidated(operation)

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
        session = operation.old_session
        if session is None:
            return self._set_stage(
                operation,
                CharacterSwitchStage.WAITING_OLD_SESSION_TERMINAL,
            )
        if not operation.old_close_requested:
            operation.old_close_requested = True
            close_result = self._session_manager.close_session(
                session,
                "character_switch",
            )
            if not self._owns(operation):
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
        if not self._owns(operation):
            self._close_stale_session(session)
            return False
        operation.target_session = session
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
        if not self._session_manager.session_readiness(session):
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
        elif session is None or not self._session_manager.session_readiness(session):
            return self._set_stage(
                operation,
                CharacterSwitchStage.WAITING_TARGET_READY,
            )
        if not self._owns(operation) or self._coordinator.shutdown_started:
            return False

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

    def _report_failure(
        self,
        operation: _SwitchOperation,
        error: ActivationError,
    ) -> None:
        if not self._owns(operation):
            self._close_stale_session(operation.target_session)
            return
        session = self._cleanup_session(operation)
        cleanup_status = self._cleanup_status(session)
        self._operation = None
        self._failed_attempt = operation.attempt
        self._failed_cleanup = (
            operation
            if session is not None
            and cleanup_status is not ActivationCleanupStatus.COMPLETE
            else None
        )
        reported = self._coordinator.report_failure(
            operation.attempt,
            error,
            cleanup_status=cleanup_status,
        )
        if not reported:
            self._close_stale_session(session)
            return
        if (
            session is not None
            and not self._session_manager.is_session_terminal(session)
        ):
            self._session_manager.close_session(
                session,
                "session_initialization_failed",
            )
        self._finish_failed_cleanup_if_ready(operation)

    def _report_committed_bind_failure(self, operation: _SwitchOperation) -> None:
        session = operation.target_session
        cleanup_status = self._cleanup_status(session)
        self._failed_attempt = operation.attempt
        self._failed_cleanup = (
            operation
            if session is not None
            and cleanup_status is not ActivationCleanupStatus.COMPLETE
            else None
        )
        reported = self._coordinator.report_failure(
            operation.attempt,
            ActivationError(
                code="chat_activation_bind_failed",
                stage=CharacterSwitchStage.COMMITTING_TARGET.value,
                message="chat owner rejected the committed activation",
            ),
            cleanup_status=cleanup_status,
        )
        if reported:
            self._current_activation = None
            self._current_session = None
            if session is not None and not self._session_manager.is_session_terminal(
                session
            ):
                self._session_manager.close_session(
                    session,
                    "session_initialization_failed",
                )
            self._finish_failed_cleanup_if_ready(operation)

    def _finish_failed_cleanup_if_ready(self, operation: _SwitchOperation) -> None:
        if self._failed_cleanup is not operation:
            return
        session = self._cleanup_session(operation)
        if session is None or not self._session_manager.runtime_retirement_complete(
            session
        ):
            return
        self._coordinator.update_cleanup_status(
            operation.attempt,
            ActivationCleanupStatus.COMPLETE,
        )
        if self._failed_cleanup is operation:
            self._failed_cleanup = None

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

    @staticmethod
    def _snapshot(operation: _SwitchOperation) -> CharacterSwitchSnapshot:
        return CharacterSwitchSnapshot(
            activation_id=operation.attempt.activation_id,
            source_activation_id=(
                operation.source.activation_id
                if operation.source is not None
                else None
            ),
            old_session_activation_id=(
                operation.old_session_owner.activation_id
                if operation.old_session_owner is not None
                else None
            ),
            old_session_id=(
                operation.old_session.character_session_id
                if operation.old_session is not None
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
            self._operation is operation
            and self._coordinator.can_start_activation(operation.attempt)
            and not self._coordinator.shutdown_started
        )

    def _session_requires_barrier(self, session: CharacterSession | None) -> bool:
        return bool(
            session is not None
            and not self._session_manager.runtime_retirement_complete(session)
        )

    def _cleanup_status(
        self,
        session: CharacterSession | None,
    ) -> ActivationCleanupStatus:
        if session is None:
            return ActivationCleanupStatus.NOT_REQUIRED
        if self._session_manager.runtime_retirement_complete(session):
            return ActivationCleanupStatus.COMPLETE
        return ActivationCleanupStatus.PENDING

    def _cleanup_session(
        self,
        operation: _SwitchOperation,
    ) -> CharacterSession | None:
        if self._session_requires_barrier(operation.target_session):
            return operation.target_session
        if self._session_requires_barrier(operation.old_session):
            return operation.old_session
        return operation.target_session or operation.old_session

    def _old_playback_responsibility_exists(
        self,
        operation: _SwitchOperation,
    ) -> bool:
        queue = self._playback_queue
        if queue is None or not operation.cleanup_activation_ids:
            return False
        target_ids = frozenset(operation.cleanup_activation_ids)
        current = getattr(queue, "current", None)
        pending = tuple(getattr(queue, "pending", ()))
        return any(
            self._playback_activation_id(item) in target_ids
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
        return session

    def _close_stale_session(self, session: CharacterSession | None) -> None:
        if session is None or self._session_manager.is_session_terminal(session):
            return
        self._session_manager.close_session(session, "character_switch")

    def _on_product_state_changed(self, _snapshot: object) -> None:
        if self._coordinator.shutdown_started:
            self._begin_shutdown_cleanup()

    def _on_session_event(self, _event: object) -> None:
        failed = self._failed_cleanup
        if failed is not None:
            self._finish_failed_cleanup_if_ready(failed)
        self._request_advance()

    def _on_current_session_changed(self, _session: object) -> None:
        self._request_advance()

    def _on_playback_progress(self, *_args: object) -> None:
        self._request_advance()

    def _begin_shutdown_cleanup(self) -> None:
        if self._shutdown_cleanup_started:
            return
        self._shutdown_cleanup_started = True
        operation = self._operation
        failed = self._failed_cleanup
        attempts: list[ActivationAttempt] = []
        sessions: list[CharacterSession] = []
        for attempt in (
            operation.attempt if operation is not None else None,
            operation.source if operation is not None else None,
            self._current_activation,
        ):
            if attempt is not None and attempt not in attempts:
                attempts.append(attempt)
        for session in (
            operation.target_session if operation is not None else None,
            operation.old_session if operation is not None else None,
            failed.target_session if failed is not None else None,
            self._current_session,
        ):
            if session is not None and session not in sessions:
                sessions.append(session)
        self._operation = None
        self._shutdown_sessions = sessions
        for attempt in attempts:
            if self._chat_owner is not None:
                self._chat_owner.cancel_chat_requests_for_activation(
                    attempt.activation_id,
                    reason="app_shutting_down",
                )
            if self._speech_owner is not None:
                self._speech_owner.invalidate_activation(
                    attempt.activation_id,
                    reason="app_shutting_down",
                )
        for session in sessions:
            self._close_stale_session(session)
