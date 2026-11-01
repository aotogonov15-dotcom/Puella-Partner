"""No real authority/runtime. Signed source domain is fixed to fixture/Fake."""
import copy
from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from app.services.personal_local_authority import TrialExecutionApproval,child_accept,sign,SYNTHETIC,REAL,source_key,spec_wire
from app.services.personal_local_trial import PersonalLocalRealTrialLaunch,canonical
from test_personal_local_connection import connection_config,approval


@pytest.fixture(autouse=True)
def source_store(tmp_path,monkeypatch):
    from app.services.personal_local_source import SyntheticApprovalSource,_SourceAuthority
    # A fresh explicit fixture ledger, separate from ALL trial roots. Child
    # probes receive this same location through fixed test code, never a grant.
    ledger=tmp_path.parent/(tmp_path.name+'-source')
    monkeypatch.setattr(_SourceAuthority,'_root',classmethod(lambda cls:ledger))
    SyntheticApprovalSource.provision_fixture()
    return ledger


def source_for(config,spec,approval_id=None):
    from app.services.personal_local_source import SyntheticApprovalSource
    approval_id=approval_id or hashlib.sha256(config.trial_id.encode()).hexdigest()[:32]
    return SyntheticApprovalSource.approve(config,spec,approval_id=approval_id)


def authorize(config,spec,**kwargs):
    return TrialExecutionApproval.synthetic(config,spec,source=source_for(config,spec),**kwargs)


def issued(root,**options):
    config=connection_config(root,trial_id='auth-'+hashlib.sha256(str(root).encode()).hexdigest()[:24],**options)
    token=authorize(config,approval(config))
    return token,PersonalLocalRealTrialLaunch.from_approval(token)


def test_closed_real_factory_does_not_inspect_untrusted_data(tmp_path,monkeypatch):
    class Poison:
        def __getattribute__(self,name):raise AssertionError('real gate must reject first')
    monkeypatch.setenv('PUELLA_REAL_APPROVED','1')
    with pytest.raises(ValueError,match='CLOSED'):PersonalLocalRealTrialLaunch.issue_real(Poison(),Poison(),Poison())
    with pytest.raises(ValueError,match='CLOSED'):child_accept(Poison(),Poison(),Poison())
    with pytest.raises(ValueError):PersonalLocalRealTrialLaunch.from_approval(Poison())


def test_registered_issuance_is_exact_and_never_refunded(tmp_path):
    token,launch=issued(tmp_path)
    assert token.current(launch) and launch.admitted() and launch.requires_handoff
    assert not copy.copy(token).current() and not copy.copy(launch).admitted()
    with pytest.raises(ValueError):PersonalLocalRealTrialLaunch.from_approval(token)
    config=launch.config
    with pytest.raises(ValueError):authorize(config,approval(config))
    launch.revoke()
    assert not launch.admitted()
    with pytest.raises(ValueError):authorize(config,approval(config))


def test_unknown_issuance_and_clock_do_not_revive(tmp_path,monkeypatch):
    import os
    config=connection_config(tmp_path,trial_id='unknown-'+hashlib.sha256(str(tmp_path).encode()).hexdigest()[:20])
    original=os.fsync
    monkeypatch.setattr(os,'fsync',lambda fd:(_ for _ in ()).throw(OSError('synthetic UNKNOWN')))
    with pytest.raises(OSError):authorize(config,approval(config))
    monkeypatch.setattr(os,'fsync',original)
    with pytest.raises(ValueError):authorize(config,approval(config))


@pytest.mark.parametrize('fault',['expiry','nonfinite','unknown'])
def test_expired_or_unknown_registered_source_never_revives(tmp_path,fault):
    config=connection_config(tmp_path,trial_id='clock-'+hashlib.sha256(str(tmp_path).encode()).hexdigest()[:20])
    spec=approval(config);now=[spec.not_before+0.5]
    def clock():
        if now[0]=='unknown':raise OSError('synthetic clock UNKNOWN')
        return now[0]
    token=authorize(config,spec,clock=clock)
    launch=PersonalLocalRealTrialLaunch.from_approval(token)
    now[0]=spec.not_after if fault=='expiry' else float('nan') if fault=='nonfinite' else 'unknown'
    assert not token.current(launch)
    now[0]=spec.not_before+0.5
    assert not token.current(launch) and not launch.admitted()
    with pytest.raises(ValueError):PersonalLocalRealTrialLaunch.from_approval(token)


def test_public_id_cannot_be_reissued_in_a_different_root(tmp_path):
    token,launch=issued(tmp_path/'first')
    config=connection_config(tmp_path/'second',trial_id=launch.config.trial_id)
    with pytest.raises(ValueError):authorize(config,approval(config))
    # A copied, unregistered object has no authority even to revoke the original.
    copy.copy(token).revoke()
    assert token.current(launch)


