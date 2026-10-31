"""Partner-side owner of the current character session lifecycle."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import time
from typing import TYPE_CHECKING, Callable
from uuid import uuid4
from weakref import WeakKeyDictionary, WeakSet, WeakValueDictionary

from PySide6.QtCore import QObject, QTimer, Signal

from app.models.character_activation import CharacterActivationPlan
from app.models.character_profile import CharacterProfile
from app.models.character_session import (
    CharacterPreloadAttemptPhase,
    CharacterSession,
    CharacterSessionFailure,
    CharacterSessionSpec,
    CharacterSessionState,
    ResolvedCharacterLora,
)
from app.services.tts_service import (
    ActivationOwnedTtsRequestContext,
    EXPLICIT_CHARACTER_SESSION_MODE,
    EXPLICIT_CHARACTER_SESSION_PROTOCOL_VERSION,
    PreparedVoiceBinding,
    REQUIRED_CHARACTER_SESSION_CAPABILITIES,
    TtsCharacterClaimCancellation,
    TtsCharacterClaimFailure,
    TtsCharacterClaimResult,
    TtsCharacterVoice,
    TtsPreloadCancellation,
    TtsPreloadCompletionReceipt,
    TtsPreloadFailure,
    TtsPreloadPhysicalState,
    TtsPreloadResult,
    TtsPreloadWorkerMaterialized,
    TtsPrepareCancellation,
    TtsPrepareFailure,
    TtsPrepareResult,
    TtsPreparedVoiceBindingInvalidated,
    TtsRuntimeLost,
    TtsRuntimeRetired,
    TtsService,
    VoiceReferenceSnapshot,
)
from app.services.voice_profile_loader import (
    AssetPathError,
    VoiceProfileError,
    VoiceProfileLoader,
)

if TYPE_CHECKING:
    from app.services.character_activation_coordinator import ActivationAttempt


@dataclass(frozen=True)
class CharacterSessionEvent:
    character_session_id: str
    character_id: str
    stage: str


class CharacterSessionInitializationError(Exception):
    """Raised when product configuration cannot produce a session spec."""


class SessionBeginResult(str, Enum):
    STARTED = "started"
    ALREADY_STARTED = "already_started"
    STALE_TARGET = "stale_target"
    INVALID_STATE = "invalid_state"


class CloseRequestResult(str, Enum):
    """Synchronous close request outcome, never a completion indication."""

    ACCEPTED = "accepted"
    ALREADY_CLOSING = "already_closing"
    IN_PROGRESS = "in_progress"
    ALREADY_TERMINAL = "already_terminal"
    STALE_TARGET = "stale_target"


class CharacterSessionManager(QObject):
    """Correlate profile resolution and one explicit TTS Runtime session."""

    session_event = Signal(object)
    current_session_changed = Signal(object)

    def __init__(
        self,
        tts_service: TtsService,
        *,
        voice_profile_loader: VoiceProfileLoader | None = None,
        legacy_project_root: Path | str | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._tts_service = tts_service
        self._voice_profiles = voice_profile_loader or VoiceProfileLoader()
        self._legacy_project_root = Path(
            legacy_project_root or Path(__file__).resolve().parents[2]
        ).resolve(strict=False)
        self._current: CharacterSession | None = None
        self._product_speech_start_gate = None
        self._sessions: WeakValueDictionary[str, CharacterSession] = (
            WeakValueDictionary()
        )
        self._work_admissions: WeakKeyDictionary[
            CharacterSession,
            tuple[
                ActivationAttempt,
                Callable[[ActivationAttempt], bool] | None,
            ],
        ] = WeakKeyDictionary()
        self._failure_handoffs: WeakKeyDictionary[
            CharacterSession,
            Callable[
                [ActivationAttempt, CharacterSession, CharacterSessionFailure],
                bool,
            ],
        ] = WeakKeyDictionary()
        self._failure_handed_off: WeakSet[CharacterSession] = WeakSet()
        self._preload_completion_receipts: WeakKeyDictionary[
            CharacterSession, TtsPreloadCompletionReceipt
        ] = WeakKeyDictionary()
        self._initialization_timer=QTimer(self)
        self._initialization_timer.setInterval(100)
        self._initialization_timer.timeout.connect(self._observe_initialization)
        progress=getattr(tts_service,'startup_progress',None)
        if progress is not None:progress.connect(self._on_startup_progress)

        tts_service.preload_succeeded.connect(self._on_preload_succeeded)
        tts_service.preload_failed.connect(self._on_preload_failed)
        tts_service.preload_cancelled.connect(self._on_preload_cancelled)
        tts_service.preload_worker_materialized.connect(
            self._on_preload_worker_materialized
        )
        tts_service.character_claim_succeeded.connect(self._on_claim_succeeded)
        tts_service.character_claim_failed.connect(self._on_claim_failed)
        tts_service.character_claim_cancelled.connect(self._on_claim_cancelled)
        tts_service.prepare_succeeded.connect(self._on_prepare_succeeded)
        tts_service.prepare_failed.connect(self._on_prepare_failed)
        tts_service.prepare_cancelled.connect(self._on_prepare_cancelled)
        tts_service.runtime_lost.connect(self._on_runtime_lost)
        tts_service.runtime_retired.connect(self._on_runtime_retired)
        tts_service.prepared_voice_binding_invalidated.connect(
            self._on_prepared_voice_binding_invalidated
        )
        tts_service.admission_closed.connect(self._on_service_admission_closed)
        tts_service.shutdown_started.connect(self._on_service_shutdown_started)

    def attach_product_speech_start_gate(self, gate: object) -> None:
        """Connect exact TTS source and Session publication to one start gate."""

        existing = self._product_speech_start_gate
        if existing is not None and existing is not gate:
            raise RuntimeError("Product Speech start gate is already attached")
        install = getattr(self._tts_service, "install_product_speech_start_gate", None)
        if not callable(install):
            return
        install(gate)
        self._product_speech_start_gate = gate
        gate.attach_session_source()
        session = self._current
        if session is not None:
            session._speech_start_gate = gate
            gate.bind_session(session)
            admission = self._work_admissions.get(session)
            binding = session.neutral_binding
            if (
                admission is not None
                and binding is not None
                and self.session_readiness(session)
            ):
                gate.publish_ready(admission[0], session, binding)

    @property
    def current_session(self) -> CharacterSession | None:
        return self._current

    @property
    def can_accept_speech(self) -> bool:
        session = self._current
        return session is not None and self.session_readiness(session)

    def resolve_activation(
        self,
        profile: CharacterProfile,
    ) -> CharacterActivationPlan:
        """Synchronously freeze product inputs without creating a Session.

        The returned C-C1 plan remains the single frozen product plan.  This
        manager later consumes only its TTS-specific resolved fields.
        """

        try:
            resolved_voice = None
            if profile.voice_profile_id is not None or (
                profile.voice is not None and profile.voice.enabled
            ):
                resolved_voice = self._resolve_voice(profile)
            resolved_lora = self._resolve_lora(profile)
            return CharacterActivationPlan.from_resolved_profile(
                profile,
                voice_profile=resolved_voice,
                character_lora=resolved_lora,
            )
        except (VoiceProfileError, AssetPathError, ValueError) as exc:
            raise CharacterSessionInitializationError(str(exc)) from exc

    def reserve_session(
        self,
        activation: CharacterActivationPlan,
    ) -> CharacterSession:
        """Reserve exact Session identity without callback-capable work."""

        current = self._current
        if current is not None and (
            not self.is_session_terminal(current)
            or not self.runtime_retirement_complete(current)
        ):
            raise RuntimeError(
                "the current character session must be terminal and its Runtime "
                "physically retired first"
            )
        resolved_voice = activation.voice_profile
        if resolved_voice is None:
            raise CharacterSessionInitializationError(
                "text-only activation does not require a character session"
            )
        from app.services.personal_local_trial import is_trial
        trial = getattr(self._tts_service, '_local_worker_launch', None)
        if is_trial(trial) and not trial.reserve_session(activation):
            raise CharacterSessionInitializationError('first trial Session attempt already consumed or denied')
        spec = CharacterSessionSpec.create(
            character_id=activation.character_id,
            voice_profile_id=resolved_voice.voice_profile_id,
            voice_profile_revision=resolved_voice.revision,
            neutral=resolved_voice.neutral,
            character_lora=activation.character_lora,
        )
        session = CharacterSession(spec)
        if is_trial(trial):trial.bind_session(session.character_session_id)
        self._sessions[session.character_session_id] = session
        gate = self._product_speech_start_gate
        if gate is not None:
            session._speech_start_gate = gate
            gate.bind_session(session)
        self._current = session
        return session

    def bind_work_admission(
        self,
        expected_session: CharacterSession,
        activation: ActivationAttempt,
        authorize: Callable[[ActivationAttempt], bool] | None = None,
    ) -> bool:
        """Bind one reserved Session to its exact activation admission."""

        if (
            not self._owns_session(expected_session)
            or expected_session is not self._current
            or expected_session.initialization_begun
            or expected_session.state is not CharacterSessionState.INITIALIZING
        ):
            return False
        voice = activation.plan.voice_profile
        if (
            voice is None
            or expected_session.spec.character_id != activation.plan.character_id
            or expected_session.spec.voice_profile_id != voice.voice_profile_id
            or expected_session.spec.voice_profile_revision != voice.revision
        ):
            return False
        self._work_admissions[expected_session] = (activation, authorize)
        if not self._work_admission_open(expected_session):
            return False
        activation.voice_authority.bind_readiness(
            lambda: self.session_readiness(expected_session)
        )
        return True

    def bind_failure_handoff(
        self,
        expected_session: CharacterSession,
        activation: ActivationAttempt,
        handoff: Callable[
            [ActivationAttempt, CharacterSession, CharacterSessionFailure],
            bool,
        ],
    ) -> bool:
        """Bind failure publication to the exact activation lifecycle owner."""

        admission = self._work_admissions.get(expected_session)
        if (
            not self._owns_session(expected_session)
            or expected_session is not self._current
            or admission is None
            or admission[0] is not activation
            or expected_session.initialization_begun
            or expected_session.state is not CharacterSessionState.INITIALIZING
        ):
            return False
        self._failure_handoffs[expected_session] = handoff
        return self._work_admission_open(expected_session)

    def begin_session(self, expected_session: CharacterSession) -> SessionBeginResult:
        """Begin callback-capable initialization for one reserved Session."""

        if (
            not self._owns_session(expected_session)
            or expected_session is not self._current
        ):
            return SessionBeginResult.STALE_TARGET
        if expected_session.state is not CharacterSessionState.INITIALIZING:
            return SessionBeginResult.INVALID_STATE
        if expected_session.initialization_begun:
            return SessionBeginResult.ALREADY_STARTED
        if not self._work_admission_open(expected_session):
            return SessionBeginResult.STALE_TARGET

        expected_session.mark_initialization_begun()
        if getattr(self._tts_service,'prepared_startup',False) is True:
            expected_session.initialization_started_at=time.monotonic()
            expected_session._initialization_authorized=self._tts_service.initialization_source_current
            try:
                expected_session.initialization_deadline=min(
                    expected_session.initialization_started_at+1200,
                    self._tts_service.initialization_deadline())
            except Exception:
                self._fail_without_runtime(expected_session,code='worker_not_admitted',stage='asset_preparation_failed',
                                           reason='initialization_window_unavailable',message='音声の起動条件を確認できません。')
                return SessionBeginResult.STARTED
            self._initialization_timer.start()
        self.current_session_changed.emit(expected_session)
        if not self._can_continue_initialization(expected_session):
            return SessionBeginResult.STARTED
        self._publish(expected_session, "session_created")
        if not self._can_continue_initialization(expected_session):
            return SessionBeginResult.STARTED

        spec = expected_session.spec
        if not spec.neutral.reference_audio.is_file():
            self._fail_without_runtime(
                expected_session,
                code="missing_reference",
                stage="profile_validation",
                reason="neutral_reference_not_file",
                message="neutral reference audioが見つかりません。",
            )
            return SessionBeginResult.STARTED
        if spec.character_lora is not None and not spec.character_lora.path.is_dir():
            self._fail_without_runtime(
                expected_session,
                code="invalid_character_voice",
                stage="profile_validation",
                reason="lora_path_not_directory",
                message="Character LoRA assetが見つかりません。",
            )
            return SessionBeginResult.STARTED

        request_id = f"preload-{uuid4().hex}"
        expected_session.preload_attempt_id = request_id
        expected_session.preload_attempt_phase = CharacterPreloadAttemptPhase.RESERVED
        expected_session.pending_preload_request_id = request_id
        expected_session.progress_stage = (
            'awaiting_asset_preparation' if expected_session.initialization_deadline is not None
            else 'base_preload_started')
        self._publish(expected_session, expected_session.progress_stage)
        if not self._owns_pending(
            expected_session, "pending_preload_request_id", request_id
        ) or not self._work_admission_open(expected_session):
            return SessionBeginResult.STARTED
        if not self._service_accepts_session_work():
            self._begin_service_unavailable_close(expected_session)
            return SessionBeginResult.STARTED
        # Ownership must exist before entering the callback-capable service call,
        # but SUBMITTING is deliberately not proof that TtsService accepted work.
        expected_session.preload_attempt_phase = (
            CharacterPreloadAttemptPhase.SUBMITTING
        )
        if not self._work_admission_open(expected_session):
            expected_session.preload_attempt_phase = (
                CharacterPreloadAttemptPhase.RESERVED
            )
            return SessionBeginResult.STARTED
        preload_kwargs: dict[str, object] = {
            "request_id": request_id,
            "character_session_id": expected_session.character_session_id,
        }
        admission = self._work_admissions.get(expected_session)
        if admission is not None:
            preload_kwargs["activation_context"] = (
                ActivationOwnedTtsRequestContext.capture(
                    admission[0],
                    operation_id=request_id,
                    character_session_id=expected_session.character_session_id,
                    initialization_deadline=expected_session.initialization_deadline,
                )
            )
        acceptance = self._tts_service.preload_character_session(**preload_kwargs)
        if acceptance.completion_receipt is not None:
            self._preload_completion_receipts[expected_session] = (
                acceptance.completion_receipt
            )
        if (
            acceptance.request_id == request_id
            and acceptance.physical_state
            is TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
        ):
            self._reconcile_conclusively_unallocated_submission(
                expected_session,
                request_id=request_id,
            )
            return SessionBeginResult.STARTED
        if (
            expected_session is not self._current
            or not self._owns_session(expected_session)
            or expected_session.preload_attempt_id != request_id
            or expected_session.preload_attempt_phase
            not in {
                CharacterPreloadAttemptPhase.SUBMITTING,
                CharacterPreloadAttemptPhase.MATERIALIZED,
            }
        ):
            return SessionBeginResult.STARTED
        if not acceptance.accepted:
            return SessionBeginResult.STARTED
        worker_generation = acceptance.worker_generation
        if worker_generation is None:
            worker_generation = self._preload_worker_generation(
                expected_session,
                request_id,
            )
        if worker_generation is not None:
            if expected_session.worker_generation not in {
                None,
                worker_generation,
            }:
                return SessionBeginResult.STARTED
            expected_session.worker_generation = worker_generation
            expected_session.preload_attempt_phase = (
                CharacterPreloadAttemptPhase.MATERIALIZED
            )
        elif (
            expected_session.preload_attempt_phase
            is CharacterPreloadAttemptPhase.SUBMITTING
        ):
            expected_session.preload_attempt_phase = (
                CharacterPreloadAttemptPhase.SUBMITTED
            )
        if expected_session.state is CharacterSessionState.CLOSING:
            self._retire_accepted_preload_after_reentrant_close(expected_session)
        elif (
            expected_session.state
            in {CharacterSessionState.CLOSED, CharacterSessionState.FAILED}
            and not expected_session.runtime_retirement_complete
            and worker_generation is not None
            and not self._tts_service.is_closing
        ):
            if self._tts_service.retire_runtime(
                (
                    "session_initialization_failed"
                    if expected_session.failure is not None
                    else "character_switch"
                ),
                worker_generation=worker_generation,
                character_session_id=expected_session.character_session_id,
            ):
                expected_session.mark_retirement_handed_off()
        return SessionBeginResult.STARTED

    def start_session(self, profile: CharacterProfile) -> CharacterSession:
        """Legacy callback-capable reserve-and-begin wrapper."""

        current = self._current
        if current is not None and current.state not in {
            CharacterSessionState.CLOSED,
            CharacterSessionState.FAILED,
        }:
            raise RuntimeError("the current character session must be closed first")
        activation = self.resolve_activation(profile)
        if activation.voice_profile is None:
            raise CharacterSessionInitializationError(
                "characterに有効なVoiceProfileがありません。"
            )
        session = self.reserve_session(activation)
        self.begin_session(session)
        return session

    def close_session(
        self,
        expected_session: CharacterSession,
        reason: str = "character_switch",
    ) -> CloseRequestResult:
        """Request close for an exact target; acceptance is not completion."""

        result, accepted = self._request_session_close(
            expected_session,
            reason,
        )
        if not accepted and result in {
            CloseRequestResult.ACCEPTED,
            CloseRequestResult.ALREADY_CLOSING,
        }:
            raise RuntimeError("Session retirement handoff was not accepted")
        return result

    def _request_session_close(
        self,
        expected_session: CharacterSession,
        reason: str,
        *, failure: CharacterSessionFailure | None = None,
    ) -> tuple[CloseRequestResult, bool]:
        if not self._owns_session(expected_session):
            return CloseRequestResult.STALE_TARGET, False
        if expected_session.state in {
            CharacterSessionState.CLOSED,
            CharacterSessionState.FAILED,
        }:
            return CloseRequestResult.ALREADY_TERMINAL, True
        if expected_session is not self._current:
            return CloseRequestResult.STALE_TARGET, False
        session = expected_session
        first_request = session.state is not CharacterSessionState.CLOSING
        if not first_request:
            if session.retirement_handoff_complete:
                return CloseRequestResult.ALREADY_CLOSING, True
            if session._retirement_handoff_in_flight:
                return CloseRequestResult.IN_PROGRESS, False
        else:
            worker_generation = session.worker_generation
            if (
                worker_generation is None
                and session.preload_attempt_id is not None
                and session.preload_attempt_phase
                is not CharacterPreloadAttemptPhase.RESERVED
            ):
                worker_generation = self._preload_worker_generation(
                    session,
                    session.preload_attempt_id,
                )
                if worker_generation is not None:
                    session.worker_generation = worker_generation
                    session.preload_attempt_phase = (
                        CharacterPreloadAttemptPhase.MATERIALIZED
                    )
            if worker_generation is not None and not self._tts_service.is_closing:
                self._tts_service.prepare_runtime_retirement(
                    reason,
                    worker_generation=worker_generation,
                    character_session_id=session.character_session_id,
                )
            if failure is not None:session.failure=failure
            session.begin_closing(terminal_state=CharacterSessionState.FAILED if failure is not None else CharacterSessionState.CLOSED)
        session._retirement_handoff_in_flight = True
        session._targeted_close_in_flight = True
        try:
            return self._finish_close_request(session, reason, first_request)
        finally:
            session._retirement_handoff_in_flight = False
            session._targeted_close_in_flight = False

    def _finish_close_request(
        self,
        session: CharacterSession,
        reason: str,
        first_request: bool,
    ) -> tuple[CloseRequestResult, bool]:
        if first_request:
            if session.failure is not None:self._publish(session,session.failure.stage)
            self._publish(session, "session_closing")
        result = (
            CloseRequestResult.ACCEPTED
            if first_request
            else CloseRequestResult.ALREADY_CLOSING
        )
        if (
            session is not self._current
            or session.state
            in {
                CharacterSessionState.CLOSED,
                CharacterSessionState.FAILED,
            }
        ):
            return result, True
        if session.state is not CharacterSessionState.CLOSING:
            return CloseRequestResult.STALE_TARGET, False
        if session.worker_generation is None:
            attempt_id = session.preload_attempt_id
            if (
                attempt_id is None
                or session.preload_attempt_phase
                is CharacterPreloadAttemptPhase.RESERVED
            ):
                session.finish_retirement()
                self._publish(session, "session_closed")
                return result, True
            retirement = self._tts_service.retire_character_session_preload(
                reason,
                request_id=attempt_id,
                character_session_id=session.character_session_id,
            )
            if (
                session is not self._current
                or session.state
                in {
                    CharacterSessionState.CLOSED,
                    CharacterSessionState.FAILED,
                }
            ):
                return result, True
            if session.state is not CharacterSessionState.CLOSING:
                return CloseRequestResult.STALE_TARGET, False
            if retirement.worker_generation is None:
                if retirement.accepted:
                    session.mark_retirement_handed_off()
                    return result, True
                if retirement.physical_state in {
                    TtsPreloadPhysicalState.PHYSICALLY_SETTLED,
                    TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED,
                }:
                    session.finish_retirement()
                    self._publish(session, "session_closed")
                    return result, True
                if session.preload_attempt_phase is CharacterPreloadAttemptPhase.SUBMITTING:
                    # The accepting preload call is still on the stack. Its
                    # exact completion/failure callback owns the reconciliation.
                    return result, True
                return result, False
            session.worker_generation = retirement.worker_generation
            session.preload_attempt_phase = CharacterPreloadAttemptPhase.MATERIALIZED
        retirement_accepted = self._tts_service.retire_runtime(
            reason,
            worker_generation=session.worker_generation,
            character_session_id=session.character_session_id,
        )
        if not retirement_accepted and not session.runtime_retirement_complete:
            return result, False
        session.mark_retirement_handed_off()
        return result, True

    def close_current(self, reason: str = "character_switch") -> bool:
        """Legacy wrapper retaining request-acceptance bool semantics."""

        session = self._current
        if session is None:
            return True
        _result, accepted = self._request_session_close(session, reason)
        return accepted

    def is_session_terminal(self, expected_session: CharacterSession) -> bool:
        """Return logical Session terminality, independent of Runtime cleanup.

        A terminal Session can never become ACTIVE or accept Session-level work
        again.  Physical worker/Runtime ownership may nevertheless still be
        retiring; callers that need replacement eligibility must also require
        ``runtime_retirement_complete(expected_session)``.
        """

        return bool(
            self._owns_session(expected_session)
            and expected_session.state
            in {CharacterSessionState.CLOSED, CharacterSessionState.FAILED}
        )

    def runtime_retirement_complete(
        self,
        expected_session: CharacterSession,
    ) -> bool:
        """Return conclusive physical/no-work completion for one exact Session.

        This is deliberately not implied by logical terminality, cleared
        pointers, a retirement request, or a missing worker generation.
        """

        return bool(
            self._owns_session(expected_session)
            and expected_session.runtime_retirement_complete
        )

    def session_readiness(self, expected_session: CharacterSession) -> bool:
        """Pure target-explicit current voice eligibility predicate."""

        binding = expected_session.neutral_binding
        return bool(
            self._owns_session(expected_session)
            and expected_session is self._current
            and self._work_admission_open(expected_session)
            and expected_session.state is CharacterSessionState.ACTIVE
            and expected_session.initialization_current()
            and expected_session.can_accept_speech
            and binding is not None
            and self._service_accepts_session_work()
            and self._tts_service.worker_generation
            == expected_session.worker_generation
            and self._tts_service.runtime_generation
            == expected_session.runtime_generation
            and self._tts_service.character_session_id
            == expected_session.character_session_id
            and self._tts_service.is_prepared_voice_binding_current(binding)
        )

    def _resolve_voice(self, profile: CharacterProfile):
        if profile.voice_profile_id is not None:
            return self._voice_profiles.load_resolved(profile.voice_profile_id)
        if profile.voice is not None and profile.voice.enabled:
            return self._voice_profiles.resolve_legacy(
                profile.character_id,
                profile.voice,
                project_root=self._legacy_project_root,
            )
        raise VoiceProfileError("characterに有効なVoiceProfileがありません。")

    def _resolve_lora(
        self,
        profile: CharacterProfile,
    ) -> ResolvedCharacterLora | None:
        configured = profile.character_lora
        if configured is None:
            return None
        return ResolvedCharacterLora(
            path=self._voice_profiles.asset_resolver.resolve(
                configured.asset,
                field_name="character_lora.asset",
            ),
            backend=configured.compatibility.backend,
            base_model_id=configured.compatibility.base_model_id,
        )

    def _on_preload_succeeded(self, result: TtsPreloadResult) -> None:
        session = self._matching_initializing(
            pending_name="pending_preload_request_id",
            request_id=result.request_id,
        )
        if session is None:
            return
        session.pending_preload_request_id = None
        if (
            result.worker_generation is None
            or result.runtime_generation is None
            or result.protocol_version is None
            or result.protocol_version < EXPLICIT_CHARACTER_SESSION_PROTOCOL_VERSION
            or not REQUIRED_CHARACTER_SESSION_CAPABILITIES <= result.capabilities
            or result.character_session_mode != EXPLICIT_CHARACTER_SESSION_MODE
            or result.character_state != "unclaimed"
        ):
            worker_generation = result.worker_generation
            if worker_generation is None:
                worker_generation = self._preload_worker_generation(
                    session,
                    result.request_id,
                )
            if worker_generation is not None:
                session.worker_generation = worker_generation
                session.runtime_generation = result.runtime_generation
                session.preload_attempt_phase = (
                    CharacterPreloadAttemptPhase.MATERIALIZED
                )
                self._fail_after_runtime(
                    session,
                    CharacterSessionFailure(
                        code="invalid_preload_contract",
                        stage="base_preload_failed",
                        reason="explicit_contract_mismatch",
                        message="explicit character session preload responseが不正です。",
                    ),
                )
            elif self._preload_retirement_complete(session, result.request_id):
                session.preload_attempt_id = None
                session.preload_attempt_phase = None
                self._fail_without_runtime(
                    session,
                    code="invalid_preload_contract",
                    stage="base_preload_failed",
                    reason="explicit_contract_mismatch",
                    message="explicit character session preload responseが不正です。",
                )
            else:
                session.fail_without_runtime(
                    CharacterSessionFailure(
                        code="invalid_preload_contract",
                        stage="base_preload_failed",
                        reason="explicit_contract_mismatch",
                        message="explicit character session preload responseが不正です。",
                    )
                )
                self._publish(session, "base_preload_failed")
                self._publish(session, "session_failed")
            return

        session.preload_attempt_id = None
        session.preload_attempt_phase = None
        session.worker_generation = result.worker_generation
        session.runtime_generation = result.runtime_generation
        session.progress_stage = "base_preload_completed"
        self._publish(session, session.progress_stage)
        if not self._can_continue_initialization(session):
            return
        if not self._service_accepts_session_work():
            self._begin_service_unavailable_close(session)
            return

        request_id = f"claim-{uuid4().hex}"
        session.pending_claim_request_id = request_id
        session.progress_stage = "character_claim_started"
        self._publish(session, session.progress_stage)
        if not self._owns_pending(
            session, "pending_claim_request_id", request_id
        ) or not self._work_admission_open(session):
            return
        lora = session.spec.character_lora
        character_voice = (
            TtsCharacterVoice.base()
            if lora is None
            else TtsCharacterVoice.lora(
                lora.path,
                compatibility_backend=lora.backend,
                compatibility_base_model_id=lora.base_model_id,
            )
        )
        self._tts_service.claim_character(
            session.character_session_id,
            result.runtime_generation,
            character_voice,
            worker_generation=result.worker_generation,
            request_id=request_id,
            activation_context=self._activation_context(session, request_id),
        )

    def _on_preload_failed(self, failure: TtsPreloadFailure) -> None:
        if failure.request_id is None:
            return
        session = self._matching_initializing(
            pending_name="pending_preload_request_id",
            request_id=failure.request_id,
        )
        if session is None:
            current = self._current
            if (
                current is None
                or current.state is not CharacterSessionState.CLOSING
                or current.runtime_retirement_complete
                or current.preload_attempt_id != failure.request_id
                or current.preload_attempt_phase
                is not CharacterPreloadAttemptPhase.SUBMITTING
            ):
                return
            session = current
            recorded = CharacterSessionFailure(
                code=failure.code,
                stage=failure.stage or "base_preload_failed",
                reason=failure.reason,
                message=failure.message,
            )
            # A preload failure remains the terminal cause even when an earlier
            # signal subscriber reenters close first. Physical completion still
            # waits for the exact submission outcome returned to begin_session.
            session.failure = recorded
            session.begin_closing(terminal_state=CharacterSessionState.FAILED)
            self._publish(session, recorded.stage)
            return
        session.pending_preload_request_id = None
        recorded = CharacterSessionFailure(
            code=failure.code,
            stage=failure.stage or "base_preload_failed",
            reason=failure.reason,
            message=failure.message,
        )
        worker_generation = failure.worker_generation
        if worker_generation is None:
            worker_generation = self._preload_worker_generation(
                session,
                failure.request_id,
            )
        if worker_generation is not None:
            session.worker_generation = worker_generation
            session.runtime_generation = failure.runtime_generation
            session.preload_attempt_phase = CharacterPreloadAttemptPhase.MATERIALIZED
        if session.worker_generation is not None:
            self._fail_after_runtime(session, recorded)
            return
        if self._preload_retirement_complete(session, failure.request_id):
            session.preload_attempt_id = None
            session.preload_attempt_phase = None
            self._fail_without_runtime(
                session,
                code=recorded.code,
                stage=recorded.stage,
                reason=recorded.reason,
                message=recorded.message,
            )
        else:
            session.fail_without_runtime(recorded)
            self._publish(session, "base_preload_failed")
            self._publish(session, "session_failed")

    def _on_preload_cancelled(self, event: TtsPreloadCancellation) -> None:
        current = self._current
        if (
            current is not None
            and current.state is CharacterSessionState.CLOSING
            and current.preload_attempt_id == event.request_id
        ):
            current.pending_preload_request_id = None
            worker_generation = event.worker_generation
            if worker_generation is None:
                worker_generation = self._preload_worker_generation(
                    current,
                    event.request_id,
                )
            if worker_generation is not None:
                if current.worker_generation not in {
                    None,
                    worker_generation,
                }:
                    return
                current.worker_generation = worker_generation
                current.preload_attempt_phase = (
                    CharacterPreloadAttemptPhase.MATERIALIZED
                )
                return
            if current.worker_generation is not None:
                current.preload_attempt_phase = (
                    CharacterPreloadAttemptPhase.MATERIALIZED
                )
                return
            if not self._preload_retirement_complete(current, event.request_id):
                return
            current.preload_attempt_id = None
            current.preload_attempt_phase = None
            current.finish_retirement()
            self._publish(current, "preload_start_retired")
            self._publish(current, current.progress_stage)
            return
        session = self._matching_initializing(
            pending_name="pending_preload_request_id",
            request_id=event.request_id,
        )
        if session is not None:
            session.pending_preload_request_id = None
            failure = CharacterSessionFailure(
                code="preload_cancelled",
                stage="base_preload_failed",
                reason=event.reason,
                message="character session preloadがcancelされました。",
            )
            worker_generation = event.worker_generation
            if worker_generation is None:
                worker_generation = self._preload_worker_generation(
                    session,
                    event.request_id,
                )
            if worker_generation is not None:
                session.worker_generation = worker_generation
                session.preload_attempt_phase = (
                    CharacterPreloadAttemptPhase.MATERIALIZED
                )
            if session.worker_generation is not None:
                self._fail_after_runtime(session, failure)
            elif self._preload_retirement_complete(session, event.request_id):
                session.preload_attempt_id = None
                session.preload_attempt_phase = None
                self._fail_without_runtime(
                    session,
                    code=failure.code,
                    stage=failure.stage,
                    reason=failure.reason,
                    message=failure.message,
                )
            else:
                session.fail_without_runtime(failure)
                self._publish(session, failure.stage)
                self._publish(session, "session_failed")

    def _on_preload_worker_materialized(
        self,
        event: TtsPreloadWorkerMaterialized,
    ) -> None:
        """Adopt cleanup ownership even after logical Session terminalization."""

        session = self._sessions.get(event.character_session_id)
        if (
            session is None
            or session.state
            not in {
                CharacterSessionState.INITIALIZING,
                CharacterSessionState.CLOSING,
                CharacterSessionState.CLOSED,
                CharacterSessionState.FAILED,
            }
            or session.runtime_retirement_complete
            or session.preload_attempt_id != event.request_id
            or session.character_session_id != event.character_session_id
            or event.worker_generation != self._tts_service.worker_generation
        ):
            return
        if (
            session.preload_attempt_phase
            is CharacterPreloadAttemptPhase.MATERIALIZED
        ):
            return
        if session.preload_attempt_phase not in {
            CharacterPreloadAttemptPhase.SUBMITTING,
            CharacterPreloadAttemptPhase.SUBMITTED,
        }:
            return
        if session.worker_generation not in {None, event.worker_generation}:
            return

        session.worker_generation = event.worker_generation
        session.preload_attempt_phase = CharacterPreloadAttemptPhase.MATERIALIZED
        if session.state is CharacterSessionState.CLOSING:
            self._retire_accepted_preload_after_reentrant_close(session)
        elif session.state in {
            CharacterSessionState.CLOSED,
            CharacterSessionState.FAILED,
        } and not self._tts_service.is_closing:
            if self._tts_service.retire_runtime(
                (
                    "session_initialization_failed"
                    if session.failure is not None
                    else "character_switch"
                ),
                worker_generation=event.worker_generation,
                character_session_id=session.character_session_id,
            ):
                session.mark_retirement_handed_off()

    def _on_claim_succeeded(self, result: TtsCharacterClaimResult) -> None:
        session = self._matching_initializing(
            pending_name="pending_claim_request_id",
            request_id=result.request_id,
        )
        if (
            session is None
            or result.character_session_id != session.character_session_id
            or result.worker_generation != session.worker_generation
            or result.runtime_generation != session.runtime_generation
            or result.character_state != "character_locked"
        ):
            return
        session.pending_claim_request_id = None
        session.progress_stage = "character_claim_locked"
        self._publish(session, session.progress_stage)
        if not self._can_continue_initialization(session):
            return
        if not self._service_accepts_session_work():
            self._begin_service_unavailable_close(session)
            return

        request_id = f"prepare-{uuid4().hex}"
        session.pending_prepare_request_id = request_id
        session.progress_stage = "neutral_prepare_started"
        self._publish(session, session.progress_stage)
        if not self._owns_pending(
            session, "pending_prepare_request_id", request_id
        ) or not self._work_admission_open(session):
            return
        self._tts_service.prepare_voice(
            session.spec.neutral.reference_audio,
            session.spec.neutral.effective_settings(),
            request_id=request_id,
            character_session_id=session.character_session_id,
            runtime_generation=session.runtime_generation,
            worker_generation=session.worker_generation,
            retirement_required_on_cancel=True,
            activation_context=self._activation_context(session, request_id),
        )

    def _on_claim_failed(self, failure: TtsCharacterClaimFailure) -> None:
        session = self._matching_initializing(
            pending_name="pending_claim_request_id",
            request_id=failure.request_id,
        )
        if (
            session is None
            or failure.character_session_id != session.character_session_id
            or failure.runtime_generation != session.runtime_generation
            or (
                failure.worker_generation is not None
                and failure.worker_generation != session.worker_generation
            )
        ):
            return
        session.pending_claim_request_id = None
        recorded = CharacterSessionFailure(
            code=failure.code,
            stage=failure.stage or "character_claim_failed",
            reason=failure.reason,
            message=failure.message,
        )
        if failure.retirement_required or session.worker_generation is not None:
            self._fail_after_runtime(session, recorded)
        else:
            self._fail_without_runtime(
                session,
                code=recorded.code,
                stage=recorded.stage,
                reason=recorded.reason,
                message=recorded.message,
            )

    def _on_claim_cancelled(self, event: TtsCharacterClaimCancellation) -> None:
        session = self._matching_initializing(
            pending_name="pending_claim_request_id",
            request_id=event.request_id,
        )
        if session is not None and event.character_session_id == session.character_session_id:
            self._fail_after_runtime(
                session,
                CharacterSessionFailure(
                    code="claim_cancelled",
                    stage="character_claim_failed",
                    reason=event.reason,
                    message="character claimがcancelされました。",
                ),
            )

    def _on_prepare_succeeded(self, result: TtsPrepareResult) -> None:
        session = self._matching_initializing(
            pending_name="pending_prepare_request_id",
            request_id=result.request_id,
        )
        if session is None:
            return
        session.pending_prepare_request_id = None
        binding = result.binding
        if (
            binding is None
            or result.worker_generation != session.worker_generation
            or result.runtime_generation != session.runtime_generation
            or result.character_session_id != session.character_session_id
            or binding.reference
            != VoiceReferenceSnapshot.create(
                session.spec.neutral.reference_audio,
                session.spec.neutral.effective_settings(),
            )
        ):
            self._fail_after_runtime(
                session,
                CharacterSessionFailure(
                    code="invalid_prepare_completion",
                    stage="neutral_prepare_failed",
                    reason="prepare_result_mismatch",
                    message="neutral voice prepareの完了結果が現在のsessionと一致しません。",
                ),
            )
            return
        session.progress_stage = "neutral_prepare_completed"
        self._publish(session, session.progress_stage)
        if not self._is_current_initializing(session):
            return
        if not self._activation_gate_open(session, binding):
            if not self._service_accepts_session_work():
                self._begin_service_unavailable_close(session)
            else:
                self._fail_after_runtime(
                    session,
                    CharacterSessionFailure(
                        code="invalid_prepare_completion",
                        stage="neutral_prepare_failed",
                        reason="activation_gate_changed",
                        message="neutral voice realizationがactivation前に失われました。",
                    ),
                )
            return
        gate = self._product_speech_start_gate
        if gate is not None:
            admission = self._work_admissions.get(session)
            if (
                admission is None
                or session is not self._current
                or not self._tts_service.is_prepared_voice_binding_current(binding)
                or gate.publish_ready(admission[0], session, binding) is None
            ):
                self._fail_after_runtime(
                    session,
                    CharacterSessionFailure(
                        code="invalid_prepare_completion",
                        stage="neutral_prepare_failed",
                        reason="publication_source_changed",
                        message="neutral voice realizationがpublication前に失われました。",
                    ),
                )
                return
        else:
            try:session.activate(binding)
            except RuntimeError:
                if not self._check_initialization_deadline(session):return
                raise
        self._publish(session, "session_active")
        if (
            session is self._current
            and session.state is CharacterSessionState.ACTIVE
            and not self._activation_gate_open(session, binding)
        ):
            self._begin_service_unavailable_close(session)

    def _on_prepare_failed(self, failure: TtsPrepareFailure) -> None:
        session = self._matching_initializing(
            pending_name="pending_prepare_request_id",
            request_id=failure.request_id,
        )
        if session is None:
            return
        session.pending_prepare_request_id = None
        self._fail_after_runtime(
            session,
            CharacterSessionFailure(
                code=failure.code,
                stage=failure.stage or "neutral_prepare_failed",
                reason=failure.reason,
                message=failure.message,
            ),
        )

    def _on_prepare_cancelled(self, event: TtsPrepareCancellation) -> None:
        session = self._matching_initializing(
            pending_name="pending_prepare_request_id",
            request_id=event.request_id,
        )
        if session is not None:
            self._fail_after_runtime(
                session,
                CharacterSessionFailure(
                    code="prepare_cancelled",
                    stage="neutral_prepare_failed",
                    reason=event.reason,
                    message="neutral voice prepareがcancelされました。",
                ),
            )

    def _on_runtime_retired(self, event: TtsRuntimeRetired) -> None:
        session = (
            self._sessions.get(event.character_session_id)
            if event.character_session_id is not None
            else self._current
        )
        if (
            session is None
            or session.state
            not in {
                CharacterSessionState.CLOSING,
                CharacterSessionState.CLOSED,
                CharacterSessionState.FAILED,
            }
            or session.runtime_retirement_complete
            or event.worker_generation != session.worker_generation
            or event.character_session_id not in (
                None,
                session.character_session_id,
            )
        ):
            return
        was_closing = session.state is CharacterSessionState.CLOSING
        session.finish_retirement()
        self._publish(session, "worker_retired")
        if was_closing:
            self._publish(session, session.progress_stage)

    def _on_runtime_lost(self, event: TtsRuntimeLost) -> None:
        session = (
            self._sessions.get(event.character_session_id)
            if event.character_session_id is not None
            else self._current
        )
        if (
            session is not None
            and session.worker_generation is None
            and not session.runtime_retirement_complete
            and event.character_session_id == session.character_session_id
            and session.preload_attempt_id is not None
            and session.preload_attempt_phase
            in {
                CharacterPreloadAttemptPhase.SUBMITTING,
                CharacterPreloadAttemptPhase.SUBMITTED,
                CharacterPreloadAttemptPhase.MATERIALIZED,
            }
        ):
            session.worker_generation = event.worker_generation
            session.preload_attempt_phase = CharacterPreloadAttemptPhase.MATERIALIZED
        if (
            session is None
            or event.worker_generation != session.worker_generation
            or (
                session.runtime_generation is not None
                and event.runtime_generation != session.runtime_generation
            )
            or event.character_session_id not in (
                None,
                session.character_session_id,
            )
        ):
            return
        if session.state in {
            CharacterSessionState.CLOSED,
            CharacterSessionState.FAILED,
        }:
            if session.runtime_retirement_complete:
                return
            if event.physical_retirement_complete:
                session.finish_retirement()
                self._publish(session, "worker_retired")
            elif not self._tts_service.is_closing:
                if self._tts_service.retire_runtime(
                    "worker_failure",
                    worker_generation=event.worker_generation,
                    character_session_id=session.character_session_id,
                ):
                    session.mark_retirement_handed_off()
            return
        session.runtime_generation = None
        if (
            session.state is CharacterSessionState.CLOSING
            and event.reason == "runtime_unavailable"
        ):
            session.failure = CharacterSessionFailure(
                code="runtime_unavailable",
                stage="runtime_unavailable",
                reason=event.reason,
                message="current character sessionのTTS Runtimeが利用不能になりました。",
            )
            self._publish(session, "runtime_unavailable")
            if not self._is_current_closing(session):
                return
        if session.state is not CharacterSessionState.CLOSING:
            failure_stage = (
                "runtime_unavailable"
                if event.reason == "runtime_unavailable"
                else "worker_lost"
            )
            session.failure = CharacterSessionFailure(
                code=failure_stage,
                stage=failure_stage,
                reason=event.reason,
                message="current character sessionのTTS workerが失われました。",
            )
            session.begin_closing(terminal_state=CharacterSessionState.FAILED)
            self._publish(session, failure_stage)
            if not self._is_current_closing(session):
                return
            self._publish(session, "session_closing")
            if not self._is_current_closing(session):
                return
            session.finish_terminalization()
            self._publish(session, "session_failed")
            if (
                session is not self._current
                or session.state is not CharacterSessionState.FAILED
                or session.runtime_retirement_complete
            ):
                return
        if not event.physical_retirement_complete:
            if self._tts_service.retire_runtime(
                "worker_failure",
                worker_generation=event.worker_generation,
                character_session_id=session.character_session_id,
            ):
                session.mark_retirement_handed_off()
            return
        if session.runtime_retirement_complete:
            return
        was_closing = session.state is CharacterSessionState.CLOSING
        session.finish_retirement()
        self._publish(session, "worker_retired")
        if was_closing:
            self._publish(session, session.progress_stage)

    def _on_prepared_voice_binding_invalidated(
        self,
        event: TtsPreparedVoiceBindingInvalidated,
    ) -> None:
        session = self._current
        binding = session.neutral_binding if session is not None else None
        if (
            session is None
            or session.state is not CharacterSessionState.ACTIVE
            or binding is None
            or event.worker_generation != session.worker_generation
            or event.runtime_generation != session.runtime_generation
            or event.character_session_id != session.character_session_id
            or binding.worker_generation != event.worker_generation
            or binding.runtime_generation != event.runtime_generation
            or binding.character_session_id != event.character_session_id
        ):
            return
        if not self._tts_service.is_closing:
            # TtsService established the exact fence before emitting this
            # notification. This remains only an idempotent close request.
            self._tts_service.prepare_runtime_retirement(
                "worker_failure",
                worker_generation=event.worker_generation,
                character_session_id=event.character_session_id,
            )
        session.failure = CharacterSessionFailure(
            code="binding_unavailable",
            stage="binding_invalidated",
            reason=event.reason,
            message="current character sessionのneutral voice realizationが失われました。",
        )
        session.begin_closing(terminal_state=CharacterSessionState.FAILED)
        self._publish(session, "binding_invalidated")
        if not self._is_current_closing(session):
            return
        self._publish(session, "session_closing")
        if not self._is_current_closing(session):
            return
        # This exact scheduled continuation already owns the handoff attempt.
        # A reentrant targeted close must not preempt it and change the TTS
        # terminal event being published by the current service callback.
        session._retirement_handoff_in_flight = True
        QTimer.singleShot(
            0,
            lambda owned_session=session, invalidation=event: (
                self._finish_binding_invalidation_retirement(
                    owned_session,
                    invalidation,
                )
            ),
        )

    def _on_service_admission_closed(self) -> None:
        session = self._current
        if session is not None:
            self._begin_service_unavailable_close(
                session,
                retire_if_service_open=False,
            )

    def _on_service_shutdown_started(self) -> None:
        session = self._current
        if session is not None:
            self._begin_service_unavailable_close(session)

    def _matching_initializing(
        self,
        *,
        pending_name: str,
        request_id: str,
    ) -> CharacterSession | None:
        session = self._current
        if (
            session is None
            or session.state is not CharacterSessionState.INITIALIZING
            or getattr(session, pending_name) != request_id
            or not self._check_initialization_deadline(session)
        ):
            return None
        return session

    def _owns_session(self, session: CharacterSession) -> bool:
        return self._sessions.get(session.character_session_id) is session

    def _is_current_initializing(self, session: CharacterSession) -> bool:
        return (
            session is self._current
            and session.state is CharacterSessionState.INITIALIZING
        )

    def _can_continue_initialization(self, session: CharacterSession) -> bool:
        return self._check_initialization_deadline(session) and self._is_current_initializing(session) and self._work_admission_open(
            session
        )

    def _work_admission_open(self, session: CharacterSession) -> bool:
        admission = self._work_admissions.get(session)
        if admission is None:
            # Legacy C-C2 callers have no product activation to correlate.
            return True
        activation, authorize = admission
        if not activation.admits_new_work:
            return False
        if authorize is None:
            return True
        try:
            return bool(authorize(activation))
        except Exception:
            return False

    def _activation_context(
        self,
        session: CharacterSession,
        request_id: str,
    ) -> ActivationOwnedTtsRequestContext | None:
        admission = self._work_admissions.get(session)
        if admission is None:
            return None
        return ActivationOwnedTtsRequestContext.capture(
            admission[0],
            operation_id=request_id,
            character_session_id=session.character_session_id,
            initialization_deadline=session.initialization_deadline,
        )

    def _check_initialization_deadline(self, session):
        if session.initialization_current():return True
        if self._is_current_initializing(session):
            expired=session.initialization_deadline is not None and time.monotonic()>=session.initialization_deadline
            self._request_session_close(session,'session_initialization_failed',failure=CharacterSessionFailure(
                code='session_ready_timeout' if expired else 'worker_not_admitted',
                stage='session_ready_timeout' if expired else 'initialization_authority_lost',
                reason='initialization_deadline_expired' if expired else 'initialization_source_expired',
                message='音声の準備期限または起動条件が失効しました。'))
        return False

    def _observe_initialization(self):
        session=self._current
        if session is None or session.state is not CharacterSessionState.INITIALIZING:
            self._initialization_timer.stop()
            return
        if self._check_initialization_deadline(session):self._publish(session,session.progress_stage)

    def _on_startup_progress(self, generation, stage):
        session=self._current
        if (session is not None and session.worker_generation==generation
                and self._is_current_initializing(session) and self._check_initialization_deadline(session)):
            session.progress_stage=stage
            self._publish(session,stage)

    def startup_status(self):
        session=self._current
        if session is None or session.initialization_started_at is None:return None
        now=time.monotonic()
        end=now if session.initialization_completed_at is None else session.initialization_completed_at
        return dict(stage=session.progress_stage,elapsed=max(0,end-session.initialization_started_at),
                    remaining=None if session.initialization_deadline is None else max(0,session.initialization_deadline-now),state=session.state.value,
                    phases=dict(session.initialization_phase_times),
                    native=self._tts_service.startup_metrics(session.worker_generation))

    def _preload_worker_generation(
        self,
        session: CharacterSession,
        request_id: str,
    ) -> int | None:
        receipt = self._preload_completion_receipts.get(session)
        if (
            receipt is not None
            and receipt.request_id == request_id
            and receipt.character_session_id == session.character_session_id
        ):
            return receipt.worker_generation
        return self._tts_service.character_session_preload_worker_generation(
            request_id=request_id,
            character_session_id=session.character_session_id,
        )

    def _preload_retirement_complete(
        self,
        session: CharacterSession,
        request_id: str,
    ) -> bool:
        receipt = self._preload_completion_receipts.get(session)
        if (
            receipt is not None
            and receipt.request_id == request_id
            and receipt.character_session_id == session.character_session_id
        ):
            return receipt.terminal
        return self._tts_service.character_session_preload_retirement_complete(
            request_id=request_id,
            character_session_id=session.character_session_id,
        )

    def _is_current_closing(self, session: CharacterSession) -> bool:
        return (
            session is self._current
            and session.state is CharacterSessionState.CLOSING
        )

    def _owns_pending(
        self,
        session: CharacterSession,
        pending_name: str,
        request_id: str,
    ) -> bool:
        return self._is_current_initializing(session) and getattr(
            session, pending_name
        ) == request_id

    def _service_accepts_session_work(self) -> bool:
        return (
            not self._tts_service.is_closing
            and self._tts_service.accepts_new_requests
        )

    def _activation_gate_open(
        self,
        session: CharacterSession,
        binding: PreparedVoiceBinding,
    ) -> bool:
        return (
            self._check_initialization_deadline(session)
            and self._work_admission_open(session)
            and self._service_accepts_session_work()
            and self._tts_service.worker_generation == session.worker_generation
            and self._tts_service.runtime_generation == session.runtime_generation
            and self._tts_service.character_session_id == session.character_session_id
            and self._tts_service.is_prepared_voice_binding_current(binding)
            and self._check_initialization_deadline(session)
        )

    def _begin_service_unavailable_close(
        self,
        session: CharacterSession,
        *,
        retire_if_service_open: bool = True,
    ) -> None:
        was_in_flight = session._retirement_handoff_in_flight
        session._retirement_handoff_in_flight = True
        try:
            self._begin_service_unavailable_close_impl(
                session,
                retire_if_service_open=retire_if_service_open,
            )
        finally:
            session._retirement_handoff_in_flight = was_in_flight

    def _begin_service_unavailable_close_impl(
        self,
        session: CharacterSession,
        *,
        retire_if_service_open: bool = True,
    ) -> None:
        if session is not self._current or session.state not in {
            CharacterSessionState.INITIALIZING,
            CharacterSessionState.ACTIVE,
        }:
            return
        was_initializing = session.state is CharacterSessionState.INITIALIZING
        session.failure = CharacterSessionFailure(
            code="service_shutting_down",
            stage="service_shutting_down",
            reason="activation_barrier_closed",
            message="TTS serviceの終了開始後はcharacter sessionを有効化できません。",
        )
        session.begin_closing(terminal_state=CharacterSessionState.FAILED)
        self._publish(session, "service_shutting_down")
        if not self._is_current_closing(session):
            return
        self._publish(session, "session_closing")
        if not self._is_current_closing(session):
            return
        if session.worker_generation is None:
            if (
                session.preload_attempt_id is None
                or session.preload_attempt_phase
                is CharacterPreloadAttemptPhase.RESERVED
            ):
                session.finish_retirement()
                self._publish(session, "session_failed")
            return
        if self._tts_service.is_closing or not retire_if_service_open:
            return
        if self._tts_service.retire_runtime(
            "session_initialization_failed" if was_initializing else "worker_failure",
            worker_generation=session.worker_generation,
            character_session_id=session.character_session_id,
        ):
            session.mark_retirement_handed_off()

    def _retire_accepted_preload_after_reentrant_close(
        self,
        session: CharacterSession,
    ) -> None:
        """Retire service-owned work accepted while a callback closed its session."""

        if (
            session is not self._current
            or session.state is not CharacterSessionState.CLOSING
            or session.preload_attempt_id is None
            or self._tts_service.is_closing
        ):
            return
        reason = (
            "session_initialization_failed"
            if session.failure is not None
            else "character_switch"
        )
        if session.worker_generation is not None:
            if self._tts_service.retire_runtime(
                reason,
                worker_generation=session.worker_generation,
                character_session_id=session.character_session_id,
            ):
                session.mark_retirement_handed_off()
            return
        attempt_id = session.preload_attempt_id
        retirement = self._tts_service.retire_character_session_preload(
            reason,
            request_id=attempt_id,
            character_session_id=session.character_session_id,
        )
        if (
            not self._is_current_closing(session)
            or session.preload_attempt_id != attempt_id
        ):
            return
        if retirement.worker_generation is None:
            if retirement.accepted:
                session.mark_retirement_handed_off()
            return
        if session.worker_generation not in {None, retirement.worker_generation}:
            return
        session.worker_generation = retirement.worker_generation
        session.preload_attempt_phase = CharacterPreloadAttemptPhase.MATERIALIZED
        if self._tts_service.retire_runtime(
            reason,
            worker_generation=retirement.worker_generation,
            character_session_id=session.character_session_id,
        ):
            session.mark_retirement_handed_off()

    def _retire_after_binding_invalidation(
        self,
        session: CharacterSession,
        event: TtsPreparedVoiceBindingInvalidated,
    ) -> None:
        if (
            session is not self._current
            or session.state is not CharacterSessionState.CLOSING
            or session.worker_generation != event.worker_generation
            or session.character_session_id != event.character_session_id
            or self._tts_service.is_closing
        ):
            return
        accepted = self._tts_service.retire_runtime(
            "worker_failure",
            worker_generation=event.worker_generation,
            character_session_id=event.character_session_id,
        )
        if accepted:
            session.mark_retirement_handed_off()

    def _finish_binding_invalidation_retirement(
        self,
        session: CharacterSession,
        event: TtsPreparedVoiceBindingInvalidated,
    ) -> None:
        try:
            self._retire_after_binding_invalidation(session, event)
        finally:
            session._retirement_handoff_in_flight = False

    def _reconcile_conclusively_unallocated_submission(
        self,
        session: CharacterSession,
        *,
        request_id: str,
    ) -> None:
        """Settle a callback-capable submission proven never physically owned."""

        if (
            not self._owns_session(session)
            or session is not self._current
            or session.preload_attempt_id != request_id
            or session.preload_attempt_phase
            is not CharacterPreloadAttemptPhase.SUBMITTING
            or session.worker_generation is not None
            or session.state
            not in {
                CharacterSessionState.INITIALIZING,
                CharacterSessionState.CLOSING,
                CharacterSessionState.CLOSED,
                CharacterSessionState.FAILED,
            }
        ):
            return
        session.pending_preload_request_id = None
        session.preload_attempt_id = None
        session.preload_attempt_phase = None
        if session.runtime_retirement_complete:
            return
        if session.state is CharacterSessionState.INITIALIZING:
            self._fail_without_runtime(
                session,
                code="preload_not_accepted",
                stage="base_preload_failed",
                reason="preload_start_not_owned",
                message="character session preloadを開始できませんでした。",
            )
            return
        if session.state in {
            CharacterSessionState.CLOSING,
            CharacterSessionState.CLOSED,
            CharacterSessionState.FAILED,
        }:
            was_closing = session.state is CharacterSessionState.CLOSING
            session.finish_retirement()
            self._publish(session, "preload_start_retired")
            if was_closing:
                self._publish(session, session.progress_stage)

    def _fail_without_runtime(
        self,
        session: CharacterSession,
        *,
        code: str,
        stage: str,
        reason: str | None,
        message: str,
    ) -> None:
        """Fail after the caller has proved no TTS physical ownership exists."""

        if session is not self._current or session.state is not CharacterSessionState.INITIALIZING:
            return
        session.fail_without_runtime(
            CharacterSessionFailure(code, stage, reason, message)
        )
        session.finish_retirement()
        self._publish(session, stage)
        self._publish(session, "session_failed")

    def _fail_after_runtime(
        self,
        session: CharacterSession,
        failure: CharacterSessionFailure,
    ) -> None:
        if session is not self._current or session.state is not CharacterSessionState.INITIALIZING:
            return
        worker_generation = session.worker_generation
        if worker_generation is not None and not self._tts_service.is_closing:
            self._tts_service.prepare_runtime_retirement(
                "session_initialization_failed",
                worker_generation=worker_generation,
                character_session_id=session.character_session_id,
            )
        session.failure = failure
        session.begin_closing(terminal_state=CharacterSessionState.FAILED)
        self._publish(session, failure.stage)
        if not self._is_current_closing(session):
            return
        self._publish(session, "session_closing")
        if not self._is_current_closing(session):
            return
        if worker_generation is None:
            # A missing adopted generation is not evidence that TtsService did
            # not allocate one.  Correlated materialization/loss/retirement
            # evidence remains responsible for completing this Session.
            return
        if self._tts_service.retire_runtime(
            "session_initialization_failed",
            worker_generation=worker_generation,
            character_session_id=session.character_session_id,
        ):
            session.mark_retirement_handed_off()

    def _publish(self, session: CharacterSession, stage: str) -> None:
        if session is self._current and session.state is not CharacterSessionState.INITIALIZING:
            self._initialization_timer.stop()
        if session.initialization_started_at is not None:
            session.initialization_phase_times.setdefault(stage,time.monotonic())
        if session.failure is not None and not self._handoff_failure_before_publish(
            session
        ):
            return
        self.session_event.emit(
            CharacterSessionEvent(
                character_session_id=session.character_session_id,
                character_id=session.spec.character_id,
                stage=stage,
            )
        )

    def _handoff_failure_before_publish(self, session: CharacterSession) -> bool:
        """Close exact product admission before the first failure callback."""

        if session in self._failure_handed_off:
            return True
        admission = self._work_admissions.get(session)
        if admission is None:
            # A legacy C-C2-only Session has no product attempt to revoke.
            return True
        activation, authorize = admission
        if not self._work_admission_open(session):
            self._failure_handed_off.add(session)
            return True
        handoff = self._failure_handoffs.get(session)
        failure = session.failure
        if handoff is None or failure is None:
            return False
        try:
            handed_off = bool(handoff(activation, session, failure))
        except Exception:
            handed_off = False
        if handed_off or not activation.admits_new_work or (
            authorize is not None and not authorize(activation)
        ):
            self._failure_handed_off.add(session)
            return True
        return False
