"""通常起動の切替受付と、再利用panelの世代をQt同期再入で検証する。"""

from dataclasses import replace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer, Qt
from PySide6.QtTest import QTest
from shiboken6 import isValid

from app.models.character_activation import ActivationCleanupStatus, ActivationError
from app.services.character_activation_coordinator import (
    ActivationRequestOutcome, ActivationRequestReason, ActivationRequestResult,
)
from app.services.user_settings import UserSettings
from test_persistent_startup import wait_for
from test_startup_destination_title import legacy_entry


def ready_a(legacy_entry):
    env = legacy_entry(replace(UserSettings(), show_title=False))
    first = env.window.character_profiles[0]
    second = replace(first, character_id="second", display_name="Second")
    env.window.character_profiles = (first, second)
    env.s.select_character(first)
    wait_for(lambda: env.window.accepts_new_interactions)
    return env, first, second


def reject_input(env, via):
    window = env.window
    assert not env.s.sending_ready and not window.accepts_new_interactions
    window.message_input.setText("synthetic switch input")
    # Simulate a stale UI projection: canonical owner capture must still reject
    # both native signals and a queued/direct submit even when enabled is stale.
    window.chat_panel.set_accepting_messages(True)
    if via == "button":
        window.send_button.click()
    elif via == "enter":
        QTest.keyClick(window.message_input, Qt.Key.Key_Return)
    elif via == "queued":
        delivered = []
        QTimer.singleShot(0, window, lambda: (window.send_current_message(), delivered.append(True)))
        wait_for(lambda: bool(delivered))
    else:
        window.send_current_message()
    assert window.message_input.text() == "synthetic switch input"
    assert window._latest_chat_submission is None
    assert not env.provider.calls and not window.history_edit.toPlainText()


@pytest.mark.parametrize("via", ["direct", "button", "enter", "queued"])
def test_switch_fences_submission_before_stack_notification_and_reopens_for_b(legacy_entry, via):
    env, first, second = ready_a(legacy_entry)
    old = env.window.chat_activation
    env.s.home()
    observed = []

    def during_switch(_index):
        if env.s.stack.currentWidget() is env.s.chat_page:
            env.s.advance()  # original Astra P1 progress reentry
            observed.append((env.window.accepts_new_interactions, env.window.chat_activation))
            reject_input(env, via)

    env.s.stack.currentChanged.connect(during_switch)
    env.s.select_character(second)
    env.s.stack.currentChanged.disconnect(during_switch)
    assert observed == [(False, old)] and old.plan.character_id == first.character_id
    wait_for(lambda: env.window.accepts_new_interactions)
    target = env.window.chat_activation
    assert target is not old and target.plan.character_id == second.character_id
    assert env.window.message_input.text() == "synthetic switch input"
    env.window.send_current_message()
    wait_for(lambda: len(env.provider.calls) == 1 and env.window.chat_quiescent)
    assert env.window._latest_chat_submission.activation is target
    assert not env.window.message_input.text()


@pytest.mark.parametrize("boundary", ["resolve", "enable", "activation_return"])
def test_switch_gate_precedes_every_callback_capable_boundary(legacy_entry, monkeypatch, boundary):
    env, _, second = ready_a(legacy_entry)
    observed = []

    def check():
        observed.append(True)
        reject_input(env, "direct")

    if boundary == "resolve":
        original = env.sessions.resolve_activation
        def resolve(profile):
            check()
            return original(profile)
        monkeypatch.setattr(env.sessions, "resolve_activation", resolve)
    elif boundary == "enable":
        original = env.window._refresh_chat_panel_state
        def refresh():
            if not observed:
                check()
            original()
        monkeypatch.setattr(env.window, "_refresh_chat_panel_state", refresh)
    else:
        original = env.orchestrator.reactivate
        def activate(plan):
            result = original(plan)
            # Even a synchronous commit/bind cannot open the startup gate until
            # this exact call returns and its generation is checked.
            check()
            return result
        monkeypatch.setattr(env.orchestrator, "reactivate", activate)
    env.s.select_character(second)
    assert observed and env.window.accepts_new_interactions
    assert env.window.chat_activation.plan.character_id == second.character_id


