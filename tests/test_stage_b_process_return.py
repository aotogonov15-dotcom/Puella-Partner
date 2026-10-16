"""実OS handleの隔離probe。fake resourceのcloseをprocess帰還と混同しない。"""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.skipif(os.name != 'nt', reason='Windows native process handle contract')
@pytest.mark.parametrize('mode', ['normal', 'delayed', 'logical_exit', 'grandchild',
    'short_descendants', 'timeout', 'wait_unknown', 'start_exception', 'native_return_loss',
    'registration_loss', 'double_close'])
def test_exact_native_process_return(mode):
    result = subprocess.run([sys.executable, '-I', '-B', '-S',
        str(Path(__file__).with_name('stage_b_native_probe.py')), mode],
        capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr
    evidence = json.loads(result.stdout)
    assert evidence['mode'] == mode and evidence['remaining'] == 0
    assert evidence['tracked'] >= len(evidence['immediate']) >= 1
    assert all(code == 0 for _, code in evidence['immediate'])
