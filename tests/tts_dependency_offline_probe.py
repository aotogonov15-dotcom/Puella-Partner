"""Pure review/guard-event probes, separate from Native/Qt integration.

Run with -I -S -B and a fresh evidence directory. Uses the existing guard before
application imports; no pytest runner/conftest/Qt, native worker, API or private data.
"""
import os
from pathlib import Path
import sys


def main():
    repo = Path(__file__).resolve().parents[1]
    root = Path(sys.argv[1]).absolute()
    if not root.is_relative_to(repo/'outputs') or root.exists():
        raise ValueError('fresh offline evidence directory required')
    root.mkdir()
    fixtures = root/'fixtures'
    fixtures.mkdir()
    os.environ.update(PUELLA_NATIVE_TEST_ROOT=str(root), PUELLA_NATIVE_FIXTURE_ROOT=str(fixtures))
    sys.path.insert(0, str(repo/'scripts'))
    from native_test_guard import NativeTestGuard
    guard = NativeTestGuard(root)
    guard.install()
    # Do not call prepare_offline: this suite never imports Qt/product owners.
    import unittest
    from unittest.mock import patch
    import hashlib
    import json
    import types
    from app.smoke.tts_dependency_audit import inspect_python, audit_search_tree
    from app.smoke.tts_entry_policy import ProductReadPolicy
    from app.smoke.stage_b_diagnostics import GuardRefusal
    from app.smoke import stage_b_child
    from app.smoke import tts_real_entry as scan_entry

    if len(sys.argv) == 3 and sys.argv[2] == '--baseline-stdin':
        # Public baseline source saved by git show, inside this evidence root.
        # Only for demonstrating the pre-fix intercepted Python audit hook.
        baseline = root/'baseline-source.json'
        data = sys.stdin.buffer.read(1024*1024+1)
        if len(data) > 1024*1024:
            raise ValueError('baseline bound exceeded')
        baseline.write_bytes(data)
        sources = json.loads(data)
        if set(sources) != {'guard', 'entry'}:
            raise ValueError('fixed public baseline source pair required')
        module = types.ModuleType('synthetic_baseline_guard')
        exec(compile(sources['guard'], str(baseline), 'exec'), module.__dict__)
        stage_b_child = module
        module = types.ModuleType('synthetic_baseline_entry')
        sys.modules[module.__name__] = module
        exec(compile(sources['entry'], str(baseline), 'exec'), module.__dict__)
        scan_entry = module

    class EvidenceTests(unittest.TestCase):
        sequence = 0

        def setUp(self):
            EvidenceTests.sequence += 1
            self.directory = fixtures/str(EvidenceTests.sequence)
            self.directory.mkdir()

        def test_deferred_imports_and_all_calls_are_reviewable(self):
            data = b'''import static_dep
from .child import value
def generate(x=prepare_default()):
    import delayed_dep
    from importlib import import_module as load
    load(name)
    resources.files("package").joinpath("data.bin").read_bytes()
    return callbacks[choice]()
'''
            report = inspect_python(data)
            self.assertEqual(report.sha256, hashlib.sha256(data).hexdigest())
            sites = {(s.kind, s.target): s.deferred for s in report.sites}
            self.assertFalse(sites['import', 'static_dep'])
            self.assertFalse(sites['from', '.child:value'])
            self.assertFalse(sites['call', 'prepare_default'])
            self.assertTrue(sites['import', 'delayed_dep'])
            self.assertTrue(sites['call', 'load'])
            self.assertTrue(sites['call', 'resources.files'])
            self.assertTrue(sites['call', '<computed>'])

        def test_invalid_source_cannot_be_a_successful_empty_ledger(self):
            with self.assertRaises(SyntaxError):
                inspect_python(b'def broken(')

        def test_tree_census_includes_stubs_data_native_metadata_and_hidden_files(self):
            names = ('pkg/late.py', 'pkg/__init__.pyi', 'pkg/table.bin', 'pkg/engine.pyd',
                     'pkg/native.dll', 'pkg-1.dist-info/METADATA', '.hidden', 'hooks.pth', 'old.pyc')
            paths = []
            for name in names:
                path = self.directory/name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'synthetic')
                paths.append(path)
            report = audit_search_tree(self.directory, paths[:1])
            self.assertEqual(report.unpinned, frozenset(paths[1:]))
            self.assertFalse(report.inventory_matches)
            self.assertTrue(audit_search_tree(self.directory, paths).inventory_matches)
            # Coverage of the chosen tree alone has no completeness/pass field.
            self.assertFalse(hasattr(report, 'complete'))

        def test_absent_and_duplicate_declarations_are_detected(self):
            path = self.directory/'missing.dll'
            report = audit_search_tree(self.directory, [path])
            self.assertEqual(report.absent, frozenset([path]))
            self.assertFalse(report.inventory_matches)
            with self.assertRaises(ValueError):
                audit_search_tree(self.directory, [path, path])
            with self.assertRaises(FileNotFoundError):
                audit_search_tree(self.directory/'missing', [])

        def test_tree_errors_never_return_partial_success(self):
            original = Path.iterdir
            def refused(path):
                if path == self.directory:
                    raise PermissionError('synthetic denial')
                return original(path)
            with patch.object(Path, 'iterdir', refused):
                with self.assertRaises(PermissionError):
                    audit_search_tree(self.directory, [])

        def test_reparse_entry_is_refused_without_traversal(self):
            leaf = self.directory/'junction'
            leaf.mkdir()
            original = Path.lstat
            def facts(path, *args, **kwargs):
                info = original(path, *args, **kwargs)
                return types.SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400) if path == leaf else info
            with patch.object(Path, 'lstat', facts):
                with self.assertRaises(ValueError):
                    audit_search_tree(self.directory, [])

        def policy(self):
            native = self.directory/'pinned.pyd'
            data = self.directory/'pkg/__init__.pyi'
            metadata = self.directory/'pkg-1.dist-info/METADATA'
            plan = dict(root=str(self.directory), pin=str(self.directory/'plan.json'),
                        files=[dict(path=str(p), role='dll' if p == native else 'dependency') for p in (native, data, metadata)])
            return ProductReadPolicy(json.dumps(plan).encode()), native, data, metadata

        def hooks(self, policy):
            hooks = []
            with patch.object(sys, 'meta_path', list(sys.meta_path)), \
                    patch.object(sys, 'addaudithook', hooks.append), \
                    patch.object(ProductReadPolicy, 'authorized', lambda _: True), \
                    patch('importlib.util.find_spec', __import__('importlib.util').util.find_spec):
                stage_b_child.install_guard(self.directory, [self.directory], real=True, product_policy=policy)
            return hooks[0]

        def test_unlisted_absolute_dll_is_refused(self):
            policy, native, *_ = self.policy()
            with self.assertRaises(GuardRefusal):
                self.hooks(policy)('ctypes.dlopen', (str(native.with_name('foreign.dll')),))

        def test_ambient_bare_name_and_null_loader_are_refused(self):
            policy, *_ = self.policy()
            audit = self.hooks(policy)
            for value in ('kernel32.dll', None):
                with self.subTest(value=value), self.assertRaises(GuardRefusal):
                    audit('ctypes.dlopen', (value,))

        def test_direct_loader_symbols_and_environment_mutation_are_refused(self):
            policy, *_ = self.policy()
            audit = self.hooks(policy)
            for event in ('ctypes.dlsym', 'ctypes.dlsym/handle'):
                for symbol in ('LoadLibraryW','LoadLibraryExW','GetProcAddress','LdrLoadDll',17):
                    with self.subTest(event=event,symbol=symbol), self.assertRaises(GuardRefusal):
                        audit(event, (None,symbol))
                audit(event, (None,'ReadFile'))  # Existing custody primitive unchanged.
            for event in ('os.putenv','os.unsetenv'):
                with self.subTest(event=event), self.assertRaises(GuardRefusal): audit(event, ('PATH','synthetic'))

        def test_unlisted_extension_origin_is_refused(self):
            policy, native, *_ = self.policy()
            with self.assertRaises(GuardRefusal):
                self.hooks(policy)('import', ('synthetic', str(native.with_name('foreign.pyd')), None, None, None))

        def test_dll_search_roots_are_exact_and_cannot_expand(self):
            policy, native, *_ = self.policy()
            audit = self.hooks(policy)
            audit('os.add_dll_directory', (str(native.parent),))
            for path in (native.parent/'unlisted', self.directory/'cache/torch'):
                with self.subTest(path=path), self.assertRaises(GuardRefusal):
                    audit('os.add_dll_directory', (str(path),))

        def test_pinned_load_and_exact_data_metadata_membership(self):
            policy, native, data, metadata = self.policy()
            audit = self.hooks(policy)
            audit('ctypes.dlopen', (str(native),))
            audit('import', ('synthetic', str(native), None, None, None))
            audit('import', ('synthetic_lazy', None, None, None, None))
            for path in (data, metadata):
                audit('open', (str(path), 'r', os.O_RDONLY))
                with self.assertRaises(GuardRefusal):
                    audit('open', (str(path.with_name('unlisted')), 'r', os.O_RDONLY))
            self.assertFalse(policy.allows_native(self.directory/'cache/numba/derived.dll'))

        def test_facts_are_immutable_but_never_admission(self):
            policy, native, *_ = self.policy()
            self.assertFalse(policy.authorized())
            plan = policy.plan
            plan['files'].append(dict(path=str(native.with_name('foreign.pyd'))))
            self.assertFalse(policy.allows_native(native.with_name('foreign.pyd')))
            self.assertTrue(policy.allows_native(native))
            with self.assertRaises(ValueError):
                ProductReadPolicy(bytearray(policy.plan_bytes))

        def test_pytest_product_fixture_restores_exact_find_spec(self):
            import importlib.util
            from pytest import MonkeyPatch
            from test_tts_dependency_closure import product_guard, synthetic_catalogue
            original = importlib.util.find_spec
            with MonkeyPatch.context() as monkeypatch:
                synthetic_catalogue.__wrapped__(monkeypatch)
                product_guard.__wrapped__(self.directory, monkeypatch)
                self.assertIsNot(importlib.util.find_spec, original)
            self.assertIs(importlib.util.find_spec, original)

        def test_diagnostic_profile_and_unauthorized_install_remain_unchanged(self):
            policy, native, *_ = self.policy()
            hooks = []
            before = list(sys.meta_path)
            with patch.object(sys, 'addaudithook', hooks.append):
                with self.assertRaises(GuardRefusal):
                    stage_b_child.install_guard(self.directory, [self.directory], real=True, product_policy=policy)
            self.assertEqual(before, sys.meta_path)
            self.assertEqual(hooks, [])
            with patch.object(sys, 'meta_path', list(sys.meta_path)), patch.object(sys, 'addaudithook', hooks.append):
                stage_b_child.install_guard(self.directory, [self.directory], real=False)
            # Stage B's diagnostic profile has no new product pin restrictions.
            hooks[0]('ctypes.dlopen', ('synthetic-unlisted.dll',))
            hooks[0]('import', ('synthetic', str(native.with_name('foreign.pyd')), None, None, None))
            hooks[0]('os.add_dll_directory', (str(native.parent/'unlisted'),))
            for event in ('ctypes.dlsym','ctypes.dlsym/handle'):
                hooks[0](event,(None,'LoadLibraryW'))
                hooks[0](event,(None,17))
            hooks[0]('os.putenv',('PATH','synthetic'))
            hooks[0]('os.unsetenv',('PATH',))

        def test_full_plan_bytes_are_reused_but_every_file_is_rechecked(self):
            from dataclasses import replace
            from datetime import datetime, timezone
            from app.smoke import tts_entry_assets
            tts_real_entry = scan_entry
            from app.smoke.stage_b_assets import PUBLIC_ASSETS
            from tts_candidate_fixture import candidate, synthetic_bytes
            catalogue = tuple(replace(a, size=len(synthetic_bytes(a)),
                              sha256=hashlib.sha256(synthetic_bytes(a)).hexdigest()) for a in PUBLIC_ASSETS)
            full, seen = [], []
            original, check = tts_real_entry.canonical, tts_entry_assets.check_item
            def counted(value):
                if value is plan:
                    full.append(True)
                return original(value)
            def checked(path, item, pin_bytes, **kwargs):
                seen.append(pin_bytes)
                return check(path, item, pin_bytes, **kwargs)
            now = datetime(2020, 1, 1, 0, 30, tzinfo=timezone.utc)
            with patch.object(tts_entry_assets, 'PUBLIC_ASSETS', catalogue):
                plan = candidate(self.directory)
                with patch.object(tts_real_entry, 'canonical', counted), patch.object(tts_entry_assets, 'check_item', checked):
                    tts_real_entry._validate_plan(plan, now=now, verify_files=True)
                    self.assertEqual(len(full), 1)
                    self.assertEqual(len(seen), len(plan['files']))
                    self.assertTrue(all(value is seen[0] for value in seen))
                    Path(plan['files'][0]['path']).write_bytes(b'changed')
                    with self.assertRaises(ValueError):
                        tts_real_entry._validate_plan(plan, now=now, verify_files=True)

    try:
        with (root/'unittest.log').open('x', encoding='utf-8') as log:
            if len(sys.argv) == 3 and sys.argv[2] == '--junit-only':
                from test_native_v3_evidence import NativeV3EvidenceTests
                suite = unittest.defaultTestLoader.loadTestsFromTestCase(NativeV3EvidenceTests)
            elif len(sys.argv) == 3 and sys.argv[2] == '--loader-only':
                from test_tts_loader_evidence import LoaderEvidenceTests
                suite = unittest.defaultTestLoader.loadTestsFromTestCase(LoaderEvidenceTests)
            elif len(sys.argv) == 3 and sys.argv[2] == '--sqlite-observer-only':
                from test_sqlite_observer_contract import SQLiteContractTests
                from test_sqlite_loader_observer import SQLiteObserverTests
                suite = unittest.defaultTestLoader.loadTestsFromTestCase(SQLiteContractTests)
                suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(SQLiteObserverTests))
            elif len(sys.argv) == 3 and sys.argv[2] == '--runtime-preflight':
                from test_trusted_runtime_preflight import PublicPreflightTests
                suite = unittest.defaultTestLoader.loadTestsFromTestCase(PublicPreflightTests)
            elif len(sys.argv) == 3 and sys.argv[2] == '--pyd-stdin':
                import test_tts_runtime_inputs
                data=sys.stdin.buffer.read(16*1024**2+1)
                if len(data)>16*1024**2:raise ValueError('saved runtime plan bound exceeded')
                test_tts_runtime_inputs.SAVED_PLAN=json.loads(data)
                from test_tts_pyd_dependencies import PydParserTests, PydContractTests, PydCandidateTests
                suite=unittest.TestSuite()
                for case in (PydParserTests,PydContractTests,PydCandidateTests):
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(case))
            elif len(sys.argv) == 3 and sys.argv[2] == '--pe-only':
                from test_tts_pe_efficiency import PeEfficiencyTests
                suite = unittest.defaultTestLoader.loadTestsFromTestCase(PeEfficiencyTests)
                from test_tts_eat_io import EatIoTests
                suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(EatIoTests))
                from test_tts_success_metrics import SuccessMetricsTests
                suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(SuccessMetricsTests))
                from test_tts_export_span import ExportSpanParserTests, ExportSpanContractTests
                for case in (ExportSpanParserTests,ExportSpanContractTests):
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(case))
                from test_tts_pyd_dependencies import PydParserTests, PydContractTests
                for case in (PydParserTests,PydContractTests):
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(case))
            elif len(sys.argv) == 3 and sys.argv[2] in {'--bounded-runtime','--bounded-plan-stdin','--final-scope-stdin','--final-scope','--restricted-preflight02','--runtime-inputs-stdin'}:
                import test_tts_bounded_runtime
                import test_tts_runtime_trust
                import test_tts_trusted_loader
                import test_tts_trusted_integration
                suite = unittest.defaultTestLoader.loadTestsFromModule(test_tts_bounded_runtime)
                for module in (test_tts_runtime_trust, test_tts_trusted_loader, test_tts_trusted_integration):
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(module))
                from test_tts_runtime_dependencies import RuntimeDependencyTests
                suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(RuntimeDependencyTests))
                if sys.argv[2] in {'--final-scope-stdin','--final-scope','--restricted-preflight02','--runtime-inputs-stdin'}:
                    from test_tts_final_scope import FinalScopeTests
                    from test_trusted_runtime_preflight import PublicPreflightTests
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(FinalScopeTests))
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(PublicPreflightTests))
                if sys.argv[2] == '--restricted-preflight02':
                    from test_restricted_runtime_preflight import RestrictedPreflightTests
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(RestrictedPreflightTests))
                if sys.argv[2] == '--runtime-inputs-stdin':
                    import test_tts_runtime_inputs
                    data=sys.stdin.buffer.read(16*1024**2+1)
                    if len(data)>16*1024**2:raise ValueError('saved runtime plan bound exceeded')
                    test_tts_runtime_inputs.SAVED_PLAN=json.loads(data)
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(test_tts_runtime_inputs.InputTests))
                    from test_tts_runtime_layout import LayoutTests
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(LayoutTests))
                    from test_tts_pe_efficiency import PeEfficiencyTests
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(PeEfficiencyTests))
                    from test_tts_pe_uses import PeUseTests
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(PeUseTests))
                    from test_tts_stop_diagnostics import StopDiagnosticTests
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(StopDiagnosticTests))
                    from test_tts_eat_io import EatIoTests
                    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(EatIoTests))
                    from test_tts_success_metrics import SuccessMetricsTests, SuccessMetricsOwnerTests
                    for case in (SuccessMetricsTests,SuccessMetricsOwnerTests):
                        suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(case))
                    from test_tts_export_span import ExportSpanParserTests, ExportSpanContractTests, ExportSpanCandidateTests
                    for case in (ExportSpanParserTests,ExportSpanContractTests,ExportSpanCandidateTests):
                        suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(case))
                    from test_tts_pyd_dependencies import PydParserTests, PydContractTests, PydCandidateTests
                    for case in (PydParserTests,PydContractTests,PydCandidateTests):
                        suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(case))
            elif len(sys.argv) == 3 and sys.argv[2] == '--trusted-runtime':
                # Pure synthetic contract and fake kernel/owners. Never prepare
                # the Native runner or import the real ML/Qt runtime here.
                import test_tts_runtime_trust
                import test_tts_trusted_loader
                import test_tts_trusted_integration
                suite = unittest.defaultTestLoader.loadTestsFromModule(test_tts_runtime_trust)
                suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(test_tts_trusted_loader))
                suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(test_tts_trusted_integration))
                from test_tts_runtime_dependencies import RuntimeDependencyTests
                suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(RuntimeDependencyTests))
            else:
                suite = unittest.defaultTestLoader.loadTestsFromTestCase(EvidenceTests)
            if len(sys.argv) == 2:
                from test_tts_runtime_dependencies import RuntimeDependencyTests
                suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(RuntimeDependencyTests))
            result = unittest.TextTestRunner(stream=log, verbosity=2).run(suite)
            if len(sys.argv)==3 and sys.argv[2] in {'--bounded-plan-stdin','--final-scope-stdin'}:
                from app.smoke.tts_bounded_scope import select_saved_scope
                data=sys.stdin.buffer.read(8*1024*1024+1)
                if len(data)>8*1024*1024:raise ValueError('saved scope bound exceeded')
                if sys.argv[2]=='--final-scope-stdin':
                    from app.smoke.tts_final_scope import compile_scope
                    candidate=compile_scope(json.loads(data))
                else:candidate=select_saved_scope(json.loads(data))
                (root/'scope-candidate.json').write_text(json.dumps(candidate,sort_keys=True),encoding='utf-8')
    finally:
        guard.record('finished', violations=len(guard.violations))
    report = dict(tests=result.testsRun, failures=len(result.failures), errors=len(result.errors),
                  guard_violations=len(guard.violations), passed=result.wasSuccessful() and not guard.violations,
                  native_worker=False, qt=False, real_assets=False, completeness_proved=False)
    (root/'result.json').write_text(json.dumps(report), encoding='utf-8')
    print(json.dumps(report), flush=True)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
