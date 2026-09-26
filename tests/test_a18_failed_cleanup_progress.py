"""A18: exact failed-activation cleanup progress and notification projection."""

from __future__ import annotations

import pytest

from app.main_window import MainWindow
from app.models.character_activation import (
    ActivationCleanupStatus,
    ActivationError,
    ActivationId,
    FailedSnapshot,
)
from app.services.assistant_speech_pipeline import SpeechCleanupPending
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.character_activation_orchestrator import CharacterActivationOrchestrator

from test_character_activation_orchestrator import (
    FakePlaybackQueue,
    FakeSessionManager,
    ProgressSpeechOwner,
    make_plan,
)
from test_main_window import FakeAudioPlayer, FakeTtsService, make_profile


def failed_activation(*, playback: bool = False):
    coordinator = CharacterActivationCoordinator()
    sessions = FakeSessionManager()
    speech = ProgressSpeechOwner(coordinator)
    queue = FakePlaybackQueue() if playback else None
    orchestrator = CharacterActivationOrchestrator(
        coordinator, sessions, speech_owner=speech, playback_queue=queue  # type: ignore[arg-type]
    )
    result = orchestrator.activate(make_plan("b", text_only=True))
    attempt = result.attempt
    assert attempt is not None
    speech.held.add(attempt.activation_id)
    if queue is not None:
        queue.play_for(attempt)
    assert coordinator.report_failure(
        attempt,
        ActivationError("test_failure", "test"),
        cleanup_status=ActivationCleanupStatus.PENDING,
    )
    assert isinstance(coordinator.snapshot, FailedSnapshot)
    assert coordinator.snapshot.cleanup_status is ActivationCleanupStatus.PENDING
    return coordinator, sessions, speech, queue, orchestrator, attempt


def test_a18_failed_activation_progress_reaches_complete(qapp) -> None:
    coordinator, _sessions, speech, _queue, orchestrator, attempt = failed_activation()
    assert orchestrator._cleanup_obligations[attempt.activation_id].speech_pending

    speech.complete(attempt.activation_id)
    qapp.processEvents()

    assert isinstance(coordinator.snapshot, FailedSnapshot)
    assert coordinator.snapshot.cleanup_status is ActivationCleanupStatus.COMPLETE
    assert attempt.activation_id not in orchestrator._cleanup_obligations
    assert not coordinator.can_start_work(attempt)
    assert not coordinator.can_start_activation(attempt)
    assert not coordinator.can_start_speech(attempt)
    assert coordinator.commit(attempt).outcome.value == "rejected"
    assert orchestrator.cleanup_obligation_count == 0


def test_a18_partial_duplicate_and_exact_playback_barriers(qapp) -> None:
    coordinator, _sessions, speech, queue, orchestrator, attempt = failed_activation(
        playback=True
    )
    assert queue is not None
    speech.complete(attempt.activation_id)
    qapp.processEvents()
    obligation = orchestrator._cleanup_obligations[attempt.activation_id]
    assert not obligation.speech_pending
    assert obligation.playback_pending
    assert isinstance(coordinator.snapshot, FailedSnapshot)
    assert coordinator.snapshot.cleanup_status is ActivationCleanupStatus.PENDING
    invalidations = len(speech.invalidated)
    speech.activation_cleanup_progress.emit(attempt.activation_id)
    qapp.processEvents()
    assert len(speech.invalidated) == invalidations
    assert coordinator.snapshot.cleanup_status is ActivationCleanupStatus.PENDING
    queue.release()
    assert coordinator.snapshot.cleanup_status is ActivationCleanupStatus.COMPLETE
    assert orchestrator.cleanup_obligation_count == 0
    speech.activation_cleanup_progress.emit(attempt.activation_id)
    qapp.processEvents()
    assert len(speech.invalidated) == invalidations
    assert orchestrator.cleanup_obligation_count == 0


