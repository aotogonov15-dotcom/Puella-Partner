"""The shipping entrypoint in fresh processes, with real Qt exec and Fake threads."""
import os
from pathlib import Path
import subprocess
import sys


def test_a1_a6_a9_a10_actual_entry_and_restart_without_real_or_legacy_imports(tmp_path):
    sandbox = tmp_path / "entry-sandbox"
    root = Path(__file__).resolve().parents[1]
    probe = root / "tests" / "s1_gui_exec_probe.py"
    environment = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONPATH=str(root))
    for restart in (False, True):
        result = subprocess.run([sys.executable, str(probe), str(sandbox)] + (["--restart"] if restart else []),
                                cwd=root, env=environment, capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, result.stdout + result.stderr
        assert '"normal_exit": true' in result.stdout
        assert '"forbidden_imports": false' in result.stdout
