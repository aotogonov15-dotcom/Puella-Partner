"""fake provider/TTS/mediaとtemporary保存先。実利用・native寿命をprocess隔離する。"""

import json
from pathlib import Path
import subprocess
import sys

import pytest


def probe(mode, directory):
    result = subprocess.run([sys.executable, "-X", "faulthandler",
        str(Path(__file__).with_name("product_readiness_probe.py")), mode, str(directory)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    return json.loads(result.stdout.strip().splitlines()[-1])


def assert_closed(out):
    assert "watchdog" not in out, out
    assert out["event_loop_return"] == 0
    assert out["qt_disposed"] and out["storage_closed"] and out["workers_returned"]
    assert all(not value for value in out["valid"].values())
    assert {thread for name, thread in out["destroyed"]} == {out["gui_thread"]}
    assert out["gc_collections"] > 0


@pytest.mark.parametrize("mode", ["settings_start_fail", "settings_return_loss"])
def test_settings_launch_failure_is_visible_and_keeps_product_close_owner(tmp_path, mode):
    out = probe(mode, tmp_path / mode)
    assert_closed(out)
    assert out["factory_returned"] and out["visible_start_error"] and out["sending_disabled"]
    assert out["settings_closed"] and out["provider_calls"] == 0
    if mode == "settings_return_loss":
        assert out["close_waited_for_settings_return"] and out["gui_ticks_while_held"] == 5


def test_native_storage_start_return_loss_does_not_fabricate_physical_close(tmp_path):
    out = probe("storage_return_loss", tmp_path / "storage")
    assert_closed(out)
    assert out["running_not_falsely_closed"] and out["start_ready"]
    assert out["settings_closed"] and out["provider_calls"] == 0


def test_native_storage_unstarted_failure_stays_closed_with_visible_error(tmp_path):
    out = probe("storage_start_fail", tmp_path / "unstarted")
    assert_closed(out)
    assert out["factory_returned"] and not out["start_ready"]
    assert out["visible_start_error"] and out["sending_disabled"]
    assert out["settings_closed"] and out["provider_calls"] == 0


def test_permission_startup_has_no_legacy_fallback_and_can_close_with_gc(tmp_path):
    out = probe("permission", tmp_path / "permission")
    assert_closed(out)
    assert out["factory_returned"] and not out["start_ready"]
    assert out["failure"] == "PERMISSION" and out["sending_disabled"]
    assert out["settings_closed"] and out["provider_calls"] == 0


def test_repeated_chat_speech_save_user_close_restart_context_with_worker_gc(tmp_path):
    directory = tmp_path / "chat"
    created = probe("repeat", directory)
    assert_closed(created)
    assert created["factory_returned"] and created["history_only_no_execution"]
    assert created["provider_calls"] == created["speech_requests"] == created["playback_starts"] == 3
    assert created["conversation_count"] == 1
    assert created["turns"] == [[seq, "SUCCEEDED"] for seq in range(1, 4)]
    resumed = probe("resume", directory)
    assert_closed(resumed)
    assert resumed["factory_returned"] and resumed["history_only_no_execution"]
    assert resumed["provider_calls"] == resumed["speech_requests"] == resumed["playback_starts"] == 1
    assert resumed["conversation_count"] == 1
    assert resumed["conversation_id"] == created["conversation_id"]
    assert resumed["turns"] == [[seq, "SUCCEEDED"] for seq in range(1, 5)]
    assert resumed["checkpoints"][0]["context_pairs"] == 3
