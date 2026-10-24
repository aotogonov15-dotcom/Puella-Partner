"""Synthetic candidate/entry checks. No model import, asset copy or real identity."""
from datetime import datetime, timezone
import hashlib
from types import SimpleNamespace
from contextlib import contextmanager
import subprocess
import sys
from pathlib import Path
from test_tts_service import service_factory,wait_until
import pytest

from app.smoke.tts_real_entry import (RealTtsNotAuthorized, validate_plan, bind_dependencies,
                                     configure_and_run, main, canonical, match_target, assemble_entry,match_request,_EntryBindings)


def synthetic_bytes(asset):
    if asset.filename=='tokenizer_config.json':return b'{"tokenizer_class":"PreTrainedTokenizerFast"}'
    if asset.filename=='tokenizer.json':return b'{}'
    return b'synthetic-'+asset.role.encode()


@pytest.fixture(autouse=True)
def synthetic_catalogue(monkeypatch):
    from dataclasses import replace
    from app.smoke import tts_entry_assets
    from app.smoke.stage_b_assets import PUBLIC_ASSETS
    monkeypatch.setattr(tts_entry_assets,'PUBLIC_ASSETS',tuple(
        replace(a,size=len(synthetic_bytes(a)),sha256=hashlib.sha256(synthetic_bytes(a)).hexdigest()) for a in PUBLIC_ASSETS))


def candidate(tmp_path):
    root=tmp_path/'root'; root.mkdir(); (root/'worker').mkdir(); (root/'assets').mkdir()
    pins=[]
    roles=['interpreter','entry','source','dependency','dll','notice']
    for role in roles:
        path=root/'licenses/rights.txt' if role=='notice' else root/'repo/app/smoke/worker_bootstrap.py' if role=='entry' else root/role
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(b'synthetic-'+role.encode())
        pins.append(dict(role=role,path=str(path),size=path.stat().st_size,sha256=hashlib.sha256(path.read_bytes()).hexdigest(),kind='raw'))
    source=root/'repo/app/smoke/tts_real_entry.py'
    source.write_bytes(b'"""Synthetic source fixture only."""\n_APPROVED_REAL_PIN = None\n')
    pins.append(dict(role='source',path=str(source),size=source.stat().st_size,sha256=hashlib.sha256(source.read_bytes()).hexdigest(),kind='seal'))
    from app.smoke.tts_entry_assets import PUBLIC_ASSETS
    assets={root/'cache/hf/hub'/a.relative:(a.role,synthetic_bytes(a)) for a in PUBLIC_ASSETS}
    assets.update({root/'cache/hf/hub'/a.relative.parts[0]/'refs/main':('hub_ref',a.revision.encode()) for a in PUBLIC_ASSETS})
    assets.update({root/'Models/44_1_khz/73999_iteration'/n:('sony',b'synthetic-sony') for n in ('enc_c.ckpt','dec_c.ckpt','dec_m_0.ckpt','hparams.yaml')})
    assets[root/'assets/reference.wav']=('reference',b'synthetic-reference')
    for path,(role,data) in assets.items():
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
        pins.append(dict(role=role,path=str(path),size=len(data),sha256=hashlib.sha256(data).hexdigest(),kind='raw'))
    entry=str(root/'repo/app/smoke/worker_bootstrap.py')
    plan=dict(version=3,scope='real-tts-first',started_utc='2020-01-01T00:00:00Z',expires_utc='2020-01-01T01:00:00Z',
              commit='1'*40,root=str(root),evidence=str(tmp_path/'evidence'),interpreter=str(root/'interpreter'),entry=entry,
              argv=['-I','-S','-B',entry,'--reviewed-real',str(root),str(root/'real-tts-pin.json')],cwd=str(root/'worker'),files=pins,
              pin=str(root/'real-tts-pin.json'),repo=str(root/'repo'),upstream=str(root/'upstream'),site_packages=str(root/'site-packages'),
              text_sha256=hashlib.sha256(b'synthetic').hexdigest(),
              gpu=dict(device='cuda:0',precision='bf16'),voice=dict(reference=str(root/'assets/reference.wav'),settings={},lora=None),
              rights={k:True for k in ['base','codec','tokenizer','sony','reference']},
              rights_records={k:str(root/'licenses/rights.txt') for k in ['base','codec','tokenizer','sony','reference']},
              limits={k:1 for k in ['worker','runtime','preload','claim','prepare','generate','play']},
              timeouts=dict(start=10000,preload=600000,claim=600000,prepare=600000,generate=600000,shutdown=2000,kill=1000,cleanup=10000,drain=2000),
              activation_diff='synthetic reviewed activation',reseal_diff='synthetic reviewed reseal')
    plan['limits'].update(api=0,credential=0)
    plan['environment']={k:str(root/v) for k,v in dict(HOME='home',USERPROFILE='home',TEMP='tmp',TMP='tmp',HF_HOME='cache/hf',TORCH_HOME='cache/torch',NUMBA_CACHE_DIR='cache/numba').items()}
    plan['environment'].update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_HUB_DISABLE_TELEMETRY='1',SystemRoot=str(tmp_path/'synthetic-os'),WINDIR=str(tmp_path/'synthetic-os'),PATH=str(tmp_path/'synthetic-os/System32'))
    for name in ('cache/torch','cache/numba'):(root/name).mkdir(parents=True)
    for name in ('home','tmp','upstream','site-packages'):(root/name).mkdir(parents=True,exist_ok=True)
    (tmp_path/'evidence').mkdir()
    (tmp_path/'synthetic-os/System32').mkdir(parents=True)
    from app.smoke.tts_source_pin import transitions
    plan['activation_diff'],plan['reseal_diff']=transitions(plan)
    Path(plan['pin']).write_bytes(canonical(plan))
    return plan


