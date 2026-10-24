"""New candidate only: complete helper with synthetic identity, Git, clock and privacy."""
import ast
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from types import ModuleType, SimpleNamespace

import pytest

from scripts.pin_preparation_guard import PreparationAudit, PreparationDenied
from test_pin_preparation_guard import candidate_fixture


REPO = Path(__file__).resolve().parents[1]


def fixture_helper(tmp_path, monkeypatch, failure, *, sid='S-1-5-21-111-222-333-1001', value=None):
    repo, out, authority = tmp_path/'repo', tmp_path/'repo/outputs/evidence', tmp_path/'authority'
    out.mkdir(parents=True)
    authority.mkdir()
    with sqlite3.connect(authority/'registry.sqlite3') as db:
        db.execute('CREATE TABLE trials(trial_id TEXT PRIMARY KEY,root TEXT UNIQUE,preparation TEXT)')
        if failure == 'registered':
            db.execute('INSERT INTO trials VALUES(?,?,?)', ('5c588a2e3d454e999bd206044c934abf', 'synthetic-other', '{}'))
    (repo/'app/smoke').mkdir(parents=True)
    base = (REPO/'app/smoke/scoped_activation.py').read_bytes()
    (repo/'app/smoke/scoped_activation.py').write_bytes(base)
    manifest = repo/'outputs/send-recovery-activation-final/manifest.json'
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps(dict(source_sha256=sha256(base).hexdigest())))
    (out/'directory-verification.json').write_text('{"state":"PRIVATE_EVIDENCE_DIRECTORY_VERIFIED"}')
    management=dict(trial='5c588a2e3d454e999bd206044c934abf',source='direct-human-confirmation-in-this-chat',
        checked_at_utc='2026-10-24T00:00:00Z',exact_project_key=True,key_active_responses_permission=True,
        exact_gpt_5_mini_eligible=True,windows_hkcu_project_unchanged=True)
    management_path=out/'current-user-management-confirmation.json'
    if failure=='management-trial':management['trial']='0'*32
    if failure=='management-false':management['key_active_responses_permission']=False
    if failure=='management-time':management['checked_at_utc']='invalid'
    if failure=='management-naive':management['checked_at_utc']='2026-10-24T00:00:00'
    if failure=='management-null':management['checked_at_utc']=None
    if failure=='management-future':management['checked_at_utc']='2026-10-25T00:00:00Z'
    if failure=='management-stale':management['checked_at_utc']='2026-10-22T00:00:00Z'
    if failure=='management-field':management.pop('exact_project_key')
    if failure!='management-missing':management_path.write_text(json.dumps(management))
    meta = dict(windows_user_identity=sid,
        credentials=dict(project_id='proj_SYNTHETIC_PIN_CORRECTION',key_selection_id='synthetic-key'),
        credential_sha256=sha256(value.encode()).hexdigest() if value is not None else 'e'*64)
    raw = json.dumps(meta).encode()
    meta_path = repo/'outputs/normal-gui-first-real-20261023-01/trusted-identity.local.json'
    meta_path.parent.mkdir(parents=True)
    meta_path.write_bytes(raw)
    prior = repo/'outputs/first-real-llm-trial-20261023-stage-c/activation-review'
    prior.mkdir(parents=True)
    pin = ('_APPROVED_SCOPE: object = ScopedTrialConditions(credentials=CredentialSelection(**unused),'
           'windows_user_identity='+repr(meta['windows_user_identity'])+',credential_sha256='+repr(meta['credential_sha256'])+')')
    pin = pin.replace('CredentialSelection(**unused)', 'CredentialSelection('+','.join(repr(v) for v in meta['credentials'].values())+')')
    (prior/'01-initialize.patch').write_text('+'+pin+'\n')
    (prior/'management-evidence.private.json').write_text(json.dumps(meta['credentials']))
    (repo/'scripts').mkdir()
    for name in ('normal_gui_trial_observer.py','normal_gui_send_observer.py','launch_new_gui_trial.ps1.in'):
        (repo/'scripts'/name).write_bytes((REPO/'scripts'/name).read_bytes())
    policy = PreparationAudit(str(repo),str(out))
    candidate, model, commands = candidate_fixture(policy,monkeypatch)
    if failure == 'candidate':
        (repo/'outputs/live-trial-local/identity-candidate.json').write_text('{}')
    if failure == 'candidate-identity':
        (repo/'outputs/live-trial-local/identity-candidate.json').write_bytes(
            candidate._bytes(candidate.LocalIdentityCandidate('proj_SYNTHETIC_OTHER').record()))
    source = (REPO/'scripts/new_gui_pin_preparation.py.in').read_text(encoding='utf-8')
    source = source.replace('F594418CDF8808135524DDC05C5BBFA0349F2BD7EC11BA970F46B504331BBFF5',sha256(raw).hexdigest().upper())
    # Only the synthetic test copy is materialized; the real template stays unfilled.
    module = ModuleType('synthetic_pin_helper')
    exec(compile(source,'synthetic-helper','exec'),module.__dict__)
    module.REPO, module.OUT, module.AUTHORITY = repo,out,authority
    module.ROOT, module.SOURCE, module.HEAD = tmp_path/'never-created-trial', repo/'app/smoke/scoped_activation.py','b'*40
    module.os = SimpleNamespace(environ=dict(),fsync=os.fsync,walk=os.walk)
    audits=[]
    monkeypatch.setattr(module.sys,'addaudithook',audits.append)
    def head(command,*,env,text):
        assert audits
        audits[0]('subprocess.Popen',(None,subprocess.list2cmdline(command),None,env))
        return module.HEAD+'\n'
    monkeypatch.setattr(module.subprocess,'check_output',head)
    from app.services import emergency_files
    privacy_checks=[]
    class Privacy:
        sid=meta['windows_user_identity']
        def __init__(self,*,strict_release): assert strict_release is True
        def check(self,path,**kwargs): privacy_checks.append(path)
    monkeypatch.setattr(emergency_files,'WindowsPrivacy',Privacy)
    from app.smoke import paths, live_admission
    monkeypatch.setattr(paths,'_canonical_directory',lambda path:path)
    now=datetime(2026,10,24,tzinfo=timezone.utc)
    real_clock=live_admission.AdmissionClock
    monkeypatch.setattr(live_admission,'AdmissionClock',lambda:real_clock(wall=lambda:now.timestamp()))
    clock_calls=[]
    class Clock:
        fromisoformat=staticmethod(datetime.fromisoformat)
        @staticmethod
        def now(zone):
            clock_calls.append(True)
            if len(clock_calls)==1:
                assert (out/'pin-progress-t0_generation_entered.json').is_file()
                assert (out/'registry-before.private.json').is_file()
                assert len(commands)==3
                if failure=='clock': raise RuntimeError('synthetic')
            return now
    module.datetime=Clock
    original=module.publish
    def publish(name,data):
        if failure=='window-publication' and name=='pin-progress-t0_observed.json':
            raise OSError('synthetic')
        return original(name,data)
    module.publish=publish
    return module,out,clock_calls,privacy_checks


