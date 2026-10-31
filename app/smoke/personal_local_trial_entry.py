"""Thin first-trial entry and supplemental audit policy. Real issuance CLOSED.

The synthetic envelope can only select guarded fixture code, never upstream.
No PE inventory, runtime view, custom ctypes adapter or new process owner.
"""
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import sys
import time

from app.services.personal_local_trial import PersonalLocalRealTrialConfig, ENVELOPE

REPO = Path(__file__).resolve().parents[2]


class PersonalLocalTrialPolicy:
    def __init__(self, config, expires):
        fixture = Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])
        if (type(config) is not PersonalLocalRealTrialConfig or config.validate().mode != 'synthetic'
                or not config.root_path.is_relative_to(fixture) or config.root_path == fixture
                or type(expires) not in (int, float) or not math.isfinite(expires)):
            raise ValueError('synthetic policy scope required')
        self.config = config
        self.expires = expires
        self.active = True
        self.output = None
        self.inputs = frozenset(Path(a.path) for a in config.assets) | {config.root_path/ENVELOPE}
        self.code_roots = (REPO/'app', REPO/'scripts', REPO/'tests/fixtures')
        self.stdlib = Path(sys.base_prefix)

    def authorized(self):
        return self.active and self.config.mode == 'synthetic' and time.monotonic() < self.expires

    def in_scratch(self, path):
        return any(Path(path) == self.config.root_path/p or Path(path).is_relative_to(self.config.root_path/p)
                   for p in ('tmp', 'cache/torch', 'cache/numba'))

    def allows_module(self, name):
        head = name.split('.')[0]
        return self.authorized() and (head in sys.stdlib_module_names or head in sys.builtin_module_names or head in
            {'app', 'scripts', '__main__', 'native_test_guard', 'native_boundary_proof'})

    def allows_native(self, path):
        return self.authorized() and Path(path).is_relative_to(self.stdlib)

    def allows_open(self, path, *, reading, writing):
        if not self.authorized():return False
        if writing and not self.allows_write(path):return False
        if not reading:return True
        return (path in self.inputs or path == self.output or self.in_scratch(path)
                or path.is_relative_to(self.stdlib)
                or path.suffix in {'.py', '.pyc'} and any(path.is_relative_to(p) for p in self.code_roots))

    def allows_write(self, path):
        return self.authorized() and (path == self.output or self.output is not None and path == self.output.parent
                                     or path == self.config.root_path/'wav' or self.in_scratch(path))

    def allows_directory(self, path):
        return self.authorized() and (path == self.config.root_path or self.in_scratch(path)
            or path == self.config.root_path/'wav' or path.is_relative_to(self.stdlib)
            or any(path == p or p.is_relative_to(path) or path.is_relative_to(p) for p in self.code_roots)
            or any(p.parent == path for p in self.inputs))

    def allows_ctypes_load(self, path):
        return self.authorized() and str(path).lower() in {'kernel32', 'kernel32.dll'}

    def allows_dll_directory(self, path):
        return False

    def select_output(self, path):
        from app.smoke.paths import normalized_absolute
        path = normalized_absolute(path)
        if self.output is not None or not path.is_relative_to(self.config.root_path/'wav') or path.suffix != '.wav':
            raise ValueError('single private output required')
        self.output = path

    def encode_synthetic(self):
        class Audio:
            def numel(self):return 1
        return self.watermarker.encode_batch([Audio()], sample_rate=24000)


