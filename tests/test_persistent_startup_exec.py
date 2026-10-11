"""別processで会話を作成し、正常終了後の別processで履歴を再開する。"""

import json
from pathlib import Path
import subprocess
import sys

import pytest


def probe(mode, directory):
    result = subprocess.run([sys.executable, str(Path(__file__).with_name("persistent_startup_exec_probe.py")),
                             mode, str(directory)], capture_output=True, text=True,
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
