"""Offline source/target scope, DLL provenance and bounded collector tests."""
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
import json
import unittest
from unittest.mock import patch

from app.smoke import tts_final_scope as final
from scripts import trusted_runtime_preflight as collector
from test_tts_runtime_trust import _pe
from test_trusted_runtime_preflight import PublicPreflightTests


class FinalScopeTests(unittest.TestCase):
    def saved(self):
        common=[final.PYTHON/'python.exe',final.PYTHON/'python310.dll',
            final.REPO/'app/__init__.py',final.REPO/'app/smoke/__init__.py',
            final.REPO/'app/smoke/tts_real_entry.py',final.REPO/'app/smoke/worker_bootstrap.py',
            final.REPO/'scripts/run_real_tts_first_trial.py']
        common.extend(final.PYTHON/name for name in final.VC_PYTHON)
        parent=[final.SITE/'PySide6/__init__.py',final.SITE/'shiboken6/__init__.py']
        parent.extend(final.SITE/'PySide6'/('Qt'+name+'.pyd') for name in ('Core','Gui','Widgets','Multimedia'))
        for package in ('PySide6','shiboken6'):
            parent.extend(final.SITE/package/name for name in final.VC)
        worker=[final.UPSTREAM/'__init__.py']
        worker.extend(final.UPSTREAM/(n+'.py') for n in ('local_worker','voice_engine','tokenizer','watermark'))
        worker.extend(final.SITE/package/'__init__.py' for package in ('torch','transformers','silentcipher'))
        return dict(profiles={k:[dict(path=str(p),reason='synthetic saved public candidate') for p in common+extra]
                              for k,extra in (('parent',parent),('worker',worker))})

    def test_ten_groups_have_explicit_provenance_and_separate_target(self):
        plan=final.compile_scope(self.saved())
        self.assertEqual(len(plan['dll_resolution']),10)
        for row in plan['dll_resolution']:
            name=row['name'];source=PureWindowsPath(row['selected_source']);target=PureWindowsPath(row['target'])
            self.assertEqual(source,final.PYTHON/name if name in final.VC_PYTHON else final.SITE/'PySide6'/name)
            self.assertEqual(target,source if name in final.VC_PYTHON else final.PARENT_LAYOUT/'bin'/name)
            self.assertIn('BLOCKED',row['current_layout'])
        inputs=plan['profiles']['parent']['inputs']
        self.assertFalse(any('shiboken6' in PureWindowsPath(r['source']).parts and
                             PureWindowsPath(r['source']).name in final.VC for r in inputs))
        self.assertIn('UNKNOWN',plan['windows_loader_context'])

    def test_scope_is_observation_sources_not_future_copy_paths(self):
        plan=final.compile_scope(self.saved())
        rows=plan['observation_scope']['profiles']['parent']
        self.assertTrue(any('shiboken6' in PureWindowsPath(r['path']).parts and
                            PureWindowsPath(r['path']).name in final.VC for r in rows))
        self.assertFalse(any(PureWindowsPath(r['path']).is_relative_to(final.PARENT_LAYOUT) for r in rows))
        parent=plan['profiles']['parent']
        self.assertFalse(parent['missing_required_modules'])
        self.assertFalse(any(r['name']=='app.smoke.tts_real_entry' for r in parent['modules']))
        self.assertTrue(any(r['name']=='__main__' for r in parent['modules']))
        self.assertFalse(any(PureWindowsPath(p).is_relative_to(PureWindowsPath('C:/Windows'))
                             for p in plan['observation_scope']['census_directories']))

    def test_os_files_are_individual_bindings_not_global_native_search(self):
        data=self.saved()
        for rows in data['profiles'].values():rows.extend(dict(path=str(p),reason='individual OS candidate') for p in final.OS_FILES)
        plan=final.compile_scope(data)
        for profile in plan['profiles'].values():
            self.assertEqual(len(profile['os']),5)
            self.assertFalse(any(PureWindowsPath(r['target']) in final.OS_FILES for r in profile['inputs']))
            self.assertFalse(any(PureWindowsPath(p).is_relative_to(PureWindowsPath('C:/Windows')) for p in profile['searches']['dll']))
            self.assertFalse(any(r['name']=='kernel32.dll' for r in profile['dll_bindings']))

    def test_scipy_propack_namespace_has_only_explicit_held_directory(self):
        from app.smoke.tts_bounded_runtime import validate_modules
        data=self.saved()
        for rel in ('scipy/__init__.py','scipy/sparse/__init__.py','scipy/sparse/linalg/__init__.py',
                    'scipy/sparse/linalg/_propack/_spropack.cp310-win_amd64.pyd'):
            data['profiles']['worker'].append(dict(path=str(final.SITE/rel),reason='selected SciPy package'))
        profile=final.compile_scope(data)['profiles']['worker']
        pins={Path(r['target']):r for r in profile['inputs']}
        searches={(k,Path(p)) for k,paths in profile['searches'].items() for p in paths}
        modules=validate_modules(profile['modules'],pins,searches)
        self.assertTrue(any(n=='scipy.sparse.linalg._propack._spropack' for n,_,_ in modules))
        changed=[dict(r,name='scipy.sparse.linalg.foreign') if r.get('namespace') else r for r in profile['modules']]
        with self.assertRaises(ValueError):validate_modules(changed,pins,searches)
        changed=[dict(r,path=str(final.SITE/'foreign')) if r.get('namespace') else r for r in profile['modules']]
        with self.assertRaises(ValueError):validate_modules(changed,pins,searches)

    def test_qt_plugin_selection_replaces_defaults_and_rejects_extra_path(self):
        from test_tts_bounded_runtime import BoundedFixture
        from app.smoke.tts_bounded_runtime import BoundedRuntimeView
        f=BoundedFixture();view=BoundedRuntimeView(f.validate('parent'),lambda:None,authorized=lambda:True)
        view.active=True
        class Core:
            paths=['C:/unapproved/default']
            @classmethod
            def setLibraryPaths(cls,paths):cls.paths=list(paths)
            @classmethod
            def libraryPaths(cls):return cls.paths
        try:
            view.configure_qt_plugins(Core)
            expected=sorted(str(p) for k,p in view.evidence.ledger.searches if k=='plugin')
            self.assertEqual(Core.paths,expected)
            with patch.object(Core,'libraryPaths',return_value=expected+['C:/foreign/plugins']):
                with self.assertRaisesRegex(ValueError,'plugin path mismatch'):view.configure_qt_plugins(Core)
            view.authorized=lambda:False
            with self.assertRaisesRegex(ValueError,'expired'):view.configure_qt_plugins(Core)
        finally:view.active=False

    def test_filename_module_rules_do_not_invent_namespaces_or_test_grants(self):
        self.assertEqual(final.module_name(final.SITE/'numpy/core/_multi.cp310-win_amd64.pyd'),('numpy.core._multi',False))
        self.assertEqual(final.module_name(final.SITE/'numpy/__init__.py'),('numpy',True))
        for path in (final.SITE/'numpy/tests/test_a.py',final.SITE/'numpy/a.pyi',final.SITE/'numpy.libs/template-name.py'):
            self.assertIsNone(final.module_name(path))
        data=self.saved();data['profiles']['worker'].extend([
            dict(path=str(final.SITE/'torch/namespace/data.py'),reason='saved'),
            dict(path=str(final.SITE/'torch/_pair.py'),reason='source'),
            dict(path=str(final.SITE/'torch/_pair.cp310-win_amd64.pyd'),reason='extension')])
        plan=final.compile_scope(data);rows=plan['profiles']['worker']['modules']
        self.assertFalse(any(r['name']=='torch.namespace.data' for r in rows))
        self.assertTrue(next(r for r in rows if r['name']=='torch._pair')['path'].endswith('.pyd'))

    def test_missing_required_package_is_reported_not_manufactured(self):
        data=self.saved();data['profiles']['worker']=[r for r in data['profiles']['worker'] if not r['path'].endswith('voice_engine.py')]
        result=final.compile_scope(data)
        self.assertIn('irodori_tts.voice_engine',result['profiles']['worker']['missing_required_modules'])

    def scope(self):
        source=collector.SITE/'synthetic/a.py'
        metadata=collector.SITE/'synthetic-1.dist-info/METADATA'
        binary=collector.SITE/'synthetic/synthetic.dll'
        paths=[source,metadata,binary,*collector.BOOTSTRAP,collector.PYTHON]
        scope=dict(version='bounded-public-runtime-preflight-v2',provenance='synthetic fixed scope',
            profiles={p:[dict(path=str(v),reason='synthetic') for v in paths] for p in ('parent','worker')},
            census_directories=sorted({str(p.parent) for p in paths if p.suffix.lower() in {'.exe','.dll','.pyd'} or p.name=='METADATA'}))
        return scope,source,metadata,binary

    def test_new_scope_requires_exact_native_metadata_census(self):
        scope,*_=self.scope();raw=collector.canonical(scope)
        self.assertEqual(collector.validate_scope(raw,collector.hashlib.sha256(raw).hexdigest()),scope)
        for directory in (str(collector.SITE),str(Path('C:/Windows/System32'))):
            other=json.loads(raw);other['census_directories'].append(directory);data=collector.canonical(other)
            with self.assertRaises(ValueError):collector.validate_scope(data,collector.hashlib.sha256(data).hexdigest())
        scope['census_directories'].pop();raw=collector.canonical(scope)
        with self.assertRaises(ValueError):collector.validate_scope(raw,collector.hashlib.sha256(raw).hexdigest())

    def test_new_collector_hashes_source_without_all_ast_or_ancestor_scan(self):
        scope,source,metadata,binary=self.scope()
        scope['profiles']={k:[dict(path=str(v),reason='synthetic') for v in (source,metadata,binary)] for k in ('parent','worker')}
        scope['census_directories']=[str(source.parent),str(metadata.parent)]
        bodies={source:b'def syntax_is_not_preflighted(',metadata:b'Name: synthetic\nVersion: 1\n',binary:_pe()}
        reader=PublicPreflightTests().reader(bodies)
        called=[]
        result=collector.collect(scope,reader,lambda d,n:called.append(str(d)) or ([binary] if d==binary.parent else []))
        self.assertEqual(set(called),set(scope['census_directories']))
        self.assertEqual(result['kind'],'UNREVIEWED_BOUNDED_RUNTIME_CANDIDATE')
        self.assertFalse(any('source_sites' in row for row in result['profiles']['parent']['files']))
        self.assertFalse(result['trust_record_created']);self.assertEqual(result['candidate_dll_loads'],0)

    def test_failure_record_preserves_primary_before_cleanup(self):
        scope,source,metadata,binary=self.scope()
        scope['profiles']={k:[dict(path=str(source),reason='synthetic')] for k in ('parent','worker')}
        scope['census_directories']=[]
        state=collector.failure_state()
        @contextmanager
        def reader(path):
            try:yield (42,'a'*32,1,123,1),lambda a,b:b'',lambda:None
            finally:raise OSError('synthetic cleanup')
        with self.assertRaises(ValueError):collector.collect(scope,reader,lambda d,n:[],diagnostics=state)
        self.assertEqual(state['primary']['exception_type'],'ValueError')
        self.assertTrue(state['secondary'])

    def test_extra_and_missing_native_names_stop_new_collection(self):
        scope,source,metadata,binary=self.scope()
        scope['profiles']={k:[dict(path=str(binary),reason='synthetic')] for k in ('parent','worker')}
        scope['census_directories']=[str(binary.parent)]
        for entries in ([],[binary,binary.with_name('unlisted.dll')]):
            state=collector.failure_state()
            with self.subTest(entries=entries),self.assertRaises(ValueError):
                collector.collect(scope,PublicPreflightTests().reader({binary:_pe()}),lambda d,n:entries,diagnostics=state)
            self.assertEqual(state['primary']['phase'],'directory-census')
