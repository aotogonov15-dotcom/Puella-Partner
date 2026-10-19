"""合成本文のみ。未保存faultの強制teardownは検証専用で製品discardではない。"""

from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ["QT_QPA_PLATFORM"] = "windows" if sys.argv[1] == "copy_windows" else "offscreen"

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication, QDialog, QInputDialog
from shiboken6 import isValid

from app.main import compose_application, compose_persistent_application
from app.services.app_close_coordinator import AppCloseState
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.tts_service import TtsService
from app.services.user_settings import ConversationRef
from test_main import make_profile
from test_product_composition import CID, SECOND, Provider

EXACT = "A\u00a0B\r\n日本語👩‍💻\u2029段落\u2028行\n\n\t終\r末  "


def run(mode, directory):
    app = QApplication([])
    directory.mkdir(parents=True)
    def hook(event):
        if mode == "copy_failed" and event == "before_terminal_update":
            raise sqlite3.OperationalError("synthetic nonretryable failure")
    store = ConversationStore(app_root=directory / "PuellaPartner", _test_hook=hook)
    provider = Provider()
    provider.result = replace(provider.result, reply=EXACT)
    tts = TtsService(output_dir=directory / "wav", parent=app)
    player = AudioPlayer(audio_output=QObject(), parent=app)
    persistent = mode not in ("modal_optin", "modal_identity") and not mode.startswith("copy_")
    if persistent:
        graph = compose_persistent_application(app, make_profile(voice_enabled=False),
            persistence_store=store, settings_path=directory / "settings.ini",
            chat_service=provider, tts_service=tts, audio_player=player)
    else:
        from app.models.conversation_create import CreateConversationCommand
        assert store.start().result(5).ready
        for cid in (CID, SECOND):
            store.create_conversation(CreateConversationCommand(store.store_id, cid, "test", 100)).future.result(5)
        graph = compose_application(app, make_profile(voice_enabled=False), persistence_store=store,
            chat_service=provider, tts_service=tts, audio_player=player)
    window, close, sessions, orchestrator = graph
    p, root = window.persistence_product, window.product_composition
    ux = p.ux
    if not persistent:
        orchestrator.reactivate(sessions.resolve_activation(make_profile(voice_enabled=False)))
        window.open_conversation(CID, character_id="test")
    if mode == "copy_windows":
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    window.show()
    out = dict(checked=False, ticks=0, errors=[])
    stage = "starting"
    old = None
    cursor = None
    reader = None
    secondary = None
    app.quit = lambda: app.exit(0)

    def finish(checked=True):
        nonlocal stage
        out["checked"] = checked
        stage = "teardown"
        ux.detach()
        close._state = AppCloseState.QUIT_REQUESTED  # test-only driver cancellation
        p.bridge.begin_shutdown()
        if persistent:
            window.persistent_startup.begin_shutdown()
        tts.shutdown()
        player.shutdown()

    def select_exact():
        ux.inspect()
        # The new chooser copies an individual canonical body without labels.
        if hasattr(ux, "body_choice"):
            for index in range(ux.body_choice.count()):
                ux.body_choice.setCurrentIndex(index)
                if ux._displayed_body.text == EXACT:
                    return
            raise AssertionError("canonical body not available")

    def verify_current():
        s = window.persistent_startup
        assert s.stack.currentWidget() is s.chat_page, "editor became inaccessible"
        assert s.sending_ready and s.page == "chat", "original chat not ready"
        assert p.binding.selection is old[0], "original selection changed"
        assert window.chat_activation is old[1], "original activation changed"
        assert window.message_input.text() == "synthetic reentrant draft"
        ux.continue_button.click()
        assert not close.is_closing and window.message_input.isEnabled()
        assert s.stack.currentWidget() is s.chat_page

    def once(callback):
        def called():
            window.chat_quiescence_changed.disconnect(called)
            callback()
        window.chat_quiescence_changed.connect(called)

    def modal(*args, **kwargs):
        dialog = QInputDialog(window)
        dialog.setTextValue(p.binding.selection.conversation.conversation_id.value)
        def accept():
            if mode == "modal_identity":
                window.open_conversation(SECOND, character_id="test")
            elif mode == "modal_accepted":
                window.message_input.setText("synthetic accepted original target")
                window.send_current_message()
            elif mode != "modal_revision":
                window.message_input.setText("synthetic reentrant draft")
            else:
                window.message_input.setText("synthetic transient revision")
                window.message_input.clear()
            dialog.accept()
        QTimer.singleShot(0, dialog, accept)
        result = dialog.exec()
        text = dialog.textValue()
        dialog.deleteLater()
        return text, result == QDialog.DialogCode.Accepted

    def tick():
        nonlocal stage, old, cursor, reader, secondary
        if persistent and window.persistent_startup.page == "title":
            window.persistent_startup.title_screen.enter.click()
        out["ticks"] += 1
        try:
            if stage == "starting":
                if persistent:
                    s = window.persistent_startup
                    if s.settings is None or s._start_result is None:
                        return
                    s.select_character(s.profiles["test"])
                    stage = "create"
                elif p.binding.selection is not None:
                    stage = "exercise"
                return
            if stage == "create":
                s = window.persistent_startup
                if s.page == "create_main":
                    s.create_main()
                    stage = "ready"
                return
            if stage == "ready":
                if window.persistent_startup.sending_ready:
                    if mode == "suspend_binding":
                        from app.models.conversation_create import CreateConversationCommand
                        secondary = store.create_conversation(
                            CreateConversationCommand(store.store_id, SECOND, "test", 200)).future
                        stage = "secondary"
                    else:
                        stage = "exercise"
                return
            if stage == "secondary":
                if secondary.done():
                    secondary.result()
                    stage = "exercise"
                return
            if stage == "exercise":
                old = (p.binding.selection, window.chat_activation)
                if mode.startswith("signal_"):
                    s = window.persistent_startup
                    once(lambda: window.message_input.setText("synthetic reentrant draft"))
                    ref = ConversationRef(store.store_id, "test", old[0].conversation.conversation_id)
                    action = {"home": s.home, "characters": s.character_selection,
                              "character": lambda: s.select_character(s.profiles["test"]),
                              "conversation": lambda: s.open_saved(ref)}[mode[7:]]
                    action()
                    verify_current()
                    finish()
                elif mode == "suspend_home":
                    s = window.persistent_startup
                    clear = window.clear_conversation
                    def interrupted():
                        clear()
                        window.message_input.setText("synthetic reentrant draft")
                    window.clear_conversation = interrupted
                    s.home()
                    assert s.stack.currentWidget() is s.chat_page, "post-clear input hidden"
                    assert s._navigation.ref.conversation_id == old[0].conversation.conversation_id
                    assert window.message_input.text() == "synthetic reentrant draft"
                    window.clear_conversation = clear
                    stage = "restored"
                elif mode == "suspend_binding":
                    s = window.persistent_startup
                    clear = window.clear_conversation
                    def rebound():
                        clear()
                        window.open_conversation(SECOND, character_id="test")
                    window.clear_conversation = rebound
                    s.home()
                    window.clear_conversation = clear
                    assert s.stack.currentWidget() is s.chat_page, "newer binding was hidden"
                    assert s._navigation.ref.conversation_id == SECOND, "newer target overwritten"
                    stage = "restored_binding"
                elif mode.startswith("modal_"):
                    get_text = QInputDialog.getText
                    QInputDialog.getText = modal
                    try:
                        root._select_conversation()
                    finally:
                        QInputDialog.getText = get_text
                    if mode == "modal_identity":
                        stage = "modal_rebound"
                        return
                    assert p.binding.selection is old[0], "stale modal switched selection"
                    if mode not in ("modal_revision", "modal_accepted"):
                        assert window.message_input.text() == "synthetic reentrant draft"
                    if persistent:
                        assert window.persistent_startup.sending_ready
                    if mode == "modal_accepted":
                        stage = "accepted_saved"
                    else:
                        finish()
                elif mode == "present_conversation":
                    s = window.persistent_startup
                    present = s._present
                    def changed(title, *args):
                        present(title, *args)
                        if title == "Conversation読込中":
                            window.message_input.setText("synthetic reentrant draft")
                    s._present = changed
                    s.open_saved(s._navigation.ref)
                    assert s.stack.currentWidget() is s.chat_page
                    assert s._navigation.ref.conversation_id == old[0].conversation.conversation_id
                    s._present = present
                    stage = "restored"
                elif mode == "resolve_character":
                    s = window.persistent_startup
                    resolve = sessions.resolve_activation
                    def changed(profile):
                        result = resolve(profile)
                        window.message_input.setText("synthetic reentrant draft")
                        return result
                    sessions.resolve_activation = changed
                    s.select_character(s.profiles["test"])
                    sessions.resolve_activation = resolve
                    verify_current()
                    finish()
                elif mode == "nested_navigation":
                    s = window.persistent_startup
                    once(s.character_selection)
                    s.home()
                    assert s.page == "chat" and s.sending_ready, "reentry used an outdated intent"
                    assert p.binding.selection is old[0]
                    finish()
                elif mode == "recursive_navigation":
                    s = window.persistent_startup
                    window.chat_quiescence_changed.connect(s.home)
                    s.home()
                    window.chat_quiescence_changed.disconnect(s.home)
                    assert s.sending_ready and s.page == "chat"
                    assert p.binding.selection is old[0] and s.callback_frames == ux.callback_frames == 0
                    finish()
                elif mode == "close_navigation":
                    def close_during_check():
                        window.message_input.setText("synthetic closing body")
                        close.request_close()
                    once(close_during_check)
                    window.persistent_startup.home()
                    assert close.is_closing and window.persistent_startup.page == "chat"
                    assert window.persistent_startup.stack.currentWidget() is window.persistent_startup.chat_page
                    finish()
                elif mode == "normal_navigation":
                    s = window.persistent_startup
                    s.home()
                    assert s.page == "home"
                    s.character_selection()
                    assert s.page == "characters"
                    s.select_character(s.profiles["test"])
                    stage = "normal_ready"
                elif mode == "copy_failed":
                    window.message_input.setText("synthetic accepted request")
                    window.send_current_message()
                    stage = "failed_body"
                else:
                    window.message_input.setText(EXACT)
                    assert p.editor.retained_values()[0][1] == EXACT
                    select_exact()
                    if mode == "copy_selection":
                        cursor = ux.body_view.textCursor()
                        cursor.setPosition(0)
                        cursor.setPosition(3, QTextCursor.MoveMode.KeepAnchor)
                        ux.body_view.setTextCursor(cursor)
                        stage = "selection"
                    elif mode == "copy_reentry":
                        changed = EXACT + "changed"
                        def during_render():
                            ux.body_view.textChanged.disconnect(during_render)
                            ux.copy_displayed()
                        ux.body_view.textChanged.connect(during_render)
                        window.message_input.setText(changed)
                        ux.refresh()
                        ux.copy_button.click()
                        assert app.clipboard().text() == changed
                        ux.begin_close()
                        window.message_input.setText(EXACT)
                        select_exact()
                        ux.copy_button.click()
                        assert app.clipboard().text() == EXACT
                        finish()
                    else:
                        copied_label = ux._displayed_body.label
                        if mode == "copy_clipboard_reentry":
                            def changed_clipboard():
                                app.clipboard().dataChanged.disconnect(changed_clipboard)
                                window.message_input.setText(EXACT + "changed")
                                ux.refresh()
                                ux.copy_displayed()  # cannot replace the outer exact copy
                            app.clipboard().dataChanged.connect(changed_clipboard)
                        ux.copy_button.click()
                        assert app.clipboard().text() == EXACT, "canonical draft copy changed"
                        assert bytes(app.clipboard().mimeData().data("application/x-puella-body-utf8")) == EXACT.encode("utf-8")
                        if mode == "copy_windows":
                            expected = directory / "synthetic-copy.bin"
                            expected.write_bytes(EXACT.encode("utf-8"))
                            reader = subprocess.Popen([sys.executable,
                                str(Path(__file__).with_name("clipboard_read_probe.py")), str(expected)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
                            stage = "clipboard_reader"
                        elif mode == "copy_clipboard_reentry":
                            assert copied_label in ux.copy_status.text(), "copied snapshot identity became ambiguous"
                            ux.copy_button.click()
                            assert app.clipboard().text() == EXACT + "changed"
                            finish()
                        else:
                            finish()
                return
            if stage == "clipboard_reader":
                if reader.poll() is None:
                    return
                stdout, stderr = reader.communicate()
                assert reader.returncode == 0, (reader.returncode, stderr)
                facts = json.loads(stdout)
                assert facts["utf8_exact"], "OS MIME transfer changed canonical UTF8"
                assert "改行が変わる" in ux.copy_status.text()
                out["windows_clipboard"] = facts
                (directory / "clipboard-facts.json").write_text(json.dumps(facts), encoding="utf-8")
                finish()
            if stage == "restored":
                s = window.persistent_startup
                if not s.sending_ready:
                    return
                assert p.binding.selection.conversation == old[0].conversation
                assert s.stack.currentWidget() is s.chat_page
                finish()
            elif stage == "modal_rebound":
                if p.binding.selection is None:
                    return
                assert p.binding.selection.conversation.conversation_id == SECOND
                finish()
            elif stage == "restored_binding":
                if not window.persistent_startup.sending_ready:
                    return
                assert p.binding.selection.conversation.conversation_id == SECOND
                finish()
            elif stage == "accepted_saved":
                if ux.snapshot().needs_attention:
                    return
                with sqlite3.connect(store.storage_location) as db:
                    row, = db.execute("SELECT conversation_id, user_text FROM turns").fetchall()
                assert row == (old[0].conversation.conversation_id.value, "synthetic accepted original target")
                assert p.binding.selection is old[0] and len(provider.calls) == 1
                finish()
            elif stage == "normal_ready":
                if window.persistent_startup.sending_ready:
                    ref = window.persistent_startup._navigation.ref
                    window.persistent_startup.open_saved(ref)
                    stage = "normal_reopened"
            elif stage == "normal_reopened":
                if window.persistent_startup.sending_ready:
                    finish()
            elif stage == "failed_body":
                if not ux.snapshot().failed:
                    return
                body = p.core.retained_bodies()[0]
                assert body.assistant_text == EXACT
                select_exact()
                ux.copy_button.click()
                assert app.clipboard().text() == body.assistant_text, "canonical assistant copy changed"
                finish()
            elif stage == "selection":
                ux.refresh()
                current = ux.body_view.textCursor()
                assert (current.anchor(), current.position()) == (cursor.anchor(), cursor.position()), "selection reset"
                if out["ticks"] >= 35:
                    finish()  # includes real 100ms timer, no fixed sleep
            elif stage == "teardown":
                if not window._thread_pool.all_executions_completed():
                    return
                if persistent and not window.persistent_startup.settings_worker.physically_closed:
                    return
                store.close()
                if not store.observe().physically_closed:
                    return
                timer.stop()
                app.exit(91 if out["errors"] else 0)
        except Exception:
            out["errors"].append(traceback.format_exc())
            finish(False)

    timer = QTimer(app)
    timer.setInterval(5)
    timer.timeout.connect(tick)
    timer.start()
    QTimer.singleShot(22000, app, lambda: app.exit(92))
    result = app.exec()
    # Fault probes remain isolated and retain logical duties in their facts.
    close._state = AppCloseState.QUIT_REQUESTED
    ux.detach()
    if persistent:
        window.persistent_startup.begin_shutdown()
    tts.shutdown()
    player.shutdown()
    store.close()
    for native in (window, orchestrator, sessions, tts, player, window.activation_coordinator, close, root):
        if isValid(native):
            native.deleteLater()
            QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)
    if not store.observe().pending_private_retention:
        store.dispose_qt_resources()
    print(json.dumps(out))
    return result


if __name__ == "__main__":
    sys.exit(run(sys.argv[1], Path(sys.argv[2])))