NOW=datetime(2020,1,1,0,30,tzinfo=timezone.utc)


def test_valid_offline_candidate_never_grants_real_execution(tmp_path):
    plan=validate_plan(candidate(tmp_path),now=NOW)
    assert not plan.admitted()
    with pytest.raises(RealTtsNotAuthorized): main('untrusted.json')


@pytest.mark.parametrize('change',['extra','expired','rights','limits','credential','path','file','duplicate','roles','timeout','command'])
def test_candidate_refuses_unknown_or_changed_contract(tmp_path,change):
    p=candidate(tmp_path)
    if change=='extra':p['real_enabled']=True
    if change=='expired':p['expires_utc']='2020-01-01T00:01:00Z'
    if change=='rights':p['rights']['sony']=False
    if change=='limits':p['limits']['generate']=2
    if change=='credential':p['environment']['OPENAI_API_KEY']='synthetic-forbidden'
    if change=='path':p['voice']['reference']=str(tmp_path/'other.wav')
    if change=='file':p['files'][0]['size']+=1
    if change=='duplicate':p['files'].append(p['files'][0])
    if change=='roles':p['files'].pop()
    if change=='timeout':p['timeouts']['generate']+=1
    if change=='command':p['argv'].append('--enable-real')
    with pytest.raises((ValueError,OSError)):validate_plan(p,now=NOW)


def test_dependency_binding_keeps_wrapper_and_fails_missing_watermark(tmp_path):
    (tmp_path/'tokenizer_config.json').write_text('{"tokenizer_class":"PreTrainedTokenizerFast"}',encoding='utf-8')
    (tmp_path/'tokenizer.json').write_text('{}',encoding='utf-8')
    calls=[]
    class Wrapper:
        def __init__(self,tokenizer,add_bos=True):
            self.tokenizer=tokenizer;self.add_bos=add_bos;tokenizer.padding_side='right'
    class Fast:
        @staticmethod
        def from_pretrained(path,**kwargs):
            calls.append((path,kwargs));return SimpleNamespace(is_fast=True)
    class Watermarker:
        _load_backend=staticmethod(lambda **kwargs: None)
        encode_batch=lambda self,audios,**kwargs:audios
    bind_dependencies(SimpleNamespace(PretrainedTextTokenizer=Wrapper),SimpleNamespace(SilentCipherWatermarker=Watermarker),tmp_path,
                      importer=lambda name:SimpleNamespace(PreTrainedTokenizerFast=Fast))
    result=Wrapper.from_pretrained('llm-jp/llm-jp-3-150m',add_bos=False)
    assert result.add_bos is False and result.tokenizer.padding_side=='right'
    assert calls[0][1]==dict(local_files_only=True,trust_remote_code=False,token=False)
    with pytest.raises(RuntimeError):Watermarker._load_backend(device='synthetic')
    with pytest.raises(ValueError):Wrapper.from_pretrained('unapproved/repo')


def test_entry_reuses_stream_configuration_before_worker():
    calls=[];streams=tuple(SimpleNamespace() for _ in range(3));engine=object()
    worker=SimpleNamespace(_configure_standard_streams=lambda *s:calls.append(('streams',s)),
                           run_worker=lambda *s,**k:calls.append(('worker',s,k)))
    configure_and_run(worker,engine,streams)
    assert calls==[('streams',streams),('worker',streams,dict(engine_factory=engine))]


