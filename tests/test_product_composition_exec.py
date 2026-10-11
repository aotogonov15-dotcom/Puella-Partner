"""Qt abortも親pytestから隔離して、実event-loop終了時のcustodyを検証する。"""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


def probe(tmp_path, mode, target="tts"):
    script = Path(__file__).with_name("product_composition_exec_probe.py")
    result = subprocess.run([sys.executable, str(script), mode, target, str(tmp_path / "case")],
                            cwd=script.parents[1], env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.startswith("{")]
    assert len(lines) == 1, result.stdout
    return json.loads(lines[0])


@pytest.mark.parametrize("target", ["orchestrator", "sessions", "tts", "player", "activation", "close", "root"])
@pytest.mark.parametrize("mode", ["false_before", "raise_before", "raise_after", "false_after",
                                 "true_without_delete", "reenter"])
def test_real_exec_disposal_proves_every_native_before_event_loop_returns(tmp_path, mode, target):
    out = probe(tmp_path, mode, target)
    assert out["event_loop_return"] == 0 and not out.get("watchdog"), out
    assert out["qt_disposed"] and out["storage_closed"] and not any(out["valid"].values()), out
    assert len(out["about"]) == 1 and not any(out["about"][0].values()), out
    assert len(out["destroyed"]) == len(out["valid"]), out
    assert all(thread == out["owner_thread"] for _, thread in out["destroyed"]), out
    if mode in ("false_before", "raise_before", "true_without_delete"):
        assert out["retained_before_recovery"] and out["driver_retained"], out
    if mode == "reenter":
        assert out["nested"] == [False], out


def test_real_exec_complete_finalizer_return_loss_keeps_retry_driver(tmp_path):
    out = probe(tmp_path, "finalizer_return_loss")
    assert out["failures"] == 1 and out["event_loop_return"] == 0, out
    assert out["qt_disposed"] and not any(out["valid"].values()), out
    assert len(out["about"]) == 1 and not any(out["about"][0].values()), out


def test_real_exec_late_body_stays_blocked_with_control_owners_retained(tmp_path):
    out = probe(tmp_path, "late_body")
    assert out["event_loop_return"] == 93 and out["watchdog"], out
    assert out["blocked"] and out["late_retained"] and out["controls_retained"], out
    assert not out["qt_disposed"] and not out["valid"]["window"], out


@pytest.mark.parametrize("target", ["tts", "close", "root"])
def test_real_exec_late_control_body_after_disposal_keeps_driver_and_barrier(tmp_path, target):
    out = probe(tmp_path, "late_control_body", target)
    assert out["event_loop_return"] == 93 and out["blocked"] and out["late_retained"], out
    assert out["driver_retained"] and not out["qt_disposed"] and not out["valid"][target], out


def test_real_exec_normal_close_destroys_all_owners_before_about_to_quit(tmp_path):
    out = probe(tmp_path, "normal")
    assert out["event_loop_return"] == 0 and out["qt_disposed"] and not any(out["valid"].values()), out
    assert len(out["about"]) == 1 and not any(out["about"][0].values()), out


def test_real_exec_shutdown_callback_reentry_defers_control_destruction_until_frame_returns(tmp_path):
    out = probe(tmp_path, "shutdown_callback_reentry")
    assert out["controls_retained_in_callback"] and out["quit_deferred_in_callback"], out
    assert out["event_loop_return"] == 0 and out["qt_disposed"] and not any(out["valid"].values()), out


def test_real_exec_delayed_driver_callback_remains_python_safe_after_native_disposal(tmp_path):
    out = probe(tmp_path, "delayed_driver_after_native_disposal")
    assert out["delayed_callback_ran"] and out["driver_native_destroyed_at_callback"], out
    assert out["scheduled_callback_owner_retained"] and out.get("callback_custody_ran"), out
    assert out["event_loop_return"] == 0 and out["qt_disposed"] and not any(out["valid"].values()), out


def test_real_exec_unselected_rejection_resends_current_selection_without_edit(tmp_path):
    out = probe(tmp_path, "unselected_retry")
    assert out["first"] == "rejected" and out["accepted"] == "accepted", out
    assert out["current_target"] and out["same_revision"], out
    assert out["provider_calls"] == out["saved_turns"] == 1, out
    assert out["event_loop_return"] == 0 and not any(out["valid"].values()), out
