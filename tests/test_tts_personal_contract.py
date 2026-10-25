"""Synthetic license facts/decision/reference, never real asset access."""
from datetime import datetime
import hashlib
import json
from pathlib import Path
from contextlib import contextmanager

import pytest

from test_tts_real_entry import candidate,NOW,synthetic_catalogue
from test_tts_service import service_factory,wait_until
from app.smoke import tts_real_entry
from app.smoke.tts_real_entry import canonical,validate_plan,RealTtsNotAuthorized
from app.smoke.tts_personal_contract import SCOPE,personal_conditions,record_documents
from app.smoke.tts_source_pin import render_changes,verify_changes


def personal_candidate(tmp_path):
    plan=candidate(tmp_path)
    plan.update(version=4,scope=SCOPE)
    plan['rights']['sony']='UNKNOWN'
    plan['rights_records']['sony']=str(Path(plan['root'])/'licenses/sony-license-facts.json')
    plan['personal_local']=personal_conditions(plan)
    module=Path(plan['repo'])/'app/smoke/tts_personal_contract.py'
    module.write_bytes(b'# synthetic contract source fixture, never imported\n')
    plan['files'].append(dict(role='source',kind='raw',path=str(module),size=module.stat().st_size,sha256=hashlib.sha256(module.read_bytes()).hexdigest()))
    for path,data in record_documents(plan).items():
        path.write_bytes(data)
        plan['files'].append(dict(role='notice',kind='raw',path=str(path),size=len(data),sha256=hashlib.sha256(data).hexdigest()))
    Path(plan['pin']).write_bytes(canonical(plan))
    return plan


def active_personal(tmp_path,monkeypatch):
    plan=personal_candidate(tmp_path)
    source=Path(next(p['path'] for p in plan['files'] if p['kind']=='seal'))
    changes=render_changes(source.read_bytes(),plan);source.write_bytes(changes['active'])
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return NOW
    monkeypatch.setattr(tts_real_entry,'datetime',Clock)
    monkeypatch.setattr(tts_real_entry,'_APPROVED_REAL_PIN',canonical(plan))
    return plan,validate_plan(plan,now=NOW),changes


def test_personal_candidate_keeps_license_unknown_and_has_no_authority(tmp_path):
    plan=personal_candidate(tmp_path);launch=validate_plan(plan,now=NOW)
    assert plan['rights']['sony']=='UNKNOWN' and plan['rights']['reference'] is True
    assert not launch.admitted()
    documents=record_documents(plan)
    decision=json.loads(documents[Path(plan['personal_local']['record'])])
    assert decision['is_license'] is False and decision['is_execution_authorization'] is False
    from app.smoke.tts_first_trial import compose_first_trial
    with pytest.raises(RealTtsNotAuthorized):compose_first_trial(object(),launch)


@pytest.mark.parametrize('field,value',[
    ('license_status','CONFIRMED'),('prohibition_status','CONFIRMED'),('prohibition_status','UNKNOWN'),
    ('sony_revision','0'*40),('purpose','commercial'),('single_user_pc',False),('single_user_pc',1),
    ('publish',True),('share',True),('distribute',True),('sell',True),('publish',0),
    ('decision','allow-unknown-anything'),('record','C:/elsewhere/record.json'),
])
def test_personal_conditions_are_strict_and_prohibitions_stop(tmp_path,field,value):
    plan=personal_candidate(tmp_path);plan['personal_local'][field]=value
    with pytest.raises(ValueError):validate_plan(plan,now=NOW,verify_files=False)


@pytest.mark.parametrize('change',['reference-unknown','reference-false','sony-true','base-unknown','wrong-scope','old-schema','extra','reference-as-decision','sony-as-decision','missing-record','missing-source'])
def test_sony_decision_cannot_authorize_other_rights_or_scope(tmp_path,change):
    plan=personal_candidate(tmp_path)
    if change=='reference-unknown':plan['rights']['reference']='UNKNOWN'
    if change=='reference-false':plan['rights']['reference']=False
    if change=='sony-true':plan['rights']['sony']=True
    if change=='base-unknown':plan['rights']['base']='UNKNOWN'
    if change=='wrong-scope':plan['scope']='real-tts-first'
    if change=='old-schema':plan['version']=3
    if change=='extra':plan['personal_local']['allow_unknown']=True
    if change=='reference-as-decision':plan['rights_records']['reference']=plan['personal_local']['record']
    if change=='sony-as-decision':plan['rights_records']['sony']=plan['personal_local']['record']
    if change=='missing-record':plan['files']=[p for p in plan['files'] if p['path']!=plan['personal_local']['record']]
    if change=='missing-source':plan['files']=[p for p in plan['files'] if not p['path'].endswith('tts_personal_contract.py')]
    with pytest.raises(ValueError):validate_plan(plan,now=NOW,verify_files=False)


@pytest.mark.parametrize('record',['facts','decision'])
def test_even_rehashed_false_or_expanded_record_is_refused(tmp_path,record):
    plan=personal_candidate(tmp_path)
    path=Path(plan['rights_records']['sony'] if record=='facts' else plan['personal_local']['record'])
    data=json.loads(path.read_bytes())
    if record=='facts':data['prohibition_status']='CONFIRMED'
    else:data['target']['limits']['generate']=2
    raw=canonical(data);path.write_bytes(raw)
    item=next(p for p in plan['files'] if Path(p['path'])==path)
    item.update(size=len(raw),sha256=hashlib.sha256(raw).hexdigest())
    with pytest.raises(ValueError):validate_plan(plan,now=NOW,verify_files=False)


