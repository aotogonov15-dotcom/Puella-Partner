"""Dormant real assembly and fixture-only execution of its connection contract."""
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import sys
import time

from app.services.personal_local_connection import ConnectionRuntime, TrialApprovalSpec, IMPORTS, require_real_authorization
from app.services.personal_local_trial import PersonalLocalRealTrialLaunch, canonical
from app.smoke.stage_b_assets import PUBLIC_ASSETS

REPO = Path(__file__).resolve().parents[2]


def resolve_runtime(config, runtime, witness):
    if type(runtime) is not ConnectionRuntime:raise ValueError('exact connection runtime required')
    recipe = runtime.resolve(config)
    expected = {k:recipe[k] for k in ('command','cwd','upstream','site','stdlib','dlls','version','abi')}
    if canonical(witness) != canonical(expected):raise ValueError('runtime witness mismatch')
    return recipe


class PersonalLocalConnectionPolicy:
    """Family trust for a reviewed runtime; not the old per-file bounded policy."""
    def __init__(self, *args, **kwargs):raise ValueError('connection policy authority required')

    @classmethod
    def synthetic(cls, config, runtime, expires):
        if type(runtime) is not ConnectionRuntime:raise ValueError('exact runtime required')
        config.validate();runtime.validate()
        if (runtime.scope != 'synthetic'
                or config.mode != 'synthetic' or config.layout != 'hf-v1'
                or runtime.fixture != config.root):raise ValueError('synthetic policy target refused')
        return cls._build(config,runtime,expires)

    @classmethod
    def _build(cls,config,runtime,expires):
        import math
        if type(expires) not in (int,float) or not math.isfinite(expires) or time.monotonic() >= expires:
            raise ValueError('current policy time required')
        result = object.__new__(cls)
        result.config, result.runtime, result.expires, result.active = config, runtime, expires, True
        result.output = None
        result.recipe = runtime.resolve(config)
        # The fixed Fake runs on the approved test interpreter, not the dummy
        # fixture python.exe. This allowance never exists in a reviewed runtime.
        result.fixture_stdlib = Path(sys.base_prefix) if runtime.scope == 'synthetic' else None
        result.inputs = frozenset(Path(a.path) for a in config.assets) | {config.root_path/'.personal-local-first-trial.json'}
        return result

    @classmethod
    def reviewed(cls, config, spec, authorization):
        require_real_authorization(authorization)  # No real policy factory until C authority exists.
        if (not authorization.matches(config,spec) or authorization._state['role']!='child'
                or not authorization.lease_current()):raise ValueError('exact child policy target required')
        if type(spec) is not TrialApprovalSpec or spec.runtime.scope != 'reviewed':raise ValueError('reviewed spec required')
        spec.validate_for(config,time.monotonic())
        return cls._build(config,spec.runtime,spec.not_after)

    def authorized(self):
        return self.active and time.monotonic() < self.expires

    def in_scratch(self, path):
        path = Path(path)
        return any(path == self.config.root_path/p or path.is_relative_to(self.config.root_path/p)
                   for p in ('tmp','cache/torch','cache/numba'))

    def allows_module(self, name):
        return self.authorized() and name.split('.')[0] in (IMPORTS | sys.stdlib_module_names |
            set(sys.builtin_module_names) | {'app','scripts','__main__','native_test_guard','native_boundary_proof'})

    def _runtime_read(self, path):
        if '..' in path.parts:return False
        if self.runtime.scope == 'synthetic' and path.is_relative_to(self.fixture_stdlib):return True
        stdlib, site, upstream = (Path(self.recipe[k]) for k in ('stdlib','site','upstream'))
        if path.is_relative_to(stdlib):return True
        if path.is_relative_to(upstream):return path.suffix in {'.py','.pyc'}
        if path.is_relative_to(REPO/'app') or path.is_relative_to(REPO/'scripts'):
            return path.suffix in {'.py','.pyc'}
        if path.is_relative_to(site):
            parts = path.relative_to(site).parts
            head = parts[0]
            if head in IMPORTS:return True
            if len(parts) == 1 and any(head == name+suffix for name in IMPORTS
                    for suffix in ('.py','.pyc','.pyd','.cp310-win_amd64.pyd','.abi3.pyd')):return True
            if len(parts) == 2 and head == '__pycache__' and any(
                    parts[1] == name+'.cpython-310.pyc' for name in IMPORTS):return True
            # Fixed runtime families' installed metadata. Versions/ABI are
            # recorded in approval data; package file replacement isn't pinned.
            distributions = IMPORTS | {'pyyaml','pillow','scikit_learn','python_dateutil','descript_audiotools'}
            if head.endswith('.dist-info') and head.rsplit('-',1)[0].split('-')[0].replace('-','_').lower() in {n.lower() for n in distributions}:
                return path.name in {'METADATA','WHEEL','entry_points.txt','top_level.txt'}
        return path.suffix.lower() == '.dll' and any(path.parent == Path(p) for p in self.recipe['dlls'])

    def allows_open(self, path, *, reading, writing):
        if not self.authorized() or '..' in path.parts:return False
        if writing and not self.allows_write(path):return False
        return not reading or path in self.inputs or path == self.output or self.in_scratch(path) or self._runtime_read(path)

    def allows_write(self, path):
        if not self.authorized() or '..' in path.parts:return False
        return (path == self.output or self.output is not None and path == self.output.parent
                or path == self.config.root_path/'wav' or self.in_scratch(path))

    def allows_directory(self, path):
        if not self.authorized() or '..' in path.parts:return False
        roots = (Path(self.recipe[k]) for k in ('stdlib','site','upstream'))
        return (self.in_scratch(path) or path in {self.config.root_path,self.config.root_path/'wav'}
            or path == self.output or self.output is not None and path == self.output.parent
            or any(path == p or path.is_relative_to(p) for p in roots)
            or any(path == p.parent or path in p.parents for p in self.inputs)
            or any(path == p or p.is_relative_to(path) or path.is_relative_to(p) for p in (REPO/'app',REPO/'scripts')))

    def allows_native(self, path):
        path = Path(path)
        return self.authorized() and path.suffix.lower() in {'.pyd','.dll'} and self._runtime_read(path)

    def allows_ctypes_load(self, path):
        if not self.authorized():return False
        if str(path).lower() in {'kernel32','kernel32.dll'}:return True
        path = Path(path)
        return path.is_absolute() and self.allows_native(path)

    def allows_dll_directory(self, path):
        return self.authorized() and str(path) in self.recipe['dlls']

    def select_output(self, path):
        from app.smoke.paths import normalized_absolute
        path = normalized_absolute(path)
        if self.output is not None or not path.is_relative_to(self.config.root_path/'wav') or path.suffix != '.wav':
            raise ValueError('single connection output required')
        self.output = path

    def encode_synthetic(self):
        class Audio:
            def numel(self):return 1
        return self.watermarker.encode_batch([Audio()],sample_rate=24000)