@pytest.mark.parametrize("widget", ["message_input", "send_button"])
def test_gate_is_closed_before_native_enabled_change_delivery(legacy_entry, widget):
    env, _, second = ready_a(legacy_entry)
    observed = []

    class OnDisable(QObject):
        def eventFilter(self, watched, event):
            if (event.type() == QEvent.Type.EnabledChange
                    and not watched.isEnabled() and not observed):
                observed.append(env.window.chat_activation)
                reject_input(env, "direct")
            return False

    watcher = OnDisable()
    native = getattr(env.window, widget)
    native.installEventFilter(watcher)
    old = env.window.chat_activation
    env.s.select_character(second)
    native.removeEventFilter(watcher)
    assert observed == [old]
    assert env.window.accepts_new_interactions
    assert env.window.chat_activation.plan.character_id == second.character_id


def test_accepted_b_waits_for_exact_commit_and_chat_binding(legacy_entry, monkeypatch):
    env, _, second = ready_a(legacy_entry)
    with monkeypatch.context() as held:
        held.setattr(env.orchestrator, "_advance_once", lambda: False)
        env.s.select_character(second)
        target = env.window.activation_coordinator.desired
        assert target is not None and target.plan.character_id == second.character_id
        reject_input(env, "direct")
        env.s.advance()
        assert not env.window.send_button.isEnabled()
    env.orchestrator._request_advance()
    wait_for(lambda: env.window.accepts_new_interactions)
    assert env.window.chat_activation is target
    env.window.send_current_message()
    wait_for(lambda: len(env.provider.calls) == 1 and env.window.chat_quiescent)
    assert env.window._latest_chat_submission.activation is target


@pytest.mark.parametrize("failure", ["resolve", "rejected", "activation"])
def test_failed_switch_does_not_reopen_old_activation_without_explicit_selection(
        legacy_entry, monkeypatch, failure):
    env, first, second = ready_a(legacy_entry)
    old = env.window.chat_activation
    with monkeypatch.context() as fault:
        if failure == "resolve":
            def fail(_profile):
                reject_input(env, "direct")
                raise ValueError("synthetic resolution failure")
            fault.setattr(env.sessions, "resolve_activation", fail)
        elif failure == "rejected":
            fault.setattr(env.orchestrator, "reactivate", lambda _plan:
                ActivationRequestResult(ActivationRequestOutcome.REJECTED,
                                        ActivationRequestReason.RETRY_REQUIRED, None))
        else:
            fault.setattr(env.orchestrator, "_advance_once", lambda: False)
        env.s.select_character(second)
        if failure == "activation":
            target = env.window.activation_coordinator.desired
            assert env.window.activation_coordinator.report_failure(target,
                ActivationError("synthetic_failure", "waiting_target_ready", "synthetic failure"),
                cleanup_status=ActivationCleanupStatus.PENDING)
        else:
            assert env.window.chat_activation is old
        reject_input(env, "direct")
        env.s.advance()
        assert not env.window.accepts_new_interactions
    env.s.select_character(first)
    wait_for(lambda: env.window.accepts_new_interactions)
    assert env.window.chat_activation is not old
    assert env.window.message_input.text() == "synthetic switch input"


@pytest.mark.parametrize("boundary", ["resolve", "stack", "activation_return"])
def test_newer_selection_from_synchronous_reentry_survives_outer_return(legacy_entry, monkeypatch, boundary):
    env, first, second = ready_a(legacy_entry)
    env.s.home()
    fired = []

    def reenter():
        if not fired:
            fired.append(True)
            env.s.select_character(first)

    if boundary == "resolve":
        original = env.sessions.resolve_activation
        def resolve(profile):
            reenter()
            return original(profile)
        monkeypatch.setattr(env.sessions, "resolve_activation", resolve)
    elif boundary == "activation_return":
        original = env.orchestrator.reactivate
        def activate(plan):
            result = original(plan)
            reenter()
            return result
        monkeypatch.setattr(env.orchestrator, "reactivate", activate)
    else:
        env.s.stack.currentChanged.connect(lambda _index: reenter())
    env.s.select_character(second)
    if boundary == "stack":
        env.s.stack.currentChanged.disconnect()
    wait_for(lambda: env.window.accepts_new_interactions)
    assert fired and env.window.chat_activation.plan.character_id == first.character_id
    env.window.message_input.setText("synthetic current target")
    env.window.send_current_message()
    wait_for(lambda: len(env.provider.calls) == 1 and env.window.chat_quiescent)
    assert env.window._latest_chat_submission.activation is env.window.chat_activation


