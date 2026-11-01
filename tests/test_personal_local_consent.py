"""Only synthetic identity/interaction/storage; production entrances stay shut."""
import copy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sqlite3
import sys
import time

import pytest

from app.services import personal_local_consent as consent
from app.services.personal_local_authority import source_key,REAL,spec_wire
from app.services.personal_local_source import SyntheticApprovalSource
from app.services.personal_local_trial import PersonalLocalRealTrialLaunch,canonical,ENVELOPE
from app.smoke.budget import RequestBudget
from synthetic_windows_privacy import privacy_for_root,SYNTHETIC_SID
from test_personal_local_connection import connection_config,approval

COMMIT='1'*40
ID='a'*32


def environment(local):
    fixture=Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])
    return consent.SyntheticConsentEnvironment.fixture(local,privacy_for_root(fixture)(),commit=COMMIT,sid=SYNTHETIC_SID)


def case(root):
    local=root/'os-local';local.mkdir(parents=True)
    env=environment(local)
    namespace=consent.ConsentNamespace.provision_fixture(env)
    config=connection_config(root/'trial',trial_id='consent-'+hashlib.sha256(str(root).encode()).hexdigest()[:16])
    spec=approval(config,not_after=time.monotonic()+300)
    subject=consent.ConsentSubject.capture_fixture(config,spec,namespace,approved_commit=COMMIT,approval_id=ID)
    return env,namespace,config,spec,subject


def receipt_for(env,namespace,config,spec,subject=None):
    subject=subject or consent.ConsentSubject.capture_fixture(config,spec,namespace,approved_commit=COMMIT,approval_id=ID)
    return consent.ConsentSession.begin_fixture(subject,namespace).confirm_fixture()


def test_display_exact_subject_reservation_and_fake_launch(tmp_path,monkeypatch):
    env,ns,config,spec,subject=case(tmp_path)
    displays=[]
    env.change(after_display=lambda view,challenge:displays.append((view,challenge)))
    receipt=receipt_for(env,ns,config,spec,subject)
    assert displays[0][0]==subject.to_bytes()
    value=json.loads(displays[0][0])
    assert value['commit']==COMMIT and value['sid']==SYNTHETIC_SID
    assert value['config']==json.loads(config.to_bytes()) and value['spec']==json.loads(canonical(spec_wire(spec)))
    assert str(ns.path)==str(env._state['local'].joinpath(*consent.SUFFIX))
    writes=[];publish=RequestBudget._publish
    def observed(cls,path,value):writes.append(path.name);return publish(path,value)
    monkeypatch.setattr(RequestBudget,'_publish',classmethod(observed))
    launch=receipt.issue_fake(config,spec)
    assert launch.admitted() and launch.requires_handoff
    envelope=json.loads((config.root_path/ENVELOPE).read_bytes())
    assert envelope['consent_sha256']==subject.digest
    record=json.loads((ns.path/'consumption'/ID/'source-reservation.json').read_bytes())
    assert record['consent_sha256']==subject.digest
    assert writes==['source-reservation.json']
    for _ in range(5):assert launch.admitted()
    assert writes==['source-reservation.json']
    with pytest.raises(ValueError):receipt.issue_fake(config,spec)


@pytest.mark.parametrize('fault',['cancel','noninteractive','mismatch','commit','sid','expiry','swap','unknown','callback-error'])
def test_bad_confirmation_never_reaches_reservation(tmp_path,fault):
    env,ns,config,spec,subject=case(tmp_path)
    session=consent.ConsentSession.begin_fixture(subject,ns)
    if fault=='cancel':env.change(decision='cancel')
    elif fault=='noninteractive':env.change(interactive=False)
    elif fault=='mismatch':env.change(decision='APPROVE')
    elif fault in {'commit','sid','unknown'}:
        change={'commit':'2'*40} if fault=='commit' else {'sid':'S-1-5-21-7-8-9-1001'} if fault=='sid' else {'unknown':True}
        env.change(after_display=lambda *_:env.change(**change))
    elif fault=='expiry':env.change(after_display=lambda *_:env._state.update(clock=lambda:spec.not_after))
    elif fault=='swap':env.change(after_display=lambda *_:object.__setattr__(subject,'approved_commit','2'*40))
    else:
        def error(*_):raise OSError('synthetic confirmation UNKNOWN')
        env.change(after_display=error)
    if fault=='cancel':assert session.confirm_fixture() is None
    else:
        with pytest.raises((ValueError,OSError)):session.confirm_fixture()
    assert not (ns.path/'consumption'/ID).exists() and not (config.root_path/ENVELOPE).exists()
    with pytest.raises(ValueError):session.confirm_fixture()


