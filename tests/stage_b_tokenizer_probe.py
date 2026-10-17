"""実Torch/モデル/SDKなしのcold Tokenizer依存検証。fixture以外はロードしない。"""

import importlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType


class UnneededDependency(ImportError):
    pass


def fake_torch():
    """型/pytree照会とlist facadeだけ。CUDA/native実装は持たない。"""
    modules = {}
    for name in ('torch', 'torch.utils', 'torch.utils._pytree', 'torch.distributed', 'safetensors.torch'):
        module = ModuleType(name)
        module.__spec__ = importlib.machinery.ModuleSpec(name, loader=None)
        module.fixture_only = True
        modules[name] = module
        sys.modules[name] = module
    torch = modules['torch']
    torch.__path__ = []
    torch.__version__ = '2.9.0'
    class Tensor(list):
        def tolist(self):
            return list(self)
    torch.Tensor = Tensor
    torch.device = type('device', (), {})
    torch.dtype = type('dtype', (), {})
    torch.distributed = modules['torch.distributed']
    torch.distributed.is_available = lambda: False
    torch.utils = modules['torch.utils']
    torch.utils.__path__ = []
    torch.utils._pytree = modules['torch.utils._pytree']
    torch.utils._pytree.register_pytree_node = lambda *a, **k: None
    def forbidden(*args, **kwargs):
        raise AssertionError('native/tensor operation prohibited')
    modules['safetensors.torch'].save_file = forbidden
    torch.long = 'fixture-long'
    torch.tensor = lambda values, *, dtype: Tensor(values)
    return modules


