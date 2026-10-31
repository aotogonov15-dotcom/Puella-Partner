"""Guarded stdlib Worker + real Qt/owners; real TTS always NO-GO."""
from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.personal_local_tts import PersonalLocalTtsConfig, PersonalLocalTtsLaunch, bind_local_dependencies
from app.services.tts_service import TtsService, ActivationOwnedTtsRequestContext
from app.services.tts_native_resources import _NativeResources
from app.models.character_session import CharacterSessionState
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from test_tts_service import service_factory, reference_audio, wait_until, make_real_character_manager


def local_launch(root, **options):
    return PersonalLocalTtsLaunch.issue_offline(PersonalLocalTtsConfig.offline(root), **options)


def activate(service, root, character='a', manager=None, profiles=None):
    if manager is None:manager, profiles = make_real_character_manager(service, root)
    coordinator = CharacterActivationCoordinator()
    plan = manager.resolve_activation(profiles[character])
    activation = coordinator.accept(plan).attempt
    session = manager.reserve_session(plan)
    assert manager.bind_work_admission(session, activation)
    manager.begin_session(session)
    return manager, profiles, coordinator, activation, session


def ready(qapp, service, root):
    data = activate(service, root)
    wait_until(qapp, lambda: data[-1].state != CharacterSessionState.INITIALIZING, timeout=15)
    assert data[-1].state == CharacterSessionState.ACTIVE, data[-1].failure
    assert data[2].commit(data[3]).outcome.value == 'committed'
    return data


def generate(service, session, activation, text, request_id):
    context = ActivationOwnedTtsRequestContext.capture_speech(activation, operation_id=request_id,
        character_session_id=session.character_session_id)
    return service.generate(text, session.spec.neutral.reference_audio, session.spec.neutral.effective_settings(),
        request_id=request_id, character_session_id=session.character_session_id,
        worker_generation=session.worker_generation, runtime_generation=session.runtime_generation,
        activation_context=context)


@pytest.mark.parametrize('change', ['mode', 'runtime', 'command', 'root', 'lifetime', 'bool'])
def test_configuration_is_not_an_execution_grant(tmp_path, change):
    config = PersonalLocalTtsConfig.offline(tmp_path)
    raw = json.loads(config.to_bytes())
    if change == 'mode':raw['mode'] = 'real'
    elif change == 'runtime':raw['runtime_id'] = '0'*64
    elif change == 'command':raw['argv'] = ['-m', 'irodori_tts.local_worker']
    elif change == 'root':raw['root'] = 'relative'
    elif change == 'bool':raw['worker_lifetime'] = True
    else:raw['worker_lifetime'] = 0
    with pytest.raises((ValueError, TypeError)):
        PersonalLocalTtsConfig.from_bytes(json.dumps(raw).encode())
    with pytest.raises(ValueError):PersonalLocalTtsLaunch(config)


def test_authorization_runtime_and_ready_clocks_are_independent(tmp_path, monkeypatch):
    now = [100.]
    launch = local_launch(tmp_path, clock=lambda: now[0], valid_for=20)
    assert launch.config.worker_lifetime == 14400
    assert launch.config.session_ready == 1200
    assert launch.admitted()
    now[0] = 120
    assert not launch.admitted()
    now[0] = 100
    launch.revoke()
    assert not launch.admitted()
    # Real owner start, synthetic non-starting thread: compare actual deadlines.
    current = local_launch(tmp_path)
    owner = _NativeResources(local_launch=current)
    monkeypatch.setattr(owner._thread, 'start', lambda: None)
    owner.start(('synthetic',), tmp_path, {}, lambda *_: True, timeout=14400)
    assert owner._deadline-owner._preparation_started_at == 14400
    owner._thread_start_invoked = False  # This test replaced start with a no-op; no OS delivery.
    owner.discard_unsubmitted()
    old = _NativeResources()
    monkeypatch.setattr(old._thread, 'start', lambda: None)
    old.start(('synthetic',), tmp_path, {}, lambda *_: True, timeout=14400)
    assert old._deadline-old._preparation_started_at == 3600
    old._thread_start_invoked = False
    old.discard_unsubmitted()


