from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

import pytest
from PySide6.QtCore import QObject, QProcess, QUrl, Signal
from PySide6.QtMultimedia import QMediaPlayer

from app.models.character_activation import (
    ActivationCleanupStatus,
    ActivationError,
    ActivationId,
    CharacterActivationPlan,
    FailedSnapshot,
    ProductActivationState,
)
from app.models.character_session import (
    CharacterSession,
    CharacterSessionFailure,
    CharacterSessionSpec,
    CharacterSessionState,
)
from app.models.voice_profile import (
    ResolvedNeutralVoiceProfile,
    ResolvedVoiceProfile,
)
from app.services.character_activation_coordinator import (
    ActivationAttempt,
    ActivationRequestOutcome,
    CharacterActivationCoordinator,
)
from app.services.activation_owned_chat import (
    ActivationOwnedChatRequest,
    ActivationOwnedChatRequestRegistry,
)
from app.services.assistant_speech_pipeline import (
    AssistantSpeechPipeline,
    SpeechInteractionStatus,
)
from app.services.audio_playback_queue import AudioPlaybackQueue
from app.services.audio_player import AudioPlayer
from app.services.character_activation_orchestrator import (
    CharacterActivationOrchestrator,
    CharacterSwitchStage,
)
from app.services.character_session_manager import (
    CharacterSessionManager,
    CloseRequestResult,
    SessionBeginResult,
)
from app.services.tts_service import (
    CancelPendingResult,
    TtsAcceptedRequestIdentity,
    TtsFailure,
    TtsPreloadAcceptance,
    TtsPreloadPhysicalState,
    TtsRuntimeRetired,
)
from app.services.speech_playback_ownership import (
    AudioArtifactOwnership,
    SpeechInteractionOwnership,
    SpeechRequestOwnership,
)


def make_plan(
    character_id: str,
    *,
    text_only: bool = False,
    reference_audio: Path | None = None,
) -> CharacterActivationPlan:
    voice = None
    if not text_only:
        voice = ResolvedVoiceProfile(
            voice_profile_id=f"voice-{character_id}",
            revision=1,
            neutral=ResolvedNeutralVoiceProfile(
                reference_audio=(
                    reference_audio or Path(f"C:/private/{character_id}.wav")
                ),
                preprocessing={},
                backend_options={},
            ),
        )
    return CharacterActivationPlan(
        character_id=character_id,
        display_name=character_id.upper(),
        instructions=f"instructions-{character_id}",
        voice_profile=voice,
        character_lora=None,
    )


class FakeSessionManager(QObject):
    session_event = Signal(object)
    current_session_changed = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.current_session: CharacterSession | None = None
        self.sessions: list[CharacterSession] = []
        self.reserve_calls: list[str] = []
        self.begin_calls: list[str] = []
        self.close_calls: list[tuple[str, str]] = []
        self.ready: set[str] = set()
        self.reserve_error: Exception | None = None
        self.before_retirement_emit: object | None = None
        self.product_start_gate = None
        self.work_attempts: dict[CharacterSession, ActivationAttempt] = {}

    def attach_product_speech_start_gate(self, gate) -> None:
        self.product_start_gate = gate
        gate.attach_session_source()

    def bind_work_admission(
        self, session: CharacterSession, attempt: ActivationAttempt
    ) -> bool:
        self.work_attempts[session] = attempt
        gate = self.product_start_gate
        if gate is not None:
            session._speech_start_gate = gate
            gate.bind_session(session)
        return True

    def install_active(self, plan: CharacterActivationPlan) -> CharacterSession:
        session = self.reserve_session(plan)
        session.mark_initialization_begun()
        session.state = CharacterSessionState.ACTIVE
        self.ready.add(session.character_session_id)
        return session

    def reserve_session(self, plan: CharacterActivationPlan) -> CharacterSession:
        if self.reserve_error is not None:
            error = self.reserve_error
            self.reserve_error = None
            raise error
        assert plan.voice_profile is not None
        current = self.current_session
        if current is not None:
            assert self.is_session_terminal(current)
            assert self.runtime_retirement_complete(current)
        spec = CharacterSessionSpec.create(
            character_id=plan.character_id,
            voice_profile_id=plan.voice_profile.voice_profile_id,
            voice_profile_revision=plan.voice_profile.revision,
            neutral=plan.voice_profile.neutral,
            character_lora=plan.character_lora,
        )
        session = CharacterSession(spec)
        self.current_session = session
        self.sessions.append(session)
        self.reserve_calls.append(plan.character_id)
        return session

    def begin_session(self, session: CharacterSession) -> SessionBeginResult:
        if session is not self.current_session:
            return SessionBeginResult.STALE_TARGET
        if session.initialization_begun:
            return SessionBeginResult.ALREADY_STARTED
        session.mark_initialization_begun()
        self.begin_calls.append(session.character_session_id)
        self.current_session_changed.emit(session)
        self.session_event.emit((session, "session_created"))
        return SessionBeginResult.STARTED

    def close_session(
        self,
        session: CharacterSession,
        reason: str = "character_switch",
    ) -> CloseRequestResult:
        self.close_calls.append((session.character_session_id, reason))
        if session is not self.current_session:
            return CloseRequestResult.STALE_TARGET
        if self.is_session_terminal(session):
            return CloseRequestResult.ALREADY_TERMINAL
        if session.state is CharacterSessionState.CLOSING:
            return CloseRequestResult.ALREADY_CLOSING
        self.ready.discard(session.character_session_id)
        session.begin_closing()
        self.session_event.emit((session, "session_closing"))
        return CloseRequestResult.ACCEPTED

    @staticmethod
    def is_session_terminal(session: CharacterSession) -> bool:
        return session.state in {
            CharacterSessionState.CLOSED,
            CharacterSessionState.FAILED,
        }

    @staticmethod
    def runtime_retirement_complete(session: CharacterSession) -> bool:
        return session.runtime_retirement_complete

    def session_readiness(self, session: CharacterSession) -> bool:
        return bool(
            session is self.current_session
            and session.state is CharacterSessionState.ACTIVE
            and session.character_session_id in self.ready
        )

    def finish_logical_close(self, session: CharacterSession) -> None:
        assert session.state is CharacterSessionState.CLOSING
        session.finish_terminalization()
        self.session_event.emit((session, "session_closed"))

    def finish_retirement(self, session: CharacterSession) -> None:
        if session.state is CharacterSessionState.CLOSING:
            session.finish_terminalization()
        session.finish_retirement()
        if callable(self.before_retirement_emit):
            self.before_retirement_emit()
        self.session_event.emit((session, "runtime_retired"))

    def make_ready(self, session: CharacterSession) -> None:
        assert session is self.current_session
        session.state = CharacterSessionState.ACTIVE
        self.ready.add(session.character_session_id)
        gate = self.product_start_gate
        attempt = self.work_attempts.get(session)
        if gate is not None and attempt is not None:
            session.worker_generation = 1
            session.runtime_generation = "fixture-runtime"
            binding = SimpleNamespace(
                worker_generation=1,
                runtime_generation="fixture-runtime",
                character_session_id=session.character_session_id,
                prepared_voice_id=f"fixture-voice-{session.character_session_id}",
                reference_revision="fixture-reference",
            )
            session.neutral_binding = binding
            gate.publish_realization(binding, 1)
            assert gate.publish_ready(attempt, session, binding) is not None
        self.session_event.emit((session, "session_active"))

    def lose_readiness(self, session: CharacterSession) -> None:
        self.ready.discard(session.character_session_id)
        if self.product_start_gate is not None:
            self.product_start_gate.revoke_session(session)

    def fail_initialization(
        self,
        session: CharacterSession,
        *,
        code: str = "claim_failed",
    ) -> None:
        assert session.state is CharacterSessionState.INITIALIZING
        session.failure = CharacterSessionFailure(
            code=code,
            stage="character_claim_failed",
            reason="fake_failure",
            message="target initialization failed",
        )
        session.begin_closing(terminal_state=CharacterSessionState.FAILED)
        session.finish_terminalization()
        self.session_event.emit((session, "session_failed"))


class IndependentBarrierSessionManager(FakeSessionManager):
    """Expose logical and Runtime completion in either order for F4 barriers."""

    def __init__(self) -> None:
        super().__init__()
        self.terminal_sessions: set[str] = set()
        self.retired_sessions: set[str] = set()

    def is_session_terminal(self, session: CharacterSession) -> bool:
        return session.character_session_id in self.terminal_sessions

    def runtime_retirement_complete(self, session: CharacterSession) -> bool:
        return session.character_session_id in self.retired_sessions

    def finish_logical_barrier(self, session: CharacterSession) -> None:
        self.terminal_sessions.add(session.character_session_id)
        self.session_event.emit((session, "session_closed"))

    def finish_runtime_barrier(self, session: CharacterSession) -> None:
        self.retired_sessions.add(session.character_session_id)
        self.session_event.emit((session, "runtime_retired"))


class RetirementControlledTts(QObject):
    """Small deterministic worker-event surface used with the real C-C2 owner."""

    preload_succeeded = Signal(object)
    preload_failed = Signal(object)
    preload_cancelled = Signal(object)
    preload_worker_materialized = Signal(object)
    character_claim_succeeded = Signal(object)
    character_claim_failed = Signal(object)
    character_claim_cancelled = Signal(object)
    prepare_succeeded = Signal(object)
    prepare_failed = Signal(object)
    prepare_cancelled = Signal(object)
    runtime_lost = Signal(object)
    runtime_retired = Signal(object)
    prepared_voice_binding_invalidated = Signal(object)
    admission_closed = Signal()
    shutdown_started = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.is_closing = False
        self.accepts_new_requests = True
        self.worker_generation = 0
        self.runtime_generation: str | None = None
        self.character_session_id: str | None = None
        self.prepared_voice_binding = None
        self.preload_calls: list[dict[str, object]] = []
        self.retire_calls: list[dict[str, object]] = []

    def preload_character_session(self, **kwargs: object) -> TtsPreloadAcceptance:
        self.worker_generation += 1
        self.character_session_id = str(kwargs["character_session_id"])
        self.preload_calls.append(dict(kwargs))
        return TtsPreloadAcceptance(
            request_id=str(kwargs["request_id"]),
            worker_generation=self.worker_generation,
            accepted=True,
            physical_state=TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING,
        )

    def character_session_preload_worker_generation(
        self,
        *,
        request_id: str,
        character_session_id: str,
    ) -> int | None:
        del request_id, character_session_id
        return self.worker_generation

    def prepare_runtime_retirement(self, reason: str, **kwargs: object) -> bool:
        del reason, kwargs
        return True

    def retire_runtime(self, reason: str, **kwargs: object) -> bool:
        self.retire_calls.append({"reason": reason, **kwargs})
        return True

    def is_prepared_voice_binding_current(self, _binding: object) -> bool:
        return False

    def finish_retirement(self, session: CharacterSession) -> None:
        self.runtime_retired.emit(
            TtsRuntimeRetired(
                worker_generation=int(session.worker_generation),
                character_session_id=session.character_session_id,
                reason="character_switch",
            )
        )