@pytest.mark.parametrize("same_character", [False, True])
def test_a18_failed_cleanup_redrives_current_waiter(qapp, same_character: bool) -> None:
    coordinator, sessions, speech, _queue, orchestrator, failed = failed_activation()
    plan = make_plan("b" if same_character else "c", text_only=True)
    result = (
        orchestrator.reactivate(plan)
        if same_character
        else orchestrator.activate(plan)
    )
    current = result.attempt
    assert current is not None and current is not failed
    assert orchestrator.operation is not None
    assert orchestrator.operation.activation_id == current.activation_id
    assert sessions.reserve_calls == []
    assert coordinator.current is None
    speech.complete(failed.activation_id)
    qapp.processEvents()
    assert coordinator.current is current
    assert coordinator.snapshot.state.value == "text_only"
    assert not coordinator.can_start_work(failed)
    assert orchestrator.cleanup_obligation_count == 1  # current is registered
    speech.activation_cleanup_progress.emit(failed.activation_id)
    qapp.processEvents()
    assert coordinator.current is current
    assert orchestrator.cleanup_obligation_count == 1


@pytest.mark.parametrize("same_character", [False, True])
def test_a18_stale_failed_cleanup_does_not_mutate_new_current(
    qapp, same_character: bool
) -> None:
    coordinator, _sessions, speech, _queue, orchestrator, failed = failed_activation()
    plan = make_plan("b" if same_character else "c", text_only=True)
    b2 = (
        coordinator.reactivate(plan) if same_character else coordinator.accept(plan)
    ).attempt
    assert b2 is not None
    assert coordinator.commit(b2).outcome.value == "committed"
    b3 = coordinator.reactivate(make_plan("d", text_only=True)).attempt
    assert b3 is not None
    assert coordinator.commit(b3).outcome.value == "committed"
    before = coordinator.snapshot
    speech.complete(failed.activation_id)
    qapp.processEvents()
    assert failed.activation_id not in orchestrator._cleanup_obligations
    assert coordinator.current is b3
    assert coordinator.snapshot == before
    assert not coordinator.can_start_work(failed)


def test_a18_cleanup_after_shutdown_does_not_restart_product(qapp) -> None:
    coordinator, _sessions, speech, _queue, orchestrator, failed = failed_activation()
    assert coordinator.begin_shutdown()
    assert not orchestrator.shutdown_cleanup_complete
    speech.complete(failed.activation_id)
    qapp.processEvents()
    assert orchestrator.shutdown_cleanup_complete
    assert orchestrator.cleanup_obligation_count == 0
    assert coordinator.shutdown_started
    assert not coordinator.can_start_work(failed)
    assert orchestrator.operation is None


def make_window():
    coordinator = CharacterActivationCoordinator()
    window = MainWindow(
        character_profile=make_profile(),
        activation_coordinator=coordinator,
        tts_service=FakeTtsService(),
        audio_player=FakeAudioPlayer(),
    )
    return coordinator, window


@pytest.mark.parametrize(
    "message",
    [
        "exact Speech generation result is still pending",
        "exact Speech cleanup is still pending",
    ],
)
def test_a18_main_window_expected_wait_preserves_projection(
    qapp, monkeypatch, message: str
) -> None:
    coordinator, window = make_window()
    attempt = coordinator.accept(make_plan("b", text_only=True)).attempt
    assert attempt is not None
    assert coordinator.commit(attempt).outcome.value == "committed"
    assert window.bind_chat_activation(attempt)
    pipeline = window.speech_pipeline
    assert pipeline is not None
    projections: list[bool] = []
    original_refresh = window._refresh_chat_panel_state

    def refresh() -> None:
        projections.append(window.accepts_new_interactions)
        original_refresh()

    def wait() -> tuple[str, ...]:
        raise SpeechCleanupPending(message)

    monkeypatch.setattr(window, "_refresh_chat_panel_state", refresh)
    monkeypatch.setattr(pipeline, "invalidate_unauthorized_speech", wait)
    assert coordinator.report_failure(
        attempt,
        ActivationError("test_failure", "test"),
        cleanup_status=ActivationCleanupStatus.PENDING,
    )
    window._on_activation_state_changed(None)
    assert window.chat_activation is None
    assert projections and projections[-1] is False
    assert not window.accepts_new_interactions
    assert not window.speech_available
    assert not window.send_button.isEnabled()


