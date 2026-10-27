"""Application entry point for Puella Partner."""

from __future__ import annotations

import sys
import argparse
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
    if composition is None:
        coordinator = AppCloseCoordinator(
            app, window, pipeline=window.speech_pipeline,
            playback_queue=window.audio_playback_queue, audio_player=audio_player,
            tts_service=tts_service, **shutdown_options, parent=app)
    else:
        coordinator = composition.construct(AppCloseCoordinator,
            app, window, pipeline=window.speech_pipeline,
            playback_queue=window.audio_playback_queue, audio_player=audio_player,
            tts_service=tts_service, **shutdown_options, parent=app, role="close")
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
    character_repository=None,
    voice_profile_loader=None,
    legacy_project_root=None,
    tts_options=None,
    audio_options=None,
    portrait_path=None,
    _composition=None,
) -> tuple[
    MainWindow,
    AppCloseCoordinator,
    CharacterSessionManager,
    CharacterActivationOrchestrator,
]:
    """Build UNBOUND; retain construction custody until the factory handoff."""
    if QThread.currentThread() != app.thread():
        raise ValueError("application composition requires the Qt GUI owner thread")
    validate_provider = getattr(chat_service, "validate_product_configuration", None)
    if validate_provider is not None:
        validate_provider()
    for owner in (tts_service, audio_player):
        if owner is not None and owner.thread() != app.thread():
            raise ValueError("runtime owners must belong to the Qt GUI thread")
    if persistence_store is None and callable(getattr(chat_service, "bind_product_execution", None)):
        raise ValueError("this provider requires explicit persistent composition")
    if persistence_store is not None:
        persistence_store.require_qt_owner_thread()
        from app.services.conversation_store import StoragePhase
        if _composition is None and persistence_store.phase is StoragePhase.NOT_STARTED:
            raise ValueError("public composition requires a caller-started Store")
    composition = _composition
    if persistence_store is not None and composition is None:
        from app.product_composition import ProductComposition
        composition = ProductComposition(app, store=persistence_store)
    try:
        graph = _build_application(app, character_profile, persistence_store=persistence_store,
            chat_service=chat_service, tts_service=tts_service, audio_player=audio_player,
            character_catalogue=character_catalogue, voice_profile_loader=voice_profile_loader,
            character_repository=character_repository,
            legacy_project_root=legacy_project_root, tts_options=tts_options,
            audio_options=audio_options, portrait_path=portrait_path, composition=composition)
        if composition is not None and _composition is None:
            composition.finish_factory()
        return graph
    except BaseException:
        if composition is not None and _composition is None:
            composition.abort_factory()
        raise


def _build_application(app, character_profile, *, persistence_store, chat_service,
                       tts_service, audio_player, character_catalogue, voice_profile_loader,
                       character_repository, legacy_project_root, tts_options, audio_options, portrait_path, composition):
    construct = composition.construct if composition is not None else lambda factory, *a, role=None, **kw: factory(*a, **kw)
    if composition is not None:
        if tts_service is not None:
            composition.retain_runtime("tts", tts_service)
        if audio_player is not None:
            composition.retain_runtime("player", audio_player)
    catalogue = ((character_repository.profiles, character_repository.diagnostics)
                 if character_repository is not None else character_catalogue
                 if character_catalogue is not None else _character_catalogue(character_profile))
    tts_service = tts_service if tts_service is not None else construct(TtsService, **(tts_options or {}), parent=app, role="tts")
    audio_player = audio_player if audio_player is not None else construct(AudioPlayer, **(audio_options or {}), parent=app, role="player")
    if tts_service.thread() != app.thread() or audio_player.thread() != app.thread():
        raise ValueError("runtime owners must belong to the Qt GUI thread")

    window_options = {}
    if portrait_path is not None:
        window_options["portrait_path"] = portrait_path
    if chat_service is not None:
        window_options["chat_service"] = chat_service
    if composition is not None:
        window_options["construction_owner"] = composition
    window = construct(MainWindow,
        character_profile=character_profile,
        tts_service=tts_service,
        audio_player=audio_player,
        **window_options,
        conversation_store=persistence_store,
        persistence_sending=persistence_store is not None,
        role="window",
    )
    close_coordinator = _configure_shutdown(
        app,
        window,
        tts_service,
        audio_player,
        composition=composition,
    )
    session_options = {}
    if voice_profile_loader is not None:
        session_options["voice_profile_loader"] = voice_profile_loader
    if legacy_project_root is not None:
        session_options["legacy_project_root"] = legacy_project_root
    session_manager = construct(CharacterSessionManager, tts_service,
        **session_options, parent=app, role="sessions")
    session_manager.session_event.connect(lambda _event:window.show_tts_startup_status(session_manager.startup_status()))
    activation_orchestrator = construct(CharacterActivationOrchestrator,
        window.activation_coordinator,
        session_manager,
        chat_owner=window,
        speech_owner=window.speech_pipeline,
        playback_queue=window.audio_playback_queue,
        parent=app,
        role="orchestrator",
    )
    close_coordinator.bind_activation_orchestrator(
        activation_orchestrator, session_manager=session_manager
    )
    _install_character_selection(
        window, character_profile, session_manager, activation_orchestrator,
        close_coordinator,
        catalogue=catalogue,
    )
    if character_repository is not None:
        from app.services.character_editing import CharacterEditing
        window.character_editing = CharacterEditing(window, close_coordinator, character_repository)
    if composition is not None:
        composition.bind(close_coordinator, session_manager, activation_orchestrator)
    # Bind only after the existing graph owns every close duty, before startup
    # or input admission can run. A hook failure uses the same factory custody.
    bind_provider = getattr(window._chat_service, "bind_product_execution", None)
    if bind_provider is not None:
        if window.persistence_product is None:
            raise ValueError("this provider requires explicit persistent composition")
        bind_provider(window.persistence_product.adapter)
    if type(window._chat_service) is OpenAIChatService and window._chat_service._client is None:
        from app.services.openai_chat_service import REAL_API_NOT_AUTHORIZED
        window.statusBar().showMessage(REAL_API_NOT_AUTHORIZED)
    return window, close_coordinator, session_manager, activation_orchestrator


