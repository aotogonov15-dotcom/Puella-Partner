"""New issuance -> existing Native -> authenticated strict Fake, never real TTS."""
import json
import pytest

from app.models.character_session import CharacterSessionState
from app.services.personal_local_trial import TEXT
from app.services.tts_native_resources import _NativeResources
from test_tts_service import service_factory,wait_until
from test_personal_local_tts import activate,generate
from test_personal_local_connection_integration import manager_for
from test_personal_local_authority import issued, source_store


@pytest.mark.parametrize('fault',['none','stale','revision','runtime','timeout'])
def test_issued_native_child_handshake_and_single_generation(qapp,service_factory,tmp_path,monkeypatch,fault):
    approval,launch=issued(tmp_path,fault=fault,operation_timeout_ms=10000 if fault=='timeout' else 180000)
    service=service_factory(**launch.tts_options())
    from app.services.tts_native_transport import NativeTtsProcess
    writes=[];original=NativeTtsProcess.write
    def write(process,raw):writes.append(json.loads(raw));return original(process,raw)
    monkeypatch.setattr(NativeTtsProcess,'write',write)
    manager,profiles=manager_for(service,tmp_path)
    data=activate(service,tmp_path,manager=manager,profiles=profiles)
    try:wait_until(qapp,lambda:data[-1].state!=CharacterSessionState.INITIALIZING,timeout=35)
    except AssertionError:pytest.fail(repr((service._stderr_tail,service._process.resources.observe()[0])))
    assert data[-1].state==CharacterSessionState.ACTIVE,(data[-1].failure,service._stderr_tail)
    assert launch._state['handoff_ready'] and (tmp_path/'.personal-local-entry-consumed').exists()
    assert data[2].commit(data[3]).outcome.value=='committed'
    success,failure=[],[]
    service.generation_succeeded.connect(success.append)
    service.generation_failed.connect(failure.append);service.generation_cancelled.connect(failure.append)
    generate(service,data[-1],data[3],TEXT,'issued-one')
    wait_until(qapp,lambda:success or failure,timeout=20)
    if fault=='none':
        assert len(success)==1 and not failure
        assert launch._state['wav_inspection']['frames']==32
        assert service.discard_generated_output(success[0].request_id,reservation_key=success[0].reservation_key)
        generate(service,data[-1],data[3],TEXT,'issued-one')
        assert failure  # Same public id does not recover the already-used budget.
    else:assert not success
    assert [w['type'] for w in writes].count('generate')==1
    assert [w['type'] for w in writes].count('prepare_voice')==1
    generated=next(w for w in writes if w['type']=='generate')
    assert not {'reference','reference_revision','reference_audio'} & generated.keys()
    assert approval._state['nonce'] not in service._stderr_tail
    owner=service._process.resources
    manager.close_current('character_switch');service.shutdown()
    wait_until(qapp,service.is_quiescent,timeout=25)
    assert owner.observe()[0].complete and service._worker_generation==1


