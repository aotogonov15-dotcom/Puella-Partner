"""Application entry point for Puella Partner."""

from __future__ import annotations

import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from app.main_window import MainWindow
from app.models.character_profile import CharacterProfile
from app.services.app_close_coordinator import AppCloseCoordinator
from app.services.audio_player import AudioPlayer
from app.services.character_activation_orchestrator import (
    CharacterActivationOrchestrator,
)
from app.services.character_profile_loader import (
    CharacterProfileError,
    load_character_profile,
)
from app.services.character_session_manager import CharacterSessionManager
from app.services.tts_service import TtsService


def _preload_tts_for_profile(
    character_profile: CharacterProfile,
    tts_service: TtsService,
) -> None:
    """Start global TTS runtime preparation when voice output is enabled."""

    voice = character_profile.voice
    if voice is None or not voice.enabled:
        return
    tts_service.preload()


def _configure_shutdown(
    app: QApplication,
    window: MainWindow,
    tts_service: TtsService,
    audio_player: AudioPlayer,
) -> AppCloseCoordinator:
    """Compose asynchronous shutdown while the Qt event loop is still alive."""

    app.setQuitOnLastWindowClosed(False)
    coordinator = AppCloseCoordinator(
        app,
        window,
        pipeline=window.speech_pipeline,
        playback_queue=window.audio_playback_queue,
        audio_player=audio_player,
        tts_service=tts_service,
        parent=app,
    )
    app.aboutToQuit.connect(coordinator.on_about_to_quit)
    return coordinator


def main() -> int:
    app = QApplication(sys.argv)
    try:
        character_profile = load_character_profile()
    except CharacterProfileError as exc:
        QMessageBox.critical(
            None,
            "起動エラー",
            f"キャラクター設定を読み込めませんでした。\n{exc}",
        )
        return 1

    tts_service = TtsService(parent=app)
    audio_player = AudioPlayer(parent=app)

    window = MainWindow(
        character_profile=character_profile,
        tts_service=tts_service,
        audio_player=audio_player,
    )
    close_coordinator = _configure_shutdown(
        app,
        window,
        tts_service,
        audio_player,
    )
    session_manager = CharacterSessionManager(tts_service, parent=app)
    activation_orchestrator = CharacterActivationOrchestrator(
        window.activation_coordinator,
        session_manager,
        chat_owner=window,
        speech_owner=window.speech_pipeline,
        playback_queue=window.audio_playback_queue,
        parent=app,
    )
    close_coordinator.bind_activation_orchestrator(
        activation_orchestrator, session_manager=session_manager
    )
    window.show()
    QTimer.singleShot(
        0,
        lambda: (
            _preload_tts_for_profile(character_profile, tts_service)
            if not close_coordinator.is_closing
            else None
        ),
    )
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
