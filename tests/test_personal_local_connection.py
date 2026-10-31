"""Connection seams use synthetic runtime/assets only, behind the existing guard."""
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from app.services.personal_local_connection import ConnectionRuntime, TrialApprovalSpec, layout, expected_records, LIMITS
from app.services.personal_local_trial import PersonalLocalRealTrialConfig, PersonalLocalRealTrialLaunch, TrialAsset, TEXT, canonical
from app.services.personal_local_tts import _runtime_id
from app.smoke.stage_b_assets import PUBLIC_ASSETS


def connection_config(root, *, reference=b'a', fault='none', trial_id='connection-first', operation_timeout_ms=180000):
    root.mkdir(parents=True,exist_ok=True)
    assets = []
    refs = {root/'cache/hf/hub'/a.relative.parts[0]/'refs/main':a.revision.encode() for a in PUBLIC_ASSETS}
    for path, role in layout(str(root)).items():
        data = refs.get(path, b'synthetic-'+path.name.encode())
        if role == 'reference':data = reference
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(data)
        assets.append(TrialAsset(role,str(path),len(data),hashlib.sha256(data).hexdigest()))
    config = PersonalLocalRealTrialConfig(str(root),trial_id,_runtime_id(),tuple(assets),(),
        mode='synthetic',layout='hf-v1',fault=fault,operation_timeout_ms=operation_timeout_ms)
    for name, data in expected_records(config).items():
        path = root/'licenses'/name
        path.write_bytes(data)
        assets = [replace(a,size=len(data),sha256=hashlib.sha256(data).hexdigest()) if a.path == str(path) else a for a in assets]
    pins = {Path(a.path):a for a in assets}
    rights = tuple((role,pins[root/'licenses'/name].sha256) for role,name in (
        ('base','stage-b-v1/base-README.md'),('codec','stage-b-v1/codec-README.md'),
        ('tokenizer','stage-b-v1/tokenizer-README.md'),('reference','reference-rights.json'),('sony','sony-license-facts.json')))
    config = replace(config,assets=tuple(assets),rights=rights).validate()
    runtime = ConnectionRuntime('synthetic',str(root))
    for directory in runtime.directories():directory.mkdir(parents=True,exist_ok=True)
    for directory in ('worker','tmp','cache/torch','cache/numba'):(root/directory).mkdir(parents=True,exist_ok=True)
    for item in runtime.inputs():Path(item['path']).write_bytes(b'puella-synthetic-python')
    return config


def approval(config, **changes):
    now = time.monotonic()
    spec = TrialApprovalSpec(hashlib.sha256(config.to_bytes()).hexdigest(),
        ConnectionRuntime('synthetic',config.root),now-1,now+60)
    return replace(spec,**changes)


def test_no_data_or_fake_can_issue_real_authority(tmp_path, monkeypatch):
    from app.smoke.personal_local_connection_entry import ReviewedBindings, PersonalLocalConnectionPolicy, run_connection
    config = connection_config(tmp_path)
    launch = PersonalLocalRealTrialLaunch.issue_synthetic(config)
    spec = approval(config)
    monkeypatch.setenv('PUELLA_REAL_APPROVED','1')
    for value in (None, True, spec, launch, canonical({'approved':True})):
        with pytest.raises(ValueError,match='CLOSED'):PersonalLocalRealTrialLaunch.issue_real(config,spec,value,now=time.monotonic())
        with pytest.raises(ValueError,match='CLOSED'):ReviewedBindings(value)
        with pytest.raises(ValueError,match='CLOSED'):PersonalLocalConnectionPolicy.reviewed(config,spec,value)
    real = replace(spec,runtime=ConnectionRuntime())
    with pytest.raises(ValueError,match='CLOSED'):run_connection(config,real,launch,object())


@pytest.mark.parametrize('change', ['abi','version','entry','argv','cwd','site','dlls','digest','limits','expired'])
def test_resolver_and_approval_reject_substitution(tmp_path, change):
    from app.smoke.personal_local_connection_entry import resolve_runtime
    config = connection_config(tmp_path)
    spec = approval(config)
    recipe = spec.runtime.resolve(config)
    witness = {k:recipe[k] for k in ('command','cwd','upstream','site','stdlib','dlls','version','abi')}
    assert resolve_runtime(config,spec.runtime,witness) == recipe
    if change in {'abi','version'}:
        with pytest.raises(ValueError):replace(spec.runtime,**{change:'wrong'}).resolve(config)
    elif change in {'digest','limits','expired'}:
        updates = {'config_sha256':'0'*64} if change == 'digest' else {'limits':LIMITS+(('generate',1),)} if change=='limits' else {'not_after':spec.not_before}
        with pytest.raises(ValueError):replace(spec,**updates).validate_for(config,time.monotonic())
    else:
        key = 'command' if change in {'entry','argv'} else change
        witness[key] = ('arbitrary.exe',) if key == 'command' else 'elsewhere'
        with pytest.raises(ValueError):resolve_runtime(config,spec.runtime,witness)