@pytest.mark.parametrize('kind', ['missing', 'config', 'expired', 'mixed', 'command', 'output', 'timeout'])
def test_denial_precedes_process_and_output(qapp, tmp_path, kind):
    launch = local_launch(tmp_path)
    options = launch.tts_options()
    if kind == 'missing':options['local_worker_launch'] = None
    elif kind == 'config':options['local_worker_launch'] = launch.config
    elif kind == 'expired':launch.revoke()
    elif kind == 'mixed':options['real_worker_launch'] = object()
    elif kind == 'command':options['worker_arguments'] += ['--extra']
    elif kind == 'timeout':options['generation_timeout_ms'] = 900000
    else:options['output_dir'] = tmp_path/'elsewhere'
    service = TtsService(**options)
    try:
        service.generate('refused', tmp_path/'missing.wav')
        assert service._worker_generation == 0 and service._process.resources is None
        assert not Path(options['output_dir']).exists()
    finally:
        service.shutdown();wait_until(qapp, service.is_quiescent)
        service.deleteLater()


def test_multiple_generation_and_new_session_reject_stale_worker(qapp, service_factory, tmp_path):
    launch = local_launch(tmp_path)
    service = service_factory(**launch.tts_options())
    manager, profiles, coordinator, activation, session = ready(qapp, service, tmp_path)
    results = []; service.generation_succeeded.connect(results.append)
    for n in range(4):
        generate(service, session, activation, f'chunk {n}', f'local-{n}')
    wait_until(qapp, lambda: len(results) == 4, timeout=15)
    assert [r.request_id for r in results] == [f'local-{n}' for n in range(4)]
    for result in results:
        assert service.discard_generated_output(result.request_id, reservation_key=result.reservation_key)
    old = service._current_worker; run = old.process.resources
    manager.close_current('character_switch')
    wait_until(qapp, lambda: session.state == CharacterSessionState.CLOSED, timeout=15)
    assert run.observe()[0].complete
    manager, profiles, other, activation2, session2 = activate(service, tmp_path, 'b', manager, profiles)
    wait_until(qapp, lambda: session2.state != CharacterSessionState.INITIALIZING, timeout=15)
    assert session2.state == CharacterSessionState.ACTIVE, session2.failure
    assert other.commit(activation2).outcome.value == 'committed'
    assert session2.worker_generation == 2
    # Late callbacks from old Qt object cannot retire/mutate the new generation.
    service._on_process_finished(old, 0, 0)
    assert service._current_worker.generation == 2 and session2.can_accept_speech
    generate(service, session2, activation2, 'next session', 'new-session')
    wait_until(qapp, lambda: len(results) == 5, timeout=15)
    assert service.discard_generated_output(results[-1].request_id, reservation_key=results[-1].reservation_key)


@pytest.mark.parametrize('point', ['queue', 'resume', 'wire', 'idle', 'partial', 'timeout'])
def test_revocation_and_faults_preserve_native_ownership(qapp, service_factory, tmp_path, monkeypatch, point):
    launch = local_launch(tmp_path)
    service = service_factory(**launch.tts_options())
    if point == 'resume':
        original = _NativeResources.resume
        def resume(run, authorize):
            launch.revoke();return original(run, authorize)
        monkeypatch.setattr(_NativeResources, 'resume', resume)
    if point == 'partial':
        def fail(run):raise RuntimeError('synthetic partial start')
        monkeypatch.setattr(_NativeResources, '_configure_job', fail)
    data = activate(service, tmp_path)
    session = data[-1]
    failures = [];service.generation_failed.connect(failures.append)
    service.generation_cancelled.connect(failures.append)
    if point in {'resume', 'partial'}:
        wait_until(qapp, lambda: session.state == CharacterSessionState.FAILED, timeout=15)
    else:
        wait_until(qapp, lambda: session.state != CharacterSessionState.INITIALIZING, timeout=15)
        assert session.state == CharacterSessionState.ACTIVE, session.failure
        assert data[2].commit(data[3]).outcome.value == 'committed'
        if point == 'idle':launch.revoke()
        else:
            if point == 'queue':
                dispatch = service._dispatch_next
                monkeypatch.setattr(service, '_dispatch_next', lambda: None)
            if point == 'wire':
                original = service._try_commit_request_start
                def commit(request, boundary):
                    if boundary == 'wire-send':launch.revoke()
                    return original(request, boundary)
                monkeypatch.setattr(service, '_try_commit_request_start', commit)
            diagnostics = [];service.stderr_received.connect(diagnostics.append)
            generate(service, session, data[3], '__timeout__' if point == 'timeout' else 'refused', 'fault')
            if point == 'queue':
                launch.revoke();monkeypatch.setattr(service, '_dispatch_next', dispatch);dispatch()
            if point == 'timeout':
                wait_until(qapp, lambda: any('REQUEST:' in value for value in diagnostics), timeout=15)
                service._on_generation_timeout(service._current_worker)  # Synthetic operation clock fires.
            if point in {'wire', 'timeout'}:
                wait_until(qapp, lambda: bool(failures), timeout=15)
                if point == 'wire':assert not launch.admitted()
    service.shutdown();wait_until(qapp, service.is_quiescent, timeout=15)
    run = service._process.resources
    if run is not None:
        assert run.observe()[0].complete and not run._thread.is_alive()
        assert all(not pipe.pending for pipe in run.pipes.values())
    if point == 'resume':assert not run._resumed


