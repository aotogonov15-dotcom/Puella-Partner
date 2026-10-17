"""Synthetic crash injection is explicit; only normal/restart assert safe quit."""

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

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QApplication, QFileDialog
from shiboken6 import isValid
from app.main import compose_application, compose_persistent_application
from app.models.conversation_create import CreateConversationCommand
from app.services import conversation_store as storage
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.emergency_files import EmergencyFiles
from app.services.tts_service import TtsService
from test_main import make_profile
from test_product_composition import CID, SECOND, Provider

TEXT = "synthetic original\r\n\u00a0\u2028\u2029\t本文\n\n"


def run(mode, directory):
    directory.mkdir(exist_ok=True, parents=True)
    app = QApplication([])
    gate = Event()
    published = Event()
    counters = dict(initial=0, terminal=0, workers=0)
    unknown_arm = [False]
    def storage_hook(event):
        if event == "before_initial_insert":
            counters["initial"] += 1
        if event == "before_terminal_update":
            counters["terminal"] += 1
            if mode in ("failed", "switch"):
                raise sqlite3.OperationalError("synthetic write failure")
        if event == "before_terminal_commit" and mode == "unknown":
            unknown_arm[0] = True
    if mode == "unknown":
        connect = storage._connect
        class Connection:
            def __init__(self, inner): self.inner = inner
            def __getattr__(self, name): return getattr(self.inner, name)
            def commit(self):
                self.inner.commit()
                if unknown_arm[0]:
                    unknown_arm[0] = False
                    raise sqlite3.OperationalError("synthetic COMMIT receipt loss")
        storage._connect = lambda *args, **kwargs: Connection(connect(*args, **kwargs))
    if mode in ("backup_denied", "backup_full", "backup_close_race", "cancelled_cleanup_failed"):
        original = EmergencyFiles.publish
        def publish(files, *args):
            counters["workers"] += 1
            if mode in ("backup_denied", "backup_full", "cancelled_cleanup_failed"):
                raise OSError(13 if mode == "backup_denied" else 28, "synthetic write failure")
            if not published.is_set():
                published.set()
                assert gate.wait(10)
            return original(files, *args)
        EmergencyFiles.publish = publish
    store = ConversationStore(app_root=directory / "PuellaPartner", _test_hook=storage_hook)
    tts = TtsService(output_dir=directory / "wav", parent=app)
    player = AudioPlayer(audio_output=QObject(), parent=app)
    provider = Provider()
    if mode == "restart":
        graph = compose_persistent_application(app, make_profile(voice_enabled=False), persistence_store=store,
            settings_path=directory / "settings.ini", chat_service=provider, tts_service=tts, audio_player=player)
    else:
        assert store.start().result(5).ready
        for cid in (CID, SECOND):
            store.create_conversation(CreateConversationCommand(store.store_id, cid, "test", 100)).future.result(5)
        graph = compose_application(app, make_profile(voice_enabled=False), persistence_store=store,
            chat_service=provider, tts_service=tts, audio_player=player)
    window, close, sessions, orchestrator = graph
    p, root = window.persistence_product, window.product_composition
    emergency, ux = p.emergency, p.ux
    if mode in ("cancelled_cleanup", "cancelled_cleanup_failed"):
        store._thread.destroyed.connect(lambda: window.message_input.setText(TEXT))
    if mode != "restart":
        orchestrator.reactivate(sessions.resolve_activation(make_profile(voice_enabled=False)))
        window.open_conversation(CID, character_id="test")
    window.show()
    out = dict(gui_ticks=0, quit_called=False, safe_quit=False)
    main_thread = get_ident()
    destroyed = []
    for native in (window, emergency, ux, store._thread):
        native.destroyed.connect(lambda: destroyed.append(get_ident()))
    real_quit = app.quit
    def quit_app():
        out["quit_called"] = True
        out["qt_disposed"] = root.qt_disposed
        out["storage_physically_closed"] = store.observe().physically_closed
        out["emergency_settled"] = emergency.settled
        out["safe_quit"] = out["qt_disposed"] and out["storage_physically_closed"] and out["emergency_settled"]
        out["owner_thread_cleanup"] = bool(destroyed) and set(destroyed) == {main_thread}
        out["destroyed_count"] = len(destroyed)
        out["destroyed_off_owner_count"] = sum(thread != main_thread for thread in destroyed)
        real_quit()
    app.quit = quit_app
    stage = "start"
    db_before = None
    target = directory / ("restart-recovered.txt" if mode == "restart" else "recovered.txt")
    QFileDialog.getSaveFileName = lambda *args, **kwargs: (str(target), "Text")
    def rows():
        with sqlite3.connect(directory / "PuellaPartner/conversations/conversations.sqlite3") as db:
            return db.execute("SELECT * FROM turns ORDER BY turn_seq").fetchall()
    def crash_test_done():
        print(json.dumps(out), flush=True)
        # Fault simulation: never a product cleanup/discard or safe-quit claim.
        os._exit(0)
    def tick():
        nonlocal stage, db_before
        out["gui_ticks"] += 1
        try:
            if mode == "restart":
                if stage == "start" and emergency.recovery:
                    assert emergency.recovery_dialog.isVisible()
                    out["offered"] = True
                    entries = [e for _path, snap in emergency.recovery for e in snap["entries"]]
                    out["identity_preserved"] = all(e["target"]["conversation"] == CID.value for e in entries)
                    assert any(e["user"] == TEXT for e in entries)
                    db_before = rows()
                    assert not emergency.recovery_ready
                    emergency.compare_recovery()
                    emergency.inspect_recovery()
                    ux._select_body(next(i for i,b in enumerate(ux._dialog_bodies) if b.text == TEXT))
                    ux.export_displayed()
                    stage = "export_restart"
                elif stage == "export_restart" and target.exists() and not ux._exporting and emergency.comparison_results and emergency.settled:
                    out["comparisons"] = emergency.comparison_results
                    assert emergency.recovery_ready == all(code == "ALREADY_SAVED" for code in emergency.comparison_results)
                    out["export_exact"] = target.read_bytes() == TEXT.encode("utf-8")
                    out["db_unchanged"] = rows() == db_before
                    window.request_safe_close()
                    stage = "quit"
                return
            if stage == "start" and p.binding.selection is not None and emergency.settled:
                if mode in ("cancelled_cleanup", "cancelled_cleanup_failed"):
                    close.request_close()
                    stage = "cancelled_cleanup"
                    return
                window.message_input.setText(TEXT)
                if mode in ("failed", "unknown", "switch", "normal"):
                    window.send_current_message()
                stage = "backup"
            elif stage == "cancelled_cleanup":
                failure = mode == "cancelled_cleanup_failed"
                if p.editor._text != TEXT or not emergency.settled or emergency.status != ("failed" if failure else "saved"):
                    return
                assert isValid(window) and not out["quit_called"] and not emergency._detached
                assert store.observe().physically_closed and p.admission.observe().new_admission_closed
                assert p.emergency is emergency and not ux._detached
                out["backup_failed"], out["backup_verified"] = failure, not failure
                if not failure:
                    assert EmergencyFiles(emergency._files_root).read(emergency.last_file)["entries"][0]["user"] == TEXT
                ux.inspect()
                ux._select_body(next(i for i,b in enumerate(ux._dialog_bodies) if b.text == TEXT))
                ux.copy_displayed()
                out["copy_exact"] = bytes(app.clipboard().mimeData().data("application/x-puella-body-utf8")) == TEXT.encode("utf-8")
                out["warning"] = "確認できません" in ux.detail.text() if failure else "通常DBへの保存完了とは異なります" in ux.detail.text()
                ux.export_displayed()
                stage = "cancelled_export"
            elif stage == "cancelled_export" and target.exists() and not ux._exporting and emergency.settled:
                out["export_exact"] = target.read_bytes() == TEXT.encode("utf-8")
                out["body_retained"] = any(b.text == TEXT for b in ux.snapshot().bodies)
                out["storage_closed"] = store.observe().physically_closed
                out["same_owner"] = p.emergency is emergency and not emergency._detached
                assert isValid(window) and not out["quit_called"] and out["storage_closed"]
                crash_test_done()  # BLOCKED test-process end, never a safe-close claim
            elif stage == "backup":
                bodies = p.core.retained_bodies()
                if mode == "switch" and bodies:
                    window.open_conversation(SECOND, character_id="test")
                    stage = "switched"
                elif mode == "normal" and not bodies and not p.core.observe().unresolved_logical_tickets and not p.editor.retained_values():
                    emergency.capture(urgent=True)
                    stage = "normal_backup"
                elif mode == "backup_close_race" and published.is_set():
                    window.request_safe_close()
                    window.request_safe_close()
                    assert not close.is_closing
                    assert not emergency.settled
                    window.message_input.setText(TEXT + "later")
                    window.message_input.setText(TEXT)
                    emergency.capture(urgent=True)
                    gate.set()
                    stage = "check_backup"
                elif mode not in ("switch", "normal", "backup_close_race"):
                    if mode in ("failed", "unknown") and not any(b.save_failed or b.result_unknown for b in bodies):
                        return
                    stage = "check_backup"
            elif stage == "switched":
                if any(b.save_failed for b in p.core.retained_bodies()):
                    stage = "check_backup"
            elif (stage == "normal_backup" and emergency.settled and emergency.status == "saved"
                  and not ux.snapshot().needs_attention):
                out["empty_checkpoint"] = EmergencyFiles(emergency._files_root).read(emergency.last_file)["entries"] == []
                window.request_safe_close()
                stage = "quit"
            elif stage == "check_backup":
                failure = mode in ("backup_denied", "backup_full")
                if emergency.status != ("failed" if failure else "saved") or not emergency.settled:
                    return
                out["backup_failed"] = failure
                out["backup_verified"] = not failure
                out["serial_workers"] = emergency._worker is None
                if not failure:
                    saved = EmergencyFiles(emergency._files_root).read(emergency.last_file)
                    assert any(e["user"] == TEXT for e in saved["entries"])
                    assert all(e["target"]["conversation"] == CID.value for e in saved["entries"])
                window.request_safe_close()
                window.request_safe_close()
                assert not close.is_closing or mode == "unknown"
                ux.inspect()
                ux._select_body(next(i for i,b in enumerate(ux._dialog_bodies) if b.text == TEXT))
                ux.copy_displayed()
                out["copy_exact"] = bytes(app.clipboard().mimeData().data("application/x-puella-body-utf8")) == TEXT.encode("utf-8")
                ux.export_displayed()
                out["warning"] = "可能性" in ux.detail.text() or "保証" in ux.detail.text()
                stage = "export"
            elif stage == "export" and target.exists() and not ux._exporting:
                out["export_exact"] = target.read_bytes() == TEXT.encode("utf-8")
                out["body_retained"] = any(b.text == TEXT for b in ux.snapshot().bodies)
                if mode == "unknown" and not store.observe().physically_closed:
                    return  # mandatory SQLite settlement is required even in crash probe
                crash_test_done()
        except Exception:
            traceback.print_exc()
            os._exit(93)
    timer = QTimer(app)
    timer.setInterval(10)
    timer.timeout.connect(tick)
    timer.start()
    def watchdog():
        print(json.dumps(dict(stage=stage, status=emergency.status, issues=emergency.scan_issues,
                             phase=store.phase.value, file_pending=emergency._pending is not None,
                             closing=close.is_closing, attention=ux.snapshot().needs_attention,
                             input_observation=str(p.admission.observe()), core_observation=str(p.core.observe()))), flush=True)
        os._exit(94)
    QTimer.singleShot(20000, app, watchdog)
    result = app.exec()
    assert out["safe_quit"]
    print(json.dumps(out), flush=True)
    return result


if __name__ == "__main__":
    sys.exit(run(sys.argv[1], Path(sys.argv[2])))