@pytest.mark.parametrize('boundary',['create','resume','send','started','identity','partial','generation','source'])
def test_issued_boundary_failure_keeps_original_owner(qapp,service_factory,tmp_path,monkeypatch,boundary):
    approval,launch=issued(tmp_path)
    service=service_factory(**launch.tts_options())
    source_fault=[]
    if boundary=='create':
        original=_NativeResources._start_native
        def start(owner):approval.revoke();return original(owner)
        monkeypatch.setattr(_NativeResources,'_start_native',start)
    if boundary=='resume':
        original=_NativeResources.resume
        def resume(owner,authorize):approval.revoke();return original(owner,authorize)
        monkeypatch.setattr(_NativeResources,'resume',resume)
    if boundary=='source':
        from app.services.personal_local_source import _SourceAuthority
        original=_NativeResources.resume
        def resume(owner,authorize):
            source_fault.append(True)
            source=approval._state['source']
            path=_SourceAuthority._root()/source._state['binding']['approval_id']/'source-reservation.json'
            path.write_bytes(b'{}')
            return original(owner,authorize)
        monkeypatch.setattr(_NativeResources,'resume',resume)
    if boundary=='send':
        original=_NativeResources._pipe_io
        def pipe(owner,name,handle):
            if name=='stdin' and owner._input:approval.revoke()
            return original(owner,name,handle)
        monkeypatch.setattr(_NativeResources,'_pipe_io',pipe)
    if boundary=='started':
        original=_NativeResources.accept_started_delivery
        def started(owner):approval.revoke();return original(owner)
        monkeypatch.setattr(_NativeResources,'accept_started_delivery',started)
    if boundary=='identity':
        original=launch.handoff_receive
        def receive(owner,raw):
            if b'personal_local_hello' in raw:
                frame=json.loads(raw);frame['created']+=1;raw=json.dumps(frame).encode()+b'\n'
            return original(owner,raw)
        monkeypatch.setattr(launch,'handoff_receive',receive)
    if boundary=='partial':
        monkeypatch.setattr(_NativeResources,'_configure_job',lambda owner:(_ for _ in ()).throw(RuntimeError('synthetic partial startup')))
    if boundary=='generation':
        original=_NativeResources._start_native
        def start(owner):launch._state['native_generation']='f'*32;return original(owner)
        monkeypatch.setattr(_NativeResources,'_start_native',start)
    manager,profiles=manager_for(service,tmp_path)
    data=activate(service,tmp_path,manager=manager,profiles=profiles)
    wait_until(qapp,lambda:data[-1].state!=CharacterSessionState.INITIALIZING,timeout=35)
    assert data[-1].state!=CharacterSessionState.ACTIVE
    owner=service._process.resources
    manager.close_current('character_switch');service.shutdown()
    wait_until(qapp,service.is_quiescent,timeout=25)
    assert owner.observe()[0].complete
    if boundary in {'create','resume','source'}:assert not owner._resumed
    if boundary=='source':
        assert source_fault==[True]
        assert not approval._state['source'].current()


@pytest.mark.parametrize('point',['queue','wire','close'])
def test_issued_cancel_or_revoke_does_not_abandon_wav_or_owner(qapp,service_factory,tmp_path,monkeypatch,point):
    approval,launch=issued(tmp_path)
    service=service_factory(**launch.tts_options())
    manager,profiles=manager_for(service,tmp_path)
    data=activate(service,tmp_path,manager=manager,profiles=profiles)
    wait_until(qapp,lambda:data[-1].state!=CharacterSessionState.INITIALIZING,timeout=35)
    failure=data[-1].failure
    assert data[-1].state==CharacterSessionState.ACTIVE,dict(
        code=getattr(failure,'code',None),reason=getattr(failure,'reason',None),
        approval_revoked=approval._state['revoked'],source_revoked=approval._state['source']._state['revoked'],
        metrics=service._process.resources.startup_metrics())
    assert data[2].commit(data[3]).outcome.value=='committed'
    from app.services.tts_native_transport import NativeTtsProcess
    writes=[];original=NativeTtsProcess.write
    def write(process,raw):
        if json.loads(raw)['type']=='generate':
            writes.append(raw)
            if point=='wire':approval.revoke()
        return original(process,raw)
    monkeypatch.setattr(NativeTtsProcess,'write',write)
    if point=='queue':monkeypatch.setattr(service,'_dispatch_next',lambda:None)
    results=[];service.generation_succeeded.connect(results.append)
    owner=service._process.resources
    generate(service,data[-1],data[3],TEXT,'issued-race')
    if point=='queue':approval.revoke()
    manager.close_current('character_switch');service.shutdown()
    wait_until(qapp,service.is_quiescent,timeout=25)
    assert not results and owner.observe()[0].complete
    assert service.owned_wavs.close() and service._worker_generation==1
    if point=='queue':assert not writes