@pytest.mark.parametrize('change',['inventory','role-target','version-bool','rights-int','wrong-command','wrong-cwd','wrong-env'])
def test_fixed_matching_does_not_trust_candidate_self_assertions(tmp_path,change):
    plan=candidate(tmp_path);expected=canonical(plan)
    command=(plan['interpreter'],*plan['argv']);cwd=plan['cwd'];env=dict(plan['environment'])
    if change=='inventory':plan['files'].pop()
    if change=='role-target':plan['files'][0]['path']=plan['files'][1]['path']
    if change=='version-bool':plan['version']=True
    if change=='rights-int':plan['rights']['sony']=1
    if change=='wrong-command':command=(*command,'--extra')
    if change=='wrong-cwd':cwd=plan['root']
    if change=='wrong-env':env['OPENAI_API_KEY']='synthetic-forbidden'
    assert not match_target(plan,command,cwd,env,source_pin=expected,now=NOW)


def test_entry_assembly_order_with_only_synthetic_modules(tmp_path):
    plan=candidate(tmp_path);calls=[];events=[]
    tokenizer_dir=__import__('pathlib').Path(next(p['path'] for p in plan['files'] if p['role']=='tokenizer')).parent
    for name,data in [('tokenizer_config.json',b'{"tokenizer_class":"PreTrainedTokenizerFast"}'),('tokenizer.json',b'{}')]:
        (tokenizer_dir/name).write_bytes(data)
        item=next(p for p in plan['files'] if p['path']==str(tokenizer_dir/name))
        item.update(size=len(data),sha256=hashlib.sha256(data).hexdigest())
    class Wrapper:pass
    class Mark:
        _load_backend=staticmethod(lambda **kwargs:object())
        ready=True
        def encode_batch(self,audios,**kwargs):return audios
    engine=object()
    class Bindings:
        streams=(object(),object(),object())
        def process_context(self):return (plan['interpreter'],*plan['argv']),plan['cwd'],plan['environment']
        def establish_isolation(self,p):calls.append('isolation');return True
        @contextmanager
        def dependency_scope(self,p):
            calls.append('scope')
            try:yield
            finally:calls.append('scope-closed')
        def import_module(self,name):
            calls.append(name)
            return {'irodori_tts.tokenizer':SimpleNamespace(PretrainedTextTokenizer=Wrapper),
                    'irodori_tts.watermark':SimpleNamespace(SilentCipherWatermarker=Mark),
                    'irodori_tts.voice_engine':SimpleNamespace(VoiceEngine=engine),
                    'irodori_tts.local_worker':SimpleNamespace(_configure_standard_streams=lambda *s:calls.append('streams'),
                        run_worker=lambda *s,**kw:calls.append(('worker',kw['engine_factory'] is engine)))}[name]
        observe=staticmethod(events.append)
    assemble_entry(plan,source_pin=canonical(plan),now=NOW,bindings=Bindings())
    assert calls==['isolation','scope','irodori_tts.tokenizer','irodori_tts.watermark','irodori_tts.voice_engine',
                  'irodori_tts.local_worker','streams',('worker',True),'scope-closed']
    audio=SimpleNamespace(numel=lambda:1)
    assert Mark().encode_batch([audio],sample_rate=44100)==[audio] and events==['watermark_encoded']
    Mark.ready=False
    with pytest.raises(RuntimeError):Mark().encode_batch([audio],sample_rate=44100)


def test_isolation_unknown_prevents_all_dependency_effects(tmp_path):
    p=candidate(tmp_path)
    class Bindings:
        def process_context(self):return (p['interpreter'],*p['argv']),p['cwd'],p['environment']
        def establish_isolation(self,p):return None
        def dependency_scope(self,p):pytest.fail('dependencies before isolation')
    with pytest.raises(RealTtsNotAuthorized):assemble_entry(p,source_pin=canonical(p),now=NOW,bindings=Bindings())


def test_closed_real_recipe_cannot_allocate_process_or_output(qapp,tmp_path):
    from app.services.tts_service import TtsService
    recipe=validate_plan(candidate(tmp_path),now=NOW)
    service=TtsService(**recipe.tts_options(),output_dir=tmp_path/'output')
    failures=[];service.generation_failed.connect(failures.append)
    service.generate('synthetic',no_ref=True)
    assert len(failures)==1 and failures[0].code=='worker_not_admitted'
    assert service.worker_generation==0 and service._process.resources is None
    assert not service.has_owned_wav_registry
    service.shutdown();assert service.is_quiescent()


def test_bootstrap_real_gate_precedes_plan_access(tmp_path):
    entry=Path(__file__).resolve().parents[1]/'app/smoke/worker_bootstrap.py'
    result=subprocess.run([sys.executable,'-B',str(entry),'--reviewed-real',str(tmp_path/'never-created'),str(tmp_path/'absent-pin.json')],
                          capture_output=True,timeout=15)
    assert result.returncode==1 and b'real TTS execution not authorized' in result.stderr
    assert not (tmp_path/'never-created').exists()


