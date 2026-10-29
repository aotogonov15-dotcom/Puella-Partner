"""Schema 6 の限定 ctypes adapter。native 内部の loader を証明しない。

import 自体は ctypes/OS bootstrap を実行しない。固定 kernel32 の準備は
source/process admission 後・guard 前、アプリ DLL は独立保持検証後だけ。
HMODULE の新しい owner や FreeLibrary cleanup は導入しない。
"""
from contextlib import contextmanager
import json
from pathlib import Path
import re


LOAD_FLAGS = 0x1100  # LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | DEFAULT_DIRS
_BLOCKED = frozenset({'loadlibrarya', 'loadlibraryw', 'loadlibraryexa',
    'loadlibraryexw', 'loadpackagedlibrary', 'getprocaddress', 'ldrloaddll',
    'ldrgetprocedureaddress', 'setdlldirectorya', 'setdlldirectoryw',
    'adddlldirectory', 'removedlldirectory', 'setdefaultdlldirectories'})


def _refuse():
    raise ValueError('trusted loader request refused')


class _Bootstrap:
    """Private prepared pointers; never exposed by the kernel32 facade."""
    def __init__(self, plan_bytes, ctypes_module, kernel_path, kernel):
        import threading
        self.plan_bytes = plan_bytes
        self.ctypes = ctypes_module
        self.kernel_path = kernel_path
        self.cdll, self.windll = ctypes_module.CDLL, ctypes_module.WinDLL
        # CDLL.__getitem__ resolves a fresh function without caching it on the
        # kernel object also used by paths.py. Attribute lookup would publish a
        # cached raw loader pointer through paths._kernel32 after the guard.
        self.load = kernel['LoadLibraryExW']
        self.load.argtypes = [ctypes_module.c_wchar_p, ctypes_module.c_void_p,
                              ctypes_module.c_ulong]
        self.load.restype = ctypes_module.c_void_p
        self.error_mode = kernel['SetErrorMode']
        self.error_mode.argtypes = [ctypes_module.c_uint]
        self.error_mode.restype = ctypes_module.c_uint
        self.local = threading.local()


def prepare_loader_bootstrap(plan_bytes):
    """Fixed SystemRoot/System32/kernel32 only; no application DLL is loaded.

    The entry must first verify its exact process and fresh source admission.
    paths.py's existing bare bootstrap is redirected solely to this same fixed
    kernel32 object, then the original ctypes attribute is restored on failure.
    """
    import importlib
    import os
    import sys
    from app.smoke.tts_real_entry import RealTtsLaunch, canonical
    from app.smoke.tts_source_pin import lexical_path
    if type(plan_bytes) is not bytes:
        _refuse()
    plan = json.loads(plan_bytes)
    if (plan.get('version') != 6 or canonical(plan) != plan_bytes
            or not RealTtsLaunch(plan_bytes).admitted() or os.name != 'nt'):
        _refuse()
    system = lexical_path(plan['environment']['SystemRoot'], min_parts=2)
    if (Path(plan['environment']['WINDIR']) != system
            or os.environ.get('SystemRoot') != str(system)
            or os.environ.get('WINDIR') != str(system)
            or 'app.smoke.paths' in sys.modules):
        _refuse()
    kernel_path = lexical_path(system / 'System32/kernel32.dll')
    import ctypes
    original = ctypes.WinDLL
    kernel = original(str(kernel_path), use_last_error=True, winmode=0x800)
    bootstrap = _Bootstrap(plan_bytes, ctypes, kernel_path, kernel)
    def fixed_paths_kernel(name, *args, **kwargs):
        if type(name) is not str or name != 'kernel32' or args or kwargs != {'use_last_error': True}:
            _refuse()
        return kernel
    try:
        ctypes.WinDLL = fixed_paths_kernel
        paths = importlib.import_module('app.smoke.paths')
        if paths._kernel32 is not kernel:
            _refuse()
    finally:
        ctypes.WinDLL = original
    return bootstrap


