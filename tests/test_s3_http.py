"""Real HTTPX/httpcore/h11 contracts under a socket-free synthetic backend."""
import json
from pathlib import Path
import subprocess
import sys

import pytest


SCENARIOS = [
    "content-length", "chunked", "tls-distinct", "timeouts", "one-request", "no-default-backend",
    "bad-host", "bad-port", "bad-scheme", "bad-path", "bad-query", "bad-userinfo", "bad-fragment", "bad-method",
    "cancel-connect", "cancel-tls", "cancel-write", "cancel-read",
    "deadline-connect", "deadline-tls", "deadline-write", "deadline-read",
    "connect-timeout", "read-timeout", "write-timeout", "connect-error", "tls-error",
    "close-after-eof", "close-pool", "close-tls-failure", "close-two-failures",
    "client-success", "client-chunked", "client-byte-split", "client-error-body", "client-bad-content-type", "client-compressed",
    "client-status-401", "client-status-403", "client-status-429", "client-status-500", "client-status-503",
    "client-status-301", "client-status-302", "client-status-307", "client-status-308",
    "client-heartbeat-cancel", "client-heartbeat-deadline", "client-body-read-timeout",
    "generation-close-once", "generation-close-twice", "generation-close-tls",
]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_http_transport_with_real_h11_and_no_socket_or_environment_credentials(tmp_path, scenario):
    root = Path(__file__).resolve().parents[1]
    environment = {
        "SYSTEMROOT": "C:/Windows", "WINDIR": "C:/Windows", "PATH": "C:/Windows/System32",
        "TEMP": str(tmp_path), "TMP": str(tmp_path), "PYTHONPATH": str(root), "PYTHONIOENCODING": "utf-8",
        "OPENAI_API_KEY": "synthetic-not-real", "OPENAI_CUSTOM_HEADERS": "X-Synthetic: forbidden",
        "HTTP_PROXY": "http://synthetic.invalid:9999", "HTTPS_PROXY": "http://synthetic.invalid:9999",
        "SSLKEYLOGFILE": str(tmp_path / "must-not-exist.keylog"), "SSL_CERT_FILE": "synthetic-forbidden-ca",
    }
    result = subprocess.run([sys.executable, "-B", str(root / "tests" / "s3_http_probe.py"), scenario],
                            cwd=root, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    evidence = json.loads(result.stdout.strip())
    assert evidence == {"scenario": scenario, "pass": True, "environment_lookups": 0, "network_attempts": 0}
    assert not (tmp_path / "must-not-exist.keylog").exists()
    assert "synthetic-private" not in result.stdout + result.stderr