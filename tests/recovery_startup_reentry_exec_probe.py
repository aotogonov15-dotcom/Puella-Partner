"""Dedicated synthetic Recovery→send→AppClose through QApplication.exec()."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import traceback

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QApplication
from app.main import compose_persistent_application
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.tts_service import TtsService
from test_main import make_profile
from test_product_composition import Provider
from test_recovery_completion import backend, publish, run, A, CID, TID
from test_recovery_p1 import alias


def main(mode, directory):
    directory.mkdir()
    app = QApplication([])
    seed = backend.__wrapped__(directory)
    env = next(seed)
    env.initial_write()
    if mode == "restore":
        publish(env)
    else:
        path = env.files.publish(env.session, 1, [env.entry, alias(env)])
        refs = [(str(path), value) for value in (env.entry, alias(env))]
        assert all(state == "ABANDON_AUTHORIZED" for _, _, state in run(env, refs, A.ABANDON))
    env.store.close()
    assert env.store.observe().physically_closed
    store = ConversationStore(app_root=env.root)
    provider = Provider()
    tts = TtsService(output_dir=directory / "wav", parent=app)
    output = QObject()
    player = AudioPlayer(audio_output=output, parent=app)
    output.setParent(player)
    window, close, sessions, orchestrator = compose_persistent_application(
        app, make_profile(voice_enabled=False), persistence_store=store,
        settings_path=directory / "settings.ini", chat_service=provider,
        tts_service=tts, audio_player=player)
    startup, product = window.persistent_startup, window.persistence_product
    root, emergency = window.product_composition, product.emergency
    phase, errors, observed = ["start"], [], {}
    timer = QTimer(app)
    timer.setInterval(5)
    def tick():
        try:
            if phase[0] == "start":
                if startup._start_result is None or startup.settings is None or not emergency.settled:
                    return
                assert not provider.calls and not startup.sending_ready
                phase[0] = "recover"
                if mode == "restore": assert emergency.restore_recovery()
            if phase[0] == "recover":
                if not emergency.recovery_ready or not emergency.settled:
                    return
                assert emergency.open_original()
                phase[0] = "open"
            if phase[0] == "open":
                if not startup.sending_ready:
                    return
                assert product.binding.selection.conversation.conversation_id == CID
                assert env.initial.user_text in window.history_edit.toPlainText()
                assert not provider.calls
                observed["history_reopened_without_provider"] = True
                phase[0] = "send"
                window.message_input.setText("synthetic next explicit turn")
                window.send_current_message()
            if phase[0] == "send":
                if (len(provider.calls) != 1 or product.adapter.observe_shutdown().progress_pending
                        or product.core.observe().unresolved_logical_tickets):
                    return
                context = provider.calls[0]
                assert context.current_user_text == "synthetic next explicit turn"
                if mode == "restore":
                    assert context.historical_pairs[0].user_text == env.initial.user_text
                    assert context.historical_pairs[0].assistant_text == env.terminal.assistant_text
                else:
                    assert context.historical_pairs == ()
                with sqlite3.connect(store.storage_location) as db:
                    rows = db.execute("SELECT turn_id,turn_seq,status,conversation_id FROM turns ORDER BY turn_seq").fetchall()
                assert rows[0] == (TID.value, 1, "SUCCEEDED" if mode == "restore" else "INTERRUPTED", CID.value)
                assert rows[1][1:] == (2, "SUCCEEDED", CID.value) and len(rows) == 2
                observed["original_id_seq_and_continuation"] = True
                phase[0] = "close"
                close.request_close()
        except BaseException:
            errors.append(traceback.format_exc())
            phase[0] = "failed"
            window.message_input.clear()  # this probe owns only synthetic input
            close.request_close()
    timer.timeout.connect(tick)
    window.show()
    timer.start()
    result = app.exec()
    timer.stop()
    try:
        assert not errors, "\n".join(errors)
        assert result == 0 and phase[0] == "close" and root.qt_disposed
        assert product.settings_physically_closed and emergency.settled
        assert product.adapter.observe_shutdown().settled
        assert all(owner.observe().physically_closed for owner in product.core.storage_owners())
        assert all(job.physically_returned for job in product.shutdown._jobs.values())
        print(json.dumps(dict(pid=os.getpid(), mode=mode, event_loop_returned=True,
            native_disposed=root.qt_disposed, store_closed=store.observe().physically_closed,
            settings_closed=product.settings_physically_closed, file_settled=emergency.settled,
            provider_calls=len(provider.calls), **observed)))
    finally:
        seed.close()


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
