"""固定classの公開API利用と、不要なtimezone依存を持たないcold経路。"""

import json
import os
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from app.smoke.stage_b_process import DiagnosticJob, FakeLoadRun, _DiagnosticProcess
from test_stage_b_preparation import CUDA, UPSTREAM
from app.smoke.paths import IsolationError
from app.smoke.stage_b_tokenizer import LocalFastTokenizer
from test_stage_b_components import api
from test_stage_b_partial_diagnostics import partial_case, capture, factory, valid, classify


@pytest.fixture
def snapshot(tmp_path):
    (tmp_path / 'tokenizer_config.json').write_text(json.dumps(dict(tokenizer_class='PreTrainedTokenizerFast')))
    (tmp_path / 'tokenizer.json').write_text('synthetic; fake API does not read this')
    return tmp_path


@pytest.mark.parametrize('add_bos', [False, True])
def test_public_class_and_existing_wrapper_are_bound_lazily(snapshot, add_bos):
    calls = []
    tokenizer = SimpleNamespace(is_fast=True)
    wrapped = object()
    def load(path, **kwargs):
        calls.append(('load', path, kwargs))
        return tokenizer
    def importer(name):
        calls.append(('import', name))
        return SimpleNamespace(PreTrainedTokenizerFast=SimpleNamespace(from_pretrained=load))
    def wrapper(**kwargs):
        calls.append(('wrapper', kwargs))
        return wrapped
    binding = LocalFastTokenizer(wrapper, importer=importer)
    assert calls == []
    assert binding.from_pretrained(snapshot, add_bos=add_bos) is wrapped
    assert calls == [('import', 'transformers'), ('load', str(snapshot), dict(local_files_only=True,
        trust_remote_code=False, token=False)), ('wrapper', dict(tokenizer=tokenizer, add_bos=add_bos))]


@pytest.mark.parametrize('config', [None, [], {}, {'tokenizer_class': 'OtherTokenizer'},
    *[dict(tokenizer_class='PreTrainedTokenizerFast', **{key: None}) for key in
      ('auto_map', 'tokenizer_file', 'vocab_file', 'gguf_file', 'from_slow', '__slow_tokenizer', 'tokenizer_object')]])
def test_unreviewed_formats_refused_before_dependency_import(snapshot, config):
    (snapshot / 'tokenizer_config.json').write_text(json.dumps(config))
    def forbidden(*args, **kwargs):
        pytest.fail('unreviewed tokenizer reached dependency or wrapper')
    with pytest.raises(IsolationError):
        LocalFastTokenizer(forbidden, importer=forbidden).from_pretrained(snapshot)


@pytest.mark.parametrize('damage', ['missing_backend', 'relative', 'remote', 'online', 'nonboolean_bos'])
def test_local_selection_refused_before_import(snapshot, damage):
    args = {}
    if damage == 'missing_backend':
        (snapshot / 'tokenizer.json').unlink()
    elif damage == 'relative':
        snapshot = Path('relative')
    elif damage == 'remote':
        snapshot = 'https://example.invalid/tokenizer'
    elif damage == 'online':
        args['local_files_only'] = False
    else:
        args['add_bos'] = 1
    def forbidden(*args, **kwargs):
        pytest.fail('invalid selection reached dependency or wrapper')
    with pytest.raises(IsolationError):
        LocalFastTokenizer(forbidden, importer=forbidden).from_pretrained(snapshot, **args)


@pytest.mark.parametrize('failure', ['import', 'load', 'wrapper', 'not_fast'])
def test_factory_failure_propagates_without_fallback(snapshot, failure):
    original = ImportError('synthetic-private')
    calls = []
    def load(*args, **kwargs):
        calls.append('load')
        if failure == 'load':
            raise original
        return SimpleNamespace(is_fast=failure != 'not_fast')
    def wrapper(**kwargs):
        calls.append('wrapper')
        raise original
    def importer(name):
        calls.append('import')
        if failure == 'import':
            raise original
        return SimpleNamespace(PreTrainedTokenizerFast=SimpleNamespace(from_pretrained=load))
    if failure == 'not_fast':
        with pytest.raises(IsolationError):
            LocalFastTokenizer(wrapper, importer=importer).from_pretrained(snapshot)
        assert calls == ['import', 'load']
    else:
        with pytest.raises(ImportError) as caught:
            LocalFastTokenizer(wrapper, importer=importer).from_pretrained(snapshot)
        assert caught.value is original
        assert calls == {'import': ['import'], 'load': ['import', 'load'],
                         'wrapper': ['import', 'load', 'wrapper']}[failure]


@pytest.mark.parametrize('mode,available', [(mode, available)
    for mode in ('auto', 'direct', 'binding', 'pad_fallback', 'missing_bos') for available in (False, True)]
    + [('equivalence', False)])