class FakeChatOwner:
    def __init__(self, coordinator: CharacterActivationCoordinator) -> None:
        self.coordinator = coordinator
        self.cancelled: list[tuple[object, str]] = []
        self.bound: list[ActivationAttempt] = []
        self.visible_callbacks: list[str] = []

    def cancel_chat_requests_for_activation(
        self,
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        self.cancelled.append((activation_id, reason))
        return ("chat",)

    def bind_chat_activation(self, activation: ActivationAttempt) -> bool:
        if not self.coordinator.has_authority(activation):
            return False
        self.bound.append(activation)
        return True

    def deliver_late(self, activation: ActivationAttempt, value: str) -> None:
        if self.coordinator.has_authority(activation):
            self.visible_callbacks.append(value)


class RegistryChatOwner:
    """Small owner adapter that retains the real C-C3 request registry."""

    def __init__(self, coordinator: CharacterActivationCoordinator) -> None:
        self.registry = ActivationOwnedChatRequestRegistry(coordinator)
        self.cancelled: list[tuple[object, str, tuple[str, ...]]] = []

    def accept(
        self,
        activation: ActivationAttempt,
        request_id: str,
    ) -> ActivationOwnedChatRequest | None:
        return self.registry.accept(activation, request_id=request_id)

    def bind_chat_activation(self, activation: ActivationAttempt) -> bool:
        return self.registry.can_accept(activation)

    def cancel_chat_requests_for_activation(
        self,
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        requests = self.registry.requests_for_activation(
            activation_id  # type: ignore[arg-type]
        )
        request_ids = tuple(request.request_id for request in requests)
        for request in requests:
            assert self.registry.release(request)
        self.cancelled.append((activation_id, reason, request_ids))
        return request_ids


class FakeSpeechOwner:
    def __init__(self, coordinator: CharacterActivationCoordinator) -> None:
        self.coordinator = coordinator
        self.invalidated: list[tuple[object, str]] = []
        self.visible_callbacks: list[str] = []

    def invalidate_activation(
        self,
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        self.invalidated.append((activation_id, reason))
        return ("speech",)

    def deliver_late(self, activation: ActivationAttempt, value: str) -> None:
        if self.coordinator.has_authority(activation):
            self.visible_callbacks.append(value)


class ProgressSpeechOwner(QObject):
    activation_cleanup_progress = Signal(object)

    def __init__(self, coordinator: CharacterActivationCoordinator) -> None:
        super().__init__()
        self.coordinator = coordinator
        self.invalidated: list[tuple[object, str]] = []
        self.held: set[object] = set()

    def invalidate_activation(
        self,
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        self.invalidated.append((activation_id, reason))
        if activation_id in self.held:
            raise RuntimeError("exact Speech cleanup is still pending")
        return ("speech",)

    def complete(self, activation_id: object) -> None:
        self.held.discard(activation_id)
        self.activation_cleanup_progress.emit(activation_id)


@dataclass(frozen=True)
class FakeArtifact:
    activation_id: object


@dataclass(frozen=True)
class FakePlaybackItem:
    item_id: str
    artifact_ownership: FakeArtifact


class FakePlaybackQueue(QObject):
    item_released = Signal(object)
    item_terminal = Signal(object)
    quiescence_changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.current: FakePlaybackItem | None = None
        self.pending: tuple[FakePlaybackItem, ...] = ()

    def play_for(self, activation: ActivationAttempt) -> FakePlaybackItem:
        item = FakePlaybackItem("playback", FakeArtifact(activation.activation_id))
        self.current = item
        return item

    def release(self) -> None:
        item = self.current
        assert item is not None
        self.current = None
        self.item_released.emit(item)
        self.quiescence_changed.emit()


class SpeechAdmissionTts(QObject):
    generation_succeeded = Signal(object)
    generation_failed = Signal(object)
    generation_cancelled = Signal(object)
    generation_request_accepted = Signal(object)
    request_physically_completed = Signal(object)


class HeldGenerationTts(SpeechAdmissionTts):
    def __init__(self) -> None:
        super().__init__()
        self.identity: TtsAcceptedRequestIdentity | None = None

    @property
    def is_closing(self) -> bool:
        return False

    def generate(
        self,
        text: str,
        reference_audio: Path,
        settings: object,
        *,
        request_id: str,
        **_kwargs: object,
    ) -> str:
        del text, reference_audio, settings
        self.identity = TtsAcceptedRequestIdentity(request_id, f"reservation-{request_id}")
        self.generation_request_accepted.emit(self.identity)
        return request_id

    def cancel_pending(self, request_ids: tuple[str, ...]) -> CancelPendingResult:
        return CancelPendingResult((), request_ids, ())

    def finish_generation(self) -> None:
        identity = self.identity
        assert identity is not None
        self.generation_failed.emit(
            TtsFailure(
                identity.request_id,
                "cancelled",
                "held generation stopped",
                accepted_request=identity,
            )
        )
        self.request_physically_completed.emit(identity)


class SpeechAdmissionQueue(QObject):
    item_started = Signal(object)
    item_released = Signal(object)
    item_terminal = Signal(object)


class IntegratedControlledTts(RetirementControlledTts):
    generation_succeeded = Signal(object)
    generation_failed = Signal(object)
    generation_cancelled = Signal(object)
    generation_request_accepted = Signal(object)
    request_physically_completed = Signal(object)


class HeldReleaseMediaPlayer(QObject):
    errorOccurred = Signal(object, str)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    positionChanged = Signal(int)
    releaseCompleted = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.state = QMediaPlayer.PlaybackState.StoppedState
        self.audio_output: object | None = None

    def setAudioOutput(self, output: object | None) -> None:
        self.audio_output = output

    def playbackState(self) -> QMediaPlayer.PlaybackState:
        return self.state

    def stop(self) -> None:
        self.state = QMediaPlayer.PlaybackState.StoppedState

    def setSource(self, _source: QUrl) -> None:
        return

    def play(self) -> None:
        self.state = QMediaPlayer.PlaybackState.PlayingState
        self.playbackStateChanged.emit(self.state)

    def deleteLater(self) -> None:
        # The test owns the physical destruction boundary explicitly.
        return

    def finish_release(self) -> None:
        self.releaseCompleted.emit()


@dataclass
class Harness:
    coordinator: CharacterActivationCoordinator
    sessions: FakeSessionManager
    chat: FakeChatOwner
    speech: FakeSpeechOwner
    playback: FakePlaybackQueue
    orchestrator: CharacterActivationOrchestrator
    activation_a: ActivationAttempt
    session_a: CharacterSession | None


def make_harness(
    *,
    a_text_only: bool = False,
    speech_factory: Callable[[CharacterActivationCoordinator], FakeSpeechOwner] = FakeSpeechOwner,
) -> Harness:
    coordinator = CharacterActivationCoordinator()
    plan_a = make_plan("a", text_only=a_text_only)
    accepted = coordinator.accept(plan_a)
    assert accepted.attempt is not None
    activation_a = accepted.attempt
    assert coordinator.commit(activation_a).outcome.value == "committed"
    sessions = FakeSessionManager()
    session_a = None if a_text_only else sessions.install_active(plan_a)
    if session_a is not None:
        gate = coordinator.speech_start_gate
        gate.attach_session_source()
        gate.bind_session(session_a)
        session_a.worker_generation = 1
        session_a.runtime_generation = "fixture-runtime"
        binding = SimpleNamespace(
            worker_generation=1,
            runtime_generation="fixture-runtime",
            character_session_id=session_a.character_session_id,
            prepared_voice_id=f"fixture-voice-{session_a.character_session_id}",
            reference_revision="fixture-reference",
        )
        session_a.neutral_binding = binding
        gate.publish_realization(binding, 1)
        assert gate.publish_ready(activation_a, session_a, binding) is not None
    chat = FakeChatOwner(coordinator)
    speech = speech_factory(coordinator)
    playback = FakePlaybackQueue()
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        sessions,  # type: ignore[arg-type]
        chat_owner=chat,
        speech_owner=speech,
        playback_queue=playback,
    )
    return Harness(
        coordinator,
        sessions,
        chat,
        speech,
        playback,
        orchestrator,
        activation_a,
        session_a,
    )


def test_e4_real_session_readiness_controls_exact_speech_start() -> None:
    harness = make_harness()
    activation = harness.activation_a
    session = harness.session_a
    assert session is not None
    assert harness.coordinator.can_start_speech(activation)
    speech = AssistantSpeechPipeline(
        SpeechAdmissionTts(),  # type: ignore[arg-type]
        SpeechAdmissionQueue(),  # type: ignore[arg-type]
        activation_authorized=harness.coordinator.can_start_work,
    )
    request = ActivationOwnedChatRequestRegistry(harness.coordinator).accept(
        activation, request_id="e4-ready"
    )
    assert request is not None
    assert speech.begin_interaction(
        "e4-ready", chat_request=request, reference_audio=Path("voice-a.wav")
    )
    harness.sessions.lose_readiness(session)
    harness.coordinator.speech_start_gate.revoke_session(session)
    assert not harness.coordinator.can_start_speech(activation)
    assert not speech.begin_interaction(
        "e4-not-ready",
        chat_request=ActivationOwnedChatRequest("e4-not-ready", activation),
        reference_audio=Path("voice-a.wav"),
    )
    assert speech.invalidate_activation(activation.activation_id) == ("e4-ready",)
    assert speech.interaction_status("e4-ready") is SpeechInteractionStatus.CANCELLED


def make_independent_barrier_harness() -> Harness:
    coordinator = CharacterActivationCoordinator()
    plan_a = make_plan("a", text_only=True)
    accepted = coordinator.accept(plan_a)
    assert accepted.attempt is not None
    activation_a = accepted.attempt
    assert coordinator.commit(activation_a).outcome.value == "committed"
    sessions = IndependentBarrierSessionManager()
    chat = FakeChatOwner(coordinator)
    speech = FakeSpeechOwner(coordinator)
    playback = FakePlaybackQueue()
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        sessions,  # type: ignore[arg-type]
        chat_owner=chat,
        speech_owner=speech,
        playback_queue=playback,
    )
    return Harness(
        coordinator,
        sessions,
        chat,
        speech,
        playback,
        orchestrator,
        activation_a,
        None,
    )


def unique_stages(
    orchestrator: CharacterActivationOrchestrator,
) -> list[CharacterSwitchStage]:
    stages: list[CharacterSwitchStage] = []
    for snapshot in orchestrator.stage_history:
        if not stages or stages[-1] is not snapshot.stage:
            stages.append(snapshot.stage)
    return stages


def retire_old_a(harness: Harness) -> None:
    assert harness.session_a is not None
    harness.sessions.finish_logical_close(harness.session_a)
    harness.sessions.finish_retirement(harness.session_a)


def test_a15_01_pending_same_character_speech_cleanup_redrives(
    qapp: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="app.services.character_activation_orchestrator")
    tts = HeldGenerationTts()
    pipelines: list[AssistantSpeechPipeline] = []

    def make_speech(coordinator: CharacterActivationCoordinator) -> AssistantSpeechPipeline:
        pipeline = AssistantSpeechPipeline(
            tts,  # type: ignore[arg-type]
            SpeechAdmissionQueue(),  # type: ignore[arg-type]
            activation_authorized=coordinator.can_start_work,
        )
        pipelines.append(pipeline)
        return pipeline

    harness = make_harness(speech_factory=make_speech)  # type: ignore[arg-type]
    speech = pipelines[0]
    chat = RegistryChatOwner(harness.coordinator)
    harness.orchestrator._chat_owner = chat
    chat_request = chat.accept(harness.activation_a, "a15-b1")
    assert chat_request is not None
    assert speech.begin_interaction(
        "a15-b1", chat_request=chat_request, reference_audio=Path("voice-a.wav")
    )
    speech.feed_delta("a15-b1", "これは十分に長いテスト文章です。")
    speech.finish_interaction("a15-b1", "これは十分に長いテスト文章です。")
    assert tts.identity is not None

    result = harness.orchestrator.reactivate(make_plan("a"))
    assert result.attempt is not None
    assert result.attempt.activation_id != harness.activation_a.activation_id
    assert harness.orchestrator.operation is not None
    assert harness.orchestrator.operation.stage is CharacterSwitchStage.STOPPING_OLD_WORK
    old_id = harness.activation_a.activation_id
    obligation = harness.orchestrator._cleanup_obligations[old_id]
    assert obligation.speech_pending
    assert harness.orchestrator._cleanup_obligations[old_id] is obligation
    pending_logs = [
        record for record in caplog.records
        if record.name == "app.services.character_activation_orchestrator"
        and "Exact Speech cleanup" in record.getMessage()
    ]
    assert len(pending_logs) == 1
    assert pending_logs[0].levelname == "DEBUG"
    assert str(old_id) in pending_logs[0].getMessage()
    assert pending_logs[0].exc_info is None
    assert "remains pending" in pending_logs[0].getMessage()

    tts.finish_generation()
    qapp.processEvents()  # type: ignore[union-attr]
    assert speech.interaction_status("a15-b1") is SpeechInteractionStatus.CANCELLED
    assert not obligation.speech_pending
    assert harness.orchestrator.operation is not None
    assert harness.orchestrator.operation.stage is not CharacterSwitchStage.STOPPING_OLD_WORK
    assert not [record for record in caplog.records if record.levelno >= 40]


def test_a15_unexpected_speech_cleanup_logs_traceback_and_retains_owner(
    qapp: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="app.services.character_activation_orchestrator")
    harness = make_harness(a_text_only=True, speech_factory=ProgressSpeechOwner)
    assert isinstance(harness.speech, ProgressSpeechOwner)
    old_id = harness.activation_a.activation_id
    original_invalidate = harness.speech.invalidate_activation

    def fail_unexpectedly(
        activation_id: object, *, reason: str = "activation_superseded"
    ) -> tuple[str, ...]:
        assert activation_id == old_id
        raise ValueError("unexpected cleanup defect")

    harness.speech.invalidate_activation = fail_unexpectedly  # type: ignore[method-assign]
    result = harness.orchestrator.activate(make_plan("b", text_only=True))
    assert result.attempt is not None
    obligation = harness.orchestrator._cleanup_obligations[old_id]
    assert obligation.speech_pending
    assert harness.orchestrator.operation is not None
    assert harness.orchestrator.operation.stage is CharacterSwitchStage.STOPPING_OLD_WORK
    failure_logs = [
        record for record in caplog.records
        if record.name == "app.services.character_activation_orchestrator"
        and "Exact Speech cleanup failed" in record.getMessage()
    ]
    assert len(failure_logs) == 1
    assert failure_logs[0].levelname == "ERROR"
    assert str(old_id) in failure_logs[0].getMessage()
    assert failure_logs[0].exc_info is not None
    assert failure_logs[0].exc_info[0] is ValueError
    assert "unexpected cleanup defect" in caplog.text

    harness.speech.invalidate_activation = original_invalidate  # type: ignore[method-assign]
    harness.speech.activation_cleanup_progress.emit(old_id)
    qapp.processEvents()  # type: ignore[union-attr]
    assert not obligation.speech_pending
    assert harness.orchestrator.operation is None


@pytest.mark.parametrize("same_character", [True, False])
@pytest.mark.parametrize("cleanup_first", [True, False])
def test_a15_exact_progress_is_order_independent(
    qapp: object, same_character: bool, cleanup_first: bool
) -> None:
    harness = make_harness(speech_factory=ProgressSpeechOwner)
    assert isinstance(harness.speech, ProgressSpeechOwner)
    old_id = harness.activation_a.activation_id
    harness.speech.held.add(old_id)
    if cleanup_first:
        harness.speech.complete(old_id)
        qapp.processEvents()  # type: ignore[union-attr]

    result = (
        harness.orchestrator.reactivate(make_plan("a"))
        if same_character
        else harness.orchestrator.activate(make_plan("b"))
    )
    assert result.attempt is not None
    assert result.attempt.activation_id != old_id
    if not cleanup_first:
        assert harness.orchestrator.operation is not None
        assert harness.orchestrator.operation.stage is CharacterSwitchStage.STOPPING_OLD_WORK
        harness.speech.activation_cleanup_progress.emit(ActivationId.create())
        qapp.processEvents()  # type: ignore[union-attr]
        assert harness.orchestrator.operation.stage is CharacterSwitchStage.STOPPING_OLD_WORK
        assert harness.sessions.close_calls == []
        harness.speech.complete(old_id)
        harness.speech.activation_cleanup_progress.emit(old_id)
        qapp.processEvents()  # type: ignore[union-attr]

    assert harness.orchestrator.operation is not None
    assert harness.orchestrator.operation.stage is not CharacterSwitchStage.STOPPING_OLD_WORK
    assert len(harness.sessions.close_calls) == 1
    assert harness.sessions.reserve_calls == ["a"]
    retire_old_a(harness)
    target_session = harness.sessions.current_session
    assert target_session is not None
    harness.sessions.make_ready(target_session)
    assert harness.coordinator.current is result.attempt
    assert harness.sessions.reserve_calls == ["a", "a" if same_character else "b"]
    assert len(harness.sessions.begin_calls) == 1
    assert harness.orchestrator.operation is None
    assert harness.orchestrator.cleanup_obligation_count == 1


def test_a15_stale_duplicate_and_superseded_progress(qapp: object) -> None:
    harness = make_harness(speech_factory=ProgressSpeechOwner)
    assert isinstance(harness.speech, ProgressSpeechOwner)
    old_id = harness.activation_a.activation_id
    harness.speech.held.add(old_id)
    b2 = harness.orchestrator.reactivate(make_plan("a"))
    assert b2.attempt is not None
    b3 = harness.orchestrator.activate(make_plan("b"))
    assert b3.attempt is not None
    assert not b2.attempt.has_authority

    harness.speech.activation_cleanup_progress.emit(ActivationId.create())
    qapp.processEvents()  # type: ignore[union-attr]
    assert harness.orchestrator.operation is not None
    assert harness.orchestrator.operation.activation_id == b3.attempt.activation_id
    assert harness.orchestrator.operation.stage is CharacterSwitchStage.STOPPING_OLD_WORK

    harness.speech.complete(old_id)
    harness.speech.activation_cleanup_progress.emit(old_id)
    qapp.processEvents()  # type: ignore[union-attr]
    assert harness.orchestrator.operation is not None
    assert harness.orchestrator.operation.activation_id == b3.attempt.activation_id
    assert harness.orchestrator.operation.stage is not CharacterSwitchStage.STOPPING_OLD_WORK
    assert len(harness.sessions.close_calls) == 1
    retire_old_a(harness)
    target_session = harness.sessions.current_session
    assert target_session is not None
    harness.sessions.make_ready(target_session)
    assert harness.coordinator.current is b3.attempt
    assert harness.sessions.reserve_calls == ["a", "b"]


def test_a15_b0_completion_cannot_wake_b2_waiting_on_b1(qapp: object) -> None:
    harness = make_harness(a_text_only=True, speech_factory=ProgressSpeechOwner)
    assert isinstance(harness.speech, ProgressSpeechOwner)
    b0 = harness.activation_a
    b1 = harness.orchestrator.reactivate(make_plan("a", text_only=True))
    assert b1.attempt is not None
    assert harness.coordinator.current is b1.attempt
    harness.speech.held.add(b1.attempt.activation_id)
    b2 = harness.orchestrator.reactivate(make_plan("a", text_only=True))
    assert b2.attempt is not None
    assert harness.orchestrator.operation is not None
    assert harness.orchestrator.operation.stage is CharacterSwitchStage.STOPPING_OLD_WORK

    harness.speech.complete(b0.activation_id)
    qapp.processEvents()  # type: ignore[union-attr]
    assert harness.orchestrator.operation is not None
    assert harness.orchestrator.operation.stage is CharacterSwitchStage.STOPPING_OLD_WORK
    assert harness.coordinator.current is None

    harness.speech.complete(b1.attempt.activation_id)
    qapp.processEvents()  # type: ignore[union-attr]
    assert harness.coordinator.current is b2.attempt
    assert harness.orchestrator.operation is None


def test_a15_shutdown_failure_text_only_and_playback_barriers(qapp: object) -> None:
    shutdown = make_harness(speech_factory=ProgressSpeechOwner)
    assert isinstance(shutdown.speech, ProgressSpeechOwner)
    shutdown.speech.held.add(shutdown.activation_a.activation_id)
    waiting = shutdown.orchestrator.reactivate(make_plan("a"))
    assert waiting.attempt is not None
    assert shutdown.coordinator.begin_shutdown()
    shutdown.speech.complete(shutdown.activation_a.activation_id)
    qapp.processEvents()  # type: ignore[union-attr]
    assert shutdown.coordinator.current is None
    assert shutdown.sessions.reserve_calls == ["a"]

    failure = make_harness(speech_factory=ProgressSpeechOwner)
    assert isinstance(failure.speech, ProgressSpeechOwner)
    failure.speech.held.add(failure.activation_a.activation_id)
    failed = failure.orchestrator.reactivate(make_plan("a"))
    assert failed.attempt is not None
    assert failure.coordinator.report_failure(
        failed.attempt,
        ActivationError(code="a15_failure", stage="stopping_old_work"),
        cleanup_status=ActivationCleanupStatus.PENDING,
    )
    failure.speech.complete(failure.activation_a.activation_id)
    qapp.processEvents()  # type: ignore[union-attr]
    assert failure.coordinator.current is None
    assert failure.sessions.reserve_calls == ["a"]

    text_only = make_harness(speech_factory=ProgressSpeechOwner)
    assert isinstance(text_only.speech, ProgressSpeechOwner)
    text_only.speech.held.add(text_only.activation_a.activation_id)
    selected = text_only.orchestrator.activate(make_plan("b", text_only=True))
    assert selected.attempt is not None
    text_only.speech.complete(text_only.activation_a.activation_id)
    qapp.processEvents()  # type: ignore[union-attr]
    retire_old_a(text_only)
    assert text_only.coordinator.current is selected.attempt
    assert text_only.sessions.reserve_calls == ["a"]

    playback = make_harness(speech_factory=ProgressSpeechOwner)
    assert isinstance(playback.speech, ProgressSpeechOwner)
    playback.speech.held.add(playback.activation_a.activation_id)
    playback.playback.play_for(playback.activation_a)
    selected = playback.orchestrator.activate(make_plan("b"))
    assert selected.attempt is not None
    playback.speech.complete(playback.activation_a.activation_id)
    qapp.processEvents()  # type: ignore[union-attr]
    assert playback.orchestrator.operation is not None
    assert (
        playback.orchestrator.operation.stage
        is CharacterSwitchStage.WAITING_OLD_PLAYBACK_RELEASE
    )
    assert playback.sessions.close_calls == []
    playback.playback.release()
    assert len(playback.sessions.close_calls) == 1


def test_a15_no_op_and_callback_reentry_do_not_resurrect(qapp: object) -> None:
    harness = make_harness(speech_factory=ProgressSpeechOwner)
    assert isinstance(harness.speech, ProgressSpeechOwner)
    no_op = harness.orchestrator.activate(make_plan("a"))
    assert no_op.outcome is ActivationRequestOutcome.NO_OP
    harness.speech.complete(harness.activation_a.activation_id)
    qapp.processEvents()  # type: ignore[union-attr]
    assert harness.orchestrator.operation is None
    assert harness.sessions.reserve_calls == ["a"]

    harness.speech.held.add(harness.activation_a.activation_id)
    b2 = harness.orchestrator.reactivate(make_plan("a"))
    assert b2.attempt is not None
    b3: list[ActivationAttempt] = []

    def supersede_on_progress(_activation_id: object) -> None:
        if b3:
            return
        harness.speech.invalidate_activation(harness.activation_a.activation_id)
        harness.orchestrator._request_advance()
        selected = harness.orchestrator.activate(make_plan("b"))
        assert selected.attempt is not None
        b3.append(selected.attempt)

    harness.speech.activation_cleanup_progress.connect(supersede_on_progress)
    harness.speech.complete(harness.activation_a.activation_id)
    qapp.processEvents()  # type: ignore[union-attr]
    assert len(b3) == 1
    assert harness.coordinator.desired is b3[0]
    assert not b2.attempt.has_authority
    assert harness.orchestrator.operation is not None
    assert harness.orchestrator.operation.activation_id == b3[0].activation_id


def test_a15_1200_event_driven_redrive_lifecycles(
    qapp: object, caplog: pytest.LogCaptureFixture
) -> None:
    # Every case owns a fresh coordinator and one bounded live operation.
    caplog.set_level("CRITICAL", logger="app.services.character_activation_orchestrator")
    scenarios = 12
    cycles = 100 * scenarios
    completed = 0
    maximum_obligations = 0
    maximum_reentry_depth = 0
    for index in range(cycles):
        scenario = index % scenarios
        harness = make_harness(speech_factory=ProgressSpeechOwner)
        assert isinstance(harness.speech, ProgressSpeechOwner)
        advance_depth = 0
        original_advance_once = harness.orchestrator._advance_once

        def tracked_advance_once() -> bool:
            nonlocal advance_depth, maximum_reentry_depth
            advance_depth += 1
            maximum_reentry_depth = max(maximum_reentry_depth, advance_depth)
            try:
                return original_advance_once()
            finally:
                advance_depth -= 1

        harness.orchestrator._advance_once = tracked_advance_once  # type: ignore[method-assign]
        old_id = harness.activation_a.activation_id
        if scenario != 2:
            harness.speech.held.add(old_id)
        if scenario == 2:
            harness.speech.complete(old_id)
            qapp.processEvents()  # type: ignore[union-attr]
        if scenario == 9:
            harness.playback.play_for(harness.activation_a)

        if scenario in {0, 2, 3, 4, 5, 6, 8, 10}:
            result = harness.orchestrator.reactivate(make_plan("a"))
        else:
            result = harness.orchestrator.activate(
                make_plan("b", text_only=scenario == 7)
            )
        assert result.attempt is not None
        if scenario != 2:
            assert harness.orchestrator.operation is not None
            assert harness.orchestrator.operation.stage is CharacterSwitchStage.STOPPING_OLD_WORK
        if scenario == 4:
            harness.speech.activation_cleanup_progress.emit(ActivationId.create())
            qapp.processEvents()  # type: ignore[union-attr]
            assert harness.orchestrator.operation is not None
            assert harness.orchestrator.operation.stage is CharacterSwitchStage.STOPPING_OLD_WORK
        if scenario in {5, 10}:
            if scenario == 10:
                harness.speech.activation_cleanup_progress.connect(
                    lambda _id, owner=harness.orchestrator: owner.activate(make_plan("b"))
                )
            else:
                superseding = harness.orchestrator.activate(make_plan("b"))
                assert superseding.attempt is not None
        if scenario == 6:
            assert harness.coordinator.begin_shutdown()
        if scenario == 8:
            assert harness.coordinator.report_failure(
                result.attempt,
                ActivationError(code="a15_stress_failure", stage="stopping_old_work"),
                cleanup_status=ActivationCleanupStatus.PENDING,
            )

        maximum_obligations = max(
            maximum_obligations, harness.orchestrator.cleanup_obligation_count
        )
        pre_completion_drives = sum(
            activation_id == old_id
            for activation_id, _reason in harness.speech.invalidated
        )
        if scenario != 2:
            harness.speech.complete(old_id)
            if scenario == 3:
                harness.speech.activation_cleanup_progress.emit(old_id)
            qapp.processEvents()  # type: ignore[union-attr]
        post_completion_drives = sum(
            activation_id == old_id
            for activation_id, _reason in harness.speech.invalidated
        )
        if scenario not in {2, 6, 8}:
            assert post_completion_drives == pre_completion_drives + 1
        maximum_obligations = max(
            maximum_obligations, harness.orchestrator.cleanup_obligation_count
        )
        assert advance_depth == 0
        if scenario in {6, 8}:
            assert harness.sessions.reserve_calls == ["a"]
            assert harness.coordinator.current is None
            continue
        if scenario == 9:
            assert harness.orchestrator.operation is not None
            assert (
                harness.orchestrator.operation.stage
                is CharacterSwitchStage.WAITING_OLD_PLAYBACK_RELEASE
            )
            harness.playback.release()
        assert harness.orchestrator.operation is not None
        assert harness.orchestrator.operation.stage is not CharacterSwitchStage.STOPPING_OLD_WORK
        retire_old_a(harness)
        if scenario != 7:
            target_session = harness.sessions.current_session
            assert target_session is not None
            harness.sessions.make_ready(target_session)
            assert len(harness.sessions.begin_calls) == 1
            assert len(harness.sessions.reserve_calls) == 2
        else:
            assert harness.sessions.reserve_calls == ["a"]
        if scenario in {5, 10}:
            assert harness.coordinator.current is not result.attempt
            assert harness.coordinator.current is not None
            assert harness.coordinator.current.plan.character_id == "b"
        else:
            assert harness.coordinator.current is result.attempt
        assert harness.orchestrator.operation is None
        completed += 1

    assert completed == cycles - 200
    assert maximum_obligations <= 3
    assert maximum_reentry_depth == 1


def test_a15_real_qprocess_terminal_redrives_same_character(qapp: object) -> None:
    tts = HeldGenerationTts()
    pipelines: list[AssistantSpeechPipeline] = []

    def make_speech(coordinator: CharacterActivationCoordinator) -> AssistantSpeechPipeline:
        pipeline = AssistantSpeechPipeline(
            tts,  # type: ignore[arg-type]
            SpeechAdmissionQueue(),  # type: ignore[arg-type]
            activation_authorized=coordinator.can_start_work,
        )
        pipelines.append(pipeline)
        return pipeline

    harness = make_harness(speech_factory=make_speech)  # type: ignore[arg-type]
    speech = pipelines[0]
    chat = RegistryChatOwner(harness.coordinator)
    harness.orchestrator._chat_owner = chat
    request = chat.accept(harness.activation_a, "a15-qprocess-b1")
    assert request is not None
    assert speech.begin_interaction(
        "a15-qprocess-b1", chat_request=request, reference_audio=Path("voice-a.wav")
    )
    speech.feed_delta("a15-qprocess-b1", "これは十分に長いテスト文章です。")
    speech.finish_interaction("a15-qprocess-b1", "これは十分に長いテスト文章です。")
    assert tts.identity is not None

    process = QProcess()
    process.finished.connect(lambda _code, _status: tts.finish_generation())
    process.start(sys.executable, ["-c", "import sys; sys.stdin.read(1)"])
    assert process.waitForStarted(5000)
    result = harness.orchestrator.reactivate(make_plan("a"))
    assert result.attempt is not None
    assert harness.orchestrator.operation is not None
    assert harness.orchestrator.operation.stage is CharacterSwitchStage.STOPPING_OLD_WORK
    process.write(b"x")
    assert process.waitForBytesWritten(5000)
    assert process.waitForFinished(5000)
    qapp.processEvents()  # type: ignore[union-attr]
    assert process.state() is QProcess.ProcessState.NotRunning
    assert speech.interaction_status("a15-qprocess-b1") is SpeechInteractionStatus.CANCELLED
    assert harness.orchestrator.operation is not None
    assert harness.orchestrator.operation.stage is not CharacterSwitchStage.STOPPING_OLD_WORK


def test_c5_a_clean_a_to_b_enforces_exact_stage_order() -> None:
    harness = make_harness()
    old_playback = harness.playback.play_for(harness.activation_a)

    result = harness.orchestrator.activate(make_plan("b"))
    assert result.attempt is not None
    activation_b = result.attempt
    assert harness.orchestrator.operation is not None
    assert (
        harness.orchestrator.operation.old_session_id
        == harness.session_a.character_session_id
    )
    assert harness.chat.cancelled == [
        (harness.activation_a.activation_id, "activation_superseded")
    ]
    assert harness.speech.invalidated == [
        (harness.activation_a.activation_id, "activation_superseded")
    ]
    assert harness.sessions.close_calls == []

    harness.playback.release()
    assert (
        old_playback.artifact_ownership.activation_id
        == harness.activation_a.activation_id
    )
    assert harness.sessions.close_calls[0][0] == harness.session_a.character_session_id
    retire_old_a(harness)
    session_b = harness.sessions.current_session
    assert session_b is not None and session_b is not harness.session_a
    assert harness.sessions.reserve_calls == ["a", "b"]
    assert harness.sessions.begin_calls == [session_b.character_session_id]

    harness.sessions.make_ready(session_b)
    assert harness.coordinator.current is activation_b
    assert harness.chat.bound == [activation_b]
    assert unique_stages(harness.orchestrator) == [
        CharacterSwitchStage.STOPPING_OLD_WORK,
        CharacterSwitchStage.WAITING_OLD_PLAYBACK_RELEASE,
        CharacterSwitchStage.CLOSING_OLD_SESSION,
        CharacterSwitchStage.WAITING_OLD_SESSION_TERMINAL,
        CharacterSwitchStage.WAITING_OLD_RUNTIME_RETIREMENT,
        CharacterSwitchStage.RESERVING_TARGET_SESSION,
        CharacterSwitchStage.INITIALIZING_TARGET_SESSION,
        CharacterSwitchStage.WAITING_TARGET_READY,
        CharacterSwitchStage.COMMITTING_TARGET,
    ]


def test_c5_b_target_runtime_never_begins_before_old_physical_retirement() -> None:
    harness = make_harness()
    harness.orchestrator.activate(make_plan("b"))
    assert harness.session_a is not None
    harness.sessions.finish_logical_close(harness.session_a)

    assert harness.sessions.reserve_calls == ["a"]
    assert harness.sessions.begin_calls == []
    assert (
        harness.orchestrator.operation.stage
        is CharacterSwitchStage.WAITING_OLD_RUNTIME_RETIREMENT
    )

    harness.sessions.finish_retirement(harness.session_a)
    assert harness.sessions.reserve_calls == ["a", "b"]
    assert len(harness.sessions.begin_calls) == 1


def test_c5_b_real_session_manager_waits_for_fake_worker_retired_event(
    tmp_path: Path,
) -> None:
    reference_a = tmp_path / "a.wav"
    reference_b = tmp_path / "b.wav"
    reference_a.write_bytes(b"a")
    reference_b.write_bytes(b"b")
    plan_a = make_plan("a", reference_audio=reference_a)
    plan_b = make_plan("b", reference_audio=reference_b)
    tts = RetirementControlledTts()
    manager = CharacterSessionManager(tts)  # type: ignore[arg-type]
    session_a = manager.reserve_session(plan_a)
    assert manager.begin_session(session_a) is SessionBeginResult.STARTED
    session_a.state = CharacterSessionState.ACTIVE

    coordinator = CharacterActivationCoordinator()
    accepted_a = coordinator.accept(plan_a)
    assert accepted_a.attempt is not None
    coordinator.commit(accepted_a.attempt)
    orchestrator = CharacterActivationOrchestrator(coordinator, manager)

    result_b = orchestrator.activate(plan_b)
    assert result_b.attempt is not None
    assert manager.is_session_terminal(session_a) is False
    assert manager.runtime_retirement_complete(session_a) is False
    assert len(tts.preload_calls) == 1
    assert tts.retire_calls[0]["character_session_id"] == (
        session_a.character_session_id
    )

    tts.finish_retirement(session_a)
    assert manager.is_session_terminal(session_a)
    assert manager.runtime_retirement_complete(session_a)
    assert len(tts.preload_calls) == 2
    assert manager.current_session is not session_a
    assert manager.current_session.spec.character_id == "b"


def test_c5_c_b_superseded_by_c_during_a_cleanup_never_allocates_b() -> None:
    harness = make_harness()
    result_b = harness.orchestrator.activate(make_plan("b"))
    result_c = harness.orchestrator.activate(make_plan("c"))
    assert result_b.attempt is not None and result_c.attempt is not None
    assert not result_b.attempt.has_authority

    retire_old_a(harness)
    assert harness.sessions.reserve_calls == ["a", "c"]
    session_c = harness.sessions.current_session
    assert session_c is not None
    harness.sessions.make_ready(session_c)
    assert harness.coordinator.current is result_c.attempt
    assert harness.coordinator.current is not result_b.attempt


def test_c5_d_b_superseded_after_begin_is_exactly_retired_before_c() -> None:
    harness = make_harness()
    result_b = harness.orchestrator.activate(make_plan("b"))
    retire_old_a(harness)
    session_b = harness.sessions.current_session
    assert session_b is not None and result_b.attempt is not None

    result_c = harness.orchestrator.activate(make_plan("c"))
    assert result_c.attempt is not None
    assert harness.sessions.close_calls[-1][0] == session_b.character_session_id
    assert harness.sessions.reserve_calls == ["a", "b"]
    harness.sessions.finish_logical_close(session_b)
    harness.sessions.finish_retirement(session_b)
    assert harness.sessions.reserve_calls == ["a", "b", "c"]

    session_c = harness.sessions.current_session
    assert session_c is not None
    harness.sessions.make_ready(session_c)
    assert harness.coordinator.current is result_c.attempt
    assert harness.coordinator.current is not result_b.attempt


def test_c5_e_f_late_a_chat_and_speech_callbacks_are_cleanup_only() -> None:
    harness = make_harness()
    harness.orchestrator.activate(make_plan("b"))

    harness.chat.deliver_late(harness.activation_a, "old-chat")
    harness.speech.deliver_late(harness.activation_a, "old-speech")
    assert harness.chat.visible_callbacks == []
    assert harness.speech.visible_callbacks == []


def test_c5_g_failure_before_session_allocation_settles_admitted_domains() -> None:
    harness = make_harness(a_text_only=True)
    harness.sessions.reserve_error = RuntimeError("reserve failed")
    result = harness.orchestrator.activate(make_plan("b"))
    assert result.attempt is not None

    snapshot = harness.coordinator.snapshot
    assert isinstance(snapshot, FailedSnapshot)
    assert snapshot.cleanup_status is ActivationCleanupStatus.COMPLETE
    assert harness.sessions.sessions == []
    activation_id = result.attempt.activation_id
    assert [call for call in harness.chat.cancelled if call[0] == activation_id] == [
        (activation_id, "activation_failed")
    ]
    assert [
        call for call in harness.speech.invalidated if call[0] == activation_id
    ] == [(activation_id, "activation_failed")]


def test_c5_h_failure_after_allocation_is_visible_before_cleanup_completes() -> None:
    harness = make_harness(a_text_only=True)
    result = harness.orchestrator.activate(make_plan("b"))
    assert result.attempt is not None
    session_b = harness.sessions.current_session
    assert session_b is not None

    harness.sessions.fail_initialization(session_b)
    snapshot = harness.coordinator.snapshot
    assert isinstance(snapshot, FailedSnapshot)
    assert snapshot.cleanup_status is ActivationCleanupStatus.PENDING

    harness.sessions.finish_retirement(session_b)
    snapshot = harness.coordinator.snapshot
    assert isinstance(snapshot, FailedSnapshot)
    assert snapshot.cleanup_status is ActivationCleanupStatus.COMPLETE


def test_c5_i_claim_or_lora_failure_runtime_is_retired_and_never_reused() -> None:
    harness = make_harness(a_text_only=True)
    result_b = harness.orchestrator.activate(make_plan("b"))
    assert result_b.attempt is not None
    failed_session = harness.sessions.current_session
    assert failed_session is not None
    harness.sessions.fail_initialization(failed_session, code="lora_apply_failed")

    result_c = harness.orchestrator.activate(make_plan("c"))
    assert result_c.attempt is not None
    assert harness.sessions.current_session is failed_session
    harness.sessions.finish_retirement(failed_session)
    replacement = harness.sessions.current_session
    assert replacement is not None and replacement is not failed_session
    assert replacement.spec.character_id == "c"


def test_c5_j_readiness_is_rechecked_after_committing_stage_callback() -> None:
    harness = make_harness(a_text_only=True)
    result = harness.orchestrator.activate(make_plan("b"))
    assert result.attempt is not None
    session_b = harness.sessions.current_session
    assert session_b is not None

    def revoke_readiness(snapshot: object) -> None:
        if getattr(snapshot, "stage", None) is CharacterSwitchStage.COMMITTING_TARGET:
            harness.sessions.lose_readiness(session_b)

    harness.orchestrator.stage_changed.connect(revoke_readiness)
    harness.sessions.make_ready(session_b)
    assert harness.coordinator.current is None
    assert harness.coordinator.desired is result.attempt
    assert (
        harness.orchestrator.operation.stage
        is CharacterSwitchStage.WAITING_TARGET_READY
    )

    harness.orchestrator.stage_changed.disconnect(revoke_readiness)
    harness.sessions.make_ready(session_b)
    assert harness.coordinator.current is result.attempt


@pytest.mark.parametrize(
    "point",
    ["old_cleanup", "old_retirement", "target_initializing", "commit_boundary"],
)
def test_c5_k_shutdown_is_monotonic_during_major_switch_stages(point: str) -> None:
    harness = make_harness()
    result = harness.orchestrator.activate(make_plan("b"))
    assert result.attempt is not None
    if point == "old_cleanup":
        harness.coordinator.begin_shutdown()
    elif point == "old_retirement":
        assert harness.session_a is not None
        harness.sessions.finish_logical_close(harness.session_a)
        harness.coordinator.begin_shutdown()
        harness.sessions.finish_retirement(harness.session_a)
    else:
        retire_old_a(harness)
        session_b = harness.sessions.current_session
        assert session_b is not None
        if point == "target_initializing":
            harness.coordinator.begin_shutdown()
        else:
            harness.orchestrator.stage_changed.connect(
                lambda snapshot: (
                    harness.coordinator.begin_shutdown()
                    if snapshot.stage is CharacterSwitchStage.COMMITTING_TARGET
                    else None
                )
            )
            harness.sessions.make_ready(session_b)

    assert harness.coordinator.snapshot.state is ProductActivationState.SHUTTING_DOWN
    assert harness.coordinator.current is None
    assert harness.coordinator.desired is None
    assert harness.chat.bound == []


def test_c5_l_explicit_text_only_commits_without_fabricating_session() -> None:
    harness = make_harness()
    result = harness.orchestrator.activate(make_plan("b", text_only=True))
    assert result.attempt is not None
    retire_old_a(harness)

    assert harness.coordinator.current is result.attempt
    assert harness.coordinator.snapshot.state is ProductActivationState.TEXT_ONLY
    assert harness.sessions.reserve_calls == ["a"]


def test_c5_m_retry_uses_fresh_attempt_and_waits_for_failed_runtime() -> None:
    harness = make_harness(a_text_only=True)
    result_b = harness.orchestrator.activate(make_plan("b"))
    assert result_b.attempt is not None
    failed_session = harness.sessions.current_session
    assert failed_session is not None
    harness.sessions.fail_initialization(failed_session)

    retry = harness.orchestrator.retry(result_b.attempt)
    assert retry.outcome is ActivationRequestOutcome.ACCEPTED
    assert retry.attempt is not None
    assert retry.attempt.activation_id != result_b.attempt.activation_id
    assert harness.sessions.reserve_calls == ["b"]

    harness.sessions.finish_retirement(failed_session)
    retried_session = harness.sessions.current_session
    assert retried_session is not None and retried_session is not failed_session
    assert harness.sessions.reserve_calls == ["b", "b"]


def test_c5_n_same_target_dedupes_but_explicit_reactivation_is_fresh() -> None:
    harness = make_harness()
    no_op = harness.orchestrator.activate(make_plan("a"))
    assert no_op.outcome is ActivationRequestOutcome.NO_OP
    assert harness.sessions.close_calls == []

    fresh = harness.orchestrator.reactivate(make_plan("a"))
    assert fresh.outcome is ActivationRequestOutcome.ACCEPTED
    assert fresh.attempt is not None
    assert fresh.attempt.activation_id != harness.activation_a.activation_id
    assert harness.sessions.close_calls[-1][0] == harness.session_a.character_session_id


def test_c5f1_a_same_desired_before_session_allocation_is_side_effect_free() -> None:
    harness = make_harness()
    harness.playback.play_for(harness.activation_a)
    accepted = harness.orchestrator.activate(make_plan("b"))
    operation = harness.orchestrator._operation
    assert accepted.attempt is not None and operation is not None
    cleanup_counts = (len(harness.chat.cancelled), len(harness.speech.invalidated))

    duplicate = harness.orchestrator.activate(make_plan("b"))

    assert duplicate.outcome is ActivationRequestOutcome.NO_OP
    assert duplicate.attempt is accepted.attempt
    assert harness.orchestrator._operation is operation
    assert harness.sessions.reserve_calls == ["a"]
    assert harness.sessions.close_calls == []
    assert cleanup_counts == (
        len(harness.chat.cancelled),
        len(harness.speech.invalidated),
    )
    assert all(
        activation_id != accepted.attempt.activation_id
        for activation_id, _reason in harness.speech.invalidated
    )


def test_c5f1_b_same_desired_during_initialization_preserves_exact_session() -> None:
    harness = make_harness()
    accepted = harness.orchestrator.activate(make_plan("b"))
    assert accepted.attempt is not None
    retire_old_a(harness)
    session_b = harness.sessions.current_session
    operation = harness.orchestrator._operation
    assert session_b is not None and operation is not None
    assert session_b.state is CharacterSessionState.INITIALIZING

    duplicate = harness.orchestrator.activate(make_plan("b"))

    assert duplicate.outcome is ActivationRequestOutcome.NO_OP
    assert harness.orchestrator._operation is operation
    assert harness.sessions.current_session is session_b
    assert session_b.state is CharacterSessionState.INITIALIZING
    assert harness.sessions.reserve_calls == ["a", "b"]
    assert harness.sessions.begin_calls == [session_b.character_session_id]
    assert all(
        call[0] != session_b.character_session_id
        for call in harness.sessions.close_calls
    )
    harness.sessions.make_ready(session_b)
    assert harness.coordinator.current is accepted.attempt


def test_c5f1_c_duplicate_selection_preserves_real_c4_speech_admission(
    qapp: object,
) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    plan_a = make_plan("a")
    accepted_a = coordinator.accept(plan_a)
    assert accepted_a.attempt is not None
    assert coordinator.commit(accepted_a.attempt).outcome.value == "committed"
    sessions = FakeSessionManager()
    session_a = sessions.install_active(plan_a)
    chat = FakeChatOwner(coordinator)
    playback = FakePlaybackQueue()
    pipeline = AssistantSpeechPipeline(
        SpeechAdmissionTts(),  # type: ignore[arg-type]
        SpeechAdmissionQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.has_authority,
    )
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        sessions,  # type: ignore[arg-type]
        chat_owner=chat,
        speech_owner=pipeline,
        playback_queue=playback,
    )

    accepted_b = orchestrator.activate(make_plan("b"))
    assert accepted_b.attempt is not None
    sessions.finish_logical_close(session_a)
    sessions.finish_retirement(session_a)
    session_b = sessions.current_session
    assert session_b is not None
    duplicate = orchestrator.activate(make_plan("b"))
    assert duplicate.outcome is ActivationRequestOutcome.NO_OP
    sessions.make_ready(session_b)
    assert coordinator.current is accepted_b.attempt

    request = ActivationOwnedChatRequestRegistry(coordinator).accept(
        accepted_b.attempt, request_id="interaction-b"
    )
    assert request is not None
    assert pipeline.begin_interaction(
        "interaction-b",
        chat_request=request,
        reference_audio=Path("voice-b.wav"),
    )


def test_c5f1_d_playback_obligation_survives_runtime_retirement_and_supersession(
) -> None:
    harness = make_harness()
    harness.playback.play_for(harness.activation_a)
    accepted_b = harness.orchestrator.activate(make_plan("b"))
    assert accepted_b.attempt is not None and harness.session_a is not None
    harness.session_a.begin_closing()
    harness.sessions.finish_logical_close(harness.session_a)
    harness.sessions.finish_retirement(harness.session_a)

    accepted_c = harness.orchestrator.activate(make_plan("c"))
    assert accepted_c.attempt is not None
    assert harness.sessions.reserve_calls == ["a"]
    assert (
        harness.orchestrator.operation.stage
        is CharacterSwitchStage.WAITING_OLD_PLAYBACK_RELEASE
    )

    harness.playback.release()
    assert harness.sessions.reserve_calls == ["a", "c"]


def test_c5f1_d_real_c2_c4_physical_release_barrier_survives_supersession(
    qapp: object,
    tmp_path: Path,
) -> None:
    reference_a = tmp_path / "a.wav"
    reference_c = tmp_path / "c.wav"
    playback_path = tmp_path / "owned-a.wav"
    reference_a.write_bytes(b"a")
    reference_c.write_bytes(b"c")
    playback_path.write_bytes(b"wav")

    tts = IntegratedControlledTts()
    manager = CharacterSessionManager(tts)  # type: ignore[arg-type]
    plan_a = make_plan("a", reference_audio=reference_a)
    session_a = manager.reserve_session(plan_a)
    session_a.mark_initialization_begun()
    session_a.state = CharacterSessionState.ACTIVE
    coordinator = CharacterActivationCoordinator()
    accepted_a = coordinator.accept(plan_a)
    assert accepted_a.attempt is not None
    assert coordinator.commit(accepted_a.attempt).outcome.value == "committed"

    backend = HeldReleaseMediaPlayer()
    player = AudioPlayer(
        media_player=backend,  # type: ignore[arg-type]
        audio_output=QObject(),  # type: ignore[arg-type]
        backend_destroyed_connector=(
            lambda owned, callback: owned.releaseCompleted.connect(callback)
        ),
    )
    queue = AudioPlaybackQueue(player)
    pipeline = AssistantSpeechPipeline(
        tts,  # type: ignore[arg-type]
        queue,
        activation_authorized=coordinator.has_authority,
    )
    chat = FakeChatOwner(coordinator)
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        manager,
        chat_owner=chat,
        speech_owner=pipeline,
        playback_queue=queue,
    )

    chat_request = ActivationOwnedChatRequest("interaction-a", accepted_a.attempt)
    interaction = SpeechInteractionOwnership(chat_request)
    speech_request = SpeechRequestOwnership(interaction, "speech-a")
    artifact = AudioArtifactOwnership(
        speech_request,
        TtsAcceptedRequestIdentity("tts-a", "reservation-a"),
        playback_path,
    )
    queue.enqueue(
        playback_path,
        item_id="item-a",
        artifact_ownership=artifact,
        start_authorized=lambda: True,
    )
    qapp.processEvents()  # type: ignore[union-attr]
    assert queue.current is not None

    accepted_b = orchestrator.activate(make_plan("b"))
    assert accepted_b.attempt is not None
    queue.cancel_items(("item-a",))
    assert queue.current is not None
    session_a.begin_closing()
    session_a.finish_terminalization()
    session_a.finish_retirement()

    accepted_c = orchestrator.activate(
        make_plan("c", reference_audio=reference_c)
    )
    assert accepted_c.attempt is not None
    assert tts.preload_calls == []
    assert manager.current_session is session_a
    assert (
        orchestrator.operation.stage
        is CharacterSwitchStage.WAITING_OLD_PLAYBACK_RELEASE
    )

    backend.finish_release()
    assert len(tts.preload_calls) == 1
    assert manager.current_session is not session_a
    assert manager.current_session.spec.character_id == "c"


