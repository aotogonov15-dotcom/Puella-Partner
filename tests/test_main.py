from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, QProcess
from PySide6.QtWidgets import QApplication

from app import main as app_main
from app.main_window import MainWindow
from app.models.character_profile import CharacterProfile, VoiceConfig
from app.services.app_close_coordinator import AppCloseState
from app.services.audio_player import AudioPlayer
from app.services.tts_service import TtsService
from test_main_window import FakeChatService, SyncThreadPool


class RecordingSignal:
    def __init__(self) -> None:
        self.callbacks: list[object] = []

    def connect(self, callback: object) -> None:
        self.callbacks.append(callback)


class RecordingApplication:
    def __init__(self) -> None:
        self.aboutToQuit = RecordingSignal()
        self.quit_on_last_window_closed: bool | None = None

    def setQuitOnLastWindowClosed(self, enabled: bool) -> None:
        self.quit_on_last_window_closed = enabled


def make_profile(*, voice_enabled: bool) -> CharacterProfile:
    return CharacterProfile(
        character_id="test",
        display_name="彩音",
        first_person="わたし",
        personality=[],
        speaking_style=[],
        relationship="パートナー",
        response_rules=[],
        voice=VoiceConfig(
            enabled=voice_enabled,
            reference_audio="assets/private/test/reference.wav",
            settings={},
        ),
    )


def test_application_starts_unbound_without_preload_or_worker(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    class RecordingProcess(QProcess):
        def __init__(self) -> None:
            super().__init__()
            self.starts = 0

        def start(self, *args: object) -> None:
            self.starts += 1

    process = RecordingProcess()
    tts = TtsService(process=process, output_dir=tmp_path / "tts")
    preload_calls: list[object] = []
    start_authority_checks: list[object] = []
    wire_sends: list[object] = []
    monkeypatch.setattr(
        tts, "preload", lambda *args, **kwargs: preload_calls.append((args, kwargs))
    )
    monkeypatch.setattr(
        tts,
        "_try_commit_request_start",
        lambda *args, **kwargs: start_authority_checks.append((args, kwargs)),
    )
    monkeypatch.setattr(
        tts, "_send_active_request", lambda: wire_sends.append(object())
    )
    monkeypatch.setattr(app_main, "TtsService", lambda *, parent: tts)
    monkeypatch.setattr(
        app_main, "AudioPlayer",
        lambda *, parent: AudioPlayer(audio_output=QObject(), parent=parent),
    )
    chat = FakeChatService(replies=["text reply."])
    real_window = MainWindow
    monkeypatch.setattr(
        app_main,
        "MainWindow",
        lambda **kwargs: real_window(
            **kwargs, chat_service=chat, thread_pool=SyncThreadPool()
        ),
    )

    window, close, sessions, orchestrator = app_main._compose_application(
        qapp, make_profile(voice_enabled=True)
    )
    for _ in range(3):
        qapp.processEvents()

    assert window.activation_coordinator.current is None
    assert window.activation_coordinator.desired is None
    assert window.chat_activation is None
    assert not window.accepts_new_interactions
    assert not window.speech_available
    assert sessions.current_session is None
    assert orchestrator.operation is None
    assert tts.worker_generation == 0
    assert tts._current_worker is None
    assert tts.product_speech_realization is None
    assert preload_calls == []
    assert start_authority_checks == []
    assert wire_sends == []
    assert process.starts == 0

    menu = window.menuBar().actions()[0].menu()
    assert menu is not None
    menu.actions()[1].trigger()  # explicit TEXT_ONLY selection
    selected = window.activation_coordinator.current
    assert selected is not None and selected.plan.is_text_only
    assert window.chat_activation is selected
    assert window.accepts_new_interactions
    assert not window.speech_available
    assert sessions.current_session is None
    assert preload_calls == [] and process.starts == 0
    assert start_authority_checks == [] and wire_sends == []
    window.message_input.setText("hello")
    window.send_current_message()
    assert chat.requests == ["hello"]
    assert "text reply." in window.history_edit.toPlainText()

    close.request_close()
    for _ in range(20):
        qapp.processEvents()
        if close.state is AppCloseState.QUIT_REQUESTED:
            break
    assert close.state is AppCloseState.QUIT_REQUESTED
    assert process.starts == 0
    window.deleteLater()


def test_explicit_repeat_selection_gets_fresh_activation(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    tts = TtsService(output_dir=tmp_path / "tts")
    monkeypatch.setattr(app_main, "TtsService", lambda *, parent: tts)
    monkeypatch.setattr(
        app_main, "AudioPlayer",
        lambda *, parent: AudioPlayer(audio_output=QObject(), parent=parent),
    )
    window, close, sessions, _orchestrator = app_main._compose_application(
        qapp, make_profile(voice_enabled=True)
    )
    menu = window.menuBar().actions()[0].menu()
    assert menu is not None
    action = menu.actions()[1]
    action.trigger()
    first = window.activation_coordinator.current
    assert first is not None and first.plan.is_text_only
    action.trigger()
    second = window.activation_coordinator.current
    assert second is not None and second.plan.is_text_only
    assert second.activation_id != first.activation_id
    assert window.chat_activation is second
    assert sessions.current_session is None
    assert tts.worker_generation == 0
    close.request_close()
    window.deleteLater()


def test_application_can_close_without_any_character_selection(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    tts = TtsService(output_dir=tmp_path / "tts")
    monkeypatch.setattr(app_main, "TtsService", lambda *, parent: tts)
    monkeypatch.setattr(
        app_main, "AudioPlayer",
        lambda *, parent: AudioPlayer(audio_output=QObject(), parent=parent),
    )
    window, close, sessions, orchestrator = app_main._compose_application(
        qapp, make_profile(voice_enabled=True)
    )
    assert window.activation_coordinator.current is None
    assert sessions.current_session is None
    assert tts.worker_generation == 0
    close.request_close()
    for _ in range(20):
        qapp.processEvents()
        if close.state is AppCloseState.QUIT_REQUESTED:
            break
    assert close.state is AppCloseState.QUIT_REQUESTED
    assert orchestrator.shutdown_cleanup_complete
    assert sessions.current_session is None
    assert tts.worker_generation == 0
    assert not tts.is_running
    close.request_close()
    assert close.state is AppCloseState.QUIT_REQUESTED
    window.deleteLater()


def test_application_composes_close_coordinator_before_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = RecordingApplication()
    pipeline = object()
    queue = object()
    window = SimpleNamespace(
        speech_pipeline=pipeline,
        audio_playback_queue=queue,
    )
    tts_service = object()
    audio_player = object()
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    class RecordingCoordinator:
        def __init__(self, *args: object, **kwargs: object) -> None:
            calls.append((args, kwargs))
            self.about_to_quit_calls = 0

        def on_about_to_quit(self) -> None:
            self.about_to_quit_calls += 1

    monkeypatch.setattr(app_main, "AppCloseCoordinator", RecordingCoordinator)

    coordinator = app_main._configure_shutdown(  # type: ignore[arg-type]
        app,
        window,
        tts_service,
        audio_player,
    )

    assert app.quit_on_last_window_closed is False
    assert calls == [
        (
            (app, window),
            {
                "pipeline": pipeline,
                "playback_queue": queue,
                "audio_player": audio_player,
                "tts_service": tts_service,
                "parent": app,
            },
        )
    ]
    assert app.aboutToQuit.callbacks == [coordinator.on_about_to_quit]
