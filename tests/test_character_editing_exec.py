"""4つの別PIDでGUI保存→正常AppClose→設定/会話の復元を確認する。"""

import json
from pathlib import Path
import subprocess
import sys


def probe(mode, directory):
    directory.mkdir(exist_ok=True)
    try:
        result = subprocess.run([sys.executable, "-X", "faulthandler",
            str(Path(__file__).with_name("character_editing_exec_probe.py")), mode, str(directory)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=28)
    except subprocess.TimeoutExpired as error:
        (directory / (mode + "-timeout.log")).write_text(str(error), encoding="utf-8")
        raise
    (directory / (mode + "-stdout.log")).write_text(result.stdout, encoding="utf-8")
    (directory / (mode + "-stderr.log")).write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    facts = json.loads(result.stdout.strip().splitlines()[-1])
    assert facts["return_code"] == 0 and facts["settled"] and facts["settings_closed"] and facts["storage_closed"]
    return facts


def test_creation_editing_and_exact_sub_history_survive_normal_close_and_distinct_pids(tmp_path):
    created = probe("persistent_create", tmp_path / "persistent")
    resumed = probe("persistent_resume", tmp_path / "persistent")
    legacy = probe("legacy_create", tmp_path / "legacy")
    legacy_resume = probe("legacy_resume", tmp_path / "legacy")
    assert len({f["pid"] for f in (created, resumed, legacy, legacy_resume)}) == 4
    assert created["character"] == resumed["character"]
    assert (created["main"], created["sub"]) == (resumed["main"], resumed["sub"])
    assert resumed["history_separated"]
    assert created["provider_calls"] == 2 and resumed["provider_calls"] == 1
    assert legacy["legacy_no_db"] and legacy_resume["legacy_no_db"]
