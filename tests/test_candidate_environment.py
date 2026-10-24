import json
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize('mode',['after','invalid'])
def test_fresh_dependency_import_keeps_git_environment_exact(tmp_path,mode):
    directory=tmp_path/mode
    result=subprocess.run([sys.executable,str(Path(__file__).with_name('candidate_environment_probe.py')),
        mode,str(directory)],capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=20)
    (tmp_path/(mode+'-stdout.log')).write_text(result.stdout,encoding='utf-8')
    (tmp_path/(mode+'-stderr.log')).write_text(result.stderr,encoding='utf-8')
    assert result.returncode==0,(result.returncode,result.stdout,result.stderr)
    facts=json.loads((directory/'result.json').read_text())
    assert facts['first_dependency_import_changed_path'] and facts['application_path_preserved']
    assert facts['dispatch_environment_matches_fixed']==[True]*3
    assert facts['clock_calls']==facts['native_git_children']==facts['real_helper_invocations']==0
    assert facts['outcome']==('SUCCEEDED' if mode=='after' else 'INVALID_CANDIDATE')


def test_git_child_environment_is_fresh_fixed_and_does_not_mutate_parent(monkeypatch,tmp_path):
    from app.smoke import local_identity_candidate as local
    from scripts.pin_preparation_guard import PreparationAudit
    from unittest.mock import Mock
    import os
    monkeypatch.setenv('PATH','synthetic-unapproved-path')
    monkeypatch.setenv('SystemRoot','synthetic-unapproved-system-root')
    monkeypatch.setenv('WINDIR','synthetic-unapproved-windir')
    monkeypatch.setenv('OPENAI_API_KEY','synthetic-not-a-key')
    parent=dict(os.environ)
    invoke=Mock(return_value=object())
    monkeypatch.setattr(local.subprocess,'run',invoke)
    local._git(tmp_path,'rev-parse','--show-toplevel')
    first=invoke.call_args.kwargs['env']
    assert first==PreparationAudit.git_environment() and dict(os.environ)==parent
    first['PATH']='modified-returned-copy'
    local._git(tmp_path,'rev-parse','--show-toplevel')
    assert invoke.call_args.kwargs['env']==PreparationAudit.git_environment()
    assert dict(os.environ)==parent


@pytest.mark.parametrize('failure',['root-exit','ignore-exit','tracked-exit','timeout','os-error'])
def test_git_failures_refuse_without_candidate_mutation_or_clock(tmp_path,monkeypatch,failure):
    from scripts.pin_preparation_guard import PreparationAudit
    from test_pin_preparation_guard import candidate_fixture
    from app.smoke.offline_identity_pin import read_offline_pin
    from unittest.mock import Mock
    from types import SimpleNamespace
    repo=tmp_path/'repo'
    output=repo/'outputs/diagnostics'
    output.mkdir(parents=True)
    policy=PreparationAudit(str(repo),str(output))
    local,model,commands=candidate_fixture(policy,monkeypatch)
    path=repo/local.RELATIVE_PATH
    before=path.read_bytes()
    original=local.subprocess.run
    def fail(command,**kwargs):
        result=original(command,**kwargs)
        tail=tuple(command[3:])
        if failure=='timeout':raise subprocess.TimeoutExpired('synthetic-only',10)
        if failure=='os-error':raise OSError('synthetic-private-not-published')
        if ((failure=='root-exit' and tail==('rev-parse','--show-toplevel'))
                or (failure=='ignore-exit' and tail[:1]==('check-ignore',))):
            return SimpleNamespace(returncode=2,stdout=b'')
        if failure=='tracked-exit' and tail[:1]==('ls-files',):
            return SimpleNamespace(returncode=0,stdout=b'')
        return result
    monkeypatch.setattr(local.subprocess,'run',fail)
    clock=Mock()
    with pytest.raises(local.CandidateError):
        read_offline_pin(repo)
        clock()
    clock.assert_not_called()
    assert path.read_bytes()==before


def test_next_trial_targets_are_consistent_without_reusing_consumed_evidence():
    import ast
    repo=Path(__file__).resolve().parents[1]
    helper=(repo/'scripts/new_gui_pin_preparation.py.in').read_text()
    wrapper=(repo/'scripts/normal_gui_trial_observer.py').read_text()
    launcher=(repo/'scripts/launch_new_gui_trial.ps1.in').read_text()
    constants={n.targets[0].id:n.value for n in ast.parse(helper).body
        if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name)}
    trial='2ea1aa2a5e17463c80f6675b4001f3aa'
    assert ast.literal_eval(constants['TRIAL'])==trial
    assert ast.literal_eval(constants['HEAD'])=='<NEW_EXECUTION_APPROVAL_HEAD>'
    evidence=ast.literal_eval(constants['OUT'].right)
    assert evidence=='outputs/send-recovery-real-run-06'
    root=r'C:\onseiAi\PuellaPartner-NormalGui-20261024-Response06'
    assert ast.literal_eval(constants['ROOT'].args[0])==root
    assert evidence in wrapper and evidence in launcher
    driver=(repo/'scripts/new_gui_evidence_preparation.py.in').read_text()
    values={n.targets[0].id:n.value for n in ast.parse(driver).body
        if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name)}
    assert ast.literal_eval(values['TRIAL'])==trial
    assert ast.literal_eval(values['ROOT'].args[0])==root
    assert ast.literal_eval(values['OUT'].right)==evidence
    assert ast.literal_eval(values['HEAD'])=='<NEW_EVIDENCE_APPROVAL_HEAD>'
    assert ast.literal_eval(values['CURRENT_MANAGEMENT']) is None
    assert ast.literal_eval(values['OPERATOR_READY']) is None
    assert 'outputs/normal-gui-first-response-phase-a-06/evidence-creation-baseline.private.json' in driver
    assert all(old not in text for old in ('send-recovery-real-run-02','send-recovery-real-run-03',
                                         'send-recovery-real-run-04','send-recovery-real-run-05')
               for text in (helper,wrapper,launcher,driver))
