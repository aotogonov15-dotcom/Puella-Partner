"""Synthetic Win32 facts only. Never call real SID/ACL/known-folder APIs."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import pytest

from app.services.personal_local_windows import WindowsConsentObserver,PathFact,TreeFact
from app.services import personal_local_consent as consent
from app.services.personal_local_trial import canonical,ENVELOPE
from synthetic_windows_privacy import SYNTHETIC_SID,privacy_for_root
from test_personal_local_connection import connection_config,approval

COMMIT='3'*40
ID='c'*32


class WindowsModel:
    """Explicit synthetic OS provider, with actual fixture identities only."""
    def __init__(self,local):
        self.local=Path(local);self.user=SYNTHETIC_SID;self.unknown=False;self.faults={}

    def sid(self):
        if self.unknown:raise OSError('synthetic OS observation UNKNOWN')
        return self.user

    def local_appdata(self):return self.local

    def tree(self,path,*,directory,allow_missing=False):
        objects=[];missing=None
        for item in (*reversed(path.parents),path):
            try:info=item.stat()
            except FileNotFoundError:
                if not allow_missing:raise
                missing=str(item);break
            objects.append(PathFact(str(item),(info.st_dev,f'{info.st_ino:032x}'),item.is_dir()))
        if not objects:return TreeFact((),missing)
        last=objects[-1];flags='OICI' if last.directory else 'ID';prefix='D:P' if last.directory else 'D:AI'
        objects[-1]=replace(last,owner=SYNTHETIC_SID,
            dacl=f'{prefix}(A;{flags};FA;;;{SYNTHETIC_SID})(A;{flags};FA;;;SY)')
        for index,fact in enumerate(objects):
            if Path(fact.path) in self.faults:objects[index]=replace(fact,**self.faults[Path(fact.path)])
        return TreeFact(tuple(objects),missing)


def os_environment(local,model=None):
    model=model or WindowsModel(local)
    observer=WindowsConsentObserver.fixture(model)
    privacy=privacy_for_root(Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT']))()
    env=consent.SyntheticConsentEnvironment.from_windows_fixture(observer,privacy,commit=COMMIT)
    return env,model


def case(root):
    local=root/'local';local.mkdir(parents=True)
    env,model=os_environment(local);ns=consent.ConsentNamespace.provision_fixture(env)
    config=connection_config(root/'trial',trial_id='windows-'+hashlib.sha256(str(root).encode()).hexdigest()[:18])
    spec=approval(config,not_after=time.monotonic()+300)
    subject=consent.ConsentSubject.capture_fixture(config,spec,ns,approved_commit=COMMIT,approval_id=ID)
    return env,model,ns,config,spec,subject


def confirmed(ns,subject):return consent.ConsentSession.begin_fixture(subject,ns).confirm_fixture()


def test_os_subject_display_and_existing_reservation(tmp_path,monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA',str(tmp_path/'untrusted'))
    monkeypatch.setenv('USER_SID','S-1-5-21-9-9-9-9999')
    env,model,ns,config,spec,subject=case(tmp_path)
    displays=[];env.change(after_display=lambda view,_:displays.append(view))
    receipt=confirmed(ns,subject);launch=receipt.issue_fake(config,spec)
    assert json.loads(displays[0])['windows']==json.loads(env._state['windows_binding'])
    assert json.loads(displays[0])['sid']==SYNTHETIC_SID
    assert launch.admitted() and launch.requires_handoff
    from app.smoke.budget import RequestBudget
    monkeypatch.setattr(RequestBudget,'_publish',lambda *_:pytest.fail('current must never consume'))
    for _ in range(3):assert launch.admitted()
    assert json.loads((config.root_path/ENVELOPE).read_bytes())['consent_sha256']==subject.digest
    with pytest.raises(ValueError):receipt.issue_fake(config,spec)
    assert not (tmp_path/'untrusted').exists()


@pytest.mark.parametrize('fault',['sid','local','unknown','owner','dacl','reparse','ancestor','identity','canonical','links','directory','delete'])
def test_os_change_after_display_refuses_and_never_revives(tmp_path,fault):
    env,model,ns,config,spec,subject=case(tmp_path)
    def change(*_):
        if fault=='sid':model.user='S-1-5-21-9-9-9-9999'
        elif fault=='local':model.local=tmp_path/'another-local';model.local.mkdir()
        elif fault=='unknown':model.unknown=True
        else:
            changes={'owner':{'owner':'S-1-5-21-9-9-9-9999'},'dacl':{'dacl':'D:(A;;FA;;;WD)'},
                'reparse':{'reparse':True},'ancestor':{'reparse':True},'identity':{'identity':(1,'f'*32)},
                'canonical':{'path':str(tmp_path/'alias')},'links':{'links':2},'directory':{'directory':False},
                'delete':{'delete_pending':True}}
            model.faults[model.local if fault=='ancestor' else ns.path]=changes[fault]
    env.change(after_display=change)
    session=consent.ConsentSession.begin_fixture(subject,ns)
    with pytest.raises((ValueError,OSError)):session.confirm_fixture()
    model.user=SYNTHETIC_SID;model.local=tmp_path/'local';model.unknown=False;model.faults.clear()
    with pytest.raises(ValueError):session.confirm_fixture()
    assert not (config.root_path/ENVELOPE).exists() and not (ns.path/'consumption'/ID).exists()


@pytest.mark.parametrize('fault',['unknown','record-owner'])
def test_live_os_loss_refuses_but_existing_cleanup_scope_returns(tmp_path,fault):
    env,model,ns,config,spec,subject=case(tmp_path)
    receipt=confirmed(ns,subject);launch=receipt.issue_fake(config,spec)
    scope=launch.verification_scope(lambda:False);scope.__enter__()
    if fault=='unknown':model.unknown=True
    else:
        path=ns.path/'consumption'/ID/'source-reservation.json'
        model.faults[path]={'owner':'S-1-5-21-9-9-9-9999'}
    assert not launch.admitted()
    model.user=SYNTHETIC_SID;model.local=tmp_path/'local';model.unknown=False;model.faults.clear()
    assert not launch.admitted()
    scope.__exit__(None,None,None)  # Existing creator-owned release remains callable.
    assert 'lease_scope' not in launch._state


def test_os_source_publication_unknown_never_publishes_or_reinitializes(tmp_path,monkeypatch):
    from app.smoke.budget import RequestBudget
    env,model,ns,config,spec,subject=case(tmp_path)
    receipt=confirmed(ns,subject);original=RequestBudget._publish
    def unknown(cls,path,value):original(path,value);raise OSError('synthetic commit UNKNOWN')
    with monkeypatch.context() as patch:
        patch.setattr(RequestBudget,'_publish',classmethod(unknown))
        with pytest.raises(OSError):receipt.issue_fake(config,spec)
    assert not (config.root_path/ENVELOPE).exists()
    with pytest.raises(ValueError):consent.ConsentNamespace.reopen_fixture(env)
    with pytest.raises(ValueError):receipt.issue_fake(config,spec)


@pytest.mark.parametrize('fault',['missing','corrupt','owner','reparse','unknown'])
def test_os_namespace_reopen_does_not_repair(tmp_path,fault):
    env,model,ns,config,spec,subject=case(tmp_path)
    confirmed(ns,subject).issue_fake(config,spec)
    if fault=='missing':(ns.path/'namespace-ready.json').unlink()
    elif fault=='corrupt':(ns.path/'consumption/registry.sqlite3').write_bytes(b'synthetic corrupt')
    elif fault=='owner':model.faults[ns.path/'consumption'/ID]={'owner':'S-1-5-21-9-9-9-9999'}
    elif fault=='reparse':model.faults[ns.path.parent]={'reparse':True}
    else:model.unknown=True
    with pytest.raises((ValueError,OSError,sqlite3.DatabaseError)):
        consent.ConsentNamespace.reopen_fixture(env)


def test_native_read_observer_cannot_become_fixture_consent(tmp_path,monkeypatch):
    from app.services.personal_local_windows import _WindowsReadAPI
    native=WindowsConsentObserver.native()
    monkeypatch.setattr(_WindowsReadAPI,'sid',lambda *_:pytest.fail('must reject before native read'))
    with pytest.raises(ValueError):consent.SyntheticConsentEnvironment.from_windows_fixture(native,object(),commit=COMMIT)
    with pytest.raises(ValueError):WindowsConsentObserver.fixture(_WindowsReadAPI())
    with pytest.raises(ValueError):WindowsConsentObserver.fixture(native)
    with pytest.raises(ValueError,match='CLOSED'):consent.production_environment(native)


def test_windows_binding_cannot_be_substituted(tmp_path):
    env,model,ns,config,spec,subject=case(tmp_path)
    subject=replace(subject,windows_binding=canonical(dict(sid='untrusted')))
    with pytest.raises(ValueError):confirmed(ns,subject)
    with pytest.raises(ValueError):
        consent.ConsentSubject.capture_fixture(replace(config,root=str(tmp_path)),spec,ns,approved_commit=COMMIT,approval_id=ID)


@pytest.mark.parametrize('construction',['replace','constructor'])
def test_public_subject_cannot_bypass_disjoint_namespace(tmp_path,construction):
    from app.services.personal_local_authority import validate_synthetic,spec_wire
    env,model,ns,_,_,subject=case(tmp_path)
    overlapping=connection_config(model.local,trial_id='overlap-'+construction)
    spec=approval(overlapping)
    validate_synthetic(overlapping,spec)  # Both ARE independently legal.
    changes=dict(config_bytes=overlapping.to_bytes(),spec_bytes=canonical(spec_wire(spec)))
    if construction=='replace':subject=replace(subject,**changes)
    else:
        values={field:getattr(subject,field) for field in subject.__dataclass_fields__}
        subject=consent.ConsentSubject(**{**values,**changes})
    displays=[];env.change(after_display=lambda *_:displays.append(True))
    with pytest.raises(ValueError,match='separate'):
        consent.ConsentSession.begin_fixture(subject,ns).confirm_fixture()
    assert not displays and not (ns.path/'consumption'/ID).exists() and not (model.local/ENVELOPE).exists()


def test_os_source_cross_pid_roots_competition_and_restart(tmp_path):
    env,model,ns,_,_,_=case(tmp_path);children=[]
    def start(number):
        config=connection_config(tmp_path/('pid'+str(number)),trial_id='windows-pid-'+str(number))
        spec=approval(config,not_after=time.monotonic()+300)
        data=tmp_path/('input'+str(number)+'.json');out=tmp_path/('out'+str(number)+'.json')
        from app.services.personal_local_authority import spec_wire
        data.write_bytes(canonical(dict(config=json.loads(config.to_bytes()),spec=spec_wire(spec))))
        process=subprocess.Popen([sys.executable,'-B',str(Path(__file__).with_name('personal_local_windows_probe.py')),
            str(model.local),str(data),str(out)],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        children.append(process);return process,out
    try:
        codes=[]
        for process,out in [start(0),start(1)]:
            stdout,stderr=process.communicate(timeout=40)
            assert not stdout and not stderr,(stdout,stderr)
            codes.append(process.returncode)
        assert sorted(codes)==[0,7]
        process,out=start(2);stdout,stderr=process.communicate(timeout=40)
        assert not stdout and not stderr and process.returncode==7
    finally:
        for process in children:
            if process.poll() is None:process.kill();process.communicate(timeout=10)
