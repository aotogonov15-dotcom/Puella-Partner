"""fixture自身の終了責任を、実workerのrun frame外帰還で検証する。"""

from threading import Event

import pytest
from PySide6.QtCore import QTimer
from shiboken6 import isValid

from app.services.conversation_store import _StorageThread
from app.services.user_settings import SettingsWorker
from test_persistent_startup import (close_startup_product, startup_product, wait_for)


@pytest.mark.parametrize("worker_type", [SettingsWorker, _StorageThread])
def test_fixture_close_waits_for_actual_worker_return_and_keeps_gui_progress(
        startup_product, monkeypatch, qapp, worker_type):
    entered, release = Event(), Event()
    run_name = "_run" if worker_type is SettingsWorker else "run"
    original = getattr(worker_type, run_name)

    def hold_tail(worker):
        original(worker)
        entered.set()  # queue/body finished; actual thread is still alive
        assert release.wait(15)

    monkeypatch.setattr(worker_type, run_name, hold_tail)
    env = startup_product()
    observed = []
    timer = QTimer(qapp)

    def tick():
        if entered.is_set() and not release.is_set():
            observed.append((isValid(env.window), isValid(env.store._thread),
                             not env.root.qt_disposed, not env.quit_calls,
                             not env.p.shutdown.observe().settled))
            if len(observed) == 5:
                release.set()

    timer.timeout.connect(tick)
    timer.start(0)
    try:
        close_startup_product(env)
        assert len(observed) == 5 and all(all(values) for values in observed)
        worker = env.s.settings_worker._thread if worker_type is SettingsWorker else None
        if worker is not None:
            assert not worker.is_alive()
        destroyed = tuple(env.cleanup_destroyed)
        callback = []
        QTimer.singleShot(0, qapp, lambda: callback.append(True))
        wait_for(lambda: bool(callback))  # queued late progress after native disposal
        close_startup_product(env)
        assert tuple(env.cleanup_destroyed) == destroyed and env.quit_calls == [True]
    finally:
        release.set()
        timer.stop()
        timer.deleteLater()


def test_fixture_closes_simultaneously_live_graphs_independently(startup_product):
    first, second = startup_product(), startup_product()
    close_startup_product(second)
    assert isValid(first.window) and not first.quit_calls
    close_startup_product(first)
    assert first.quit_calls == second.quit_calls == [True]


def test_fixture_watchdog_failure_retains_native_until_worker_returns(startup_product, monkeypatch):
    import test_persistent_startup as fixture_module

    entered, release = Event(), Event()
    original = SettingsWorker._run

    def hold_tail(worker):
        original(worker)
        entered.set()
        assert release.wait(15)

    monkeypatch.setattr(SettingsWorker, "_run", hold_tail)
    env = startup_product()
    real_wait = fixture_module.wait_for

    def fail_wait(predicate):
        real_wait(entered.is_set)
        assert not predicate()
        raise AssertionError("synthetic fixture watchdog")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(fixture_module, "wait_for", fail_wait)
            with pytest.raises(AssertionError, match="synthetic fixture watchdog"):
                close_startup_product(env)
        assert isValid(env.window) and isValid(env.store._thread)
        assert not env.root.qt_disposed and not env.quit_calls
    finally:
        release.set()
    close_startup_product(env)