def test_a18_main_window_unexpected_exception_stays_visible(qapp, monkeypatch) -> None:
    _coordinator, window = make_window()
    pipeline = window.speech_pipeline
    assert pipeline is not None

    def broken() -> tuple[str, ...]:
        raise ValueError("unexpected speech failure")

    monkeypatch.setattr(pipeline, "invalidate_unauthorized_speech", broken)
    with pytest.raises(ValueError, match="unexpected speech failure"):
        window._on_activation_state_changed(None)

    def same_message_but_untyped() -> tuple[str, ...]:
        raise RuntimeError("exact Speech cleanup is still pending")

    monkeypatch.setattr(pipeline, "invalidate_unauthorized_speech", same_message_but_untyped)
    with pytest.raises(RuntimeError, match="exact Speech cleanup is still pending"):
        window._on_activation_state_changed(None)


def test_a18_main_window_reentry_uses_latest_activation(qapp, monkeypatch) -> None:
    coordinator, window = make_window()
    b1 = coordinator.accept(make_plan("b", text_only=True)).attempt
    assert b1 is not None
    assert coordinator.commit(b1).outcome.value == "committed"
    assert window.bind_chat_activation(b1)
    pipeline = window.speech_pipeline
    assert pipeline is not None
    calls = 0
    latest = None

    def reenter() -> tuple[str, ...]:
        nonlocal calls, latest
        calls += 1
        if calls == 1:
            latest = coordinator.reactivate(make_plan("b", text_only=True)).attempt
            assert latest is not None
            assert coordinator.commit(latest).outcome.value == "committed"
            assert window.bind_chat_activation(latest)
            raise SpeechCleanupPending("exact Speech cleanup is still pending")
        return ()

    monkeypatch.setattr(pipeline, "invalidate_unauthorized_speech", reenter)
    window._on_activation_state_changed(None)
    assert calls <= 3
    assert latest is not None and latest is not b1
    assert window.chat_activation is latest
    assert window.accepts_new_interactions
    assert not window.speech_available


def test_a18_main_window_wait_during_shutdown_keeps_controls_closed(
    qapp, monkeypatch
) -> None:
    coordinator, window = make_window()
    pipeline = window.speech_pipeline
    assert pipeline is not None

    def wait() -> tuple[str, ...]:
        raise SpeechCleanupPending("exact Speech cleanup is still pending")

    monkeypatch.setattr(pipeline, "invalidate_unauthorized_speech", wait)
    assert coordinator.begin_shutdown()
    window._on_activation_state_changed(None)
    assert window._is_closing
    assert not window.accepts_new_interactions
    assert not window.speech_available
    assert not window.send_button.isEnabled()


def test_a18_1400_failed_cleanup_lifecycles_are_bounded(qapp) -> None:
    coordinator = CharacterActivationCoordinator()
    sessions = FakeSessionManager()
    speech = ProgressSpeechOwner(coordinator)
    queue = FakePlaybackQueue()
    orchestrator = CharacterActivationOrchestrator(
        coordinator, sessions, speech_owner=speech, playback_queue=queue  # type: ignore[arg-type]
    )
    max_retained = 0
    for index in range(1400):
        result = orchestrator.activate(make_plan(f"b-{index % 3}", text_only=True))
        attempt = result.attempt
        assert attempt is not None
        speech.held.add(attempt.activation_id)
        if index % 2:
            queue.play_for(attempt)
        assert coordinator.report_failure(
            attempt,
            ActivationError("stress_failure", "test"),
            cleanup_status=ActivationCleanupStatus.PENDING,
        )
        max_retained = max(max_retained, orchestrator.cleanup_obligation_count)
        assert coordinator.snapshot.cleanup_status is ActivationCleanupStatus.PENDING
        assert not coordinator.can_start_work(attempt)
        if index % 5 == 0:
            speech.activation_cleanup_progress.emit(ActivationId.create())
        speech.complete(attempt.activation_id)
        if index % 3 == 0:
            speech.activation_cleanup_progress.emit(attempt.activation_id)
        qapp.processEvents()
        if index % 2:
            assert coordinator.snapshot.cleanup_status is ActivationCleanupStatus.PENDING
            queue.release()
        assert coordinator.snapshot.cleanup_status is ActivationCleanupStatus.COMPLETE
        assert orchestrator.cleanup_obligation_count == 0
        assert orchestrator._failed_cleanup is None
        assert not coordinator.can_start_work(attempt)
    assert max_retained <= 1