@pytest.mark.parametrize("interrupt", ["home", "close"])
def test_cancelled_chat_view_cannot_reopen_old_activation(legacy_entry, interrupt):
    env, _, second = ready_a(legacy_entry)
    old = env.window.chat_activation
    env.s.home()
    observed = []

    def cancel(_index):
        if env.s.stack.currentWidget() is env.s.chat_page:
            observed.append(True)
            (env.s.home if interrupt == "home" else env.close.request_close)()

    env.s.stack.currentChanged.connect(cancel)
    env.s.select_character(second)
    env.s.stack.currentChanged.disconnect(cancel)
    assert observed and not env.window.accepts_new_interactions and not env.provider.calls
    if interrupt == "home":
        assert env.s.page == "home" and env.window.chat_activation is old
        env.s.select_character(second)
        wait_for(lambda: env.window.accepts_new_interactions)
    else:
        wait_for(lambda: env.s.settled and bool(env.quit_calls))


def test_exact_target_is_not_replaced_by_an_unrelated_same_character_attempt(legacy_entry):
    env, first, _ = ready_a(legacy_entry)
    target = env.window.chat_activation
    other = env.orchestrator.reactivate(env.sessions.resolve_activation(first)).attempt
    assert other is not target and env.window.chat_activation is other
    reject_input(env, "direct")
    env.s.select_character(first)
    assert env.window.accepts_new_interactions


def test_stale_buttons_cannot_replace_b_or_act_on_redisplayed_selection(legacy_entry):
    env, first, second = ready_a(legacy_entry)
    env.s.home()
    env.s.character_selection()
    stale_a, choose_b = env.s.panel.buttons[:2]
    choose_b.click()
    wait_for(lambda: env.window.accepts_new_interactions)
    target = env.window.chat_activation
    assert target.plan.character_id == second.character_id
    stale_a.clicked.emit()  # original Astra P2 delivery
    choose_b.clicked.emit()  # double click must not reactivate even B
    assert env.window.chat_activation is target
    env.s.home()
    env.s.character_selection()
    generation = env.s._generation
    stale_a.clicked.emit()
    choose_b.clicked.emit()
    assert env.s.page == "characters" and env.s._generation == generation
    env.s.panel.buttons[0].click()
    assert env.window.accepts_new_interactions
    assert env.window.chat_activation.plan.character_id == first.character_id


def test_callback_survives_native_button_deletion_as_a_noop(legacy_entry, monkeypatch):
    env, _, second = ready_a(legacy_entry)
    actions = []
    present = env.s.panel.present
    def capture(title, detail, callbacks, **kwargs):
        actions[:] = callbacks
        present(title, detail, callbacks, **kwargs)
    monkeypatch.setattr(env.s.panel, "present", capture)
    env.s.home()
    stale_home_selection = actions[0][1]
    env.s.character_selection()
    stale_callback = actions[0][1]
    button = env.s.panel.buttons[0]
    env.s.home()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not isValid(button)
    env.s.select_character(second)
    target = env.window.chat_activation
    stale_callback()
    stale_home_selection()
    assert env.s.page == "chat" and env.window.chat_activation is target
    assert env.window.accepts_new_interactions


def test_selection_callback_is_consumed_before_resolution_reentry(legacy_entry, monkeypatch):
    env, _, second = ready_a(legacy_entry)
    env.s.home()
    env.s.character_selection()
    stale_a, choose_b = env.s.panel.buttons[:2]
    resolve = env.sessions.resolve_activation
    resolved = []
    def reenter(profile):
        resolved.append(profile.character_id)
        stale_a.clicked.emit()
        choose_b.clicked.emit()
        return resolve(profile)
    monkeypatch.setattr(env.sessions, "resolve_activation", reenter)
    choose_b.click()
    assert resolved == [second.character_id]
    assert env.window.accepts_new_interactions
    assert env.window.chat_activation.plan.character_id == second.character_id


def test_resolution_failure_offers_fresh_selection_without_reviving_old_callbacks(legacy_entry, monkeypatch):
    env, _, second = ready_a(legacy_entry)
    env.s.home()
    env.s.character_selection()
    stale_a, choose_b = env.s.panel.buttons[:2]
    resolve = env.sessions.resolve_activation
    resolved = []

    def fail_once(profile):
        resolved.append(profile.character_id)
        if len(resolved) == 1:
            stale_a.clicked.emit()
            raise ValueError("synthetic resolution failure")
        return resolve(profile)

    monkeypatch.setattr(env.sessions, "resolve_activation", fail_once)
    choose_b.click()
    assert env.s.page == "characters" and not env.window.accepts_new_interactions
    stale_a.clicked.emit()
    choose_b.clicked.emit()
    assert resolved == [second.character_id]
    env.s.panel.buttons[1].click()
    assert resolved == [second.character_id, second.character_id]
    assert env.window.accepts_new_interactions
    assert env.window.chat_activation.plan.character_id == second.character_id