def main():
    repo, root, site, upstream = map(Path, sys.argv[1:5])
    mode, available = sys.argv[5:7]
    available = available == 'true'
    sys.pycache_prefix = str(root / 'pycache')
    sys.path.insert(0, str(repo))
    from app.smoke.stage_b_child import install_guard
    from app.smoke.stage_b_diagnostics import exception_diagnostic
    from app.smoke.stage_b_assets import check_file
    from app.smoke.stage_b import PINS
    original_spec = importlib.util.find_spec
    gpu = {'torch', 'torchaudio', 'torchcodec', 'tensorflow', 'jax', 'jaxlib', 'cupy', 'triton', 'dacvae'}
    cold = gpu | {'transformers', 'sklearn', 'pandas', 'dateutil', 'openai', 'silentcipher'}
    assert not any(name.split('.')[0] in cold for name in sys.modules)
    visited = []
    class Boundary:
        def find_spec(self, fullname, path=None, target=None):
            if fullname.split('.')[0] in gpu and sys._getframe(2).f_code is not original_spec.__code__:
                raise AssertionError('real GPU backend import prohibited')
            if fullname == 'transformers.generation' or fullname.startswith('transformers.generation.'):
                visited.append('GENERATION')
                raise UnneededDependency('unneeded generation dependency')
            if fullname.split('.')[0] in {'sklearn', 'pandas', 'dateutil'}:
                if sys._getframe(2).f_code is not original_spec.__code__:
                    visited.append('TIMEZONE_DEPENDENCY')
                    raise UnneededDependency('unneeded timezone dependency')
    sys.meta_path.insert(0, Boundary())
    registry = []
    initialization_registry_count = None
    def witness(event, args):
        if event.startswith('winreg.'):
            registry.append('REGISTRY')
    sys.addaudithook(witness)
    install_guard(root, [root, repo / 'app' / 'smoke', Path(sys.base_prefix), site.parent.parent, upstream], real=True)
    fixtures = fake_torch() if available else {}
    sys.path.insert(0, str(site))
    fixture = root / 'synthetic-tokenizer'
    fixture.mkdir()
    config = dict(tokenizer_class='PreTrainedTokenizerFast', unk_token='[UNK]',
                  bos_token='[BOS]', eos_token='[EOS]', pad_token='[PAD]', padding_side='left')
    if mode == 'equivalence':
        config['additional_special_tokens'] = ['[EXTRA]']
    if mode == 'pad_fallback':
        config['pad_token'] = None
    if mode == 'missing_bos':
        config['bos_token'] = None
    (fixture / 'tokenizer_config.json').write_text(json.dumps(config))
    (fixture / 'tokenizer.json').write_text(json.dumps(dict(version='1.0', truncation=None, padding=None,
        added_tokens=[], normalizer=None, pre_tokenizer=dict(type='Whitespace'), post_processor=None,
        decoder=None, model=dict(type='WordLevel', vocab={
            '[UNK]': 0, '[BOS]': 1, '[EOS]': 2, '[PAD]': 3, 'fixture': 4, 'second': 5}, unk_token='[UNK]'))))
    try:
        from transformers.utils import is_torch_available
        assert bool(is_torch_available()) == available
        if mode == 'auto':
            from transformers import AutoTokenizer
            AutoTokenizer.from_pretrained(str(fixture), local_files_only=True, trust_remote_code=False)
        elif mode == 'direct':
            from transformers import PreTrainedTokenizerFast
            tokenizer = PreTrainedTokenizerFast.from_pretrained(str(fixture), local_files_only=True,
                trust_remote_code=False, token=False)
            assert tokenizer.encode('fixture second', add_special_tokens=False) == [4, 5]
            source = upstream / 'irodori_tts/tokenizer.py'
            check_file(source, *PINS['upstream']['irodori_tts/tokenizer.py'])
            # Loading this inspected file avoids the upstream package's eager
            # model/lora imports. Its torch annotation resolves to a fixture.
            if not available:
                fixtures = fake_torch()
            spec = importlib.util.spec_from_file_location('stage_b_fixture_tokenizer', source)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            wrapped = module.PretrainedTextTokenizer(tokenizer=tokenizer, add_bos=True)
            assert wrapped.vocab_size == 6 and wrapped.pad_token_id == 3 and wrapped.bos_token_id == 1
            assert wrapped.tokenizer.padding_side == 'right'
        else:
            # Execute only the inspected tokenizer file, never package __init__
            # (which eagerly imports model/lora definitions).
            source = upstream / 'irodori_tts/tokenizer.py'
            check_file(source, *PINS['upstream']['irodori_tts/tokenizer.py'])
            if not available:
                fixtures = fake_torch()
            spec = importlib.util.spec_from_file_location('stage_b_fixture_tokenizer', source)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            from app.smoke.stage_b_tokenizer import LocalFastTokenizer
            wrapped = LocalFastTokenizer(module.PretrainedTextTokenizer).from_pretrained(
                str(fixture), add_bos=True, local_files_only=True)
            assert wrapped.tokenizer.padding_side == 'right'
            assert wrapped.pad_token_id == (2 if mode == 'pad_fallback' else 3)
            assert wrapped.encode('fixture second').tolist() == [1, 4, 5]
            assert wrapped.encode('fixture second', add_bos=False).tolist() == [4, 5]
            if mode == 'equivalence':
                from transformers import AutoTokenizer
                original = module.PretrainedTextTokenizer(tokenizer=AutoTokenizer.from_pretrained(
                    str(fixture), local_files_only=True, trust_remote_code=False), add_bos=True)
                assert len(wrapped.tokenizer) == wrapped.vocab_size == original.vocab_size == 7
                assert wrapped.tokenizer.vocab_size == original.tokenizer.vocab_size == 6
                assert wrapped.tokenizer.special_tokens_map == original.tokenizer.special_tokens_map
                for text in ('fixture second', 'unknown', '[EXTRA] fixture'):
                    assert wrapped.encode(text).tolist() == original.encode(text).tolist()
                    assert wrapped.encode(text, add_bos=False).tolist() == original.encode(text, add_bos=False).tolist()
            else:
                assert 'transformers.models.auto.auto_factory' not in sys.modules
            # Successful initialization must not hide an unexpected refusal.
            initialization_registry_count = len(registry)
            assert initialization_registry_count == 0
            from app.smoke.stage_b_diagnostics import GuardRefusal, valid_exception_diagnostic
            import os
            import winreg
            denied = 0
            def refusal(action):
                nonlocal denied
                try:
                    action()
                except GuardRefusal as error:
                    assert valid_exception_diagnostic(exception_diagnostic(error, 'tokenizer_load'))
                    denied += 1
                else:
                    raise AssertionError('boundary bypass')
            key = r'SOFTWARE\Microsoft\Windows NT\CurrentVersion\Time Zones'
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER, winreg.HKEY_CLASSES_ROOT):
                for path in (key, key.lower(), key + '\\', key + 'Extra', key.replace('\\', '/'), '..\\' + key):
                    for access in (winreg.KEY_QUERY_VALUE, winreg.KEY_READ, winreg.KEY_WRITE, winreg.KEY_ALL_ACCESS):
                        refusal(lambda: winreg.OpenKey(hive, path, 0, access))
            for event, args in (
                ('winreg.ConnectRegistry', (None, winreg.HKEY_LOCAL_MACHINE)),
                ('winreg.ConnectRegistry', ('fixture-remote', winreg.HKEY_LOCAL_MACHINE)),
                ('winreg.CreateKey', (winreg.HKEY_CURRENT_USER, 'fixture-private', winreg.KEY_WRITE)),
                ('winreg.SetValue', (winreg.HKEY_CURRENT_USER, 'fixture-private', winreg.REG_SZ, 'fixture-private')),
                ('winreg.DeleteKey', (winreg.HKEY_CURRENT_USER, 'fixture-private', 0)),
                ('winreg.DeleteValue', (winreg.HKEY_CURRENT_USER, 'fixture-private')),
                ('winreg.QueryValue', (winreg.HKEY_LOCAL_MACHINE, None, 'fixture-private')),
                ('winreg.EnumKey', (winreg.HKEY_LOCAL_MACHINE, 0)),
                ('winreg.EnumValue', (winreg.HKEY_LOCAL_MACHINE, 0)),
                ('winreg.QueryInfoKey', (winreg.HKEY_LOCAL_MACHINE,)),
            ):
                refusal(lambda: sys.audit(event, *args))
            assert denied == 82
            for name in ('openai', 'silentcipher'):
                refusal(lambda: importlib.import_module(name))
            for name in ('irodori_tts.voice_engine', 'irodori_tts.inference_runtime', 'irodori_tts.watermark'):
                refusal(lambda: sys.audit('import', name, None, [], [], []))
            assert denied == 87
            with open(os.devnull, 'r'):
                pass
        result = dict(status='ok')
    except BaseException as error:
        result = dict(status='failed', diagnostic=exception_diagnostic(error, 'tokenizer_load'))
    assert not any(name.split('.')[0] in {'openai', 'silentcipher'} for name in sys.modules)
    assert all(name in fixtures and sys.modules[name] is fixtures[name] for name in sys.modules
        if name.split('.')[0] in gpu or name == 'safetensors.torch')
    if initialization_registry_count is None:
        initialization_registry_count = len(registry)
    return dict(result, visited=visited, registry_during_initialization=initialization_registry_count,
                registry_negative_checks=len(registry) - initialization_registry_count, torch_available_fixture=available,
                real_gpu_imports=[], openai_imported=False,
                guard_denials=locals().get('denied', 0))


if __name__ == '__main__':
    (Path(sys.argv[2]) / 'result.json').write_text(json.dumps(main()), encoding='utf-8')
