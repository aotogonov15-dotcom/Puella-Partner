"""タイトル入口、共通設定、既存READY/終了barrierのQt Fake検証。"""

from dataclasses import replace
import json
from threading import Event
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QSettings, Qt
from PySide6.QtTest import QTest

from app.main import compose_startup_application
from app.services.audio_player import AudioPlayer
from app.services.tts_service import TtsService
from app.services.user_settings import (ConversationRef, SettingsWorker, StartupDestination,
                                       UserSettings, decode, encode)
from app.models.conversation import ConversationId
from app.models.conversation_create import CreateConversationCommand
from test_main import make_profile
from test_main_window import FakeChatService
from test_persistent_startup import startup_product, wait_for, create_main, rows


def test_old_settings_default_title_and_strict_boolean():
    old = json.loads(encode(UserSettings()))
    del old["show_title"]
    assert decode(json.dumps(old)) == UserSettings()
    for invalid in (None, 1, "false", []):
        with pytest.raises(ValueError):
            decode(json.dumps(dict(old, show_title=invalid)))


@pytest.mark.parametrize("operation", ["mouse", "enter", "space", "touch"])
def test_title_waits_for_explicit_input_and_routes_only_once(startup_product, operation, monkeypatch):
    env = startup_product(dismiss_title=False)
    s = env.s
    assert s.settings == UserSettings() and s.page == "title"
    assert not env.window.menuBar().isEnabled()
    QTest.qWait(120)
    assert s.page == "title" and s._navigation is None and not env.provider.calls
    assert not env.window.send_button.isEnabled() and not s.sending_ready
    s.select_character(s.profiles["test"])
    assert s._navigation is None
    routes = []
    route = s._route_startup
    def observed():
        routes.append(True)
        s.continue_title()  # synchronous duplicate delivery
        route()
    monkeypatch.setattr(s, "_route_startup", observed)
    button = s.title_screen.enter
    if operation == "mouse":
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    elif operation == "touch":
        device = QTest.createTouchDevice()
        point = button.rect().center()
        QTest.touchEvent(button, device).press(0, point, button).commit()
        QTest.touchEvent(button, device).release(0, point, button).commit()
    else:
        QTest.keyClick(button, Qt.Key.Key_Return if operation == "enter" else Qt.Key.Key_Space)
    wait_for(lambda: s.page == "home")
    s.continue_title()
    button.click()
    assert len(routes) == 1 and not env.provider.calls
    assert rows(env, "SELECT count(*) FROM conversations") == [(0,)]


@pytest.mark.parametrize("destination", list(StartupDestination))
def test_settings_home_ui_title_off_restart_and_main_sub_identity(startup_product, destination):
    env = startup_product()
    main = create_main(env)
    sub = ConversationId("e" * 32)
    env.store.create_conversation(CreateConversationCommand(env.store.store_id, sub, "test", 1)).future.result(5)
    env.s.open_saved(ConversationRef(env.store.store_id, "test", sub))
    wait_for(lambda: env.s.sending_ready)
    selection = env.p.binding.selection
    env.s.show_settings()
    wait_for(lambda: env.s.settings_dialog.isVisible())
    dialog = env.s.settings_dialog
    dialog.show_title.setChecked(False)
    dialog.destination.setCurrentIndex(dialog.destination.findData(destination))
    dialog.save.click()
    wait_for(lambda: not env.s._jobs and not env.s.settings.show_title)
    assert env.p.binding.selection is selection and env.s.sending_ready
    dialog.hide()
    env.s.home()
    assert any(button.text() == "アプリ設定" for button in env.s.panel.buttons)
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    resumed = startup_product(directory=env.directory, dismiss_title=False)
    assert resumed.s.page != "title" and not resumed.s.settings.show_title
    if destination in (StartupDestination.LAST_CONVERSATION, StartupDestination.LAST_CHARACTER_MAIN):
        wait_for(lambda: resumed.s.sending_ready)
        assert resumed.p.binding.selection.conversation.conversation_id == (
            main if destination is StartupDestination.LAST_CHARACTER_MAIN else sub)
    else:
        assert resumed.s.page == ("home" if destination is StartupDestination.HOME else "characters")
    assert not resumed.provider.calls


def test_title_close_and_stale_continue_never_routes(startup_product):
    env = startup_product(dismiss_title=False)
    env.close.request_close()
    env.s.title_screen.proceed()
    env.s.continue_title()
    wait_for(lambda: bool(env.quit_calls))
    assert env.s._navigation is None and not env.provider.calls and env.s.settled


