"""通常起動の切替を独立PIDのQt Fake E2Eで確認する。"""

import json
from pathlib import Path
import subprocess
import sys


def test_legacy_switch_gate_stale_delivery_and_gui_cleanup_in_distinct_process(tmp_path):
    result = subprocess.run([sys.executable, "-X", "faulthandler",
        str(Path(__file__).with_name("startup_destination_correction_exec_probe.py")), str(tmp_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)
    (tmp_path / "stdout.log").write_text(result.stdout, encoding="utf-8")
    (tmp_path / "stderr.log").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    facts = json.loads(result.stdout.strip().splitlines()[-1])
    assert facts["return"] == 0 and facts["provider_calls"] == 1
    assert all(facts[key] for key in ("rejected", "stale_ignored", "reselected", "no_store",
        "settings_closed", "settled", "chat_quiescent", "cleanup_complete", "destroyed_on_gui"))
    assert facts["destroyed_count"] == 8 and not any(facts["native_valid"])