class _Function:
    """Torch may assign ctypes signatures; those never reach the real pointer."""
    __slots__ = ('_adapter', '_name', '_generation', 'argtypes', 'restype')
    def __init__(self, adapter, name):
        self._adapter, self._name = adapter, name
        self._generation = adapter._generation
        self.argtypes = self.restype = None

    def __call__(self, *args, **kwargs):
        self._adapter._check(self._generation)
        if kwargs:
            _refuse()
        if self._name == 'LoadLibraryExW':
            if (len(args) != 3 or args[1] is not None or type(args[2]) is not int
                    or args[2] != LOAD_FLAGS):
                _refuse()
            from app.smoke.tts_source_pin import lexical_path
            if type(args[0]) is not str:
                _refuse()
            path = lexical_path(args[0])
            # This Torch-specific direct call is limited to application DLLs.
            if path not in dict(self._adapter._evidence.ledger.bindings).values():
                _refuse()
            return self._adapter._bootstrap.load(str(path), None, LOAD_FLAGS)
        if self._name == 'SetErrorMode':
            if len(args) != 1 or type(args[0]) is not int:
                _refuse()
            if args[0] != 1 and args[0] not in self._adapter._error_modes:
                _refuse()
            previous = self._adapter._bootstrap.error_mode(args[0])
            if type(previous) is not int:
                _refuse()
            self._adapter._error_modes.add(previous)
            return previous
        # LoadLibraryW exists for signature assignment; its fallback is closed.
        # AddDllDirectory supports hasattr only; os.add_dll_directory is guarded.
        _refuse()


class _KernelFacade:
    __slots__ = ('_functions',)
    def __init__(self, adapter):
        self._functions = {name: _Function(adapter, name) for name in
            ('LoadLibraryExW', 'LoadLibraryW', 'AddDllDirectory', 'SetErrorMode')}

    def __getattr__(self, name):
        if name not in self._functions:
            raise AttributeError(name)
        return self._functions[name]

    def __getitem__(self, name):
        return getattr(self, name) if type(name) is str else _refuse()


class _Library:
    """Do not expose the original DLL object's pointer lookup entry points."""
    __slots__ = ('_adapter', '_library', '_generation')
    def __init__(self, adapter, library):
        self._adapter, self._library = adapter, library
        self._generation = adapter._generation

    def __getattr__(self, name):
        self._adapter._check(self._generation)
        if (type(name) is not str or name.startswith('_')
                or name.lower() in _BLOCKED):
            _refuse()
        function = getattr(self._library, name)
        return _LibraryFunction(self._adapter, function, self._generation)

    def __getitem__(self, name):
        return getattr(self, name) if type(name) is str else _refuse()


class _LibraryFunction:
    __slots__ = ('_adapter', '_function', '_generation', 'argtypes', 'restype')
    def __init__(self, adapter, function, generation):
        self._adapter, self._function, self._generation = adapter, function, generation
        self.argtypes = getattr(function, 'argtypes', None)
        self.restype = getattr(function, 'restype', None)

    def __call__(self, *args, **kwargs):
        self._adapter._check(self._generation)
        # Ordinary declared-library symbols retain ctypes signature behaviour.
        self._function.argtypes, self._function.restype = self.argtypes, self.restype
        return self._function(*args, **kwargs)


class _LibraryLoader:
    def __init__(self, constructor):
        self._constructor = constructor

    def __getattr__(self, name):
        if type(name) is not str or name.startswith('_'):
            raise AttributeError(name)
        return self._constructor(name)

    def __getitem__(self, name):
        return self._constructor(name)

    def LoadLibrary(self, name):
        return self._constructor(name)


