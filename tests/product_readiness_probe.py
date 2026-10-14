"""製品の反復利用・起動失敗・GCを実event loopの隔離processで観測する。"""

import faulthandler
import gc
import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event, Thread, get_ident
from time import perf_counter

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
faulthandler.enable()

from PySide6.QtCore import QObject, QThread, QTimer
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main import compose_persistent_application
from app.main_window import MainWindow
from app.models.character_activation import CharacterActivationPlan
from app.models.voice_profile import ResolvedNeutralVoiceProfile, ResolvedVoiceProfile
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services import conversation_store as storage
from app.services.tts_service import TtsService
from app.services.user_settings import SettingsWorker, StartupDestination
from test_audio_player import FakeMediaPlayer
from test_main import make_profile
from test_product_composition import Provider


def run(mode, directory):
    app = QApplication([])
    font_path = Path(os.environ.get("WINDIR", "")) / "Fonts/meiryo.ttc"
    if font_path.is_file():
        font_id = QFontDatabase.addApplicationFont(str(font_path))
        families = QFontDatabase.applicationFontFamilies(font_id)
        if families:
            app.setFont(QFont(families[0], 10))
    directory.mkdir(parents=True, exist_ok=True)
    out = dict(mode=mode, gui_thread=get_ident(), checkpoints=[])
    release, returned = Event(), Event()
    started_workers = []
    real_start = Thread.start
    real_run = SettingsWorker._run

    def settings_run(worker):
        real_run(worker)
        if mode == "settings_return_loss":
            returned.set()
            assert release.wait(15), "isolated return gate not released"

    def settings_start(thread):
        if thread.name != "PuellaUserSettings":
            return real_start(thread)
        started_workers.append(thread)
        if mode == "settings_start_fail":
            raise RuntimeError("synthetic pre-start failure")
        real_start(thread)
        raise RuntimeError("synthetic post-start return loss")

    if mode.startswith("settings_"):
        SettingsWorker._run = settings_run
        Thread.start = settings_start

    real_storage_start = storage._StorageThread.start

    def storage_start(thread):
        if mode == "storage_start_fail":
            raise RuntimeError("synthetic native pre-start failure")
        real_storage_start(thread)
        raise RuntimeError("synthetic native start return loss")

    def hook(stage):
        if mode == "permission" and stage == "after_discovery":
            raise PermissionError(13, "synthetic denied storage")
        if mode == "storage_return_loss" and stage == "after_discovery":
            returned.set()
            assert release.wait(15), "isolated startup gate not released"

    if mode in ("storage_return_loss", "storage_start_fail"):
        storage._StorageThread.start = storage_start

    store = ConversationStore(app_root=directory / "PuellaPartner", _test_hook=hook)
    voice = mode in ("repeat", "resume")
    tts_options = dict(tts_root=ROOT, python_executable=Path(sys.executable),
        worker_arguments=[str(ROOT / "tests/fixtures/fake_tts_worker.py")]) if voice else {}
    tts = TtsService(output_dir=directory / "wav", parent=app, **tts_options)
    backends = []

    def backend():
        class NativeMedia(FakeMediaPlayer):
            def deleteLater(self):
                QObject.deleteLater(self)
        native = NativeMedia()
        native.setParent(app)
        # Use real AudioPlayer/source/queue ownership with a deterministic media
        # backend. EndOfMedia is scheduled after the actual started notification.
        def end():
            if isValid(native):
                native.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
        native.on_play = lambda: QTimer.singleShot(0, native, end)
        backends.append(native)
        return native

    player = AudioPlayer(media_player_factory=backend, audio_output=QObject(app), parent=app)
    provider = Provider()
    started_at = perf_counter()
    try:
        window, close, sessions, orchestrator = compose_persistent_application(
            app, make_profile(voice_enabled=voice), persistence_store=store,
            settings_path=directory / "settings.ini", chat_service=provider,
            tts_service=tts, audio_player=player)
        out["factory_returned"] = True
    except Exception as exc:
        # RED diagnosis only: recover the already composed graph without using
        # a product force-exit. The partial constructor must not orphan Storage.
        out.update(factory_returned=False, factory_error=type(exc).__name__)
        window = next(w for w in app.topLevelWidgets() if isinstance(w, MainWindow))
        close = window.product_composition.close
        sessions = window.product_composition.sessions
        orchestrator = window.product_composition.orchestrator
    startup = getattr(window, "persistent_startup", None)
    root = window.product_composition
    if voice:
        reference = directory / "reference.wav"
        reference.write_bytes(b"synthetic fake reference")
        plan = CharacterActivationPlan("test", "Test", "synthetic instructions",
            ResolvedVoiceProfile("fake", 1, ResolvedNeutralVoiceProfile(reference.resolve(), {}, {})), None)
        sessions.resolve_activation = lambda profile: (plan if profile.voice is not None and profile.voice.enabled else
            CharacterActivationPlan("test", "Test", "synthetic instructions", None, None))
    window.show()
    natives = dict(window=window, root=root, tts=tts, player=player,
        close=close, sessions=sessions, orchestrator=orchestrator, storage=store._thread)
    if startup is not None:
        natives["startup"] = startup
    destroyed = []
    for name, native in natives.items():
        native.destroyed.connect(lambda _obj=None, name=name: destroyed.append((name, get_ident())))
    speech = []
    tts.generation_request_accepted.connect(lambda identity: speech.append(identity))
    playback = []
    player.playback_attempt_started.connect(lambda event: playback.append(event.playback_id))
    gc_stop = Event()
    gc_counts = []

    def collect():
        while not gc_stop.wait(.005):
            gc_counts.append(gc.collect())

    collector = Thread(target=collect, name="IsolatedQtGC")
    collector.start()
    stage = "startup"
    sent = 0
    identities = None
    resume_voice_selected = False
    ticks = 0
    held_ticks = 0
    last_tick = perf_counter()
    max_gap = 0
    send_times = []
    timer = QTimer(app)
    timer.setInterval(5)

    def tick():
        nonlocal stage, sent, identities, ticks, held_ticks, last_tick, max_gap, resume_voice_selected
        now = perf_counter()
        max_gap = max(max_gap, now - last_tick)
        last_tick = now
        ticks += 1
        if mode == "storage_return_loss" and returned.is_set() and not release.is_set():
            out["running_not_falsely_closed"] = QThread.isRunning(store._thread) and not store._physical_closed
            release.set()
        if mode == "settings_return_loss" and returned.is_set() and not release.is_set():
            held_ticks += 1
            if held_ticks == 5:
                out["close_waited_for_settings_return"] = isValid(window) and not root.qt_disposed
                out["gui_ticks_while_held"] = held_ticks
                release.set()
        if stage == "startup":
            if not out["factory_returned"]:
                close.request_close()
                stage = "closing"
            elif mode.startswith("settings_") and startup.error is not None:
                out["visible_start_error"] = startup.page == "error" and startup.panel.isVisible()
                out["sending_disabled"] = not startup.sending_ready and not window.send_button.isEnabled()
                close.request_close()
                stage = "closing"
            elif startup._start_result is not None and mode in ("permission", "storage_return_loss", "storage_start_fail"):
                out["start_ready"] = startup._start_result.ready
                out["failure"] = startup._start_result.failure.value
                out["visible_start_error"] = startup.page == "error" and startup.panel.isVisible()
                out["sending_disabled"] = not startup.sending_ready and not window.send_button.isEnabled()
                close.request_close()
                stage = "closing"
            elif startup.settings is not None and startup._start_result is not None and startup._start_result.ready:
                out["startup_ms"] = (now - started_at) * 1000
                if mode == "repeat":
                    assert startup.page == "home" and not window.send_button.isEnabled()
                    startup.select_character(startup.profiles["test"], text_only=False)
                    stage = "selecting"
                else:
                    stage = "ready"
        elif (stage == "selecting" and startup.page == "create_main"
              and startup.panel.buttons and startup.panel.buttons[0].isVisible()
              and startup.panel.buttons[0].width() > 0):
            assert not provider.calls and window.conversation_binding.selection is None
            window.grab().save(str(directory / "readiness-create.png"))
            startup.panel.buttons[0].click()
            stage = "ready"
        elif stage == "ready" and startup.sending_ready:
            if mode == "resume" and not resume_voice_selected:
                out["history_only_no_execution"] = not provider.calls and not speech and tts.worker_generation == 0
                assert len(window.chat_panel._messages) == 6
                resume_voice_selected = True
                startup.select_character(startup.profiles["test"], text_only=False)
                return
            if identities is None:
                identities = (window.chat_activation, sessions.current_session, tts.worker_generation)
                out["conversation_id"] = window.conversation_binding.selection.conversation.conversation_id.value
                if mode == "repeat":
                    out["history_only_no_execution"] = not provider.calls and not speech
            assert identities == (window.chat_activation, sessions.current_session, tts.worker_generation)
            target = 3 if mode == "repeat" else 1
            if sent < target:
                before = perf_counter()
                window.message_input.setText(f"synthetic readiness {mode} {sent}")
                window.send_button.click()
                send_times.append(perf_counter() - before)
                sent += 1
                stage = "sending"
            else:
                startup.set_destination(StartupDestination.LAST_CHARACTER_MAIN)
                stage = "settings"
        elif (stage == "sending" and len(provider.calls) == sent and len(playback) == sent
              and window.speech_pipeline.live_interaction_count == 0 and player.is_quiescent()
              and not window.persistence_product.core.observe().unresolved_logical_tickets
              and not window.persistence_product.adapter.observe_shutdown().progress_pending
              and not window.persistence_product.adapter.presentation_executions(window.persistence_product.bridge)):
            snapshot = provider.calls[-1]
            assert snapshot.conversation_id.value == out["conversation_id"]
            assert len(snapshot.historical_pairs) == (sent - 1 if mode == "repeat" else 3)
            assert [pair.user_text for pair in snapshot.historical_pairs] == [
                f"synthetic readiness repeat {index}" for index in range(sent - 1 if mode == "repeat" else 3)]
            assert window.message_input.text() == ""
            assert window.send_button.isEnabled()
            assert len(window.chat_panel._messages) == (sent * 2 if mode == "repeat" else 8)
            out["checkpoints"].append(dict(turn=sent, context_pairs=len(provider.calls[-1].historical_pairs),
                messages=len(window.chat_panel._messages), speech=len(speech), playback=len(playback)))
            stage = "ready"
        elif stage == "settings" and not startup._jobs:
            window.grab().save(str(directory / f"readiness-{mode}.png"))
            stage = "closing"
            window.close()  # actual user closeEvent, then the existing AppClose barrier

    timer.timeout.connect(tick)
    timer.start()

    def watchdog():
        print(json.dumps(dict(out, watchdog=stage, blockers=close.blocking_owners,
            provider_calls=len(provider.calls), speech_requests=len(speech), playback_starts=len(playback),
            pipeline_quiet=window.speech_pipeline.is_quiescent(), player_quiet=player.is_quiescent(),
            logical=window.persistence_product.core.observe().unresolved_logical_tickets,
            execution=window.persistence_product.adapter.observe_shutdown().progress_pending,
            presentations=len(window.persistence_product.adapter.presentation_executions(window.persistence_product.bridge)))), flush=True)
        os._exit(93)  # isolated diagnosis only

    QTimer.singleShot(18000, app, watchdog)
    out["event_loop_return"] = app.exec()
    timer.stop()
    release.set()
    gc_stop.set()
    collector.join(5)
    out.update(qt_disposed=root.qt_disposed, storage_closed=store.observe().physically_closed,
        settings_closed=startup.settings_worker.physically_closed if startup is not None else None,
        workers_returned=all(not t.is_alive() for t in started_workers),
        valid={name: isValid(native) for name, native in natives.items()}, destroyed=destroyed,
        provider_calls=len(provider.calls), speech_requests=len(speech), playback_starts=len(playback),
        gc_collections=len(gc_counts), max_gui_tick_gap_ms=max_gap * 1000,
        submit_call_ms=[value * 1000 for value in send_times])
    if store.storage_location is not None and store.storage_location.exists():
        with sqlite3.connect(store.storage_location) as db:
            out["turns"] = db.execute("SELECT turn_seq, status FROM turns ORDER BY turn_seq").fetchall()
            out["conversation_count"] = db.execute("SELECT count(*) FROM conversations").fetchone()[0]
    print(json.dumps(out), flush=True)


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]))
