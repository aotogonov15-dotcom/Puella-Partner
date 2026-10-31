"""Approval A only: fixed guarded Fake, synthetic assets, existing owners."""
from dataclasses import replace
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.personal_local_trial import PersonalLocalRealTrialConfig, PersonalLocalRealTrialLaunch, TrialAsset, TEXT, canonical
from app.services.personal_local_tts import _runtime_id
from app.models.character_session import CharacterSessionState
from app.services.tts_native_transport import NativeTtsProcess
from test_tts_service import service_factory, wait_until, make_real_character_manager
from test_personal_local_tts import activate, generate


def config_for(root, *, reference=None, reference_bytes=b'a', settings=None, **options):
    root.mkdir(exist_ok=True, parents=True)
    assets = []
    for role in ('base', 'codec', 'tokenizer', 'sony', 'notice'):
        path = root/'trial-assets'/f'{role}.txt'
        path.parent.mkdir(exist_ok=True)
        data = ('synthetic-'+role).encode()
        path.write_bytes(data)
        assets.append(TrialAsset(role, str(path), len(data), hashlib.sha256(data).hexdigest()))
    reference = reference or root/'manager-private/a/reference.wav'
    assets.append(TrialAsset('reference', str(reference), len(reference_bytes), hashlib.sha256(reference_bytes).hexdigest()))
    rights = tuple((role, assets[4].sha256) for role in ('base', 'codec', 'tokenizer', 'sony', 'reference'))
    return PersonalLocalRealTrialConfig(str(root), 'synthetic-first', _runtime_id(), tuple(assets), rights,
        settings_json=canonical({} if settings is None else settings).decode(), mode='synthetic', **options).validate()


def launch_for(root, **options):
    return PersonalLocalRealTrialLaunch.issue_synthetic(config_for(root, **options))


def ready(qapp, service, root):
    data = activate(service, root)
    wait_until(qapp, lambda: data[-1].state != CharacterSessionState.INITIALIZING, timeout=20)
    assert data[-1].state == CharacterSessionState.ACTIVE, (data[-1].failure, service._stderr_tail)
    assert data[2].commit(data[3]).outcome.value == 'committed'
    return data


def record_wire(monkeypatch):
    frames = []
    original = NativeTtsProcess.write
    def write(process, raw):
        frames.append(json.loads(raw))
        return original(process, raw)
    monkeypatch.setattr(NativeTtsProcess, 'write', write)
    return frames


def test_no_real_issuer_or_json_upgrade(tmp_path):
    class Poison:
        def __getattribute__(self, name):raise AssertionError('must not inspect real target')
    with pytest.raises(ValueError):PersonalLocalRealTrialLaunch.issue_real(Poison())
    with pytest.raises(ValueError):PersonalLocalRealTrialLaunch(Poison())
    config = config_for(tmp_path)
    with pytest.raises(ValueError):PersonalLocalRealTrialLaunch.issue_synthetic(replace(config, mode='real-disabled'))
    assert not (tmp_path/'.personal-local-first-trial.json').exists()
    assert PersonalLocalRealTrialConfig.from_bytes(config.to_bytes()) == config
    value = json.loads(config.to_bytes());value['approved'] = True
    with pytest.raises((TypeError, ValueError)):PersonalLocalRealTrialConfig.from_bytes(canonical(value))


def test_exclusive_issuance_and_no_copy_capability(tmp_path):
    config = config_for(tmp_path)
    launch = PersonalLocalRealTrialLaunch.issue_synthetic(config)
    assert launch.admitted() and not copy.copy(launch).admitted()
    assert launch.admitted()  # A refused copy cannot revoke the original.
    launch.revoke()
    with pytest.raises(FileExistsError):PersonalLocalRealTrialLaunch.issue_synthetic(config)


@pytest.mark.parametrize('change', ['rights', 'asset', 'target', 'settings'])
def test_configuration_fail_closed(tmp_path, change):
    config = config_for(tmp_path)
    if change == 'rights':config = replace(config, rights=(('reference', '0'*64),))
    if change == 'asset':config = replace(config, assets=tuple(replace(a, path=str(tmp_path.parent/'escape')) if a.role=='base' else a for a in config.assets))
    if change == 'target':config = replace(config, runtime_id='0'*64)
    if change == 'settings':config = replace(config, settings_json='{"num_candidates":2}')
    with pytest.raises(ValueError):PersonalLocalRealTrialLaunch.issue_synthetic(config)