def test_c5f1_e_playback_obligation_survives_multiple_supersessions() -> None:
    harness = make_harness()
    harness.playback.play_for(harness.activation_a)
    harness.orchestrator.activate(make_plan("b"))
    assert harness.session_a is not None
    harness.session_a.begin_closing()
    harness.sessions.finish_logical_close(harness.session_a)
    harness.sessions.finish_retirement(harness.session_a)

    harness.orchestrator.activate(make_plan("c"))
    accepted_d = harness.orchestrator.activate(make_plan("d"))
    assert accepted_d.attempt is not None
    assert harness.sessions.reserve_calls == ["a"]
    assert (
        harness.orchestrator.operation.stage
        is CharacterSwitchStage.WAITING_OLD_PLAYBACK_RELEASE
    )

    harness.playback.release()
    assert harness.sessions.reserve_calls == ["a", "d"]


def test_c5f1_f_completed_playback_obligation_does_not_stale_block() -> None:
    harness = make_harness()
    harness.playback.play_for(harness.activation_a)
    harness.orchestrator.activate(make_plan("b"))
    harness.playback.release()
    assert (
        harness.orchestrator.operation.stage
        is not CharacterSwitchStage.WAITING_OLD_PLAYBACK_RELEASE
    )

    accepted_c = harness.orchestrator.activate(make_plan("c"))
    assert accepted_c.attempt is not None
    assert (
        harness.orchestrator.operation.stage
        is CharacterSwitchStage.WAITING_OLD_SESSION_TERMINAL
        or harness.orchestrator.operation.stage
        is CharacterSwitchStage.WAITING_OLD_RUNTIME_RETIREMENT
    )
    retire_old_a(harness)
    assert harness.sessions.reserve_calls == ["a", "c"]


