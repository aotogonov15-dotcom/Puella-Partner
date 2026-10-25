"""Real fresh isolated subprocesses; no inherited pytest/Qt module state."""
import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize('mode',['success','missing','partial','unknown'])
def test_cold_custody_precedes_dependency_paths_and_returns(mode,tmp_path):
    script=Path(__file__).with_name('tts_cold_custody_probe.py')
    directory=tmp_path/mode
    with subprocess.Popen([sys.executable,'-B',str(script),mode,str(directory)],
                          stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE) as child:
        try:stdout,stderr=child.communicate(timeout=25)
        except subprocess.TimeoutExpired:
            child.kill();stdout,stderr=child.communicate(timeout=10)
            pytest.fail('cold probe TIMEOUT; exact guarded child killed and reaped')
        readers=[getattr(child,n,None) for n in ('_stdout_thread','_stderr_thread')]
        assert all(t is None or not t.is_alive() for t in readers)
        assert child.poll() is not None
    assert child.stdin.closed and child.stdout.closed and child.stderr.closed
    (tmp_path/(mode+'-stdout.log')).write_bytes(stdout)
    (tmp_path/(mode+'-stderr.log')).write_bytes(stderr)
    assert child.returncode==0,(child.returncode,stdout.decode(errors='replace'),stderr.decode(errors='replace'))
    facts=json.loads((directory/'result.json').read_text())
    assert facts['flags']==dict(isolated=1,no_site=1,no_bytecode=True)
    assert facts['source_seal_closed'] and facts['model_gpu_credential_sid_acl']==0
    assert not facts['blocked_before_custody'] and not facts['unwanted_imports_before_dependency_phase']
    assert facts['path_restored'] and facts['fixture_read_leases_returned']
    assert facts['scope_entered']==(mode!='partial')
    if mode=='success':assert facts['post_custody_qt_positive_control']
    if mode=='unknown':assert facts['fake_unknown_close_calls']==facts['fake_unknown_holds']==1