def test_strict_handle_only_once_and_session_budget(qapp, service_factory, tmp_path, monkeypatch):
    launch = launch_for(tmp_path)
    service = service_factory(**launch.tts_options())
    frames = record_wire(monkeypatch)
    data = ready(qapp, service, tmp_path)
    results, failures = [], []
    service.generation_succeeded.connect(results.append)
    service.generation_failed.connect(failures.append)
    generate(service, data[-1], data[3], TEXT, 'trial-one')
    wait_until(qapp, lambda: results or failures, timeout=15)
    assert len(results) == 1 and not failures, (failures, service._stderr_tail)
    generation = [f for f in frames if f['type']=='generate']
    assert len(generation) == 1 and 'prepared_voice_id' in generation[0]
    assert not {'reference', 'reference_audio', 'reference_revision'} & generation[0].keys()
    for kind in ('preload', 'claim_character', 'prepare_voice', 'generate'):
        assert len([f for f in frames if f['type']==kind]) == 1
    generate(service, data[-1], data[3], TEXT, 'trial-one')  # Public ID cannot refund an internal request.
    assert len(failures) == 1 and len([f for f in frames if f['type']=='generate']) == 1
    assert service.discard_generated_output(results[0].request_id, reservation_key=results[0].reservation_key)
    resources = service._current_worker.process.resources
    data[0].close_current('character_switch')
    wait_until(qapp, lambda: data[-1].state == CharacterSessionState.CLOSED, timeout=15)
    assert resources.observe()[0].complete
    with pytest.raises(Exception, match='first trial Session'):
        data[0].reserve_session(data[0].resolve_activation(data[1]['b']))
    assert service._worker_generation == 1


@pytest.mark.parametrize('fault', ['stale', 'revision', 'runtime', 'timeout'])
def test_fault_never_reprepares_or_restarts(qapp, service_factory, tmp_path, monkeypatch, fault):
    launch = launch_for(tmp_path, fault=fault, operation_timeout_ms=10000)
    service = service_factory(**launch.tts_options())
    frames = record_wire(monkeypatch)
    data = ready(qapp, service, tmp_path)
    failures, results = [], []
    service.generation_failed.connect(failures.append)
    service.generation_cancelled.connect(failures.append)
    service.generation_succeeded.connect(results.append)
    generate(service, data[-1], data[3], TEXT, 'fault-one')
    wait_until(qapp, lambda: bool(failures or results), timeout=15)
    assert not results, (fault, results)
    generate(service, data[-1], data[3], TEXT, 'no-retry')
    assert len([f for f in frames if f['type']=='prepare_voice']) == 1
    assert len([f for f in frames if f['type']=='generate']) == 1
    assert service._worker_generation == 1


@pytest.mark.parametrize('change', ['missing', 'modified', 'watermark'])
def test_asset_failures_precede_process(qapp, service_factory, tmp_path, change):
    launch = launch_for(tmp_path, fault='watermark' if change=='watermark' else 'none')
    if change == 'missing':Path(launch.config.assets[0].path).unlink()
    if change == 'modified':Path(launch.config.assets[0].path).write_bytes(b'changed')
    service = service_factory(**launch.tts_options())
    data = activate(service, tmp_path)
    wait_until(qapp, lambda: data[-1].state == CharacterSessionState.FAILED, timeout=20)
    resources = service._current_worker.process.resources
    if change != 'watermark':assert not resources.observe()[0].process_created


def test_trial_clock_expiry_is_irreversible(tmp_path):
    now = [1.0]
    launch = PersonalLocalRealTrialLaunch.issue_synthetic(config_for(tmp_path), valid_for=2, clock=lambda:now[0])
    assert launch.admitted()
    now[0] = 3.0
    assert not launch.admitted()
    now[0] = 1.0
    assert not launch.admitted()


@pytest.mark.parametrize('failure', ['clock', 'target', 'target_unknown'])
def test_authority_unknown_or_target_failure_never_recovers(tmp_path, monkeypatch, failure):
    from app.services import personal_local_tts
    failed = [False]
    def clock():
        if failed[0] and failure == 'clock':raise OSError('synthetic clock UNKNOWN')
        return 1.0
    original = personal_local_tts._runtime_id
    def target():
        if failed[0]:
            if failure == 'target_unknown':raise OSError('synthetic target UNKNOWN')
            if failure == 'target':return '0'*64
        return original()
    launch = PersonalLocalRealTrialLaunch.issue_synthetic(config_for(tmp_path), clock=clock)
    monkeypatch.setattr(personal_local_tts, '_runtime_id', target)
    assert launch.admitted()
    failed[0] = True
    assert not launch.admitted()
    failed[0] = False
    assert not launch.admitted()
    assert not launch.begin_worker(object())


