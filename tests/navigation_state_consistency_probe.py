"""実MainWindow/modal loopで復旧後の明示sendとexact保存先まで確認する。"""

import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QInputDialog
from shiboken6 import isValid

from app.main import compose_persistent_application
from app.models.conversation import ConversationId
from app.models.conversation_create import CreateConversationCommand
from app.services.app_close_coordinator import AppCloseState
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.tts_service import TtsService
from app.services.user_settings import ConversationRef
from test_main import make_profile
from test_product_composition import Provider, SECOND

BODY = "synthetic navigation continuation"
ACCEPTED = "synthetic original accepted body"


def run(mode, directory):
    app = QApplication([])
    directory.mkdir(parents=True)
    store = ConversationStore(app_root=directory / "PuellaPartner")
    provider = Provider()
    release = Event()
    if mode == "modal_accepted":
        stream = provider.stream_snapshot_with_metrics
        def gated(snapshot, **kwargs):
            result = stream(snapshot, **kwargs)
            if len(provider.calls) == 1:
                assert release.wait(12), "synthetic provider gate not released"
            return result
        provider.stream_snapshot_with_metrics = gated
    tts = TtsService(output_dir=directory / "wav", parent=app)
    player = AudioPlayer(audio_output=QObject(), parent=app)
    window, close, sessions, orchestrator = compose_persistent_application(
        app, make_profile(voice_enabled=False), persistence_store=store,
        settings_path=directory / "settings.ini", chat_service=provider,
        tts_service=tts, audio_player=player)
    s, p, root = window.persistent_startup, window.persistence_product, window.product_composition
    ux = p.ux
    window.show()
    out = dict(mode=mode, checked=False, sent=False, errors=[])
    stage, original, activation, secondary = "boot", None, None, None
    expected = None
    fired = []
    closing = mode in ("final_close", "modal_close")
    if mode == "modal_during_recovery":
        read_job = s._read_job
        def reenter_history(kind, nav, read):
            nonlocal expected
            result = read_job(kind, nav, read)
            if kind == "history" and nav.ref.conversation_id == SECOND and not out.get("second_change"):
                out["second_change"] = True
                expected = original
                window.open_conversation(original, character_id="test")
            return result
        s._read_job = reenter_history

    def rows():
        with sqlite3.connect(store.storage_location) as db:
            return db.execute("SELECT conversation_id,status,user_text FROM turns").fetchall()

    def finish(ok=True):
        nonlocal stage
        out["checked"] = ok
        stage = "drain"
        release.set()
        # Synthetic fault/close cases retain bodies. This is isolated test-only
        # teardown, never product disposition or evidence for safe exit.
        close._state = AppCloseState.QUIT_REQUESTED
        ux.detach()
        s.begin_shutdown()
        p.bridge.begin_shutdown()
        tts.shutdown()
        player.shutdown()

    def change_binding():
        if mode == "modal_revoke_bound":
            return
        if mode == "modal_absent":
            window.open_conversation(ConversationId("c" * 32), character_id="test")
        elif mode in ("modal_rebind", "modal_cancel_rebind", "modal_accepted",
                    "final_rebind", "modal_latest", "modal_during_recovery"):
            window.open_conversation(SECOND, character_id="test")
        else:
            window.clear_conversation()

    def inject():
        nonlocal expected
        if fired:
            return
        if mode.startswith("late_final") or mode.startswith("final_") or mode == "recursive_final":
            page = "characters" if mode == "late_final_characters" else "home"
            if s.page != page:
                return
        fired.append(True)  # before callback-capable mutations
        if mode == "final_latest":
            s.open_saved(ConversationRef(store.store_id, "test", SECOND))
            expected = SECOND
        elif mode == "final_rebind":
            change_binding()
            expected = SECOND
        window.message_input.setText(BODY)
        if closing:
            close.request_close()
        if mode == "recursive_final":
            s.home()

    def modal(*args, **kwargs):
        nonlocal expected
        dialog = QInputDialog(window)
        dialog.setTextValue(original.value)

        def callback():
            nonlocal expected
            if not fired:
                fired.append(True)
            if mode == "modal_accepted":
                if not out.get("accepted_started"):
                    window.message_input.setText(ACCEPTED)
                    window.send_current_message()
                    assert any(intent.receipt is not None and intent.receipt.accepted is not None
                               for intent in p.admission.protected_inputs())
                    out["accepted_started"] = True
                if not [row for row in rows() if row[2] == ACCEPTED]:
                    QTimer.singleShot(0, dialog, callback)
                    return  # real initial COMMIT; no elapsed-time assumption
            if mode == "modal_latest":
                s._navigate_conversation(s.profiles["test"],
                    ConversationRef(store.store_id, "test", SECOND), activation)
                expected = SECOND
            else:
                change_binding()
                if mode in ("modal_rebind", "modal_cancel_rebind", "modal_accepted",
                            "modal_during_recovery"):
                    expected = SECOND
            window.message_input.setText(BODY)
            release.set()
            if mode in ("modal_revoke", "modal_revoke_bound"):
                # Supported accept revokes current authority without shutdown.
                window.activation_coordinator.reactivate(
                    sessions.resolve_activation(s.profiles["test"]))
            if closing:
                close.request_close()
            if mode == "modal_nested":
                root._selection_action.trigger()
            if mode.startswith("modal_cancel"):
                dialog.reject()
            else:
                dialog.accept()

        QTimer.singleShot(0, dialog, callback)
        result = dialog.exec()  # actual nested Qt event loop
        text = dialog.textValue()
        dialog.deleteLater()
        return text, result == QDialog.DialogCode.Accepted

    def assert_accessible():
        assert window.message_input.text() == BODY, "retained editor body changed"
        assert window.message_input.isVisible(), "editor inaccessible after navigation cancellation"
        assert s.stack.currentWidget() is s.chat_page
        if closing:
            assert close.is_closing and not s.sending_ready
            return
        nav = s._navigation
        assert nav is not None and nav.ref.conversation_id == expected, "startup target disagrees with latest intent"
        identity = p.binding.navigation_identity
        if mode in ("modal_revoke", "modal_revoke_bound"):
            assert not s.sending_ready and not activation.has_authority
            return
        assert identity.load is not None and identity.load is nav.load, "binding/startup recovery not installed"
        assert identity.load.conversation_id == expected

    def tick():
        nonlocal stage, original, expected, activation, secondary
        try:
            if stage == "boot":
                if s.settings is None or s._start_result is None:
                    return
                s.select_character(s.profiles["test"])
                stage = "create"
            elif stage == "create":
                if s.page != "create_main":
                    return
                if mode == "create_draft":
                    window.message_input.setText(BODY)
                    stage = "create_menu"
                    return
                s.create_main()
                stage = "ready"
            elif stage == "create_menu":
                if not s._create_action.isEnabled() or not window.message_input.isVisible():
                    return
                assert window.message_input.text() == BODY and not provider.calls
                s._create_action.trigger()
                out["create_menu_used"] = True
                stage = "ready"
            elif stage == "ready":
                if not s.sending_ready or s._jobs:
                    return
                original = p.binding.selection.conversation.conversation_id
                expected, activation = original, window.chat_activation
                if mode == "create_draft":
                    assert out.get("create_menu_used")
                    stage = "usable"
                    return
                secondary = store.create_conversation(
                    CreateConversationCommand(store.store_id, SECOND, "test", 200)).future
                stage = "inject"
            elif stage == "inject":
                if not secondary.done():
                    return
                secondary.result()
                if mode.startswith("modal_"):
                    QInputDialog.getText = modal
                    root._selection_action.trigger()
                elif mode == "nested_home":
                    clear = window.clear_conversation
                    def changed():
                        state = clear()
                        if not fired:
                            fired.append(True)
                            window.clear_conversation = clear
                            def late_body():
                                if s.page == "home" and not out.get("late_body"):
                                    out["late_body"] = True
                                    window.message_input.setText(BODY)
                            window.chat_quiescence_changed.connect(late_body)
                            s.home()  # valid later intent cancels the unbound SECOND proposal
                            window.chat_quiescence_changed.disconnect(late_body)
                        return state
                    window.clear_conversation = changed
                    s.open_saved(ConversationRef(store.store_id, "test", SECOND))
                    window.clear_conversation = clear
                elif mode in ("preexisting_rebind", "preexisting_clear"):
                    fired.append(True)
                    if mode == "preexisting_rebind":
                        expected = SECOND
                        window.open_conversation(SECOND, character_id="test")
                    else:
                        window.clear_conversation()
                    window.message_input.setText(BODY)
                    s.home()  # entry reconciliation precedes this rejected new navigation
                elif mode == "clear_return":
                    clear = window.clear_conversation
                    def changed():
                        state = clear()
                        inject()
                        return state
                    window.clear_conversation = changed
                    s.home()
                    window.clear_conversation = clear
                else:
                    window.chat_quiescence_changed.connect(inject)
                    if mode == "late_final_characters":
                        s.character_selection()
                    else:
                        s.home()
                    window.chat_quiescence_changed.disconnect(inject)
                assert fired, "injection missed its callback boundary"
                if mode == "modal_absent":
                    assert window.message_input.text() == BODY and window.message_input.isVisible()
                    stage = "retry_original"
                    return
                assert_accessible()
                if mode in ("modal_revoke", "modal_revoke_bound"):
                    # User explicitly resumes exactly the retained Conversation.
                    s._resume_action.trigger()
                if closing:
                    assert not provider.calls and not rows()
                    finish()
                else:
                    stage = "usable"
            elif stage == "retry_original":
                if not s._resume_action.isEnabled():
                    return
                assert window.message_input.text() == BODY and window.message_input.isVisible()
                assert not s.sending_ready and not provider.calls
                s._resume_action.trigger()
                stage = "usable"
            elif stage == "usable":
                if not s.sending_ready or s._jobs:
                    return
                if mode == "modal_accepted" and p.core.observe().unresolved_logical_tickets:
                    return
                if mode not in ("modal_revoke", "modal_revoke_bound"):
                    assert_accessible()
                assert p.binding.selection is s._navigation.selection
                assert p.binding.selection.conversation.conversation_id == expected
                if mode not in ("modal_revoke", "modal_revoke_bound"):
                    assert window.chat_activation is activation, "same-Character Session was replaced"
                elif mode in ("modal_revoke", "modal_revoke_bound"):
                    assert window.chat_activation is not activation and window.chat_activation.has_authority
                if mode == "modal_during_recovery":
                    assert out.get("second_change"), "recovery history callback was not exercised"
                if ux.dialog is not None:
                    ux.continue_button.click()
                assert window.message_input.isEnabled() and window.send_button.isEnabled()
                assert window.message_input.text() == BODY
                # No navigation timer is allowed to submit the retained editor.
                assert not [row for row in rows() if row[2] == BODY]
                window.send_button.click()
                stage = "saved"
            elif stage == "saved":
                saved = rows()
                body_rows = [row for row in saved if row[2] == BODY]
                if not body_rows or body_rows[0][1] == "PENDING":
                    return
                assert body_rows == [(expected.value, "SUCCEEDED", BODY)], "wrong or duplicate save after recovery"
                if mode == "modal_accepted":
                    accepted_rows = [row for row in saved if row[2] == ACCEPTED]
                    if not accepted_rows or accepted_rows[0][1] == "PENDING":
                        return
                    assert len(accepted_rows) == 1 and accepted_rows[0][0] == original.value
                if p.core.observe().unresolved_logical_tickets:
                    return  # DB COMMIT alone is not Core receipt/retirement completion
                assert not p.core.observe().unresolved_logical_tickets
                assert window.message_input.text() == ""
                assert provider.calls
                out["sent"], out["saved_target"] = True, "secondary" if expected == SECOND else "original"
                finish()
            elif stage == "drain":
                if (s._jobs or not s.settings_worker.physically_closed
                        or not window._thread_pool.all_executions_completed()):
                    return
                p.bridge.advance()
                if p.core.observe().unresolved_logical_tickets:
                    return
                store.close()
                if not store.observe().physically_closed:
                    return
                timer.stop()
                app.exit(90 if out["errors"] else 0)
        except Exception:
            out["errors"].append(traceback.format_exc())
            finish(False)

    timer = QTimer(app)
    timer.setInterval(5)
    timer.timeout.connect(tick)
    timer.start()
    def watchdog():
        out["errors"].append("watchdog: " + stage)
        app.exit(91)
    QTimer.singleShot(18000, app, watchdog)
    result = app.exec()
    close._state = AppCloseState.QUIT_REQUESTED
    ux.detach()
    s.begin_shutdown()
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
