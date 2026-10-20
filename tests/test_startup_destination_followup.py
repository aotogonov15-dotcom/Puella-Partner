"""通常Startupの送信/停止分離と、描画中の同期再入の恒久回帰。"""

from contextlib import contextmanager
from dataclasses import replace
from threading import Event

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject
from shiboken6 import isValid

from app.services.user_settings import UserSettings
from test_chat_stop_reentrancy import OnStopDisable
from test_persistent_startup import wait_for
from test_startup_destination_corrections import ready_a
from test_startup_destination_title import legacy_entry


@contextmanager
def active_request(env, monkeypatch):
    entered, release = Event(), Event()

    def reply(user_text, instructions=None):
        env.provider.requests.append(user_text)
        entered.set()
        assert release.wait(10), "synthetic provider gate timed out"
        return "synthetic response"

    monkeypatch.setattr(env.provider, "generate_reply", reply)
    env.window.message_input.setText("synthetic active request")
    env.window.send_current_message()
    wait_for(entered.is_set)
    try:
        yield env.window._current_chat_record()
    finally:
        release.set()
        wait_for(lambda: env.window.chat_quiescent)


@pytest.mark.parametrize("failure", ["injected", "missing_voice_profile"])
@pytest.mark.parametrize("via", ["button", "api"])
def test_failed_switch_stops_exact_a_without_opening_input(legacy_entry, monkeypatch, tmp_path, failure, via):
    env, first, second = ready_a(legacy_entry)
    with active_request(env, monkeypatch) as old:
        env.window.message_input.setText("synthetic retained draft")
        if failure == "injected":
            def fail(_profile):
                raise ValueError("synthetic resolution failure")
            monkeypatch.setattr(env.sessions, "resolve_activation", fail)
        else:
            from app.services.voice_profile_loader import VoiceProfileLoader
            second = replace(second, voice_profile_id="missing-followup-profile")
            env.window.character_profiles = (first, second)
            monkeypatch.setattr(env.sessions, "_voice_profiles", VoiceProfileLoader(
                profile_root=tmp_path / "empty-profiles", asset_root=tmp_path / "empty-assets"))
        env.s.select_character(second, text_only=failure == "injected")
        assert not env.window.accepts_new_interactions and not env.s.sending_ready
        assert env.window._capture_chat_stop_target() is old.ownership
        assert env.window.chat_panel.stop_button.isEnabled()
        assert env.window._chat_request_registry.is_authoritative(old.ownership)
        env.window.send_current_message()
        env.s.home()  # Active request/draft must remain visible and owned.
        assert env.s.page == "chat"
        assert env.provider.requests == ["synthetic active request"]
        assert env.window.message_input.text() == "synthetic retained draft"
        if via == "button":
            env.window.chat_panel.stop_button.click()
        else:
            assert env.window.request_chat_stop()
        assert old.worker.is_stop_requested() and old.cancel_reason == "user_cancelled"
        assert not env.window.accepts_new_interactions
        assert not env.window.send_button.isEnabled()
        assert env.window.message_input.text() == "synthetic retained draft"


def test_stop_is_admitted_inside_resolution_while_new_input_is_fenced(legacy_entry, monkeypatch):
    env, _, second = ready_a(legacy_entry)
    with active_request(env, monkeypatch) as old:
        def resolve(_profile):
            assert not env.window.accepts_new_interactions
            assert env.window.chat_panel.stop_button.isEnabled()
            env.window.message_input.setText("synthetic pending input")
            env.window.send_current_message()
            assert env.window._capture_chat_stop_target() is old.ownership
            assert env.window.request_chat_stop()
            raise ValueError("synthetic failure after Stop")
        monkeypatch.setattr(env.sessions, "resolve_activation", resolve)
        env.s.select_character(second)
        assert old.cancel_reason == "user_cancelled"
        assert env.provider.requests == ["synthetic active request"]
        assert env.window.message_input.text() == "synthetic pending input"
        assert not env.window.accepts_new_interactions


@pytest.mark.parametrize("queued", [False, True])
def test_failed_switch_stop_cannot_retarget_reentrant_retry_b(legacy_entry, monkeypatch, queued):
    env, _, second = ready_a(legacy_entry)
    with active_request(env, monkeypatch) as old:
        original = env.sessions.resolve_activation
        def fail(_profile):
            raise ValueError("synthetic unavailable target")
        monkeypatch.setattr(env.sessions, "resolve_activation", fail)
        env.s.select_character(second)
        monkeypatch.setattr(env.sessions, "resolve_activation", original)
        from test_chat_stop_reentrancy import observe_delivery
        targets = observe_delivery(env.window, queued)
        newer = []

        def retry():
            assert not env.window.accepts_new_interactions
            env.s.select_character(second)
            assert env.window.accepts_new_interactions
            env.window.message_input.setText("synthetic B request")
            env.window.send_current_message()
            newer.append(env.window._current_chat_record())

        listener = OnStopDisable(retry)
        env.window.chat_panel.stop_button.installEventFilter(listener)
        env.window.chat_panel.stop_button.click()
        env.window.chat_panel.stop_button.removeEventFilter(listener)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
        assert listener.fired and targets == [old.ownership]
        current = newer[0]
        assert current is not old and current.ownership.activation is env.window.chat_activation
        assert current.ownership.character_id == second.character_id
        assert not env.window._request_exact_chat_stop(old.ownership)
        assert current.cancel_reason is None and not current.worker.is_stop_requested()


