"""失敗注入/Qt寿命検証を親pytestから隔離する。強制teardownは検証専用。"""

import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event, get_ident
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main import compose_application, compose_persistent_application
from app.models.conversation_create import CreateConversationCommand
from app.models.conversation import ConversationId
from app.models.persistence import LogicalOutcome
from app.services import conversation_store as storage
from app.services.app_close_coordinator import AppCloseState
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.tts_service import TtsService
from app.services.user_settings import ConversationRef
from test_main import make_profile
from test_product_composition import CID, SECOND, Provider


def run(mode, directory, stop_ui=False):
    app = QApplication([])
    directory.mkdir(parents=True)
    release, entered = Event(), Event()
    terminal_release = Event()
    counts = {"initial": 0, "terminal": 0}
    arm = [False]

    def hook(event):
        for kind in counts:
            if event == ("before_initial_insert" if kind == "initial" else "before_terminal_update"):
                counts[kind] += 1
                if mode == f"retry_{kind}" and counts[kind] == 1 or mode == "retry_exhausted" and kind == "initial":
                    error = sqlite3.OperationalError("synthetic busy")
                    error.sqlite_errorcode = 5  # Python 3.10 lacks SQLITE_BUSY constant
                    raise error
                if mode == "failed_terminal" and kind == "terminal":
                    raise sqlite3.OperationalError("synthetic nonretryable failure")
            if event == f"before_{kind}_commit" and mode == f"unknown_{kind}":
                arm[0] = True
        if event == "before_terminal_commit" and mode in ("pending_terminal", "late_close"):
            entered.set()
            assert release.wait(12)
        if event == "before_terminal_commit" and mode == "held_draft":
            # Preserve the original pre-COMMIT inspection point across async
            # admission stages; no elapsed-time assumption or assertion change.
            assert terminal_release.wait(12)

    if mode.startswith("unknown_"):
        original_connect = storage._connect

        class Connection:
            def __init__(self, inner):
                self.inner = inner

            def __getattr__(self, name):
                return getattr(self.inner, name)

            def commit(self):
                self.inner.commit()
                if arm[0]:
                    arm[0] = False
                    raise sqlite3.OperationalError("synthetic COMMIT acknowledgement loss")

        storage._connect = lambda *args, **kwargs: Connection(original_connect(*args, **kwargs))

    store = ConversationStore(app_root=directory / "PuellaPartner", _test_hook=hook)
    tts = TtsService(output_dir=directory / "wav", parent=app)
    player = AudioPlayer(audio_output=QObject(), parent=app)
    provider = Provider()
    if mode == "held_draft":
        stream = provider.stream_snapshot_with_metrics
        def blocked(snapshot, **kwargs):
            entered.set()
            assert release.wait(12)
            return stream(snapshot, **kwargs)
        provider.stream_snapshot_with_metrics = blocked
    persistent = mode == "navigation"
    if persistent:
        graph = compose_persistent_application(app, make_profile(voice_enabled=False),
            persistence_store=store, settings_path=directory / "settings.ini",
            chat_service=provider, tts_service=tts, audio_player=player)
    else:
        assert store.start().result(5).ready
        for cid in (CID, SECOND):
            store.create_conversation(CreateConversationCommand(store.store_id, cid, "test", 100)).future.result(5)
        graph = compose_application(app, make_profile(voice_enabled=False), persistence_store=store,
            chat_service=provider, tts_service=tts, audio_player=player)
    window, close, sessions, orchestrator = graph
    p, root = window.persistence_product, window.product_composition
    ux = p.ux
    now = [0.0]
    if mode.startswith("retry_"):
        p.core._monotonic = lambda: now[0]  # injected test clock preserves production deadlines
    if not persistent:
        orchestrator.reactivate(sessions.resolve_activation(make_profile(voice_enabled=False)))
        window.open_conversation(CID, character_id="test")
    window.show()
    destroyed = []
    gui_thread = get_ident()
    for native in (window, ux, store._thread, close, root):
        native.destroyed.connect(lambda: destroyed.append(get_ident()))
    out = dict(checked=False, gui_ticks=0, quit_count=0, body_retained=False)
    real_quit = app.quit
    def quit_app():
        out["quit_count"] += 1
        assert root.qt_disposed and store.observe().physically_closed
        real_quit()
    app.quit = quit_app
    stage, intent, saved_count, held, draft = "starting", None, None, None, None
    failed = []
    done_tick = None
    idle_notifications = []
    idle_start = None

    def send(text):
        window.message_input.setText(text)
        window.send_current_message()
        # Keep exact canonical intent before its later editor clear/handoff.
        return p.editor._intent or p.admission.held.intent

    def rows():
        with sqlite3.connect(store.storage_location) as db:
            return db.execute("SELECT conversation_id, status, user_text, assistant_text FROM turns").fetchall()

    def assert_copy(*texts):
        ux.inspect()
        copied = []
        for index in range(ux.body_choice.count()):
            ux.body_choice.setCurrentIndex(index)
            ux.copy_button.click()
            copied.append(app.clipboard().text())
        assert all(text in copied for text in texts)
        assert not root.qt_disposed and isValid(window)
        out["body_retained"] = True

    def stop_without_resend():
        accepted = intent.receipt.accepted
        ticket = accepted.execution.ticket
        winner = p.core.inspect(ticket).semantic
        before = dict(counts), len(provider.calls)
        window.chat_panel.stop_button.click()
        window.chat_panel.stop_button.click()
        assert p.core.inspect(ticket).semantic is winner
        assert accepted.execution.ticket is ticket and accepted.binding.conversation.conversation_id == CID
        assert (counts, len(provider.calls)) == before
        assert not window.chat_panel.stop_button.isEnabled()
        out["stop_ui_contract"] = True

    def checked():
        nonlocal stage, done_tick
        out["checked"] = True
        stage = "teardown"
        done_tick = out["gui_ticks"]
        release.set()
        if isValid(window):
            p.bridge.begin_shutdown()
            tts.shutdown()
            player.shutdown()

    def tick():
        nonlocal stage, intent, saved_count, idle_start, held, draft
        if persistent and window.persistent_startup.page == "title":
            window.persistent_startup.title_screen.enter.click()
        out["gui_ticks"] += 1
        try:
            if stage == "starting":
                if persistent:
                    s = window.persistent_startup
                    if s.settings is None or s._start_result is None:
                        return
                    s.select_character(s.profiles["test"])
                    stage = "create_main"
                    return
                if p.binding.selection is None or not p.emergency.recovery_ready:
                    return
                if mode in ("draft_close", "observation_failure", "idle_close"):
                    window.message_input.setText("synthetic unsent raw body")
                    if mode == "observation_failure":
                        p.core.observe = lambda: (_ for _ in ()).throw(RuntimeError("synthetic observation loss"))
                    window.close()
                    dialog = ux.dialog
                    window.close()
                    assert ux.dialog is dialog and close.state is AppCloseState.RUNNING
                    assert not p.admission.observe().new_admission_closed
                    assert "synthetic unsent raw body" in ux.body_view.toPlainText()
                    ux.dialog.grab().save(str(directory / "warning.png"))
                    if mode == "observation_failure":
                        assert "保存結果を確認できません" in ux.detail.text()
                    ux.copy_button.click()
                    assert "synthetic unsent raw body" in app.clipboard().text()
                    if mode == "idle_close":
                        ux.begin_close_button.click()
                        out["body_retained"] = True
                        stage = "idle_close_wait"
                        return
                    ux.continue_button.click()
                    assert not ux.dialog.isVisible() and close.state is AppCloseState.RUNNING
                    assert window.message_input.isEnabled()
                    assert window.message_input.text() == "synthetic unsent raw body"
                    out["body_retained"] = True
                    checked()
                    return
                intent = send("synthetic exact user body")
                stage = "result"
                return
            if stage == "create_main":
                s = window.persistent_startup
                if s.page != "create_main":
                    return
                s.create_main()
                stage = "navigation_ready"
                return
            if stage == "navigation_ready":
                s = window.persistent_startup
                if not s.sending_ready:
                    return
                old_selection, old_activation = p.binding.selection, window.chat_activation
                window.message_input.setText("synthetic navigation draft")
                s.home()
                s.character_selection()
                s.select_character(s.profiles["test"])
                s.open_saved(ConversationRef(store.store_id, "test", SECOND))
                root._select_conversation()
                assert p.binding.selection is old_selection and window.chat_activation is old_activation
                assert s.sending_ready and ux.dialog.isVisible()
                assert "画面切替を止めました" in ux.detail.text()
                ux.continue_button.click()
                assert_copy("synthetic navigation draft")
                checked()
                return
            if stage == "held_admission":
                if held.receipt is None: return
                assert held.receipt.accepted is not None
                draft = send("synthetic unaccepted draft")
                stage = "draft_admission"
                return
            if stage == "draft_admission":
                if draft.receipt is None: return
                assert p.admission.draft is not None
                assert_copy("synthetic exact user body", "synthetic held body", "synthetic unaccepted draft")
                window.close()
                ux.continue_button.click()
                assert close.state is AppCloseState.RUNNING
                window.open_conversation(SECOND, character_id="test")  # exact primitive safety remains
                release.set()
                stage = "held_retention"
                terminal_release.set()
                return
            if stage == "result":
                if intent.receipt is None: return  # asynchronous exact inventory admission
                if mode in ("pending_terminal", "late_close"):
                    if not entered.is_set():
                        return
                    assert rows()[0][1] == "PENDING"
                    assert provider.result.reply in window.history_edit.toPlainText()
                    assert_copy("synthetic exact user body", provider.result.reply)
                    window.close()
                    dialog = ux.dialog
                    window.close()
                    assert ux.dialog is dialog and close.state is AppCloseState.RUNNING
                    ux.begin_close_button.click()
                    assert close.is_closing and not window.send_button.isEnabled()
                    assert "会話の再開はできません" in ux.detail.text()
                    if mode == "late_close":
                        window.message_input.setText("synthetic late value one")
                        window.message_input.setText("synthetic late value two")
                        window.message_input.clear()
                    release.set()
                    stage = "settle"
                    return
                if mode == "held_draft":
                    if not entered.is_set():
                        return
                    held = send("synthetic held body")
                    stage = "held_admission"
                    return
                snapshot = ux.snapshot()
                if mode.startswith("unknown_"):
                    if not snapshot.unknown:
                        return
                    # Incident may start AppClose before the UI probe sees its
                    # canonical UNKNOWN. Repeated user operations grant no write.
                    saved_count = dict(counts)
                    if stop_ui:
                        stop_without_resend()
                    assert_copy("synthetic exact user body")
                    if mode == "unknown_terminal":
                        assert provider.result.reply in ux.body_view.toPlainText()
                    assert not ux.save_retry_button.isVisible()
                    ux.retry()
                    window.close()
                    window.close()
                    assert "保存結果を確認できません" in ux.detail.text()
                    assert close.is_closing
                    stage = "unknown_wait"
                    return
                if mode == "failed_terminal":
                    if not snapshot.failed:
                        return
                    assert rows()[0][1] == "PENDING"
                    if stop_ui:
                        stop_without_resend()
                    assert_copy("synthetic exact user body", provider.result.reply)
                    assert "保存を完了できません" in ux.detail.text()
                    assert not ux.save_retry_button.isVisible()
                    window.close()
                    ux.continue_button.click()
                    assert close.state is AppCloseState.RUNNING and window.message_input.isEnabled()
                    saved_count = dict(counts)
                    ux.retry()
                    assert counts == saved_count
                    checked()
                    return
                if mode.startswith("retry_"):
                    if not snapshot.retry_pending:
                        return
                    ux.inspect()
                    assert ux.save_retry_button.isVisible()
                    saved_count = dict(counts)
                    ux.save_retry_button.click()
                    ux.save_retry_button.click()
                    assert counts == saved_count  # still before 100ms deadline
                    now[0] = 0.1
                    stage = "retry_settle"
                    return
                execution = intent.receipt.accepted.execution
                if execution is None or not execution.retired:
                    return
                assert not snapshot.needs_attention and rows()[0][1] == "SUCCEEDED"
                assert len(provider.calls) == 1 and len(rows()) == 1
                out["checked"] = True
                window.close()  # safe user close passes through to sole AppClose
                stage = "normal_close"
                return
            if stage == "settle":
                if rows()[0][1] != "SUCCEEDED":
                    return
                if mode == "late_close":
                    assert_copy("synthetic late value one", "synthetic late value two")
                    assert close.is_closing and not root.qt_disposed
                    assert "会話の再開はできません" in ux.detail.text()
                    checked()
                else:
                    out["checked"] = True
                return
            if stage == "retry_settle":
                kind = "terminal" if mode == "retry_terminal" else "initial"
                if counts[kind] < 2:
                    return
                if mode == "retry_exhausted":
                    if p.core.next_retry_at() is None:
                        return
                    now[0] = 0.6
                    stage = "exhausted"
                    return
                execution = intent.receipt.accepted.execution
                if execution is None or not execution.retired:
                    return
                assert counts[kind] == 2 and len(rows()) == len(provider.calls) == 1
                assert rows()[0][1] == "SUCCEEDED" and not ux.snapshot().needs_attention
                out["checked"] = True
                window.close()
                stage = "normal_close"
                return
            if stage == "exhausted":
                if counts["initial"] < 3 or not ux.snapshot().failed:
                    return
                assert not ux.snapshot().retry_pending and counts["initial"] == 3
                assert_copy("synthetic exact user body")
                assert not ux.save_retry_button.isVisible()
                ux.retry()
                assert counts["initial"] == 3 and not provider.calls
                checked()
                return
            if stage == "idle_close_wait":
                # Store return does not imply file worker / notification return.
                # Count stable idle polling only after the aggregate mechanical duties.
                if not store.observe().physically_closed or not p.emergency.settled:
                    return
                if idle_start is None:
                    ux.refresh()
                    idle_start = out["gui_ticks"]
                    def idle_notification():
                        frames = traceback.extract_stack()[-5:-1]
                        idle_notifications.append([(Path(f.filename).name, f.name, f.lineno) for f in frames])
                    window.chat_quiescence_changed.connect(idle_notification)
                elif out["gui_ticks"] - idle_start >= 100:
                    out["idle_notifications"] = idle_notifications
                    assert len(idle_notifications) < 3  # stable display polling is not owner progress
                    assert not root.qt_disposed and isValid(window) and close.is_closing
                    checked()
                return
            if stage == "unknown_wait":
                if not store.observe().physically_closed:
                    return
                assert counts == saved_count and not root.qt_disposed and out["quit_count"] == 0
                assert p.core.inspect(intent.receipt.accepted.execution.ticket).logical_outcome is LogicalOutcome.UNRESOLVED
                checked()
                return
            if stage == "held_retention":
                if (not p.admission.unsaved_owner.retained()
                        or not intent.receipt.accepted.execution.retired):
                    return
                assert_copy("synthetic held body", "synthetic unaccepted draft")
                assert len(rows()) == 1 and rows()[0][:2] == (CID.value, "CANCELLED")
                checked()
                return
            if stage == "teardown":
                if out["gui_ticks"] - done_tick < 5 or not window._thread_pool.all_executions_completed():
                    return
                close._state = AppCloseState.QUIT_REQUESTED  # test-only cancellation of driver
                ux.detach()
                p.bridge.use_shutdown_progress()
                if persistent:
                    window.persistent_startup.begin_shutdown()
                    if not window.persistent_startup.settings_worker.physically_closed:
                        return
                    window.persistent_startup._timer.stop()
                store.close()
                timer.stop()
                app.exit(0)  # test-only exit after physical duties, retained synthetic logical duties
        except Exception:
            failed.append(traceback.format_exc())
            release.set()
            terminal_release.set()
            app.exit(91)

    timer = QTimer(app)
    timer.setInterval(5)
    timer.timeout.connect(tick)
    timer.start()
    def watchdog():
        out["watchdog"] = stage
        out["diagnostic"] = dict(phase=store.phase.value,
            admission=p.admission.observe().__dict__ if hasattr(p.admission.observe(), "__dict__") else str(p.admission.observe()),
            core=str(p.core.observe()), adapter=str(p.adapter.observe_shutdown()),
            ticket=str(p.core.inspect(intent.receipt.accepted.execution.ticket)) if intent is not None
                and intent.receipt is not None and intent.receipt.accepted is not None
                and intent.receipt.accepted.execution is not None else None)
        release.set()
        app.exit(92)
    QTimer.singleShot(18000, app, watchdog)
    result = app.exec()
    release.set()
    terminal_release.set()
    out["qt_disposed"] = root.qt_disposed
    out["storage_closed"] = store.observe().physically_closed
    out["destroyed_on_owner_thread"] = bool(destroyed) and set(destroyed) == {gui_thread}
    out["counts"] = counts
    out["failed"] = failed
    if failed:
        print(json.dumps(dict(stage=stage, failed=failed)), flush=True)
    # Explicit owner-thread synthetic teardown; never a product discard path.
    if isValid(window):
        close._state = AppCloseState.QUIT_REQUESTED
        ux.detach()
        store.close()
        for native in (window, orchestrator, sessions, tts, player, window.activation_coordinator, close, root):
            if isValid(native):
                native.deleteLater()
                QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)
        if store.observe().physically_closed and not store.observe().pending_private_retention:
            store.dispose_qt_resources()
    print(json.dumps(out))  # body-free facts only
    return result


if __name__ == "__main__":
    sys.exit(run(sys.argv[1], Path(sys.argv[2]), stop_ui="stop_ui" in sys.argv[3:]))
