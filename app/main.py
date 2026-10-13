"""Application entry point for Puella Partner."""

from __future__ import annotations

import sys
from dataclasses import replace

from PySide6.QtCore import QThread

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
    CharacterProfileLoader,
    DEFAULT_CHARACTER_PROFILE_PATH,
    load_character_profile,
)
from app.services.character_session_manager import (
    CharacterSessionInitializationError,
    CharacterSessionManager,
)
from app.services.tts_service import TtsService
from app.services.conversation_store import ConversationStore
from app.services.openai_chat_service import OpenAIChatService


def _configure_shutdown(
    app: QApplication,
    window: MainWindow,
    tts_service: TtsService,
    audio_player: AudioPlayer,
    *,
    composition=None,
) -> AppCloseCoordinator:
    """Compose asynchronous shutdown while the Qt event loop is still alive."""

    app.setQuitOnLastWindowClosed(False)
    shutdown_options = {}
    product = getattr(window, "persistence_product", None)
    if product is not None:
        shutdown_options["persistence"] = product.shutdown
    if composition is not None:
        shutdown_options["finalize_qt"] = composition.finalize_qt
    coordinator = AppCloseCoordinator(
        app,
        window,
        pipeline=window.speech_pipeline,
        playback_queue=window.audio_playback_queue,
        audio_player=audio_player,
        tts_service=tts_service,
        **shutdown_options,
        parent=app,
    )
    app.aboutToQuit.connect(coordinator.on_about_to_quit)
    return coordinator


def compose_application(
    app: QApplication,
    character_profile: CharacterProfile,
    *,
    persistence_store: ConversationStore | None = None,
    chat_service: OpenAIChatService | None = None,
    tts_service: TtsService | None = None,
    audio_player: AudioPlayer | None = None,
    character_catalogue=None,
) -> tuple[
    MainWindow,
    AppCloseCoordinator,
    CharacterSessionManager,
    CharacterActivationOrchestrator,
]:
    """Build the UNBOUND product graph without starting character work."""
    if QThread.currentThread() != app.thread():
        raise ValueError("application composition requires the Qt GUI owner thread")
    catalogue = character_catalogue if character_catalogue is not None else _character_catalogue(character_profile)
    if persistence_store is not None:
        persistence_store.require_qt_owner_thread()
    tts_service = tts_service if tts_service is not None else TtsService(parent=app)
    audio_player = audio_player if audio_player is not None else AudioPlayer(parent=app)
    if tts_service.thread() != app.thread() or audio_player.thread() != app.thread():
        raise ValueError("runtime owners must belong to the Qt GUI thread")

    window_options = {}
    if chat_service is not None:
        window_options["chat_service"] = chat_service
    window = MainWindow(
        character_profile=character_profile,
        tts_service=tts_service,
        audio_player=audio_player,
        **window_options,
        conversation_store=persistence_store,
        persistence_sending=persistence_store is not None,
    )
    composition = None
    if persistence_store is not None:
        from app.product_composition import ProductComposition
        composition = ProductComposition(app, window, tts_service, audio_player)
        window.product_composition = composition
    close_coordinator = _configure_shutdown(
        app,
        window,
        tts_service,
        audio_player,
        composition=composition,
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
        catalogue=catalogue,
    )
    if composition is not None:
        composition.bind(close_coordinator, session_manager, activation_orchestrator)
    return window, close_coordinator, session_manager, activation_orchestrator


# Preserve the existing startup/testing entry point; explicit integrations use
# the public factory and deliberately supply their storage lifetime owner.
_compose_application = compose_application


