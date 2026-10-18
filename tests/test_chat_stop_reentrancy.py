"""停止buttonの同期Qt callbackで受理対象が変わるP1の恒久回帰。"""

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt

from app.models.conversation import ConversationId
from app.models.conversation_create import CreateConversationCommand
from app.models.persistence import StopCause
from test_chat_activation_ownership import switch_to
from test_chat_stop_ui import gated_provider
from test_main_window import FakeChatService, HoldingThreadPool, make_activated_window
from test_product_composition import SECOND, product, select, send, wait_for


class OnStopDisable(QObject):
    def __init__(self, callback):
        super().__init__()
        self.callback = callback
        self.fired = False

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Type.EnabledChange
                and not watched.isEnabled() and not self.fired):
            self.fired = True
            self.callback()
        return False


def observe_delivery(window, queued):
    panel = window.chat_panel
    if queued:
        panel.stop_requested.disconnect(window._on_chat_stop_requested)
        panel.stop_requested.connect(window._on_chat_stop_requested, Qt.ConnectionType.QueuedConnection)
    targets = []
    panel.stop_requested.connect(targets.append)
    return targets


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("switch_character", [False, True])
def test_legacy_stop_click_does_not_cancel_reentrant_new_submission(qapp, queued, switch_character):
    pool = HoldingThreadPool()
    window = make_activated_window(chat_service=FakeChatService(replies=["synthetic result"]),
                                   thread_pool=pool)
    try:
        window.message_input.setText("synthetic original")
        window.send_button.click()
        old = window._current_chat_record()
        targets = observe_delivery(window, queued)
        new = []

        def submit_new():
            # A nested click during EnabledChange must join the outer frame.
            window.chat_panel._request_stop()
            if switch_character:
                switch_to(window, window.activation_coordinator, "other")
            window.message_input.setText("synthetic newer")
            window.send_button.click()
            new.append(window._current_chat_record())

        listener = OnStopDisable(submit_new)
        window.chat_panel.stop_button.installEventFilter(listener)
        window.chat_panel.stop_button.click()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
        assert listener.fired and new[0] is not old
        assert len(targets) == 1 and targets[0] is old.ownership
        # Delayed duplicate delivery must stay attached to A, even after B wins.
        window._on_chat_stop_requested(targets[0])
        window._on_chat_stop_requested(None)
        assert new[0].cancel_reason is None
        assert not new[0].worker.is_stop_requested()
        assert new[0].ownership.activation is window.chat_activation
        assert old.cancel_reason != "user_cancelled"
    finally:
        for worker in pool.workers:
            worker.run()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("switch", ["none", "conversation", "character"])
def test_persistent_stop_click_does_not_cancel_reentrant_new_submission(product, queued, switch):
    provider, entered, release, _ = gated_provider()
    env = product(provider=provider)
    select(env)
    other = ConversationId("c" * 32)
    if switch == "character":
        env.store.create_conversation(CreateConversationCommand(
            env.store.store_id, other, "other", 100)).future.result(5)
    try:
        old = send(env, "synthetic original").receipt.accepted
        wait_for(entered.is_set)
        wait_for(env.window.chat_panel.stop_button.isEnabled)
        targets = observe_delivery(env.window, queued)
        new = []

        def submit_new():
            env.window.chat_panel._request_stop()
            if switch == "conversation":
                select(env, SECOND)
            elif switch == "character":
                switch_to(env.window, env.window.activation_coordinator, "other")
                env.window.open_conversation(other, character_id="other")
                wait_for(lambda: env.p.binding.selection is not None and env.p.emergency.recovery_ready)
            new.append(send(env, "synthetic newer").receipt.accepted)

        listener = OnStopDisable(submit_new)
        env.window.chat_panel.stop_button.installEventFilter(listener)
        env.window.chat_panel.stop_button.click()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
        assert listener.fired and new[0] is not None and new[0] is not old
        assert len(targets) == 1 and targets[0] is old
        env.window._on_chat_stop_requested(targets[0])
        env.window._on_chat_stop_requested(None)
        assert new[0].stop_cause is None
        assert not new[0].interrupted
        assert new[0].request.activation is env.window.chat_activation
        assert old.stop_cause is not StopCause.USER_CANCELLED
        if switch != "none":
            assert new[0].binding.selection is not old.binding.selection
    finally:
        release.set()


def test_persistent_close_during_enabled_change_rejects_old_click(product, monkeypatch):
    provider, entered, release, _ = gated_provider()
    env = product(provider=provider)
    select(env)
    try:
        old = send(env, "synthetic close race").receipt.accepted
        wait_for(entered.is_set)
        wait_for(env.window.chat_panel.stop_button.isEnabled)
        cancellations = []
        monkeypatch.setattr(env.p.bridge, "cancel", cancellations.append)
        shutdown_state = []

        def close():
            env.close.request_close()
            shutdown_state.append((old.stop_cause, old.interrupted))

        listener = OnStopDisable(close)
        env.window.chat_panel.stop_button.installEventFilter(listener)
        env.window.chat_panel.stop_button.click()
        assert listener.fired and env.window.is_closing
        assert env.p.admission.observe().new_admission_closed
        assert [(old.stop_cause, old.interrupted)] == shutdown_state
        assert not cancellations  # AppClose owns shutdown; the stale click is a no-op.
        assert not old.execution.retired
    finally:
        release.set()