def test_source_revoke_serializes_with_existing_native_effect_scope(tmp_path):
    import threading
    token,launch=issued(tmp_path)
    scope=launch.verification_scope(lambda:False);scope.__enter__()
    attempted,finished=threading.Event(),threading.Event()
    def revoke():
        attempted.set();token.revoke();finished.set()
    thread=threading.Thread(target=revoke)
    try:
        with launch.effect_scope() as current:
            assert current
            thread.start();assert attempted.wait(2)
            assert not finished.wait(.1)
            assert launch.lease_current()
        thread.join(3)
        assert not thread.is_alive() and finished.is_set()
        assert not launch.admitted() and not launch.begin_worker(object())
    finally:
        if thread.ident is not None:thread.join(3)
        scope.__exit__(None,None,None)


@pytest.mark.parametrize('fault',['none','tamper','identity','expiry','replay'])
def test_child_authentication_identity_expiry_and_single_receipt(tmp_path,monkeypatch,fault):
    token,launch=issued(tmp_path)
    spec=token._state['spec'];key=source_key(SYNTHETIC)
    body=dict(realm=SYNTHETIC,config=json.loads(launch.plan_bytes),spec=spec_wire(spec),nonce=token._state['nonce'],
        generation='a'*32,session_id='session-one',parent_pid=1,root_pid=2,
        envelope_size=launch._envelope.size,envelope_sha256=launch._envelope.sha256)
    offer=dict(type='personal_local_offer',offer=sign(key,'offer',body))
    challenge='b'*64
    monkeypatch.setattr('app.services.personal_local_authority.secrets.token_hex',lambda n:challenge)
    expected=dict(offer_sha256=hashlib.sha256(canonical(body)).hexdigest(),pid=11,created=22,challenge=challenge)
    if fault=='tamper':offer['offer']['body']['nonce']='c'*64
    if fault=='identity':expected['pid']=12
    if fault=='replay':(tmp_path/'.personal-local-entry-consumed').write_bytes(b'already consumed')
    packet=canonical(dict(type='personal_local_commit',commit=sign(key,'commit',expected))).decode()+'\n'
    clock=(lambda:spec.not_after) if fault=='expiry' else time.monotonic
    stdout=io.StringIO()
    if fault!='none':
        with pytest.raises((ValueError,FileExistsError)):child_accept(offer,io.StringIO(packet),stdout,synthetic=True,identity=lambda:(11,22),clock=clock)
        assert 'personal_local_ack' not in stdout.getvalue()
    else:
        child,_=child_accept(offer,io.StringIO(packet),stdout,synthetic=True,identity=lambda:(11,22))
        assert child._state['role']=='child'
        assert child.matches(launch.config,spec)
        assert not child.matches(launch.config,replace(spec,not_after=spec.not_after+1))
        assert not copy.copy(child).matches(launch.config,spec)
        assert (tmp_path/'.personal-local-entry-consumed').exists()
        assert 'personal_local_ack' in stdout.getvalue()


def test_handoff_rejects_wrong_native_generation(tmp_path):
    token,launch=issued(tmp_path)
    launch._state['session_id']='session'
    process=SimpleNamespace(resources=None)
    assert launch.begin_worker(process) and launch.claim_native_start(process)
    owner=SimpleNamespace(generation='a'*32);process.resources=owner
    assert launch.bind_native(process,owner)
    assert launch.native_current(owner)
    owner.generation='c'*32
    assert not launch.native_current(owner)
    owner.generation='a'*32
    assert not launch.native_current(owner)


@pytest.mark.parametrize('unknown',[False,True])
def test_registered_lease_release_invalidates_every_native_effect(tmp_path,unknown):
    from contextlib import ExitStack
    from app.services.tts_native_resources import _NativeResources
    token,launch=issued(tmp_path)
    launch._state['session_id']='session'
    process=SimpleNamespace(resources=None)
    assert launch.begin_worker(process) and launch.claim_native_start(process)
    run=_NativeResources(local_launch=launch);process.resources=run
    assert launch.bind_native(process,run)
    scope=launch.verification_scope(lambda:False);scope.__enter__()
    run._started=run._assets_verified=run._resumed=True
    run._verification_stack=ExitStack();run._verified_target=(run.generation,id(launch),launch.plan_bytes)
    run._deadline=run._verification_deadline=time.monotonic()+60;run._input=b''
    launch._state['handoff_ready']=True
    assert run.verification_current(launch) and run.start_delivery_current()
    if unknown:
        original=scope.manager
        class ReleaseUnknown:
            def __exit__(self,*error):
                original.__exit__(*error)
                raise OSError('synthetic release receipt UNKNOWN')
        scope.manager=ReleaseUnknown()
        with pytest.raises(OSError):scope.__exit__(None,None,None)
        assert launch._state['lease_scope'] is scope
    else:scope.__exit__(None,None,None)
    assert not run.verification_current(launch) and not run.start_delivery_current()
    assert run.write(b'{}\n')==-1
    run.stop()  # Admission failure never blocks existing cleanup control.
    assert run._stop.is_set()