def compose_persistent_application(app, character_profile, *, persistence_store=None,
                                   settings_path=None, **owners):
    """Explicit persistent startup; the default composition remains legacy."""
    store = persistence_store if persistence_store is not None else ConversationStore()
    from app.services.conversation_store import StoragePhase
    if store.phase is not StoragePhase.NOT_STARTED:
        raise ValueError("persistent startup requires an unstarted dedicated store")
    if QThread.currentThread() != app.thread():
        raise ValueError("persistent startup requires the Qt GUI owner thread")
    for owner in (owners.get("tts_service"), owners.get("audio_player")):
        if owner is not None and owner.thread() != app.thread():
            raise ValueError("runtime owners must belong to the Qt GUI thread")
    catalogue = _character_catalogue(character_profile)
    # start() allocates the native owner on GUI, and returns without waiting for
    # filesystem/SQLite work. Existing composition requires this exact owner.
    starting = store.start(recovery=True)
    graph = compose_application(app, character_profile, persistence_store=store,
                                character_catalogue=catalogue, **owners)
    window, close, sessions, orchestrator = graph
    from app.services.persistent_startup import PersistentStartup
    startup = PersistentStartup(window, close, sessions, orchestrator,
                                window.character_profiles, settings_path=settings_path,
                                starting=starting)
    # Show the native window before initiating asynchronous Storage/Settings work.
    from PySide6.QtCore import QTimer
    QTimer.singleShot(0, startup, startup.start)
    return graph


def _character_catalogue(startup_profile):
    """Canonical exact namespace check, including schema-invalid profiles."""
    profiles = [startup_profile]
    counts = {startup_profile.character_id: 1}
    errors = []
    for path in sorted(DEFAULT_CHARACTER_PROFILE_PATH.parent.glob("*.json")):
        if path == DEFAULT_CHARACTER_PROFILE_PATH:
            continue
        try:
            raw = CharacterProfileLoader._read_json(path)
        except CharacterProfileError:
            errors.append("読み込めないキャラクター設定があります。")
            continue
        identity = raw.get("character_id")
        if type(identity) is str and identity:
            counts[identity] = counts.get(identity, 0) + 1
        try:
            profiles.append(CharacterProfileLoader.from_data(raw, path))
        except CharacterProfileError:
            errors.append("無効なキャラクター設定があります。")
    ambiguous = {identity for identity, count in counts.items() if count > 1}
    if ambiguous:
        errors.append("重複したCharacterIdの全設定を無効にしました。修正後に再起動してください。")
    return tuple(profile for profile in profiles if profile.character_id not in ambiguous), tuple(errors)


def _install_character_selection(
    window: MainWindow,
    startup_profile: CharacterProfile,
    session_manager: CharacterSessionManager,
    orchestrator: CharacterActivationOrchestrator,
    close_coordinator: AppCloseCoordinator,
    *, catalogue=None,
) -> None:
    """Offer explicit selections; the menu itself owns no activation state."""
    menu = QMenu("キャラクター", window)
    window.menuBar().addMenu(menu)
    profiles, errors = catalogue if catalogue is not None else _character_catalogue(startup_profile)
    window.character_profiles = tuple(profiles)
    window.character_profile_errors = errors
    for error in errors:
        menu.addAction(error).setEnabled(False)

    def select(profile: CharacterProfile, *, text_only: bool) -> None:
        if close_coordinator.is_closing:
            return
        startup = getattr(window, "persistent_startup", None)
        if startup is not None:
            startup.select_character(profile, text_only=text_only)
            return
        ux = window.persistence_product.ux if window.persistence_product is not None else None
        checkpoint = ux.navigation_checkpoint() if ux is not None else None
        if ux is not None and checkpoint is None:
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
        if ux is not None and not ux.navigation_current(checkpoint):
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
    persistent = "--persistent" in sys.argv
    app = QApplication([value for value in sys.argv if value != "--persistent"])
    try:
        character_profile = load_character_profile()
    except CharacterProfileError as exc:
        QMessageBox.critical(
            None,
            "起動エラー",
            f"キャラクター設定を読み込めませんでした。\n{exc}",
        )
        return 1

    factory = compose_persistent_application if persistent else _compose_application
    window, _close, _sessions, _orchestrator = factory(
        app, character_profile
    )
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