@pytest.mark.parametrize('fault',['config','spec','runtime','assets','sid','commit','expiry','copy','json'])
def test_receipt_cannot_authorize_another_target_or_revive(tmp_path,fault):
    env,ns,config,spec,subject=case(tmp_path)
    receipt=receipt_for(env,ns,config,spec)
    if fault=='config':config=replace(config,settings_json='{"max_ref_seconds":1.0}')
    elif fault=='spec':spec=replace(spec,not_after=spec.not_after+1)
    elif fault=='runtime':spec=replace(spec,runtime=replace(spec.runtime,version='wrong'))
    elif fault=='assets':config=replace(config,assets=tuple(replace(a,sha256='0'*64) if i==0 else a for i,a in enumerate(config.assets)))
    elif fault=='sid':env.change(sid='S-1-5-21-7-8-9-1001')
    elif fault=='commit':env.change(commit='2'*40)
    elif fault=='expiry':env._state['clock']=lambda:spec.not_after
    elif fault=='copy':receipt=copy.copy(receipt)
    else:receipt=subject.to_bytes()
    with pytest.raises(ValueError):
        SyntheticApprovalSource.approve(config,spec,approval_id=ID,consent=receipt)
    assert not (config.root_path/ENVELOPE).exists()


@pytest.mark.parametrize('fault',['owner','dacl','reparse','ancestor','missing','replaced','marker','database','ready-missing','ready-owner','pending'])
def test_namespace_reopen_fails_closed_without_repair(tmp_path,fault):
    env,ns,config,spec,_=case(tmp_path)
    if fault=='owner':env.security_fault(ns.path,owner='S-1-5-21-7-8-9-1001')
    elif fault=='dacl':env.security_fault(ns.path,dacl='D:(A;;FA;;;WD)')
    elif fault=='reparse':env.security_fault(ns.path,reparse=True)
    elif fault=='ancestor':env.security_fault(env._state['local'],reparse=True)
    elif fault=='missing':(ns.path/'consumption/authority.json').unlink()
    elif fault=='marker':(ns.path/'consumption/authority.json').write_bytes(b'{}')
    elif fault=='database':(ns.path/'consumption/registry.sqlite3').unlink()
    elif fault=='ready-missing':(ns.path/'namespace-ready.json').unlink()
    elif fault=='ready-owner':env.security_fault(ns.path/'namespace-ready.json',owner='S-1-5-21-7-8-9-1001')
    elif fault=='pending':(ns.path/'namespace-ready.pending').write_bytes(b'synthetic UNKNOWN')
    else:
        data=ns.path/'consumption/registry.sqlite3';raw=data.read_bytes()
        data.rename(tmp_path/'old-db');data.write_bytes(raw)
    with pytest.raises((ValueError,OSError,KeyError)):consent.ConsentNamespace.reopen_fixture(env)
    assert not (config.root_path/ENVELOPE).exists()
    with pytest.raises((ValueError,OSError)):consent.ConsentNamespace.provision_fixture(env)


def test_currentness_expiry_unknown_and_commit_change_are_irreversible(tmp_path):
    env,ns,config,spec,_=case(tmp_path)
    receipt=receipt_for(env,ns,config,spec)
    launch=receipt.issue_fake(config,spec)
    env.change(commit='2'*40)
    assert not launch.admitted()
    env.change(commit=COMMIT)
    assert not launch.admitted() and not receipt.current()


def test_unknown_after_reservation_refuses_new_consent_and_root(tmp_path,monkeypatch):
    env,ns,config,spec,_=case(tmp_path)
    receipt=receipt_for(env,ns,config,spec)
    publish=RequestBudget._publish
    def unknown(cls,path,value):publish(path,value);raise OSError('synthetic persistence UNKNOWN')
    with monkeypatch.context() as patch:
        patch.setattr(RequestBudget,'_publish',classmethod(unknown))
        with pytest.raises(OSError):receipt.issue_fake(config,spec)
    config2=connection_config(tmp_path/'another',trial_id='another')
    spec2=approval(config2)
    with pytest.raises(ValueError):consent.ConsentNamespace.reopen_fixture(environment(env._state['local']))


def test_production_gates_precede_data_identity_key_and_provision(tmp_path,monkeypatch):
    class Poison:
        def __getattribute__(self,name):raise AssertionError('closed gate must run first')
    monkeypatch.setenv('LOCALAPPDATA',str(tmp_path/'untrusted'))
    monkeypatch.setenv('PUELLA_REAL_APPROVED','yes')
    for method in (consent.production_environment,consent.provision_production_namespace,
                   consent.read_production_bootstrap_key,consent.confirm_production):
        with pytest.raises(ValueError,match='CLOSED'):method(Poison())
    with pytest.raises(ValueError,match='CLOSED'):source_key(REAL)
    with pytest.raises(ValueError,match='CLOSED'):PersonalLocalRealTrialLaunch.issue_real(Poison(),Poison(),Poison())
    assert not (tmp_path/'untrusted').exists()


