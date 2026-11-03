"""Normal S7 entry replaces S6 CLI denial with a disabled, key-free GUI."""
import json
from pathlib import Path
import subprocess
import sys

import pytest


def run_entry(tmp_path, scenario):
    root = Path(__file__).resolve().parents[1]
    target = tmp_path / "normal-data"
    environment = {
        "SYSTEMROOT": "C:/Windows", "WINDIR": "C:/Windows", "PATH": "C:/Windows/System32",
        "TEMP": str(tmp_path), "TMP": str(tmp_path), "PYTHONPATH": str(root),
        "PYTHONIOENCODING": "utf-8", "QT_QPA_PLATFORM": "offscreen",
        "LOCALAPPDATA": str(tmp_path / "forbidden-appdata"),
        "OPENAI_API_KEY": "synthetic-private-environment-key",
        "OPENAI_CUSTOM_HEADERS": "Authorization: synthetic-private-environment-key",
        "HTTP_PROXY": "http://synthetic.invalid:9999", "HTTPS_PROXY": "http://synthetic.invalid:9999",
        "SSLKEYLOGFILE": str(tmp_path / "forbidden.keylog"),
        "PUELLA_ENABLE_LIVE": "1", "PUELLA_NORMAL_LIVE": "1", "PUELLA_S5_LIVE": "1",
    }
    process = subprocess.run([sys.executable, "-B", str(root / "tests/s7_exec_probe.py"), scenario, str(target)],
        cwd=root, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=25)
    assert process.returncode == 0, process.stdout + process.stderr
    result = json.loads(process.stdout.strip())
    assert result["pass"] and result["normal_exit"]
    for field in ("native_registry_attempts", "network_attempts", "credential_file_reads",
            "credential_environment_lookups", "forbidden_imports"):
        assert result[field] == 0
    assert "synthetic-private" not in process.stdout + process.stderr
    assert not (tmp_path / "forbidden-appdata").exists()
    assert not (tmp_path / "forbidden.keylog").exists()
    return result


def test_openai_cli_displays_closed_gui_without_source_or_turn_on_new_and_existing_target(tmp_path):
    # Replaces S6's live/live-existing exit-2 expectations with S7's closed GUI.
    for scenario in ("closed-new", "closed-existing"):
        result = run_entry(tmp_path, scenario)
        assert result["requests"] == result["source_allocations"] == result["backend_allocations"] == 0


@pytest.mark.parametrize("scenario", ["cancel", "file-cancel"])
def test_no_argument_destination_cancel_has_no_data_or_credential_side_effects(tmp_path, scenario):
    # Replaces the former missing-data-dir CLI error: explicit selection may cancel.
    result = run_entry(tmp_path, scenario)
    assert result["requests"] == result["source_allocations"] == 0
    assert not (tmp_path / "normal-data").exists()


def test_no_argument_dialog_explicitly_creates_then_reopens_normal_target(tmp_path):
    assert run_entry(tmp_path, "create-dialog")["requests"] == 0
    assert run_entry(tmp_path, "open-dialog")["requests"] == 0


def test_no_argument_dialog_rejects_unknown_directory_without_overwriting_it(tmp_path):
    target = tmp_path / "normal-data"
    target.mkdir()
    original = target / "keep.txt"
    original.write_text("synthetic-private-path-data", encoding="utf-8")
    assert run_entry(tmp_path, "invalid-dialog")["warning_count"] == 1
    assert original.read_text(encoding="utf-8") == "synthetic-private-path-data"
    assert sorted(p.name for p in target.iterdir()) == ["keep.txt"]


def test_entry_gui_synthetic_paid_session_streams_stops_disables_and_restarts_closed(tmp_path):
    result = run_entry(tmp_path, "live")
    assert result["requests"] == 4 and result["saw_partial"]
    restarted = run_entry(tmp_path, "restart")
    assert restarted["requests"] == restarted["source_allocations"] == restarted["backend_allocations"] == 0
