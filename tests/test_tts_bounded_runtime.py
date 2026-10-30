"""Synthetic bounded contract, module selection and lifetime regressions."""
from contextlib import contextmanager
import hashlib
import importlib
import importlib.metadata
import email.parser
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from test_tts_runtime_trust import SyntheticTrustedRuntime, encoded
from app.smoke.tts_runtime_dependencies import validate_runtime_ledger
from app.smoke.tts_runtime_trust import validate_runtime_contract
from app.smoke.tts_bounded_runtime import CONTRACT, PE_CONTRACT, EXPORT_CONTRACT, NAME_CONTRACT, PE_CONTRACTS, BoundedRuntimeView, validate_modules


class BoundedFixture(SyntheticTrustedRuntime):
    def __init__(self, base=None, contract=CONTRACT):
        super().__init__(base=base)
        self.plan['runtime_contract']['id'] = contract
        self.plan.update(site_packages=str(self.base/'runtime'),upstream=str(self.base/'upstream'),
                         evidence=str(self.base/'evidence'))
        self.record['version'] = contract
        safety = self.repo/'app/smoke/tts_bounded_runtime.py'
        body = b'# synthetic safety boundary\n'
        self.blobs[safety] = body
        for scope in ('parent','worker'):
            self.items[scope].append(self._pin(safety,body))
            ledger = self.ledgers[scope]
            ledger['version'] = ('puella-bounded-runtime-ledger-v5' if contract == NAME_CONTRACT else
                                 'puella-bounded-runtime-ledger-v4' if contract == EXPORT_CONTRACT else
                                 'puella-bounded-runtime-ledger-v3' if contract == PE_CONTRACT else 'puella-bounded-runtime-ledger-v2')
            ledger.pop('sites')
            ledger['files'].append(dict(path=str(safety),kind='python',reason='synthetic safety source'))
            ledger['searches']=[r for r in ledger['searches'] if r['kind']!='metadata']
            ledger['modules'] = [dict(name='bounded_synthetic',path=str(self.base/'runtime/entry.py'),
                                      package=False,reason='fixed synthetic entry')]
            ledger['dll_bindings']=[dict(name=self.dll.name.lower(),path=str(self.dll),reason='selected synthetic library')]
        self.sync()

    def sync(self):
        for scope in ('parent','worker'):
            path = self.ledger_paths[scope]
            self.blobs[path] = encoded(self.ledgers[scope])
            self.items[scope] = [self._pin(path,self.blobs[path]) if Path(p['path'])==path else p
                                 for p in self.items[scope]]
            contract=self.plan['runtime_contract']['id']
            extra=dict(execution=tuple(self.record['profiles'][scope]['execution']['argv'])) if contract in PE_CONTRACTS else {}
            ledger=validate_runtime_ledger(self.items[scope],path,self.read_at,scope=scope,
                pin_bytes=b'fixture',contract=contract,**extra)
            profile=self.record['profiles'][scope]
            profile['inventory']=[dict(p,identity=None if p['kind']=='seal' else list(self.identity(Path(p['path']),p['size'])))
                                  for p in self.items[scope] if Path(p['path'])!=self.record_path]
            profile['unknown']=[dict(d.record(),reason='synthetic trusted limitation') for d in ledger.unknown_details]
            profile['native']=[dict(name=p.name.lower(),path=str(p)) for p in sorted(ledger.native)]
            profile['searches']={k:[r['path'] for r in self.ledgers[scope]['searches'] if r['kind']==k]
                                 for k in profile['searches']}
        self.refresh()


