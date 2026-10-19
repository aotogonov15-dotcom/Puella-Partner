"""一覧から選択→保存→正常終了→別process再選択→続行の製品E2E。"""

import json
from pathlib import Path
import subprocess
import sys


def test_list_selection_cross_process_restart_and_continue(tmp_path):
    directory = tmp_path / "list"
    facts = []
    for mode in ("create", "resume"):
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("conversation_list_exec_probe.py")),
                                 mode, str(directory)], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=30)
        assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
        out = json.loads(result.stdout.strip().splitlines()[-1])
        assert out["checked"] and not out["errors"] and "watchdog" not in out, out
        assert out["event_loop_return"] == 0
        assert out["qt_disposed"] and out["storage_closed"] and out["settings_closed"]
        assert all(not valid for valid in out["valid"].values())
        assert out["provider_calls"] == 1 and out["history_did_not_execute"] and out["context_correct"]
        assert out["main_default"] and out["conversation_count"] == 3
        assert len(out["turns"]) == len(facts) + 1
        assert all(row[0] == "b" * 32 and row[1] == "SUCCEEDED" for row in out["turns"])
        facts.append(out)
    assert facts[0]["pid"] != facts[1]["pid"]
    assert facts[0]["main"] == facts[1]["main"]
    assert set(facts[0]["listed"]) == set(facts[1]["listed"]) and facts[1]["history_restored"]
    assert facts[1]["listed"][0] == "b" * 32  # appended Turn advances updated_at