def run_connection(config, spec, authority, bindings):
    """Same fixed assembly for synthetic modules; real authority remains CLOSED."""
    if type(spec) is not TrialApprovalSpec:raise ValueError('exact approval spec required')
    if type(spec.runtime) is not ConnectionRuntime:raise ValueError('exact approval runtime required')
    if spec.runtime.scope == 'reviewed':require_real_authorization(authority)
    from app.services.personal_local_authority import TrialExecutionApproval
    accepted=(type(authority) is PersonalLocalRealTrialLaunch or
              type(authority) is TrialExecutionApproval and authority._state['role']=='child')
    if (not accepted or not authority.lease_current()
            or authority.config.to_bytes() != config.to_bytes()):raise ValueError('live fixture authority required')
    if type(authority) is TrialExecutionApproval and not authority.matches(config,spec):
        raise ValueError('entry approval target mismatch')
    with authority._lock:
        if authority._state.get('entry_attempted'):raise ValueError('entry attempt consumed')
        authority._state['entry_attempted'] = True
    try:
        return _run_connection(config,spec,authority,bindings)
    except BaseException:
        authority.revoke()
        raise


def _run_connection(config,spec,authority,bindings):
    spec.validate_for(config, bindings.clock())
    recipe = resolve_runtime(config, spec.runtime, bindings.runtime_witness())
    from app.smoke.tts_entry_assets import retain_items
    with retain_items(spec.runtime.inputs(), directories=(*spec.runtime.directories(),config.root_path/'worker'),
                      os_dirs=spec.runtime.os_directories(),
                      cancelled=lambda:not authority.lease_current()), bindings.path_scope(recipe):
        policy = (PersonalLocalConnectionPolicy.synthetic(config,spec.runtime,authority._state['expires'])
                  if spec.runtime.scope == 'synthetic' else PersonalLocalConnectionPolicy.reviewed(config,spec,authority))
        bindings.install_policy(policy)
        try:
            with bindings.dll_scope(recipe):
                _assemble(config,authority,bindings)
        finally:policy.active=False


