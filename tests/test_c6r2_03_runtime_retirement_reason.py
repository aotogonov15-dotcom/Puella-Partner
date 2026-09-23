"""C6R2-03: application shutdown keeps the exact Runtime retirement contract."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from app.models.character_session import CharacterSession, CharacterSessionState
from app.models.voice_profile import ResolvedNeutralVoiceProfile, ResolvedVoiceProfile
from app.models.character_activation import CharacterActivationPlan
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.character_activation_orchestrator import CharacterActivationOrchestrator
from app.services.character_session_manager import CharacterSessionManager
from app.services.tts_service import TtsRuntimeRetired
from test_character_activation_orchestrator import RetirementControlledTts


class ContractTts(RetirementControlledTts):
    """Enforce the frozen TTS reason vocabulary without starting a worker."""

    accepted_reasons = frozenset(
        {"character_switch", "worker_failure", "session_initialization_failed"}
    )

    def __init__(self) -> None:
        super().__init__()
        self.attempted: list[tuple[str, str, int]] = []
        self.accepted: list[tuple[str, str, int]] = []
        self.unsupported = 0
        self.transient_failures = 0

    def _validate(self, reason: str, kwargs: dict[str, object]) -> None:
        self.attempted.append(
            (reason, str(kwargs["character_session_id"]), int(kwargs["worker_generation"]))
        )
        if reason not in self.accepted_reasons:
            self.unsupported += 1
            raise ValueError("unsupported Runtime retirement reason")

    def prepare_runtime_retirement(self, reason: str, **kwargs: object) -> bool:
        self._validate(reason, kwargs)
        return True

    def retire_runtime(self, reason: str, **kwargs: object) -> bool:
        self._validate(reason, kwargs)
        if self.transient_failures:
            self.transient_failures -= 1
            raise RuntimeError("transient exact retirement failure")
        exact = (reason, str(kwargs["character_session_id"]), int(kwargs["worker_generation"]))
        if exact not in self.accepted:
            self.accepted.append(exact)
        return True

    def complete(self, session: CharacterSession) -> None:
        self.runtime_retired.emit(
            TtsRuntimeRetired(
                worker_generation=int(session.worker_generation),
                character_session_id=session.character_session_id,
                reason=self.accepted[-1][0],
            )
        )


@dataclass
class ShutdownRuntime:
    tts: ContractTts
    sessions: CharacterSessionManager
    coordinator: CharacterActivationCoordinator
    orchestrator: CharacterActivationOrchestrator
    session: CharacterSession
    activation_id: object
    events: list[str] = field(default_factory=list)
    old_session: CharacterSession | None = None


def make_shutdown_runtime(
    *, character: str = "b", initially_closing: bool = False,
    retired_old: bool = False,
) -> ShutdownRuntime:
    plan = CharacterActivationPlan(
        character_id=character,
        display_name=character.upper(),
        instructions="test",
        voice_profile=ResolvedVoiceProfile(
            voice_profile_id=f"voice-{character}",
            revision=1,
            neutral=ResolvedNeutralVoiceProfile(
                reference_audio=Path(f"C:/private/{character}.wav"),
                preprocessing={},
                backend_options={},
            ),
        ),
        character_lora=None,
    )
    coordinator = CharacterActivationCoordinator()
    result = coordinator.accept(plan)
    assert result.attempt is not None
    assert coordinator.commit(result.attempt).outcome.value == "committed"
    tts = ContractTts()
    sessions = CharacterSessionManager(tts)  # type: ignore[arg-type]
    old_session = None
    if retired_old:
        old_session = sessions.reserve_session(plan)
        old_session.mark_initialization_begun()
        old_session.state = CharacterSessionState.ACTIVE
        old_session.worker_generation = 1
        sessions.close_session(old_session, "character_switch")
        tts.complete(old_session)
        assert sessions.runtime_retirement_complete(old_session)
    session = sessions.reserve_session(plan)
    session.mark_initialization_begun()
    session.state = CharacterSessionState.ACTIVE
    session.worker_generation = 2 if retired_old else 1
    if initially_closing:
        session.begin_closing()
    orchestrator = CharacterActivationOrchestrator(coordinator, sessions)
    harness = ShutdownRuntime(
        tts, sessions, coordinator, orchestrator, session,
        result.attempt.activation_id, old_session=old_session,
    )
    sessions.session_event.connect(lambda event: harness.events.append(event.stage))
    return harness


def test_f6_01_shutdown_translates_reason_and_waits_for_exact_completion() -> None:
    h = make_shutdown_runtime()
    assert h.coordinator.begin_shutdown()
    exact = ("character_switch", h.session.character_session_id, 1)
    assert h.tts.unsupported == 0
    assert h.tts.accepted == [exact]
    assert h.session.state is CharacterSessionState.CLOSING
    assert not h.sessions.runtime_retirement_complete(h.session)
    assert not h.orchestrator.shutdown_cleanup_complete
    h.tts.complete(h.session)
    assert h.sessions.runtime_retirement_complete(h.session)
    assert h.orchestrator.shutdown_cleanup_complete


def test_f6_02_repeated_physical_wait_does_not_resubmit_retirement() -> None:
    h = make_shutdown_runtime()
    assert h.coordinator.begin_shutdown()
    attempts = list(h.tts.attempted)
    for _ in range(30):
        assert not h.orchestrator.drive_shutdown_cleanup()
        assert not h.orchestrator.shutdown_cleanup_retry_needed
    assert h.tts.attempted == attempts
    assert h.tts.unsupported == 0
    assert len(h.tts.accepted) == 1
    h.tts.complete(h.session)
    assert h.orchestrator.shutdown_cleanup_complete


def test_f6_03_already_closing_session_reuses_exact_handoff() -> None:
    h = make_shutdown_runtime(initially_closing=True)
    assert h.coordinator.begin_shutdown()
    assert h.tts.unsupported == 0
    assert len(h.tts.accepted) == 1
    assert h.events.count("session_closing") == 0
    for _ in range(3):
        h.orchestrator.drive_shutdown_cleanup()
    assert len(h.tts.accepted) == 1
    h.tts.complete(h.session)
    assert h.orchestrator.shutdown_cleanup_complete


@pytest.mark.parametrize("existing_reason", ["session_initialization_failed", "character_switch"])
def test_f6_04_05_existing_retirement_owner_survives_shutdown(
    existing_reason: str,
) -> None:
    h = make_shutdown_runtime(initially_closing=True)
    h.tts.accepted.append((existing_reason, h.session.character_session_id, 1))
    h.session.mark_retirement_handed_off()
    assert h.coordinator.begin_shutdown()
    assert h.tts.unsupported == 0
    assert h.tts.accepted[0][0] == existing_reason
    assert len(h.tts.accepted) == 1
    assert h.tts.attempted == []
    h.tts.complete(h.session)
    assert h.orchestrator.shutdown_cleanup_complete


def test_f6_09_transient_retirement_error_retries_with_valid_reason() -> None:
    h = make_shutdown_runtime()
    h.tts.transient_failures = 1
    assert h.coordinator.begin_shutdown()
    assert h.tts.unsupported == 0
    assert h.tts.accepted == []
    assert h.orchestrator.shutdown_cleanup_retry_needed
    assert not h.orchestrator.drive_shutdown_cleanup()
    assert len(h.tts.accepted) == 1
    assert all(reason == "character_switch" for reason, _, _ in h.tts.attempted)
    h.tts.complete(h.session)
    assert h.orchestrator.shutdown_cleanup_complete


def test_f6_06_terminal_failed_start_never_retires_again() -> None:
    h = make_shutdown_runtime()
    h.session.begin_closing(terminal_state=CharacterSessionState.FAILED)
    h.session.finish_retirement()
    assert h.coordinator.begin_shutdown()
    assert h.tts.attempted == []
    assert h.tts.unsupported == 0
    assert h.orchestrator.shutdown_cleanup_complete
    assert h.sessions.runtime_retirement_complete(h.session)


def test_f6_08_same_character_stale_completion_cannot_retire_fresh_runtime() -> None:
    h = make_shutdown_runtime(retired_old=True)
    assert h.old_session is not None
    assert h.old_session.character_session_id != h.session.character_session_id
    assert h.old_session.worker_generation != h.session.worker_generation
    assert h.coordinator.begin_shutdown()
    assert len(h.tts.accepted) == 2
    assert h.tts.accepted[-1] == (
        "character_switch", h.session.character_session_id, 2
    )
    h.tts.runtime_retired.emit(
        TtsRuntimeRetired(1, h.old_session.character_session_id, "character_switch")
    )
    assert not h.sessions.runtime_retirement_complete(h.session)
    assert not h.orchestrator.shutdown_cleanup_complete
    h.tts.complete(h.session)
    assert h.orchestrator.shutdown_cleanup_complete


def test_f6_runtime_reason_1000_cycle_stress() -> None:
    unsupported = 0
    duplicate_submissions = 0
    unfinished = 0
    for cycle in range(1000):
        h = make_shutdown_runtime(
            initially_closing=cycle % 5 in {1, 2},
            retired_old=cycle % 5 == 3,
        )
        if cycle % 5 == 2:
            h.tts.accepted.append(
                ("session_initialization_failed", h.session.character_session_id, 1)
            )
            h.session.mark_retirement_handed_off()
        elif cycle % 5 == 4:
            h.tts.transient_failures = 1
        assert h.coordinator.begin_shutdown()
        for _ in range(cycle % 4 + 1):
            h.orchestrator.drive_shutdown_cleanup()
        if h.tts.transient_failures == 0 and not h.session.retirement_handoff_complete:
            h.orchestrator.drive_shutdown_cleanup()
        if h.old_session is not None:
            h.tts.runtime_retired.emit(
                TtsRuntimeRetired(1, h.old_session.character_session_id, "character_switch")
            )
        assert not h.orchestrator.shutdown_cleanup_complete
        h.tts.complete(h.session)
        assert h.orchestrator.shutdown_cleanup_complete
        assert h.session.state is CharacterSessionState.CLOSED
        assert h.sessions.runtime_retirement_complete(h.session)
        unsupported += h.tts.unsupported
        actual = [call for call in h.tts.attempted if call[1] == h.session.character_session_id]
        retirement_submissions = len(actual) - (0 if cycle % 5 == 2 else 1)
        # A first close prepares then submits; a retry may submit once more.
        allowed = 0 if cycle % 5 == 2 else (2 if cycle % 5 == 4 else 1)
        duplicate_submissions += max(0, retirement_submissions - allowed)
        unfinished += int(not h.sessions.runtime_retirement_complete(h.session))
    assert unsupported == 0
    assert duplicate_submissions == 0
    assert unfinished == 0