@pytest.mark.parametrize('fault', ['missing','changed','ref_revision','collision','runtime','rights'])
def test_input_faults_fail_inside_original_creator_lease(tmp_path, fault):
    config = connection_config(tmp_path)
    launch = PersonalLocalRealTrialLaunch.issue_synthetic(config)
    if fault == 'missing':Path(config.assets[0].path).unlink()
    elif fault == 'changed':Path(config.assets[0].path).write_bytes(b'changed')
    elif fault == 'ref_revision':
        path = next(p for p in layout(str(tmp_path)) if p.name=='main')
        path.write_bytes(b'0'*40)
    elif fault == 'collision':(tmp_path/'assets/extra.wav').write_bytes(b'unapproved')
    elif fault == 'runtime':Path(ConnectionRuntime('synthetic',str(tmp_path)).inputs()[0]['path']).write_bytes(b'changed')
    else:(tmp_path/'licenses/reference-rights.json').write_bytes(b'not approved')
    with pytest.raises((OSError,ValueError)):
        with launch.verification_scope(lambda:False):pass
    assert not launch.lease_current()


def test_exact_hf_and_sony_paths_and_records(tmp_path):
    config = connection_config(tmp_path)
    assert len(config.assets) == 28
    assert PersonalLocalRealTrialConfig.from_bytes(config.to_bytes()) == config
    launch = PersonalLocalRealTrialLaunch.issue_synthetic(config)
    with launch.verification_scope(lambda:False) as recheck:
        recheck()
        assert launch.lease_current()
        assert tmp_path/'Models/44_1_khz/73999_iteration' == (tmp_path/'worker/../Models/44_1_khz/73999_iteration').resolve()
    path = next(a for a in config.assets if a.role=='sony')
    for bad in (str(tmp_path.parent/'outside.ckpt'),str(tmp_path/'cache/torch/model.ckpt')):
        with pytest.raises(ValueError):replace(config,assets=tuple(replace(a,path=bad) if a is path else a for a in config.assets)).validate()


def test_fixed_assembly_uses_existing_run_worker_and_no_real_imports(tmp_path):
    from app.smoke.personal_local_connection_entry import run_connection
    config = connection_config(tmp_path)
    launch = PersonalLocalRealTrialLaunch.issue_synthetic(config)
    spec, events = approval(config), []
    recipe = spec.runtime.resolve(config)
    @contextmanager
    def scope(recipe):events.append('enter');yield;events.append('exit')
    class Tokenizer:pass
    class Watermarker:
        ready=True
        @staticmethod
        def _load_backend(**kwargs):return object()
        def encode_batch(self,audios,*,sample_rate):return audios
    def importer(name):
        events.append(name)
        return {
            'irodori_tts.tokenizer':SimpleNamespace(PretrainedTextTokenizer=Tokenizer),
            'irodori_tts.watermark':SimpleNamespace(SilentCipherWatermarker=Watermarker),
            'irodori_tts.local_worker':SimpleNamespace(_configure_standard_streams=lambda *s:events.append('streams'),
                run_worker=lambda *s,engine_factory:events.append('run_worker')),
            'irodori_tts.voice_engine':SimpleNamespace(VoiceEngine=object),
        }[name]
    bindings = SimpleNamespace(clock=time.monotonic,runtime_witness=lambda:{k:recipe[k] for k in
        ('command','cwd','upstream','site','stdlib','dlls','version','abi')},path_scope=scope,dll_scope=scope,
        install_policy=lambda policy:events.append('guard'),import_module=importer,observe=lambda event:None,streams=(1,2,3))
    with launch.verification_scope(lambda:False):
        run_connection(config,spec,launch,bindings)
        with pytest.raises(ValueError,match='consumed'):run_connection(config,spec,launch,bindings)
    assert events == ['enter','guard','enter','irodori_tts.tokenizer','irodori_tts.watermark',
        'irodori_tts.local_worker','irodori_tts.voice_engine','streams','run_worker','exit','exit']


def test_entry_unknown_is_consumed_before_runtime_callbacks(tmp_path):
    from app.smoke.personal_local_connection_entry import run_connection
    config = connection_config(tmp_path)
    launch = PersonalLocalRealTrialLaunch.issue_synthetic(config)
    def unknown():raise OSError('synthetic witness UNKNOWN')
    with launch.verification_scope(lambda:False):
        with pytest.raises(OSError):run_connection(config,approval(config),launch,SimpleNamespace(clock=unknown))
        assert not launch.admitted() and launch._state['entry_attempted']
        with pytest.raises(ValueError):run_connection(config,approval(config),launch,object())


