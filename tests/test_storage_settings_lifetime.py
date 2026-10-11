"""Storage実障害終了はmetadata worker実帰還まで排他ownerを保持する。"""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from test_persistent_startup_exec import assert_closed, probe
from app.services.conversation_store import ConversationStore
from app.services.user_settings import SettingsWorker, StartupDestination, UserSettings


@pytest.mark.parametrize("stage", ["before_publication", "after_publication", "future_callback",
                                    "callback_reentry", "close_return_loss", "queue_return_loss"])
def test_real_storage_read_failure_retains_owner_through_settings_return_and_restart(tmp_path, stage):
    directory = tmp_path / stage
    created = probe("create", directory)
    assert_closed(created)
    result = subprocess.run([sys.executable, str(Path(__file__).with_name("storage_settings_lifetime_probe.py")),
                             stage, str(directory)], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=30)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["mandatory_sqlite_settled"] and out["competitor_blocked"]
    assert out["new_owner_ready_after_return"] and out["gui_ticks_while_held"] >= 5
    assert out["qt_disposed"] and out["settings_closed"] and out["storage_closed"]
    assert out["provider_calls"] == 0 and out["main_id"] == created["main_id"]
    if stage == "callback_reentry":
        assert out["self_wait_rejected"]
    if stage == "close_return_loss":
        assert out["admission_close_return_loss_recovered"]
    resumed = probe("resume", directory)
    assert_closed(resumed)
    assert resumed["main_id"] == created["main_id"] and resumed["history_reopened"]
    assert resumed["previous_context_reused"]


def test_registration_return_loss_keeps_exact_worker_owned_and_stops_admission(qapp, tmp_path, monkeypatch):
    store = ConversationStore(app_root=tmp_path / "PuellaPartner")
    assert store.start().result(10).ready
    worker = SettingsWorker(ini_path=tmp_path / "settings.ini", store=store)
    assert worker.submit("load").result(5) == UserSettings()
    register = store.register_owner_release_worker
    def lose_registration_return(thread, close):
        assert register(thread, close)
        raise RuntimeError("injected registration return loss")
    monkeypatch.setattr(store, "register_owner_release_worker", lose_registration_return)
    try:
        with pytest.raises(RuntimeError, match="registration return loss"):
            worker.submit("destination", StartupDestination.LAST_CONVERSATION)
        assert store._owner_release_workers[worker._thread] == worker.close
        assert not (tmp_path / "settings.ini").exists()
        assert register(worker._thread, worker.close)  # exact registration is replayable
        with pytest.raises(ValueError, match="closer changed"):
            register(worker._thread, lambda: None)
    finally:
        store.close()
        assert worker.physically_closed and store.observe().physically_closed
        assert store.dispose_qt_resources()


def test_unregistered_read_only_worker_is_independent_of_closed_storage(qapp, tmp_path):
    store = ConversationStore(app_root=tmp_path / "PuellaPartner")
    store.close()  # no Storage owner acquired, no write can be admitted
    worker = SettingsWorker(ini_path=tmp_path / "settings.ini", store=store)
    try:
        assert worker.submit("load").result(5) == UserSettings()
        assert not store._owner_release_workers
        with pytest.raises(RuntimeError, match="ownership"):
            worker.submit("destination", StartupDestination.LAST_CONVERSATION)
    finally:
        worker.close()
        worker._thread.join(5)
        assert worker.physically_closed


def test_worker_start_return_loss_closes_thread_without_orphan(qapp, tmp_path, monkeypatch):
    from threading import Thread
    original = Thread.start
    started = []
    def lose_start_return(thread):
        result = original(thread)
        if thread.name == "PuellaUserSettings":
            started.append(thread)
            raise RuntimeError("injected worker start return loss")
        return result
    monkeypatch.setattr(Thread, "start", lose_start_return)
    with pytest.raises(RuntimeError, match="start return loss"):
        SettingsWorker(ini_path=tmp_path / "settings.ini")
    assert len(started) == 1
    started[0].join(5)
    assert not started[0].is_alive()
