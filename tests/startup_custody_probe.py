"""P1-A/B: temporary Store/INI、実Qt event loop、例外/帰還gateをprocess隔離する。"""

import faulthandler
import json
import os
from pathlib import Path
import sys
from threading import Event, Thread, get_ident

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
faulthandler.enable()

from PySide6.QtCore import QObject, QTimer, QThread
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

import app.main as main
from app.main_window import MainWindow
from app.product_composition import ProductComposition
from app.services.app_close_coordinator import AppCloseCoordinator
from app.services.conversation_store import ConversationStore, StoragePhase
from app.services import conversation_store as storage
from app.services.user_settings import SettingsWorker
from app.services.persistent_startup import PersistentStartup
from app.services.persistence_shutdown import PersistenceShutdownParticipant
from app.services.product_persistence import ProductPersistence
from app.services.tts_service import TtsService
from app.services.audio_player import AudioPlayer
from test_main import make_profile
from test_product_composition import Provider
from test_audio_player import FakeMediaPlayer


def run(mode, directory):
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    directory.mkdir(parents=True, exist_ok=True)
    out = dict(mode=mode, gui_thread=get_ident())
    returned, release = Event(), Event()
    natives, workers, destroyed = [], [], []
    roots = []
    real_construct = ProductComposition.construct
    real_root_init = ProductComposition.__init__

    def retain(native, name):
        if not any(obj is native for obj, _ in natives):
            natives.append((native, name))
            if isValid(native):
                native.destroyed.connect(lambda _obj=None, name=name: destroyed.append((name, get_ident())))

    def root_init(root, *args, **kwargs):
        real_root_init(root, *args, **kwargs)
        roots.append(root)
        retain(root, "root")

    def construct(root, factory, *args, **kwargs):
        try:
            return real_construct(root, factory, *args, **kwargs)
        finally:
            for index, native in enumerate(root._construction_objects):
                retain(native, f"native-{index}")
    ProductComposition.__init__ = root_init
    ProductComposition.construct = construct

    real_settings_init = SettingsWorker.__init__
    def settings_init(worker, *args, **kwargs):
        workers.append(worker)
        if mode == "retry_start_recover" and len(workers) == 3:
            assert workers[1].physically_closed and not workers[1]._thread.is_alive()
            out["regenerated_after_return"] = True
        if mode in ("settings_before", "retry_settings_before") and (not mode.startswith("retry") or len(workers) > 1):
            raise RuntimeError("synthetic settings allocation failure")
        real_settings_init(worker, *args, **kwargs)
        if mode in ("settings_after", "retry_settings_after") and (not mode.startswith("retry") or len(workers) > 1):
            raise RuntimeError("synthetic settings constructor return loss")
    SettingsWorker.__init__ = settings_init

    real_thread_start = Thread.start
    real_settings_run = SettingsWorker._run
    failed_threads = []
    def settings_run(worker):
        real_settings_run(worker)
        if worker._thread in failed_threads:
            returned.set()
            assert release.wait(15), "isolated worker return gate not released"

    def thread_start(thread):
        if mode == "product_file_after" and thread.name == "puella-emergency-file":
            target = thread._target
            def held_file():
                target()
                returned.set()
                assert release.wait(15), "isolated file worker return gate not released"
            thread._target = held_file
        if mode.startswith("retry") and thread.name == "PuellaUserSettings" and len(workers) > 1 and not failed_threads:
            failed_threads.append(thread)
            if mode == "retry_start_before":
                raise RuntimeError("synthetic start before acceptance")
            real_thread_start(thread)
            if mode == "retry_start_close_reentry":
                roots[0].close.request_close()
            raise RuntimeError("synthetic accepted start return loss")
        return real_thread_start(thread)
    if mode.startswith("retry") or mode == "product_file_after":
        Thread.start = thread_start
        SettingsWorker._run = settings_run

    def hook(stage):
        if mode.startswith("retry") and stage == "after_discovery":
            import errno
            raise OSError(errno.EIO, "synthetic transient first start")
        if mode in ("storage_after", "storage_close_reentry") and stage == "after_discovery":
            returned.set()
            assert release.wait(15), "isolated Storage gate not released"

    store = ConversationStore(app_root=directory / "PuellaPartner", _test_hook=hook)
    tts = TtsService(output_dir=directory / "wav", parent=app)
    player = AudioPlayer(parent=app, audio_output=QObject(app), media_player_factory=FakeMediaPlayer)
    if not mode.startswith("tts_"):
        retain(tts, "tts")
    if not mode.startswith("player_"):
        retain(player, "player")
    provider = Provider()
    if mode == "active_retry_during_build":
        original = ProductPersistence.__init__
        def early_retry(product, *args, **kwargs):
            original(product, *args, **kwargs)
            out["retry_rejected_during_build"] = not product.emergency.retry_storage()
            raise RuntimeError("synthetic Product failure after early retry callback")
        ProductPersistence.__init__ = early_retry
    if mode in ("window_factory_after", "active_window_factory_after"):
        native_class = main.MainWindow
        def window_factory(*args, **kwargs):
            native = native_class(*args, **kwargs)
            retain(native, "factory-window")
            raise RuntimeError("synthetic MainWindow factory return loss")
        main.MainWindow = window_factory
    if mode == "active_catalogue":
        def catalogue(*args):
            raise RuntimeError("synthetic catalogue validation failure after Storage start")
        main._character_catalogue = catalogue
    real_native_delete = ProductComposition._delete
    if mode == "delete_return_loss":
        deleted = []
        def delete(native):
            result = real_native_delete(native)
            if not deleted:
                deleted.append(native)
                raise RuntimeError("synthetic native disposal return loss")
            return result
        ProductComposition._delete = staticmethod(delete)

    def inject_init(cls, before=False):
        original = cls.__init__
        def initialize(native, *args, **kwargs):
            if before:
                raise RuntimeError("synthetic before initialization")
            original(native, *args, **kwargs)
            retain(native, cls.__name__)
            raise RuntimeError("synthetic constructor return loss")
        cls.__init__ = initialize

    if mode == "mainwindow_before": inject_init(MainWindow, True)
    if mode == "mainwindow_after": inject_init(MainWindow)
    if mode in ("product_before", "product_after"): inject_init(ProductPersistence, mode.endswith("before"))
    if mode == "product_file_after":
        original = ProductPersistence.__init__
        def product_file(product, *args, **kwargs):
            original(product, *args, **kwargs)
            product.emergency.start()  # constructor callback accepted a file job
            raise RuntimeError("synthetic Product return loss with active file worker")
        ProductPersistence.__init__ = product_file
    if mode in ("startup_before", "startup_after"): inject_init(PersistentStartup, mode.endswith("before"))
    if mode in ("close_before", "close_after"): inject_init(AppCloseCoordinator, mode.endswith("before"))
    if mode in ("prepare_before", "prepare_after"):
        inject_init(storage._StorageThread, mode.endswith("before"))
    if mode in ("tts_before", "tts_after"): inject_init(TtsService, mode.endswith("before"))
    if mode in ("player_before", "player_after"): inject_init(AudioPlayer, mode.endswith("before"))
    if mode == "startup_menu":
        PersistentStartup._install_menu = lambda *args: (_ for _ in ()).throw(RuntimeError("synthetic menu failure"))
    if mode in ("guard_before", "guard_after", "retry_guard_before", "retry_guard_after"):
        original = PersistenceShutdownParticipant.register_storage_close_guard
        calls = []
        def guard(owner, *args):
            calls.append(args)
            failing = not mode.startswith("retry") or len(calls) > 1
            if not failing:
                return original(owner, *args)
            if mode.endswith("after"):
                original(owner, *args)
            raise RuntimeError("synthetic guard registration boundary")
        PersistenceShutdownParticipant.register_storage_close_guard = guard
    if mode in ("bind_before", "bind_after", "bind_close_reentry"):
        original = ProductComposition.bind
        def bind(root, *args):
            if mode == "bind_before": raise RuntimeError("synthetic before bind")
            original(root, *args)
            if mode == "bind_close_reentry":
                args[0].request_close()
                assert not root.qt_disposed
            raise RuntimeError("synthetic bind return loss")
        ProductComposition.bind = bind
    if mode in ("storage_after", "storage_close_reentry", "delete_return_loss"):
        original = ConversationStore.start
        def start(owner, **kwargs):
            value = original(owner, **kwargs)
            retain(owner._thread, "storage")
            if mode == "storage_close_reentry":
                roots[0].close.request_close()
                assert not roots[0].qt_disposed
            raise RuntimeError("synthetic Store start return loss")
        ConversationStore.start = start
    if mode == "close_api_return_loss":
        original = ConversationStore.close
        calls = []
        def close_store(owner):
            value = original(owner)
            if not calls:
                calls.append(owner)
                raise RuntimeError("synthetic physical close API return loss")
            return value
        ConversationStore.close = close_store
        inject_init(MainWindow)

    ticks, held_ticks = 0, 0
    stage = "constructing"
    window = close = startup = product = None
    timer = QTimer(app)
    timer.setInterval(5)

    def tick():
        nonlocal ticks, held_ticks, stage
        ticks += 1
        if not mode.startswith("retry"):
            if returned.is_set() and not release.is_set():
                held_ticks += 1
                assert not roots[0].qt_disposed and isValid(roots[0].window)
                if held_ticks == 5:
                    out["gui_ticks_while_file_held" if mode == "product_file_after" else "gui_ticks_while_storage_held"] = held_ticks
                    release.set()
            return
        if stage == "initial" and startup.settings is not None and startup._start_result is not None and product.emergency.settled and not startup._jobs:
            assert not startup._start_result.ready
            out["initial_settings_returned"] = startup.settings_worker.physically_closed
            assert product.emergency.retry_storage()
            product.emergency.retry_storage()  # repeated request must not duplicate launch
            stage = "retry"
        elif stage == "retry":
            if mode in ("retry_settings_before", "retry_settings_after", "retry_guard_before", "retry_guard_after"):
                pending = product._store_handoff
                if pending is not None and len(workers) == 2 and product.emergency._notification is not None:
                    assert product.settings_physically_closed
                    out["worker_count_at_close"] = len(workers)
                    close.request_close()
                    stage = "closing"
            elif failed_threads and (returned.is_set() or mode == "retry_start_before"):
                pending = product._store_handoff
                out["same_worker_retained"] = startup.settings_worker._thread is failed_threads[0]
                out["canonical_worker_retained"] = any(e["worker"]._thread is failed_threads[0] for e in product._settings_workers.values())
                out["worker_count_at_close"] = len(workers)
                if mode == "retry_start_recover":
                    assert product.emergency.retry_storage()
                    assert not product.emergency.retry_storage()
                    stage = "held_retry"
                else:
                    close.request_close()
                    close.request_close()
                    product.emergency.retry_storage()
                    stage = "held_close"
        elif stage == "held_retry":
            held_ticks += 1
            assert failed_threads[0].is_alive() and len(workers) == 2 and isValid(window)
            if held_ticks == 5:
                out["gui_ticks_while_worker_held"] = held_ticks
                release.set()
                stage = "regenerating"
        elif stage == "regenerating":
            if len(workers) == 3 and product.store.phase is StoragePhase.READY and product.emergency.settled:
                out["worker_count_at_close"] = len(workers)
                close.request_close()
                stage = "closing"
        elif stage == "held_close":
            if mode == "retry_start_before":
                stage = "closing"
            else:
                held_ticks += 1
                assert failed_threads[0].is_alive() and not roots[0].qt_disposed and isValid(window)
                assert len(workers) == out["worker_count_at_close"]
                if held_ticks == 5:
                    out["close_blocked_until_return"] = True
                    out["gui_ticks_while_worker_held"] = held_ticks
                    release.set()
                    stage = "closing"

    timer.timeout.connect(tick)
    timer.start()
    def watchdog():
        print(json.dumps(dict(out, watchdog=stage)), flush=True)
        os._exit(92)
    QTimer.singleShot(20000, app, watchdog)
    graph = None
    error = None
    try:
        options = {} if mode in ("invalid_config", "active_invalid_config") else dict(chat_service=provider)
        if mode in ("invalid_config", "active_invalid_config"):
            os.environ["OPENAI_REASONING_EFFORT"] = "high"
        if mode in ("active_invalid_config", "active_catalogue", "active_window_factory_after", "active_retry_during_build"):
            assert store.start().result(10).ready
            retain(store._thread, "storage")
            graph = main.compose_application(app, make_profile(voice_enabled=False), persistence_store=store,
                tts_service=tts, audio_player=player, **options)
        else:
            graph = main.compose_persistent_application(app, make_profile(voice_enabled=False), persistence_store=store,
                settings_path=directory / "settings.ini",
                **({} if mode.startswith("tts_") else dict(tts_service=tts)),
                **({} if mode.startswith("player_") else dict(audio_player=player)), **options)
    except Exception as exc:
        error = exc
        out["exception"] = type(exc).__name__
    if graph is not None:
        window, close, _, _ = graph
        startup, product = window.persistent_startup, window.persistence_product
        window.show()
        stage = "initial"
        out["event_loop_return"] = app.exec()
    timer.stop()
    release.set()
    out.update(factory_returned=graph is not None, qt_disposed=all(r.qt_disposed for r in roots),
        storage_closed=store.observe().physically_closed,
        valid=[isValid(n) for n, name in natives], destroyed=destroyed,
        settings_returned=all(w.physically_closed for w in workers), worker_count=len(workers), provider_calls=len(provider.calls),
        store_native_valid=store._thread is not None and isValid(store._thread), gui_ticks=ticks)
    print(json.dumps(out), flush=True)
    if error is not None:
        raise error  # real natural exit code, original exception preserved


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]))