@pytest.mark.parametrize('field',['root','evidence','commit','expires_utc','text_sha256'])
def test_acknowledgement_is_bound_to_exact_trial_target(tmp_path,field):
    plan=personal_candidate(tmp_path)
    plan[field]=('2'*40 if field=='commit' else '2'*64 if field=='text_sha256' else
                 '2020-01-01T00:59:00Z' if field=='expires_utc' else str(tmp_path/'other'))
    with pytest.raises(ValueError):validate_plan(plan,now=NOW,verify_files=False)


def test_personal_records_follow_existing_retained_custody_and_source_diff(tmp_path,monkeypatch):
    plan,launch,changes=active_personal(tmp_path,monkeypatch)
    assert launch.admitted()
    verify_changes(changes['resealed'],plan,changes)
    assert launch.matches((plan['interpreter'],*plan['argv']),plan['cwd'],plan['environment'])
    with launch.verification_scope(lambda:False):
        for path in record_documents(plan):
            with pytest.raises(OSError):path.write_bytes(b'changed')
    path=Path(plan['personal_local']['record']);path.write_bytes(b'changed')
    with pytest.raises(ValueError):
        with launch.verification_scope(lambda:False):pytest.fail('changed decision admitted')


def test_personal_metadata_does_not_hash_on_gui(tmp_path,monkeypatch):
    plan,launch,_=active_personal(tmp_path,monkeypatch)
    for method in ('open','read_bytes','stat','lstat','rglob'):
        monkeypatch.setattr(Path,method,lambda *a,**kw:pytest.fail('GUI filesystem access'))
    assert launch.admitted()
    assert launch.matches((plan['interpreter'],*plan['argv']),plan['cwd'],plan['environment'])


def test_schema_three_keeps_original_confirmed_rights_contract(tmp_path):
    plan=candidate(tmp_path);assert validate_plan(plan,now=NOW)
    plan['rights']['sony']='UNKNOWN'
    with pytest.raises(ValueError):validate_plan(plan,now=NOW,verify_files=False)


def test_reference_record_and_asset_changes_invalidate_old_decision(tmp_path):
    plan=personal_candidate(tmp_path)
    path=Path(plan['rights_records']['reference']);raw=b'synthetic changed reference rights record'
    path.write_bytes(raw)
    item=next(p for p in plan['files'] if Path(p['path'])==path)
    item.update(size=len(raw),sha256=hashlib.sha256(raw).hexdigest())
    with pytest.raises(ValueError):validate_plan(plan,now=NOW,verify_files=False)


def test_expired_personal_scope_never_refunds_or_extends_window(tmp_path,monkeypatch):
    plan,launch,_=active_personal(tmp_path,monkeypatch)
    class Expired(datetime):
        @classmethod
        def now(cls,tz=None):return NOW.replace(hour=2)
    monkeypatch.setattr(tts_real_entry,'datetime',Expired)
    assert not launch.admitted()
    with pytest.raises(ValueError):validate_plan(plan,now=NOW.replace(hour=2),verify_files=False)


@pytest.mark.parametrize('change',['role','kind'])
def test_personal_contract_source_role_cannot_be_reclassified(tmp_path,change):
    plan=personal_candidate(tmp_path)
    item=next(p for p in plan['files'] if p['path'].endswith('tts_personal_contract.py'))
    item[change]='dependency' if change=='role' else 'seal'
    with pytest.raises(ValueError):validate_plan(plan,now=NOW,verify_files=False)


@pytest.mark.parametrize('phase',['preload','claim','prepare','generate'])
def test_personal_phase_receipts_remain_single_use(tmp_path,phase):
    from app.smoke.tts_real_entry import match_request
    plan=personal_candidate(tmp_path);orders={}
    view=dict(kind=phase,order=0,explicit=True,base=True,reference=plan['voice']['reference'],
              settings={},fallback=False,text_sha256=plan['text_sha256'])
    assert match_request(plan,view,orders,consume_order=1)
    assert not match_request(plan,view,orders,consume_order=2)
    view['order']=1;assert match_request(plan,view,orders)


@pytest.mark.parametrize('bad_record',[False,True])
def test_personal_custody_returns_on_same_native_fake_owner(qapp,service_factory,tmp_path,monkeypatch,bad_record):
    from app.services.tts_native_resources import _NativeResources
    from app.services.tts_service import TtsFakeWorkerLaunch
    plan,launch,_=active_personal(tmp_path,monkeypatch)
    if bad_record:Path(plan['personal_local']['record']).write_bytes(b'changed synthetic record')
    @contextmanager
    def scope(run):
        with launch.verification_scope(run._verification_cancelled):yield
    monkeypatch.setattr(_NativeResources,'_verification_scope',scope)
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    results=[];failures=[]
    service.generation_succeeded.connect(results.append);service.generation_failed.connect(failures.append)
    service.generate('synthetic',no_ref=True) # Fixed Fake only; never a real command.
    wait_until(qapp,lambda:bool(results or failures),timeout=12)
    run=service._process.resources
    if bad_record:assert failures and not results and not run._created
    else:
        assert results and run._created
        with pytest.raises(OSError):Path(plan['personal_local']['record']).write_bytes(b'changed')
    service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    assert run.observe()[0].complete and not run._thread.is_alive() and not run._assets_verified
