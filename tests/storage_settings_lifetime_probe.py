"""実SQLite読取障害とSettings実帰還を隔離app.exec()で検証する。"""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event, get_ident
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QSettings, QTimer
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main import compose_persistent_application
from app.services import conversation_store as storage
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore, StoragePhase
from app.services.tts_service import TtsService
from app.services.user_settings import SettingsWorker, StartupDestination, decode
from test_main import make_profile
from test_product_composition import Provider


def competitor(directory):
    app = QApplication([])
    store = ConversationStore(app_root=directory / "PuellaPartner")
    result = store.start().result(timeout=10)
    store.close()
    native = store._thread
    assert store.dispose_qt_resources() and not isValid(native)
    print(json.dumps(dict(ready=result.ready, closed=store.observe().physically_closed)))


def launch_competitor(directory):
    return subprocess.Popen([sys.executable, __file__, "competitor", str(directory)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")


def collect_competitor(process):
    stdout, stderr = process.communicate(timeout=15)
    assert process.returncode == 0, (stdout, stderr)
    return json.loads(stdout.strip().splitlines()[-1])


def run(stage, directory):
    app = QApplication([])
    armed, faulted, sqlite_closed = Event(), Event(), Event()
    entered, release, callback_entered, publish = Event(), Event(), Event(), Event()
    sqlite_threads = []
    gui_thread = get_ident()
    if stage == "close_return_loss":
        original_close = SettingsWorker.close
        close_loss = Event()
        close_loss.set()
        def close_and_lose_return(worker):
            original_close(worker)
            if get_ident() != gui_thread and close_loss.is_set():
                close_loss.clear()
                raise RuntimeError("injected admission close return loss")
        SettingsWorker.close = close_and_lose_return
    original_connect = sqlite3.connect

    class FaultConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if armed.is_set() and sql.startswith("SELECT singleton, format_tag, store_id"):
                armed.clear()
                faulted.set()
                # SQLite itself fails an actual read, after BEGIN. No phase,
                # Store result, or failure classification is written by the probe.
                return super().execute("SELECT * FROM absent_fault_probe_table")
            return super().execute(sql, *args, **kwargs)

        def rollback(self):
            if faulted.is_set():
                sqlite_threads.append(("rollback", get_ident()))
            return super().rollback()

        def close(self):
            result = super().close()
            if faulted.is_set():
                sqlite_threads.append(("close", get_ident()))
                sqlite_closed.set()
            return result

    sqlite3.connect = lambda *args, **kwargs: original_connect(*args, factory=FaultConnection, **kwargs)
    original_release = storage._ExclusiveOwner.release
    def release_exclusive(owner):
        result = original_release(owner)
        if faulted.is_set():
            sqlite_threads.append(("exclusive", get_ident()))
        return result
    storage._ExclusiveOwner.release = release_exclusive

    store = ConversationStore(app_root=directory / "PuellaPartner")
    tts = TtsService(output_dir=directory / "wav", parent=app)
    player = AudioPlayer(audio_output=QObject(), parent=app)
    provider = Provider()
    window, close, sessions, orchestrator = compose_persistent_application(
        app, make_profile(voice_enabled=False), persistence_store=store,
        settings_path=directory / "settings.ini", chat_service=provider,
        tts_service=tts, audio_player=player)
    startup = window.persistent_startup
    worker = startup.settings_worker
    root = window.product_composition
    natives = dict(window=window, startup=startup, close=close, root=root,
                   sessions=sessions, orchestrator=orchestrator, tts=tts, player=player,
                   storage=store._thread)
    destroyed = []
    for name, native in natives.items():
        native.destroyed.connect(lambda _obj=None, name=name: destroyed.append((name, get_ident())))
    window.show()
    out = dict(stage=stage, gui_thread=get_ident())
    step, ticks, held_ticks = "starting", 0, 0
    competing = None
    future = read = None
    original_update, original_native = worker._update, worker._native
    lost_futures = []
    if stage == "queue_return_loss":
        original_put = worker._queue.put
        def publish_and_lose_return(job):
            original_put(job)
            if job[0] == "destination":
                lost_futures.append(job[-1])
                raise RuntimeError("injected settings queue publication return loss")
        worker._queue.put = publish_and_lose_return

    class GatedSettings(QSettings):
        def setValue(self, key, value):
            # Entry authority is already checked, but publication has not happened.
            entered.set()
            assert release.wait(15)
            return super().setValue(key, value)

    def gated_update(operation, args, authority):
        if stage == "before_publication":
            return original_update(operation, args, authority)
        result = original_update(operation, args, authority)
        entered.set()
        if stage in ("after_publication", "close_return_loss", "queue_return_loss"):
            assert release.wait(15)
        else:
            assert publish.wait(15)
        return result

    def gated_callback(done):
        callback_entered.set()
        if stage == "callback_reentry":
            try:
                store.close()
            except RuntimeError:
                out["self_wait_rejected"] = True
            else:
                raise AssertionError("Settings callback must not wait for its own return")
        assert release.wait(15)

    def tick():
        nonlocal step, ticks, held_ticks, competing, future, read
        if startup.page == "title":
            startup.title_screen.enter.click()
        try:
            ticks += 1
            if step == "starting" and startup.sending_ready and not startup._jobs:
                assert "synthetic process restart input" in window.history_edit.toPlainText()
                out["main_id"] = window.conversation_binding.selection.conversation.conversation_id.value
                worker._update = gated_update
                if stage == "before_publication":
                    worker._native = lambda: GatedSettings(str(directory / "settings.ini"), QSettings.Format.IniFormat)
                startup.set_destination(StartupDestination.LAST_CONVERSATION)
                future = lost_futures[0] if lost_futures else startup._jobs[0].future
                if lost_futures:
                    assert not startup._jobs  # caller has lost the accepted job's return
                if stage in ("future_callback", "callback_reentry"):
                    future.add_done_callback(gated_callback)
                step = "settings_entry"
            elif step == "settings_entry" and entered.is_set():
                publish.set()
                if stage in ("future_callback", "callback_reentry") and not callback_entered.is_set():
                    return
                if callback_entered.is_set():
                    assert future.done() and worker._thread.is_alive()
                armed.set()
                read = store.read_product_conversations("test")
                step = "sqlite_failure"
            elif step == "sqlite_failure" and sqlite_closed.is_set():
                assert faulted.is_set() and read.done()
                assert isinstance(read.exception(), sqlite3.OperationalError)
                assert store.phase is StoragePhase.FAILED
                # SQLite closes autonomously, BEFORE AppClose or Settings release.
                assert worker._thread.is_alive() and not release.is_set()
                native = QSettings(str(directory / "settings.ini"), QSettings.Format.IniFormat)
                native.setFallbacksEnabled(False)
                native.sync()
                snapshot = decode(native.value(SettingsWorker.KEY))
                assert snapshot.destination is (StartupDestination.LAST_CHARACTER_MAIN
                    if stage == "before_publication" else StartupDestination.LAST_CONVERSATION)
                out["mandatory_sqlite_settled"] = True
                competing = launch_competitor(directory)
                step = "competitor"
            elif step == "competitor" and competing.poll() is not None:
                result = collect_competitor(competing)
                competing = None
                assert result["closed"] and not result["ready"], result
                out["competitor_blocked"] = True
                assert store._thread.isRunning() and not store.observe().physically_closed
                close.request_close()
                step = "held_close"
            elif step == "held_close":
                held_ticks += 1
                assert isValid(window) and not root.qt_disposed and worker._thread.is_alive()
                assert store._thread.isRunning() and not store.observe().physically_closed
                if held_ticks >= 5:
                    out["gui_ticks_while_held"] = held_ticks
                    release.set()
                    step = "closing"
        except BaseException:
            release.set()
            publish.set()
            traceback.print_exc()
            os._exit(95)  # isolated failed probe only

    timer = QTimer(app)
    timer.setInterval(10)
    timer.timeout.connect(tick)
    timer.start()
    def watchdog():
        print(json.dumps(dict(watchdog=step, blockers=close.blocking_owners)), flush=True)
        os._exit(94)  # test isolation only, no production timeout/discard policy
    QTimer.singleShot(15000, app, watchdog)
    out["event_loop_return"] = app.exec()
    assert future.done() and future.result().destination is StartupDestination.LAST_CONVERSATION
    assert root.qt_disposed and store.observe().physically_closed and worker.physically_closed
    assert all(not isValid(native) for native in natives.values())
    assert {thread for name, thread in destroyed} == {out["gui_thread"]}
    assert {name for name, thread in sqlite_threads} == {"rollback", "close", "exclusive"}
    assert len({thread for name, thread in sqlite_threads}) == 1
    assert sqlite_threads[0][1] != out["gui_thread"]
    if stage == "close_return_loss":
        assert not close_loss.is_set()
        out["admission_close_return_loss_recovered"] = True
    after = collect_competitor(launch_competitor(directory))
    assert after["ready"] and after["closed"]
    out.update(cleanup_threads=sqlite_threads, qt_disposed=root.qt_disposed,
               settings_closed=worker.physically_closed, storage_closed=store.observe().physically_closed,
               new_owner_ready_after_return=True, provider_calls=len(provider.calls))
    print(json.dumps(out))


if __name__ == "__main__":
    if sys.argv[1] == "competitor":
        competitor(Path(sys.argv[2]))
    else:
        run(sys.argv[1], Path(sys.argv[2]))