def test_unknown_return_blocks_restart_and_app_shutdown(qapp, service_factory, tmp_path, monkeypatch):
    from app.smoke.paths import IsolationError
    service = service_factory(**local_launch(tmp_path).tts_options())
    manager, profiles, coordinator, activation, session = ready(qapp, service, tmp_path)
    held = [True]
    original = _NativeResources.poll_return
    def poll(run):
        if held[0]:raise IsolationError('synthetic return unknown')
        return original(run)
    monkeypatch.setattr(_NativeResources, 'poll_return', poll)
    try:
        manager.close_current('character_switch')
        wait_until(qapp, lambda: service._process.resources._owner_cleaned, timeout=15)
        assert not service._process._finished_emitted
        assert session.state != CharacterSessionState.CLOSED
        service.shutdown()
        assert not service.is_quiescent() and service._worker_generation == 1
    finally:
        held[0] = False
        service.shutdown();wait_until(qapp, service.is_quiescent, timeout=15)
    assert service._process.resources.observe()[0].complete


def test_native_buffer_and_started_delivery_cannot_outlive_authorization(qapp, service_factory, tmp_path, monkeypatch):
    from app.smoke.tts_native_pipe import Pipe
    launch = local_launch(tmp_path)
    service = service_factory(**launch.tts_options())
    manager, profiles, coordinator, activation, session = ready(qapp, service, tmp_path)
    run = service._process.resources
    original = Pipe.issue
    invalid = []; revoked = []
    def issue(pipe, *args):
        if pipe is run.pipes['stdin'] and args and b'buffer-race' in args[0] and not launch.admitted():
            invalid.append(True)
        return original(pipe, *args)
    def pump():
        if b'buffer-race' in run._input and not revoked:
            launch.revoke();revoked.append(True)
    monkeypatch.setattr(Pipe, 'issue', issue)
    monkeypatch.setattr(run, '_after_pump', pump)
    generate(service, session, activation, 'synthetic buffer race', 'buffer-race')
    wait_until(qapp, lambda: run.observe()[0].complete, timeout=15)
    assert revoked and not invalid
    assert not run.accept_started_delivery()


def test_revoked_started_receipt_is_denied_before_stop(tmp_path):
    launch = local_launch(tmp_path)
    run = _NativeResources(local_launch=launch, prepared_startup=True)
    run._resumed = True
    run._verification_deadline = float('inf')
    assert run.start_delivery_current()
    launch.revoke()
    assert not run._stop.is_set() and not run.accept_started_delivery()


def test_configuration_validation_cannot_extend_authorization(tmp_path, monkeypatch):
    now = [100.]
    launch = local_launch(tmp_path, clock=lambda: now[0], valid_for=20)
    read = PersonalLocalTtsConfig.from_bytes
    def decode(cls, raw):
        config = read(raw)
        now[0] = 120.
        return config
    monkeypatch.setattr(PersonalLocalTtsConfig, 'from_bytes', classmethod(decode))
    assert not launch.admitted()