def test_c5f1_g_nested_shutdown_during_real_begin_prevents_preload(
    tmp_path: Path,
) -> None:
    reference = tmp_path / "b.wav"
    reference.write_bytes(b"b")
    tts = RetirementControlledTts()
    manager = CharacterSessionManager(tts)  # type: ignore[arg-type]
    coordinator = CharacterActivationCoordinator()
    orchestrator = CharacterActivationOrchestrator(coordinator, manager)
    manager.current_session_changed.connect(
        lambda _session: coordinator.begin_shutdown()
    )

    result = orchestrator.activate(make_plan("b", reference_audio=reference))

    assert result.outcome is ActivationRequestOutcome.ACCEPTED
    assert coordinator.shutdown_started
    assert tts.preload_calls == []
    assert manager.current_session is not None
    assert manager.current_session.state in {
        CharacterSessionState.CLOSING,
        CharacterSessionState.CLOSED,
    }


def test_c5f1_h_shutdown_during_old_cleanup_never_reserves_target() -> None:
    harness = make_harness()
    harness.playback.play_for(harness.activation_a)
    harness.orchestrator.activate(make_plan("b"))

    assert harness.coordinator.begin_shutdown()
    harness.playback.release()

    assert harness.sessions.reserve_calls == ["a"]
    assert harness.sessions.begin_calls == []
    assert harness.orchestrator.operation is None


def test_c5f1_i_shutdown_at_runtime_completion_never_begins_target() -> None:
    harness = make_harness()
    harness.orchestrator.activate(make_plan("b"))
    assert harness.session_a is not None
    harness.sessions.finish_logical_close(harness.session_a)
    harness.sessions.before_retirement_emit = harness.coordinator.begin_shutdown

    harness.sessions.finish_retirement(harness.session_a)

    assert harness.coordinator.shutdown_started
    assert harness.sessions.reserve_calls == ["a"]
    assert harness.sessions.begin_calls == []


def test_c5f1_j_shutdown_during_readiness_callback_prevents_commit() -> None:
    harness = make_harness()
    accepted_b = harness.orchestrator.activate(make_plan("b"))
    assert accepted_b.attempt is not None
    retire_old_a(harness)
    session_b = harness.sessions.current_session
    assert session_b is not None
    harness.orchestrator.stage_changed.connect(
        lambda snapshot: (
            harness.coordinator.begin_shutdown()
            if snapshot.stage is CharacterSwitchStage.COMMITTING_TARGET
            else None
        )
    )

    harness.sessions.make_ready(session_b)

    assert harness.coordinator.shutdown_started
    assert harness.coordinator.current is None
    assert harness.chat.bound == []


