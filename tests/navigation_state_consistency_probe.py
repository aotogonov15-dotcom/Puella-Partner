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


def run(mode, directory, *, failure=None):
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
    closing = mode in ("final_close", "modal_close", "read_close")
    read_futures = []
    read_calls = []
    if failure is not None:
        failure.bind(window, store, out, release)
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
        if mode in ("recovery_rebind", "view_aba", "recovery_home", "recovery_characters") and s.page != "home":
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
        publish = p.admission._publish
        if mode == "modal_accepted":
            def observe_acceptance(*args, **kwargs):
                receipt = publish(*args, **kwargs)
                if receipt.accepted is not None and receipt.intent.submission.user_text == ACCEPTED:
                    # Same pre-preparation custody assertion at the canonical
                    # publication point, before async progress can transfer it.
                    assert any(intent.receipt is receipt and intent.receipt.accepted is not None
                               for intent in p.admission.protected_inputs())
                    out["accepted_owned"] = True
                return receipt
            p.admission._publish = observe_acceptance

        def callback():
            nonlocal expected
            if not fired:
                fired.append(True)
            if mode == "modal_accepted":
                if not out.get("accepted_started"):
                    window.message_input.setText(ACCEPTED)
                    window.send_current_message()
                    out["accepted_started"] = True
                if not out.get("accepted_owned"):
                    QTimer.singleShot(0, dialog, callback)
                    return  # exact canonical asynchronous Input acceptance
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
            if closing and mode != "read_close":
                close.request_close()
            if mode == "modal_nested":
                root._selection_action.trigger()
            if mode.startswith("modal_cancel"):
                dialog.reject()
            else:
                dialog.accept()

        QTimer.singleShot(0, dialog, callback)
        result = dialog.exec()  # actual nested Qt event loop
        p.admission._publish = publish
        text = dialog.textValue()
        dialog.deleteLater()
        return text, result == QDialog.DialogCode.Accepted

    def install_read_fault():
        read = store.read_product_history
        observed_hook = store._hook
        def observe_read(name):
            if name == "before_product_read":
                out["physical_reads"] = out.get("physical_reads", 0) + 1
            return observed_hook(name)
        store._hook = observe_read
        def fault(*args, **kwargs):
            nonlocal expected
            submission = kwargs.get("submission")
            read_calls.append((args[0], submission))
            if out.get("read_fault"):
                return read(*args, **kwargs)
            out["read_fault"] = True
            if mode in ("read_raise", "read_retry_rebind", "read_retry_action_rebind"):
                raise RuntimeError("synthetic pre-admission failure")
            if mode == "read_future_fail":
                submission.future.set_exception(RuntimeError("synthetic definite read rejection"))
                return submission.future
            if mode == "read_queue_loss":
                queue = store._thread.commands
                put = queue.put
                def lost(job, *a, **k):
                    put(job, *a, **k)
                    raise RuntimeError("synthetic queue admission return loss")
                queue.put = lost
                try:
                    return read(*args, **kwargs)
                finally:
                    queue.put = put
            if mode in ("read_stale_before", "read_close"):
                release.clear()
                hook = store._hook
                def gate(name):
                    if name == "before_product_read" and not out.get("gate_entered"):
                        out["gate_entered"] = True
                        assert release.wait(12)
                    return hook(name)
                store._hook = gate
            future = read(*args, **kwargs)
            read_futures.append(future)
            if mode == "read_join":
                assert read(*args, **kwargs) is future
            if mode == "read_return_loss":
                assert submission.accepted and submission.future is future
                raise RuntimeError("synthetic accepted history return loss")
            if mode == "read_stale_after":
                dialog = QDialog(window)
                timer = QTimer(dialog)
                def done():
                    nonlocal expected
                    if not future.done():
                        return
                    future.result()
                    expected = SECOND
                    window.open_conversation(SECOND, character_id="test")
                    timer.stop()
                    dialog.accept()
                timer.timeout.connect(done)
                timer.start(0)
                dialog.exec()  # result done, still inside the original read return
                dialog.deleteLater()
            elif mode == "read_stale_before":
                expected = SECOND
                window.open_conversation(SECOND, character_id="test")
                release.set()
            elif mode == "read_close":
                close.request_close()
                assert not s.sending_ready
                assert submission.accepted and not future.done()
                before_count = len(read_calls)
                s.resume_conversation()
                s.home()
                assert len(read_calls) == before_count, "shutdown admitted another display read"
                out["close_waited_for_read"] = not store.observe().physically_closed
                release.set()
            return future
        store.read_product_history = fault

    def recovery_view_change(index):
        nonlocal expected
        if (not s._reconciling or s.stack.currentWidget() is not s.chat_page
                or out.get("recovery_callback")):
            return
        out["recovery_callback"] = True
        assert not s.sending_ready, "send admitted during a view effect"
        window.send_current_message()  # entry gate, even if QPushButton was stale
        assert not provider.calls and not rows(), "transition callback sent a body"
        if mode in ("recovery_home", "recovery_characters"):
            window.message_input.clear()
            if mode == "recovery_home":
                s.home()
            else:
                s.character_selection()
            out["nested_page"] = s.page
        else:
            expected = SECOND
            installed = window.open_conversation(SECOND, character_id="test")
            assert p.binding.navigation_identity.load is installed
            if mode == "view_aba":
                expected = original
                window.open_conversation(original, character_id="test")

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
        if s.page == "title":
            s.title_screen.enter.click()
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
                if failure is not None:
                    failure.install(original)
                    QInputDialog.getText = modal
                    root._selection_action.trigger()
                    stage = "failure_retry"
                    return
                elif mode.startswith("read_"):
                    install_read_fault()
                    QInputDialog.getText = modal
                    root._selection_action.trigger()
                    if mode in ("read_raise", "read_future_fail", "read_retry_rebind", "read_retry_action_rebind"):
                        stage = "read_retry"
                        return
                    if mode == "read_close":
                        stage = "read_closing"
                        return
                elif mode in ("recovery_rebind", "view_aba", "recovery_home", "recovery_characters"):
                    s.stack.currentChanged.connect(recovery_view_change)
                    window.chat_quiescence_changed.connect(inject)
                    s.home()
                    window.chat_quiescence_changed.disconnect(inject)
                    assert out.get("recovery_callback")
                    if mode in ("recovery_home", "recovery_characters"):
                        assert s.page == out["nested_page"]
                        assert not window.message_input.text() and not provider.calls
                        finish()
                        return
                elif mode in ("cleanup_rebind", "open_cleanup_rebind"):
                    changed = p.bridge.selection_changed
                    def cleanup(*args, **kwargs):
                        nonlocal expected
                        result = changed(*args, **kwargs)
                        if not fired:
                            fired.append(True)
                            p.bridge.selection_changed = changed
                            expected = SECOND
                            window.open_conversation(SECOND, character_id="test")
                            window.message_input.setText(BODY)
                        return result
                    p.bridge.selection_changed = cleanup
                    if mode == "cleanup_rebind":
                        s.home()
                    else:
                        try:
                            window.open_conversation(original, character_id="test")
                        except ValueError:
                            out["old_open_rejected"] = True
                        s.reconcile_navigation()
                        assert out.get("old_open_rejected")
                    p.bridge.selection_changed = changed
                elif mode.startswith("modal_"):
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
            elif stage == "failure_retry":
                if not failure.advance():
                    return
                expected = failure.expected
                if failure.closed:
                    assert not s.sending_ready and not provider.calls and not rows()
                    finish()
                else:
                    stage = "usable"
            elif stage == "read_closing":
                if not close.is_closing:
                    return
                assert out.get("close_waited_for_read")
                assert window.message_input.text() == BODY and window.message_input.isVisible()
                assert not s.sending_ready and not provider.calls and not rows()
                finish()
            elif stage == "read_retry":
                if not s._resume_action.isEnabled() or s._jobs:
                    return
                assert s._navigation.stage == "read_failed" and not s.sending_ready
                assert window.message_input.text() == BODY and not provider.calls and not rows()
                assert len(read_calls) == 1 and not read_calls[0][1].accepted
                if mode == "read_retry_rebind":
                    old = s._read_job
                    def reenter(kind, nav, read):
                        nonlocal expected
                        result = old(kind, nav, read)
                        if not out.get("retry_rebound"):
                            out["retry_rebound"] = True
                            expected = SECOND
                            window.open_conversation(SECOND, character_id="test")
                        return result
                    s._read_job = reenter
                elif mode == "read_retry_action_rebind":
                    def action_changed():
                        nonlocal expected
                        if not s._resume_action.isEnabled() and not out.get("action_rebound"):
                            out["action_rebound"] = True
                            expected = SECOND
                            window.open_conversation(SECOND, character_id="test")
                    s._resume_action.changed.connect(action_changed)
                s._resume_action.trigger()
                out["explicit_retry"] = True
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
                if mode == "modal_accepted" and not window._thread_pool.all_executions_completed():
                    return  # the cancelled original may never have entered provider
                if mode not in ("modal_revoke", "modal_revoke_bound"):
                    assert_accessible()
                assert p.binding.selection is s._navigation.selection
                assert p.binding.selection.conversation.conversation_id == expected
                if mode not in ("modal_revoke", "modal_revoke_bound") and not (failure and failure.reactivated):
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
                if mode == "send_capture_view" and not out.get("capture_tested"):
                    capture = p.editor._capture
                    def switch_view(*args):
                        intent = capture(*args)
                        s.stack.setCurrentWidget(s.panel)
                        s.stack.setCurrentWidget(s.chat_page)
                        return intent
                    p.editor._capture = switch_view
                    window.send_current_message()
                    p.editor._capture = capture
                    assert not rows() and not provider.calls
                    assert window.message_input.text() == BODY and not s.sending_ready
                    out["capture_tested"] = True
                    s.reconcile_navigation()
                    return
                out["provider_calls_before_send"] = len(provider.calls)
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
                assert len(provider.calls) == out["provider_calls_before_send"] + 1
                out["provider_calls"] = len(provider.calls)
                assert len(saved) == (2 if mode == "modal_accepted" else 1)
                assert s.settings.last_conversation.conversation_id == expected
                if failure is not None:
                    failure.verify_saved()
                if mode.startswith("read_"):
                    assert all(future.done() for future in read_futures)
                    assert len(read_calls) == (3 if mode == "read_retry_rebind" else
                        2 if mode in ("read_raise", "read_future_fail", "read_stale_before", "read_stale_after", "read_retry_action_rebind") else 1)
                    assert len({submission.read_id for _, submission in read_calls}) == len(read_calls)
                    assert out["physical_reads"] == sum(submission.accepted for _, submission in read_calls)
                    out["read_count"] = len(read_calls)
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