def test_environment_change_waits_for_existing_effect_scope(tmp_path):
    import threading
    env,ns,config,spec,_=case(tmp_path)
    receipt=receipt_for(env,ns,config,spec);launch=receipt.issue_fake(config,spec)
    scope=launch.verification_scope(lambda:False);scope.__enter__()
    attempted,finished=threading.Event(),threading.Event()
    def change():attempted.set();env.change(commit='2'*40);finished.set()
    thread=threading.Thread(target=change)
    try:
        with launch.effect_scope() as current:
            assert current
            thread.start();assert attempted.wait(2)
            assert not finished.wait(.1)
        thread.join(3);assert finished.is_set() and not launch.admitted()
    finally:
        if thread.ident is not None:thread.join(3)
        scope.__exit__(None,None,None)


def test_commit_change_during_durable_publication_never_publishes_launch(tmp_path,monkeypatch):
    env,ns,config,spec,_=case(tmp_path)
    receipt=receipt_for(env,ns,config,spec)
    publish=RequestBudget._publish
    def changed(cls,path,value):
        publish(path,value);env.change(commit='2'*40)
    with monkeypatch.context() as patch:
        patch.setattr(RequestBudget,'_publish',classmethod(changed))
        with pytest.raises(ValueError):receipt.issue_fake(config,spec)
    assert not (config.root_path/ENVELOPE).exists()
    assert (ns.path/'consumption'/ID/'source-reservation.json').exists()


def test_private_creation_release_unknown_has_no_ready_marker(tmp_path,monkeypatch):
    from contextlib import contextmanager
    local=tmp_path/'os-local';local.mkdir()
    env=environment(local);privacy=env._state['privacy'];fresh=privacy.fresh_directory
    @contextmanager
    def unknown(path):
        with fresh(path):yield path
        if path.name=='v1':raise OSError('synthetic creation return UNKNOWN')
    monkeypatch.setattr(privacy,'fresh_directory',unknown)
    with pytest.raises(OSError):consent.ConsentNamespace.provision_fixture(env)
    assert not (consent.namespace_path(local)/'namespace-ready.json').exists()
    with pytest.raises(OSError):consent.ConsentNamespace.reopen_fixture(env)


