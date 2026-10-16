"""GPU backendを拒否したcold child。SDK/モデルのコードは実行しない。"""

import importlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace


def main():
    repo, root, site = map(Path, sys.argv[1:4])
    mode = sys.argv[4]
    sys.path.insert(0, str(repo))
    from app.smoke.stage_b_child import diagnose_load, install_guard
    from app.smoke.stage_b_diagnostics import GuardRefusal, exception_diagnostic
    from app.smoke.stage_b_measurements import Measurements
    from app.smoke.stage_b import FakeLoader, STAGES

    original_spec = importlib.util.find_spec
    packages = root / 'packages'
    if mode == 'policy':
        packages.mkdir()
        for name in ('openai', 'silentcipher', 'irodori_tts'):
            directory = packages / name
            directory.mkdir()
            (directory / '__init__.py').write_text("raise AssertionError('forbidden package executed')" if name != 'irodori_tts' else '')
    gpu = {'torch', 'torchaudio', 'torchcodec', 'tensorflow', 'jax', 'jaxlib', 'cupy', 'triton', 'dacvae'}
    class NoGPU:
        def find_spec(self, fullname, path=None, target=None):
            if fullname.split('.')[0] in gpu:
                # util.find_spec calls _find_spec without executing the backend.
                # Only this exact stdlib helper's frame is allowed for probes.
                if sys._getframe(2).f_code is not original_spec.__code__:
                    raise AssertionError('GPU backend import refused')
    sys.meta_path.insert(0, NoGPU())

    if mode.startswith('preloaded'):
        name = 'openai' if mode == 'preloaded' else 'openai.synthetic_private'
        sys.modules[name] = ModuleType(name)
        try:
            install_guard(root, [root], real=True)
        except GuardRefusal as error:
            diagnostic = exception_diagnostic(error, 'preflight')
        else:
            raise AssertionError('preloaded provider accepted')
        finally:
            del sys.modules[name]
        return dict(diagnostic=diagnostic)

    install_guard(root, [root, repo / 'app' / 'smoke', Path(sys.base_prefix), site.parent.parent],
                  real=mode != 'fake')
    boundary = next(f for f in sys.meta_path if hasattr(f, 'stage_b_real'))
    records = []
    def refusal(action):
        try:
            action()
        except GuardRefusal as error:
            record = exception_diagnostic(error, 'tokenizer_load')
            records.append(record)
            return record
        raise AssertionError('forbidden operation accepted')

    # Captured pre-policy helper still reaches the unchanged finder.
    refusal(lambda: original_spec('openai'))
    if mode == 'fake':
        refusal(lambda: importlib.util.find_spec('openai'))
        refusal(lambda: importlib.util.find_spec('transformers'))
        return dict(records=records)
    if mode == 'transformers':
        sys.path.insert(0, str(site))
        import transformers
        from transformers import AutoTokenizer
        from transformers.utils import is_openai_available, is_torch_available
        assert transformers.__version__ == '4.57.6'
        assert AutoTokenizer.__name__ == 'AutoTokenizer'
        assert not is_openai_available() and not is_torch_available()
        # Reproduce the installed helper's collision with the captured original
        # utility, then restore the policy. The SDK is never executed.
        from transformers.utils.import_utils import _is_package_available
        masked_spec = importlib.util.find_spec
        try:
            importlib.util.find_spec = original_spec
            record = refusal(lambda: _is_package_available('openai'))
            assert record['exceptions'][0]['origin_module'] == 'transformers'
        finally:
            importlib.util.find_spec = masked_spec
        # No from_pretrained, tokenizer checkpoint, tensor, or binder invocation.
        refusal(lambda: importlib.import_module('openai'))
        assert not gpu.intersection(sys.modules) and 'openai' not in sys.modules
        return dict(records=records, transformers_version=transformers.__version__,
                    auto_tokenizer_imported=True, gpu_imports=[], openai_imported=False)

    # Installed and absent synthetic distributions; an executable tripwire can
    # never be reached. No real OpenAI package is on this child's search path.
    sys.path.insert(0, str(packages))
    absent = root / 'absent'
    absent.mkdir()
    presence = []
    for location in (packages, absent):
        presence.append(importlib.machinery.PathFinder.find_spec('openai', [str(location)]) is not None)
        sys.path[0] = str(location)
        assert importlib.util.find_spec('openai') is None
        assert importlib.util.find_spec('json') is not None
        refusal(lambda: __import__('openai'))
        refusal(lambda: importlib.import_module('openai'))
    sys.path[0] = str(packages)
    forbidden = ('openai', 'silentcipher', 'irodori_tts.voice_engine',
                 'irodori_tts.inference_runtime', 'irodori_tts.watermark')
    for name in forbidden:
        refusal(lambda: __import__(name))
        refusal(lambda: importlib.import_module(name))
        for full in (name, name + '.synthetic_private'):
            refusal(lambda: boundary.find_spec(full))
            refusal(lambda: sys.audit('import', full, None, [], [], []))
    # Cached synthetic parent: actual submodule import must also hit the guard.
    parent = ModuleType('openai')
    parent.__path__ = [str(packages / 'openai')]
    sys.modules['openai'] = parent
    try:
        refusal(lambda: importlib.import_module('openai.synthetic_private'))
    finally:
        del sys.modules['openai']
    similar = {'openai_tools', 'silentcipher_extra', 'irodori_tts.voice_engineering',
               'irodori_tts.inference_runtime_extra', 'irodori_tts.watermarking'}
    class Synthetic:
        def find_spec(self, fullname, path=None, target=None):
            if fullname in similar:
                return importlib.machinery.ModuleSpec(fullname, self)
        def create_module(self, spec):
            return None
        def exec_module(self, module):
            module.value = 1
    # Keep the Stage B finder first. Use a memory fixture because the independent
    # file/checkpoint policy refuses every path containing silentcipher.
    sys.meta_path.insert(1, Synthetic())
    for name in sorted(similar):
        assert boundary.find_spec(name) is None
        assert importlib.util.find_spec(name) is not None
        assert importlib.import_module(name).value == 1

    # A real guard failure flows through the same load/cleanup and parent schema.
    class Loader(FakeLoader):
        def load(self, slot, files, **kwargs):
            super().load(slot, files, **kwargs)
            if slot.stage == 'tokenizer':
                importlib.import_module('openai')
    loader = Loader()
    plan = SimpleNamespace(backend='fake', synthetic=True, device='cuda:0', dtype='bf16',
        validate=lambda **kw: SimpleNamespace(_stage_b_assets={s: [] for s in STAGES}))
    reports = []
    def publish(report, code):
        reports.append(dict(report, python_exit=code, run_id='e' * 32))
    def bind(resources):
        resources.loader = loader
    assert diagnose_load(plan, None, Measurements(device='cuda:0', mode='fake'), bind, publish) == 1
    assert loader.closed == ['tokenizer', 'base'] and 'openai' not in sys.modules
    return dict(records=records, presence=presence, report=reports[-1], gpu_imports=[], openai_imported=False)


if __name__ == '__main__':
    root = Path(sys.argv[2])
    try:
        result = main()
    except BaseException as error:
        from app.smoke.stage_b_diagnostics import exception_diagnostic
        (root / 'unexpected.json').write_text(json.dumps(exception_diagnostic(error, 'tokenizer_load')))
        raise
    (root / 'result.json').write_text(json.dumps(result), encoding='utf-8')
