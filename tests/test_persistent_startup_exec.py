"""別processで会話を作成し、正常終了後の別processで履歴を再開する。"""

import json
from pathlib import Path
import subprocess
import sys
from threading import Event
from time import monotonic

import pytest
from PySide6.QtCore import QLockFile, QSettings
from app.services.user_settings import SettingsWorker, UserSettings, encode, decode


def probe(mode, directory, settings=None):
    arguments = [str(settings)] if settings is not None else []
    result = subprocess.run([sys.executable, str(Path(__file__).with_name("persistent_startup_exec_probe.py")),
                             mode, str(directory), *arguments], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=25)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    return json.loads(result.stdout.strip().splitlines()[-1])


def assert_closed(result):
    assert "watchdog" not in result, result
    assert result["event_loop_return"] == 0
    assert result["qt_disposed"] and result["storage_closed"] and result["settings_closed"]
    assert all(not valid for valid in result["valid"].values())
    assert result["about"] and all(not valid for valid in result["about"][0].values())
    assert {thread for name, thread in result["destroyed"]} == {result["thread"]}


def test_separate_process_explicit_create_save_close_restart_and_resume(tmp_path):
    directory = tmp_path / "persistent"
    created = probe("create", directory)
    assert_closed(created)
    assert created["provider_calls"] == 1 and created["conversation_count"] == 1
    assert created["turns"] == [[created["main_id"], "SUCCEEDED"]]
    resumed = probe("resume", directory)
    assert_closed(resumed)
    assert resumed["main_id"] == created["main_id"]
    assert resumed["history_reopened"] and resumed["history_did_not_execute"]
    assert resumed["previous_context_reused"] and resumed["provider_calls"] == 1
    assert resumed["conversation_count"] == 1 and resumed["turns"] == created["turns"] * 2


def test_close_during_async_startup_physically_collects_storage_and_settings(tmp_path):
    assert_closed(probe("close_preparing", tmp_path / "closing"))


def await_file(path, processes):
    deadline = monotonic() + 15
    while not path.exists() and monotonic() < deadline:
        assert all(p.poll() is None for p in processes), "probe exited before synchronization"
        Event().wait(0.01)
    assert path.exists(), f"probe did not reach {path.name}"


def test_two_process_update_re_reads_snapshot_and_both_mains_reopen(tmp_path):
    settings = tmp_path / "shared.ini"
    native = QSettings(str(settings), QSettings.Format.IniFormat)
    native.setValue(SettingsWorker.KEY, encode(UserSettings()))
    native.sync()
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    script = str(Path(__file__).with_name("persistent_startup_exec_probe.py"))
    a = subprocess.Popen([sys.executable, script, "race_create", str(first), str(settings), "gate"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    b = None
    try:
        # A holds a stale candidate snapshot; B must not read/update through it.
        await_file(first / "after-read", [a])
        b = subprocess.Popen([sys.executable, script, "race_create", str(second), str(settings)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        await_file(second / "waiting-lock", [a, b])
        (first / "release-read").touch()
        created = []
        for process in (a, b):
            stdout, stderr = process.communicate(timeout=25)
            assert process.returncode == 0, (stdout, stderr)
            result = json.loads(stdout.strip().splitlines()[-1])
            assert_closed(result)
            created.append(result)
    finally:
        (first / "release-read").touch()
        for process in (a, b):
            if process is not None and process.poll() is None:
                process.communicate(timeout=25)
    native.sync()
    snapshot = decode(native.value(SettingsWorker.KEY))
    assert len(snapshot.mains) == 2
    assert {ref.conversation_id.value for ref in snapshot.mains} == {r["main_id"] for r in created}
    for directory, expected in zip((first, second), created):
        resumed = probe("resume", directory, settings)
        assert_closed(resumed)
        assert resumed["main_id"] == expected["main_id"]
        assert resumed["history_reopened"] and resumed["previous_context_reused"]


def test_gui_progress_and_appclose_during_other_process_settings_lock(tmp_path):
    settings = tmp_path / "shared.ini"
    lock = QLockFile(str(settings.resolve()) + ".product-settings.lock")
    lock.setStaleLockTime(0)
    assert lock.tryLock(0)
    try:
        result = probe("close_settings_wait", tmp_path / "waiting", settings)
        assert_closed(result)
        assert result["gui_ticks_while_waiting"] >= 5
        assert not settings.exists()
    finally:
        lock.unlock()


def test_same_character_main_sub_preserves_activation_session_runtime_lora_and_speech(tmp_path):
    result = probe("voice_switch", tmp_path / "voice")
    assert_closed(result)
    assert result["voice_preserved"] and result["lora_preserved"]
    assert result["main_reopened_with_same_activation"] and result["voice_requests"] == 2
    assert result["provider_calls"] == 2 and result["conversation_count"] == 2
    assert {row[0] for row in result["turns"]} == {result["main_id"], "d" * 32}
    assert all(row[1] == "SUCCEEDED" for row in result["turns"])
