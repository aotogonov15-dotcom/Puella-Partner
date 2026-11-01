import json
import sqlite3
import pytest

from app.services.personal_local_trial import PersonalLocalRealTrialLaunch, TEXT
from app.models.character_session import CharacterSessionState
from test_tts_service import service_factory, wait_until
from test_personal_local_tts import activate, generate
from test_personal_local_connection import connection_config
from test_personal_local_authority import source_store


def manager_for(service, root):
    from app.models.character_profile import CharacterProfile
    from app.services.character_session_manager import CharacterSessionManager
    from app.services.voice_profile_loader import VoiceProfileLoader
    directory = root/'voices';directory.mkdir(exist_ok=True)
    (directory/'voice-a.json').write_text(json.dumps(dict(voice_profile_id='voice-a',revision=1,
        neutral=dict(reference_audio='reference.wav',preprocessing={},backend_options={}))))
    profile = CharacterProfile(character_id='a',display_name='a',first_person='私',personality=[],
        speaking_style=[],relationship='partner',response_rules=[],voice_profile_id='voice-a')
    return CharacterSessionManager(service,voice_profile_loader=VoiceProfileLoader(directory,asset_root=root/'assets')), {'a':profile}


@pytest.mark.parametrize('fault', ['none','wav_corrupt','wav_partial','wav_empty','stale','revision'])
def test_connection_worker_handle_only_and_wav_validation(qapp,service_factory,tmp_path,fault):
    config = connection_config(tmp_path,fault=fault)
    launch = PersonalLocalRealTrialLaunch.issue_synthetic(config)
    service = service_factory(**launch.tts_options())
    manager, profiles = manager_for(service,tmp_path)
    data = activate(service,tmp_path,manager=manager,profiles=profiles)
    try:wait_until(qapp,lambda:data[-1].state != CharacterSessionState.INITIALIZING,timeout=35)
    except AssertionError:
        pytest.fail(repr((data[-1].state,service._stderr_tail,service._process.resources.observe()[0],
                          service._process.resources.startup_metrics())))
    assert data[-1].state == CharacterSessionState.ACTIVE, (data[-1].failure,service._stderr_tail)
    assert data[2].commit(data[3]).outcome.value == 'committed'
    success, failure = [], []
    service.generation_succeeded.connect(success.append)
    service.generation_failed.connect(failure.append)
    service.generation_cancelled.connect(failure.append)
    generate(service,data[-1],data[3],TEXT,'connection-one')
    wait_until(qapp,lambda:success or failure,timeout=15)
    resources = service._current_worker.process.resources
    if fault == 'none':
        assert len(success) == 1 and not failure
        assert launch._state['wav_inspection']['frames'] == 32
        assert service.discard_generated_output(success[0].request_id,reservation_key=success[0].reservation_key)
    else:assert not success
    manager.close_current('character_switch');service.shutdown()
    wait_until(qapp,service.is_quiescent,timeout=20)
    assert resources.observe()[0].complete and service._worker_generation == 1
    assert service.owned_wavs.close()


@pytest.mark.parametrize('point',['resume','wire','partial'])
def test_connection_stop_races_keep_original_native_owner(qapp,service_factory,tmp_path,monkeypatch,point):
    from app.services.tts_native_resources import _NativeResources
    from app.services.tts_native_transport import NativeTtsProcess
    launch=PersonalLocalRealTrialLaunch.issue_synthetic(connection_config(tmp_path))
    service=service_factory(**launch.tts_options())
    if point == 'resume':
        original=_NativeResources.resume
        def resume(run,authorize):launch.revoke();return original(run,authorize)
        monkeypatch.setattr(_NativeResources,'resume',resume)
    if point == 'partial':
        def partial(run):raise RuntimeError('synthetic partial native startup')
        monkeypatch.setattr(_NativeResources,'_configure_job',partial)
    manager,profiles=manager_for(service,tmp_path)
    data=activate(service,tmp_path,manager=manager,profiles=profiles)
    wait_until(qapp,lambda:data[-1].state != CharacterSessionState.INITIALIZING,timeout=35)
    if point == 'wire':
        assert data[-1].state == CharacterSessionState.ACTIVE
        assert data[2].commit(data[3]).outcome.value=='committed'
        original=NativeTtsProcess.write
        def write(process,raw):
            if json.loads(raw)['type']=='generate':launch.revoke()
            return original(process,raw)
        monkeypatch.setattr(NativeTtsProcess,'write',write)
        generate(service,data[-1],data[3],TEXT,'race-one')
    else:assert data[-1].state in {CharacterSessionState.FAILED,CharacterSessionState.CLOSING,CharacterSessionState.CLOSED}
    resources=service._current_worker.process.resources
    manager.close_current('character_switch');service.shutdown()
    wait_until(qapp,service.is_quiescent,timeout=25)
    assert resources.observe()[0].complete and service._worker_generation==1
    if point == 'resume':assert not resources._resumed
    if point == 'partial':assert not resources.observe()[0].process_created
    assert data[-1].state != CharacterSessionState.ACTIVE
    assert service.owned_wavs.close()


