"""pre-import Native Isolation下のWindows実Qt送信イベントとStore/終了照合。"""

import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("mode", ["fake", "fake_hold", "real_save", "real_withdraw", "sealed"])
def test_windows_mouse_send_receipt_terminal_and_normal_appclose(tmp_path, mode):
    directory = tmp_path / mode
    result = subprocess.run([sys.executable, str(Path(__file__).with_name("normal_gui_send_probe.py")),
        mode, str(directory)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=28)
    (tmp_path / (mode + "-stdout.log")).write_text(result.stdout, encoding="utf-8")
    (tmp_path / (mode + "-stderr.log")).write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["platform"] == "windows" and out["visible"] and out["ready"]
    assert out["input_events"] == ["MouseButtonPress", "MouseButtonRelease", "clicked"]
    diagnostics = out["send_diagnostics"]
    assert [item["event"] for item in diagnostics[:2]] == ["mouse_press", "mouse_release"]
    assert {item["event"] for item in diagnostics[2:]} == {"clicked", "receipt"} and len(diagnostics) == 4
    assert all(item["observation"] == "observed" and item["atomic"] is False for item in diagnostics)
    assert diagnostics[0]["send_enabled"] and diagnostics[0]["startup_ready"] and diagnostics[0]["ui_accepting"]
    assert all(row["mouse_button"] == "left" and row["pointer_inside"] for row in diagnostics[:2])
    assert not diagnostics[0]["button_down"] and diagnostics[1]["button_down"]
    canonical = next(item for item in diagnostics if item["event"] == "receipt")
    assert canonical["has_request"] is (mode in {"fake", "fake_hold", "sealed"})
    assert canonical["canonical_receipt_observed"]
    assert not out["failures"] and "watchdog" not in out
    assert out["event_loop_return"] == 0 and all(out["checks"].values())
    assert out["destroyed_on_owner_thread"]
    assert len(out["quit_checks"]) == len(out["about_checks"]) == 1
    assert all(out["quit_checks"][0].values()) and all(out["about_checks"][0].values())
    stages = out["stages"]
    assert stages.index("editor") < stages.index("input")
    if mode in {"fake", "fake_hold"}:
        if mode == "fake_hold":
            assert out["down_after_hold"]
        assert out["receipt"] == "accepted" and out["terminal"] == "SUCCEEDED"
        assert out["exact_request"] and out["attempts_settled"]
        assert out["display_matches_store"] and out["final_only_speech"]
        assert out["wire_calls"] == out["speech_feed_calls"] == 1
        assert out["speech_requests"] == out["playback_starts"] > 0
        expected = ["request", "turn", "initial_attempt", "provider_gate", "provider", "terminal_attempt"]
        assert [stages.index(label) for label in expected] == sorted(stages.index(label) for label in expected)
    elif mode == "sealed":
        assert out["receipt"] == "accepted" and out["terminal"] == "FAILED"
        assert out["terminal_reason"] == "provider_error"
        assert out["sealed_before_credential"] and out["wire_calls"] == out["speech_feed_calls"] == 0
    else:
        assert out["receipt"] == "rejected" and out["reason"] == "not_ready"
        assert out["draft_retained"] and out["close_rejects_submit"]
        assert out["saved_draft_matches"] is (mode == "real_save")
        assert out["wire_calls"] == out["speech_feed_calls"] == 0
        assert not any(label in stages for label in ("request", "turn", "initial_attempt", "provider"))