def test_title_synchronous_close_from_view_change(startup_product):
    env = startup_product(dismiss_title=False)
    env.s.stack.currentChanged.connect(lambda _index: env.close.request_close())
    env.s.title_screen.enter.click()
    wait_for(lambda: bool(env.quit_calls))
    assert not env.provider.calls and env.s.settled


def test_preference_save_failure_keeps_current_conversation(startup_product, monkeypatch):
    env = startup_product()
    create_main(env)
    selection = env.p.binding.selection
    original = env.s.settings_worker.submit
    def failed(operation, *args):
        if operation == "preferences":
            raise RuntimeError("synthetic submission failure")
        return original(operation, *args)
    monkeypatch.setattr(env.s.settings_worker, "submit", failed)
    env.s.set_preferences(False, StartupDestination.LAST_CONVERSATION)
    assert env.p.binding.selection is selection and env.s.sending_ready
    assert env.s.settings.show_title and env.s.page == "chat"


def test_uncertain_preference_publication_requires_readback_without_navigation(startup_product, monkeypatch):
    env = startup_product()
    create_main(env)
    selection = env.p.binding.selection
    original = env.s.settings_worker._update
    def lost(operation, args, authority):
        result = original(operation, args, authority)
        if operation == "preferences":
            raise RuntimeError("synthetic post-publication return loss")
        return result
    monkeypatch.setattr(env.s.settings_worker, "_update", lost)
    env.s.set_preferences(False, StartupDestination.LAST_CONVERSATION)
    wait_for(lambda: not env.s._jobs)
    assert env.s.settings.show_title and env.s.sending_ready
    assert env.p.binding.selection is selection
    env.s.show_settings()
    wait_for(lambda: env.s.settings_dialog.isVisible())
    assert not env.s.settings.show_title and not env.s.settings_dialog.show_title.isChecked()
    assert env.p.binding.selection is selection and env.s.sending_ready


def test_cancelled_chat_view_does_not_remember_unfinished_destination(startup_product):
    env = startup_product()
    main = create_main(env)
    sub = ConversationId("d" * 32)
    env.store.create_conversation(CreateConversationCommand(env.store.store_id, sub, "test", 1)).future.result(5)
    env.s.home()
    cancelled = []
    def cancel_view(_index):
        nav = env.s._navigation
        if (not cancelled and env.s.stack.currentWidget() is env.s.chat_page
                and nav is not None and nav.ref.conversation_id == sub):
            cancelled.append(True)
            env.s.home()
    env.s.stack.currentChanged.connect(cancel_view)
    env.s.open_saved(ConversationRef(env.store.store_id, "test", sub))
    wait_for(lambda: cancelled and env.s.page == "home" and not env.s._jobs)
    assert env.s.settings.last_conversation.conversation_id == main
    native = QSettings(str(env.directory / "settings.ini"), QSettings.Format.IniFormat)
    assert decode(native.value(SettingsWorker.KEY)).last_conversation.conversation_id == main


@pytest.fixture
def legacy_entry(qapp, tmp_path, monkeypatch):
    made = []
    def make(settings=None, *, raw=None, close_early=False):
        path = tmp_path / "settings.ini"
        if settings is not None or raw is not None:
            native = QSettings(str(path), QSettings.Format.IniFormat)
            native.setValue(SettingsWorker.KEY, raw if raw is not None else encode(settings))
            native.sync()
        provider = FakeChatService()
        provider.calls = provider.requests
        tts = TtsService(output_dir=tmp_path / "wav", parent=qapp)
        player = AudioPlayer(audio_output=QObject(), parent=qapp)
        graph = compose_startup_application(qapp, make_profile(voice_enabled=False),
            settings_path=path, chat_service=provider, tts_service=tts, audio_player=player,
            character_catalogue=((make_profile(voice_enabled=False),), ()))
        window, close, sessions, orchestrator = graph
        quit_calls = []
        monkeypatch.setattr(qapp, "quit", lambda: quit_calls.append(True))
        env = SimpleNamespace(window=window, close=close, sessions=sessions, orchestrator=orchestrator,
            s=window.application_startup, provider=provider, quit_calls=quit_calls, path=path,
            tts=tts, player=player)
        made.append(env)
        window.show()
        if close_early:
            close.request_close()
            wait_for(lambda: env.s.settled and bool(quit_calls))
        else:
            wait_for(lambda: env.s.settings is not None or env.s.page == "error")
        return env
    yield make
    for env in reversed(made):
        env.window.message_input.clear()
        qapp.quit = lambda: env.quit_calls.append(True)
        env.close.request_close()
        wait_for(lambda: env.s.settled and bool(env.quit_calls))
        for native in (env.window, env.sessions, env.orchestrator, env.close, env.tts, env.player):
            native.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("destination", list(StartupDestination))
