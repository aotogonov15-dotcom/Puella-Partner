"""Windows Qtで人の押下時間を挟み、正式受付・保存・終了を照合する。"""

import json

import pytest
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog

from scripts.normal_gui_send_observer import NormalGuiSendObserver
from test_persistent_startup import startup_product, create_main, rows, wait_for


@pytest.mark.parametrize("interval", ["immediate", "progress_tick", "event_loop_hold"])
def test_draft_mouse_hold_survives_unchanged_view_progress(
    startup_product, monkeypatch, tmp_path, interval
):
    env = startup_product()
    create_main(env)
    assert env.app.platformName() == "windows"
    env.window.message_input.setText("synthetic mouse hold input")
    observer = NormalGuiSendObserver(env.window)
    button = env.window.send_button
    clicked = []
    button.clicked.connect(lambda: clicked.append(True))
    facts = {}
    class EnabledEvents(QObject):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.EnabledChange:
                facts.setdefault("enabled_changes", []).append(watched.isEnabled())
            return False
    events = EnabledEvents(button)
    button.installEventFilter(events)
    try:
        assert env.s.sending_ready and button.isEnabled()
        QTest.mousePress(button, Qt.MouseButton.LeftButton)
        facts["down_after_press"] = button.isDown()
        if interval == "progress_tick":
            env.s.advance()
        elif interval == "event_loop_hold":
            QTest.qWait(180)
        facts["down_before_release"] = button.isDown()
        facts["enabled_changes_while_held"] = list(facts.get("enabled_changes", []))
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
        facts["clicked"] = len(clicked)
        facts["has_intent"] = env.p.editor._intent is not None
        if facts["has_intent"]:
            wait_for(lambda: rows(env) and rows(env)[0][1] == "SUCCEEDED")
            wait_for(lambda: not env.p.adapter.observe_shutdown().progress_pending)
        facts["provider_calls"] = len(env.provider.calls)
        facts["saved_statuses"] = [row[1] for row in rows(env)]
        facts["diagnostic_events"] = [row["event"] for row in observer.records]
    finally:
        # A red assertion must retain and formally save the synthetic unsent
        # draft before the fixture's ordinary AppClose/physical cleanup.
        if env.window.message_input.text():
            destination = tmp_path / "unsent.txt"
            monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(destination), ""))
            env.p.ux.inspect()
            assert env.p.ux.settle_displayed_draft("save")
            wait_for(lambda: not env.p.editor.retained_values() and env.p.editor._settlement is None)
            assert destination.read_bytes() == b"synthetic mouse hold input"
        (tmp_path / "mouse-facts.json").write_text(json.dumps(facts), encoding="utf-8")
    assert facts["down_after_press"] and facts["down_before_release"], facts
    assert False not in facts["enabled_changes_while_held"], facts
    assert facts["clicked"] == facts["provider_calls"] == 1, facts
    assert facts["has_intent"] and facts["saved_statuses"] == ["SUCCEEDED"], facts


@pytest.mark.parametrize("change", ["view", "AppClose"])
def test_actual_transition_or_close_still_cancels_held_send(
    startup_product, monkeypatch, tmp_path, change
):
    env = startup_product()
    create_main(env)
    text = "synthetic cancelled input"
    env.window.message_input.setText(text)
    button = env.window.send_button
    clicked, inside_transition = [], []
    button.clicked.connect(lambda: clicked.append(True))
    QTest.mousePress(button, Qt.MouseButton.LeftButton)
    assert button.isDown()
    if change == "view":
        def reenter(_index):
            inside_transition.append((env.s._effect_depth, button.isEnabled()))
            env.window.send_current_message()
        env.s.stack.currentChanged.connect(reenter)
        assert env.s._view(env.s.panel)
        assert inside_transition and all(depth > 0 and not enabled for depth, enabled in inside_transition)
    else:
        env.close.request_close()
        assert env.close.is_closing and env.p.editor._closed
    assert not button.isEnabled() and not button.isDown()
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
    assert clicked == [] and env.p.editor._intent is None
    assert env.provider.calls == [] and rows(env) == []
    destination = tmp_path / "cancelled-draft.txt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(destination), ""))
    env.p.ux.inspect()
    assert env.p.ux.settle_displayed_draft("save")
    wait_for(lambda: not env.p.editor.retained_values() and env.p.editor._settlement is None)
    assert destination.read_bytes() == text.encode("utf-8")
