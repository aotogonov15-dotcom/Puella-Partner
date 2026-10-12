"""Astra P2: transient failure -> explicit recovery -> exact actual send/save."""

import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("mode", [
    "remember_native_fail", "remember_submit_fail", "remember_return_loss", "remember_no_job",
    "remember_submit_return_loss",
    "remember_no_future",
    "remember_retry_recursive", "remember_retry_rebind", "remember_retry_close", "remember_revoke",
    "remember_stale_failure",
    "history_invalid", "history_invalid_store", "history_invalid_target", "history_invalid_type",
    "history_invalid_session", "history_invalid_revision",
    "history_preparation_fail", "history_no_job", "history_retry_recursive", "history_retry_rebind",
    "history_retry_close", "history_stale_failure",
])
def test_failed_navigation_explicit_recovery_remains_sendable(tmp_path, mode):
    result = subprocess.run([
        sys.executable, str(Path(__file__).with_name("navigation_failure_recovery_probe.py")),
        mode, str(tmp_path / "case"),
    ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)
    assert result.returncode == 0, (mode, result.returncode, result.stdout, result.stderr)
    facts = json.loads(result.stdout.strip().splitlines()[-1])
    assert facts["checked"] and not facts["errors"], facts
    if not mode.endswith("retry_close"):
        assert facts["sent"] and facts["failure_recovery_verified"], facts
