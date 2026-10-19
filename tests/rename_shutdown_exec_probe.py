"""初回QUEUED前Stop→本文保持→明示復旧断念→実AppClose。Fake/専用rootのみ。"""

import faulthandler
import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event, get_ident
import traceback

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
FORBIDDEN = {"openai", "torch", "torchaudio", "torchcodec", "irodori_tts", "silentcipher"}


class NoBackend:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in FORBIDDEN:
            raise AssertionError("real backend import prohibited")


def audit(event, args):
    if event.startswith(("socket.connect", "socket.bind", "socket.getaddrinfo", "socket.sendto")):
        raise AssertionError("networking prohibited")


sys.meta_path.insert(0, NoBackend())
sys.addaudithook(audit)
faulthandler.enable(all_threads=True)

from PySide6.QtCore import QObject, QTimer, Qt
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid
from app.main import compose_persistent_application
from app.models.persistence import StopCause
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.emergency_files import EmergencyFiles
from app.services.input_admission import InputPhase
from app.services.tts_service import TtsService
from test_main import make_profile
from test_product_composition import Provider

BODY = "synthetic pre-queue Stop 本文\nsecond line"


def run(directory):
    directory.mkdir(parents=True)
    events = (directory / "shutdown-events.jsonl").open("x", encoding="utf-8")
    out = dict(pid=os.getpid(), owner_thread=get_ident(), errors=[], stages=[], checked=False)
    stage = "boot"
    def note(name, **facts):
        out["stages"].append(name)
        events.write(json.dumps(dict(stage=name, thread=get_ident(), **facts)) + "\n")
        events.flush()

    app = QApplication([])
    entered, release = Event(), Event()
    def hook(event):
        if event == "before_rename_commit":
            entered.set()
            assert release.wait(15)
    store = ConversationStore(app_root=directory / "PuellaPartner", _test_hook=hook)
    provider = Provider()
    tts = TtsService(output_dir=directory / "wav", parent=app)
    output = QObject()
    player = AudioPlayer(audio_output=output, parent=app)
    output.setParent(player)
    window, close, sessions, orchestrator = compose_persistent_application(
        app, make_profile(voice_enabled=False), persistence_store=store,
        settings_path=directory / "settings.ini", chat_service=provider,
        tts_service=tts, audio_player=player)
    s, p, root = window.persistent_startup, window.persistence_product, window.product_composition
    roots = dict(window=window, startup=s, root=root, close=close, sessions=sessions,
        orchestrator=orchestrator, tts=tts, player=player)
    tracked, destroyed, physical = {}, [], []
    def track():
        targets = (*roots.values(), store._thread)
        for native in targets:
            for obj in (native, *native.findChildren(QObject)):
                if id(obj) in tracked or not isValid(obj):
                    continue
                tracked[id(obj)] = obj
                def observe(*args, oid=id(obj), required=any(obj is target for target in targets)):
                    destroyed.append((oid, get_ident()))
                    if required:
                        physical.append(dict(storage=store.observe().physically_closed,
                            settings=p.settings_physically_closed,
                            close_jobs=all(job.physically_returned for job in p.shutdown._jobs.values()),
                            emergency=p.emergency.settled, adapter=p.adapter.observe_shutdown().settled))
                        note("root_destroyed", object_id=oid, **physical[-1])
                obj.destroyed.connect(observe, Qt.ConnectionType.DirectConnection)

    real_advance = p.admission.advance
    record, saved_copy = None, None
    def turns():
        with sqlite3.connect(store.storage_location) as db:
            return db.execute("SELECT count(*) FROM turns").fetchone()[0]
    def no_initial():
        with store._lock:
            return not store._initial_attempts and not store._initial_by_logical
    def tick():
        nonlocal stage, record, saved_copy
        if s.page == "title":
            s.title_screen.enter.click()
        try:
            if stage == "boot" and s.settings is not None and s._start_result is not None:
                s.select_character(s.profiles["test"])
                stage = "character"
            elif stage == "character" and s.page == "create_main":
                s.create_main()
                stage = "main"
            elif stage == "main" and s.sending_ready:
                track()
                s.show_conversations()
                stage = "list"
            elif stage == "list" and s._catalogue is not None and s._catalogue.result is not None:
                s.rename_listed_conversation(s._catalogue, p.binding.selection.conversation.conversation_id, "Stop evidence")
                stage = "rename_pending"
            elif stage == "rename_pending" and entered.is_set():
                # Pause the existing GUI scheduler, before _prepare creates any
                # handoff/ticket/write. Input receipt publication still runs.
                p.admission.advance = lambda: None
                window.message_input.setText(BODY)
                window.send_current_message()
                stage = "input_receipt"
            elif stage == "input_receipt" and p.admission.held is not None:
                record = p.admission.held
                assert record.intent.receipt.accepted is record
                assert record.execution is None and record.handoff is None and no_initial() and turns() == 0
                assert window.chat_panel.stop_button.isEnabled() and not provider.calls
                note("accepted_before_initial_queue", no_initial=True, no_ticket=record.execution is None,
                    rename_pending=bool(s._jobs), input_phase=record.phase.value)
                targets = []
                window.chat_panel.stop_requested.connect(targets.append)
                window.chat_panel.stop_button.click()
                assert targets == [record] and record.stop_cause is StopCause.USER_CANCELLED
                assert record.phase is InputPhase.NOT_MATERIALIZED and record.unsaved.submission.user_text == BODY
                p.admission.advance = real_advance
                release.set()
                stage = "retained"
            elif stage == "retained" and record._released and not any(j.kind == "rename" for j in s._jobs):
                data = p.admission.unsaved_owner.retained()
                assert len(data) == 1 and data[0] is record.unsaved and data[0].submission.user_text == BODY
                assert no_initial() and turns() == 0 and not provider.calls
                assert p.admission.observe().pending_private_retention == 1
                assert not p.shutdown.observe().settled and not root.qt_disposed
                note("stop_retained", body_exact=True, no_initial=True, turns=0, input_retention=1)
                window.request_safe_close()
                assert not close.is_closing and p.ux.dialog.isVisible() and p.ux.snapshot().needs_attention
                assert store.phase.value == "READY" and not p.settings_physically_closed
                note("close_preflight_protected", close_latched=False, store_open=True, settings_open=True)
                p.ux.continue_button.click()
                p.emergency.capture(urgent=True)
                stage = "backup"
            elif stage == "backup" and p.emergency.settled and p.emergency.status == "saved" and p.emergency._live_source is not None:
                saved_copy, snapshot = p.emergency._live_source
                out["checkpoint_path_length"] = len(str(saved_copy.absolute()))
                assert any(e["kind"] == "input" and e["user"] == BODY for e in snapshot["entries"])
                assert any(e["user"] == BODY for e in EmergencyFiles(p.emergency._files_root).read(saved_copy)["entries"])
                note("durable_copy_verified", body_exact=True)
                # Explicit synthetic consent through the existing ADR-0007
                # product API; original backup remains. No test-only release.
                assert p.emergency.abandon_recovery(confirmed=True)
                stage = "disposition"
            elif stage == "disposition" and p.emergency.settled and not p.ux.snapshot().needs_attention:
                assert not p.admission.unsaved_owner.retained() and turns() == 0 and no_initial()
                # The product publishes Windows checkpoints through the extended
                # path namespace. Re-read the exact original after disposition:
                # plain Path.exists() can falsely report a missing long path.
                assert any(e["kind"] == "input" and e["user"] == BODY for e in
                    EmergencyFiles(p.emergency._files_root).read(saved_copy)["entries"])
                note("explicit_disposition_settled", original_copy_present=True, turns=0)
                out["checked"] = True
                stage = "closing"
                window.request_safe_close()
                assert close.is_closing and p.admission.observe().new_admission_closed
                note("appclose_latched", admission_closed=True)
        except BaseException:
            release.set()
            p.admission.advance = real_advance
            out["errors"].append(traceback.format_exc())
            note("failed", at=stage)
            stage = "failed"
            close.request_close()

    about = []
    def about_to_quit():
        about.append(dict(qt_disposed=root.qt_disposed, storage=store.observe().physically_closed,
            settings=p.settings_physically_closed, startup=s.settled, shutdown=p.shutdown.observe().settled))
        note("about_to_quit", **about[-1])
    app.aboutToQuit.connect(about_to_quit)
    window.show()
    timer = QTimer(app)
    timer.setInterval(5)
    timer.timeout.connect(tick)
    timer.start()
    def watchdog():
        release.set()
        note("watchdog", at=stage, close_latched=close.is_closing, qt_disposed=root.qt_disposed)
        faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
        print(json.dumps(dict(out, watchdog=stage)), flush=True)
        os._exit(94)  # Diagnostic termination never proves product cleanup.
    QTimer.singleShot(20000, app, watchdog)
    out["event_loop_return"] = app.exec()
    timer.stop()
    out.update(qt_disposed=root.qt_disposed, storage_closed=store.observe().physically_closed,
        settings_closed=p.settings_physically_closed, startup_settled=s.settled,
        shutdown_settled=p.shutdown.observe().settled, about=about, provider_calls=len(provider.calls),
        valid={key: isValid(value) for key, value in roots.items()},
        tracked_count=len(tracked), destroyed_count=len(destroyed),
        all_native_destroyed=all(not isValid(obj) for obj in tracked.values()),
        destroyed_on_owner=all(thread == out["owner_thread"] for _, thread in destroyed),
        physical_at_destruction=bool(physical) and all(all(facts.values()) for facts in physical), turns=turns(),
        original_copy_preserved=saved_copy is not None and any(e["user"] == BODY for e in
            EmergencyFiles(p.emergency._files_root).read(saved_copy)["entries"]))
    assert not FORBIDDEN.intersection(sys.modules)
    note("event_loop_return", code=out["event_loop_return"], qt_disposed=root.qt_disposed)
    (directory / "shutdown-facts.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out), flush=True)
    events.close()


if __name__ == "__main__":
    run(Path(sys.argv[1]))
