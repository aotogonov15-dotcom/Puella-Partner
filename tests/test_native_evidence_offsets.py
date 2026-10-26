"""PID再利用でもtarget追記を落とさず、隔離証拠不明を成功に変換しない。"""
import json

import pytest

from scripts.run_native_isolated_tests import boundary_events_since
from scripts.native_test_bootstrap import fixture_write_probe


def append(path, kinds):
    with path.open('a', encoding='utf-8') as file:
        for kind in kinds:
            file.write(json.dumps(dict(kind=kind))+'\n')


@pytest.mark.parametrize('violation', [False, True])
def test_reused_preflight_pid_log_includes_target_child_and_retains_violations(tmp_path, violation):
    reused=tmp_path/'boundary-100.jsonl'
    append(reused, ['ready','violation','finished'])  # intentional preflight denial
    before={reused:3}
    append(reused, ['ready', *(['violation'] if violation else []), 'finished'])
    append(tmp_path/'boundary-200.jsonl', ['ready','child-launched','finished'])
    events=boundary_events_since(tmp_path,before)
    assert sum(e['kind']=='ready' for e in events)==2
    assert sum(e['kind']=='finished' for e in events)==2
    assert sum(e['kind']=='child-launched' for e in events)==1
    assert sum(e['kind']=='violation' for e in events)==int(violation)
    assert boundary_events_since(tmp_path,before)==events  # observation never consumes evidence


@pytest.mark.parametrize('damage', ['deleted','truncated','malformed'])
def test_uncertain_boundary_evidence_fails_closed(tmp_path, damage):
    path=tmp_path/'boundary-100.jsonl'
    append(path, ['ready','finished'])
    before={path:2}
    if damage=='deleted':
        path.unlink()  # synthetic fixture only
    elif damage=='truncated':
        path.write_text('')
    else:
        with path.open('a') as file:
            file.write('invalid-json\n')
    with pytest.raises((RuntimeError,ValueError)):
        boundary_events_since(tmp_path,before)


def test_fixture_write_probe_is_fresh_and_never_repairs_existing_data(tmp_path):
    assert fixture_write_probe(tmp_path)==dict(probe='fixture-writable',status='OK')
    target=tmp_path/'preflight-write/child/probe.bin'
    assert target.read_bytes()==b'synthetic'
    failed=fixture_write_probe(tmp_path)
    assert failed['status']=='FAILED' and failed['phase']=='mkdir'
    assert target.read_bytes()==b'synthetic'
    assert set(failed)=={'probe','status','phase','errno','winerror'}


def test_fixture_write_failure_keeps_numeric_cause_and_no_path(tmp_path,monkeypatch):
    from pathlib import Path
    def denied(*_a,**_k):
        error=PermissionError(13,'synthetic private detail',str(tmp_path))
        error.winerror='synthetic private detail'
        raise error
    with monkeypatch.context() as model:
        model.setattr(Path,'mkdir',denied)
        result=fixture_write_probe(tmp_path)
    assert result==dict(probe='fixture-writable',status='FAILED',phase='mkdir',errno=13,winerror=None)
    assert str(tmp_path) not in json.dumps(result) and 'synthetic private detail' not in json.dumps(result)


@pytest.mark.parametrize('phase',['write','readback'])
def test_fixture_write_late_failure_keeps_phase_without_retry(tmp_path,monkeypatch,phase):
    from pathlib import Path
    calls=[]
    def failed(*_a,**_kw):
        calls.append(phase)
        raise PermissionError(13,'synthetic private detail',str(tmp_path))
    with monkeypatch.context() as model:
        model.setattr(Path,'open' if phase=='write' else 'read_bytes',failed)
        result=fixture_write_probe(tmp_path)
    assert result==dict(probe='fixture-writable',status='FAILED',phase=phase,errno=13,winerror=None)
    assert calls==[phase] and (tmp_path/'preflight-write').is_dir()
