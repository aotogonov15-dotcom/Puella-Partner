"""Product authority for character activation attempts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

from PySide6.QtCore import QObject, Signal

from app.models.character_activation import (
    ActiveSnapshot,
    ActivatingSnapshot,
    ActivationCleanupStatus,
    ActivationError,
    ActivationFailure,
    ActivationId,
    ActivationOperation,
    ActivationTarget,
    CharacterActivationPlan,
    CharacterDisplay,
    ExactActivationAdmission,
    ExactVoiceStartAuthority,
    FailedSnapshot,
    NoCharacterSnapshot,
    ProductActivationSnapshot,
    ShuttingDownSnapshot,
    TextOnlySnapshot,
)
from app.models.product_speech_start import ProductSpeechStartGate


class _ActivationAuthority:
    """One-way product authority, separate from work admission."""

    __slots__ = ("_valid",)

    def __init__(self) -> None:
        self._valid = True

    @property
    def valid(self) -> bool:
        return self._valid

    def invalidate(self) -> None:
        self._valid = False


@dataclass(frozen=True, slots=True, eq=False)
class ActivationAttempt:
    """One accepted plan with authority that can only be invalidated."""

    activation_id: ActivationId
    plan: CharacterActivationPlan
    _authority: _ActivationAuthority = field(
        default_factory=_ActivationAuthority,
        init=False,
        repr=False,
        compare=False,
    )
    admission: ExactActivationAdmission = field(init=False, repr=False, compare=False)
    voice_authority: ExactVoiceStartAuthority = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "admission",
            ExactActivationAdmission(self.activation_id),
        )
        object.__setattr__(
            self,
            "voice_authority",
            ExactVoiceStartAuthority(
                self.activation_id,
                self.admission,
                permits_voice=not self.plan.is_text_only,
            ),
        )

    @property
    def has_authority(self) -> bool:
        return self._authority.valid

    @property
    def admits_new_work(self) -> bool:
        """Whether exact-attempt admission remains irreversibly open."""

        return self.admission.is_open

    def _open_work_admission(self) -> None:
        if not self._authority.valid:
            raise RuntimeError("invalid activation cannot admit new work")
        self.admission.open(self.activation_id)

    def _invalidate_authority(self) -> None:
        # Admission closure is the first irreversible fact.  Cancellation and
        # callback-capable cleanup always happen after this method returns.
        self.admission.close(self.activation_id)
        self.voice_authority.close()
        self._authority.invalidate()


class ActivationRequestOutcome(str, Enum):
    ACCEPTED = "accepted"
    NO_OP = "no_op"
    REJECTED = "rejected"


class ActivationRequestReason(str, Enum):
    ACCEPTED = "accepted"
    SAME_CURRENT = "same_current"
    SAME_DESIRED = "same_desired"
    SHUTDOWN_STARTED = "shutdown_started"
    RETRY_REQUIRED = "retry_required"
    FAILURE_NOT_CURRENT = "failure_not_current"


@dataclass(frozen=True, slots=True)
class ActivationRequestResult:
    outcome: ActivationRequestOutcome
    reason: ActivationRequestReason
    attempt: ActivationAttempt | None


class ActivationCommitOutcome(str, Enum):
    COMMITTED = "committed"
    REJECTED = "rejected"


class ActivationCommitReason(str, Enum):
    COMMITTED = "committed"
    SHUTDOWN_STARTED = "shutdown_started"
    STALE_OR_INVALID = "stale_or_invalid"


@dataclass(frozen=True, slots=True)
class ActivationCommitResult:
    outcome: ActivationCommitOutcome
    reason: ActivationCommitReason


class CharacterActivationCoordinator(QObject):
    """Own the accepted, committed, and invalidated product activation facts."""

    state_changed = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._shutdown_started = False
        self.speech_start_gate = ProductSpeechStartGate()
        self._desired: ActivationAttempt | None = None
        self._current: ActivationAttempt | None = None
        self._operation: ActivationOperation | None = None
        self._failure: ActivationFailure | None = None
        self._failed_attempt: ActivationAttempt | None = None
        self._cleanup_status: ActivationCleanupStatus | None = None
        self._from_display: CharacterDisplay | None = None
        self._snapshot_dispatch_active = False
        self._snapshot_dispatch_pending = False
        self._shutdown_admission_closers: list[Callable[[], object]] = []
        self._shutdown_transition_active = False
        self._shutdown_closers_started = False
        self._work_admission_preparer: Callable[[ActivationAttempt], object] | None = (
            None
        )
        self._failure_handoff: (
            Callable[
                [ActivationAttempt, ActivationError, ActivationCleanupStatus],
                ActivationCleanupStatus | None,
            ]
            | None
        ) = None
        self._failure_cleanup_drain: (
            Callable[[ActivationAttempt], ActivationCleanupStatus | None] | None
        ) = None

    @property
    def shutdown_started(self) -> bool:
        return self._shutdown_started

    @property
    def desired(self) -> ActivationAttempt | None:
        return self._desired

    @property
    def current(self) -> ActivationAttempt | None:
        return self._current

    @property
    def operation(self) -> ActivationOperation | None:
        return self._operation

    @property
    def failure(self) -> ActivationFailure | None:
        return self._failure

    @property
    def cleanup_status(self) -> ActivationCleanupStatus | None:
        return self._cleanup_status

    @property
    def from_display(self) -> CharacterDisplay | None:
        return self._from_display

    @property
    def snapshot(self) -> ProductActivationSnapshot:
        if self._shutdown_started:
            return ShuttingDownSnapshot()
        if self._desired is not None:
            operation = self._operation
            if operation is None:  # pragma: no cover - internal invariant
                raise RuntimeError("desired activation has no operation")
            return ActivatingSnapshot(
                target=operation.target,
                stage=operation.stage,
                from_display=self._from_display,
            )
        if self._current is not None:
            target = self._target(self._current)
            if self._current.plan.is_text_only:
                return TextOnlySnapshot(character=target)
            return ActiveSnapshot(character=target)
        if self._failure is not None:
            cleanup_status = self._cleanup_status
            if cleanup_status is None:  # pragma: no cover - internal invariant
                raise RuntimeError("activation failure has no cleanup status")
            return FailedSnapshot(
                failure=self._failure,
                cleanup_status=cleanup_status,
                from_display=self._from_display,
            )
        return NoCharacterSnapshot()

    def has_authority(self, attempt: ActivationAttempt) -> bool:
        """Return whether this exact attempt still owns product authority."""

        return attempt.has_authority and (
            attempt is self._desired or attempt is self._current
        )

    def can_start_work(self, attempt: ActivationAttempt) -> bool:
        """Authorize new work only for this exact admitted product attempt."""

        return (
            not self._shutdown_started
            and attempt.admits_new_work
            and self.has_authority(attempt)
            and self._failure is None
        )

    def can_start_speech(self, attempt: ActivationAttempt) -> bool:
        """Observe the protected published Product Speech readiness fact."""

        return bool(
            attempt is self._current
            and self.can_start_work(attempt)
            and self.speech_start_gate.snapshot_for_draft(attempt) is not None
        )

    def can_start_activation(self, attempt: ActivationAttempt) -> bool:
        """Authorize later lifecycle start work without starting it here."""

        return attempt is self._desired and self.can_start_work(attempt)

    def accept(
        self,
        plan: CharacterActivationPlan,
        *,
        stage: str = "accepted",
    ) -> ActivationRequestResult:
        """Accept a selection, or deterministically deduplicate the same target."""

        self._validate_stage(stage)
        if self._shutdown_started:
            return self._request_rejected(ActivationRequestReason.SHUTDOWN_STARTED)
        if (
            self._current is not None
            and self._current.plan.character_id == plan.character_id
        ):
            return ActivationRequestResult(
                ActivationRequestOutcome.NO_OP,
                ActivationRequestReason.SAME_CURRENT,
                self._current,
            )
        if (
            self._desired is not None
            and self._desired.plan.character_id == plan.character_id
        ):
            return ActivationRequestResult(
                ActivationRequestOutcome.NO_OP,
                ActivationRequestReason.SAME_DESIRED,
                self._desired,
            )
        if (
            self._failed_attempt is not None
            and self._failed_attempt.plan.character_id == plan.character_id
        ):
            return self._request_rejected(ActivationRequestReason.RETRY_REQUIRED)
        return self._accept_new(plan, stage=stage)

    def reactivate(
        self,
        plan: CharacterActivationPlan,
        *,
        stage: str = "accepted",
    ) -> ActivationRequestResult:
        """Explicitly accept a fresh attempt even when the target is unchanged."""

        self._validate_stage(stage)
        if self._shutdown_started:
            return self._request_rejected(ActivationRequestReason.SHUTDOWN_STARTED)
        return self._accept_new(plan, stage=stage)

    def retry(
        self,
        failed_attempt: ActivationAttempt,
        *,
        stage: str = "accepted",
    ) -> ActivationRequestResult:
        """Retry only the currently visible failed attempt with a fresh identity."""

        self._validate_stage(stage)
        if self._shutdown_started:
            return self._request_rejected(ActivationRequestReason.SHUTDOWN_STARTED)
        if (
            failed_attempt is not self._failed_attempt
            or self._failure is None
            or self._failure.activation_id != failed_attempt.activation_id
        ):
            return self._request_rejected(
                ActivationRequestReason.FAILURE_NOT_CURRENT
            )
        return self._accept_new(failed_attempt.plan, stage=stage)

    def update_stage(self, attempt: ActivationAttempt, stage: str) -> bool:
        """Publish progress only for the still-authoritative desired attempt."""

        self._validate_stage(stage)
        if not self.can_start_activation(attempt):
            return False
        operation = self._operation
        if operation is None:  # pragma: no cover - internal invariant
            return False
        if operation.stage == stage:
            return True
        self._operation = ActivationOperation(operation.target, stage)
        self._emit_snapshot()
        return True

    def commit(self, attempt: ActivationAttempt) -> ActivationCommitResult:
        """Commit an externally validated desired attempt as product-current."""

        if self._shutdown_started:
            return ActivationCommitResult(
                ActivationCommitOutcome.REJECTED,
                ActivationCommitReason.SHUTDOWN_STARTED,
            )
        if not self.can_start_activation(attempt):
            return ActivationCommitResult(
                ActivationCommitOutcome.REJECTED,
                ActivationCommitReason.STALE_OR_INVALID,
            )

        with self.speech_start_gate.lock:
            with attempt.admission._scoped_start_guard(
                attempt.activation_id
            ) as open_admission:
                if (
                    self._shutdown_started
                    or self._desired is not attempt
                    or not open_admission
                ):
                    return ActivationCommitResult(
                        ActivationCommitOutcome.REJECTED,
                        ActivationCommitReason.STALE_OR_INVALID,
                    )
                self._current = attempt
                self._desired = None
                self._operation = None
                self._failure = None
                self._failed_attempt = None
                self._cleanup_status = None
                self._from_display = None
                self.speech_start_gate.set_current(attempt)
        self._emit_snapshot()
        return ActivationCommitResult(
            ActivationCommitOutcome.COMMITTED,
            ActivationCommitReason.COMMITTED,
        )

    def report_failure(
        self,
        attempt: ActivationAttempt,
        error: ActivationError,
        *,
        cleanup_status: ActivationCleanupStatus,
    ) -> bool:
        """Commit one exact failure and synchronously hand off owned cleanup.

        Exact new-work admission is closed before the lifecycle owner or any
        public subscriber can run.  The lifecycle handoff is deliberately
        separate from cleanup execution: its callback may settle synchronously
        or retain the already-registered exact obligation behind physical
        barriers.
        """

        if self._shutdown_started or not self.has_authority(attempt):
            return False

        target = self._target(attempt)
        failure = ActivationFailure(target=target, error=error)
        with self.speech_start_gate.lock:
            if self._shutdown_started or not self.has_authority(attempt):
                return False
            attempt._invalidate_authority()
            self.speech_start_gate.revoke_attempt(attempt)
            if attempt is self._desired:
                self._desired = None
            if attempt is self._current:
                self._current = None
            self._operation = None
            self._failure = failure
            self._failed_attempt = attempt
            self._cleanup_status = cleanup_status
        handoff = self._failure_handoff
        if handoff is not None:
            handed_off_status = handoff(attempt, error, cleanup_status)
            if (
                handed_off_status is not None
                and self._failed_attempt is attempt
                and self._failure is failure
            ):
                self._cleanup_status = handed_off_status
        self._emit_snapshot()
        drain = self._failure_cleanup_drain
        if drain is not None:
            drained_status = drain(attempt)
            if drained_status is not None:
                self.update_cleanup_status(attempt, drained_status)
        return True

    def update_cleanup_status(
        self,
        failed_attempt: ActivationAttempt,
        cleanup_status: ActivationCleanupStatus,
    ) -> bool:
        """Record cleanup progress without taking ownership of cleanup work."""

        if (
            self._shutdown_started
            or failed_attempt is not self._failed_attempt
            or self._failure is None
        ):
            return False
        if self._cleanup_status is cleanup_status:
            return True
        self._cleanup_status = cleanup_status
        self._emit_snapshot()
        return True

    def begin_shutdown(self) -> bool:
        """Latch shutdown and invalidate every product activation authority."""

        if not self._shutdown_started and not self.latch_shutdown():
            return False
        with self.speech_start_gate.lock:
            if not self._shutdown_started or self._shutdown_closers_started:
                return False
            self._shutdown_closers_started = True

        try:
            for close_admission in tuple(self._shutdown_admission_closers):
                try:
                    close_admission()
                except Exception:
                    # One integration must never prevent shutdown publication.
                    continue
        finally:
            self._shutdown_transition_active = False
        self._emit_snapshot()
        return True

    def latch_shutdown(self) -> bool:
        """Commit existing Product shutdown facts without invoking callbacks.

        AppClose may compose this with its DRAINING latch under the shared
        Speech start gate; begin_shutdown later runs the registered closers.
        """

        # Commit the product shutdown facts without crossing a callback-capable
        # boundary. Admission and old authority must already be irreversible
        # when an execution-layer closer re-enters this coordinator.
        with self.speech_start_gate.lock:
            if self._shutdown_started or self._shutdown_transition_active:
                return False
            self._shutdown_transition_active = True
            self._shutdown_started = True
            self.speech_start_gate.shutdown()
            self._invalidate(self._desired)
            self._invalidate(self._current)
            self._desired = None
            self._current = None
            self._operation = None
        return True

    def register_shutdown_admission_closer(
        self,
        close_admission: Callable[[], object],
    ) -> bool:
        """Register a narrow pre-publication closer for an execution boundary."""

        with self.speech_start_gate.lock:
            if close_admission in self._shutdown_admission_closers:
                return True
            if not self._shutdown_started and not self._shutdown_transition_active:
                self._shutdown_admission_closers.append(close_admission)
                return True
        # A concurrent latch must release G before a callback-capable closer
        # can run, even when registration itself arrived during shutdown.
        close_admission()
        return False

    def register_work_admission_preparer(
        self,
        prepare: Callable[[ActivationAttempt], object],
    ) -> None:
        """Install the sole callback-free cleanup-coverage preparation hook.

        The hook runs for a fresh exact attempt before either work admission or
        product authority can become observable.  It must not emit callbacks.
        """

        existing = self._work_admission_preparer
        if existing == prepare:
            return
        if existing is not None:
            raise RuntimeError("work admission preparer is already registered")
        self._work_admission_preparer = prepare

    def register_failure_handoff(
        self,
        handoff: Callable[
            [ActivationAttempt, ActivationError, ActivationCleanupStatus],
            ActivationCleanupStatus | None,
        ],
        drain: Callable[[ActivationAttempt], ActivationCleanupStatus | None],
    ) -> None:
        """Install the sole exact failure-to-cleanup lifecycle handoff."""

        existing = self._failure_handoff
        if existing == handoff:
            return
        if existing is not None:
            raise RuntimeError("failure cleanup handoff is already registered")
        self._failure_handoff = handoff
        self._failure_cleanup_drain = drain

    def _accept_new(
        self,
        plan: CharacterActivationPlan,
        *,
        stage: str,
    ) -> ActivationRequestResult:
        attempt = ActivationAttempt(ActivationId.create(), plan)
        attempt.voice_authority._bind_start_gate(self.speech_start_gate)
        attempt.voice_authority.bind_current(lambda: self._current is attempt)
        target = self._target(attempt)
        from_display = self._from_display
        if self._current is not None:
            from_display = CharacterDisplay(
                character_id=self._current.plan.character_id,
                display_name=self._current.plan.display_name,
            )

        prepare = self._work_admission_preparer
        if prepare is not None:
            prepare(attempt)
        with self.speech_start_gate.lock:
            if self._shutdown_started:
                return self._request_rejected(
                    ActivationRequestReason.SHUTDOWN_STARTED
                )
            self._invalidate(self._desired)
            self._invalidate(self._current)
            self.speech_start_gate.set_current(None)
            self._current = None
            attempt._open_work_admission()
            self._desired = attempt
            self.speech_start_gate.set_candidate(attempt)
            self._operation = ActivationOperation(target=target, stage=stage)
            self._failure = None
            self._failed_attempt = None
            self._cleanup_status = None
            self._from_display = from_display
        self._emit_snapshot()
        return ActivationRequestResult(
            ActivationRequestOutcome.ACCEPTED,
            ActivationRequestReason.ACCEPTED,
            attempt,
        )

    @staticmethod
    def _invalidate(attempt: ActivationAttempt | None) -> None:
        if attempt is not None:
            attempt._invalidate_authority()

    @staticmethod
    def _target(attempt: ActivationAttempt) -> ActivationTarget:
        return ActivationTarget(
            activation_id=attempt.activation_id,
            character_id=attempt.plan.character_id,
            display_name=attempt.plan.display_name,
        )

    @staticmethod
    def _validate_stage(stage: str) -> None:
        if not isinstance(stage, str) or not stage.strip():
            raise ValueError("activation stage must not be empty")

    @staticmethod
    def _request_rejected(
        reason: ActivationRequestReason,
    ) -> ActivationRequestResult:
        return ActivationRequestResult(
            ActivationRequestOutcome.REJECTED,
            reason,
            None,
        )

    def _emit_snapshot(self) -> None:
        # All authoritative facts are coherent before callback-capable delivery.
        # Callers must re-check has_authority/can_start_activation afterward.
        if self._snapshot_dispatch_active:
            self._snapshot_dispatch_pending = True
            return

        self._snapshot_dispatch_active = True
        try:
            while True:
                self._snapshot_dispatch_pending = False
                emitted_snapshot = self.snapshot
                self.state_changed.emit(emitted_snapshot)
                if (
                    not self._snapshot_dispatch_pending
                    and self.snapshot == emitted_snapshot
                ):
                    break
        finally:
            self._snapshot_dispatch_pending = False
            self._snapshot_dispatch_active = False