class BoundedRuntimeTests(unittest.TestCase):
    sequence=0

    def test_product_qualification_needs_retained_facts_not_preflight_receipts(self):
        from app.smoke import tts_real_entry as entry
        from app.smoke import tts_entry_assets as assets
        f=BoundedFixture()
        seen=[]
        original=f.read_at
        def read(path,offset,size):
            seen.append(path)
            self.assertIn(path,f.blobs)  # no external receipt/candidate reader
            return original(path,offset,size)
        f.read_at=read
        for profile in ('parent','worker'):
            evidence=f.validate(profile)
            self.assertEqual(evidence.profile,profile)
        self.assertTrue(seen)
        self.assertFalse(any('preflight' in str(p) or p.name in {'candidate.json','completed.json','host.json'} for p in seen))
        # Qualification never changes the CLOSED source or permits creator IO.
        self.assertIsNone(entry._APPROVED_REAL_PIN)
        launch=entry.RealTtsLaunch(f.plan_bytes)
        self.assertFalse(launch.admitted())
        with patch.object(assets,'retain_inventory') as retain:
            with self.assertRaises(entry.RealTtsNotAuthorized):
                with launch.verification_scope(lambda:False):
                    self.fail('closed source entered runtime verification')
            retain.assert_not_called()
        # Fresh observation cannot silently replace the reviewed expectation.
        old=f.held[f.dll]
        f.held[f.dll]=(old[0],old[1],old[2],old[3]+1,old[4])
        for profile in ('parent','worker'):
            with self.assertRaisesRegex(ValueError,'identity mismatch'):
                f.validate(profile)

    def test_retained_inspection_cannot_bootstrap_an_unfilled_or_wrong_pin(self):
        import io
        from types import SimpleNamespace
        from app.smoke import tts_entry_assets as assets
        from app.smoke import stage_b_dependencies as deps
        from app.smoke import paths
        from app.services import fresh_private_directory as privacy
        path=Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])/'synthetic-public-runtime.bin'
        body=b'synthetic public bytes; never native-loaded'
        closed=[]
        class Reader(io.BytesIO):
            def read_at(self,offset,size):return self.getvalue()[offset:offset+size]
        @contextmanager
        def retained(*args,**kwargs):
            with Reader(body) as stream:
                yield 900,stream
        handles=iter(range(100,10000))
        kernel=SimpleNamespace(CreateFileW=lambda *a:next(handles))
        snapshot=(42,'a'*32,len(body),123,1)
        for change in ('missing_hash','hash','size','valid'):
            item=dict(path=str(path),role='dependency',kind='raw',size=len(body),sha256=hashlib.sha256(body).hexdigest())
            if change=='missing_hash':item.pop('sha256')
            if change=='hash':item['sha256']='0'*64
            if change=='size':item['size']+=1
            observed=[]
            with patch.object(paths,'_kernel32',kernel),patch.object(deps,'_retained',retained), \
                    patch.object(deps,'_snapshot',return_value=snapshot), \
                    patch.object(privacy,'_facts',side_effect=lambda k,h,p:('synthetic-directory',str(p))), \
                    patch.object(privacy,'_close',side_effect=lambda k,h:closed.append(h)):
                def inspect(read):
                    observed.append(('inspect',read(path,0,len(body))))
                def snapshots(values):observed.append(('snapshots',values))
                if change=='valid':
                    with assets.retain_items([item],inspect=inspect,snapshots=snapshots) as recheck:
                        recheck()
                    self.assertEqual([row[0] for row in observed],['snapshots','inspect'])
                    self.assertEqual(observed[-1][1],body)
                else:
                    with self.assertRaises((KeyError,ValueError)):
                        with assets.retain_items([item],inspect=inspect,snapshots=snapshots):
                            self.fail('unfilled/wrong pin yielded custody')
                    self.assertEqual(observed,[])
        self.assertTrue(closed)

    def test_new_contract_does_not_require_source_sites_but_keeps_unknown(self):
        f=BoundedFixture()
        evidence=f.validate()
        self.assertTrue(evidence.modules)
        self.assertNotIn('source-site',evidence.ledger.unknown)
        self.assertIn('windows-loader-context',evidence.ledger.unknown)
        with self.assertRaisesRegex(ValueError,'UNKNOWN'):evidence.ledger.require_closed()
        # A syntax ledger is deliberately no longer required for trusted code.
        path=f.base/'runtime/entry.py'
        f.blobs[path]=b'def deliberately_broken('
        for scope in f.items:
            f.items[scope]=[f._pin(path,f.blobs[path]) if Path(p['path'])==path else p for p in f.items[scope]]
        f.sync()
        f.validate()  # Syntax failure is deferred to the selected import.

    def test_v1_and_bounded_ledgers_cannot_be_substituted(self):
        f=BoundedFixture()
        with self.assertRaisesRegex(ValueError,'contract mismatch'):
            validate_runtime_ledger(f.items['worker'],f.ledger_paths['worker'],f.read_at,scope='worker')
        f.plan['runtime_contract']['id']='personal-local-trusted-runtime-v1';f.rebind_plan()
        with self.assertRaises(ValueError):f.validate()

    def test_safety_source_and_identity_still_required(self):
        f=BoundedFixture()
        f.plan['files']=[p for p in f.plan['files'] if not p['path'].endswith('tts_bounded_runtime.py')]
        with self.assertRaisesRegex(ValueError,'safety source'):validate_runtime_contract(f.plan)
        f=BoundedFixture();f.held.pop(f.dll)
        with self.assertRaisesRegex(ValueError,'snapshots'):f.validate()

    def test_missing_extra_modules_parent_package_and_sdk_are_rejected(self):
        f=BoundedFixture()
        pins={Path(p['path']):p for p in f.items['worker']}
        rows=f.ledgers['worker']['modules']
        for changed in ([],[dict(rows[0],path=str(f.base/'foreign.py'))],
                        [dict(rows[0],name='parent.child')],[dict(rows[0],name='openai')],rows+rows):
            with self.subTest(rows=changed),self.assertRaises(ValueError):
                validate_modules(changed,pins,f.validate().ledger.searches)

    def test_same_process_dll_duplicates_remain_blocked(self):
        f=BoundedFixture();path=f.base/'other/synthetic.dll'
        for scope in f.items:
            f.blobs[path]=f.blobs[f.dll]
            f.items[scope].append(f._pin(path,f.blobs[path]))
            ledger=f.ledgers[scope]
            ledger['files'].append(dict(path=str(path),kind='native',reason='competing selected DLL'))
            ledger['dynamic'].append(dict(path=str(path),state='unknown',reason='synthetic'))
            ledger['searches'].append(dict(kind='dll',path=str(path.parent),reason='competing load directory'))
        with self.assertRaisesRegex(ValueError,'ambiguous DLL'):f.sync()

    def test_retained_duplicate_outside_search_is_not_loadable(self):
        f=BoundedFixture();path=f.base/'retained-only/synthetic.dll'
        for scope in f.items:
            f.blobs[path]=f.blobs[f.dll]
            f.items[scope].append(f._pin(path,f.blobs[path]))
            f.ledgers[scope]['files'].append(dict(path=str(path),kind='native',reason='retained candidate only'))
            f.ledgers[scope]['dynamic'].append(dict(path=str(path),state='unknown',reason='never selected'))
        f.sync();evidence=f.validate()
        self.assertEqual(evidence.resolve_dll('synthetic.dll'),f.dll)
        self.assertFalse(evidence.allows_native(path))

    def test_saved_scope_selector_excludes_sdk_and_unneeded_qt(self):
        from app.smoke.tts_bounded_scope import select_saved_scope
        root='C:/candidate/site-packages/'
        rows=[dict(path=root+p) for p in ('openai/__init__.py','PySide6/Qt6Core.dll',
            'PySide6/Qt63DCore.dll','shiboken6/msvcp140.dll','torch/lib/torch_cpu.dll')]
        result=select_saved_scope(dict(profiles=dict(parent=rows,worker=rows)))
        parent=[Path(p['path']).name for p in result['profiles']['parent']['files']]
        self.assertIn('Qt6Core.dll',parent);self.assertNotIn('Qt63DCore.dll',parent)
        self.assertNotIn('__init__.py',parent)
        self.assertEqual(len(result['profiles']['worker']['files']),1)
        self.assertIn('BLOCKED',result['admission'])

    @contextmanager
    def view(self):
        type(self).sequence+=1
        base=Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])/'b'/str(type(self).sequence)
        (base/'runtime').mkdir(parents=True)
        f=BoundedFixture(base)
        source=f.base/'runtime/entry.py'
        source.write_bytes(b'VALUE=42\n')
        f.blobs[source]=source.read_bytes()
        for scope in f.items:
            f.items[scope]=[f._pin(source,f.blobs[source]) if Path(p['path'])==source else p for p in f.items[scope]]
        # Metadata search is deliberately empty in this fixture.
        for scope in f.ledgers:
            f.ledgers[scope]['searches']=[r for r in f.ledgers[scope]['searches'] if r['kind']!='metadata']
        f.sync();evidence=f.validate()
        checks=[]
        view=BoundedRuntimeView(evidence,lambda:checks.append(True),authorized=lambda:True)
        # Only the host's unrelated already-imported test harness is excluded;
        # production installed() always calls the real preloaded check.
        with patch.object(view,'check_preloaded',lambda:None):
            with view.installed():yield f,view,checks

    def test_exact_import_ignores_ambient_path_and_bytecode(self):
        try:
            with self.view() as (f,view,checks):
                module=importlib.import_module('bounded_synthetic')
                self.assertEqual(module.VALUE,42)
                self.assertEqual(module.__file__,str(f.base/'runtime/entry.py'))
                self.assertEqual(sys.path,[])
                self.assertTrue(checks)
                loader=module.__loader__
            with self.assertRaisesRegex(ValueError,'expired'):loader.get_code('bounded_synthetic')
        finally:sys.modules.pop('bounded_synthetic',None)

    def test_unselected_import_never_calls_ambient_finder(self):
        with self.view() as (_,view,_):
            with self.assertRaises(ModuleNotFoundError):
                importlib.import_module('foreign_bounded_module')
            self.assertIsNone(importlib.util.find_spec('foreign_bounded_optional'))
            self.assertEqual(list(view.find_distributions()),[])

    def test_open_and_directory_view_exclude_unheld_inputs(self):
        with self.view() as (f,view,_):
            self.assertEqual(os.listdir(f.base/'runtime'),['entry.py'])
            self.assertEqual([e.name for e in os.scandir(f.base/'runtime')],['entry.py'])
            with self.assertRaisesRegex(ValueError,'unheld'):
                view.audit('open',(str(f.base/'runtime/foreign.py'),'r',0))
            with self.assertRaisesRegex(ValueError,'enumeration'):
                view.audit('os.listdir',(str(f.base/'runtime/foreign'),))

    def test_native_directory_census_does_not_hide_unpinned_dll(self):
        with self.view() as (f,view,_):
            original=view.raw_listdir
            view.raw_listdir=lambda path:['entry.py','foreign.dll']
            with self.assertRaisesRegex(ValueError,'unheld native name'):view.check_native_directories()
            view.raw_listdir=original

    def test_resources_and_metadata_are_selected_and_expire(self):
        from app.smoke.tts_bounded_runtime import _Resources, _distribution
        with self.view() as (f,view,_):
            resource=_Resources(f.base/'runtime',view).files().joinpath('entry.py')
            self.assertEqual(resource.read_bytes(),b'VALUE=42\n')
            with self.assertRaises(ValueError):resource.joinpath('../foreign')
            with self.assertRaises(ValueError):resource.joinpath('foreign').read_bytes()
            # Existing exact pinned source also stands in for a metadata body.
            distribution=_distribution(f.base/'runtime',view)
            self.assertEqual(distribution.read_text('entry.py'),'VALUE=42\n')
            self.assertIsNone(distribution.read_text('entry_points.txt'))
        with self.assertRaisesRegex(ValueError,'expired'):resource.read_bytes()
        with self.assertRaisesRegex(ValueError,'expired'):distribution.read_text('entry.py')

    def test_background_owner_does_not_borrow_creator_recheck(self):
        import threading
        # Standard threading is already imported; no native Worker/Job is created.
        with self.view() as (_,view,_):
            creator=threading.get_ident();seen=[]
            def retained():
                self.assertEqual(threading.get_ident(),creator)
                seen.append(True)
            view.recheck=retained
            errors=[]
            def background():
                try:view.find_spec('bounded_synthetic')
                except BaseException as error:errors.append(error)
            thread=threading.Thread(target=background);thread.start();thread.join()
            self.assertEqual(errors,[])
            view.check();self.assertTrue(seen)

    def test_preloaded_mismatch_and_package_path_are_rejected(self):
        from types import SimpleNamespace as NS
        f=BoundedFixture();view=BoundedRuntimeView(f.validate(),lambda:None,authorized=lambda:True)
        for module in (NS(__file__=str(f.base/'runtime/unheld.py')),
                       NS(__file__=str(f.base/'runtime/entry.py'),__path__=[str(f.base/'foreign')])):
            with patch.object(sys,'modules',{'synthetic_unheld':module}):
                with self.assertRaisesRegex(ValueError,'preloaded'):view.check_preloaded()
        with patch.object(sys,'modules',{'bounded_synthetic':NS(__file__=str(f.base/'runtime/entry.py'))}):
            view.check_preloaded()

    def test_revocation_and_scope_restore(self):
        before=(sys.meta_path,sys.path,os.listdir,os.scandir)
        with self.view() as (_,view,_):
            view.authorized=lambda:False
            with self.assertRaisesRegex(ValueError,'expired'):view.find_spec('bounded_synthetic')
        self.assertEqual((sys.meta_path,sys.path,os.listdir,os.scandir),before)

    def test_parent_dll_boundaries_and_bootstrap_alias(self):
        from types import SimpleNamespace as NS
        f=BoundedFixture();view=BoundedRuntimeView(f.validate('parent'),lambda:None,authorized=lambda:True)
        view.active=True
        try:
            for event,args in (('os.add_dll_directory',(str(f.base/'foreign'),)),
                ('ctypes.dlsym',(None,'LoadLibraryW')),('ctypes.dlsym/handle',(None,17))):
                with self.assertRaises(ValueError):view.audit(event,args)
            original=NS(__file__=str(f.base/'runtime/entry.py'))
            view.modules['ntpath']=(f.base/'runtime/entry.py',False)
            with patch.object(sys,'modules',{'ntpath':original,'os.path':original}):view.check_preloaded()
            with patch.object(sys,'modules',{'namespace':NS(__path__=[str(f.base/'foreign')])}):
                with self.assertRaises(ValueError):view.check_preloaded()
        finally:view.active=False

    def test_bounded_parent_gui_failure_is_not_cleanup_unknown(self):
        from app.smoke import tts_first_trial_coordinator as coordinator
        f=BoundedFixture();bindings=coordinator.NativeBindings(None,None)
        with patch.object(coordinator,'fresh_real_factory',side_effect=ValueError('synthetic')):
            result=bindings.gui(f.plan)
        self.assertEqual(result['physical'],True)
        self.assertFalse(result['succeeded'])
        self.assertEqual(result['windows_loader_context'],'UNKNOWN')

    def test_parent_gui_enters_view_before_product_and_restores_after_return(self):
        from types import SimpleNamespace as NS
        from app.smoke import tts_first_trial_coordinator as coordinator
        f=BoundedFixture();bindings=coordinator.NativeBindings(None,None);events=[]
        launch=NS(admitted=lambda:True)
        bindings._trusted_parent=(object(),lambda:None)
        class View:
            def __init__(self,*args,**kwargs):pass
            def configure_qt_plugins(self):pass
            @contextmanager
            def installed(self):
                events.append('view')
                try:yield self
                finally:events.append('restore')
        with patch.object(coordinator,'fresh_real_factory',return_value=(object(),launch)),\
                patch.object(bindings,'_admit_trusted_parent',lambda *a:events.append('admit')),\
                patch('app.smoke.tts_bounded_runtime.BoundedRuntimeView',View),\
                patch.object(coordinator,'run_gui',lambda *a,**k:events.append('product-return') or dict(physical=True,succeeded=True)):
            result=bindings.gui(f.plan)
        self.assertTrue(result['succeeded'])
        self.assertEqual(events,['admit','view','product-return','restore'])

    def test_old_worker_and_parent_do_not_import_bounded_safety_source(self):
        import builtins
        from test_tts_trusted_integration import TrustedIntegrationTests
        old=TrustedIntegrationTests();old.setUp()
        original=builtins.__import__
        def imported(name,*args,**kwargs):
            if name=='app.smoke.tts_bounded_runtime':raise AssertionError('old contract imported new safety source')
            return original(name,*args,**kwargs)
        try:
            with patch.object(builtins,'__import__',imported):
                old.test_worker_independent_validation_activates_only_inside_retained_scope()
                old.test_no_parent_qualification_means_no_qt_or_gui()
        finally:old.doCleanups()

    def test_bounded_plan_keeps_source_expiry_and_creator_lease_checks(self):
        from test_tts_trusted_integration import TrustedIntegrationTests
        from app.smoke.tts_source_pin import transitions
        from app.smoke import tts_first_trial_coordinator as coordinator
        old=TrustedIntegrationTests();old.setUp()
        path=Path(old.plan['repo'])/'app/smoke/tts_bounded_runtime.py'
        path.write_bytes(b'# synthetic bounded safety source\n')
        old.plan['files'].append(coordinator.pin(path,path.read_bytes(),'source'))
        old.plan['runtime_contract']['id']=CONTRACT
        old.plan['activation_diff'],old.plan['reseal_diff']=transitions(old.plan)
        try:
            old.test_new_schema_is_prepared_but_closed_until_exact_source()
            old.test_creator_inspects_its_own_snapshots_and_rechecks_same_lease()
            old.test_parent_qualification_is_not_late_source_admission()
        finally:old.doCleanups()

    def test_bounded_worker_view_stays_inside_independent_custody(self):
        from types import SimpleNamespace as NS
        from app.smoke import tts_real_entry as entry, tts_entry_assets as assets
        f=BoundedFixture();evidence=f.validate();events=[]
        @contextmanager
        def retained(plan,**kwargs):
            kwargs['snapshots'](f.held.items());kwargs['inspect'](f.read_at)
            events.append('held')
            try:yield lambda:None
            finally:events.append('release')
        @contextmanager
        def empty(*args,**kwargs):yield
        class Loader:
            installed=empty
            activate=empty
        class View:
            def __init__(self,found,*args,**kwargs):self_outer.assertIs(found,evidence)
            @contextmanager
            def installed(self):
                events.append('view')
                try:yield
                finally:events.append('view-exit')
        self_outer=self
        bindings=object.__new__(entry._EntryBindings);bindings._loader=Loader()
        bindings._policy=NS(bind_runtime=lambda *a,**k:None,unbind_runtime=lambda:events.append('unbind'),authorized=lambda:True)
        def inspector(plan,*,accept,held):
            def inspect(reader):
                self.assertTrue(held());events.append('independent-inspect');accept(evidence)
            return inspect
        with patch.object(entry._EntryBindings,'_check'),patch.object(assets,'retain_inventory',retained),\
                patch.object(assets,'asset_inventory'),patch('app.smoke.tts_entry_policy.retain_scratch',empty),\
                patch('app.smoke.tts_runtime_dependencies.worker_runtime_inspector',inspector),\
                patch('app.smoke.tts_bounded_runtime.BoundedRuntimeView',View),patch.object(os,'add_dll_directory',empty):
            with self.assertRaisesRegex(RuntimeError,'cancel'):
                with bindings.dependency_scope(f.plan):events.append('work');raise RuntimeError('cancel')
        self.assertEqual(events,['independent-inspect','held','view','work','unbind','view-exit','release'])
