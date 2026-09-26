"""C-C7: production startup composes the existing exact activation pipeline."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication

from app import main as app_main
from app.main_window import MainWindow
from app.models.character_session import CharacterSessionState
from app.services.app_close_coordinator import AppCloseState
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.character_activation_orchestrator import CharacterActivationOrchestrator
from app.services.audio_player import AudioPlayer, PlaybackReleased, PlaybackStarted, PlaybackTerminal
from app.services.tts_service import ActivationOwnedTtsRequestContext, TtsGenerationResult
from test_character_activation_orchestrator import (
    FakeChatOwner,
    FakePlaybackQueue,
    FakeSessionManager,
    FakeSpeechOwner,
    make_plan,
)
from test_main_window import FakeChatService, SyncThreadPool
from test_tts_service import (
    make_real_character_manager,
    service_factory,
    wait_for_signal_condition,
)


@pytest.mark.parametrize("text_first", [False, True])
def test_first_voice_uses_exact_session_then_product_speech(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    text_first: bool,
) -> None:
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    player = AudioPlayer(audio_output=QObject())  # type: ignore[arg-type]
    played: list[Path] = []

    def play(
        path: Path,
        *,
        playback_id: str | None = None,
        start_authorized: object | None = None,
    ) -> bool:
        if callable(start_authorized) and not start_authorized():
            return False
        assert playback_id is not None
        played.append(path)
        player.playback_attempt_started.emit(PlaybackStarted(playback_id, path))
        player.playback_terminal.emit(PlaybackTerminal(playback_id, path, "completed"))
        player.source_released.emit(PlaybackReleased(playback_id, path))
        return True

    monkeypatch.setattr(player, "play", play)
    monkeypatch.setattr(app_main, "TtsService", lambda *, parent: service)
    monkeypatch.setattr(app_main, "AudioPlayer", lambda *, parent: player)
    monkeypatch.setattr(
        app_main, "CharacterSessionManager", lambda _tts, *, parent: manager
    )
    chat = FakeChatService(replies=["strict worker reply."])
    real_window = MainWindow
    monkeypatch.setattr(
        app_main,
        "MainWindow",
        lambda **kwargs: real_window(
            **kwargs, chat_service=chat, thread_pool=SyncThreadPool()
        ),
    )
    preloads: list[dict[str, object]] = []
    original_preload = service.preload

    def record_preload(*args: object, **kwargs: object) -> str:
        preloads.append(dict(kwargs))
        return original_preload(*args, **kwargs)

    monkeypatch.setattr(service, "preload", record_preload)
    window, _close, sessions, _orchestrator = app_main._compose_application(
        qapp, profiles["a"]
    )
    qapp.processEvents()
    assert window.activation_coordinator.current is None
    assert sessions.current_session is None
    assert service.worker_generation == 0
    assert preloads == []

    menu = window.menuBar().actions()[0].menu()
    assert menu is not None
    if text_first:
        menu.actions()[1].trigger()
        text_attempt = window.activation_coordinator.current
        assert text_attempt is not None and text_attempt.plan.is_text_only
        assert window.chat_activation is text_attempt
        assert window.accepts_new_interactions
        assert not window.speech_available
        assert sessions.current_session is None
        assert service.worker_generation == 0 and preloads == []

    menu.actions()[0].trigger()
    voice_session = sessions.current_session
    assert voice_session is not None
    assert not window.speech_available
    assert len(preloads) == 1
    assert preloads[0]["character_session_mode"] == "explicit"
    assert preloads[0]["lifecycle_owner_id"] == voice_session.character_session_id
    assert isinstance(preloads[0]["activation_context"], ActivationOwnedTtsRequestContext)
    wait_for_signal_condition(
        sessions.session_event,
        lambda: voice_session.state is CharacterSessionState.ACTIVE
        and window.activation_coordinator.current is not None
        and window.speech_available,
    )
    voice_attempt = window.activation_coordinator.current
    assert voice_attempt is not None and not voice_attempt.plan.is_text_only
    assert window.chat_activation is voice_attempt
    assert service.worker_generation == 1

    results: list[TtsGenerationResult] = []
    service.generation_succeeded.connect(results.append)
    window.message_input.setText("speak")
    window.send_current_message()
    wait_for_signal_condition(service.generation_succeeded, lambda: bool(results))
    qapp.processEvents()
    assert chat.requests == ["speak"]
    assert played
    assert results[0].runtime_generation == voice_session.runtime_generation
    pipeline = window.speech_pipeline
    assert pipeline is not None
    interaction = pipeline._interactions[window._chat_interaction_id]
    provenance = interaction.start_provenance
    assert provenance is not None
    assert provenance.activation_id == voice_attempt.activation_id
    assert provenance.character_session_id == voice_session.character_session_id
    assert provenance.worker_generation == voice_session.worker_generation
    assert "strict worker reply." in window.history_edit.toPlainText()

    menu.actions()[1].trigger()
    wait_for_signal_condition(
        sessions.session_event,
        lambda: window.activation_coordinator.current is not None
        and window.activation_coordinator.current.plan.is_text_only,
    )
    text_after = window.activation_coordinator.current
    assert text_after is not None
    assert text_after.activation_id != voice_attempt.activation_id
    assert window.chat_activation is text_after
    assert window.accepts_new_interactions
    assert not window.speech_available
    assert len(preloads) == 1
    window.deleteLater()


def test_first_voice_preparation_is_fenced_by_app_close(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    monkeypatch.setattr(app_main, "TtsService", lambda *, parent: service)
    monkeypatch.setattr(
        app_main, "AudioPlayer",
        lambda *, parent: AudioPlayer(audio_output=QObject(), parent=parent),
    )
    monkeypatch.setattr(
        app_main, "CharacterSessionManager", lambda _tts, *, parent: manager
    )
    window, close, sessions, _orchestrator = app_main._compose_application(
        qapp, profiles["a"]
    )
    starts_after_latch: list[bool] = []
    original_start = service._process.start

    def record_start(*args: object) -> None:
        starts_after_latch.append(close.is_closing)
        original_start(*args)

    monkeypatch.setattr(service._process, "start", record_start)
    menu = window.menuBar().actions()[0].menu()
    assert menu is not None
    menu.actions()[0].trigger()
    first_session = sessions.current_session
    assert first_session is not None
    assert first_session.state is CharacterSessionState.INITIALIZING
    generations_before_close = service.worker_generation
    close.request_close()
    wait_for_signal_condition(
        close.state_changed,
        lambda: close.state is AppCloseState.QUIT_REQUESTED,
    )
    assert window.activation_coordinator.current is None
    assert not window.speech_available
    assert not service.is_running
    assert service.worker_generation == generations_before_close
    assert not any(starts_after_latch)
    assert first_session.runtime_retirement_complete
    window.deleteLater()


def test_c7_2000_unbound_startup_selection_and_shutdown_cycles() -> None:
    """Exercise first-selection paths without a fabricated startup activation."""
    for cycle in range(2000):
        coordinator = CharacterActivationCoordinator()
        sessions = FakeSessionManager()
        chat = FakeChatOwner(coordinator)
        speech = FakeSpeechOwner(coordinator)
        orchestrator = CharacterActivationOrchestrator(
            coordinator,
            sessions,  # type: ignore[arg-type]
            chat_owner=chat,
            speech_owner=speech,
            playback_queue=FakePlaybackQueue(),
        )
        assert coordinator.current is None and coordinator.desired is None
        assert sessions.current_session is None
        assert sessions.reserve_calls == [] and sessions.begin_calls == []
        assert not chat.bound

        mode = cycle % 9
        if mode == 1:
            selected = orchestrator.activate(make_plan("a", text_only=True))
            assert coordinator.current is selected.attempt
            assert sessions.current_session is None
            assert not coordinator.can_start_speech(selected.attempt)
        elif mode == 8:
            first = orchestrator.activate(make_plan("a", text_only=True))
            second = orchestrator.reactivate(make_plan("a", text_only=True))
            assert first.attempt is not None and second.attempt is not None
            assert coordinator.current is second.attempt
            assert second.attempt.activation_id != first.attempt.activation_id
            assert sessions.current_session is None
        elif mode in {2, 3, 4, 5, 6, 7}:
            if mode == 3:
                first = orchestrator.activate(make_plan("a", text_only=True))
                assert coordinator.current is first.attempt
                assert sessions.current_session is None
                selected = orchestrator.reactivate(make_plan("a"))
            else:
                selected = orchestrator.activate(make_plan("a"))
            first_session = sessions.current_session
            assert selected.attempt is not None and first_session is not None
            assert sessions.reserve_calls == ["a"]
            assert sessions.begin_calls == [first_session.character_session_id]
            assert not coordinator.can_start_speech(selected.attempt)

            if mode in {2, 3, 4}:
                sessions.make_ready(first_session)
                assert coordinator.current is selected.attempt
                assert coordinator.can_start_speech(selected.attempt)
            if mode == 4:
                next_text = orchestrator.reactivate(
                    make_plan("a", text_only=True)
                )
                assert next_text.attempt is not None
                sessions.finish_retirement(first_session)
                assert coordinator.current is next_text.attempt
                assert sessions.reserve_calls == ["a"]
                assert not coordinator.can_start_speech(next_text.attempt)
            elif mode == 5:
                b = orchestrator.activate(make_plan("b", text_only=True))
                c = orchestrator.activate(make_plan("c", text_only=True))
                assert b.attempt is not None and c.attempt is not None
                sessions.finish_retirement(first_session)
                sessions.session_event.emit((first_session, "stale_ready"))
                assert coordinator.current is c.attempt
                assert c.attempt.activation_id != b.attempt.activation_id
                assert not coordinator.can_start_speech(c.attempt)
            elif mode == 6:
                sessions.fail_initialization(first_session)
                assert coordinator.current is None
                assert not coordinator.can_start_speech(selected.attempt)
                sessions.finish_retirement(first_session)
                later = orchestrator.reactivate(make_plan("b", text_only=True))
                assert coordinator.current is later.attempt
            elif mode == 7:
                assert coordinator.begin_shutdown()
                assert coordinator.current is None

        if not coordinator.shutdown_started:
            assert coordinator.begin_shutdown()
        assert orchestrator.shutdown_cleanup_complete or sessions.current_session is not None
        for session in sessions.sessions:
            if session.state is CharacterSessionState.CLOSING or (
                session.state is CharacterSessionState.FAILED
                and not session.runtime_retirement_complete
            ):
                sessions.finish_retirement(session)
        assert orchestrator.drive_shutdown_cleanup()
        assert orchestrator.cleanup_obligation_count == 0
        assert coordinator.current is None and coordinator.desired is None
        assert not coordinator.reactivate(make_plan("late", text_only=True)).attempt
