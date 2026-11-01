"""Durable source consumption; synthetic assets and supervised fixture children."""
import copy
from contextlib import contextmanager,ExitStack
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import subprocess
import sys
import time

import pytest

from app.services.personal_local_authority import TrialExecutionApproval,spec_wire,REAL,SYNTHETIC,source_key
from app.services.personal_local_trial import PersonalLocalRealTrialLaunch,canonical
from app.services.personal_local_source import SyntheticApprovalSource,_SourceAuthority
from app.smoke.budget import RequestBudget
from test_personal_local_authority import source_store,source_for,issued
from test_personal_local_connection import connection_config,approval


ID='a'*32


def prepared(root,approval_id=ID):
    config=connection_config(root,trial_id='source-'+hashlib.sha256(str(root).encode()).hexdigest()[:20])
    spec=approval(config,not_after=time.monotonic()+300)
    return config,spec,source_for(config,spec,approval_id)


def test_durable_reservation_precedes_approval_and_internal_checks_are_readonly(tmp_path,source_store,monkeypatch):
    config,spec,source=prepared(tmp_path/'trial')
    assert not source.current()
    events=[];publish=RequestBudget._publish
    def observed(cls,path,value):
        assert not (config.root_path/'.personal-local-first-trial.json').exists()
        events.append('durable');return publish(path,value)
    monkeypatch.setattr(RequestBudget,'_publish',classmethod(observed))
    token=TrialExecutionApproval.synthetic(config,spec,source=source)
    launch=PersonalLocalRealTrialLaunch.from_approval(token)
    assert events==['durable']
    for _ in range(10):assert token.current(launch) and launch.admitted()
    assert events==['durable']
    with pytest.raises(ValueError):PersonalLocalRealTrialLaunch.from_approval(token)
    with pytest.raises(ValueError):source.reserve(config,spec)
    assert not source.current()  # An attempted reuse irreversibly revokes this source.
    assert not launch.admitted()


@pytest.mark.parametrize('change',['same','root','trial','settings','expiry','runtime'])
def test_same_approval_id_cannot_be_reissued_with_other_spec(tmp_path,source_store,change):
    config,spec,source=prepared(tmp_path/'first')
    token=TrialExecutionApproval.synthetic(config,spec,source=source)
    launch=PersonalLocalRealTrialLaunch.from_approval(token)
    if change=='root':config,spec,_=prepared(tmp_path/'second')
    elif change=='trial':
        config=replace(config,trial_id=config.trial_id+'-other');spec=approval(config)
    elif change=='settings':
        config=replace(config,settings_json=canonical({'max_ref_seconds':1.0}).decode());spec=approval(config)
    elif change=='expiry':spec=replace(spec,not_after=spec.not_after+1)
    elif change=='runtime':spec=replace(spec,runtime=replace(spec.runtime,version='wrong'))
    with pytest.raises(ValueError):
        other=source_for(config,spec,ID)
        TrialExecutionApproval.synthetic(config,spec,source=other)
    # The original exact launch remains usable unless it was explicitly revoked.
    assert token.current(launch)


@pytest.mark.parametrize('fault',['missing-file','damaged-file','missing-row','damaged-row','missing-db','missing-base','access','pending','unknown-file','registry-replaced','marker-changed'])
def test_lost_or_corrupt_reservation_is_not_unused_or_revived(tmp_path,source_store,monkeypatch,fault):
    config,spec,source=prepared(tmp_path/'first')
    token=TrialExecutionApproval.synthetic(config,spec,source=source)
    launch=PersonalLocalRealTrialLaunch.from_approval(token)
    path=source_store/ID/'source-reservation.json'
    original=path.read_bytes()
    if fault=='missing-file':path.unlink()
    elif fault=='damaged-file':path.write_bytes(b'{}')
    elif fault in {'missing-row','damaged-row'}:
        with sqlite3.connect(source_store/'registry.sqlite3') as connection:
            if fault=='missing-row':connection.execute('DELETE FROM trials')
            else:connection.execute("UPDATE trials SET preparation='{}'")
    elif fault=='missing-db':(source_store/'registry.sqlite3').unlink()
    elif fault=='missing-base':(source_store/'authority.json').unlink()
    elif fault=='marker-changed':(source_store/'authority.json').write_bytes(b'{}')
    elif fault=='registry-replaced':
        database=source_store/'registry.sqlite3'
        raw=database.read_bytes()
        database.rename(tmp_path/'held-old-registry')
        database.write_bytes(raw)
    elif fault in {'pending','unknown-file'}:
        (path.parent/('source-reservation.pending' if fault=='pending' else 'unknown')).write_bytes(b'synthetic UNKNOWN')
    else:
        read=Path.read_bytes
        def inaccessible(p):
            if p==path:raise PermissionError('synthetic access UNKNOWN')
            return read(p)
        monkeypatch.setattr(Path,'read_bytes',inaccessible)
    assert not source.current()
    assert not token.current(launch) and not launch.admitted()
    if fault in {'missing-file','damaged-file'}:path.write_bytes(original)
    if fault in {'pending','unknown-file'}:
        (path.parent/('source-reservation.pending' if fault=='pending' else 'unknown')).unlink()
    assert not token.current(launch)  # No positive-cache revival after restoration.
    other,spec2,_=prepared(tmp_path/'other') if fault not in {'missing-db','missing-base','registry-replaced','marker-changed'} else (config,spec,None)
    with pytest.raises((ValueError,OSError,sqlite3.Error)):
        source2=source_for(other,spec2,ID)
        TrialExecutionApproval.synthetic(other,spec2,source=source2)