@pytest.mark.parametrize('registered', [False, True])
def test_gui_no_audio_device_save_validate_release_and_close(qapp,tmp_path,registered):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from app.smoke.paths import SmokePaths
    from app.smoke.personal_local_tts import compose_offline_first_trial, observe_completion
    paths = SmokePaths(tmp_path/'app').prepare()
    # Fresh synthetic fixture only, never private reference copying.
    (paths.assets/'synthetic.wav').rename(paths.assets/'reference.wav')
    voice = paths.voices/'smoke-voice.json'
    value = json.loads(voice.read_text());value['neutral']['reference_audio'] = 'reference.wav'
    voice.write_text(json.dumps(value))
    config = connection_config(paths.root,reference=(paths.assets/'reference.wav').read_bytes())
    if registered:
        from app.services.personal_local_authority import TrialExecutionApproval
        from test_personal_local_connection import approval
        from test_personal_local_authority import authorize
        launch = PersonalLocalRealTrialLaunch.from_approval(authorize(config,approval(config)))
    else:launch = PersonalLocalRealTrialLaunch.issue_synthetic(config)
    window, close, sessions, orchestrator = compose_offline_first_trial(qapp,paths,launch)
    product = window.product_composition
    runs, outputs, results = [], [], []
    product.tts.process_started.connect(lambda:runs.append(product.tts._process.resources))
    product.tts.generation_succeeded.connect(lambda r:(results.append(r),outputs.append(r.output_path)))
    try:
        window.show();startup=window.persistent_startup
        wait_until(qapp,lambda:startup.settings is not None and startup._start_result is not None,timeout=15)
        if startup.page == 'title':startup.title_screen.enter.click()
        startup.select_character(startup.profiles['smoke-test'],text_only=False)
        try:wait_until(qapp,lambda:startup.page=='create_main',timeout=45)
        except AssertionError:
            owner=product.tts._process.resources
            assert False,dict(page=startup.page,launch_revoked=launch._state['revoked'],
                source_revoked=launch._state.get('approval')._state['source']._state['revoked'] if registered else None,
                primary_failure=owner.observe()[0].primary_failure,metrics=owner.startup_metrics())
        startup.create_main()
        wait_until(qapp,lambda:startup.sending_ready,timeout=35)
        window.message_input.setText('合成入力')
        QTest.mouseClick(window.send_button,Qt.MouseButton.LeftButton)
        wait_until(qapp,lambda:len(results)==1 and product.tts.owned_wavs.get(results[0].request_id).delete_confirmed,timeout=25)
        assert launch._state['wav_inspection']['frames'] == 32
        location=product.store.storage_location
    finally:
        window.close();wait_until(qapp,lambda:product.qt_disposed,timeout=25)
    facts=observe_completion(window,runs,outputs,len(results))
    assert all(facts[k] for k in ('storage_settled','wav_settled','physical_return','qt_disposed'))
    assert not facts['native_failures']
    from pathlib import Path
    with sqlite3.connect(Path(location).as_uri()+'?mode=ro',uri=True) as db:
        assert db.execute('SELECT status,assistant_text FROM turns').fetchall()==[('SUCCEEDED',TEXT)]
