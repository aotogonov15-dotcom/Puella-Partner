"""別PID・実app.exec()で起動設定とmain/sub履歴・終了を観測する。"""

import json
from pathlib import Path
import subprocess
import sys


def probe(mode, directory):
    directory.mkdir(exist_ok=True)
    result = subprocess.run([sys.executable, "-X", "faulthandler",
        str(Path(__file__).with_name("startup_destination_exec_probe.py")), mode, str(directory)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)
    (directory / (mode + "-stdout.log")).write_text(result.stdout, encoding="utf-8")
    (directory / (mode + "-stderr.log")).write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    facts = json.loads(result.stdout.strip().splitlines()[-1])
    assert facts["return"] == 0 and facts["settled"] and facts["settings_closed"]
    if mode != "legacy":
        assert facts["qt_disposed"] and facts["storage_closed"] and not any(facts["native_valid"])
    return facts


def test_settings_and_main_sub_history_survive_normal_close_and_distinct_pids(tmp_path):
    directory = tmp_path / "product"
    created = probe("create", directory)
    sub = probe("resume_sub", directory)
    main = probe("resume_main", directory)
    closed = probe("title_close", directory)
    legacy = probe("legacy", directory)
    assert len({f["pid"] for f in (created, sub, main, closed, legacy)}) == 5
    assert created["provider_calls"] == 2 and created["conversations"] == 2
    assert sub["restored"] == created["sub"] and main["restored"] == created["main"]
    assert sub["history"] and main["history"]
    assert all(f["provider_calls"] == 0 for f in (sub, main, closed, legacy))
    assert created["turns"] == sub["turns"] == main["turns"] == closed["turns"]
    assert closed["title_ticks"] >= 8 and legacy["legacy_no_store"]
