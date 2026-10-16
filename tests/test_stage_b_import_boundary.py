"""固定availability policy、拒否identity、実TransformersのGPUなし統合回帰。"""

from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import time

import pytest

from app.smoke.stage_b_diagnostics import (FailureDiagnostics, GuardRefusal, IMPORT_DENYLIST,
    exception_diagnostic, valid_diagnostics)
from app.smoke.stage_b_imports import mask_openai_availability
from app.smoke.stage_b_process import DiagnosticJob, FakeLoadRun, _DiagnosticProcess, valid_child_report, classify_failure
from test_stage_b_preparation import CUDA
from test_stage_b_components import api
from test_stage_b_partial_diagnostics import capture, partial_case, factory, valid, classify


def test_availability_helper_is_exact_and_delegates_others(monkeypatch):
    calls = []
    token = object()
    def original(name, package=None):
        calls.append((name, package))
        return token
    monkeypatch.setattr(importlib.util, 'find_spec', original)
    mask_openai_availability()
    assert importlib.util.find_spec('openai') is None and calls == []
    for name, package in [('openai_tools', None), ('openai.private', None), ('.openai', 'fixture'), ('json', None)]:
        assert importlib.util.find_spec(name, package) is token
    assert calls == [('openai_tools', None), ('openai.private', None), ('.openai', 'fixture'), ('json', None)]


@pytest.mark.parametrize('mode', ['policy', 'transformers', 'fake', 'preloaded', 'preloaded_submodule'])
def test_cold_import_boundary_and_exact_process_return(tmp_path, mode):
    if os.name != 'nt' or not CUDA.is_file():
        pytest.skip('Windows CUDA venv interpreter unavailable; no GPU used')
    root = tmp_path / 'imports'
    root.mkdir()
    site = CUDA.parent.parent / 'Lib/site-packages'
    if mode == 'transformers' and not (site / 'transformers/utils/import_utils.py').is_file():
        pytest.skip('installed Transformers unavailable')
    environment = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
    environment.update(USE_TORCH='0', USE_TF='0', USE_FLAX='0', USE_TORCH_XLA='0', CUDA_VISIBLE_DEVICES='',
        HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1',
        HOME=str(root), USERPROFILE=str(root), APPDATA=str(root), LOCALAPPDATA=str(root),
        TEMP=str(root), TMP=str(root), HF_HOME=str(root / 'hf'), XDG_CACHE_HOME=str(root / 'xdg'))
    owner = FakeLoadRun()
    code = None
    try:
        owner.job = DiagnosticJob.__new__(DiagnosticJob)
        owner.job.__init__()
        owner.process = _DiagnosticProcess(owner.job.kernel)
        owner.process.start([str(CUDA), '-I', '-B', '-S', str(Path(__file__).with_name('stage_b_import_probe.py')),
            str(Path(__file__).resolve().parents[1]), str(root), str(site), mode], root, environment)
        owner.job.assign_and_resume(owner.process)
        deadline = time.monotonic() + 45
        while owner.process.poll() is None:
            assert time.monotonic() < deadline, 'import probe timeout'
            owner.job.pump(20)
        code = owner.process.wait()
    finally:
        owner.cleanup()
    assert owner.process is owner.job is None and len(owner.returned_processes) >= 2
    unexpected = root / 'unexpected.json'
    assert code == 0, unexpected.read_text() if unexpected.exists() else 'no diagnostic witness'
    result = json.loads((root / 'result.json').read_text())
    assert 'synthetic_private' not in json.dumps(result)
    if mode.startswith('preloaded'):
        guard = result['diagnostic']['exceptions'][0]['audit_guard']
        assert guard == dict(event='import', reason='import', target='module', denylist_id='OPENAI',
            match='exact' if mode == 'preloaded' else 'submodule', source='guard_installation')
    else:
        guard = result['records'][0]['exceptions'][0]['audit_guard']
        assert guard['denylist_id'] == 'OPENAI' and guard['source'] == 'meta_path'
    if mode == 'policy':
        assert result['presence'] == [True, False]
        guards = [record['exceptions'][0]['audit_guard'] for record in result['records']]
        assert {g['source'] for g in guards} == {'meta_path', 'audit'}
        for identifier in ('OPENAI', 'SILENTCIPHER', 'VOICE_ENGINE', 'INFERENCE_RUNTIME', 'WATERMARK'):
            for source in ('meta_path', 'audit'):
                for match in ('exact', 'submodule'):
                    assert any(g['denylist_id'] == identifier and g['source'] == source and g['match'] == match for g in guards)
        child = result['report']
        assert valid_child_report(child, backend='fake', synthetic=True, run_id='e' * 32)
        assert classify_failure('failed', 1, child, [], backend='fake', synthetic=True, run_id='e' * 32) == 'dependency'
        assert child['failure_stage'] == 'tokenizer' and child['closed'] == ['tokenizer', 'base']
        assert child['failure_diagnostics']['version'] == 2 and child['failure_diagnostics']['cleanup'] == []
    if mode == 'transformers':
        assert result['auto_tokenizer_imported'] and result['transformers_version'] == '4.57.6'
        assert result['gpu_imports'] == [] and result['openai_imported'] is False


