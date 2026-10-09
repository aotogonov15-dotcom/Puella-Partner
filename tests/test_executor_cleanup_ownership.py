"""Crash-safe regression coverage of exact Qt cleanup responsibility."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


CASES = [("reentry", "pool"), ("finish_loss", "pool")] + [
    (failure, resource) for failure in (
        "delete_return_loss", "retain_loss", "publication_loss", "observation_loss", "unknown")
    for resource in ("pool", "runnable")
]


@pytest.mark.parametrize("stage", ["original", "continuation"])
@pytest.mark.parametrize("failure,resource", CASES)
def test_exact_qt_cleanup_reentry_and_loss_in_subprocess(stage, failure, resource):
    script = Path(__file__).with_name("executor_cleanup_subprocess.py")
    result = subprocess.run(
        [sys.executable, str(script), stage, failure, resource],
        cwd=script.parents[1], env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, (
        f"Qt cleanup child exited {result.returncode:#x}\n{result.stdout}\n{result.stderr}")
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report["settled"] is (failure != "unknown")
    if failure != "unknown":
        assert report["calls"] == report["deleted"] == {"pool": 1, "runnable": 1}
        assert report["callbacks"] == 1
