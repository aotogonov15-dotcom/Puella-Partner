"""実app.exec()の隔離回帰。合成本文、mock provider、temporary SQLiteのみ。"""

import json
import os
import sys
import sqlite3
import gc
import weakref
from pathlib import Path
from threading import get_ident

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QTimer
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from shiboken6 import isValid

from app.main import compose_application
from app.models.conversation_create import CreateConversationCommand
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.tts_service import TtsService
from test_main import make_profile
from test_product_composition import CID, Provider


def run(mode, target_name, directory):
    app = QApplication([])
    directory.mkdir(parents=True)
    store = ConversationStore(app_root=directory / "PuellaPartner")
    assert store.start().result(5).ready
    store.create_conversation(CreateConversationCommand(store.store_id, CID, "test", 100)).future.result(5)
    tts = TtsService(output_dir=directory / "wav", parent=app)
    player = AudioPlayer(audio_output=QObject(), parent=app)
    provider = Provider()
    window, close, sessions, orchestrator = compose_application(
        app, make_profile(voice_enabled=False), persistence_store=store,
        chat_service=provider, tts_service=tts, audio_player=player,
    )
    root, p = window.product_composition, window.persistence_product
    orchestrator.reactivate(sessions.resolve_activation(make_profile(voice_enabled=False)))
    assert window.chat_activation is not None
    targets = dict(window=window, storage=store._thread, tts=tts, player=player,
                   sessions=sessions, orchestrator=orchestrator,
                   activation=window.activation_coordinator, close=close, root=root)
    controls = {name: native for name, native in targets.items() if name not in ("window", "storage")}
    destroyed = []
    for name, native in targets.items():
        native.destroyed.connect(lambda _object=None, name=name: destroyed.append((name, get_ident())))
    out = {"mode": mode, "target": target_name, "owner_thread": get_ident()}
    if mode == "delayed_driver_after_native_disposal":
        real_quit = app.quit
        app.quit = lambda: None  # keep this test loop alive past the queued diagnostic
        diagnostic = close._on_blocked_diagnostic_timeout
        def later_diagnostic():
            diagnostic()
            out["delayed_callback_ran"] = True
            out["driver_native_destroyed_at_callback"] = not isValid(close)
        close._qt_schedule_later(350, later_diagnostic)
        # Also exercise the QObject bound callback, as production scheduling does.
        close._qt_schedule_later(350, diagnostic)
        class CallbackOwner(QObject):
            def callback(self):
                out["callback_custody_ran"] = self.custody
        callback_owner = CallbackOwner()
        callback_owner.custody = True
        held_callback = weakref.ref(callback_owner)
        close._qt_schedule_later(350, callback_owner.callback)
        callback_owner.deleteLater()
        QCoreApplication.sendPostedEvents(callback_owner, QEvent.Type.DeferredDelete)
        del callback_owner
        gc.collect()
        out["scheduled_callback_owner_retained"] = held_callback() is not None
        QTimer.singleShot(500, app, real_quit)
    about = []
    app.aboutToQuit.connect(lambda: about.append({name: isValid(native) for name, native in targets.items()}))
    failed, recovering, nested = [], [], []
    original_delete = root._delete
    target = targets[target_name]

    def delete(native):
        if native is target:
            if mode == "reenter" and not nested:
                nested.append(root.finalize_qt(close._persistence_quit_still_ready))
                close.request_close()
            elif mode in ("false_before", "raise_before", "true_without_delete") and not recovering:
                failed.append(True)
                if mode == "raise_before":
                    raise RuntimeError("synthetic pre-disposal exception")
                return mode == "true_without_delete"
            elif mode in ("raise_after", "false_after") and not failed:
                result = original_delete(native)
                failed.append(True)
                if mode == "raise_after":
                    raise RuntimeError("synthetic disposal return loss")
                return False
        return original_delete(native)

    root._delete = delete
    if mode == "finalizer_return_loss":
        original_finalize = close._finalize_qt

        def finalize(ready):
            result = original_finalize(ready)
            if result and not failed:
                failed.append(True)
                raise RuntimeError("synthetic complete-finalizer return loss")
            return result

        close._finalize_qt = finalize
    if mode == "late_body":
        window.destroyed.connect(lambda: window.message_input.setText("synthetic late retained body"))
    if mode == "late_control_body":
        def retain_late_control_body():
            # A fault callback publishes a new private editor obligation after
            # view destruction; its Python custody must still veto quit.
            p.editor._late_shutdown_values.append((0, "synthetic late control value"))
        target.destroyed.connect(retain_late_control_body)
    if mode == "shutdown_callback_reentry":
        def close_inside_shutdown_callback():
            close.request_close()
            QTest.qWait(150)  # real nested Qt delivery while TTS's emit frame owns the callback
            out["controls_retained_in_callback"] = all(isValid(native) for native in controls.values())
            out["quit_deferred_in_callback"] = not about
        tts.shutdown_finished.connect(close_inside_shutdown_callback)

    def recover():
        if mode not in ("false_before", "raise_before", "true_without_delete"):
            return
        out["retained_before_recovery"] = bool(failed and isValid(target) and not about)
        out["driver_retained"] = close._finalize_qt is not None
        recovering.append(True)
        close.schedule_reevaluation()

    # These sentinels are test-only; production has no bounded exit/discard.
    QTimer.singleShot(250, app, recover)

    def watchdog():
        out["watchdog"] = True
        out["blocked"] = close.state.value == "blocked" and "chat" in close.blocking_owners
        out["late_retained"] = bool(p.editor._late_shutdown_values)
        out["controls_retained"] = all(isValid(native) for native in controls.values())
        out["driver_retained"] = (close._finalize_qt is not None and root.persistence.editor is p.editor
                                  and isValid(app))
        app.exit(93)

    close._blocked_diagnostic_ms = 30
    QTimer.singleShot(2200, app, watchdog)
    if mode == "unselected_retry":
        def retry_when_selected():
            if p.binding.selection is None:
                QTimer.singleShot(5, app, retry_when_selected)
                return
            revision = window.chat_panel.input_revision
            selection = p.binding.selection
            window.send_current_message()
            intent = p.editor._intent or p.admission.held.intent
            out["current_target"] = intent.selection is selection
            out["same_revision"] = intent.submission.input_revision == revision

            def finish_when_saved():
                if intent.receipt is None:
                    QTimer.singleShot(5, app, finish_when_saved)
                    return
                out["accepted"] = intent.receipt.disposition.value
                accepted = intent.receipt.accepted
                if accepted is None or accepted.execution is None or not accepted.execution.retired:
                    QTimer.singleShot(5, app, finish_when_saved)
                    return
                out["provider_calls"] = len(provider.calls)
                close.request_close()

            finish_when_saved()

        def first_unselected_send():
            window.message_input.setText("synthetic unselected retry")
            window.send_current_message()
            out["first"] = p.editor._intent.receipt.disposition.value
            window.open_conversation(CID, character_id="test")
            retry_when_selected()

        QTimer.singleShot(0, app, first_unselected_send)
    elif mode == "shutdown_callback_reentry":
        QTimer.singleShot(0, app, tts.shutdown)
    else:
        QTimer.singleShot(0, app, close.request_close)
    out["event_loop_return"] = app.exec()
    out.update(valid={name: isValid(native) for name, native in targets.items()}, about=about,
               destroyed=destroyed, failures=len(failed), nested=nested,
               qt_disposed=root.qt_disposed, storage_closed=store.observe().physically_closed)
    if mode == "unselected_retry":
        with sqlite3.connect(directory / "PuellaPartner/conversations/conversations.sqlite3") as db:
            out["saved_turns"] = db.execute("SELECT count(*) FROM turns WHERE status='SUCCEEDED'").fetchone()[0]
    print(json.dumps(out), flush=True)


if __name__ == "__main__":
    run(sys.argv[1], sys.argv[2], Path(sys.argv[3]))