def test_pending_stop_missing_asset_and_fresh_session_after_crash(qapp, service_factory, tmp_path):
    service = service_factory(**local_launch(tmp_path).tts_options())
    manager, profiles, coordinator, activation, session = ready(qapp, service, tmp_path)
    results = []; failures = []; cancelled = []; diagnostics = []
    service.generation_succeeded.connect(results.append)
    service.generation_failed.connect(failures.append)
    service.generation_cancelled.connect(cancelled.append)
    service.stderr_received.connect(diagnostics.append)
    generate(service, session, activation, '__slow__', 'active-slow')
    generate(service, session, activation, 'cancelled pending chunk', 'pending-stop')
    assert service.cancel_pending(('pending-stop',)).removed_pending_ids == ('pending-stop',)
    wait_until(qapp, lambda: len(results) == 1, timeout=15)
    assert results[0].request_id == 'active-slow' and len(cancelled) == 1
    assert service.discard_generated_output(results[0].request_id, reservation_key=results[0].reservation_key)
    # A trusted Fake runtime cannot authorize an absent reference or no_ref.
    reference = session.spec.neutral.reference_audio
    reference.unlink()
    generate(service, session, activation, 'missing asset', 'missing-asset')
    assert failures and len(results) == 1
    reference.write_bytes(b'synthetic replacement')
    generate(service, session, activation, '__crash__', 'crash')
    wait_until(qapp, lambda: service._process._finished_emitted, timeout=15)
    assert service._process.resources.observe()[0].complete
    assert service._worker_generation == 1  # No automatic retry/restart.
    manager, profiles, other, activation2, session2 = activate(service, tmp_path, 'b', manager, profiles)
    wait_until(qapp, lambda: session2.state != CharacterSessionState.INITIALIZING, timeout=15)
    assert session2.state == CharacterSessionState.ACTIVE, session2.failure
    assert other.commit(activation2).outcome.value == 'committed'
    generate(service, session2, activation2, 'after explicit new session', 'after-crash')
    wait_until(qapp, lambda: len(results) == 2, timeout=15)
    assert service._worker_generation == 2 and results[-1].runtime_generation == session2.runtime_generation
    assert service.discard_generated_output(results[-1].request_id, reservation_key=results[-1].reservation_key)


def test_local_watermark_and_tokenizer_keep_existing_mandatory_checks(tmp_path):
    from test_tts_real_entry import test_dependency_binding_keeps_wrapper_and_fails_missing_watermark
    test_dependency_binding_keeps_wrapper_and_fails_missing_watermark(tmp_path)
    class Tokenizer:pass
    class Mark:
        ready = False
        _load_backend = staticmethod(lambda **_: object())
        def encode_batch(self, audios, **_):return []
    bind_local_dependencies(SimpleNamespace(PretrainedTextTokenizer=Tokenizer),
        SimpleNamespace(SilentCipherWatermarker=Mark), tmp_path, importer=lambda _: None)
    audio = SimpleNamespace(numel=lambda: 1)
    with pytest.raises(RuntimeError):Mark().encode_batch([audio], sample_rate=24000)
    Mark.ready = True
    with pytest.raises(RuntimeError):Mark().encode_batch([audio], sample_rate=24000)


def test_persistent_application_two_chunks_two_turns_and_close(qapp, tmp_path):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from app.smoke.paths import SmokePaths
    from app.smoke.personal_local_tts import compose_offline_local, observe_completion
    import sqlite3
    paths = SmokePaths(tmp_path/'application').prepare()
    launch = local_launch(paths.root)
    window, close, sessions, orchestrator = compose_offline_local(qapp, paths, launch)
    runs = []; outputs = []; results = []; failures = []; played = []
    product = window.product_composition
    tts = product.tts
    tts.process_started.connect(lambda: runs.append(tts._process.resources))
    tts.generation_succeeded.connect(lambda result: (results.append(result), outputs.append(result.output_path)))
    tts.generation_failed.connect(failures.append)
    product.player.playback_terminal.connect(played.append)
    try:
        window.show()
        startup = window.persistent_startup
        wait_until(qapp, lambda: startup.settings is not None and startup._start_result is not None, timeout=15)
        if startup.page == 'title':startup.title_screen.enter.click()
        startup.select_character(startup.profiles['smoke-test'], text_only=False)
        wait_until(qapp, lambda: startup.page == 'create_main', timeout=15)
        startup.create_main()
        wait_until(qapp, lambda: startup.sending_ready, timeout=15)
        for turn in range(2):
            wait_until(qapp, lambda: window.send_button.isEnabled(), timeout=15)
            before = len(results)
            window.message_input.setText(f'合成入力{turn}')
            QTest.mouseClick(window.send_button, Qt.MouseButton.LeftButton)
            wait_until(qapp, lambda: len(results) >= before+2 and len(played) >= len(results), timeout=25)
            assert not failures
            assert len(results) >= before+2
        location = product.store.storage_location
    finally:
        window.close()
        wait_until(qapp, lambda: product.qt_disposed, timeout=25)
    facts = observe_completion(window, runs, outputs, len(results))
    assert facts['generated'] >= 4 and all(facts[k] for k in (
        'storage_settled', 'wav_settled', 'physical_return', 'qt_disposed')) and not facts['native_failures'], facts
    with sqlite3.connect(Path(location).as_uri()+'?mode=ro', uri=True) as database:
        rows = database.execute('SELECT status,assistant_text FROM turns ORDER BY turn_seq').fetchall()
    from app.services.offline_responses import FakeStream
    assert rows == [('SUCCEEDED', FakeStream.TEXT)]*2