# Preserve the existing startup/testing entry point; explicit integrations use
# the public factory and deliberately supply their storage lifetime owner.
_compose_application = compose_application


def compose_startup_application(app, character_profile, *, settings_path=None, **owners):
    """通常起動のタイトル・設定。会話DBは作らずlegacy送信を維持する。"""
    graph = compose_application(app, character_profile, **owners)
    window, close, sessions, orchestrator = graph
    from app.services.application_startup import ApplicationStartup
    from PySide6.QtCore import QTimer
    startup = ApplicationStartup(window, close, sessions, orchestrator, settings_path=settings_path)
    QTimer.singleShot(0, startup, startup.start)
    return graph


def compose_persistent_application(app, character_profile, *, persistence_store=None,
                                   settings_path=None, character_catalogue=None,
                                   composition_observer=None, **owners):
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
    if store._thread is not None:
        store.require_qt_owner_thread()
    repository = owners.get("character_repository")
    catalogue = ((repository.profiles, repository.diagnostics) if repository is not None
                 else character_catalogue if character_catalogue is not None else _character_catalogue(character_profile))
    from app.product_composition import ProductComposition
    composition = ProductComposition(app, store=store, startup_required=True)
    try:
        if composition_observer is not None:
            composition_observer(composition)
        for role, key in (("tts", "tts_service"), ("player", "audio_player")):
            if owners.get(key) is not None:
                composition.retain_runtime(role, owners[key])
        # No filesystem/SQLite worker starts until the full GUI/close graph owns
        # it. The prepared wrapper grants no READY or write/provider admission.
        store.prepare_qt_resources()
        graph = compose_application(app, character_profile, persistence_store=store,
            character_catalogue=catalogue, _composition=composition, **owners)
        window, close, sessions, orchestrator = graph
        from app.services.persistent_startup import PersistentStartup
        startup = composition.construct(PersistentStartup, window, close, sessions, orchestrator,
            window.character_profiles, settings_path=settings_path, starting=store._start_future, role="startup")
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, startup, startup.start)
        store.start(recovery=True)
        composition.finish_factory()
        return graph
    except BaseException:
        composition.abort_factory()
        raise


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
    # Keep the Python wrapper for the window lifetime as well as Qt parentage.
    # A temporary QAction.menu() wrapper can otherwise collect this menu after
    # the first selection, removing the user's next Character switch entry.
    window.character_menu = menu
    window.menuBar().addMenu(menu)
    profiles, errors = catalogue if catalogue is not None else _character_catalogue(startup_profile)
    window.character_profiles = tuple(profiles)
    window.character_profile_errors = errors
    for error in errors:
        menu.addAction(error).setEnabled(False)

    def select(profile: CharacterProfile, *, text_only: bool) -> None:
        if (close_coordinator.is_closing or getattr(getattr(window, "product_composition", None), "building", False)
                or not any(profile is p for p in window.character_profiles)
                or getattr(getattr(window, "character_editing", None), "active", False)):
            return
        startup = getattr(window, "persistent_startup", None)
        if startup is not None:
            startup.select_character(profile, text_only=text_only)
            return
        entry = getattr(window, "application_startup", None)
        if entry is not None:
            entry.select_character(profile, text_only=text_only)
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

    def render():
        menu.clear()
        for error in window.character_profile_errors:
            menu.addAction(error).setEnabled(False)
        for profile in window.character_profiles:
            if profile.voice_profile_id is not None or (
                profile.voice is not None and profile.voice.enabled
            ):
                voice_action = menu.addAction(f"{profile.display_name} — 音声")
                voice_action.triggered.connect(
                    lambda _checked=False, selected=profile: select(selected, text_only=False))
            text_action = menu.addAction(f"{profile.display_name} — テキストのみ")
            text_action.triggered.connect(
                lambda _checked=False, selected=profile: select(selected, text_only=True))
    window.refresh_character_menu = render
    render()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--persistent", action="store_true")
    parser.add_argument("--chat-provider", choices=("openai", "fake"), default="openai",
                        help="fake is offline; openai remains unauthorized")
    options, qt_arguments = parser.parse_known_args(sys.argv[1:])
    app = QApplication([sys.argv[0], *qt_arguments])
    try:
        character_profile = load_character_profile()
        from app.services.character_profiles import CharacterProfiles, user_character_root
        bundled, errors = _character_catalogue(character_profile)
        repository = CharacterProfiles(user_character_root(), bundled, errors,
                                       bundled_directory=DEFAULT_CHARACTER_PROFILE_PATH.parent)
    except (CharacterProfileError, ValueError, OSError) as exc:
        QMessageBox.critical(
            None,
            "起動エラー",
            f"キャラクター設定を読み込めませんでした。\n{exc}",
        )
        return 1

    factory = compose_persistent_application if options.persistent else compose_startup_application
    service = OpenAIChatService.offline_fake() if options.chat_provider == "fake" else OpenAIChatService()
    window, _close, _sessions, _orchestrator = factory(
        app, character_profile, character_repository=repository, chat_service=service
    )
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
