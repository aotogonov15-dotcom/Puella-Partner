"""Integration/fault observations through existing product and native owners."""
import json
import sqlite3

import pytest

from app.services.personal_local_trial import PersonalLocalRealTrialLaunch, TEXT
from app.services.tts_native_resources import _NativeResources
from app.services.tts_native_transport import NativeTtsProcess
from app.models.character_session import CharacterSessionState
from test_tts_service import service_factory, wait_until
from test_personal_local_tts import activate, generate
from test_personal_local_first_trial import config_for, launch_for, ready


@pytest.mark.parametrize('point', ['resume', 'partial', 'queue', 'wire', 'close'])
def test_trial_faults_keep_same_native_owner(qapp, service_factory, tmp_path, monkeypatch, point):
    launch = launch_for(tmp_path)
    service = service_factory(**launch.tts_options())
    if point == 'resume':
        original = _NativeResources.resume
        def resume(run, authorize):launch.revoke();return original(run, authorize)
        monkeypatch.setattr(_NativeResources, 'resume', resume)
    if point == 'partial':
        def partial(run):raise RuntimeError('synthetic partial configuration')
        monkeypatch.setattr(_NativeResources, '_configure_job', partial)
    if point in {'resume', 'partial'}:
        data = activate(service, tmp_path)
        wait_until(qapp, lambda: data[-1].state == CharacterSessionState.FAILED, timeout=20)
    else:
        data = ready(qapp, service, tmp_path)
        if point == 'queue':monkeypatch.setattr(service, '_dispatch_next', lambda: None)
        if point == 'wire':
            original = NativeTtsProcess.write
            def write(process, raw):
                if json.loads(raw)['type'] == 'generate':launch.revoke()
                return original(process, raw)
            monkeypatch.setattr(NativeTtsProcess, 'write', write)
        service.generation_succeeded.connect(lambda result: service.discard_generated_output(
            result.request_id, reservation_key=result.reservation_key))
        generate(service, data[-1], data[3], TEXT, 'fault-accepted')
        if point == 'queue':launch.revoke()
    resources = service._current_worker.process.resources
    data[0].close_current('character_switch')
    service.shutdown()
    wait_until(qapp, service.is_quiescent, timeout=25)
    assert resources.observe()[0].complete
    assert service._worker_generation == 1


def test_one_turn_gui_save_wav_and_appclose(qapp, tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from app.smoke.paths import SmokePaths
    from app.smoke.personal_local_tts import compose_offline_first_trial, observe_completion
    paths = SmokePaths(tmp_path/'application').prepare()
    reference = paths.assets/'synthetic.wav'
    config = config_for(paths.root, reference=reference, reference_bytes=reference.read_bytes())
    launch = PersonalLocalRealTrialLaunch.issue_synthetic(config)
    window, close, sessions, orchestrator = compose_offline_first_trial(qapp, paths, launch)
    product = window.product_composition
    runs, outputs, results, played = [], [], [], []
    product.tts.process_started.connect(lambda: runs.append(product.tts._process.resources))
    product.tts.generation_succeeded.connect(lambda r: (results.append(r), outputs.append(r.output_path)))
    product.player.playback_terminal.connect(played.append)
    try:
        window.show()
        startup = window.persistent_startup
        wait_until(qapp, lambda: startup.settings is not None and startup._start_result is not None, timeout=15)
        if startup.page == 'title':startup.title_screen.enter.click()
        startup.select_character(startup.profiles['smoke-test'], text_only=False)
        wait_until(qapp, lambda: startup.page == 'create_main', timeout=15)
        startup.create_main()
        wait_until(qapp, lambda: startup.sending_ready, timeout=20)
        window.message_input.setText('合成入力')
        QTest.mouseClick(window.send_button, Qt.MouseButton.LeftButton)
        wait_until(qapp, lambda: len(results) == 1 and len(played) == 1, timeout=25)
        location = product.store.storage_location
    finally:
        window.close()
        wait_until(qapp, lambda: product.qt_disposed, timeout=25)
    facts = observe_completion(window, runs, outputs, len(results))
    assert facts['generated'] == 1
    assert all(facts[k] for k in ('storage_settled','wav_settled','physical_return','qt_disposed'))
    assert not facts['native_failures']
    from pathlib import Path
    with sqlite3.connect(Path(location).as_uri()+'?mode=ro', uri=True) as db:
        assert db.execute('SELECT status,assistant_text FROM turns').fetchall() == [('SUCCEEDED', TEXT)]
