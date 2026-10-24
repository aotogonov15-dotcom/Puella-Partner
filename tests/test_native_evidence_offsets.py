"""PID再利用でもtarget追記を落とさず、隔離証拠不明を成功に変換しない。"""
import json

import pytest

from scripts.run_native_isolated_tests import boundary_events_since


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