def test_legacy_destinations_do_not_enable_db_and_keep_text_chat(legacy_entry, destination):
    env = legacy_entry(replace(UserSettings(), destination=destination, show_title=False))
    assert env.window.persistence_product is None and env.window.conversation_binding is None
    assert env.s.page == ("characters" if destination is StartupDestination.CHARACTER_SELECTION else "home")
    if destination in (StartupDestination.LAST_CHARACTER_MAIN, StartupDestination.LAST_CONVERSATION):
        assert "--persistent" in env.s.panel.detail.text()
    env.s.select_character(env.window.character_profiles[0])
    wait_for(lambda: env.window.accepts_new_interactions)
    env.window.message_input.setText("synthetic retained draft")
    env.s.home()
    assert env.s.page == "chat" and env.window.message_input.text() == "synthetic retained draft"
    env.window.message_input.setText("synthetic legacy text")
    env.window.send_current_message()
    wait_for(lambda: len(env.provider.calls) == 1 and env.window.chat_quiescent)
    env.s.home()
    assert env.s.page == "home" and not env.window.accepts_new_interactions


def test_legacy_title_settings_persist_and_worker_return_is_close_barrier(legacy_entry, monkeypatch):
    env = legacy_entry()
    assert env.s.page == "title" and not env.window.accepts_new_interactions
    QTest.keyClick(env.s.title_screen.enter, Qt.Key.Key_Space)
    assert env.s.page == "home"
    env.s.show_settings()
    wait_for(lambda: env.s.settings_dialog.isVisible())
    env.s.set_preferences(False, StartupDestination.CHARACTER_SELECTION)
    wait_for(lambda: not env.s._jobs)
    assert not decode(QSettings(str(env.path), QSettings.Format.IniFormat).value(SettingsWorker.KEY)).show_title
    entered, release = Event(), Event()
    before_result, publish = Event(), Event()
    original = env.s.settings_worker._update
    def gated(*args):
        result = original(*args)
        before_result.set()
        assert publish.wait(5)
        return result
    monkeypatch.setattr(env.s.settings_worker, "_update", gated)
    future = env.s.settings_worker.submit("load")
    wait_for(before_result.is_set)
    future.add_done_callback(lambda _f: (entered.set(), release.wait(5)))
    publish.set()
    wait_for(entered.is_set)
    try:
        env.close.request_close()
        env.s.continue_title()
        QTest.qWait(100)
        assert not env.s.settled and not env.quit_calls
    finally:
        release.set()
    wait_for(lambda: env.s.settled and bool(env.quit_calls))


def test_preferences_capability_cannot_write_conversation_identity(tmp_path):
    worker = SettingsWorker(ini_path=tmp_path / "settings.ini", preferences_only=True)
    try:
        worker.submit("preferences", False, StartupDestination.LAST_CONVERSATION).result(5)
        ref = ConversationRef("a" * 32, "test", ConversationId("b" * 32))
        for operation, argument in (("remember", ref), ("reserve_main", ref),
                                    ("destination", StartupDestination.HOME)):
            with pytest.raises(RuntimeError):
                worker.submit(operation, argument)
        settings = worker.submit("load").result(5)
        assert settings.last_conversation is None and not settings.mains
    finally:
        worker.close()
        worker._thread.join(5)


def test_legacy_invalid_settings_are_preserved_and_fail_closed(legacy_entry):
    env = legacy_entry(raw='{"format":"unknown"}')
    assert env.s.page == "error" and env.s.settings is None
    env.s.select_character(env.window.character_profiles[0])
    env.s.continue_title()
    assert not env.window.accepts_new_interactions and not env.provider.calls
    assert QSettings(str(env.path), QSettings.Format.IniFormat).value(SettingsWorker.KEY) == '{"format":"unknown"}'


def test_legacy_close_before_queued_start_does_not_launch_worker(legacy_entry):
    env = legacy_entry(close_early=True)
    assert not env.s.settings_worker._start_attempted and env.s.settings is None
    env.s.start()
    env.s.continue_title()
    assert env.s.settled and not env.provider.calls


def test_legacy_progress_notification_reentry_does_not_repeat_route(legacy_entry):
    env = legacy_entry()
    observed = []
    def reenter():
        observed.append(True)
        if len(observed) < 10:
            env.s.advance()
    env.window.chat_quiescence_changed.connect(reenter)
    env.s.title_screen.enter.click()
    # Inner home and outer title entry may both notify; a nested progress
    # callback must not recursively emit through this test's safety cap.
    assert env.s.page == "home" and 1 <= len(observed) < 10
    env.window.chat_quiescence_changed.disconnect(reenter)