def _assemble(config,authority,bindings):
    # Never accept module names/engines from JSON. Required dependencies
    # bind before run_worker enters the existing immutable Session protocol.
    tokenizer = bindings.import_module('irodori_tts.tokenizer')
    watermark = bindings.import_module('irodori_tts.watermark')
    worker = bindings.import_module('irodori_tts.local_worker')
    engine = bindings.import_module('irodori_tts.voice_engine')
    from app.services.personal_local_tts import bind_local_dependencies
    from app.smoke.tts_real_entry import configure_and_run
    snapshot = config.root_path/'cache/hf/hub'/next(a.relative.parent for a in PUBLIC_ASSETS if a.role=='tokenizer')
    bind_local_dependencies(tokenizer,watermark,snapshot,importer=bindings.import_module,observe=bindings.observe)
    if not authority.lease_current():raise ValueError('connection authority expired')
    configure_and_run(worker,engine.VoiceEngine,bindings.streams)


class ReviewedBindings:
    """No public real importer/loader can be obtained from config or a Fake."""
    def __init__(self, authorization, config=None, spec=None, streams=None, observe=None):
        require_real_authorization(authorization)
        if (authorization._state['role']!='child' or not authorization.lease_current()
                or not authorization.matches(config,spec)):raise ValueError('child lease authority required')
        self._authorization = authorization
        self.config, self.spec, self.streams, self.observe = config, spec, streams, observe
        spec.validate_for(config,time.monotonic())

    def _current(self):
        require_real_authorization(self._authorization)
        if (self._authorization._state['role']!='child' or not self._authorization.lease_current()
                or not self._authorization.matches(self.config,self.spec)):raise ValueError('child lease is not current')

    def clock(self):
        self._current()
        return time.monotonic()

    def runtime_witness(self):
        self._current()
        recipe=self.spec.runtime.resolve(self.config)
        return {k:recipe[k] for k in ('command','cwd','upstream','site','stdlib','dlls','version','abi')}

    def install_policy(self,policy):
        self._current()
        if (type(policy) is not PersonalLocalConnectionPolicy or policy.config!=self.config
                or policy.runtime!=self.spec.runtime or policy.expires!=self.spec.not_after
                or not policy.authorized()):raise ValueError('exact child policy required')
        from app.smoke.stage_b_child import install_guard
        recipe=policy.recipe
        install_guard(self.config.root_path,[self.config.root_path,REPO,*map(Path,
            (recipe['stdlib'],recipe['upstream'],recipe['site'],*recipe['dlls']))],real=True,
            model_files=[Path(a.path) for a in self.config.assets],connection_policy=policy)

    @contextmanager
    def path_scope(self, recipe):
        self._current()
        old = sys.path[:]
        sys.path[:] = [str(REPO), recipe['upstream'], recipe['site'], recipe['stdlib'], str(Path(recipe['stdlib'])/'Lib'),
                       str(Path(recipe['stdlib'])/'DLLs')]
        try:yield
        finally:sys.path[:] = old

    @contextmanager
    def dll_scope(self, recipe):
        self._current()
        with ExitStack() as stack:
            for path in recipe['dlls']:stack.enter_context(os.add_dll_directory(path))
            yield

    def import_module(self, name):
        self._current()
        if name.split('.')[0] not in IMPORTS:raise ValueError('fixed dependency required')
        import importlib
        return importlib.import_module(name)
