"""合成 ctypes/kernel のみ。実 DLL、GPU、TTS、OS inventory は実行しない。"""
from contextlib import contextmanager
import importlib
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.smoke.tts_entry_policy import ProductReadPolicy
from app.smoke.tts_real_entry import canonical, RealTtsLaunch
from app.smoke.tts_runtime_dependencies import RuntimeLedger
from app.smoke.tts_runtime_trust import TrustedRuntimeEvidence
from app.smoke.tts_trusted_loader import (
    LOAD_FLAGS, TrustedLoaderAdapter, _Bootstrap, prepare_loader_bootstrap)


class Function:
    def __init__(self, result=17):
        self.result, self.calls = result, []
        self.argtypes = self.restype = None

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


class FakeKernel(SimpleNamespace):
    def __getitem__(self, name):
        return getattr(self, name)


class FakeCtypes(SimpleNamespace):
    def __init__(self):
        self.calls = []
        self.audit = lambda name: None
        self.kernel = FakeKernel(LoadLibraryExW=Function(51), SetErrorMode=Function(0))
        self.library = SimpleNamespace(ordinary=Function(31), GetProcAddress=Function())
        def load(kind, name, **kwargs):
            self.audit(name)
            self.calls.append((kind, name, kwargs))
            return self.library
        self.CDLL = lambda name, **kw: load('c', name, **kw)
        self.WinDLL = lambda name, **kw: load('w', name, **kw)
        self.cdll, self.windll = object(), object()
        self.c_wchar_p = self.c_void_p = self.c_ulong = self.c_uint = object


class TrustedLoaderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).absolute().parent.parent/'synthetic-schema6-loader'
        self.app = self.root/'package/app.dll'
        self.other = self.root/'package/extension.pyd'
        self.kernel_path = self.root/'Windows/System32/kernel32.dll'
        self.os_path = self.root/'Windows/System32/individual.dll'
        self.plan = dict(version=6, root=str(self.root), pin=str(self.root/'plan.json'),
            files=[dict(path=str(path), role='dll') for path in (self.app, self.other)])
        self.policy = ProductReadPolicy(canonical(self.plan))
        self.c = FakeCtypes()
        self.bootstrap = _Bootstrap(self.policy.plan_bytes, self.c, self.kernel_path, self.c.kernel)
        self.adapter = TrustedLoaderAdapter(self.policy, self.bootstrap)
        self.ledger = RuntimeLedger(frozenset({self.app, self.other}),
            frozenset({('dll', self.app.parent)}), (('app.dll', self.app),),
            ('windows-loader-context',), (), 'worker', (), self.root/'ledger.json',
            ('kernel32.dll', 'individual.dll'))
        # Synthetic already-validated evidence boundary. Full derivation from
        # borrowed readers/identities is independently covered by trust tests.
        self.evidence = object.__new__(TrustedRuntimeEvidence)
        for name, value in dict(ledger=self.ledger, profile='worker', record_bytes=b'synthetic',
            plan_bytes=self.policy.plan_bytes, os_bindings=(('kernel32.dll', self.kernel_path),
            ('individual.dll', self.os_path)), load_flags=LOAD_FLAGS,
            execution_argv=(), execution_cwd=self.root, execution_environment=()).items():
            object.__setattr__(self.evidence, name, value)
        self.authorized = True
        self.checks = 0
        self.auth_patch = patch.object(ProductReadPolicy, 'authorized', lambda _: self.authorized)
        self.auth_patch.start()
        self.addCleanup(self.auth_patch.stop)
        self.policy.bind_runtime(self.ledger, trusted_runtime=self.evidence)

    def recheck(self):
        self.checks += 1

    @contextmanager
    def active(self):
        with self.adapter.installed(), self.adapter.activate(self.evidence, recheck=self.recheck):
            yield

    def test_bare_and_absolute_delegate_only_exact_path_and_fixed_flags(self):
        with self.active():
            self.c.CDLL('app.dll')
            self.c.WinDLL(str(self.app), use_last_error=True)
            self.c.cdll['app.dll']
            self.c.windll.LoadLibrary('app.dll')
        self.assertEqual([name for _, name, _ in self.c.calls], [str(self.app)]*4)
        self.assertTrue(all(options['winmode'] == LOAD_FLAGS for _, _, options in self.c.calls))
        self.assertGreater(self.checks, 4)

    def test_os_name_and_path_are_individual_without_system32_allowlist(self):
        with self.active():
            self.c.CDLL('individual.dll')
            self.c.WinDLL(str(self.os_path))
            self.assertTrue(self.policy.allows_native(self.os_path))
            for name in ('missing.dll', str(self.os_path.with_name('missing.dll')),
                         str(self.app.parent/'undeclared.dll')):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    self.c.WinDLL(name)
        self.assertEqual([name for _, name, _ in self.c.calls], [str(self.os_path)]*2)

    def test_handle_flags_mode_arguments_and_conversion_objects_refused(self):
        with self.active():
            for name in (None, 0, 51, self.app, b'app.dll', 'app.dll\x00', '../app.dll'):
                with self.subTest(name=name), self.assertRaises(ValueError): self.c.CDLL(name)
            for kwargs in ({'handle': None}, {'handle': 51}, {'winmode': 0x800},
                           {'winmode': True}, {'mode': 1}, {'mode': False},
                           {'use_errno': 1}, {'use_last_error': object()}, {'arbitrary': True}):
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError): self.c.WinDLL('app.dll', **kwargs)
            with self.assertRaises(ValueError): self.c.CDLL('app.dll', 0)
        self.assertEqual(self.c.calls, [])

    def test_kernel_facade_signatures_do_not_change_prepared_pointer(self):
        signature = list(self.c.kernel.LoadLibraryExW.argtypes)
        with self.active():
            kernel = self.c.WinDLL('kernel32.dll', use_last_error=True)
            kernel.LoadLibraryExW.restype = 'synthetic-restype'
            kernel.LoadLibraryExW.argtypes = ['synthetic-types']
            self.assertEqual(kernel.LoadLibraryExW(str(self.app), None, LOAD_FLAGS), 51)
            self.assertTrue(hasattr(kernel, 'AddDllDirectory'))
            self.assertFalse(hasattr(kernel, 'GetProcAddress'))
            self.assertFalse(hasattr(kernel, '_handle'))
            with self.assertRaises(AttributeError): kernel.GetProcAddress
            self.assertEqual(kernel.SetErrorMode(1), 0)
            self.assertEqual(kernel.SetErrorMode(0), 0)
        self.assertEqual(self.c.kernel.LoadLibraryExW.argtypes, signature)
        self.assertIs(self.c.kernel.LoadLibraryExW.restype, object)
        self.assertEqual(self.c.calls, [])  # Facade never reacquires kernel32.

    def test_kernel_fallback_arbitrary_loader_and_wrong_call_shape_refused(self):
        with self.active():
            kernel = self.c.windll.kernel32
            for args in (('app.dll', None, LOAD_FLAGS), (str(self.app), 0, LOAD_FLAGS),
                         (str(self.app), None, 0x800), (str(self.os_path), None, LOAD_FLAGS),
                         (str(self.app), None, True), (None, None, LOAD_FLAGS)):
                with self.subTest(args=args), self.assertRaises(ValueError): kernel.LoadLibraryExW(*args)
            with self.assertRaises(ValueError): kernel.LoadLibraryExW(str(self.app), None, LOAD_FLAGS, extra=True)
            for call in (lambda: kernel.LoadLibraryW(str(self.app)),
                         lambda: kernel.AddDllDirectory(str(self.app.parent)),
                         lambda: kernel.SetErrorMode(0x8003),
                         lambda: kernel[17],
                         lambda: self.c.CDLL('app.dll').GetProcAddress):
                with self.assertRaises(ValueError): call()
        self.assertEqual(self.c.kernel.LoadLibraryExW.calls, [])

    def test_inactive_revoked_and_expired_cached_calls_fail_closed(self):
        original = self.c.CDLL
        with self.adapter.installed():
            factory = self.c.CDLL
            with self.assertRaises(ValueError): factory('app.dll')
            with self.adapter.activate(self.evidence, recheck=self.recheck):
                kernel_function = self.c.WinDLL('kernel32').LoadLibraryExW
                library_function = self.c.CDLL('app.dll').ordinary
                self.assertEqual(library_function(), 31)
                self.authorized = False
                with self.assertRaises(ValueError): library_function()
                self.authorized = True
            for call in (lambda: factory('app.dll'), library_function,
                         lambda: kernel_function(str(self.app), None, LOAD_FLAGS)):
                with self.assertRaises(ValueError): call()
            with self.adapter.activate(self.evidence, recheck=self.recheck):
                with self.assertRaises(ValueError): library_function()
                with self.assertRaises(ValueError): kernel_function(str(self.app), None, LOAD_FLAGS)
                self.policy.unbind_runtime()
                with self.assertRaises(ValueError): self.c.CDLL('app.dll')
        self.assertIs(self.c.CDLL, original)

    def test_audit_only_allows_exact_current_thread_delegation(self):
        self.c.audit = lambda name: self.assertTrue(self.policy.allows_ctypes_load(name))
        with self.active():
            self.assertFalse(self.policy.allows_ctypes_load(str(self.app)))
            self.c.CDLL('app.dll')
            self.assertFalse(self.policy.allows_ctypes_load(str(self.app)))
            self.assertTrue(self.policy.allows_dll_directory(str(self.app.parent)))
            self.assertFalse(self.policy.allows_dll_directory(str(self.os_path.parent)))
        self.assertFalse(self.policy.allows_dll_directory(str(self.app.parent)))

    def test_live_recheck_failure_restores_all_ctypes_attributes(self):
        originals = {name: getattr(self.c, name) for name in ('CDLL', 'WinDLL', 'cdll', 'windll')}
        def changed(): raise ValueError('synthetic custody revoked')
        with self.assertRaises(ValueError):
            with self.adapter.installed(), self.adapter.activate(self.evidence, recheck=changed):
                self.fail('revoked custody reached body')
        for name, original in originals.items(): self.assertIs(getattr(self.c, name), original)
        self.assertEqual(self.c.calls, [])

    def test_partial_install_failure_restores_preceding_patches(self):
        class Partial(FakeCtypes):
            fail_once = False
            def __setattr__(self, key, value):
                if key == 'windll' and self.fail_once:
                    object.__setattr__(self, 'fail_once', False)
                    raise RuntimeError('synthetic partial assignment')
                super().__setattr__(key, value)
        partial = Partial()
        originals = {name: getattr(partial, name) for name in ('CDLL', 'WinDLL', 'cdll', 'windll')}
        self.bootstrap.ctypes = partial
        partial.fail_once = True
        with self.assertRaises(RuntimeError):
            with self.adapter.installed(): self.fail('partial install reached body')
        for name, original in originals.items(): self.assertIs(getattr(partial, name), original)

    def test_schema6_needs_worker_evidence_and_ordinary_schema_keeps_unknown_refusal(self):
        policy = ProductReadPolicy(self.policy.plan_bytes)
        self.assertFalse(policy.allows_native(self.app))
        with self.assertRaises(ValueError): policy.bind_runtime(self.ledger)
        with self.assertRaises(ValueError): self.ledger.require_closed()
        old = dict(self.plan, version=5)
        old_policy = ProductReadPolicy(canonical(old))
        with self.assertRaises(ValueError): old_policy.bind_runtime(self.ledger)
        with self.assertRaises(ValueError): old_policy.bind_runtime(self.ledger, trusted_runtime=self.evidence)
        with self.assertRaises(ValueError):
            policy.bind_runtime(self.ledger, trusted_runtime=SimpleNamespace(ledger=self.ledger))

    def test_independently_validated_synthetic_record_connects_to_adapter(self):
        from tests.test_tts_runtime_trust import SyntheticTrustedRuntime
        fixture = SyntheticTrustedRuntime()
        evidence = fixture.validate('worker')
        policy = ProductReadPolicy(fixture.plan_bytes)
        c = FakeCtypes()
        bootstrap = _Bootstrap(fixture.plan_bytes, c, fixture.os_path, c.kernel)
        adapter = TrustedLoaderAdapter(policy, bootstrap)
        policy.bind_runtime(evidence.ledger, trusted_runtime=evidence)
        with adapter.installed(), adapter.activate(evidence, recheck=self.recheck):
            c.CDLL('synthetic.dll')
            c.WinDLL('kernel32.dll').LoadLibraryExW(str(fixture.dll), None, LOAD_FLAGS)
        policy.unbind_runtime()
        self.assertEqual(c.calls[0][1], str(fixture.dll))
        self.assertIn('windows-loader-context', evidence.ledger.unknown)

    def test_guard_closes_raw_ctypes_loader_environment_and_loader_symbols(self):
        from app.smoke import stage_b_child
        from app.smoke.stage_b_diagnostics import GuardRefusal
        hooks = []
        with patch.object(sys, 'meta_path', list(sys.meta_path)), patch.object(sys, 'addaudithook', hooks.append), \
                patch('app.smoke.stage_b_imports.mask_openai_availability'):
            stage_b_child.install_guard(self.root, [self.root], real=True, product_policy=self.policy)
        audit = hooks[0]
        with self.active():
            with self.assertRaises(GuardRefusal): audit('ctypes.dlopen', (str(self.app),))
            self.c.audit = lambda name: audit('ctypes.dlopen', (name,))
            self.c.WinDLL('app.dll')
            for event, args in [('ctypes.dlsym', (None, 'LoadLibraryExW')),
                                ('ctypes.dlsym', (None, 'GetProcAddress')),
                                ('ctypes.dlsym/handle', (None, 17)),
                                ('os.putenv', ('PATH', str(self.app.parent))),
                                ('os.unsetenv', ('PATH',))]:
                with self.subTest(event=event), self.assertRaises(GuardRefusal): audit(event, args)


class LoaderBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).absolute().parent.parent/'synthetic-schema6-bootstrap'
        self.system = self.root/'Windows'
        self.plan = dict(version=6, environment={'SystemRoot': str(self.system), 'WINDIR': str(self.system)})
        self.c = FakeCtypes()
        self.calls = []
        self.original = self.c.WinDLL
        def load(name, **kwargs):
            self.calls.append((name, kwargs))
            return self.c.kernel
        self.c.WinDLL = load

    @contextmanager
    def patched(self, importer):
        # No real ctypes object or kernel call is used, including on Windows.
        with patch.dict(sys.modules, {'ctypes': self.c}), \
                patch.dict(os.environ, self.plan['environment']), \
                patch.object(RealTtsLaunch, 'admitted', lambda _: True), \
                patch.object(importlib, 'import_module', importer):
            previous = sys.modules.pop('app.smoke.paths', None)
            try: yield
            finally:
                if previous is not None: sys.modules['app.smoke.paths'] = previous

    def test_only_fixed_kernel_and_paths_bootstrap_are_prepared(self):
        before = self.c.WinDLL
        def paths(name):
            self.assertEqual(name, 'app.smoke.paths')
            kernel = self.c.WinDLL('kernel32', use_last_error=True)
            with self.assertRaises(ValueError): self.c.WinDLL('application.dll')
            return SimpleNamespace(_kernel32=kernel)
        with self.patched(paths):
            result = prepare_loader_bootstrap(canonical(self.plan))
        self.assertIs(self.c.WinDLL, before)
        self.assertEqual(self.calls, [(str(self.system/'System32/kernel32.dll'),
                                     {'use_last_error': True, 'winmode': 0x800})])
        self.assertEqual(result.kernel_path, self.system/'System32/kernel32.dll')
        self.assertEqual(self.c.kernel.LoadLibraryExW.calls, [])

    def test_paths_partial_bootstrap_failure_restores_ctypes(self):
        before = self.c.WinDLL
        def failed(name):
            self.assertIs(self.c.WinDLL('kernel32', use_last_error=True), self.c.kernel)
            raise ImportError('synthetic paths import failure')
        with self.patched(failed), self.assertRaises(ImportError):
            prepare_loader_bootstrap(canonical(self.plan))
        self.assertIs(self.c.WinDLL, before)
        self.assertEqual(self.c.kernel.LoadLibraryExW.calls, [])

    def test_private_pointer_lookup_is_not_cached_on_paths_kernel(self):
        functions = dict(LoadLibraryExW=Function(), SetErrorMode=Function())
        class NonCachingKernel:
            def __getitem__(self, name):
                return functions[name]
        kernel = NonCachingKernel()
        self.c.kernel = kernel
        with self.patched(lambda name: SimpleNamespace(_kernel32=self.c.WinDLL('kernel32', use_last_error=True))):
            bootstrap = prepare_loader_bootstrap(canonical(self.plan))
        self.assertIs(bootstrap.load, functions['LoadLibraryExW'])
        self.assertFalse(hasattr(kernel, 'LoadLibraryExW'))
        self.assertEqual(functions['LoadLibraryExW'].calls, [])

    def test_closed_source_or_environment_mismatch_never_prepares_kernel(self):
        with self.patched(lambda name: self.fail('paths bootstrap reached')):
            with patch.object(RealTtsLaunch, 'admitted', lambda _: False), self.assertRaises(ValueError):
                prepare_loader_bootstrap(canonical(self.plan))
            with patch.dict(os.environ, {'SystemRoot': str(self.system/'different')}), self.assertRaises(ValueError):
                prepare_loader_bootstrap(canonical(self.plan))
        self.assertEqual(self.calls, [])