@pytest.mark.parametrize('unknown', [False, True])
def test_released_creator_lease_invalidates_native_witness_and_pending_effects(tmp_path, unknown):
    from contextlib import ExitStack
    import time
    from app.services.tts_native_resources import _NativeResources
    launch = launch_for(tmp_path)
    launch.config.reference.parent.mkdir(parents=True)
    launch.config.reference.write_bytes(b'a')
    scope = launch.verification_scope(lambda:False)
    recheck = scope.__enter__()
    run = _NativeResources(local_launch=launch)
    # Process-free model of _run publication, using the real retention primitive.
    run._started = run._assets_verified = run._resumed = True
    run._verification_stack = ExitStack()
    run._verified_target = (run.generation, id(launch), launch.plan_bytes)
    run._deadline = run._verification_deadline = time.monotonic()+60
    run._input = b''
    assert run.verification_current(launch) and run.start_delivery_current()
    if unknown:
        original = scope.manager
        class ReleaseUnknown:
            def __exit__(self, *error):
                original.__exit__(*error)
                raise OSError('synthetic release receipt UNKNOWN')
        scope.manager = ReleaseUnknown()
        with pytest.raises(OSError):scope.__exit__(None,None,None)
        assert launch._state['lease_scope'] is scope
    else:
        scope.__exit__(None,None,None)
    assert not launch.lease_current() and not run.verification_current(launch)
    assert not run.start_delivery_current() and run._verification_cancelled()
    assert run.write(b'not accepted') == -1
    with launch.effect_scope() as allowed:assert not allowed
    with pytest.raises(ValueError):recheck()
    with pytest.raises(ValueError):launch.verification_scope(lambda:False).__enter__()
    Path(launch.config.assets[0].path).write_bytes(b'released fixture')
    run._created, run._input = True, b'queued before release'
    def forbidden(*args):raise AssertionError('released lease allowed physical write')
    run._pipe_io('stdin', SimpleNamespace(poll=lambda:None, parent=True, pending=False,
        eof=False, kind=None, issue=forbidden))
    assert run._stop.is_set()  # Same owner is asked to clean up; no replacement.


def test_durable_issuance_unknown_is_not_refunded(tmp_path, monkeypatch):
    import os
    config = config_for(tmp_path)
    original = os.fsync
    def unknown(fd):raise OSError('synthetic fsync UNKNOWN')
    monkeypatch.setattr(os, 'fsync', unknown)
    with pytest.raises(OSError):PersonalLocalRealTrialLaunch.issue_synthetic(config)
    monkeypatch.setattr(os, 'fsync', original)
    with pytest.raises(FileExistsError):PersonalLocalRealTrialLaunch.issue_synthetic(config)


def test_real_target_is_fixed_data_not_executable_authority(tmp_path):
    from app.services.personal_local_trial import TrialRuntimeTarget
    config = config_for(tmp_path)
    target = TrialRuntimeTarget(str(tmp_path/'python.exe'), str(tmp_path/'upstream'),
                               str(tmp_path/'packages'), str(tmp_path/'windows'))
    recipe = target.recipe(tmp_path)
    config = replace(config, mode='real-disabled', runtime=target,
                     runtime_id=hashlib.sha256(canonical(recipe)).hexdigest()).validate()
    assert recipe[1][3].endswith('worker_bootstrap.py')
    assert recipe[1][4] == '--personal-local-first-trial'
    assert PersonalLocalRealTrialConfig.from_bytes(config.to_bytes()) == config
    with pytest.raises(ValueError):PersonalLocalRealTrialLaunch.issue_synthetic(config)
    with pytest.raises(ValueError):PersonalLocalRealTrialLaunch.issue_real(config)


