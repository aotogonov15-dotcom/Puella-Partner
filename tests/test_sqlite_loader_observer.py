"""In-memory protocol/ownership regressions. No native observer/loader calls."""
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace as NS
import sys
import threading
import unittest
from unittest.mock import patch
from contextlib import ExitStack,contextmanager

from sqlite_loader_observer import Images, ImageFact, ModuleReferences, ObservationRefused, canonical, join
from sqlite_observer_contract import PYTHON_PATH, FIXTURE_ROOT, EVIDENCE_ROOT
from test_sqlite_observer_contract import synthetic_manifest


class FakeRelease:
    def __init__(self,value,name): self.value,self.state=value,'not_attempted'
    def run(self,fn):
        self.state='unknown'
        result=fn(self.value)
        self.state='succeeded' if result else 'failed'
        if not result: raise ValueError('free failed')


class SQLiteObserverTests(unittest.TestCase):
    def refs(self, *, load=None, free=None, record=None, factory=FakeRelease):
        self.loads,self.frees,self.records=[],[],[]
        values=iter([100,100,101,200])
        def loaded(*args): self.loads.append(args); return next(values)
        def freed(value): self.frees.append(value); return True
        return ModuleReferences(load or loaded,free or freed,factory,record or (lambda k,**f:self.records.append((k,f))))

    def test_four_requests_own_each_reference_and_release_only_their_refs(self):
        refs=self.refs()
        for i in range(4): refs.acquire(i)
        refs.release_all(); refs.release_all()
        self.assertEqual([v[2] for v in self.loads],[0x900,0x800,0x900,0x900])
        self.assertEqual(self.frees,[100,100,101,200])
        with self.assertRaises(ValueError): refs.acquire(4)

    def test_exception_after_known_acquisition_still_releases_reference(self):
        def record(kind,**facts):
            if kind=='resolve': raise RuntimeError('record failed')
        refs=self.refs(record=record)
        with self.assertRaises(RuntimeError): refs.acquire(0)
        refs.release_all()
        self.assertEqual(self.frees,[100])
        self.assertEqual(refs.used,1)

    def test_release_registration_failure_preserves_known_reference(self):
        calls=[]
        def factory(value,name):
            calls.append(value)
            if len(calls)==1: raise RuntimeError('registration lost')
            return FakeRelease(value,name)
        refs=self.refs(factory=factory)
        with self.assertRaises(RuntimeError): refs.acquire(0)
        refs.release_all()
        self.assertEqual(self.frees,[100])

    def test_unknown_load_and_failed_or_unknown_free_never_reissue(self):
        def lost(*args): raise RuntimeError('load return lost')
        refs=self.refs(load=lost)
        with self.assertRaises(RuntimeError): refs.acquire(0)
        with self.assertRaises(ValueError): refs.release_all()
        with self.assertRaises(ValueError): refs.acquire(0)
        self.assertEqual(self.frees,[])
        for raises in (False,True):
            calls=[]
            def failed(value):
                calls.append(value)
                if raises: raise RuntimeError('free return lost')
                return False
            refs=self.refs(free=failed); refs.acquire(0)
            for _ in range(2):
                with self.assertRaises((RuntimeError,ValueError)): refs.release_all()
            self.assertEqual(calls,[100])

    def test_borrowed_preloaded_module_is_never_freed(self):
        from sqlite_observer_native import helper
        from app.smoke.native_release import Release  # initialize dependency before replacing WinDLL
        functions={}
        class Fn:
            def __init__(self,value): self.value=value
            def __call__(self,*args): functions.setdefault('calls',[]).append(args); return self.value
        kernel=NS(GetModuleHandleW=Fn(99))
        with patch('ctypes.WinDLL',return_value=kernel):
            with self.assertRaisesRegex(ValueError,'already loaded'): helper(None)
        self.assertEqual(functions['calls'],[('sqlite3.dll',)])

    def test_image_identity_and_lifecycle_without_adopting_handle(self):
        a=Path(FIXTURE_ROOT)/'A/sqlite3.dll'
        fact=ImageFact(str(a),(1,'01'*16,20,100,1),'b'*64)
        inspected=[]
        def inspect(h): inspected.append(h); return fact
        images=Images(inspect,{a:fact},clock=lambda:5)
        images.observe(code=3,pid=11,base=100,handle=77)
        with self.assertRaises(ValueError): images.observe(code=6,pid=11,base=100,handle=77)
        images.observe(code=7,pid=11,base=100)
        images.observe(code=6,pid=11,base=100,handle=88)
        self.assertNotEqual(images.events[0]['instance'],images.events[-1]['instance'])
        self.assertFalse(hasattr(images,'close'))
        images.expected[a]=ImageFact(str(a),(2,'02'*16,20,100,1),'b'*64)
        with self.assertRaises(ValueError): images.observe(code=6,pid=11,base=200,handle=99)
        with self.assertRaises(ValueError): images.observe(code=6,pid=12,base=300,handle=99)
        with self.assertRaises(ValueError): images.observe(code=6,pid=11,base=300,handle=None)

    def job(self, callback, *, handle=77):
        from app.smoke.stage_b_process import DiagnosticJob
        job=DiagnosticJob.__new__(DiagnosticJob)
        self.closed,self.continued=[],[]
        job._thread=threading.get_ident(); job._image_observer=callback; job._image_observed=False
        job._event=NS(code=6,pid=1,tid=2,data=NS(file=handle)); job._event_processed=False
        job._releases={}; job._continue_status=0x10002
        job.kernel=NS(CloseHandle=lambda h:self.closed.append(h) or True,
            ContinueDebugEvent=lambda *a:self.continued.append(a) or True)
        return job

    def test_debug_event_handle_has_one_existing_close_owner(self):
        borrowed=[]
        job=self.job(lambda e:borrowed.append(e.data.file))
        self.assertTrue(job.pump())
        self.assertEqual((borrowed,self.closed,len(self.continued)),([77],[77],1))

    def test_debug_callback_failure_remains_pending_until_stop_cleanup(self):
        calls=[]
        def bad(event): calls.append(event.data.file); raise ValueError('identity unknown')
        job=self.job(bad)
        with self.assertRaises(ValueError): job.pump()
        self.assertEqual((self.closed,self.continued),([],[]))
        self.assertIsNotNone(job._event)  # caller first terminates; no admission
        job.pump()  # cleanup on that SAME event, callback latched, one close
        self.assertEqual((calls,self.closed,len(self.continued)),([77],[77],1))

    def test_default_and_incomplete_entry_never_invoke_native_factory(self):
        import run_windows_loader_bridge as entry
        calls=[]
        with self.assertRaises(ValueError): entry.main([],execute=lambda *a:calls.append(a))
        with patch.object(sys,'stdin',NS(buffer=BytesIO(b'{}'))):
            with self.assertRaises(ValueError): entry.main(['--execute-native'],execute=lambda *a:calls.append(a))
        self.assertEqual(calls,[])

    def test_isolated_entry_bootstrap_adds_only_its_fixed_source_directory(self):
        import ast
        import run_windows_loader_bridge as entry
        source=Path(entry.__file__).read_bytes()
        scripts=str(Path(entry.__file__).resolve().parent)
        clean=[p for p in sys.path if 'Puella-Partner' not in p]
        tree=ast.parse(source); tree.body.pop()  # final CLI main call, no native execution
        with patch.object(sys,'path',list(clean)),patch.object(sys,'meta_path',list(sys.meta_path)),patch.dict(sys.modules):
            sys.modules.pop('sqlite_observer_contract',None)
            exec(compile(tree,str(entry.__file__),'exec'),dict(__name__='__main__',__file__=entry.__file__))
            self.assertEqual(sys.path,[scripts,*clean])
            self.assertEqual(type(sys.meta_path[0]).__name__,'SourceOnlyFinder')

    def test_source_only_import_does_not_open_or_modify_existing_bytecode(self):
        from run_windows_loader_bridge import SourceOnlyLoader,SourceOnlyFinder
        source=str(Path(FIXTURE_ROOT)/'synthetic.py')
        loader=SourceOnlyLoader('synthetic',source)
        seen=[]
        with patch.object(loader,'get_data',side_effect=lambda p:seen.append(p) or b'VALUE=17'), \
                patch.object(loader,'set_data',side_effect=AssertionError('no cache writes')):
            code=loader.get_code('synthetic')
        self.assertEqual(seen,[source])
        namespace={}; exec(code,namespace); self.assertEqual(namespace['VALUE'],17)
        spec=NS(loader=loader,origin=source)
        with patch('run_windows_loader_bridge.PathFinder.find_spec',return_value=spec):
            self.assertIsInstance(SourceOnlyFinder().find_spec('synthetic').loader,SourceOnlyLoader)

    def test_guard_keeps_network_process_and_search_mutation_closed(self):
        from sqlite_observer_guard import SQLiteObserverGuard
        guard=SQLiteObserverGuard.__new__(SQLiteObserverGuard); guard.role='helper'
        guard._fixed_native_lookup=NS(get=lambda:False)
        guard.deny=lambda *a:(_ for _ in ()).throw(ObservationRefused(str(a)))
        events=[('socket.connect',()),('winreg.OpenKey',()),('subprocess.Popen',()),('os.putenv',('PATH','ambient')),
            ('os.add_dll_directory',('C:/ambient',)),('ctypes.dlsym',(None,'SetDllDirectoryW')),
            ('ctypes.dlsym',(None,'LoadLibraryW')),('import',('_sqlite3',None,None,None,None)),
            ('ctypes.dlsym',(None,'LoadLibraryExW'))]
        for event,args in events:
            with self.subTest(event=event,args=args),self.assertRaises(ValueError):guard.audit(event,args)

    def test_debug_default_profile_and_abi_layout_are_unchanged(self):
        import ctypes
        from app.smoke.stage_b_process import _LoadDllInfo,_DebugEvent
        job=self.job(None); job.pump()
        self.assertEqual((self.closed,len(self.continued)),([77],1))
        self.assertEqual((ctypes.sizeof(_LoadDllInfo),_LoadDllInfo.base.offset,_LoadDllInfo.image.offset), (40,8,24))
        self.assertEqual(ctypes.sizeof(_DebugEvent),176)

    def test_only_complete_independently_reviewed_manifest_reaches_injected_factory(self):
        import hashlib
        import run_windows_loader_bridge as entry
        raw=canonical(synthetic_manifest()); calls=[]
        before=sys.modules.get('sqlite_observer_guard')
        with patch.object(sys,'stdin',NS(buffer=BytesIO(raw))):
            result=entry.main(['--execute-native','--contract-sha256',hashlib.sha256(raw).hexdigest(),
                '--commit','a'*40],execute=lambda *a:calls.append(a) or 17)
        self.assertEqual((result,len(calls)),(17,1))
        self.assertIs(sys.modules.get('sqlite_observer_guard'),before)  # no native import from entry

    def test_environment_never_copies_credentials_or_ambient_search(self):
        from run_windows_loader_bridge import _environment
        with patch.dict('os.environ',dict(SystemRoot='C:/Windows',WINDIR='C:/Windows',
                OPENAI_API_KEY='synthetic-never-used',PATH='C:/ambient'),clear=True):
            env=_environment()
        self.assertNotIn('OPENAI_API_KEY',env)
        self.assertEqual(Path(env['PATH']),Path('C:/Windows/System32'))

    def test_public_pin_measurement_is_separate_from_native_execution(self):
        import run_windows_loader_bridge as entry
        calls=[]
        result=entry.main(['--measure-public-pins','--commit','a'*40],execute=lambda *a:calls.append(a) or 17)
        self.assertEqual((result,calls),(17,[('measure','a'*40)]))
        with self.assertRaises(ValueError):
            entry.main(['--measure-public-pins','--execute-native','--commit','a'*40],execute=lambda *a:self.fail('executed'))

    def test_measurement_reads_two_fake_handles_and_emits_only_after_release(self):
        from sqlite_observer_native import measure
        from app.smoke import stage_b_dependencies as deps
        from sqlite_observer_contract import SQLITE_PATH
        from test_tts_runtime_dependencies import pe_image
        blobs={Path(PYTHON_PATH):b'synthetic interpreter',Path(SQLITE_PATH):pe_image('synthetic.dll')}
        for failure in (False,True):
            closed=[]; writes=[]
            @contextmanager
            def retained(path,buffer):
                try: yield path,NS(read_at=lambda off,n:blobs[path][off:off+n])
                finally:
                    closed.append(path)
                    if failure: raise ValueError('close unknown')
            class Output:
                def __enter__(self): return self
                def __exit__(self,*a): pass
                def write(self,data): self_state.assertEqual(len(closed),2); writes.append(json.loads(data))
            class Root:
                def __truediv__(self,name): self_state.assertEqual(name,'candidate.json'); return self
                def open(self,mode): self_state.assertEqual(mode,'xb'); return Output()
            self_state=self
            with patch.object(deps,'_retained',retained),patch.object(deps,'_snapshot',side_effect=lambda h,*a:(1,'01'*16,len(blobs[h]),100,1)):
                if failure:
                    with self.assertRaises(ValueError): measure(Root())
                    self.assertEqual(writes,[])
                else:
                    measure(Root())
                    self.assertEqual(writes[0]['kind'],'UNREVIEWED_PUBLIC_PIN_CANDIDATE')
                    self.assertEqual(writes[0]['sqlite_load_requests'],0)
                    self.assertNotIn('native_dll_loads',writes[0])

    def test_retained_facts_are_immutable_before_inspection_and_failure_closes_scope(self):
        from app.smoke import tts_entry_assets as assets,stage_b_dependencies as deps,paths
        from app.services import fresh_private_directory as fresh
        path=Path(FIXTURE_ROOT)/'synthetic.dat'; facts=(1,'01'*16,9,100,1)
        for failed in (False,True):
            closes=[]; order=[]
            @contextmanager
            def retained(*a,**k):
                try: yield 101,NS(read_at=lambda off,n:b'synthetic'[off:off+n])
                finally: closes.append('file')
            def snapshot(rows):
                self.assertIsInstance(rows,tuple); self.assertEqual(rows,((path,facts),))
                order.append('snapshot')
                if failed: raise ValueError('identity mismatch')
            with ExitStack() as mocks:
                for obj,key,value in ((paths,'_kernel32',NS(CreateFileW=lambda *a:100)),(deps,'_retained',retained),
                        (deps,'_snapshot',lambda *a:facts),(fresh,'_facts',lambda *a:(1,)),
                        (fresh,'_close',lambda *a,**k:closes.append('directory')),(assets,'check_item',lambda *a,**k:None)):
                    mocks.enter_context(patch.object(obj,key,value))
                def inspect(read): order.append('inspect'); self.assertEqual(read(path,0,9),b'synthetic')
                if failed:
                    with self.assertRaises(ValueError):
                        with assets.retain_items([dict(path=str(path),role='dependency')],inspect=inspect,snapshots=snapshot):
                            self.fail('entered')
                else:
                    with assets.retain_items([dict(path=str(path),role='dependency')],inspect=inspect,snapshots=snapshot) as live:
                        live(); order.append('body')
            self.assertEqual(closes.count('file'),1)
            self.assertEqual(order,['snapshot'] if failed else ['snapshot','inspect','body'])

    def sample(self):
        from app.smoke.tts_runtime_dependencies import RuntimeLedger, PeEvidence
        exe,a,b=Path(PYTHON_PATH),Path(FIXTURE_ROOT)/'A/sqlite3.dll',Path(FIXTURE_ROOT)/'B/sqlite3.dll'
        projection=Path(EVIDENCE_ROOT)/'projection.json'
        held={exe:(1,'01'*16,20,100,1),a:(1,'02'*16,20,100,1)}
        ledger=RuntimeLedger(frozenset(held),frozenset(),(('sqlite3.dll',a),),('observation-projection',),
            ((exe,PeEvidence((),())),(a,PeEvidence((),()))),'worker',
            ((exe,20,'b'*64),(a,20,'b'*64),(projection,1,'c'*64)),projection,())
        binding=dict(scope='worker',role='worker',session='fixed',pid=1,process_created=100,generation=1,
            creator=1,owner='existing-job',pin_sha256='c'*64)
        def m(path,base,at,instance): return dict(kind='map',path=str(path),base=base,at_ns=at,instance=instance,
            snapshot=held.get(path,(1,'03'*16,20,100,1)),sha256='b'*64)
        images=[m(exe,10,2,'exe'),m(a,100,4,'a1'),dict(kind='unmap',path=str(a),base=100,at_ns=10,instance='a1'),
            m(a,100,13,'a2'),dict(kind='unmap',path=str(a),base=100,at_ns=16,instance='a2'),m(b,200,18,'b1'),
            dict(kind='unmap',path=str(b),base=200,at_ns=20,instance='b1')]
        requests=[dict(kind='request',at_ns=3,index=0,target=str(a),flags=0x900),dict(kind='resolve',at_ns=5,index=0,module=100),
            dict(kind='request',at_ns=6,index=1,target='sqlite3.dll',flags=0x800),dict(kind='resolve',at_ns=7,index=1,module=100),
            dict(kind='free',at_ns=8,module=100),dict(kind='free',at_ns=9,module=100),dict(kind='ready',at_ns=11),
            dict(kind='request',at_ns=12,index=2,target=str(a),flags=0x900),dict(kind='resolve',at_ns=14,index=2,module=100),
            dict(kind='free',at_ns=15,module=100),dict(kind='request',at_ns=17,index=3,target=str(b),flags=0x900),
            dict(kind='resolve',at_ns=19,index=3,module=200),dict(kind='free',at_ns=21,module=200),
            dict(kind='finished',at_ns=22,used=4,uncertain_acquire=False,free_confirmed=True,failed=False)]
        for record in requests: record.update(pid=1,session='fixed',thread=10)
        return ledger,held,binding,images,requests

    def test_record_join_uses_image_base_and_requires_negative_then_cleanup(self):
        ledger,held,binding,images,requests=self.sample()
        raw,result=join(ledger,held,binding,images,requests,start_ns=1,end_ns=23)
        self.assertEqual(result.resolved,3)
        self.assertIn('windows-loader-context',result.unknown)
        self.assertIn('incomplete-observation-window',result.unknown)
        for mutate in (lambda r:r[3].__setitem__('module',200),lambda r:r[0].__setitem__('flags',0),
                lambda r:r[1].__setitem__('index',False),lambda r:r[1].__setitem__('index',0.0),
                lambda r:r[-1].__setitem__('free_confirmed',False),lambda r:r.insert(5,dict(r[4])),
                lambda r:r.__delitem__(6),lambda r:r.insert(6,dict(r[6])),
                lambda r:r[0].__setitem__('pid',2),lambda r:r[0].__setitem__('session','old-session')):
            changed=deepcopy(requests); mutate(changed)
            with self.assertRaises(ValueError): join(ledger,held,binding,images,changed,start_ns=1,end_ns=23)
        images[1]['snapshot']=(2,'02'*16,20,100,1)
        with self.assertRaises(ValueError): join(ledger,held,binding,images,requests,start_ns=1,end_ns=23)

    def test_reload_requires_real_unload_and_a_new_instance(self):
        ledger,held,binding,images,requests=self.sample()
        unchanged=[e for e in images if e['kind']!='unmap' and e['instance']!='a2']
        with self.assertRaises(ValueError): join(ledger,held,binding,unchanged,requests,start_ns=1,end_ns=23)

    def test_cleanup_unknown_holds_even_when_publication_fails(self):
        from sqlite_observer_native import _preserve_cleanup_unknown
        from app.services import fresh_private_directory as fresh
        class Held(BaseException): pass
        class Root:
            def __truediv__(self,name): return self
            def write_bytes(self,data): raise OSError('publication failed')
        with patch.object(fresh,'_hold_unknown',side_effect=Held) as hold:
            with self.assertRaises(Held): _preserve_cleanup_unknown(Root())
        hold.assert_called_once_with()
