"""Astra Navigation P2: 本文custodyに加え、取消後の実送信・保存を検証する。"""

import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("mode", [
    "late_final", "late_final_characters", "modal_clear", "modal_rebind",
    "signal", "clear_return", "final_rebind", "final_latest", "recursive_final",
    "modal_cancel_clear", "modal_cancel_rebind", "modal_latest", "modal_nested",
    "modal_revoke", "modal_revoke_bound", "modal_absent", "modal_accepted",
    "modal_during_recovery", "final_close", "modal_close",
    "create_draft",
    "preexisting_rebind", "preexisting_clear",
    "nested_home",
    "recovery_rebind", "view_aba", "recovery_home", "recovery_characters",
    "cleanup_rebind", "open_cleanup_rebind",
    "read_return_loss", "read_raise", "read_future_fail", "read_queue_loss",
    "read_stale_before", "read_stale_after", "read_retry_rebind", "read_close",
    "read_join", "send_capture_view",
    "read_retry_action_rebind",
])
def test_cancelled_navigation_remains_sendable_and_saves_exact_target(tmp_path, mode):
    result = subprocess.run([
        sys.executable, str(Path(__file__).with_name("navigation_state_consistency_probe.py")),
        mode, str(tmp_path / "case"),
    ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)
    assert result.returncode == 0, (mode, result.returncode, result.stdout, result.stderr)
    facts = json.loads(result.stdout.strip().splitlines()[-1])
    assert facts["checked"] and not facts["errors"], facts
    if mode not in ("final_close", "modal_close", "read_close", "recovery_home", "recovery_characters"):
        assert facts["sent"], "editor/display retention alone is not recovery"