def test_cold_public_tokenizer_api(tmp_path, mode, available):
    if os.name != 'nt' or not CUDA.is_file() or not UPSTREAM.is_dir():
        pytest.skip('Windows reviewed dependencies unavailable; no GPU used')
    root = tmp_path / 'tokenizer'
    root.mkdir()
    site = CUDA.parent.parent / 'Lib/site-packages'
    environment = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
    environment.update(USE_TORCH='1' if available else '0', USE_TF='0', USE_FLAX='0', USE_TORCH_XLA='0',
        CUDA_VISIBLE_DEVICES='', HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1',
        HOME=str(root), USERPROFILE=str(root), APPDATA=str(root), LOCALAPPDATA=str(root),
        TEMP=str(root), TMP=str(root), HF_HOME=str(root / 'hf'), XDG_CACHE_HOME=str(root / 'xdg'))
    owner = FakeLoadRun()
    code = None
    try:
        owner.job = DiagnosticJob.__new__(DiagnosticJob)
        owner.job.__init__()
        owner.process = _DiagnosticProcess(owner.job.kernel)
        owner.process.start([str(CUDA), '-I', '-B', '-S', str(Path(__file__).with_name('stage_b_tokenizer_probe.py')),
            str(Path(__file__).resolve().parents[1]), str(root), str(site), str(UPSTREAM), mode,
            'true' if available else 'false'], root, environment)
        owner.job.assign_and_resume(owner.process)
        deadline = time.monotonic() + 45
        while owner.process.poll() is None:
            assert time.monotonic() < deadline, 'tokenizer dependency probe timeout'
            owner.job.pump(20)
        code = owner.process.wait()
    finally:
        owner.cleanup()
    assert owner.process is owner.job is None and len(owner.returned_processes) >= 2
    assert code == 0
    (root / 'parent.json').write_text(json.dumps(dict(exact_tree_returned=True,
        process_count=len(owner.returned_processes), exit_code=code)))
    result = json.loads((root / 'result.json').read_text())
    if mode == 'auto' and available:
        assert result['status'] == 'failed' and result['visited'] == ['GENERATION'], result
    elif mode == 'missing_bos':
        assert result['status'] == 'failed' and result['visited'] == [], result
        assert result['diagnostic']['exceptions'][0]['exception_type'] == 'ValueError'
    else:
        assert result['status'] == 'ok' and result['visited'] == [], result
        if mode in ('binding', 'pad_fallback', 'equivalence'):
            assert result['guard_denials'] == 87
    assert result['registry_during_initialization'] == 0
    assert result['registry_negative_checks'] == (82 if mode in ('binding', 'pad_fallback', 'equivalence') else 0)
    assert result['real_gpu_imports'] == [] and not result['openai_imported']


@pytest.mark.parametrize('poison_diagnostic', [False, True])
@pytest.mark.parametrize('cleanup_failure', [False, True])
def test_binding_refusal_keeps_original_classification_and_remaining_cleanup(
        api, snapshot, monkeypatch, poison_diagnostic, cleanup_failure):
    from app.smoke.stage_b_child import diagnose_load
    from app.smoke.stage_b_diagnostics import GuardRefusal
    selected, loader, measurements = partial_case(api, 'tokenizer', 'python')
    selected.validate = lambda **kw: SimpleNamespace(_stage_b_assets={
        'base': [snapshot / 'base'], 'tokenizer': [snapshot / 'tokenizer.json'], 'codec': [snapshot / 'codec']})
    error = GuardRefusal('registry', 'external_effect', 'external', source='audit')
    def fail(name):
        raise error
    api.Tokenizer = LocalFastTokenizer(lambda **kw: pytest.fail('wrapper reached after import refusal'), importer=fail)
    reads = []
    if poison_diagnostic:
        def poison(self):
            reads.append(1)
            raise RuntimeError('synthetic-private')
        monkeypatch.setattr(GuardRefusal, 'guard_source', property(poison), raising=False)
    close = loader.close
    def cleanup(slot):
        close(slot)
        if cleanup_failure and slot.stage == 'tokenizer':
            raise OSError('synthetic-private cleanup')
    loader.close = cleanup
    records, publish = capture()
    assert diagnose_load(selected, None, measurements, factory(loader), publish) == 1
    assert all(valid(row) for row in records) and classify(records[-1]) == 'dependency'
    report = records[-1]
    assert report['failure_stage'] == 'tokenizer' and report['loaded'] == ['base']
    assert report['cleanup_attempted'] == ['tokenizer', 'base']
    assert report['cleanup_failed'] == (['tokenizer'] if cleanup_failure else [])
    assert report['closed'] == (['base'] if cleanup_failure else ['tokenizer', 'base'])
    assert loader.closed == ['tokenizer', 'base']
    node = report['failure_diagnostics']['primary']['exceptions'][0]
    assert node['exception_type'] == ('UNKNOWN' if poison_diagnostic else 'GuardRefusal')
    # Each diagnostic generator reads once. A cleanup exception has the
    # original refusal as __context__, so its independent chain also visits it.
    # Repeated progress/publication never retries either failed generator.
    assert reads == ([1] * (1 + int(cleanup_failure)) if poison_diagnostic else [])
    assert 'synthetic-private' not in json.dumps(records)