@contextmanager
def synthetic_scope(root, *, approval=None):
    """Only the existing guarded Fake calls this; not real execution authority."""
    from app.smoke.paths import normalized_absolute
    from app.smoke.tts_entry_assets import retain_items
    from app.services.personal_local_trial import canonical
    import hashlib
    root = normalized_absolute(root)
    fixture = normalized_absolute(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])
    if root == fixture or not root.is_relative_to(fixture):raise ValueError('synthetic root required')
    envelope = (root/ENVELOPE).read_bytes()
    value = json.loads(envelope)
    config = PersonalLocalRealTrialConfig.from_bytes(canonical(value['config']))
    if (value['purpose'] not in {'synthetic-only','issued-personal-local'} or config.mode != 'synthetic' or config.root_path != root
            or type(value['expires']) not in (int, float) or not time.monotonic() < value['expires']):
        raise ValueError('synthetic entry refused')
    if value['purpose']=='issued-personal-local':
        from app.services.personal_local_authority import TrialExecutionApproval
        if (type(approval) is not TrialExecutionApproval or not approval.admitted()
                or approval.config.to_bytes()!=config.to_bytes() or approval._state['nonce']!=value['nonce']):
            raise ValueError('authenticated child approval required')
    items = [dict(role=a.role,path=a.path,size=a.size,sha256=a.sha256,kind='raw') for a in config.assets]
    items.append(dict(role='plan',path=str(root/ENVELOPE),size=len(envelope),sha256=hashlib.sha256(envelope).hexdigest(),kind='raw'))
    inspect = None
    if config.layout == 'hf-v1':
        from app.services.personal_local_connection import inspect_layout, ConnectionRuntime
        inspect = lambda read_at: inspect_layout(config, read_at)
        runtime = ConnectionRuntime('synthetic', config.root)
        items += runtime.inputs()
    scope=(approval.verification_scope(lambda:False) if approval is not None else
        retain_items(items, inspect=inspect,
            directories=(() if config.layout != 'hf-v1' else runtime.directories()),
            os_dirs=(() if config.layout != 'hf-v1' else runtime.os_directories())))
    with scope as recheck:
        if config.layout == 'hf-v1':
            from app.services.personal_local_connection import ConnectionRuntime
            from app.smoke.personal_local_connection_entry import PersonalLocalConnectionPolicy
            policy = PersonalLocalConnectionPolicy.synthetic(config, ConnectionRuntime('synthetic', config.root), value['expires'])
        else:policy = PersonalLocalTrialPolicy(config, value['expires'])
        from app.smoke.stage_b_child import install_guard
        # NativeTestGuard intentionally preloads SDKs to seal constructors.
        # Synthetic child has no such dependency: remove warm module aliases
        # before installing the stricter import guard. Never permit them here.
        # The outer guard and its sealed constructors remain installed.
        for name in tuple(sys.modules):
            if not policy.allows_module(name):sys.modules.pop(name, None)
        install_guard(root, [root, REPO, Path(sys.base_prefix)], real=True,
            model_files=[Path(a.path) for a in config.assets],
            **({'connection_policy':policy} if config.layout == 'hf-v1' else {'local_trial_policy':policy}))
        try:
            recheck()
            from types import SimpleNamespace
            from app.services.personal_local_tts import bind_local_dependencies
            from app.smoke.tts_diagnostics import WATERMARK_MARKER
            class Tokenizer:pass
            class Watermarker:
                ready = True
                @staticmethod
                def _load_backend(**kwargs):return None if config.fault == 'watermark' else object()
                def encode_batch(self, audios, *, sample_rate):return audios
            def observed(event):
                if event != 'watermark_encoded':raise ValueError('unknown synthetic diagnostic')
                sys.stderr.write(WATERMARK_MARKER);sys.stderr.flush()
            bind_local_dependencies(SimpleNamespace(PretrainedTextTokenizer=Tokenizer),
                SimpleNamespace(SilentCipherWatermarker=Watermarker),
                Path(next(a.path for a in config.assets if a.role=='tokenizer')).parent,
                importer=lambda name: None, observe=observed)
            policy.watermarker = Watermarker()
            policy.watermarker._load_backend()
            yield policy
        finally:
            policy.active = False


def configure_and_run_synthetic(config, bindings):
    """Assembly probe uses synthetic modules, including run_worker injection.

    There is no dynamic module/engine selection from config or JSON. The real
    entry below denies before parsing; a future issuer requires separate B/C.
    """
    if type(config) is not PersonalLocalRealTrialConfig or config.mode != 'synthetic':
        raise ValueError('synthetic assembly required')
    if bindings.establish_isolation(config) is not True:
        raise ValueError('first trial isolation refused')
    from app.services.personal_local_tts import bind_local_dependencies
    from app.smoke.tts_real_entry import configure_and_run
    with bindings.dependency_scope(config):
        bind_local_dependencies(bindings.tokenizer, bindings.watermark, bindings.tokenizer_snapshot,
                                importer=bindings.importer, observe=bindings.observe)
        configure_and_run(bindings.worker, bindings.engine, bindings.streams)


def main(*arguments):
    from app.services.personal_local_authority import source_key,REAL,read_packet,child_accept
    source_key(REAL)  # CLOSED before parsing caller paths, stdio or real inputs.
    sys.stdin.reconfigure(encoding='utf-8',errors='strict')
    sys.stdout.reconfigure(encoding='utf-8',errors='strict')
    sys.stderr.reconfigure(encoding='utf-8',errors='replace')
    offer=read_packet(sys.stdin)
    def target(config,spec):
        if arguments!=('--personal-local-first-trial',config.root,str(config.root_path/ENVELOPE)):
            raise ValueError('fixed child arguments required')
    approval,body=child_accept(offer,sys.stdin,sys.stdout,validate_target=target)
    config,spec=approval.config,approval._state['spec']
    from app.smoke.personal_local_connection_entry import run_connection,ReviewedBindings
    from app.smoke.tts_diagnostics import WATERMARK_MARKER
    def observe(event):
        if event!='watermark_encoded':raise ValueError('unknown fixed diagnostic')
        sys.stderr.write(WATERMARK_MARKER);sys.stderr.flush()
    with approval.verification_scope(lambda:False):
        run_connection(config,spec,approval,ReviewedBindings(approval,config,spec,
            (sys.stdin,sys.stdout,sys.stderr),observe))
