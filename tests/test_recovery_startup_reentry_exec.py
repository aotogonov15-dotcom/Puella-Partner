"""Both historical completion routes must return from real Qt in a new PID."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("mode", ["restore", "abandon_next_start"])
def test_recovery_send_and_physical_close_in_distinct_qt_process(tmp_path, mode):
    probe = Path(__file__).with_name("recovery_startup_reentry_exec_probe.py")
    result = subprocess.run([sys.executable, "-B", "-X", "faulthandler", str(probe), mode,
        str(tmp_path / mode)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40)
    assert result.returncode == 0, (result.stdout, result.stderr)
    observed = json.loads(result.stdout.strip().splitlines()[-1])
    assert observed["pid"] != os.getpid() and observed["mode"] == mode
    assert observed["provider_calls"] == 1
    assert all(observed[key] for key in ("event_loop_returned", "native_disposed", "store_closed",
        "settings_closed", "file_settled", "history_reopened_without_provider", "original_id_seq_and_continuation"))


@pytest.mark.parametrize("boundary", ["before", "after", "close"])
def test_native_title_failure_and_shutdown_in_distinct_qt_process(tmp_path, boundary):
    probe = Path(__file__).with_name("recovery_startup_reentry_exec_probe.py")
    result = subprocess.run([sys.executable, "-B", "-X", "faulthandler", str(probe), "restore",
        str(tmp_path / boundary), boundary], capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=40)
    assert result.returncode == 0, (result.stdout, result.stderr)
    observed = json.loads(result.stdout.strip().splitlines()[-1])
    assert observed["pid"] != os.getpid() and observed["open_normal_sql"] == 1
    assert observed["title_calls"] == (2 if boundary == "before" else 1)
    assert observed["provider_calls"] == (0 if boundary == "close" else 1)
    assert all(observed[key] for key in ("event_loop_returned", "native_disposed", "store_closed",
        "settings_closed", "file_settled"))
    if boundary != "close":
        assert observed["history_reopened_without_provider"] and observed["original_id_seq_and_continuation"]
