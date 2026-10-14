"""Startup construction custodyとC1AX再入・物理帰還の隔離回帰。"""

import json
from pathlib import Path
import subprocess
import sys

import pytest


def probe(mode, directory):
    child = subprocess.run([sys.executable, "-X", "faulthandler", str(Path(__file__).with_name("startup_custody_probe.py")),
        mode, str(directory)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    expected = 0 if mode.startswith("retry") else 1
    assert child.returncode == expected, (child.returncode, child.stdout, child.stderr)
    out = json.loads(child.stdout.strip().splitlines()[-1])
    assert "watchdog" not in out and out["qt_disposed"] and out["storage_closed"], out
    assert out["settings_returned"] and not any(out["valid"]) and not out["store_native_valid"], out
    assert {thread for name, thread in out["destroyed"]} == {out["gui_thread"]}
    assert out["provider_calls"] == 0
    return out


@pytest.mark.parametrize("mode", ["invalid_config", "active_invalid_config", "active_catalogue", "mainwindow_before", "mainwindow_after",
    "window_factory_after", "active_window_factory_after", "active_retry_during_build",
    "product_before", "product_after", "product_file_after", "close_before", "close_after", "bind_before", "bind_after", "bind_close_reentry",
    "settings_before", "settings_after", "guard_before", "guard_after", "startup_before", "startup_after", "startup_menu",
    "storage_after", "storage_close_reentry", "delete_return_loss", "close_api_return_loss", "prepare_before", "prepare_after",
    "tts_before", "tts_after", "player_before", "player_after"])
def test_factory_boundary_keeps_original_error_and_cleans_exact_native_owners(tmp_path, mode):
    out = probe(mode, tmp_path / mode)
    assert not out["factory_returned"] and out["exception"] == ("OpenAIChatServiceError" if "invalid_config" in mode else "RuntimeError")
    if mode in ("storage_after", "storage_close_reentry"):
        assert out["gui_ticks_while_storage_held"] == 5
    if mode == "product_file_after":
        assert out["gui_ticks_while_file_held"] == 5
    if mode == "active_retry_during_build":
        assert out["retry_rejected_during_build"]


@pytest.mark.parametrize("mode", ["retry_start_before", "retry_start_after", "retry_start_close_reentry", "retry_start_recover", "retry_settings_before", "retry_settings_after",
    "retry_guard_before", "retry_guard_after"])
def test_c1ax_worker_custody_survives_retry_boundary_and_appclose(tmp_path, mode):
    out = probe(mode, tmp_path / mode)
    assert out["factory_returned"] and out["event_loop_return"] == 0
    assert out["worker_count"] == out["worker_count_at_close"] == (3 if mode == "retry_start_recover" else 2)
    if mode in ("retry_start_before", "retry_start_after", "retry_start_close_reentry"):
        assert out["same_worker_retained"] and out["canonical_worker_retained"]
    if mode in ("retry_start_after", "retry_start_close_reentry"):
        assert out["close_blocked_until_return"] and out["gui_ticks_while_worker_held"] == 5
    if mode == "retry_start_recover":
        assert out["regenerated_after_return"] and out["gui_ticks_while_worker_held"] == 5
