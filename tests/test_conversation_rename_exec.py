"""実app.exec(): main/sub rename保存→正常終了→別PIDで一覧・履歴再開。"""

import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("long_checkpoint", [False, True], ids=["root", "long"])
def test_pre_initial_queue_stop_retains_body_and_product_shutdown(tmp_path, long_checkpoint):
    directory = tmp_path / "pre-queue-stop"
    if long_checkpoint:
        # Keep SQLite/INI paths modest, while the digest-bearing checkpoint
        # filename crosses MAX_PATH even with a short pytest basetemp.
        directory /= "long-" + "x" * max(1, 140 - len(str(directory.absolute())) - 6)
    result = subprocess.run([sys.executable, str(Path(__file__).with_name("rename_shutdown_exec_probe.py")),
        str(directory)], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["checked"] and not out["errors"] and "watchdog" not in out, out
    if long_checkpoint:
        assert out["checkpoint_path_length"] > 260, out
    assert out["event_loop_return"] == 0 and out["qt_disposed"] and out["storage_closed"] and out["settings_closed"]
    assert out["startup_settled"] and out["shutdown_settled"] and out["provider_calls"] == out["turns"] == 0
    assert out["original_copy_preserved"] and out["about"] and all(all(f.values()) for f in out["about"])
    assert out["all_native_destroyed"] and out["destroyed_on_owner"] and out["physical_at_destruction"]
    assert out["tracked_count"] == out["destroyed_count"] and all(not v for v in out["valid"].values())
    assert {"accepted_before_initial_queue", "stop_retained", "close_preflight_protected", "durable_copy_verified",
            "explicit_disposition_settled", "appclose_latched", "about_to_quit", "event_loop_return"} <= set(out["stages"])


def test_rename_survives_normal_appclose_and_distinct_process_restart(tmp_path):
    facts = []
    for mode in ("create", "resume"):
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("sub_conversation_exec_probe.py")),
            mode, str(tmp_path / "rename"), "rename"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30)
        assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
        out = json.loads(result.stdout.strip().splitlines()[-1])
        assert out["checked"] and out["rename_checked"] and not out["errors"] and "watchdog" not in out, out
        assert out["event_loop_return"] == 0 and out["qt_disposed"] and out["storage_closed"] and out["settings_closed"]
        assert all(not valid for valid in out["valid"].values())
        assert out["provider_calls"] == 1 and out["context_correct"] and out["history_did_not_execute"]
        assert out["empty_durable"] and out["main_default"] and out["conversation_count"] == 3
        assert out["titles"][out["ids"]["main"]] == "日本語🌸メイン"
        assert out["titles"][out["ids"]["saved"]] == "保存したサブ会話"
        assert out["titles"][out["ids"]["empty"]] == "新しい会話"
        assert len(out["turns"]) == len(facts) + 1
        assert all(row == [out["ids"]["saved"], "SUCCEEDED"] for row in out["turns"])
        facts.append(out)
    assert facts[0]["pid"] != facts[1]["pid"]
    assert facts[0]["ids"] == facts[1]["ids"] and facts[1]["history_restored"]