@pytest.mark.parametrize('point',['before-publish','after-publish','after-commit','envelope'])
def test_storage_unknown_never_publishes_launch_and_poison_survives_restart(tmp_path,source_store,monkeypatch,point):
    config,spec,source=prepared(tmp_path/'trial')
    publish=RequestBudget._publish
    if point in {'before-publish','after-publish'}:
        def unknown(cls,path,value):
            if point=='after-publish':publish(path,value)
            raise OSError('synthetic publication UNKNOWN')
        monkeypatch.setattr(RequestBudget,'_publish',classmethod(unknown))
    elif point=='after-commit':
        original=_SourceAuthority._base
        calls=[]
        def unknown(cls):
            calls.append(True);original()
            if len(calls)==2:raise OSError('synthetic commit receipt UNKNOWN')
        monkeypatch.setattr(_SourceAuthority,'_base',classmethod(unknown))
    else:
        from app.smoke import tts_first_trial_coordinator
        from contextlib import contextmanager
        @contextmanager
        def unknown(path):raise OSError('synthetic envelope UNKNOWN');yield
        monkeypatch.setattr(tts_first_trial_coordinator,'exclusive_stream',unknown)
    with pytest.raises(OSError):TrialExecutionApproval.synthetic(config,spec,source=source)
    monkeypatch.undo()
    # Restore only the fixture location (never restore or repair ledger data).
    monkeypatch.setattr(_SourceAuthority,'_root',classmethod(lambda cls:source_store))
    other,spec2,_=prepared(tmp_path/'other')
    with pytest.raises(ValueError):
        TrialExecutionApproval.synthetic(other,spec2,source=source_for(other,spec2,ID))


def test_unregistered_data_or_fixture_cannot_grant_real_authority(tmp_path,source_store,monkeypatch):
    config,spec,source=prepared(tmp_path/'trial')
    for value in (None,ID,{},canonical({'approval_id':ID}),copy.copy(source)):
        with pytest.raises(ValueError):TrialExecutionApproval.synthetic(config,spec,source=value)
    monkeypatch.setenv('PUELLA_REAL_APPROVED',ID)
    with pytest.raises(ValueError,match='CLOSED'):source_key(REAL)
    with pytest.raises(ValueError,match='CLOSED'):PersonalLocalRealTrialLaunch.issue_real(config,spec,source)
    assert source_key(SYNTHETIC)!=b''
    token=TrialExecutionApproval.synthetic(config,spec,source=source)
    assert PersonalLocalRealTrialLaunch.from_approval(token).admitted()


def test_existing_shared_registry_domain_is_unchanged(tmp_path,source_store,monkeypatch):
    from app.smoke import authority
    from app.smoke.live_execution import PreparedRealAuthority
    ledger=tmp_path/'existing-ledger-fixture'
    monkeypatch.setattr(authority,'AUTHORITY_ROOT',ledger)
    authority.OfflineAuthority.provision_new()
    authority.OfflineAuthority._base()
    # Its individual trial domain differs, but the shared root marker does not.
    assert PreparedRealAuthority.kind!=authority.OfflineAuthority.kind
    PreparedRealAuthority._base()
    with PreparedRealAuthority.registry() as connection:
        assert connection.execute('SELECT * FROM trials').fetchall()==[]
    assert json.loads((ledger/'authority.json').read_bytes())['kind']==authority.KIND


@contextmanager
def native_witness(root):
    from app.services.tts_native_resources import _NativeResources
    token,launch=issued(root)
    launch._state['session_id']='session'
    process=SimpleNamespace(resources=None)
    assert launch.begin_worker(process) and launch.claim_native_start(process)
    owner=_NativeResources(local_launch=launch);process.resources=owner
    assert launch.bind_native(process,owner)
    scope=launch.verification_scope(lambda:False);scope.__enter__()
    owner._started=owner._assets_verified=owner._resumed=True
    owner._verification_stack=ExitStack()
    owner._verified_target=(owner.generation,id(launch),launch.plan_bytes)
    owner._deadline=owner._verification_deadline=time.monotonic()+60
    try:yield token,launch,owner,scope
    finally:
        launch._state['lease_scope']=scope  # Original creator still releases its own frame.
        scope.__exit__(None,None,None)


