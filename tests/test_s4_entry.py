"""Actual S4 CLI subprocess checks; no inherited credentials or real sockets."""
import json
from pathlib import Path
import subprocess
import sys

import pytest


def run_probe(tmp_path, scenario, *, sandbox=None):
    root = Path(__file__).resolve().parents[1]
    sandbox = tmp_path / "trial-sandbox" if sandbox is None else sandbox
    environment = {
        "SYSTEMROOT": "C:/Windows", "WINDIR": "C:/Windows", "PATH": "C:/Windows/System32",
        "TEMP": str(tmp_path), "TMP": str(tmp_path), "PYTHONPATH": str(root), "PYTHONIOENCODING": "utf-8",
        "QT_QPA_PLATFORM": "offscreen", "OPENAI_API_KEY": "synthetic-environment-secret",
        "OPENAI_CUSTOM_HEADERS": "Authorization: synthetic-environment-secret",
        "HTTP_PROXY": "http://synthetic.invalid:9999", "HTTPS_PROXY": "http://synthetic.invalid:9999",
        "SSLKEYLOGFILE": str(tmp_path / "forbidden.keylog"), "SSL_CERT_FILE": "synthetic-forbidden-ca",
        "PUELLA_ENABLE_LIVE": "1",
    }
    process = subprocess.run([sys.executable, "-B", str(root / "tests" / "s4_exec_probe.py"),
                              scenario, str(sandbox)], cwd=root, env=environment,
                             capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert process.returncode == 0, process.stdout + process.stderr
    evidence = json.loads(process.stdout.strip())
    assert evidence["pass"] is True
    assert evidence["environment_lookups"] == 0 and evidence["network_attempts"] == 0
    assert evidence["credential_file_reads"] == 0 and evidence["forbidden_imports"] == 0
    assert not (tmp_path / "forbidden.keylog").exists()
    assert "synthetic-private" not in process.stdout + process.stderr
    return evidence


@pytest.mark.parametrize("scenario", ["default", "preview", "live", "invalid-key", "invalid-limit", "invalid-mode", "missing-sandbox"])
def test_actual_cli_preview_and_refusal_have_no_network_credentials_or_files(tmp_path, scenario):
    proof = run_probe(tmp_path, scenario)
    assert proof["exit_code"] == (0 if scenario in ("default", "preview") else 2)


def test_cli_preview_fingerprint_matches_fresh_process_offline_trial_and_reuse_is_refused(tmp_path):
    planned = run_probe(tmp_path, "preview")
    execution = run_probe(tmp_path, "offline")
    assert execution["plan_sha256"] == planned["plan_sha256"]
    assert execution["normal_exit"] and execution["trial_passed"] and execution["post_attempts"] == 2
    refused = run_probe(tmp_path, "reuse")
    assert refused["exit_code"] == 2


def test_actual_cli_reports_cleanup_wait_then_manual_retry_closes_without_second_post(tmp_path):
    proof = run_probe(tmp_path, "offline-close-block")
    assert proof["exit_code"] == 2 and proof["normal_exit"] is True
    assert proof["trial_passed"] is False and proof["post_attempts"] == 1
    assert proof["waiting_observed"] is True and proof["manual_retries"] == 1


def test_actual_offline_gui_entry_uses_same_fixed_two_request_trial(tmp_path):
    proof = run_probe(tmp_path, "offline-gui")
    assert proof["exit_code"] == 0 and proof["normal_exit"] and proof["trial_passed"]
    assert proof["post_attempts"] == 2
