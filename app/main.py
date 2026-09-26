"""Application entry point for Puella Partner."""

from __future__ import annotations

import sys
from dataclasses import replace

from PySide6.QtWidgets import QApplication, QMenu, QMessageBox

from app.main_window import MainWindow
from app.models.character_profile import CharacterProfile
from app.services.app_close_coordinator import AppCloseCoordinator
from app.services.audio_player import AudioPlayer
from app.services.character_activation_orchestrator import (
    CharacterActivationOrchestrator,
)
from app.services.character_profile_loader import (
    CharacterProfileError,
    DEFAULT_CHARACTER_PROFILE_PATH,
    load_character_profile,
)
from app.services.character_session_manager import (
    CharacterSessionInitializationError,
    CharacterSessionManager,
)
from app.services.tts_service import TtsService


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


def _compose_application(
    app: QApplication,
    character_profile: CharacterProfile,
) -> tuple[
    MainWindow,
    AppCloseCoordinator,
    CharacterSessionManager,
    CharacterActivationOrchestrator,
]:
    """Build the UNBOUND product graph without starting character work."""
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
    _install_character_selection(
        window, character_profile, session_manager, activation_orchestrator,
        close_coordinator,
    )
    return window, close_coordinator, session_manager, activation_orchestrator


def _install_character_selection(
    window: MainWindow,
    startup_profile: CharacterProfile,
    session_manager: CharacterSessionManager,
    orchestrator: CharacterActivationOrchestrator,
    close_coordinator: AppCloseCoordinator,
) -> None:
    """Offer explicit selections; the menu itself owns no activation state."""
    menu = QMenu("キャラクター", window)
    window.menuBar().addMenu(menu)
    profiles = [startup_profile]
    for path in sorted(DEFAULT_CHARACTER_PROFILE_PATH.parent.glob("*.json")):
        if path == DEFAULT_CHARACTER_PROFILE_PATH:
            continue
        try:
            profiles.append(load_character_profile(path))
        except CharacterProfileError:
            continue

    def select(profile: CharacterProfile, *, text_only: bool) -> None:
        if close_coordinator.is_closing:
            return
        selected = (
            replace(profile, voice=None, voice_profile_id=None, character_lora=None)
            if text_only
            else profile
        )
        try:
            plan = session_manager.resolve_activation(selected)
        except CharacterSessionInitializationError as exc:
            window.statusBar().showMessage(str(exc))
            return
        # A deliberate repeat selection is a new activation, including a
        # voice/text choice for the same character ID.
        orchestrator.reactivate(plan)

    for profile in profiles:
        if profile.voice_profile_id is not None or (
            profile.voice is not None and profile.voice.enabled
        ):
            voice_action = menu.addAction(f"{profile.display_name} — 音声")
            voice_action.triggered.connect(
                lambda _checked=False, selected=profile: select(selected, text_only=False)
            )
        text_action = menu.addAction(f"{profile.display_name} — テキストのみ")
        text_action.triggered.connect(
            lambda _checked=False, selected=profile: select(selected, text_only=True)
        )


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

    window, _close, _sessions, _orchestrator = _compose_application(
        app, character_profile
    )
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