@pytest.mark.parametrize('gate',['local','local-lease','verification'])
def test_atomic_native_gate_checks_source_once_without_consuming_again(tmp_path,source_store,monkeypatch,gate):
    with native_witness(tmp_path/'trial') as (token,launch,owner,scope):
        source=token._state['source'];current=source.current;calls=[]
        def observed():calls.append(True);return current()
        monkeypatch.setattr(source,'current',observed)
        if gate=='verification':assert owner.verification_current(launch)
        else:assert owner._local_current(require_lease=gate=='local-lease')
        assert calls==[True]
        assert source._state['reserved']


@pytest.mark.parametrize('fault',['source','expiry','owner','generation','session','closed','wrong-type','wrong-launch','closed-generation'])
def test_atomic_native_gate_retains_all_rejections_and_lease_short_circuit(tmp_path,source_store,fault):
    from app.services.personal_local_trial import _CreatorLease
    with native_witness(tmp_path/'trial') as (token,launch,owner,scope):
        if fault=='source':token._state['source']._state['revoked']=True
        elif fault=='expiry':token._state['expires']=time.monotonic()-1
        elif fault=='owner':launch._state['native_owner']=object()
        elif fault=='session':launch._state['session_id']=None
        if fault in {'generation','closed-generation'}:launch._state['native_generation']='other'
        if fault in {'closed','wrong-launch','closed-generation'}:
            invalid=object.__new__(_CreatorLease)
            invalid.launch=object() if fault=='wrong-launch' else launch
            invalid.closed=fault!='wrong-launch'
            launch._state['lease_scope']=invalid
        elif fault=='wrong-type':launch._state['lease_scope']=SimpleNamespace(launch=launch,closed=False)
        assert not owner.verification_current(launch)
        if fault in {'closed','wrong-type','wrong-launch','closed-generation'}:
            assert not launch._state['revoked']  # Original lease-first short circuit.
        assert not owner._local_current(require_lease=True)
        if fault=='closed-generation':assert launch._state['revoked']  # Original native-first short circuit.
        elif fault in {'closed','wrong-type','wrong-launch'}:assert not launch._state['revoked']
        owner.stop();assert owner._stop.is_set()  # Admission never owns cleanup permission.


def probe(root,ledger,config,spec,mode='issue',approval_id=ID):
    input_file=root/'input.json';output_file=root/'result.json'
    root.mkdir()
    input_file.write_bytes(canonical(dict(config=json.loads(config.to_bytes()),spec=spec_wire(spec),approval_id=approval_id)))
    return subprocess.Popen([sys.executable,'-B',str(Path(__file__).with_name('personal_local_source_probe.py')),
        str(ledger),str(input_file),str(output_file),mode],stdout=subprocess.PIPE,stderr=subprocess.PIPE),output_file


def returned(child,path):
    try:stdout,stderr=child.communicate(timeout=40)
    finally:
        if child.poll() is None:child.kill();child.communicate(timeout=10)
    assert not stdout and not stderr,(stdout,stderr)
    return child.returncode,json.loads(path.read_bytes())


def test_distinct_process_and_root_competition_then_restart_refuses(tmp_path,source_store):
    participants=[]
    for n in range(3):
        config,spec,_=prepared(tmp_path/('trial'+str(n)))
        participants.append(probe(tmp_path/('pid'+str(n)),source_store,config,spec))
    try:results=[returned(*participant) for participant in participants]
    finally:
        for child,_ in participants:
            if child.poll() is None:child.kill();child.communicate(timeout=10)
    assert sum(code==0 for code,_ in results)==1,results
    assert all(code in {0,7} for code,_ in results)
    config,spec,_=prepared(tmp_path/'restart')
    assert returned(*probe(tmp_path/'pid-restart',source_store,config,spec))[0]==7


def test_consumed_trial_id_cannot_use_new_source_id_after_restart(tmp_path,source_store):
    config,spec,_=prepared(tmp_path/'first')
    assert returned(*probe(tmp_path/'pid-first',source_store,config,spec))[0]==0
    other=connection_config(tmp_path/'second',trial_id=config.trial_id)
    other_spec=approval(other,not_after=time.monotonic()+300)
    assert returned(*probe(tmp_path/'pid-second',source_store,other,other_spec,approval_id='b'*32))[0]==7


@pytest.mark.parametrize('point',['crash-intent','crash-published','unknown-commit'])
def test_separate_pid_aborted_reservation_is_poison_not_free(tmp_path,source_store,point):
    config,spec,_=prepared(tmp_path/'trial')
    code,result=returned(*probe(tmp_path/'pid1',source_store,config,spec,point))
    if point=='unknown-commit':assert (code,result)==(7,dict(status='REFUSED',phase='reserve',fault_reached=True))
    else:assert (code,result)==(70,dict(status='ABORTED',phase='reserve'))
    other,other_spec,_=prepared(tmp_path/'other')
    assert returned(*probe(tmp_path/'pid2',source_store,other,other_spec))[0]==7