class TrustedLoaderAdapter:
    def __init__(self, policy, bootstrap):
        from app.smoke.tts_entry_policy import ProductReadPolicy
        if (type(policy) is not ProductReadPolicy or type(bootstrap) is not _Bootstrap
                or policy.plan.get('version') != 6 or policy.plan_bytes != bootstrap.plan_bytes):
            _refuse()
        self._policy, self._bootstrap = policy, bootstrap
        self._evidence = self._recheck = None
        self._installed = False
        self._generation = 0
        self._error_modes = set()
        policy.attach_loader_adapter(self)

    def _check(self, generation=None):
        if (not self._installed or self._evidence is None or self._recheck is None
                or generation is not None and generation != self._generation
                or not self._policy.authorized()
                or self._policy.trusted_runtime is not self._evidence):
            _refuse()
        self._evidence.validate_binding(self._policy.plan_bytes, self._evidence.ledger)
        self._recheck()

    def _resolve(self, name):
        from app.smoke.tts_source_pin import lexical_path
        if type(name) is not str or not name or '\x00' in name:
            _refuse()
        if re.fullmatch(r'[A-Za-z0-9_+.-]+(?:\.dll)?', name, re.I) and '..' not in name:
            # Only kernel32's conventional suffix-free token is accepted.
            key = name + '.dll' if name.lower() == 'kernel32' else name
            return self._evidence.resolve_dll(key)
        path = lexical_path(name)
        if not self._evidence.allows_native(path):
            _refuse()
        return path

    def _constructor(self, convention, name, *args, **kwargs):
        self._check()
        # Accept ctypes' ordinary defaults only; no borrowed handle adoption,
        # positional ambiguity, conversion objects or caller-selected flags.
        allowed = {'mode', 'handle', 'use_errno', 'use_last_error', 'winmode'}
        if args or set(kwargs) - allowed:
            _refuse()
        if ('handle' in kwargs or 'mode' in kwargs and
                (type(kwargs['mode']) is not int or kwargs['mode'] != 0)
                or 'winmode' in kwargs and
                (type(kwargs['winmode']) is not int or kwargs['winmode'] != LOAD_FLAGS)
                or any(type(kwargs[key]) is not bool for key in
                       ('use_errno', 'use_last_error') if key in kwargs)):
            _refuse()
        path = self._resolve(name)
        if path == self._bootstrap.kernel_path:
            return _KernelFacade(self)
        delegated = {key: kwargs[key] for key in ('use_errno', 'use_last_error') if key in kwargs}
        delegated['winmode'] = LOAD_FLAGS
        local = self._bootstrap.local
        if getattr(local, 'path', None) is not None:
            _refuse()
        local.path = path
        try:
            constructor = self._bootstrap.cdll if convention == 'c' else self._bootstrap.windll
            return _Library(self, constructor(str(path), **delegated))
        finally:
            local.path = None

    def allows_audit_load(self, value):
        try:
            self._check()
            from app.smoke.tts_source_pin import lexical_path
            return (type(value) is str and getattr(self._bootstrap.local, 'path', None)
                    == lexical_path(value))
        except (TypeError, ValueError):
            return False

    def allows_dll_directory(self, value):
        try:
            self._check()
            from app.smoke.tts_source_pin import lexical_path
            return ('dll', lexical_path(value)) in self._evidence.ledger.searches
        except (TypeError, ValueError):
            return False

    @contextmanager
    def installed(self):
        if self._installed:
            _refuse()
        c = self._bootstrap.ctypes
        saved = {name: getattr(c, name) for name in ('CDLL', 'WinDLL', 'cdll', 'windll')}
        def cdll(name, *args, **kwargs):
            return self._constructor('c', name, *args, **kwargs)
        def windll(name, *args, **kwargs):
            return self._constructor('w', name, *args, **kwargs)
        try:
            c.CDLL, c.WinDLL = cdll, windll
            c.cdll, c.windll = _LibraryLoader(cdll), _LibraryLoader(windll)
            self._installed = True
            yield self
        finally:
            self._evidence = self._recheck = None
            self._generation += 1
            self._installed = False
            for name, value in saved.items():
                setattr(c, name, value)

    @contextmanager
    def activate(self, evidence, *, recheck):
        from app.smoke.tts_runtime_trust import TrustedRuntimeEvidence
        if (not self._installed or self._evidence is not None
                or type(evidence) is not TrustedRuntimeEvidence or not callable(recheck)):
            _refuse()
        evidence.validate_binding(self._policy.plan_bytes, evidence.ledger)
        if (evidence.load_flags != LOAD_FLAGS or evidence.profile != 'worker'
                or dict(evidence.os_bindings).get('kernel32.dll') != self._bootstrap.kernel_path):
            _refuse()
        self._generation += 1
        self._evidence, self._recheck = evidence, recheck
        try:
            self._check()
            yield self
        finally:
            self._evidence = self._recheck = None
            self._generation += 1
            self._error_modes.clear()
