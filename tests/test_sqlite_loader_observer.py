"""In-memory protocol/ownership regressions. No native observer/loader calls."""
from copy import deepcopy
from io import BytesIO
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS
import sys
import threading
import unittest
from unittest.mock import patch
from contextlib import ExitStack,contextmanager

from sqlite_loader_observer import Images, ImageFact, ModuleReferences, StartupCheckpoint, ObservationRefused, canonical, join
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
    def memory_root(self, *, fail=()):
        writes={}; order=[]
        class Root:
            def __init__(self,name=None): self.name=name
            def __truediv__(self,name): return Root(name)
            def write_bytes(self,data):
                order.append(self.name)
                if self.name in fail: raise OSError('publication unavailable')
                if self.name in writes: raise AssertionError('evidence overwrite')
                writes[self.name]=json.loads(data)
            @contextmanager
            def open(self,mode):
                self_mode=mode
                if self_mode!='xb': raise AssertionError('exclusive evidence required')
                stream=BytesIO()
                yield stream
                self.write_bytes(stream.getvalue())
        return Root(),writes,order

    def test_failure_summary_excludes_exception_body_args_and_locals(self):
        from sqlite_observer_native import _failure_summary
        secret='private synthetic payload must never be published'
        try:
            exec(compile('raise ValueError(secret)',str(Path(__file__).parents[1]/'scripts/synthetic_failure.py'),'exec'),dict(secret=secret))
        except ValueError as failure:
            summary=_failure_summary(failure)
        self.assertEqual(summary['type'],'builtins.ValueError')
        self.assertEqual(summary['frames'][-1]['source'],'scripts/synthetic_failure.py')
        self.assertNotIn(secret,json.dumps(summary))
        self.assertEqual(set(summary),{'type','frames'})

    def test_cached_owner_state_does_not_poll_or_invent_return(self):
        from sqlite_observer_native import _known_owner_state
        job,process=self.exact_job(total=2)
        job.return_snapshot=None; job.last_accounting=(2,0,0)
        job.kernel=object()  # any new native query would fail
        state=_known_owner_state(NS(process=process),job)
        self.assertEqual(state['last_accounting'],(2,0,0))
        self.assertEqual(state['record_count'],1)
        self.assertIsNone(state['exact_return'])

    def test_accounting_cache_uses_exactly_the_existing_query(self):
        from app.smoke.stage_b_process import DiagnosticJob
        job,process=self.exact_job(); job.handle=99
        calls=[]
        def query(handle,kind,output,*args):
            calls.append((handle,kind)); output._obj.total=2; output._obj.active=0; output._obj.terminated=0
            return True
        job.kernel.QueryInformationJobObject=query
        result=DiagnosticJob.accounting(job)
        self.assertEqual(calls,[(99,1)])
        self.assertEqual(job.last_accounting,(2,0,0))
        self.assertEqual(result.total,2)

    def test_primary_and_cleanup_failure_evidence_survives_before_hold(self):
        from sqlite_observer_native import _cleanup_and_record
        from app.services import fresh_private_directory as fresh
        root,writes,order=self.memory_root()
        class Held(BaseException): pass
        def cleanup(): order.append('cleanup'); raise ValueError('cleanup failed')
        owner=NS(cleanup=cleanup,process=None)
        images=NS(events=[dict(kind='map',path='synthetic-public.exe')])
        with patch.object(fresh,'_hold_unknown',side_effect=Held):
            with self.assertRaises(Held):
                _cleanup_and_record(owner,None,NS(accepted=None),root,images=images,
                                    error=RuntimeError('do not publish this body'),stage='helper-create')
        self.assertEqual(order,['observer-failure.json','cleanup','observer-cleanup-failure.json','observer-pending.json'])
        self.assertEqual(writes['observer-failure.json']['stage'],'helper-create')
        self.assertEqual(writes['observer-cleanup-failure.json']['error']['type'],'builtins.ValueError')
        self.assertEqual(writes['observer-cleanup-failure.json']['image_prefix'],images.events)
        self.assertNotIn('process-return.json',writes)
        self.assertIsNone(writes['observer-failure.json']['known']['exact_return'])

    def test_failed_primary_publication_cannot_skip_cleanup_or_become_success(self):
        from sqlite_observer_native import _cleanup_and_record
        root,writes,order=self.memory_root(fail=('observer-failure.json',))
        owner=NS(cleanup=lambda:order.append('cleanup'),process=None)
        _cleanup_and_record(owner,None,NS(accepted=None),root,images=NS(events=[]),
                            error=ValueError('failed'),stage='job-initialize')
        self.assertEqual(order,['observer-failure.json','cleanup','process-return.json'])
        self.assertIsNone(writes['process-return.json']['exact'])
        self.assertNotIn('observer-result.json',writes)

    def test_failed_cleanup_publication_still_writes_pending_and_holds(self):
        from sqlite_observer_native import _cleanup_and_record
        from app.services import fresh_private_directory as fresh
        root,writes,order=self.memory_root(fail=('observer-cleanup-failure.json',))
        class Held(BaseException): pass
        def cleanup(): raise ValueError('failed')
        with patch.object(fresh,'_hold_unknown',side_effect=Held) as hold:
            with self.assertRaises(Held):
                _cleanup_and_record(NS(cleanup=cleanup,process=None),None,NS(accepted=None),root,images=NS(events=[]))
        hold.assert_called_once_with()
        self.assertEqual(writes['observer-pending.json']['status'],'UNKNOWN')
        self.assertNotIn('process-return.json',writes)

    def test_create_image_failure_keeps_event_until_existing_stop_and_drain(self):
        from app.smoke.stage_b_process import _CreateInfo
        calls=[]
        def refused(event): calls.append('inspect'); raise ValueError('identity unknown')
        job=self.job(refused)
        job.records={}; job.assigned=False
        create=_CreateInfo(); create.file=77; create.process=88
        job._event=NS(code=3,pid=1,tid=2,data=NS(create=create))
        def duplicate(*args): args[3]._obj.value=99; return True
        job.kernel.GetCurrentProcess=lambda:100
        job.kernel.DuplicateHandle=duplicate
        job.kernel.GetProcessTimes=lambda *a:True
        with self.assertRaises(ValueError): job.pump()
        self.assertEqual(job.records,{})
        self.assertEqual(self.continued,[])
        calls.append('existing-stop')
        job.pump()
        self.assertEqual(calls,['inspect','existing-stop'])
        self.assertEqual(self.closed,[77])
        self.assertEqual(len(self.continued),1)
        self.assertIn(1,job.records)

    def startup(self):
        return (dict(kind='startup',pid=1,thread=2,session='nonce',at_ns=5),
                dict(pid=1,tid=2,creation=9,job_total=1,job_active=1,member=True,
                     direct_wait=258,duplicate_wait=258))

    def test_checkpoint_binds_one_startup_to_owner_before_requests(self):
        row,facts=self.startup(); gate=StartupCheckpoint('nonce',lambda:10)
        gate.accept([row],facts); gate.before_target(facts)
        request=dict(kind='request',at_ns=11)
        self.assertEqual(gate.finish([row,request]),[request])
        row['pid']=99; facts['creation']=99
        self.assertEqual(gate.accepted['startup']['pid'],1)
        self.assertEqual(gate.accepted['snapshot']['creation'],9)

    def test_checkpoint_refuses_missing_extra_and_mismatched_startup_without_retry(self):
        row,facts=self.startup()
        bad=[[],[row,row],[dict(row,kind='request')],[dict(row,pid=2)],
             [dict(row,thread=3)],[dict(row,session='foreign')],[dict(row,at_ns=11)]]
        for reports in bad:
            gate=StartupCheckpoint('nonce',lambda:10)
            with self.assertRaises(ValueError): gate.accept(reports,facts)
            with self.assertRaises(ValueError): gate.accept([row],facts)
            self.assertIsNone(gate.accepted)

    def test_checkpoint_refuses_multiple_members_unknown_wait_and_changed_membership(self):
        row,facts=self.startup()
        for field,value in [('job_total',2),('job_active',2),('member',False),
                            ('direct_wait',0xffffffff),('duplicate_wait',0),('creation',0)]:
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    StartupCheckpoint('nonce',lambda:10).accept([row],dict(facts,**{field:value}))
        gate=StartupCheckpoint('nonce',lambda:10)
        with self.assertRaises(ValueError): gate.before_target(facts)
        gate.accept([row],facts)
        with self.assertRaises(ValueError): gate.before_target(dict(facts,job_total=2))

    def test_checkpoint_final_prefix_must_match_and_precede_requests(self):
        row,facts=self.startup(); gate=StartupCheckpoint('nonce',lambda:10); gate.accept([row],facts)
        for reports in ([],[row],[row,row],[dict(row,pid=2),dict(kind='request',at_ns=11)],
                        [row,dict(kind='request',at_ns=9)]):
            with self.assertRaises(ValueError): gate.finish(reports)

    def test_return_from_debugbreak_without_exact_ack_cannot_dispatch_load(self):
        from sqlite_loader_observer import require_startup_ack
        row,facts=self.startup(); gate=StartupCheckpoint('nonce',lambda:10); gate.accept([row],facts)
        require_startup_ack(row,gate.accepted)
        for ack in (None,{},dict(gate.accepted,startup=dict(row,session='other')),
                    dict(gate.accepted,snapshot=dict(facts,job_total=2))):
            with self.assertRaises(ValueError): require_startup_ack(row,ack)

    def test_helper_dispatches_no_load_without_owner_ack_even_if_debugbreak_returns(self):
        from sqlite_observer_native import helper
        from app.smoke import native_release
        from time import monotonic_ns
        for acknowledge in (False,True):
            root=Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])/('ack' if acknowledge else 'no-ack')
            root.mkdir(); loads=[]
            class Fn:
                def __init__(self,fn): self.fn=fn
                def __call__(self,*a): return self.fn(*a)
            def stopped():
                if acknowledge:
                    startup=json.loads((root/'helper.jsonl').read_text())
                    _,facts=self.startup(); facts.update(pid=startup['pid'],tid=startup['thread'])
                    gate=StartupCheckpoint('nonce',monotonic_ns); gate.accept([startup],facts)
                    (root/'checkpoint.json').write_bytes(canonical(gate.accepted))
            kernel=NS(GetModuleHandleW=Fn(lambda *a:0),IsDebuggerPresent=Fn(lambda:1),
                DebugBreak=Fn(stopped),LoadLibraryExW=Fn(lambda *a:loads.append(a) or 100),
                FreeLibrary=Fn(lambda *a:True))
            with patch('ctypes.WinDLL',return_value=kernel),patch('sqlite_observer_native.EVIDENCE_ROOT',str(root)), \
                    patch.object(native_release,'capture_release'),patch.object(native_release,'Release',FakeRelease):
                self.assertEqual(helper(None,'nonce'),0 if acknowledge else 1)
            self.assertEqual(len(loads),4 if acknowledge else 0)
            reports=[json.loads(line) for line in (root/'helper.jsonl').read_text().splitlines()]
            self.assertEqual(reports[-1]['used'],4 if acknowledge else 0)
            self.assertEqual(reports[-1]['failed'],not acknowledge)

    def checkpoint_job(self, callback, *, first=False, second_chance=False, code=0x80000003):
        from app.smoke.stage_b_process import _ProcessRecord
        job=self.job(None)
        job._checkpoint_observer=callback; job._checkpoint_attempted=False; job._checkpoint_accepted=False
        record=_ProcessRecord(1); record.initial_breakpoint=not first
        job.records={1:record}
        job._event=NS(code=1,pid=1,tid=2,data=NS(exception=NS(
            first_chance=not second_chance,record=NS(code=code))))
        return job

    def test_checkpoint_preserves_initial_breakpoint_and_other_exception_rules(self):
        calls=[]
        for first,second,code,expected in [(True,False,0x80000003,0x10002),
                (False,True,0x80000003,0x80010001),(False,False,0xc0000005,0x80010001)]:
            job=self.checkpoint_job(lambda e:calls.append(e),first=first,second_chance=second,code=code)
            job.pump(); self.assertEqual(self.continued[-1][2],expected)
        self.assertEqual(calls,[])
        job=self.checkpoint_job(None); job.pump()
        self.assertEqual(self.continued[-1][2],0x80010001)

    def test_checkpoint_callback_and_continue_failure_do_not_repeat_admission(self):
        calls=[]
        job=self.checkpoint_job(lambda e:calls.append(e))
        job.kernel.ContinueDebugEvent=lambda *a:False
        with self.assertRaises(ValueError): job.pump()
        self.assertEqual(len(calls),1)
        job.kernel.ContinueDebugEvent=lambda *a:True
        job.pump(); self.assertEqual(len(calls),1)
        def bad(e): calls.append('bad'); raise ValueError('refused')
        job=self.checkpoint_job(bad)
        with self.assertRaises(ValueError): job.pump()
        self.assertEqual(self.continued,[])
        # Existing owner terminates FIRST, then drains that same pending event.
        order=['terminate']; job.kernel.ContinueDebugEvent=lambda *a:order.append(a[2]) or True
        job.pump()
        self.assertEqual(order,['terminate',0x80010001])
        self.assertEqual(calls.count('bad'),1)

    def exact_job(self, *, total=1, active=0, wait=0, exited=True):
        from app.smoke.stage_b_process import DiagnosticJob,_ProcessRecord
        job=DiagnosticJob.__new__(DiagnosticJob)
        job._thread=threading.get_ident(); job._event=None; job.assigned=True; job.verified=False
        record=_ProcessRecord(1); record.handle.value=77; record.identity_known=True
        record.created.dwLowDateTime=9; record.exit_seen=exited; record.exit_code=0
        job.records={1:record}; job.accounting=lambda:NS(total=total,active=active)
        job.kernel=NS(WaitForSingleObject=lambda *a:wait)
        process=NS(pid=1,_child_created=True,_handle=88,info=NS(tid=2))
        return job,process

    def test_exact_return_snapshot_is_actual_accounting_and_each_retained_wait(self):
        job,process=self.exact_job()
        self.assertTrue(job.physical_return(process))
        self.assertEqual(job.return_snapshot,dict(scope='debug-tree-exact-handles',job_total=1,job_active=0,
            direct_pid=1,direct_wait=0,members=[dict(pid=1,creation=9,exit_event=0,wait=0)]))
        job.records.clear()
        self.assertEqual(len(job.return_snapshot['members']),1)

    def test_exact_return_never_converts_aggregate_zero_or_unknown_to_individual_proof(self):
        for options in (dict(total=2),dict(active=1),dict(wait=258),dict(exited=False)):
            job,process=self.exact_job(**options)
            self.assertFalse(job.physical_return(process)); self.assertFalse(job.verified)
            self.assertFalse(hasattr(job,'return_snapshot'))
        job,process=self.exact_job(wait=0xffffffff)
        with self.assertRaises(ValueError): job.physical_return(process)
        job,process=self.exact_job(); job._thread=-1
        with self.assertRaises(ValueError): job.physical_return(process)

    def test_live_membership_uses_same_owned_handles_and_creation_time(self):
        job,process=self.exact_job(active=1,wait=258,exited=False)
        job._event=NS(pid=1,tid=2); job.handle=99
        def member(handle,group,result): result._obj.value=1; return True
        def times(handle,*values): values[0]._obj.dwLowDateTime=9; return True
        job.kernel.IsProcessInJob=member; job.kernel.GetProcessTimes=times
        self.assertEqual(job.single_process_snapshot(process),self.startup()[1])
        job.kernel.GetProcessTimes=lambda h,*v:True
        with self.assertRaisesRegex(ValueError,'identity conflict'): job.single_process_snapshot(process)
        job._event.tid=3
        with self.assertRaises(ValueError): job.single_process_snapshot(process)

    def test_real_owner_slot_reset_still_publishes_captured_exact_return(self):
        from app.smoke.stage_b_process import FakeLoadRun
        from sqlite_observer_native import _cleanup_and_record
        job,process=self.exact_job(); job.handle=99; job.verified=True
        job.return_snapshot={'actual':'captured-before-close'}
        order=[]
        job.close=lambda:order.append('job-close')
        process.poll=lambda:0; process.wait=lambda **kw:order.append('process-wait')
        process.close=lambda:order.append('process-close')
        owner=FakeLoadRun(); owner.job=job; owner.process=process
        class Root:
            def __truediv__(self,name): self.name=name; return self
            def write_bytes(self,data): self.data=json.loads(data)
        root=Root()
        _cleanup_and_record(owner,job,NS(accepted={'actual':'checkpoint'}),root)
        self.assertIsNone(owner.job); self.assertIsNone(owner.process)
        self.assertEqual(order,['job-close','process-wait','process-close'])
        self.assertEqual(root.data,dict(exact=job.return_snapshot,owner_cleanup_returned=True,
                                       checkpoint={'actual':'checkpoint'}))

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
