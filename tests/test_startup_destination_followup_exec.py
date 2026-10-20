"""P2 follow-upを独立PIDと実Qt event loopで確認する。"""

import json
from pathlib import Path
import subprocess
import sys


def test_failed_switch_stop_and_reentrant_presentation_close_in_new_process(tmp_path):
    result = subprocess.run([sys.executable, "-X", "faulthandler",
        str(Path(__file__).with_name("startup_destination_followup_exec_probe.py")), str(tmp_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)
    (tmp_path / "stdout.log").write_text(result.stdout, encoding="utf-8")
    (tmp_path / "stderr.log").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["return"] == 0 and out["provider_calls"] == 2
    assert all(out[key] for key in ("current_button_worked", "stop_exact_a", "draft_retained",
        "stale_stop_rejected", "home_reselected", "settings_closed", "settled", "chat_quiescent",
        "cleanup_complete", "destroyed_on_gui", "no_store"))
    assert out["destroyed_count"] == 8 and not any(out["native_valid"])