def test_creator_lease_recheck_and_release_are_thread_owned(tmp_path):
    import threading
    launch = launch_for(tmp_path)
    launch.config.reference.parent.mkdir(parents=True)
    launch.config.reference.write_bytes(b'a')
    scope = launch.verification_scope(lambda:False)
    recheck = scope.__enter__()
    refused = []
    def other():
        for operation in (recheck, lambda:scope.__exit__(None,None,None)):
            try:operation()
            except ValueError:refused.append(True)
    worker = threading.Thread(target=other);worker.start();worker.join(5)
    assert not worker.is_alive() and refused == [True, True]
    recheck()
    with pytest.raises(OSError):launch.config.reference.write_bytes(b'replacement')
    scope.__exit__(None,None,None)


def test_thin_assembly_and_watermark_fail_closed(tmp_path):
    from contextlib import contextmanager
    from app.smoke.personal_local_trial_entry import configure_and_run_synthetic
    events = []
    class Tokenizer:pass
    class Watermarker:
        ready = True
        @staticmethod
        def _load_backend(**kwargs):return None
        def encode_batch(self, audios, *, sample_rate):return []
    @contextmanager
    def scope(config):
        events.append('lease');yield;events.append('release')
    worker = SimpleNamespace(_configure_standard_streams=lambda *s:events.append('streams'),
        run_worker=lambda *s, engine_factory:events.append('run_worker'))
    bindings = SimpleNamespace(establish_isolation=lambda config:events.append('guard') or True,
        dependency_scope=scope, tokenizer=SimpleNamespace(PretrainedTextTokenizer=Tokenizer),
        watermark=SimpleNamespace(SilentCipherWatermarker=Watermarker),tokenizer_snapshot=tmp_path,
        importer=lambda name:None, observe=lambda event:events.append(event),worker=worker,engine=object,
        streams=(object(),object(),object()))
    configure_and_run_synthetic(config_for(tmp_path), bindings)
    assert events == ['guard','lease','streams','run_worker','release']
    with pytest.raises(RuntimeError):Watermarker._load_backend()
    class Audio:
        def numel(self):return 1
    with pytest.raises(RuntimeError):Watermarker().encode_batch([Audio()],sample_rate=24000)
    bad = Watermarker();bad.ready = False
    with pytest.raises(RuntimeError):bad.encode_batch([Audio()],sample_rate=24000)


def test_personal_guard_captured_hooks_refuse_external_effects(tmp_path, monkeypatch):
    import sys
    import os
    import time
    from app.smoke.personal_local_trial_entry import PersonalLocalTrialPolicy
    from app.smoke.stage_b_child import install_guard
    from app.smoke.stage_b_diagnostics import GuardRefusal
    from app.smoke import stage_b_imports
    config = config_for(tmp_path)
    policy = PersonalLocalTrialPolicy(config, time.monotonic()+60)
    original_modules = policy.allows_module
    hooks = []
    monkeypatch.setattr(sys, 'meta_path', list(sys.meta_path))
    monkeypatch.setattr(sys, 'addaudithook', hooks.append)
    monkeypatch.setattr(stage_b_imports, 'mask_openai_availability', lambda:None)
    # Captured hooks, not installed on pytest. Its loaded third-party modules
    # are outside the synthetic child's inventory; no SDK constructors run.
    for name in list(sys.modules):
        if name == 'openai' or name.startswith('openai.'):monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(policy, 'allows_module', lambda name:True)
    install_guard(tmp_path, [tmp_path], real=True, local_trial_policy=policy)
    monkeypatch.setattr(policy, 'allows_module', original_modules)
    audit = hooks[0]
    try:
        for name in ('openai', 'torch', 'irodori_tts', 'requests'):
            with pytest.raises(GuardRefusal):sys.meta_path[0].find_spec(name)
        for event, args in (('socket.connect', ()), ('subprocess.Popen', ()),
                            ('winreg.OpenKey', ()),
                            ('open', (config.assets[0].path, 'w', os.O_WRONLY)),
                            ('open', (str(tmp_path/'not-approved.txt'), 'r', os.O_RDONLY))):
            with pytest.raises(GuardRefusal):audit(event, args)
        policy.select_output(tmp_path/'wav/session/one.wav')
        audit('open', (str(policy.output), 'w', os.O_WRONLY))
        with pytest.raises(ValueError):policy.select_output(tmp_path/'wav/session/two.wav')
    finally:
        policy.active = False


def test_real_entry_closed_before_path_read():
    from app.smoke.personal_local_trial_entry import main
    with pytest.raises(ValueError, match='CLOSED'):main('--personal-local-first-trial', object())
