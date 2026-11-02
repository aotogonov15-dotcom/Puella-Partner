"""S3 actual entry processes use a synthetic environment and never open sockets."""
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("provider", ["fake", "openai-offline", "http-offline"])
def test_actual_s3_entry_roundtrip_stop_switch_close_and_restart(tmp_path, provider):
    root = Path(__file__).resolve().parents[1]
    environment = {"QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(root), "SYSTEMROOT": "C:/Windows",
                   "WINDIR": "C:/Windows", "PATH": "C:/Windows/System32", "TEMP": str(tmp_path),
                   "TMP": str(tmp_path), "PYTHONIOENCODING": "utf-8"}
    for restart in (False, True):
        args = [sys.executable, "-B", str(root / "tests" / "s3_gui_exec_probe.py"),
                str(tmp_path / "entry-sandbox"), "--provider", provider]
        if restart:
            args.append("--restart")
        result = subprocess.run(args, cwd=root, env=environment, capture_output=True,
                                text=True, encoding="utf-8", timeout=20)
        assert result.returncode == 0, result.stdout + result.stderr
        assert '"normal_exit": true' in result.stdout
        assert '"network_attempts": 0' in result.stdout
        assert '"credential_lookups": 0' in result.stdout


def test_live_entry_is_closed_before_sandbox_or_credential_or_transport(tmp_path, monkeypatch, capsys):
    from app.s3.__main__ import main
    from app.s1.storage import Sandbox
    def forbidden(*args, **kwargs):
        raise AssertionError("must not prepare sandbox")
    monkeypatch.setattr(Sandbox, "prepare", forbidden)
    with pytest.raises(SystemExit) as error:
        main(["--provider", "openai", "--sandbox", str(tmp_path / "absent"), "--create"])
    assert error.value.code == 2
    assert not (tmp_path / "absent").exists()
    assert "CLOSED" in capsys.readouterr().err


@pytest.mark.parametrize("arguments", [
    ["--model", ""], ["--max-output-tokens", "0"], ["--read-timeout", "nan"],
    ["--read-timeout", "5", "--total-timeout", "1"],
])
def test_invalid_http_settings_refuse_before_sandbox(tmp_path, arguments):
    from app.s3.__main__ import main
    with pytest.raises(SystemExit) as error:
        main(["--sandbox", str(tmp_path / "absent"), "--create"] + arguments)
    assert error.value.code == 2 and not (tmp_path / "absent").exists()