def test_close_keeps_cleanup_owner_after_failed_switch(legacy_entry, monkeypatch):
    env, _, second = ready_a(legacy_entry)
    with active_request(env, monkeypatch) as old:
        def fail(_profile):
            raise ValueError("synthetic unavailable target")
        monkeypatch.setattr(env.sessions, "resolve_activation", fail)
        env.s.select_character(second)
        target = env.window._capture_chat_stop_target()
        assert target is old.ownership
        env.close.request_close()
        reason = old.cancel_reason
        assert not env.window.request_chat_stop()
        assert not env.window._request_exact_chat_stop(target)
        assert old.cancel_reason == reason and old.worker.is_stop_requested()
        assert not env.quit_calls  # Provider has not physically returned yet.
    wait_for(lambda: env.s.settled and bool(env.quit_calls))


@pytest.mark.parametrize("boundary", ["disable", "title", "detail", "add", "child_added"])
@pytest.mark.parametrize("destination", ["characters", "home", "close"])
def test_new_presentation_survives_old_native_frame(legacy_entry, monkeypatch, boundary, destination):
    env = legacy_entry(replace(UserSettings(), show_title=False))
    panel = env.s.panel
    old = tuple(panel.buttons)
    fired, latest = [], []

    def reenter():
        if fired:
            return
        fired.append(True)
        {"characters": env.s.character_selection, "home": env.s.home,
         "close": env.close.request_close}[destination]()
        latest[:] = panel.buttons

    if boundary == "child_added":
        class OnChildAdded(QObject):
            def eventFilter(self, watched, event):
                if event.type() == QEvent.Type.ChildAdded:
                    reenter()
                return False
        listener = OnChildAdded()
        panel.installEventFilter(listener)
    elif boundary == "disable":
        listener = OnStopDisable(reenter)
        old[0].installEventFilter(listener)
    else:
        obj, method = ((panel.title, "setText") if boundary == "title" else
                       (panel.detail, "setText") if boundary == "detail" else (panel.actions, "addWidget"))
        original = getattr(obj, method)
        def mutate(*args):
            original(*args)
            reenter()
        monkeypatch.setattr(obj, method, mutate)
    env.s.character_selection()
    if boundary == "disable":
        old[0].removeEventFilter(listener)
    elif boundary == "child_added":
        panel.removeEventFilter(listener)
    assert fired
    if destination == "close":
        wait_for(lambda: env.s.settled and bool(env.quit_calls))
    else:
        assert panel.buttons == latest
        assert panel.actions.count() == len(latest) == 2
        assert env.s.page == destination and env.s.stack.currentWidget() is panel
        assert panel.title.text() == ("キャラクター選択" if destination == "characters" else "Puella Partner")
        assert panel.detail.text() == ("会話の保存・復元は無効です。" if destination == "characters" else
                                     "キャラクターを選ぶと会話を始められます。")
        generation = env.s._generation
        for button in old:
            button.clicked.emit()
        assert env.s._generation == generation
        if destination == "home":
            panel.buttons[0].click()
            assert env.s.page == "characters"
        wait_for(panel.buttons[0].isVisible)
        panel.buttons[0].click()
        assert env.window.accepts_new_interactions
        assert env.window.chat_activation.plan.character_id == env.window.character_profiles[0].character_id
        env.s.home()
        env.s.character_selection()
        panel.buttons[0].click()
        assert env.window.accepts_new_interactions
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert all(not isValid(button) for button in old)


def test_retired_buttons_keep_cleanup_when_reentry_processes_deferred_deletion(legacy_entry):
    env = legacy_entry(replace(UserSettings(), show_title=False))
    panel = env.s.panel
    old = tuple(panel.buttons)

    def reenter():
        env.s.character_selection()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    listener = OnStopDisable(reenter)
    old[0].installEventFilter(listener)
    env.s.character_selection()
    # Qt may defer deletion while the native EnabledChange frame is active.
    # Check the custody/list here and the actual deletion after it returns.
    assert listener.fired
    assert panel.actions.count() == len(panel.buttons) == 2
    panel.buttons[0].click()
    assert env.window.accepts_new_interactions
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert all(not isValid(button) for button in old)
