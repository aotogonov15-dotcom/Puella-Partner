from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Signal

from app.models.character_activation import (
    ActivationCleanupStatus,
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
    TtsPreloadAcceptance,
    TtsPreloadPhysicalState,
    TtsRuntimeRetired,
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
        self.session_event.emit((session, "runtime_retired"))

    def make_ready(self, session: CharacterSession) -> None:
        assert session is self.current_session
        session.state = CharacterSessionState.ACTIVE
        self.ready.add(session.character_session_id)
        self.session_event.emit((session, "session_active"))

    def lose_readiness(self, session: CharacterSession) -> None:
        self.ready.discard(session.character_session_id)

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


def make_harness(*, a_text_only: bool = False) -> Harness:
    coordinator = CharacterActivationCoordinator()
    plan_a = make_plan("a", text_only=a_text_only)
    accepted = coordinator.accept(plan_a)
    assert accepted.attempt is not None
    activation_a = accepted.attempt
    assert coordinator.commit(activation_a).outcome.value == "committed"
    sessions = FakeSessionManager()
    session_a = None if a_text_only else sessions.install_active(plan_a)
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
        session_a,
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


def test_c5_g_failure_before_session_allocation_has_no_fake_cleanup() -> None:
    harness = make_harness(a_text_only=True)
    harness.sessions.reserve_error = RuntimeError("reserve failed")
    result = harness.orchestrator.activate(make_plan("b"))
    assert result.attempt is not None

    snapshot = harness.coordinator.snapshot
    assert isinstance(snapshot, FailedSnapshot)
    assert snapshot.cleanup_status is ActivationCleanupStatus.NOT_REQUIRED
    assert harness.sessions.sessions == []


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
