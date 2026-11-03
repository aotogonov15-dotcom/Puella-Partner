"""Exercise the real S5 CLI in fresh processes without inherited credentials."""
import json
from pathlib import Path
import subprocess
import sys

import pytest


def run_probe(tmp_path, scenario):
    root = Path(__file__).resolve().parents[1]
    sandbox = tmp_path / "trial-sandbox"
    environment = {
        "SYSTEMROOT": "C:/Windows", "WINDIR": "C:/Windows", "PATH": "C:/Windows/System32",
        "TEMP": str(tmp_path), "TMP": str(tmp_path), "PYTHONPATH": str(root),
        "PYTHONIOENCODING": "utf-8", "QT_QPA_PLATFORM": "offscreen",
        "OPENAI_API_KEY": "synthetic-environment-secret",
        "OPENAI_CUSTOM_HEADERS": "Authorization: synthetic-environment-secret",
        "HTTP_PROXY": "http://synthetic.invalid:9999", "HTTPS_PROXY": "http://synthetic.invalid:9999",
        "SSLKEYLOGFILE": str(tmp_path / "forbidden.keylog"), "SSL_CERT_FILE": "synthetic-forbidden-ca",
        "PUELLA_ENABLE_LIVE": "1", "PUELLA_S5_LIVE": "1",
    }
    process = subprocess.run(
        [sys.executable, "-B", str(root / "tests" / "s5_exec_probe.py"), scenario, str(sandbox)],
        cwd=root, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert process.returncode == 0, process.stdout + process.stderr
    evidence = json.loads(process.stdout.strip())
    assert evidence["pass"] is True
    for field in ("environment_lookups", "network_attempts", "credential_file_reads",
                  "registry_attempts", "forbidden_imports"):
        assert evidence[field] == 0
    assert not (tmp_path / "forbidden.keylog").exists()
    assert "synthetic-private" not in process.stdout + process.stderr
    return evidence


@pytest.mark.parametrize("scenario", [
    "default", "preview", "live", "invalid-key", "invalid-limit",
    "invalid-mode", "missing-sandbox", "gui-without-offline",
])
def test_cli_preview_and_refusal_do_not_acquire_credentials_or_perform_io(tmp_path, scenario):
    proof = run_probe(tmp_path, scenario)
    assert proof["exit_code"] == (0 if scenario in ("default", "preview") else 2)


def test_cli_full_rehearsal_matches_fixed_preview_and_refuses_sandbox_reuse(tmp_path):
    preview = run_probe(tmp_path, "preview")
    execution = run_probe(tmp_path, "offline")
    assert execution["normal_exit"] and execution["trial_passed"] and execution["post_attempts"] == 2
    assert execution["plan_sha256"] == preview["plan_sha256"]
    refused = run_probe(tmp_path, "reuse")
    assert refused["exit_code"] == 2


def test_offline_gui_uses_same_two_request_trial_without_real_registry_or_sockets(tmp_path):
    proof = run_probe(tmp_path, "offline-gui")
    assert proof["normal_exit"] and proof["trial_passed"] and proof["post_attempts"] == 2
