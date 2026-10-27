"""Real fresh isolated subprocesses; no inherited pytest/Qt module state."""
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest


@pytest.fixture(name='tmp_path')
def short_case_directory(tmp_path_factory):
    return tmp_path_factory.mktemp('k')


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


@pytest.mark.parametrize('mode',['launch-success','launch-legacy','launch-missing','launch-partial','launch-cli'])
def test_cold_private_recipe_writer_reader_and_parent_scope(mode,tmp_path):
    script=Path(__file__).with_name('tts_cold_custody_probe.py')
    directory=tmp_path/mode
    with subprocess.Popen([sys.executable,'-B',str(script),mode,str(directory)],
                          stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE) as child:
        try:stdout,stderr=child.communicate(timeout=25)
        except subprocess.TimeoutExpired:
            child.kill();stdout,stderr=child.communicate(timeout=10)
            pytest.fail('cold launch probe TIMEOUT; guarded child killed and reaped')
        assert child.poll() is not None
        assert all(t is None or not t.is_alive() for t in
                   (getattr(child,'_stdout_thread',None),getattr(child,'_stderr_thread',None)))
    assert child.stdin.closed and child.stdout.closed and child.stderr.closed
    (tmp_path/(mode+'-stdout.log')).write_bytes(stdout)
    (tmp_path/(mode+'-stderr.log')).write_bytes(stderr)
    assert b'SYNTHETIC_PRIVATE_RECIPE_SENTINEL' not in stdout+stderr
    assert child.returncode==0,(child.returncode,stdout.decode(errors='replace'),stderr.decode(errors='replace'))
    facts=json.loads((directory/'result.json').read_text())
    assert facts['model_gpu_credential_sid_acl']==0
    if mode=='launch-legacy':
        assert facts['legacy_error']=='ModuleNotFoundError'
        assert facts['observed_missing_module']=='PySide6' and facts['historical_missing_module']=='UNKNOWN'
    else:
        assert 'private-native-write-suppressed' in facts['events']
        assert facts['flags']==dict(isolated=1,no_site=1,no_bytecode=True)
        assert not facts['third_party_imports_before_site'] and facts['source_seal_closed']
        assert facts['real_private_recipe'] and facts['real_parent_scope']
        assert facts['path_restored'] and facts['fixture_read_leases_returned']
        if mode in {'launch-success','launch-cli'}:
            assert facts['events'].index('synthetic-host-before-site') < facts['events'].index('synthetic-site-imported')
            assert 'parent-write-refused' in facts['events']


def test_cold_recipe_unknown_retains_writer_and_no_success_witness(tmp_path):
    script=Path(__file__).with_name('tts_cold_custody_probe.py')
    directory=tmp_path/'launch-unknown'
    with subprocess.Popen([sys.executable,'-B',str(script),'launch-unknown',str(directory)],
                          stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE) as child:
        try:
            end=time.monotonic()+20
            while not (directory/'unknown-ready').exists() and child.poll() is None and time.monotonic()<end:
                time.sleep(.01)
            assert (directory/'unknown-ready').exists() and child.poll() is None
            assert not (directory/'result.json').exists()
            assert not (directory/'repo/outputs/launch/product-result.json').exists()
            (directory/'end-fixture').write_bytes(b'test-only-end-not-real-recovery')
            stdout,stderr=child.communicate(timeout=10)
        finally:
            if child.poll() is None:child.kill();child.communicate(timeout=10)
    assert child.stdin.closed and child.stdout.closed and child.stderr.closed
    assert child.returncode==0,(child.returncode,stdout,stderr)
    assert b'SYNTHETIC_PRIVATE_RECIPE_SENTINEL' not in stdout+stderr
    assert b'RECIPE_SAVED' not in stdout+stderr
    facts=json.loads((directory/'result.json').read_text())
    assert facts['outcome']=='SYNTHETIC_UNKNOWN_HELD' and facts['fake_unknown_close_calls']==1
    assert not facts['actual_native_unknown'] and facts['model_gpu_credential_sid_acl']==0