def test_c5f2_a_real_c2_c4_accept_reentry_retains_a_playback_barrier(
    qapp: object,
    tmp_path: Path,
) -> None:
    reference_a = tmp_path / "a.wav"
    reference_c = tmp_path / "c.wav"
    playback_path = tmp_path / "owned-a.wav"
    reference_a.write_bytes(b"a")
    reference_c.write_bytes(b"c")
    playback_path.write_bytes(b"wav")

    tts = IntegratedControlledTts()
    manager = CharacterSessionManager(tts)  # type: ignore[arg-type]
    plan_a = make_plan("a", reference_audio=reference_a)
    session_a = manager.reserve_session(plan_a)
    assert manager.begin_session(session_a) is SessionBeginResult.STARTED
    session_a.state = CharacterSessionState.ACTIVE
    coordinator = CharacterActivationCoordinator()
    accepted_a = coordinator.accept(plan_a)
    assert accepted_a.attempt is not None
    assert coordinator.commit(accepted_a.attempt).outcome.value == "committed"

    backend = HeldReleaseMediaPlayer()
    player = AudioPlayer(
        media_player=backend,  # type: ignore[arg-type]
        audio_output=QObject(),  # type: ignore[arg-type]
        backend_destroyed_connector=(
            lambda owned, callback: owned.releaseCompleted.connect(callback)
        ),
    )
    queue = AudioPlaybackQueue(player)
    pipeline = AssistantSpeechPipeline(
        tts,  # type: ignore[arg-type]
        queue,
        activation_authorized=coordinator.has_authority,
    )
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        manager,
        chat_owner=FakeChatOwner(coordinator),
        speech_owner=pipeline,
        playback_queue=queue,
    )
    chat_request = ActivationOwnedChatRequest("interaction-a", accepted_a.attempt)
    artifact = AudioArtifactOwnership(
        SpeechRequestOwnership(
            SpeechInteractionOwnership(chat_request),
            "speech-a",
        ),
        TtsAcceptedRequestIdentity("tts-a", "reservation-a"),
        playback_path,
    )
    queue.enqueue(
        playback_path,
        item_id="item-a",
        artifact_ownership=artifact,
        start_authorized=lambda: True,
    )
    qapp.processEvents()  # type: ignore[union-attr]
    assert queue.current is not None
    queue.cancel_items(("item-a",))
    assert queue.current is not None

    accepted_c: list[object] = []

    def accept_c(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        if getattr(target, "character_id", None) == "b" and not accepted_c:
            accepted_c.append(
                orchestrator.activate(
                    make_plan("c", reference_audio=reference_c)
                )
            )

    coordinator.state_changed.connect(accept_c)
    accepted_b = orchestrator.activate(make_plan("b"))

    assert accepted_b.attempt is not None and not accepted_b.attempt.has_authority
    assert len(accepted_c) == 1
    assert manager.current_session is session_a
    assert len(tts.preload_calls) == 1
    assert queue.current is not None

    backend.finish_release()
    assert manager.current_session is session_a
    assert len(tts.preload_calls) == 1
    assert session_a.state is CharacterSessionState.CLOSING
    tts.finish_retirement(session_a)
    assert manager.current_session is not session_a
    assert manager.current_session.spec.character_id == "c"
    assert len(tts.preload_calls) == 2


def test_c5f2_b_retired_runtime_does_not_hide_playback_during_accept_reentry(
) -> None:
    harness = make_harness()
    harness.playback.play_for(harness.activation_a)
    assert harness.session_a is not None
    harness.session_a.begin_closing()
    harness.sessions.finish_logical_close(harness.session_a)
    harness.sessions.finish_retirement(harness.session_a)
    accepted_c: list[object] = []

    def accept_c(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        if getattr(target, "character_id", None) == "b" and not accepted_c:
            accepted_c.append(harness.orchestrator.activate(make_plan("c")))

    harness.coordinator.state_changed.connect(accept_c)
    harness.orchestrator.activate(make_plan("b"))

    assert len(accepted_c) == 1
    assert harness.sessions.reserve_calls == ["a"]
    assert (
        harness.orchestrator.operation.stage
        is CharacterSwitchStage.WAITING_OLD_PLAYBACK_RELEASE
    )
    harness.playback.release()
    assert harness.sessions.reserve_calls == ["a", "c"]


def test_c5f2_c_active_a_session_is_exact_cleanup_target_after_reentry() -> None:
    harness = make_harness()
    harness.playback.play_for(harness.activation_a)
    accepted_c: list[object] = []

    def accept_c(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        if getattr(target, "character_id", None) == "b" and not accepted_c:
            accepted_c.append(harness.orchestrator.activate(make_plan("c")))

    harness.coordinator.state_changed.connect(accept_c)
    harness.orchestrator.activate(make_plan("b"))

    assert harness.sessions.close_calls == []
    harness.playback.release()
    assert harness.session_a is not None
    assert harness.sessions.close_calls == [
        (harness.session_a.character_session_id, "character_switch")
    ]
    assert harness.sessions.reserve_calls == ["a"]
    retire_old_a(harness)
    assert harness.sessions.reserve_calls == ["a", "c"]


def test_c5f2_d_nested_text_only_c_waits_inherited_cleanup() -> None:
    harness = make_harness()
    harness.playback.play_for(harness.activation_a)
    accepted_c: list[object] = []

    def accept_c(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        if getattr(target, "character_id", None) == "b" and not accepted_c:
            accepted_c.append(
                harness.orchestrator.activate(make_plan("c", text_only=True))
            )

    harness.coordinator.state_changed.connect(accept_c)
    harness.orchestrator.activate(make_plan("b"))

    assert harness.coordinator.current is None
    assert harness.sessions.reserve_calls == ["a"]
    harness.playback.release()
    assert harness.coordinator.current is None
    retire_old_a(harness)
    result_c = accepted_c[0]
    assert getattr(result_c, "attempt") is harness.coordinator.current
    assert harness.coordinator.snapshot.state is ProductActivationState.TEXT_ONLY
    assert harness.sessions.reserve_calls == ["a"]


def test_c5f2_e_allocated_b_session_survives_reactivation_reentry() -> None:
    harness = make_harness(a_text_only=True)
    accepted_b = harness.orchestrator.activate(make_plan("b"))
    session_b = harness.sessions.current_session
    assert accepted_b.attempt is not None and session_b is not None
    accepted_c: list[object] = []

    def accept_c(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        if getattr(target, "character_id", None) == "b" and not accepted_c:
            accepted_c.append(harness.orchestrator.activate(make_plan("c")))

    harness.coordinator.state_changed.connect(accept_c)
    replacement_b = harness.orchestrator.reactivate(make_plan("b"))

    assert replacement_b.attempt is not None
    assert not replacement_b.attempt.has_authority
    assert harness.sessions.close_calls[-1][0] == session_b.character_session_id
    assert harness.sessions.reserve_calls == ["b"]
    harness.sessions.finish_logical_close(session_b)
    harness.sessions.finish_retirement(session_b)
    assert harness.sessions.reserve_calls == ["b", "c"]


def test_c5f2_f_retry_reentry_preserves_failed_b_cleanup() -> None:
    harness = make_harness(a_text_only=True)
    failed_b = harness.orchestrator.activate(make_plan("b"))
    failed_session = harness.sessions.current_session
    assert failed_b.attempt is not None and failed_session is not None
    harness.sessions.fail_initialization(failed_session)
    accepted_c: list[object] = []

    def accept_c(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        if getattr(target, "character_id", None) == "b" and not accepted_c:
            accepted_c.append(harness.orchestrator.activate(make_plan("c")))

    harness.coordinator.state_changed.connect(accept_c)
    retry = harness.orchestrator.retry(failed_b.attempt)

    assert retry.attempt is not None and not retry.attempt.has_authority
    assert harness.sessions.current_session is failed_session
    assert harness.sessions.reserve_calls == ["b"]
    harness.sessions.finish_retirement(failed_session)
    assert harness.sessions.current_session is not failed_session
    assert harness.sessions.current_session.spec.character_id == "c"
    assert harness.sessions.reserve_calls == ["b", "c"]


def test_c5f2_g_cleanup_completion_inside_accept_callback_is_pruned() -> None:
    harness = make_harness()
    harness.playback.play_for(harness.activation_a)
    assert harness.session_a is not None
    harness.session_a.begin_closing()
    harness.sessions.finish_logical_close(harness.session_a)
    harness.sessions.finish_retirement(harness.session_a)
    accepted_c: list[object] = []

    def release_and_accept_c(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        if getattr(target, "character_id", None) == "b" and not accepted_c:
            harness.playback.release()
            accepted_c.append(harness.orchestrator.activate(make_plan("c")))

    harness.coordinator.state_changed.connect(release_and_accept_c)
    harness.orchestrator.activate(make_plan("b"))

    assert harness.sessions.reserve_calls == ["a", "c"]
    assert (
        harness.activation_a.activation_id
        not in harness.orchestrator._cleanup_obligations
    )


def test_c5f2_h_b_c_d_nested_accepts_retain_a_obligation_once() -> None:
    harness = make_harness()
    harness.playback.play_for(harness.activation_a)
    assert harness.session_a is not None
    harness.session_a.begin_closing()
    harness.sessions.finish_logical_close(harness.session_a)
    harness.sessions.finish_retirement(harness.session_a)
    accepted: dict[str, object] = {}

    def accept_next(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        character_id = getattr(target, "character_id", None)
        if character_id == "b" and "c" not in accepted:
            accepted["c"] = harness.orchestrator.activate(make_plan("c"))
        elif character_id == "c" and "d" not in accepted:
            accepted["d"] = harness.orchestrator.activate(make_plan("d"))

    harness.coordinator.state_changed.connect(accept_next)
    accepted["b"] = harness.orchestrator.activate(make_plan("b"))

    assert set(accepted) == {"b", "c", "d"}
    assert harness.coordinator.desired is getattr(accepted["d"], "attempt")
    assert harness.sessions.reserve_calls == ["a"]
    assert list(harness.orchestrator._cleanup_obligations).count(
        harness.activation_a.activation_id
    ) == 1
    harness.playback.release()
    assert harness.sessions.reserve_calls == ["a", "d"]


def test_c5f2_i_no_op_during_accept_reentry_is_side_effect_free() -> None:
    harness = make_harness()
    harness.playback.play_for(harness.activation_a)
    duplicate: list[object] = []

    def select_b_again(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        if getattr(target, "character_id", None) == "b" and not duplicate:
            duplicate.append(harness.orchestrator.activate(make_plan("b")))

    harness.coordinator.state_changed.connect(select_b_again)
    accepted_b = harness.orchestrator.activate(make_plan("b"))

    assert getattr(duplicate[0], "outcome") is ActivationRequestOutcome.NO_OP
    assert harness.coordinator.desired is accepted_b.attempt
    assert harness.chat.cancelled == [
        (harness.activation_a.activation_id, "activation_superseded")
    ]
    assert harness.speech.invalidated == [
        (harness.activation_a.activation_id, "activation_superseded")
    ]
    assert harness.sessions.reserve_calls == ["a"]


def test_c5f2_j_accepted_b_superseded_in_callback_starts_no_b_work() -> None:
    harness = make_harness(a_text_only=True)
    accepted_c: list[object] = []

    def accept_c(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        if getattr(target, "character_id", None) == "b" and not accepted_c:
            accepted_c.append(harness.orchestrator.activate(make_plan("c")))

    harness.coordinator.state_changed.connect(accept_c)
    accepted_b = harness.orchestrator.activate(make_plan("b"))

    assert accepted_b.outcome is ActivationRequestOutcome.ACCEPTED
    assert accepted_b.attempt is not None and not accepted_b.attempt.has_authority
    assert harness.sessions.reserve_calls == ["c"]
    assert harness.sessions.begin_calls == [
        harness.sessions.current_session.character_session_id
    ]


@pytest.mark.parametrize(
    "completion_order",
    [
        ("playback", "session", "runtime"),
        ("session", "playback", "runtime"),
        ("session", "runtime", "playback"),
    ],
)
def test_c5f3_a_shutdown_during_acceptance_settles_exact_cleanup_obligation(
    completion_order: tuple[str, ...],
) -> None:
    harness = make_harness()
    playback = harness.playback.play_for(harness.activation_a)
    shutdown_results: list[bool] = []

    def begin_shutdown_for_b(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        if getattr(target, "character_id", None) == "b":
            shutdown_results.append(harness.coordinator.begin_shutdown())

    harness.coordinator.state_changed.connect(begin_shutdown_for_b)
    accepted_b = harness.orchestrator.activate(make_plan("b"))

    activation_id = harness.activation_a.activation_id
    target_activation_id = accepted_b.attempt.activation_id
    assert accepted_b.outcome is ActivationRequestOutcome.ACCEPTED
    assert shutdown_results == [True]
    assert harness.coordinator.shutdown_started
    assert harness.coordinator.current is None
    assert harness.sessions.reserve_calls == ["a"]
    assert harness.sessions.begin_calls == []
    assert harness.chat.cancelled == [
        (activation_id, "app_shutting_down"),
        (target_activation_id, "app_shutting_down"),
    ]
    assert harness.speech.invalidated == [
        (activation_id, "app_shutting_down"),
        (target_activation_id, "app_shutting_down"),
    ]
    obligation = harness.orchestrator._cleanup_obligations[activation_id]
    assert not obligation.chat_pending
    assert not obligation.speech_pending
    assert obligation.playback_pending
    assert harness.session_a is not None
    assert harness.session_a.state is CharacterSessionState.CLOSING
    assert not harness.session_a.runtime_retirement_complete

    for barrier in completion_order:
        if barrier == "playback":
            harness.playback.release()
        elif barrier == "session":
            harness.sessions.finish_logical_close(harness.session_a)
        else:
            harness.sessions.finish_retirement(harness.session_a)

        if barrier != completion_order[-1]:
            assert activation_id in harness.orchestrator._cleanup_obligations

    assert activation_id not in harness.orchestrator._cleanup_obligations
    assert target_activation_id not in harness.orchestrator._cleanup_obligations

    harness.playback.item_released.emit(playback)
    harness.sessions.session_event.emit((harness.session_a, "runtime_retired"))
    assert activation_id not in harness.orchestrator._cleanup_obligations
    assert not harness.coordinator.begin_shutdown()
    assert harness.chat.cancelled == [
        (activation_id, "app_shutting_down"),
        (target_activation_id, "app_shutting_down"),
    ]
    assert harness.speech.invalidated == [
        (activation_id, "app_shutting_down"),
        (target_activation_id, "app_shutting_down"),
    ]


def test_c5f4_a_d_e_bind_time_shutdown_owns_new_work_before_reentry() -> None:
    harness = make_harness(a_text_only=True)
    accepted_b = harness.orchestrator.activate(make_plan("b"))
    assert accepted_b.attempt is not None
    activation_b = accepted_b.attempt
    session_b = harness.sessions.current_session
    assert session_b is not None
    assert harness.playback.current is None

    chat_state_during_cancel: list[tuple[str, bool]] = []
    original_cancel = harness.chat.cancel_chat_requests_for_activation

    def observe_cancel(
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        if activation_id == activation_b.activation_id:
            obligation = harness.orchestrator._cleanup_obligations[activation_id]
            chat_state_during_cancel.append(
                (obligation.chat_state.value, obligation.chat_in_flight)
            )
        return original_cancel(activation_id, reason=reason)

    def bind_then_shutdown(activation: ActivationAttempt) -> bool:
        activation_id = activation.activation_id
        obligation = harness.orchestrator._cleanup_obligations[activation_id]
        assert obligation.chat_state.value == "registered"
        assert obligation.speech_state.value == "registered"
        assert obligation.playback_state.value == "registered"
        harness.chat.bound.append(activation)
        harness.playback.play_for(activation)
        assert harness.coordinator.begin_shutdown()
        return True

    harness.chat.cancel_chat_requests_for_activation = observe_cancel  # type: ignore[method-assign]
    harness.chat.bind_chat_activation = bind_then_shutdown  # type: ignore[method-assign]
    harness.sessions.make_ready(session_b)

    activation_id = activation_b.activation_id
    obligation = harness.orchestrator._cleanup_obligations[activation_id]
    assert chat_state_during_cancel == [("pending", True)]
    assert not obligation.chat_pending
    assert not obligation.speech_pending
    assert obligation.playback_pending
    assert [call for call in harness.chat.cancelled if call[0] == activation_id] == [
        (activation_id, "app_shutting_down")
    ]
    assert [
        call for call in harness.speech.invalidated if call[0] == activation_id
    ] == [(activation_id, "app_shutting_down")]

    harness.playback.release()
    assert activation_id in harness.orchestrator._cleanup_obligations
    harness.sessions.finish_logical_close(session_b)
    assert activation_id in harness.orchestrator._cleanup_obligations
    harness.sessions.finish_retirement(session_b)
    assert activation_id not in harness.orchestrator._cleanup_obligations


@pytest.mark.parametrize(
    "completion_order",
    [
        ("playback", "session", "runtime"),
        ("session", "runtime", "playback"),
        ("runtime", "playback", "session"),
    ],
)
def test_c5f4_b_current_shutdown_keeps_each_exact_barrier_until_last(
    completion_order: tuple[str, ...],
) -> None:
    harness = make_independent_barrier_harness()
    accepted_b = harness.orchestrator.activate(make_plan("b"))
    assert accepted_b.attempt is not None
    activation_b = accepted_b.attempt
    session_b = harness.sessions.current_session
    assert session_b is not None
    harness.sessions.make_ready(session_b)
    activation_id = activation_b.activation_id

    assert harness.coordinator.current is activation_b
    assert activation_id in harness.orchestrator._cleanup_obligations
    playback = harness.playback.play_for(activation_b)
    assert harness.coordinator.begin_shutdown()
    assert [call for call in harness.chat.cancelled if call[0] == activation_id] == [
        (activation_id, "app_shutting_down")
    ]
    assert [
        call for call in harness.speech.invalidated if call[0] == activation_id
    ] == [(activation_id, "app_shutting_down")]

    sessions = harness.sessions
    assert isinstance(sessions, IndependentBarrierSessionManager)
    for barrier in completion_order:
        if barrier == "playback":
            harness.playback.release()
        elif barrier == "session":
            sessions.finish_logical_barrier(session_b)
        else:
            sessions.finish_runtime_barrier(session_b)
        if barrier != completion_order[-1]:
            assert activation_id in harness.orchestrator._cleanup_obligations

    assert activation_id not in harness.orchestrator._cleanup_obligations
    harness.playback.item_released.emit(playback)
    sessions.session_event.emit((session_b, "stale_completion"))
    assert activation_id not in harness.orchestrator._cleanup_obligations
    assert not harness.coordinator.begin_shutdown()


def test_c5f4_c_pruned_predecessor_is_not_rediscovered_by_shutdown() -> None:
    harness = make_harness()
    accepted_b = harness.orchestrator.activate(make_plan("b"))
    assert accepted_b.attempt is not None
    activation_a_id = harness.activation_a.activation_id
    assert harness.session_a is not None
    retire_old_a(harness)

    assert activation_a_id not in harness.orchestrator._cleanup_obligations
    assert harness.sessions.current_session is not None
    accepted_c = harness.orchestrator.activate(make_plan("c"))
    assert accepted_c.attempt is not None
    assert harness.coordinator.begin_shutdown()
    assert not harness.coordinator.begin_shutdown()

    harness.sessions.session_event.emit((harness.session_a, "stale_completion"))
    harness.playback.item_released.emit(
        FakePlaybackItem("stale-a", FakeArtifact(activation_a_id))
    )
    assert activation_a_id not in harness.orchestrator._cleanup_obligations
    assert [call for call in harness.chat.cancelled if call[0] == activation_a_id] == [
        (activation_a_id, "activation_superseded")
    ]
    assert [
        call for call in harness.speech.invalidated if call[0] == activation_a_id
    ] == [(activation_a_id, "activation_superseded")]


def test_c5f4_f_nested_supersession_then_bind_time_shutdown_is_exact_once() -> None:
    harness = make_harness()
    accepted: dict[str, object] = {}

    def accept_c(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        if getattr(target, "character_id", None) == "b" and "c" not in accepted:
            accepted["c"] = harness.orchestrator.activate(make_plan("c"))

    harness.coordinator.state_changed.connect(accept_c)
    accepted["b"] = harness.orchestrator.activate(make_plan("b"))
    activation_b = getattr(accepted["b"], "attempt")
    activation_c = getattr(accepted["c"], "attempt")
    assert activation_b is not None and activation_c is not None
    assert not activation_b.has_authority

    def bind_c_then_shutdown(activation: ActivationAttempt) -> bool:
        assert activation is activation_c
        harness.chat.bound.append(activation)
        harness.playback.play_for(activation)
        assert harness.coordinator.begin_shutdown()
        return True

    harness.chat.bind_chat_activation = bind_c_then_shutdown  # type: ignore[method-assign]
    assert harness.session_a is not None
    retire_old_a(harness)
    session_c = harness.sessions.current_session
    assert session_c is not None
    harness.sessions.make_ready(session_c)

    for activation, reason in (
        (harness.activation_a, "activation_superseded"),
        (activation_b, "activation_superseded"),
        (activation_c, "app_shutting_down"),
    ):
        activation_id = activation.activation_id
        assert [call for call in harness.chat.cancelled if call[0] == activation_id] == [
            (activation_id, reason)
        ]
        assert [
            call for call in harness.speech.invalidated if call[0] == activation_id
        ] == [(activation_id, reason)]

    harness.playback.release()
    harness.sessions.finish_logical_close(session_c)
    harness.sessions.finish_retirement(session_c)
    assert harness.orchestrator._cleanup_obligations == {}


def test_c5f5_a_bind_failure_reentry_cannot_recreate_completed_b_cleanup() -> None:
    harness = make_harness(a_text_only=True)
    original_bind = harness.chat.bind_chat_activation
    original_invalidate = harness.speech.invalidate_activation
    binding_failed = False
    activation_b: list[ActivationAttempt] = []
    accepted_c: list[object] = []
    authority_during_reentry: list[tuple[bool, bool, bool]] = []

    def reject_b_bind(activation: ActivationAttempt) -> bool:
        nonlocal binding_failed
        if activation.plan.character_id != "b":
            return original_bind(activation)
        activation_b.append(activation)
        binding_failed = True
        return False

    def invalidate_then_activate_c(
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        result = original_invalidate(activation_id, reason=reason)
        if binding_failed and not accepted_c:
            failed = activation_b[0]
            authority_during_reentry.append(
                (
                    failed.has_authority,
                    harness.coordinator.current is failed,
                    harness.orchestrator._current_activation is failed,
                )
            )
            accepted_c.append(
                harness.orchestrator.activate(make_plan("c", text_only=True))
            )
        return result

    harness.chat.bind_chat_activation = reject_b_bind  # type: ignore[method-assign]
    harness.speech.invalidate_activation = (  # type: ignore[method-assign]
        invalidate_then_activate_c
    )
    accepted_b = harness.orchestrator.activate(make_plan("b", text_only=True))

    assert accepted_b.attempt is activation_b[0]
    activation_b_id = activation_b[0].activation_id
    assert authority_during_reentry == [(False, False, False)]
    assert len(accepted_c) == 1
    assert harness.coordinator.current is getattr(accepted_c[0], "attempt")
    assert [call for call in harness.chat.cancelled if call[0] == activation_b_id] == [
        (activation_b_id, "activation_superseded")
    ]
    assert [
        call for call in harness.speech.invalidated if call[0] == activation_b_id
    ] == [(activation_b_id, "activation_superseded")]
    assert activation_b_id not in harness.orchestrator._cleanup_obligations

    assert harness.coordinator.begin_shutdown()
    harness.playback.item_released.emit(
        FakePlaybackItem("stale-b", FakeArtifact(activation_b_id))
    )
    harness.sessions.session_event.emit((None, "stale-b"))
    assert activation_b_id not in harness.orchestrator._cleanup_obligations
    assert [call for call in harness.chat.cancelled if call[0] == activation_b_id] == [
        (activation_b_id, "activation_superseded")
    ]
    assert [
        call for call in harness.speech.invalidated if call[0] == activation_b_id
    ] == [(activation_b_id, "activation_superseded")]


def test_c5f5_b_completed_real_initialization_failure_prunes_immediately(
    tmp_path: Path,
) -> None:
    missing_reference = tmp_path / "missing.wav"
    tts = RetirementControlledTts()
    manager = CharacterSessionManager(tts)  # type: ignore[arg-type]
    coordinator = CharacterActivationCoordinator()
    orchestrator = CharacterActivationOrchestrator(coordinator, manager)

    result = orchestrator.activate(
        make_plan("b", reference_audio=missing_reference)
    )

    assert result.attempt is not None
    activation_id = result.attempt.activation_id
    session_b = manager.current_session
    assert session_b is not None
    assert tts.preload_calls == []
    assert manager.is_session_terminal(session_b)
    assert manager.runtime_retirement_complete(session_b)
    snapshot = coordinator.snapshot
    assert isinstance(snapshot, FailedSnapshot)
    assert snapshot.cleanup_status is ActivationCleanupStatus.COMPLETE
    assert activation_id not in orchestrator._cleanup_obligations

    orchestrator._refresh_cleanup_obligations()
    assert coordinator.begin_shutdown()
    orchestrator._refresh_cleanup_obligations()
    assert activation_id not in orchestrator._cleanup_obligations


def test_c5f5_c_synchronous_bind_failure_cleanup_prunes_in_failure_flow() -> None:
    harness = make_harness(a_text_only=True)
    original_bind = harness.chat.bind_chat_activation
    failed_b: list[ActivationAttempt] = []

    def reject_first_b(activation: ActivationAttempt) -> bool:
        if activation.plan.character_id == "b" and not failed_b:
            failed_b.append(activation)
            return False
        return original_bind(activation)

    harness.chat.bind_chat_activation = reject_first_b  # type: ignore[method-assign]
    result = harness.orchestrator.activate(make_plan("b", text_only=True))

    assert result.attempt is failed_b[0]
    activation_id = failed_b[0].activation_id
    snapshot = harness.coordinator.snapshot
    assert isinstance(snapshot, FailedSnapshot)
    assert snapshot.cleanup_status is ActivationCleanupStatus.COMPLETE
    assert activation_id not in harness.orchestrator._cleanup_obligations
    assert harness.orchestrator._failed_cleanup is None
    assert [call for call in harness.chat.cancelled if call[0] == activation_id] == [
        (activation_id, "activation_superseded")
    ]
    assert [
        call for call in harness.speech.invalidated if call[0] == activation_id
    ] == [(activation_id, "activation_superseded")]


def test_c5f5_d_bind_failure_keeps_only_playback_pending_across_reentry() -> None:
    harness = make_harness(a_text_only=True)
    original_bind = harness.chat.bind_chat_activation
    original_invalidate = harness.speech.invalidate_activation
    failed_b: list[ActivationAttempt] = []
    accepted_c: list[object] = []

    def reject_b_with_playback(activation: ActivationAttempt) -> bool:
        if activation.plan.character_id != "b":
            return original_bind(activation)
        failed_b.append(activation)
        harness.playback.play_for(activation)
        return False

    def invalidate_then_activate_c(
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        result = original_invalidate(activation_id, reason=reason)
        if failed_b and activation_id == failed_b[0].activation_id and not accepted_c:
            accepted_c.append(
                harness.orchestrator.activate(make_plan("c", text_only=True))
            )
        return result

    harness.chat.bind_chat_activation = (  # type: ignore[method-assign]
        reject_b_with_playback
    )
    harness.speech.invalidate_activation = (  # type: ignore[method-assign]
        invalidate_then_activate_c
    )
    harness.orchestrator.activate(make_plan("b", text_only=True))

    activation_id = failed_b[0].activation_id
    obligation = harness.orchestrator._cleanup_obligations[activation_id]
    assert not obligation.chat_pending
    assert not obligation.speech_pending
    assert obligation.playback_pending
    assert harness.orchestrator.operation is not None
    assert (
        harness.orchestrator.operation.stage
        is CharacterSwitchStage.WAITING_OLD_PLAYBACK_RELEASE
    )
    assert [call for call in harness.chat.cancelled if call[0] == activation_id] == [
        (activation_id, "activation_superseded")
    ]
    assert [
        call for call in harness.speech.invalidated if call[0] == activation_id
    ] == [(activation_id, "activation_superseded")]

    harness.playback.release()
    assert activation_id not in harness.orchestrator._cleanup_obligations
    assert harness.coordinator.current is getattr(accepted_c[0], "attempt")


def test_c5f5_e_shutdown_reentry_keeps_final_playback_barrier_exact_once() -> None:
    harness = make_harness(a_text_only=True)
    original_bind = harness.chat.bind_chat_activation
    original_invalidate = harness.speech.invalidate_activation
    failed_b: list[ActivationAttempt] = []
    shutdown_results: list[bool] = []

    def reject_b_with_playback(activation: ActivationAttempt) -> bool:
        if activation.plan.character_id != "b":
            return original_bind(activation)
        failed_b.append(activation)
        harness.playback.play_for(activation)
        return False

    def invalidate_then_shutdown(
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        result = original_invalidate(activation_id, reason=reason)
        if failed_b and activation_id == failed_b[0].activation_id:
            shutdown_results.append(harness.coordinator.begin_shutdown())
        return result

    harness.chat.bind_chat_activation = (  # type: ignore[method-assign]
        reject_b_with_playback
    )
    harness.speech.invalidate_activation = (  # type: ignore[method-assign]
        invalidate_then_shutdown
    )
    harness.orchestrator.activate(make_plan("b", text_only=True))

    activation_id = failed_b[0].activation_id
    assert shutdown_results == [True]
    assert activation_id in harness.orchestrator._cleanup_obligations
    assert [call for call in harness.chat.cancelled if call[0] == activation_id] == [
        (activation_id, "activation_superseded")
    ]
    assert [
        call for call in harness.speech.invalidated if call[0] == activation_id
    ] == [(activation_id, "activation_superseded")]

    harness.playback.release()
    assert activation_id not in harness.orchestrator._cleanup_obligations
    assert harness.orchestrator._failed_cleanup is None
    assert [call for call in harness.chat.cancelled if call[0] == activation_id] == [
        (activation_id, "activation_superseded")
    ]
    assert [
        call for call in harness.speech.invalidated if call[0] == activation_id
    ] == [(activation_id, "activation_superseded")]


def test_c5f5_f_retry_after_pruned_failure_has_fresh_exact_ownership() -> None:
    harness = make_harness(a_text_only=True)
    original_bind = harness.chat.bind_chat_activation
    failed_b: list[ActivationAttempt] = []

    def reject_first_b(activation: ActivationAttempt) -> bool:
        if activation.plan.character_id == "b" and not failed_b:
            failed_b.append(activation)
            return False
        return original_bind(activation)

    harness.chat.bind_chat_activation = reject_first_b  # type: ignore[method-assign]
    failed_result = harness.orchestrator.activate(make_plan("b", text_only=True))
    assert failed_result.attempt is failed_b[0]
    old_id = failed_b[0].activation_id
    assert old_id not in harness.orchestrator._cleanup_obligations

    retry = harness.orchestrator.retry(failed_b[0])
    assert retry.attempt is not None
    assert retry.attempt is not failed_b[0]
    assert retry.attempt.activation_id != old_id
    assert harness.coordinator.current is retry.attempt
    assert retry.attempt.activation_id in harness.orchestrator._cleanup_obligations

    harness.playback.item_released.emit(
        FakePlaybackItem("stale-b", FakeArtifact(old_id))
    )
    harness.sessions.session_event.emit((None, "stale-b"))
    assert old_id not in harness.orchestrator._cleanup_obligations
    assert retry.attempt.activation_id in harness.orchestrator._cleanup_obligations
    assert [call for call in harness.chat.cancelled if call[0] == old_id] == [
        (old_id, "activation_superseded")
    ]
    assert [call for call in harness.speech.invalidated if call[0] == old_id] == [
        (old_id, "activation_superseded")
    ]


def test_c5f6_a_accept_publication_real_work_is_cleanup_covered_before_shutdown(
    qapp: object,
) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    sessions = FakeSessionManager()
    chat = RegistryChatOwner(coordinator)
    tts = SpeechAdmissionTts()
    queue = SpeechAdmissionQueue()
    speech = AssistantSpeechPipeline(
        tts,  # type: ignore[arg-type]
        queue,  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    invalidations: list[tuple[object, str]] = []
    original_invalidate = speech.invalidate_activation

    def invalidate(
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        invalidations.append((activation_id, reason))
        return original_invalidate(
            activation_id,  # type: ignore[arg-type]
            reason=reason,
        )

    speech.invalidate_activation = invalidate  # type: ignore[method-assign]
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        sessions,  # type: ignore[arg-type]
        chat_owner=chat,
        speech_owner=speech,
        playback_queue=queue,
    )
    coverage_seen: list[bool] = []

    def start_work_then_shutdown(snapshot: object) -> None:
        target = getattr(snapshot, "target", None)
        activation = coordinator.desired
        if (
            getattr(target, "character_id", None) != "b"
            or activation is None
            or coverage_seen
        ):
            return
        obligation = orchestrator._cleanup_obligations.get(
            activation.activation_id
        )
        coverage_seen.append(
            obligation is not None
            and obligation.chat_state.value == "registered"
            and obligation.speech_state.value == "registered"
        )
        request = chat.accept(activation, "interaction-b")
        assert request is not None
        assert not speech.begin_interaction(
            "interaction-b",
            chat_request=request,
            reference_audio=Path("voice-b.wav"),
        )
        assert coordinator.begin_shutdown()

    coordinator.state_changed.connect(start_work_then_shutdown)
    accepted = orchestrator.activate(make_plan("b", text_only=True))

    assert accepted.attempt is not None
    activation_id = accepted.attempt.activation_id
    assert coverage_seen == [True]
    assert not accepted.attempt.admits_new_work
    assert chat.cancelled == [
        (activation_id, "app_shutting_down", ("interaction-b",))
    ]
    assert invalidations == [(activation_id, "app_shutting_down")]
    assert speech.interaction_status("interaction-b") is None
    assert activation_id not in orchestrator._cleanup_obligations


def test_c5f6_b_real_work_during_begin_is_cleaned_on_missing_reference(
    qapp: object,
    tmp_path: Path,
) -> None:
    del qapp
    missing_reference = tmp_path / "missing.wav"
    coordinator = CharacterActivationCoordinator()
    tts = RetirementControlledTts()
    manager = CharacterSessionManager(tts)  # type: ignore[arg-type]
    chat = RegistryChatOwner(coordinator)
    speech = AssistantSpeechPipeline(
        SpeechAdmissionTts(),  # type: ignore[arg-type]
        SpeechAdmissionQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    invalidations: list[tuple[object, str]] = []
    original_invalidate = speech.invalidate_activation

    def invalidate(
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        invalidations.append((activation_id, reason))
        return original_invalidate(
            activation_id,  # type: ignore[arg-type]
            reason=reason,
        )

    speech.invalidate_activation = invalidate  # type: ignore[method-assign]
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        manager,
        chat_owner=chat,
        speech_owner=speech,
    )
    started: list[str] = []

    def start_real_work(_session: CharacterSession) -> None:
        activation = coordinator.desired
        if activation is None or started:
            return
        request = chat.accept(activation, "interaction-b")
        assert request is not None
        assert not speech.begin_interaction(
            "interaction-b",
            chat_request=request,
            reference_audio=missing_reference,
        )
        started.append("interaction-b")

    manager.current_session_changed.connect(start_real_work)
    accepted = orchestrator.activate(
        make_plan("b", reference_audio=missing_reference)
    )

    assert accepted.attempt is not None
    activation_id = accepted.attempt.activation_id
    session = manager.current_session
    assert session is not None
    assert started == ["interaction-b"]
    assert tts.preload_calls == []
    assert manager.is_session_terminal(session)
    assert manager.runtime_retirement_complete(session)
    assert chat.cancelled == [
        (activation_id, "activation_failed", ("interaction-b",))
    ]
    assert invalidations == [(activation_id, "activation_failed")]
    assert speech.interaction_status("interaction-b") is None
    assert activation_id not in orchestrator._cleanup_obligations
    snapshot = coordinator.snapshot
    assert isinstance(snapshot, FailedSnapshot)
    assert snapshot.cleanup_status is ActivationCleanupStatus.COMPLETE


@pytest.mark.parametrize(
    "boundary",
    ["current_session_changed", "session_created", "base_preload_started"],
)
@pytest.mark.parametrize("same_character", [False, True])
def test_c5f6_c_d_e_revocation_inside_begin_never_starts_stale_preload(
    boundary: str,
    same_character: bool,
    tmp_path: Path,
) -> None:
    reference_b = tmp_path / "b.wav"
    reference_c = tmp_path / "c.wav"
    reference_b.write_bytes(b"b")
    reference_c.write_bytes(b"c")
    plan_b = make_plan("b", reference_audio=reference_b)
    plan_c = make_plan("c", reference_audio=reference_c)
    coordinator = CharacterActivationCoordinator()
    tts = RetirementControlledTts()
    manager = CharacterSessionManager(tts)  # type: ignore[arg-type]
    orchestrator = CharacterActivationOrchestrator(coordinator, manager)
    old_sessions: list[CharacterSession] = []
    replacements: list[object] = []

    def supersede(session: CharacterSession) -> None:
        if replacements:
            return
        old_sessions.append(session)
        replacements.append(
            orchestrator.reactivate(plan_b)
            if same_character
            else orchestrator.activate(plan_c)
        )

    if boundary == "current_session_changed":
        manager.current_session_changed.connect(supersede)
    else:
        manager.session_event.connect(
            lambda event: (
                supersede(manager.current_session)
                if event.stage == boundary
                and manager.current_session is not None
                and not replacements
                else None
            )
        )

    stale = orchestrator.activate(plan_b)

    assert stale.attempt is not None
    assert len(old_sessions) == 1
    old_session = old_sessions[0]
    assert replacements
    replacement = replacements[0]
    assert getattr(replacement, "attempt") is not stale.attempt
    assert not stale.attempt.admits_new_work
    assert all(
        call["character_session_id"] != old_session.character_session_id
        for call in tts.preload_calls
    )


@pytest.mark.parametrize(
    "boundary",
    ["current_session_changed", "session_created", "base_preload_started"],
)
def test_c5f6_g_shutdown_inside_begin_never_starts_stale_preload(
    boundary: str,
    tmp_path: Path,
) -> None:
    reference_b = tmp_path / "b.wav"
    reference_b.write_bytes(b"b")
    coordinator = CharacterActivationCoordinator()
    tts = RetirementControlledTts()
    manager = CharacterSessionManager(tts)  # type: ignore[arg-type]
    orchestrator = CharacterActivationOrchestrator(coordinator, manager)
    sessions: list[CharacterSession] = []

    def shutdown(session: CharacterSession) -> None:
        if sessions:
            return
        sessions.append(session)
        assert coordinator.begin_shutdown()

    if boundary == "current_session_changed":
        manager.current_session_changed.connect(shutdown)
    else:
        manager.session_event.connect(
            lambda event: (
                shutdown(manager.current_session)
                if event.stage == boundary
                and manager.current_session is not None
                and not sessions
                else None
            )
        )

    accepted = orchestrator.activate(
        make_plan("b", reference_audio=reference_b)
    )

    assert accepted.attempt is not None
    assert coordinator.shutdown_started
    assert not accepted.attempt.admits_new_work
    assert len(sessions) == 1
    assert all(
        call["character_session_id"] != sessions[0].character_session_id
        for call in tts.preload_calls
    )


def test_c5f6_i_j_same_character_stress_keeps_exact_cleanup_bounded(
    qapp: object,
) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    sessions = FakeSessionManager()
    chat = RegistryChatOwner(coordinator)
    speech = AssistantSpeechPipeline(
        SpeechAdmissionTts(),  # type: ignore[arg-type]
        SpeechAdmissionQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        sessions,  # type: ignore[arg-type]
        chat_owner=chat,
        speech_owner=speech,
    )
    attempts: list[ActivationAttempt] = []
    iteration_count = 1_000
    maximum_cleanup_obligations = 0
    maximum_live_speech_interactions = 0
    maximum_live_chat_requests = 0
    injected_failures = {
        "initialization_failed": 0,
        "bind_failed": 0,
        "provider_failed": 0,
    }

    for index in range(iteration_count):
        result = orchestrator.reactivate(make_plan("b", text_only=True))
        assert result.attempt is not None
        attempt = result.attempt
        attempts.append(attempt)
        if len(attempts) > 1:
            previous = attempts[-2]
            assert chat.accept(previous, f"stale-{index}") is None
            assert previous.activation_id not in orchestrator._cleanup_obligations
        request_id = f"interaction-{index}"
        request = chat.accept(attempt, request_id)
        assert request is not None
        assert not speech.begin_interaction(
            request_id,
            chat_request=request,
            reference_audio=Path("voice-b.wav"),
        )
        maximum_cleanup_obligations = max(
            maximum_cleanup_obligations,
            orchestrator.cleanup_obligation_count,
        )
        maximum_live_speech_interactions = max(
            maximum_live_speech_interactions,
            speech.live_interaction_count,
        )
        maximum_live_chat_requests = max(
            maximum_live_chat_requests,
            len(chat.registry._requests),
        )
        assert orchestrator.cleanup_obligation_count == 1
        assert orchestrator._cleanup_obligations.get(attempt.activation_id) is not None

        failure_kind = {
            4: "initialization_failed",
            5: "bind_failed",
            6: "provider_failed",
        }.get(index % 10)
        if failure_kind is not None:
            injected_failures[failure_kind] += 1
            assert coordinator.report_failure(
                attempt,
                ActivationError(code=failure_kind, stage="stress"),
                cleanup_status=ActivationCleanupStatus.PENDING,
            )
            assert orchestrator.cleanup_obligation_count == 0
            assert not attempt.admits_new_work

    assert len({attempt.activation_id for attempt in attempts}) == len(attempts)
    assert all(not attempt.admits_new_work for attempt in attempts[:-1])
    assert coordinator.begin_shutdown()
    assert all(not attempt.admits_new_work for attempt in attempts)
    assert len(chat.cancelled) == len(attempts)
    assert all(len(cancelled[2]) == 1 for cancelled in chat.cancelled)
    assert all(
        speech.interaction_status(f"interaction-{index}") is None
        for index in range(iteration_count)
    )
    assert speech.interaction_status("interaction-0") is None
    assert maximum_cleanup_obligations == 1
    assert maximum_live_speech_interactions == 0
    assert maximum_live_chat_requests == 1
    assert injected_failures == {
        "initialization_failed": 100,
        "bind_failed": 100,
        "provider_failed": 100,
    }
    assert speech.live_interaction_count == 0
    assert speech.live_request_index_count == 0
    assert speech.live_submission_index_count == 0
    assert speech.live_playback_index_count == 0
    assert speech.interaction_history_count == 0
    assert len(speech._interactions) == 0
    assert len(orchestrator.stage_history) <= orchestrator.stage_history_limit == 512
    assert len(chat.registry._requests) == 0
    assert not hasattr(speech, "_invalidated_activation_ids")
    assert orchestrator._cleanup_obligations == {}


def test_c5f6_h_failure_callback_retry_gets_fresh_admission_and_keeps_old_cleanup() -> None:
    harness = make_harness(a_text_only=True)
    original_bind = harness.chat.bind_chat_activation
    failed: list[ActivationAttempt] = []
    retries: list[object] = []

    def reject_first(activation: ActivationAttempt) -> bool:
        if not failed:
            failed.append(activation)
            return False
        return original_bind(activation)

    def retry_from_failure(snapshot: object) -> None:
        if isinstance(snapshot, FailedSnapshot) and not retries:
            old = failed[0]
            assert not old.admits_new_work
            assert old.activation_id in harness.orchestrator._cleanup_obligations
            retries.append(harness.orchestrator.retry(old))

    harness.chat.bind_chat_activation = reject_first  # type: ignore[method-assign]
    harness.coordinator.state_changed.connect(retry_from_failure)
    original = harness.orchestrator.reactivate(make_plan("b", text_only=True))

    assert original.attempt is failed[0]
    assert len(retries) == 1
    retry_attempt = getattr(retries[0], "attempt")
    assert retry_attempt is not None
    assert retry_attempt.activation_id != failed[0].activation_id
    assert retry_attempt.admits_new_work
    assert harness.coordinator.current is retry_attempt
    assert failed[0].activation_id not in harness.orchestrator._cleanup_obligations
    assert retry_attempt.activation_id in harness.orchestrator._cleanup_obligations


@pytest.mark.parametrize("notification_stage", ["profile_validation", "session_failed"])
def test_f7_session_failure_notifications_observe_exact_admission_closed(
    qapp: object,
    tmp_path: Path,
    notification_stage: str,
) -> None:
    del qapp
    missing_reference = tmp_path / "missing.wav"
    coordinator = CharacterActivationCoordinator()
    manager = CharacterSessionManager(RetirementControlledTts())  # type: ignore[arg-type]
    chat = RegistryChatOwner(coordinator)
    speech = AssistantSpeechPipeline(
        SpeechAdmissionTts(),  # type: ignore[arg-type]
        SpeechAdmissionQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        manager,
        chat_owner=chat,
        speech_owner=speech,
    )
    attempts: list[ActivationAttempt] = []
    observations: list[tuple[bool, bool, bool]] = []

    def capture_attempt(_session: CharacterSession) -> None:
        attempt = coordinator.desired
        if attempt is not None and not attempts:
            attempts.append(attempt)

    def attempt_work(event: object) -> None:
        if getattr(event, "stage", None) != notification_stage:
            return
        attempt = attempts[0]
        chat_accepted = chat.accept(attempt, f"chat-{notification_stage}")
        speech_started = speech.begin_interaction(
            f"speech-{notification_stage}",
            chat_request=ActivationOwnedChatRequest(
                f"speech-chat-{notification_stage}",
                attempt,
            ),
            reference_audio=missing_reference,
        )
        observations.append(
            (
                coordinator.can_start_work(attempt),
                chat_accepted is not None,
                speech_started,
            )
        )

    manager.current_session_changed.connect(capture_attempt)
    manager.session_event.connect(attempt_work)
    result = orchestrator.activate(
        make_plan("b", reference_audio=missing_reference)
    )

    assert result.attempt is attempts[0]
    assert not result.attempt.admits_new_work
    assert observations == [(False, False, False)]


@pytest.mark.parametrize("start_during_accept", [False, True])
def test_f7_public_failure_cleans_exact_committed_or_accept_time_work(
    start_during_accept: bool,
) -> None:
    coordinator = CharacterActivationCoordinator()
    sessions = FakeSessionManager()
    chat = RegistryChatOwner(coordinator)
    speech = AssistantSpeechPipeline(
        SpeechAdmissionTts(),  # type: ignore[arg-type]
        SpeechAdmissionQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    playback = FakePlaybackQueue()
    invalidations: list[tuple[object, str]] = []
    original_invalidate = speech.invalidate_activation

    def invalidate(
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        invalidations.append((activation_id, reason))
        return original_invalidate(activation_id, reason=reason)  # type: ignore[arg-type]

    speech.invalidate_activation = invalidate  # type: ignore[method-assign]
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        sessions,  # type: ignore[arg-type]
        chat_owner=chat,
        speech_owner=speech,
        playback_queue=playback,
    )
    started: list[ActivationAttempt] = []

    def start_work(_snapshot: object) -> None:
        attempt = coordinator.desired
        if not start_during_accept or attempt is None or started:
            return
        request = chat.accept(attempt, "f7-public-work")
        assert request is not None
        assert not speech.begin_interaction(
            "f7-public-work",
            chat_request=request,
            reference_audio=Path("voice-b.wav"),
        )
        started.append(attempt)

    coordinator.state_changed.connect(start_work)
    accepted = orchestrator.reactivate(make_plan("b", text_only=True))
    assert accepted.attempt is not None
    attempt = accepted.attempt
    if not start_during_accept:
        request = chat.accept(attempt, "f7-public-work")
        assert request is not None
        assert not speech.begin_interaction(
            "f7-public-work",
            chat_request=request,
            reference_audio=Path("voice-b.wav"),
        )
    else:
        assert started == [attempt]
    playback.play_for(attempt)

    assert coordinator.report_failure(
        attempt,
        ActivationError(code="public_failure", stage="test"),
        cleanup_status=ActivationCleanupStatus.PENDING,
    )

    activation_id = attempt.activation_id
    assert not attempt.admits_new_work
    assert chat.cancelled == [
        (activation_id, "activation_failed", ("f7-public-work",))
    ]
    assert invalidations == [(activation_id, "activation_failed")]
    assert speech.interaction_status("f7-public-work") is None
    assert activation_id in orchestrator._cleanup_obligations
    snapshot = coordinator.snapshot
    assert isinstance(snapshot, FailedSnapshot)
    assert snapshot.cleanup_status is ActivationCleanupStatus.PENDING

    playback.release()

    assert activation_id not in orchestrator._cleanup_obligations
    snapshot = coordinator.snapshot
    assert isinstance(snapshot, FailedSnapshot)
    assert snapshot.cleanup_status is ActivationCleanupStatus.COMPLETE
    assert len(chat.cancelled) == 1
    assert len(invalidations) == 1


def test_f7_public_failure_handoff_drains_while_orchestrator_is_advancing() -> None:
    coordinator = CharacterActivationCoordinator()
    sessions = FakeSessionManager()
    chat = RegistryChatOwner(coordinator)
    speech = AssistantSpeechPipeline(
        SpeechAdmissionTts(),  # type: ignore[arg-type]
        SpeechAdmissionQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        sessions,  # type: ignore[arg-type]
        chat_owner=chat,
        speech_owner=speech,
    )
    advancing: list[bool] = []
    failures: list[bool] = []

    def fail_from_bind(attempt: ActivationAttempt) -> bool:
        advancing.append(orchestrator._advancing)
        request = chat.accept(attempt, "f7-advancing")
        assert request is not None
        assert not speech.begin_interaction(
            "f7-advancing",
            chat_request=request,
            reference_audio=Path("voice-b.wav"),
        )
        failures.append(
            coordinator.report_failure(
                attempt,
                ActivationError(code="public_reentrant", stage="bind"),
                cleanup_status=ActivationCleanupStatus.PENDING,
            )
        )
        return False

    chat.bind_chat_activation = fail_from_bind  # type: ignore[method-assign]
    result = orchestrator.reactivate(make_plan("b", text_only=True))

    assert result.attempt is not None
    activation_id = result.attempt.activation_id
    assert advancing == [True]
    assert failures == [True]
    assert not result.attempt.admits_new_work
    assert chat.cancelled == [
        (activation_id, "activation_failed", ("f7-advancing",))
    ]
    assert speech.interaction_status("f7-advancing") is None
    assert activation_id not in orchestrator._cleanup_obligations
    snapshot = coordinator.snapshot
    assert isinstance(snapshot, FailedSnapshot)
    assert snapshot.cleanup_status is ActivationCleanupStatus.COMPLETE


def test_f7_repeated_public_failures_remain_exact_and_bounded() -> None:
    coordinator = CharacterActivationCoordinator()
    sessions = FakeSessionManager()
    chat = RegistryChatOwner(coordinator)
    speech = AssistantSpeechPipeline(
        SpeechAdmissionTts(),  # type: ignore[arg-type]
        SpeechAdmissionQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    invalidations: list[tuple[object, str]] = []
    original_invalidate = speech.invalidate_activation

    def invalidate(
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        invalidations.append((activation_id, reason))
        return original_invalidate(activation_id, reason=reason)  # type: ignore[arg-type]

    speech.invalidate_activation = invalidate  # type: ignore[method-assign]
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        sessions,  # type: ignore[arg-type]
        chat_owner=chat,
        speech_owner=speech,
    )
    attempts: list[ActivationAttempt] = []

    for index in range(100):
        result = orchestrator.reactivate(make_plan("b", text_only=True))
        assert result.attempt is not None
        attempt = result.attempt
        attempts.append(attempt)
        if index:
            previous = attempts[index - 1]
            assert not coordinator.report_failure(
                previous,
                ActivationError(code="stale_failure", stage="test"),
                cleanup_status=ActivationCleanupStatus.PENDING,
            )
            assert coordinator.can_start_work(attempt)
        request_id = f"f7-stress-{index}"
        request = chat.accept(attempt, request_id)
        assert request is not None
        assert not speech.begin_interaction(
            request_id,
            chat_request=request,
            reference_audio=Path("voice-b.wav"),
        )

        assert coordinator.report_failure(
            attempt,
            ActivationError(code="public_failure", stage="test"),
            cleanup_status=ActivationCleanupStatus.PENDING,
        )
        assert not attempt.admits_new_work
        assert speech.interaction_status(request_id) is None
        assert orchestrator._cleanup_obligations == {}

    assert len({attempt.activation_id for attempt in attempts}) == 100
    assert len(chat.cancelled) == 100
    assert all(len(cancelled[2]) == 1 for cancelled in chat.cancelled)
    assert len(invalidations) == 100
    assert all(reason == "activation_failed" for _, reason in invalidations)


def test_f7_failure_notification_shutdown_reentry_cleans_exactly_once() -> None:
    coordinator = CharacterActivationCoordinator()
    sessions = FakeSessionManager()
    chat = RegistryChatOwner(coordinator)
    speech = FakeSpeechOwner(coordinator)
    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        sessions,  # type: ignore[arg-type]
        chat_owner=chat,
        speech_owner=speech,
    )
    accepted = orchestrator.reactivate(make_plan("b", text_only=True))
    assert accepted.attempt is not None
    attempt = accepted.attempt
    request = chat.accept(attempt, "f7-shutdown")
    assert request is not None
    observations: list[tuple[bool, bool]] = []

    def shutdown_from_failure(snapshot: object) -> None:
        if not isinstance(snapshot, FailedSnapshot) or observations:
            return
        observations.append(
            (
                coordinator.can_start_work(attempt),
                chat.accept(attempt, "f7-late") is not None,
            )
        )
        assert coordinator.begin_shutdown()

    coordinator.state_changed.connect(shutdown_from_failure)
    assert coordinator.report_failure(
        attempt,
        ActivationError(code="public_failure", stage="test"),
        cleanup_status=ActivationCleanupStatus.PENDING,
    )

    activation_id = attempt.activation_id
    assert observations == [(False, False)]
    assert coordinator.shutdown_started
    assert chat.cancelled == [
        (activation_id, "app_shutting_down", ("f7-shutdown",))
    ]
    assert speech.invalidated == [(activation_id, "app_shutting_down")]
    assert orchestrator._cleanup_obligations == {}


class RetryCleanupScript:
    """Deterministic raising owner used by the A13 retry contract tests."""

    def __init__(
        self,
        failures: int | dict[object, int] = 0,
        *,
        before_outcome: Callable[[object, int], None] | None = None,
    ) -> None:
        self.failures = failures
        self.before_outcome = before_outcome
        self.calls: list[tuple[object, str]] = []
        self.call_counts: dict[object, int] = {}
        self.successes: list[object] = []
        self.in_flight: set[object] = set()
        self.maximum_in_flight = 0

    def _failure_limit(self, activation_id: object) -> int:
        if isinstance(self.failures, dict):
            return self.failures.get(activation_id, 0)
        return self.failures

    def invoke(self, activation_id: object, reason: str) -> tuple[str, ...]:
        assert activation_id not in self.in_flight
        assert activation_id not in self.successes
        self.in_flight.add(activation_id)
        self.maximum_in_flight = max(self.maximum_in_flight, len(self.in_flight))
        count = self.call_counts.get(activation_id, 0) + 1
        self.call_counts[activation_id] = count
        self.calls.append((activation_id, reason))
        try:
            if self.before_outcome is not None:
                self.before_outcome(activation_id, count)
            if count <= self._failure_limit(activation_id):
                raise RuntimeError("transient exact cleanup failure")
            self.successes.append(activation_id)
            return ("settled",)
        finally:
            self.in_flight.remove(activation_id)

    def chat_callback(
        self,
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        return self.invoke(activation_id, reason)

    def speech_callback(
        self,
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        return self.invoke(activation_id, reason)


def test_a13_01_chat_failure_stays_pending_until_exact_redrive() -> None:
    harness = make_harness(a_text_only=True)
    script = RetryCleanupScript(failures=1)
    harness.chat.cancel_chat_requests_for_activation = script.chat_callback  # type: ignore[method-assign]

    assert harness.coordinator.begin_shutdown()

    activation_id = harness.activation_a.activation_id
    obligation = harness.orchestrator._cleanup_obligations[activation_id]
    assert harness.coordinator.snapshot.state is ProductActivationState.SHUTTING_DOWN
    assert obligation.chat_state.value == "pending"
    assert not obligation.chat_in_flight
    assert script.call_counts[activation_id] == 1
    assert not harness.orchestrator.shutdown_cleanup_complete

    assert harness.orchestrator.drive_shutdown_cleanup()
    assert script.call_counts[activation_id] == 2
    assert script.successes == [activation_id]
    assert harness.orchestrator.cleanup_obligation_count == 0
    assert harness.orchestrator.shutdown_cleanup_complete


def test_a13_02_speech_failure_stays_pending_until_exact_redrive() -> None:
    harness = make_harness(a_text_only=True)
    script = RetryCleanupScript(failures=1)
    harness.speech.invalidate_activation = script.speech_callback  # type: ignore[method-assign]

    assert harness.coordinator.begin_shutdown()

    activation_id = harness.activation_a.activation_id
    obligation = harness.orchestrator._cleanup_obligations[activation_id]
    assert obligation.speech_state.value == "pending"
    assert obligation.chat_state.value == "complete"
    assert script.call_counts[activation_id] == 1
    assert not harness.orchestrator.shutdown_cleanup_complete

    assert harness.orchestrator.drive_shutdown_cleanup()
    assert script.call_counts[activation_id] == 2
    assert script.successes == [activation_id]
    assert harness.orchestrator.shutdown_cleanup_complete


def test_a13_03_reentrant_redrive_does_not_recurse_same_owner() -> None:
    harness = make_harness(a_text_only=True)
    observations: list[tuple[int, bool, bool]] = []

    def reenter(activation_id: object, count: int) -> None:
        if count != 1:
            return
        obligation = harness.orchestrator._cleanup_obligations[activation_id]  # type: ignore[index]
        nested_complete = harness.orchestrator.drive_shutdown_cleanup()
        observations.append((count, obligation.chat_in_flight, nested_complete))

    script = RetryCleanupScript(failures=1, before_outcome=reenter)
    harness.chat.cancel_chat_requests_for_activation = script.chat_callback  # type: ignore[method-assign]

    assert harness.coordinator.begin_shutdown()

    activation_id = harness.activation_a.activation_id
    obligation = harness.orchestrator._cleanup_obligations[activation_id]
    assert observations == [(1, True, False)]
    assert script.call_counts[activation_id] == 1
    assert obligation.chat_state.value == "pending"
    assert not obligation.chat_in_flight

    assert harness.orchestrator.drive_shutdown_cleanup()
    assert script.call_counts[activation_id] == 2
    assert script.successes == [activation_id]


def test_a13_04_successful_callback_nested_progress_completes_once() -> None:
    harness = make_harness(a_text_only=True)
    nested_results: list[bool] = []

    def reenter(_activation_id: object, count: int) -> None:
        if count == 1:
            nested_results.append(harness.orchestrator.drive_shutdown_cleanup())

    script = RetryCleanupScript(before_outcome=reenter)
    harness.chat.cancel_chat_requests_for_activation = script.chat_callback  # type: ignore[method-assign]

    assert harness.coordinator.begin_shutdown()

    activation_id = harness.activation_a.activation_id
    assert nested_results == [False]
    assert script.call_counts[activation_id] == 1
    assert script.successes == [activation_id]
    assert harness.orchestrator.shutdown_cleanup_complete
    assert harness.orchestrator.cleanup_obligation_count == 0


def test_a13_05_permanent_failures_remain_bounded_until_success() -> None:
    harness = make_harness(a_text_only=True)
    script = RetryCleanupScript(failures=4)
    harness.chat.cancel_chat_requests_for_activation = script.chat_callback  # type: ignore[method-assign]
    activation_id = harness.activation_a.activation_id

    assert harness.coordinator.begin_shutdown()
    obligation = harness.orchestrator._cleanup_obligations[activation_id]
    for expected_count in range(1, 5):
        assert script.call_counts[activation_id] == expected_count
        assert harness.orchestrator._cleanup_obligations == {
            activation_id: obligation
        }
        assert obligation.chat_state.value == "pending"
        assert not obligation.chat_in_flight
        if expected_count < 4:
            assert not harness.orchestrator.drive_shutdown_cleanup()

    assert harness.orchestrator.drive_shutdown_cleanup()
    assert script.call_counts[activation_id] == 5
    assert script.successes == [activation_id]
    assert harness.orchestrator.cleanup_obligation_count == 0


def test_a13_06_completed_shutdown_redrives_are_strict_noops() -> None:
    harness = make_harness(a_text_only=True)
    script = RetryCleanupScript()
    harness.chat.cancel_chat_requests_for_activation = script.chat_callback  # type: ignore[method-assign]

    assert harness.coordinator.begin_shutdown()
    activation_id = harness.activation_a.activation_id
    completed_calls = tuple(script.calls)

    for _ in range(25):
        assert harness.orchestrator.drive_shutdown_cleanup()

    assert script.calls == list(completed_calls)
    assert script.call_counts[activation_id] == 1
    assert harness.orchestrator.cleanup_obligation_count == 0
    assert harness.orchestrator.shutdown_cleanup_complete


def test_a13_07_mixed_domains_retry_without_collapsing_physical_barriers() -> None:
    harness = make_harness()
    chat = RetryCleanupScript(failures=1)
    speech = RetryCleanupScript()
    harness.chat.cancel_chat_requests_for_activation = chat.chat_callback  # type: ignore[method-assign]
    harness.speech.invalidate_activation = speech.speech_callback  # type: ignore[method-assign]
    original_close = harness.sessions.close_session
    close_attempts = 0

    def fail_close_once(
        session: CharacterSession,
        reason: str = "character_switch",
    ) -> CloseRequestResult:
        nonlocal close_attempts
        close_attempts += 1
        if close_attempts == 1:
            raise RuntimeError("transient Session close failure")
        return original_close(session, reason)

    harness.sessions.close_session = fail_close_once  # type: ignore[method-assign]
    harness.playback.play_for(harness.activation_a)

    assert harness.coordinator.begin_shutdown()

    activation_id = harness.activation_a.activation_id
    obligation = harness.orchestrator._cleanup_obligations[activation_id]
    assert chat.call_counts[activation_id] == 1
    assert speech.call_counts[activation_id] == 1
    assert obligation.chat_state.value == "pending"
    assert obligation.speech_state.value == "complete"
    assert obligation.playback_state.value == "pending"
    assert not obligation.close_requested
    assert close_attempts == 1

    assert not harness.orchestrator.drive_shutdown_cleanup()
    assert chat.call_counts[activation_id] == 2
    assert speech.call_counts[activation_id] == 1
    assert close_attempts == 2
    assert obligation.close_requested
    assert obligation.playback_state.value == "pending"
    assert not harness.orchestrator.shutdown_cleanup_complete

    harness.playback.release()
    assert activation_id in harness.orchestrator._cleanup_obligations
    assert harness.session_a is not None
    harness.sessions.finish_logical_close(harness.session_a)
    assert activation_id in harness.orchestrator._cleanup_obligations
    harness.sessions.finish_retirement(harness.session_a)

    assert harness.orchestrator.cleanup_obligation_count == 0
    assert harness.orchestrator.shutdown_cleanup_complete
    assert chat.call_counts[activation_id] == 2
    assert speech.call_counts[activation_id] == 1


def test_a13_08_existing_supersession_obligation_is_reused_on_shutdown() -> None:
    harness = make_harness(a_text_only=True)
    old_id = harness.activation_a.activation_id
    script = RetryCleanupScript(failures={old_id: 2})
    harness.chat.cancel_chat_requests_for_activation = script.chat_callback  # type: ignore[method-assign]

    accepted = harness.orchestrator.activate(make_plan("b", text_only=True))
    assert accepted.attempt is not None
    retained = harness.orchestrator._cleanup_obligations[old_id]
    assert script.call_counts[old_id] == 1

    assert harness.coordinator.begin_shutdown()

    assert harness.orchestrator._cleanup_obligations[old_id] is retained
    assert script.call_counts[old_id] == 2
    assert not harness.orchestrator.shutdown_cleanup_complete
    assert harness.orchestrator.drive_shutdown_cleanup()
    assert script.call_counts[old_id] == 3
    assert script.successes.count(old_id) == 1
    assert harness.orchestrator.cleanup_obligation_count == 0


def test_a13_09_old_retry_is_exact_with_fresh_same_character_activation() -> None:
    harness = make_harness(a_text_only=True)
    old_id = harness.activation_a.activation_id
    owned: dict[object, set[str]] = {old_id: {"old"}}
    calls: dict[object, int] = {}
    fresh_id: object | None = None
    fresh_seen_during_old_retry: list[set[str]] = []

    def cancel_exact(
        activation_id: object,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        del reason
        calls[activation_id] = calls.get(activation_id, 0) + 1
        if activation_id == old_id and calls[activation_id] <= 2:
            if fresh_id is not None:
                fresh_seen_during_old_retry.append(set(owned[fresh_id]))
            raise RuntimeError("old exact cleanup retry")
        removed = tuple(owned.pop(activation_id, ()))
        return removed

    harness.chat.cancel_chat_requests_for_activation = cancel_exact  # type: ignore[method-assign]
    accepted = harness.orchestrator.reactivate(make_plan("a", text_only=True))
    assert accepted.attempt is not None
    fresh_id = accepted.attempt.activation_id
    assert fresh_id != old_id
    owned[fresh_id] = {"fresh"}

    assert harness.coordinator.begin_shutdown()

    assert fresh_seen_during_old_retry == [{"fresh"}]
    assert fresh_id not in owned
    assert owned[old_id] == {"old"}
    assert not harness.orchestrator.shutdown_cleanup_complete
    assert harness.orchestrator.drive_shutdown_cleanup()
    assert owned == {}
    assert calls[old_id] == 3
    assert calls[fresh_id] == 1


def test_a13_10_coordinator_closer_suppression_does_not_lose_retry() -> None:
    harness = make_harness(a_text_only=True)
    script = RetryCleanupScript(failures=1)
    harness.chat.cancel_chat_requests_for_activation = script.chat_callback  # type: ignore[method-assign]

    def unrelated_failing_closer() -> None:
        raise RuntimeError("C-C1 suppresses closer exceptions")

    harness.coordinator.register_shutdown_admission_closer(
        unrelated_failing_closer
    )

    assert harness.coordinator.begin_shutdown()

    activation_id = harness.activation_a.activation_id
    assert harness.coordinator.shutdown_started
    assert script.call_counts[activation_id] == 1
    assert activation_id in harness.orchestrator._cleanup_obligations
    assert not harness.orchestrator.shutdown_cleanup_complete
    assert harness.orchestrator.drive_shutdown_cleanup()
    assert script.call_counts[activation_id] == 2
    assert harness.orchestrator.shutdown_cleanup_complete


def test_a13_retryable_shutdown_cleanup_1000_cycle_stress(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(50, logger="app.services.character_activation_orchestrator")

    for cycle in range(1000):
        voice_cycle = cycle % 10 == 0
        harness = make_harness(a_text_only=not voice_cycle)
        chat_failures = cycle % 4
        speech_failures = (cycle // 4) % 3
        chat: RetryCleanupScript

        def reenter_once(_activation_id: object, count: int) -> None:
            if count == 1 and cycle % 7 == 0:
                harness.orchestrator.drive_shutdown_cleanup()

        chat = RetryCleanupScript(
            failures=chat_failures,
            before_outcome=reenter_once,
        )
        speech = RetryCleanupScript(failures=speech_failures)
        harness.chat.cancel_chat_requests_for_activation = chat.chat_callback  # type: ignore[method-assign]
        harness.speech.invalidate_activation = speech.speech_callback  # type: ignore[method-assign]

        if voice_cycle:
            harness.playback.play_for(harness.activation_a)
            if cycle % 30 == 0:
                original_close = harness.sessions.close_session
                close_attempts = 0

                def fail_close_once(
                    session: CharacterSession,
                    reason: str = "character_switch",
                ) -> CloseRequestResult:
                    nonlocal close_attempts
                    close_attempts += 1
                    if close_attempts == 1:
                        raise RuntimeError("stress Session close failure")
                    return original_close(session, reason)

                harness.sessions.close_session = fail_close_once  # type: ignore[method-assign]
        elif cycle % 20 == 1:
            harness.orchestrator.activate(make_plan("b", text_only=True))
        elif cycle % 20 == 2:
            harness.orchestrator.reactivate(make_plan("a", text_only=True))

        assert harness.coordinator.begin_shutdown()
        maximum_obligations = harness.orchestrator.cleanup_obligation_count
        for _ in range(8):
            maximum_obligations = max(
                maximum_obligations,
                harness.orchestrator.cleanup_obligation_count,
            )
            harness.orchestrator.drive_shutdown_cleanup()
            if all(
                obligation.chat_state.value == "complete"
                and obligation.speech_state.value == "complete"
                for obligation in harness.orchestrator._cleanup_obligations.values()
            ):
                break

        if voice_cycle:
            if harness.playback.current is not None:
                harness.playback.release()
            assert harness.session_a is not None
            if not harness.sessions.is_session_terminal(harness.session_a):
                harness.sessions.finish_logical_close(harness.session_a)
            if not harness.sessions.runtime_retirement_complete(harness.session_a):
                harness.sessions.finish_retirement(harness.session_a)

        assert harness.orchestrator.drive_shutdown_cleanup()
        calls_after_drain = (tuple(chat.calls), tuple(speech.calls))
        for _ in range(3):
            assert harness.orchestrator.drive_shutdown_cleanup()
        assert (tuple(chat.calls), tuple(speech.calls)) == calls_after_drain
        assert harness.orchestrator.cleanup_obligation_count == 0
        assert harness.orchestrator._cleanup_obligations == {}
        assert not chat.in_flight
        assert not speech.in_flight
        assert len(chat.successes) == len(set(chat.successes))
        assert len(speech.successes) == len(set(speech.successes))
        assert maximum_obligations <= 2