def test_same_namespace_distinct_pid_root_competition_and_restart(tmp_path):
    env,ns,_,_,_=case(tmp_path)
    children=[]
    def start(number):
        root=tmp_path/('pid-trial-'+str(number))
        config=connection_config(root,trial_id='pid-consent-'+str(number))
        spec=approval(config,not_after=time.monotonic()+300)
        incoming=tmp_path/('in'+str(number)+'.json');out=tmp_path/('out'+str(number)+'.json')
        incoming.write_bytes(canonical(dict(config=json.loads(config.to_bytes()),spec=spec_wire(spec))))
        process=subprocess.Popen([sys.executable,'-B',str(Path(__file__).with_name('personal_local_consent_probe.py')),
            str(env._state['local']),str(incoming),str(out)],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        children.append(process)
        return process,out
    try:
        participants=[start(i) for i in range(2)]
        codes=[]
        for process,out in participants:
            stdout,stderr=process.communicate(timeout=40)
            assert not stdout and not stderr,(stdout,stderr)
            codes.append(process.returncode)
            assert json.loads(out.read_bytes())['status'] in {'ISSUED','REFUSED'}
        assert sorted(codes)==[0,7]
        process,out=start(2);stdout,stderr=process.communicate(timeout=40)
        assert not stdout and not stderr and process.returncode==7
    finally:
        for process in children:
            if process.poll() is None:process.kill();process.communicate(timeout=10)


@pytest.mark.parametrize('fault',['owner','dacl','reparse','ready','pending','identity'])
def test_live_namespace_damage_is_terminal_even_after_restore(tmp_path,fault):
    env,ns,config,spec,_=case(tmp_path)
    receipt=receipt_for(env,ns,config,spec);launch=receipt.issue_fake(config,spec)
    if fault in {'owner','dacl','reparse'}:
        value={'owner':'S-1-5-21-7-8-9-1001'} if fault=='owner' else {'dacl':'D:(A;;FA;;;WD)'} if fault=='dacl' else {'reparse':True}
        env.security_fault(ns.path,**value)
        restore=lambda:env.security_fault(ns.path)
    elif fault=='ready':
        path=ns.path/'namespace-ready.json';raw=path.read_bytes();path.unlink()
        restore=lambda:path.write_bytes(raw)
    elif fault=='pending':
        path=ns.path/'namespace-ready.pending';path.write_bytes(b'synthetic UNKNOWN')
        restore=path.unlink
    else:
        old=ns.path.with_name('old-namespace');ns.path.rename(old);ns.path.mkdir()
        for path in old.iterdir():path.rename(ns.path/path.name)
        def restore():
            for path in ns.path.iterdir():path.rename(old/path.name)
            ns.path.rmdir();old.rename(ns.path)
    assert not receipt.current() and not launch.admitted()
    restore()
    assert not receipt.current() and not launch.admitted()


@pytest.mark.parametrize('record',[False,True])
@pytest.mark.parametrize('fault',['owner','dacl','reparse'])
def test_reservation_descendant_security_is_current(tmp_path,record,fault):
    env,ns,config,spec,_=case(tmp_path)
    receipt=receipt_for(env,ns,config,spec);launch=receipt.issue_fake(config,spec)
    directory=ns.path/'consumption'/ID
    path=directory/'source-reservation.json' if record else directory
    env.security_fault(path,**({'owner':'S-1-5-21-7-8-9-1001'} if fault=='owner' else {'dacl':'D:(A;;FA;;;WD)'} if fault=='dacl' else {'reparse':True}))
    assert not receipt.current() and not launch.admitted()
    env.security_fault(path)
    assert not receipt.current() and not launch.admitted()


@pytest.mark.parametrize('fault',['orphan','record','database','pending','row-only','record-only'])
def test_reopen_validates_existing_reservation_structure(tmp_path,fault):
    env,ns,config,spec,_=case(tmp_path)
    receipt_for(env,ns,config,spec).issue_fake(config,spec)
    if fault=='orphan':(ns.path/'consumption'/('b'*32)).mkdir()
    elif fault=='record':(ns.path/'consumption'/ID/'source-reservation.json').write_bytes(b'{}')
    elif fault=='pending':(ns.path/'consumption'/ID/'source-reservation.pending').write_bytes(b'UNKNOWN')
    elif fault=='row-only':(ns.path/'consumption'/ID/'source-reservation.json').unlink()
    elif fault=='record-only':
        with sqlite3.connect(ns.path/'consumption/registry.sqlite3') as db:db.execute('DELETE FROM trials')
    else:(ns.path/'consumption/registry.sqlite3').write_bytes(b'synthetic damaged registry')
    with pytest.raises((ValueError,OSError,sqlite3.DatabaseError)):
        consent.ConsentNamespace.reopen_fixture(env)


@pytest.mark.parametrize('record',[False,True])
@pytest.mark.parametrize('fault',['owner','dacl','reparse'])
def test_future_reservation_security_refuses_before_publication(tmp_path,record,fault):
    env,ns,config,spec,_=case(tmp_path)
    receipt=receipt_for(env,ns,config,spec)
    directory=ns.path/'consumption'/ID
    path=directory/'source-reservation.json' if record else directory
    value={'owner':'S-1-5-21-7-8-9-1001'} if fault=='owner' else {'dacl':'D:(A;;FA;;;WD)'} if fault=='dacl' else {'reparse':True}
    env.security_fault(path,**value)
    with pytest.raises((ValueError,OSError)):receipt.issue_fake(config,spec)
    assert not directory.exists() and not (config.root_path/ENVELOPE).exists()
    env.security_fault(path)
    assert not receipt.current()


def test_reservation_private_scope_unknown_keeps_consumed_record(tmp_path,monkeypatch):
    from contextlib import contextmanager
    env,ns,config,spec,_=case(tmp_path)
    receipt=receipt_for(env,ns,config,spec);privacy=env._state['privacy'];fresh=privacy.fresh_directory
    @contextmanager
    def unknown(path):
        with fresh(path):yield path
        if path.name==ID:raise OSError('synthetic reservation directory return UNKNOWN')
    with monkeypatch.context() as patch:
        patch.setattr(privacy,'fresh_directory',unknown)
        with pytest.raises(OSError):receipt.issue_fake(config,spec)
    assert not (config.root_path/ENVELOPE).exists()
    reopened=consent.ConsentNamespace.reopen_fixture(environment(env._state['local']))
    other=connection_config(tmp_path/'other-trial',trial_id='scope-unknown-retry')
    other_spec=approval(other)
    next_receipt=receipt_for(reopened._state['environment'],reopened,other,other_spec)
    with pytest.raises(ValueError):next_receipt.issue_fake(other,other_spec)


def test_validate_damage_is_terminal_for_same_namespace_object(tmp_path):
    env,ns,config,spec,_=case(tmp_path)
    extra=ns.path/'consumption'/('b'*32);extra.mkdir()
    with pytest.raises(ValueError):ns.validate()
    extra.rmdir()
    with pytest.raises(ValueError):ns.validate()
    assert not (config.root_path/ENVELOPE).exists()