@pytest.mark.parametrize('failure',['none','registered','candidate','candidate-identity','clock','window-publication',
    'management-missing','management-trial','management-false','management-time','management-naive','management-null',
    'management-field','management-future','management-stale'])
def test_complete_helper_with_synthetic_dependencies(tmp_path,monkeypatch,failure):
    module,out,calls,privacy=fixture_helper(tmp_path,monkeypatch,failure)
    if failure!='none':
        with pytest.raises((ValueError,RuntimeError,OSError)):
            module.main()
        facts=module.PROGRESS.failure_facts()
        pre_clock=failure in {'registered','candidate','candidate-identity'} or failure.startswith('management-') and failure not in {'management-future','management-stale'}
        expected='NOT_STARTED_CONFIRMED' if pre_clock else 'STARTED_CONFIRMED' if failure in {'management-future','management-stale'} else 'UNKNOWN'
        assert facts['t0_state']==expected and facts['no_retry']
        assert len(calls)==(0 if pre_clock else 1)
        if calls:
            with pytest.raises(PreparationDenied):
                module.PROGRESS.capture_window(lambda:pytest.fail('second clock'), '2026-11-19T00:00:00Z')
    else:
        assert module.main()==0
        manifest=json.loads((out/'review-manifest.private.json').read_text())
        window=json.loads((out/'pin-progress-t0_observed.json').read_text())
        pin=json.loads((out/'complete-pin.private.json').read_text())
        supplied=json.loads((out/'current-user-management-confirmation.json').read_text())
        attested=json.loads((out/'user-management-attestation.json').read_text())
        assert all(attested[k]==v for k,v in supplied.items())
        assert manifest['files']['current-user-management-confirmation.json']==sha256((out/'current-user-management-confirmation.json').read_bytes()).hexdigest()
        assert len(calls)==2  # T0 once; separate management-record timestamp once.
        assert pin['not_before']==window['not_before']==manifest['not_before']
        assert pin['expires_at']=='2026-10-24T02:00:00Z'
        assert pin['max_requests']==1 and not manifest['source_applied']
        assert manifest['credential_reads']==manifest['api_sends']==0
        assert module.PROGRESS.t0_state.value=='STARTED_CONFIRMED'
        for operation in ('initialize','issue','resume'):
            text=(out/(operation+'.source.py')).read_text()
            tree=ast.parse(text)
            operations=next(n.value for n in tree.body if isinstance(n,ast.AnnAssign) and n.target.id=='_APPROVED_OPERATIONS')
            assert ast.literal_eval(operations.args[0])=={operation}
            assert pin['not_before'] in text and pin['expires_at'] in text
        assert privacy and not module.ROOT.exists()
    assert (REPO/'scripts/new_gui_pin_preparation.py.in').read_text().count('<NEW_EXECUTION_APPROVAL_HEAD>')==1


def test_real_entry_still_requires_closed_source_gate(monkeypatch):
    from scripts import normal_gui_trial_observer as wrapper
    from app.smoke import windows_user_paths
    from app.smoke.responses_transport import ResponsesTransportError
    monkeypatch.setattr(windows_user_paths,'windows_user_directories',lambda:pytest.fail('native reached'))
    for operation in ('initialize','issue','resume'):
        with pytest.raises(ResponsesTransportError):
            wrapper.run(operation)
    assert wrapper.run('unknown')==2
