"""Astraの2件を実MainWindow/app.exec()/SQLiteで識別する隔離回帰。"""

import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("mode", [
    "signal_home", "signal_characters", "signal_character", "signal_conversation",
    "suspend_home", "suspend_binding", "modal_persistent", "modal_optin", "modal_revision",
    "modal_accepted", "modal_identity", "present_conversation", "resolve_character",
    "nested_navigation", "recursive_navigation", "close_navigation", "normal_navigation",
    "copy_draft", "copy_failed", "copy_selection", "copy_reentry", "copy_windows",
    "copy_clipboard_reentry",
])
def test_navigation_and_canonical_copy_in_real_event_loop(tmp_path, mode):
    result = subprocess.run([
        sys.executable, str(Path(__file__).with_name("navigation_copy_review_probe.py")),
        mode, str(tmp_path / "case"),
    ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    assert result.returncode == 0, (mode, result.returncode, result.stdout, result.stderr)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["checked"] and out["ticks"] >= 2 and not out["errors"], out
    if mode == "copy_windows":
        reader = subprocess.run([sys.executable, str(Path(__file__).with_name("clipboard_read_probe.py")),
                                 str(tmp_path / "case" / "synthetic-copy.bin")],
                                capture_output=True, text=True, timeout=10)
        assert reader.returncode == 0, reader.stderr
        assert json.loads(reader.stdout)["utf8_exact"], "clipboard body lost after producer exit"
