import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize('mode',['completed','timeout'])
def test_helper_to_formal_synthetic_bootstrap_issue_gui_save_and_close(tmp_path,mode):
    home=tmp_path/mode
    result=subprocess.run([sys.executable,str(Path(__file__).with_name('secure_offline_pipeline_probe.py')),
        str(home),mode],capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=40)
    (tmp_path/(mode+'-stdout.log')).write_text(result.stdout)
    (tmp_path/(mode+'-stderr.log')).write_text(result.stderr)
    assert result.returncode==0,(result.returncode,result.stdout,result.stderr)
    facts=json.loads((home/'result.json').read_text())
    assert facts['helper']==facts['t0']==facts['initialize']==facts['issue']==facts['gui']==1
    assert facts['send_clicks']==facts['wire_calls']==1
    assert facts['bootstrap_child_returned'] and facts['root_external_single_slot_spent']
    assert facts['normal_appclose'] and facts['all_cleanup_returned'] and facts['source_unchanged']
    assert facts['native_dacl_verified'] is False and facts['real_api_sends']==0
