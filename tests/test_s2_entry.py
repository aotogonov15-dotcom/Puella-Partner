"""Actual S2 entry in fresh Qt processes, without real SDK/credentials/network."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize('provider',['fake','openai-offline'])
def test_s2_actual_entry_roundtrip_switch_stop_close_restart(tmp_path,provider):
    root=Path(__file__).resolve().parents[1]
    sandbox=tmp_path/'entry-sandbox'
    # Explicit synthetic environment. Never enumerate/copy credential env vars.
    environment={'QT_QPA_PLATFORM':'offscreen','PYTHONPATH':str(root),'SYSTEMROOT':'C:/Windows',
                 'WINDIR':'C:/Windows','PATH':'C:/Windows/System32',
                 'TEMP':str(tmp_path),'TMP':str(tmp_path),'PYTHONIOENCODING':'utf-8'}
    probe=root/'tests'/'s2_gui_exec_probe.py'
    for restart in (False,True):
        args=[sys.executable,'-B',str(probe),str(sandbox),'--provider',provider]
        if restart:args.append('--restart')
        result=subprocess.run(args,cwd=root,env=environment,capture_output=True,text=True,encoding='utf-8',timeout=15)
        assert result.returncode==0,result.stdout+result.stderr
        assert '"normal_exit": true' in result.stdout
        assert '"forbidden_imports": false' in result.stdout


def test_live_entry_refuses_before_creating_sandbox_or_reading_keys(tmp_path,monkeypatch,capsys):
    from app.s2.__main__ import main
    original=os._Environ.get
    def no_key(self,key,default=None):
        if key.startswith('OPENAI_'):
            raise AssertionError('credential lookup prohibited')
        return original(self,key,default)
    monkeypatch.setattr(os._Environ,'get',no_key)
    destination=tmp_path/'must-not-be-created'
    with pytest.raises(SystemExit) as result:
        main(['--provider','openai','--sandbox',str(destination),'--create'])
    assert result.value.code==2 and not destination.exists()
    assert 'CLOSED' in capsys.readouterr().err