@pytest.mark.parametrize('phase',['preload','claim','prepare','generate'])
def test_phase_receipts_are_exact_and_never_refunded(tmp_path,phase):
    p=candidate(tmp_path);orders={}
    view=dict(kind=phase,order=0,explicit=True,base=True,reference=p['voice']['reference'],settings={},fallback=False,text_sha256=p['text_sha256'])
    assert match_request(p,view,orders)
    assert match_request(p,view,orders,consume_order=1)
    assert not match_request(p,view,orders) # even same request ID cannot be reused
    view['order']=1
    assert match_request(p,view,orders)
    assert not match_request(p,view,orders,consume_order=2)
    for key,value in [('explicit',False),('base',False) if phase=='claim' else ('reference','other')]:
        changed=dict(view);changed[key]=value
        assert not match_request(p,changed,orders)


@pytest.mark.parametrize('change',['settings','fallback','text_sha256'])
def test_request_settings_no_ref_and_final_text_are_pinned(tmp_path,change):
    p=candidate(tmp_path)
    view=dict(kind='generate',order=0,explicit=True,reference=p['voice']['reference'],settings={},fallback=False,text_sha256=p['text_sha256'])
    view[change]={'seed':99} if change=='settings' else True if change=='fallback' else '0'*64
    assert not match_request(p,view,{})


def test_production_effect_adapter_is_also_source_sealed():
    with pytest.raises(RealTtsNotAuthorized):_EntryBindings()
    adapter=_EntryBindings.__new__(_EntryBindings)
    for call in (lambda:adapter.process_context(),lambda:adapter.establish_isolation({}),
                 lambda:adapter.dependency_scope({}),lambda:adapter.import_module('torch')):
        with pytest.raises(RealTtsNotAuthorized):call()


@pytest.mark.parametrize('phase',['preload','claim','prepare','generate'])
def test_real_request_projection_uses_existing_tts_request_types(qapp,tmp_path,monkeypatch,phase):
    from app.services.tts_service import TtsService,TtsCharacterVoice
    p=candidate(tmp_path);recipe=validate_plan(p,now=NOW)
    service=TtsService(**recipe.tts_options(),output_dir=__import__('pathlib').Path(p['root'])/'wav')
    captured=[]
    monkeypatch.setattr(service,'_admit_worker_request',lambda request:captured.append(request) or False)
    reference=p['voice']['reference']
    if phase=='preload':service.preload(reference,character_session_mode='explicit',lifecycle_owner_id='synthetic-session')
    elif phase=='claim':service.claim_character('synthetic-session','1'*32,TtsCharacterVoice.base(),worker_generation=1)
    elif phase=='prepare':service.prepare_voice(reference,character_session_id='synthetic-session',runtime_generation='1'*32,worker_generation=1)
    else:service.generate('synthetic',reference)
    request=captured[0];request.activation_context=object() # Pure view only: never admission/start authority.
    if phase in {'prepare','generate'}:
        request.character_session_id='synthetic-session';request.runtime_generation='1'*32;request.required_worker_generation=1
    assert service._real_request_matches(request,consume_order=1)
    request.acceptance_order=1
    assert service._real_request_matches(request)
    request.acceptance_order=0
    assert not service._real_request_matches(request)
    assert service.worker_generation==0 and service._process.resources is None
    service.shutdown();assert service.is_quiescent()


@pytest.mark.parametrize('blocked',[False,True])
def test_real_denial_after_wav_reservation_uses_existing_cleanup(qapp,service_factory,monkeypatch,blocked):
    service=service_factory()
    register=service._register_request
    failures=[];physical=[];entered=[];hold=[blocked]
    service.request_physically_completed.connect(physical.append)
    def failure(event):
        failures.append(event)
        assert event.accepted_request is None and service._terminal_batches
        service.shutdown()
        assert not service.is_quiescent()
    service.generation_failed.connect(failure)
    def late_denial(request):
        assert request.reservation_key in service._output_obligations
        entered.append(request.reservation_key)
        registry=service.owned_wavs;cleanup=registry.request_cleanup_ack
        def ack(key):
            if hold[0]:raise OSError('synthetic cleanup pending')
            return cleanup(key)
        monkeypatch.setattr(registry,'request_cleanup_ack',ack)
        service._real_worker_launch=object() # invalid target; never admits real work
        return register(request)
    monkeypatch.setattr(service,'_register_request',late_denial)
    service.generate('synthetic',no_ref=True)
    assert len(entered)==len(failures)==1 and failures[0].reason=='bounded_real_phase_consumed'
    assert service.worker_generation==0 and not physical
    if blocked:assert not service.is_quiescent() and service._output_obligations and service._terminal_batches
    hold[0]=False
    service.shutdown();wait_until(qapp,service.is_quiescent)
    assert not service._output_obligations and not service._terminal_batches and not physical
    assert service.close_owned_wav_registry()