def test_parsed_config_is_data_not_an_admission_cache(tmp_path):
    config = connection_config(tmp_path)
    now = [10.]
    launch = PersonalLocalRealTrialLaunch.issue_synthetic(config,clock=lambda:now[0],valid_for=5)
    assert launch.config is launch.config and launch.admitted()
    launch._bytes = replace(config,trial_id='other').to_bytes()
    assert not launch.admitted()
    launch._bytes = config.to_bytes()
    assert not launch.admitted()


def test_unregistered_copy_cannot_consume_original_lease(tmp_path):
    import copy
    launch=PersonalLocalRealTrialLaunch.issue_synthetic(connection_config(tmp_path))
    with pytest.raises(ValueError):copy.copy(launch).verification_scope(lambda:False).__enter__()
    assert not launch._state.get('lease_attempted') and launch.admitted()
    with launch.verification_scope(lambda:False):assert launch.lease_current()


def test_single_module_paths_and_os_directory_contract(tmp_path):
    from app.smoke.personal_local_connection_entry import PersonalLocalConnectionPolicy
    from app.smoke.tts_source_pin import lexical_path
    runtime=ConnectionRuntime('synthetic',str(tmp_path))
    policy=PersonalLocalConnectionPolicy.synthetic(connection_config(tmp_path),runtime,time.monotonic()+60)
    site=runtime.locations[2]
    for name in ('typing_extensions.py','six.py','decorator.py','_cffi_backend.cp310-win_amd64.pyd',
                 '__pycache__/six.cpython-310.pyc'):
        assert policy.allows_open(site/name,reading=True,writing=False)
    for name in ('six_extra.py','_cffi_backend.cp311-win_amd64.pyd','__pycache__/six.cpython-311.pyc',
                 '__pycache__/unapproved.cpython-310.pyc'):
        assert not policy.allows_open(site/name,reading=True,writing=False)
    # Pure path/data assertions: never open the real Windows directory.
    system=ConnectionRuntime().os_directories()[0]
    assert str(system)==r'C:\Windows'
    assert lexical_path(system,min_parts=2)==system
    with pytest.raises(ValueError):lexical_path(system)


def test_connection_policy_captured_guard_has_narrow_effects(tmp_path,monkeypatch):
    import sys
    import os
    from app.smoke.personal_local_connection_entry import PersonalLocalConnectionPolicy
    from app.smoke.stage_b_child import install_guard
    from app.smoke.stage_b_diagnostics import GuardRefusal
    from app.smoke import stage_b_imports
    config = connection_config(tmp_path)
    runtime = ConnectionRuntime('synthetic',str(tmp_path))
    policy = PersonalLocalConnectionPolicy.synthetic(config,runtime,time.monotonic()+60)
    hooks=[]
    monkeypatch.setattr(sys,'meta_path',list(sys.meta_path))
    monkeypatch.setattr(sys,'addaudithook',hooks.append)
    monkeypatch.setattr(stage_b_imports,'mask_openai_availability',lambda:None)
    for name in tuple(sys.modules):
        if name == 'openai' or name.startswith('openai.'):monkeypatch.delitem(sys.modules,name)
    allowed=policy.allows_module
    # Capture hooks rather than changing pytest's actual import policy/inventory.
    monkeypatch.setattr(policy,'allows_module',lambda name:True)
    install_guard(tmp_path,[tmp_path],real=True,model_files=[Path(a.path) for a in config.assets],connection_policy=policy)
    monkeypatch.setattr(policy,'allows_module',allowed)
    assert policy.allows_module('torch') and policy.allows_module('irodori_tts.local_worker')
    for module in ('openai','unapproved_package'):
        with pytest.raises(GuardRefusal):sys.meta_path[0].find_spec(module)
    audit=hooks[0]
    try:
        for event,args in (('socket.connect',()),('subprocess.Popen',()),
            ('open',(str(tmp_path/'outside.wav'),'r',os.O_RDONLY)),
            ('open',(config.assets[0].path,'w',os.O_WRONLY)),
            ('os.add_dll_directory',(str(tmp_path/'tmp'),)),
            ('ctypes.dlsym',(object(),'CreateProcessW')),
            ('ctypes.dlsym',(object(),'connect'))):
            with pytest.raises(GuardRefusal):audit(event,args)
        audit('open',(config.assets[0].path,'r',os.O_RDONLY))
        for path in runtime.locations[-1]:audit('os.add_dll_directory',(str(path),))
        policy.select_output(tmp_path/'wav/session/one.wav')
        audit('open',(str(policy.output),'w',os.O_WRONLY))
        with pytest.raises(ValueError):policy.select_output(tmp_path/'wav/session/two.wav')
        assert not policy.allows_ctypes_load('unapproved.dll')
    finally:policy.active=False