@pytest.mark.parametrize('identifier,name', IMPORT_DENYLIST.items())
@pytest.mark.parametrize('suffix,match', [('', 'exact'), ('.synthetic_private', 'submodule')])
def test_guard_identity_is_fixed_and_never_keeps_raw_module(identifier, name, suffix, match):
    error = GuardRefusal('import', 'import', 'module', module=name + suffix, source='meta_path')
    diagnostic = FailureDiagnostics()
    diagnostic.enter('tokenizer_load')
    diagnostic.remember(error)
    report = diagnostic.report()
    assert valid_diagnostics(report)
    guard = report['primary']['exceptions'][0]['audit_guard']
    assert (guard['denylist_id'], guard['match'], guard['source']) == (identifier, match, 'meta_path')
    assert 'synthetic_private' not in json.dumps(report) and 'synthetic_private' not in str(vars(error))


@pytest.mark.parametrize('name', ['private_identifier', 'openai_extra', 'silentciphered', 'irodori_tts.voice_engineering'])
def test_unknown_names_and_private_identifiers_are_redacted(name):
    report = exception_diagnostic(GuardRefusal('import', 'import', 'module', module=name, source='audit'), 'tokenizer_load')
    guard = report['exceptions'][0]['audit_guard']
    # The fake irodori package is a fixed parent deny ID, never a private suffix.
    assert guard['denylist_id'] in ('UNKNOWN', 'FAKE_IRODORI_TTS')
    assert name not in json.dumps(report)


def test_new_guard_property_failure_keeps_fixed_fallback():
    error = GuardRefusal('import', 'import', 'module', module='openai')
    del error.guard_source
    report = FailureDiagnostics()
    report.remember(error)
    value = report.report()
    assert valid_diagnostics(value) and value['primary']['exceptions'][0]['exception_type'] == 'UNKNOWN'
    assert value['primary']['chain_truncated']


def test_guard_detail_failure_preserves_classification_and_all_cleanup(api, monkeypatch):
    from app.smoke.stage_b_child import diagnose_load
    selected, loader, measurements = partial_case(api, 'tokenizer', 'python')
    error = GuardRefusal('import', 'import', 'module', module='openai', source='meta_path')
    def fail(*args, **kwargs):
        raise error
    api.Tokenizer.from_pretrained = fail
    reads = []
    def poison_source(self):
        reads.append(1)
        raise RuntimeError('synthetic_private')
    monkeypatch.setattr(GuardRefusal, 'guard_source', property(poison_source), raising=False)
    records, publish = capture()
    assert diagnose_load(selected, None, measurements, factory(loader), publish) == 1
    assert reads == [1] and loader.closed == ['tokenizer', 'base']
    assert all(valid(row) for row in records) and classify(records[-1]) == 'dependency'
    node = records[-1]['failure_diagnostics']['primary']['exceptions'][0]
    assert node['exception_type'] == 'UNKNOWN' and node['audit_guard'] is None
    assert 'synthetic_private' not in json.dumps(records)


def test_parent_strict_versioned_guard_schema_and_historical_v1():
    diagnostics = FailureDiagnostics()
    diagnostics.remember(GuardRefusal('import', 'import', 'module', module='openai', source='audit'))
    original = diagnostics.report()
    assert valid_diagnostics(original)
    for key, value in [('denylist_id', 'private'), ('source', 'private'), ('match', 'private'), ('raw_module', 'private')]:
        damaged = deepcopy(original)
        damaged['primary']['exceptions'][0]['audit_guard'][key] = value
        assert not valid_diagnostics(damaged)
    old = deepcopy(original)
    old['version'] = 1
    guard = old['primary']['exceptions'][0]['audit_guard']
    for key in ('denylist_id', 'source', 'match'):
        del guard[key]
    assert valid_diagnostics(old)
    old['version'] = 2
    assert not valid_diagnostics(old)
