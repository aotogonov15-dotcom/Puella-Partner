"""Product candidate-only preparation. Saved catalog + synthetic readers only."""
from contextlib import contextmanager
import hashlib
import io
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.smoke import tts_runtime_inputs as r
from app.smoke import tts_first_trial_coordinator as c
from app.smoke import tts_entry_assets as assets
from test_tts_runtime_trust import _pe

SAVED_PLAN = None


def recipe():
    assert SAVED_PLAN is not None
    plan = SAVED_PLAN
    target = next(row['target'] for row in plan['profiles']['worker']['inputs'] if row['target'].endswith('entry_policy.py'))
    source = b'_APPROVED_REAL_PIN = None\n'
    return dict(stage=r.STAGE, launch_directory=str(r.REPO/'outputs'/('real-tts-inputs-'+'a'*32)), preparation_id='a'*32,
                closed_source=c.pin(r.REPO/'app/smoke/tts_real_entry.py', source, 'source'),
                runtime_plan=plan, profiles=['worker'], targets=[target])


class InputTests(unittest.TestCase):
    def test_saved_fixed_plan_accepts_only_exact_finite_target_subset(self):
        value=recipe(); directory=Path(value['launch_directory'])
        paths, dirs, native=r.validate_spec(value,directory)
        self.assertEqual([str(p) for p in paths],value['targets'])
        for profiles in (['parent'],['worker'],['parent','worker']):
            selected=dict(value,profiles=profiles,targets=sorted({row['target'] for profile in profiles
                          for row in value['runtime_plan']['profiles'][profile]['inputs']}))
            all_paths,_,_=r.validate_spec(selected,directory)
            self.assertEqual(len(all_paths),len(selected['targets']))
        for change in ('digest','outside','old_evidence','alias','duplicate','extra_fields','source_pin'):
            other=json.loads(c.encoded(value))
            if change=='digest':other['runtime_plan']['execution']='PASS'
            elif change=='outside':other['targets']=['C:\\outside\\x.py']
            elif change=='old_evidence':other['targets']=[str(r.REPO/'outputs/public-runtime-bounded-02/host.json')]
            elif change=='alias':other['targets']=[other['targets'][0].upper()]
            elif change=='duplicate':other['targets']*=2
            elif change=='extra_fields':other['allow_unpinned']=True
            else:other['closed_source']['kind']='seal'
            with self.subTest(change=change), self.assertRaises(ValueError):r.validate_spec(other,directory)

    def readers(self, bodies, *, changed=False, short=False, close_error=None):
        calls=[]
        @contextmanager
        def read(path, **kwargs):
            body=bodies[path]
            def at(offset,size):
                calls.append((path,offset,size))
                return body[offset:offset+size-(1 if short and size else 0)]
            def recheck():
                if changed:raise ValueError('synthetic identity difference')
            try:
                yield (42,'a'*32,len(body),100,1),at,recheck
            finally:
                if close_error:raise close_error
        return read,calls

    def test_candidate_hash_pe_metadata_and_syntax_are_not_admission(self):
        value=recipe()
        paths=(r.REPO/'app/synthetic-invalid.py',r.PYTHON/'DLLs/synthetic.dll',r.SITE/'synthetic.dist-info/METADATA')
        bodies={paths[0]:b'def not_valid(',paths[1]:_pe(),paths[2]:b'Name: synthetic\nVersion: 1\n\n'}
        read,calls=self.readers(bodies)
        result=r.collect(value,paths,(),set(),read,lambda *a:(),clock=lambda:1)
        self.assertEqual(result['files'][0]['sha256'],hashlib.sha256(bodies[paths[0]]).hexdigest())
        self.assertIn('pe',result['files'][1]);self.assertEqual(result['files'][2]['package']['Name'],['synthetic'])
        self.assertFalse(result['admission']);self.assertFalse(result['complete_profiles'])
        self.assertFalse(result['source_activation']);self.assertEqual(result['real_tts'],'NO_GO')
        self.assertNotIn('runtime_contract',result);self.assertNotIn('inventory',result)
        from app.smoke.tts_runtime_trust import validate_runtime_contract
        with self.assertRaises(ValueError):validate_runtime_contract(result)

    def test_cancel_deadline_and_byte_limits_precede_the_next_read(self):
        value=recipe();path=r.REPO/'app/synthetic.py';bodies={path:b'1234'}
        for mode in ('cancel','deadline','bytes','file_size'):
            read,calls=self.readers(bodies)
            ticks=iter((0,901)) if mode=='deadline' else None
            with patch.object(r,'MAX_READ',3 if mode=='bytes' else r.MAX_READ), \
                    patch.object(r,'MAX_FILE',3 if mode=='file_size' else r.MAX_FILE):
                with self.subTest(mode=mode),self.assertRaises(r.CandidateFailure):
                    r.collect(value,(path,),(),set(),read,lambda *a:(),
                              cancelled=lambda:mode=='cancel',clock=(lambda:next(ticks)) if ticks else (lambda:0))
            self.assertEqual(calls,[])

    def test_first_failure_is_preserved_across_later_reader_failure(self):
        value=recipe();path=r.REPO/'app/synthetic.py'
        read,calls=self.readers({path:b'abc'},short=True,close_error=OSError('synthetic close failure'))
        with self.assertRaises(r.CandidateFailure) as captured:
            r.collect(value,(path,),(),set(),read,lambda *a:(),clock=lambda:0)
        self.assertEqual(captured.exception.facts['phase'],'candidate_hash')
        class HoldFrame(BaseException):pass
        read,calls=self.readers({path:b'abc'},close_error=HoldFrame())
        with self.assertRaises(HoldFrame):r.collect(value,(path,),(),set(),read,lambda *a:(),clock=lambda:0)

    def test_identity_change_extra_native_missing_and_no_undeclared_body_read(self):
        value=recipe();path=r.PYTHON/'DLLs/synthetic.dll';other=path.with_name('unknown.dll')
        for names in ([],[path,other]):
            read,calls=self.readers({path:_pe()})
            with self.assertRaises(r.CandidateFailure):
                r.collect(value,(path,),(path.parent,),{path},read,lambda *a:iter(names),clock=lambda:0)
            self.assertTrue(all(row[0]==path for row in calls))
        read,calls=self.readers({path:_pe()},changed=True)
        with self.assertRaises(r.CandidateFailure):r.collect(value,(path,),(),{path},read,lambda *a:(),clock=lambda:0)

    def owner(self, value):
        owner=c.NativeBindings(lambda *a:True,lambda *a:None,writer=lambda *a:None)
        owner.launch_record=b'{"synthetic":"launch"}'
        owner._runtime_input_scope=dict(raw=c.encoded(value),directory=Path(value['launch_directory']),
                                        creator=threading.get_ident(),used=False)
        return owner

    def source_scope(self, *, mismatch=False, body=b'_APPROVED_REAL_PIN = None\n', unknown=None):
        @contextmanager
        def held(items, **kwargs):
            if mismatch:raise ValueError('synthetic source hash mismatch')
            assets.check_item(Path(items[0]['path']),items[0],b'',file=io.BytesIO(body))
            if 'inspect' in kwargs:kwargs['inspect'](lambda path,offset,size:body[offset:offset+size])
            yield lambda:None
            if unknown:raise unknown
        return held

    def test_native_binding_source_pin_closed_scope_and_one_use_before_runtime(self):
        value=recipe(); owner=self.owner(value); calls=[]
        @contextmanager
        def read(path, **kwargs):
            calls.append(path)
            yield (42,'a'*32,3,100,1),lambda o,n:b'abc'[o:o+n],lambda:None
        saved=[];owner.writer=lambda p,b:saved.append((p,json.loads(b)))
        with patch.object(assets,'retain_items',self.source_scope()),patch.object(owner,'host'), \
                patch.object(owner,'_runtime_input_reader',read),patch.object(owner,'_runtime_input_names',return_value=iter(())):
            result=owner.prepare_runtime_inputs(value)
            with self.assertRaises(c.TrialStopped):owner.prepare_runtime_inputs(value)
            owner._runtime_input_scope['used']=False  # even a new recipe scope cannot retry this Launch
            with self.assertRaises(c.TrialStopped):owner.prepare_runtime_inputs(value)
        self.assertFalse(result['admission']);self.assertEqual(len(calls),1)
        self.assertEqual(saved[0][0].name,'runtime-inputs.candidate.json')
        self.assertIsNone(__import__('app.smoke.tts_real_entry',fromlist=['_APPROVED_REAL_PIN'])._APPROVED_REAL_PIN)
        for mode in ('missing','thread','generation','pin','active'):
            owner=self.owner(value)
            if mode=='missing':owner._runtime_input_scope=None
            if mode=='thread':owner._runtime_input_scope['creator']+=1
            if mode=='generation':owner._runtime_input_scope['raw']=b'changed generation'
            body=b'_APPROVED_REAL_PIN = b"active"\n' if mode=='active' else b'_APPROVED_REAL_PIN = None\n'
            observed=json.loads(c.encoded(value))
            if mode=='active':
                observed['closed_source']=c.pin(r.REPO/'app/smoke/tts_real_entry.py',body,'source')
                owner._runtime_input_scope['raw']=c.encoded(observed)
            with patch.object(assets,'retain_items',self.source_scope(mismatch=mode=='pin',body=body)), \
                    patch.object(owner,'host'),patch.object(owner,'_runtime_input_reader') as reader:
                with self.subTest(mode=mode),self.assertRaises((ValueError,c.TrialStopped)):
                    owner.prepare_runtime_inputs(observed)
                reader.assert_not_called()

    def test_candidate_branch_ends_before_normal_product_owners(self):
        value=recipe();owner=self.owner(value)
        owner.prepare_runtime_inputs=lambda recipe:dict(preparation_id=recipe['preparation_id'])
        with patch.object(owner,'parent_scope') as parent,patch.object(owner,'prepare') as assets_prepare, \
                patch.object(owner,'gui') as gui:
            result=c.coordinate(value,owner)
        self.assertEqual(result['status'],'RUNTIME_INPUTS_CANDIDATE');self.assertFalse(result['admission'])
        parent.assert_not_called();assets_prepare.assert_not_called();gui.assert_not_called()

    def test_source_cleanup_unknown_cannot_return_candidate_success(self):
        value=recipe();owner=self.owner(value)
        class HoldFrame(BaseException):pass
        fake=dict(preparation_id=value['preparation_id'],admission=False)
        with patch.object(assets,'retain_items',self.source_scope(unknown=HoldFrame())), \
                patch.object(owner,'host'),patch.object(r,'collect',return_value=(fake,{})):
            with self.assertRaises(HoldFrame):c.coordinate(value,owner)

    def test_private_recipe_retains_exact_generation_then_invalidates_it(self):
        from app.smoke import stage_b_dependencies as dep
        value=recipe();raw=c.encoded(value);directory=Path(value['launch_directory'])
        owner=c.NativeBindings(None,lambda *a:None);events=[]
        @contextmanager
        def opened(*args,**kwargs):
            events.append('open')
            try:yield 42,io.BytesIO(raw)
            finally:events.append('close')
        snap=(42,'a'*32,len(raw),100,1)
        with patch.object(dep,'dependency_path',lambda p:p),patch.object(dep,'_opened',opened), \
                patch.object(dep,'_snapshot',return_value=snap),patch.object(owner,'recipe_acl') as acl:
            with owner.private_recipe(directory) as observed:
                self.assertEqual(observed,value);self.assertEqual(owner._runtime_input_scope['raw'],raw)
                with self.assertRaises(c.TrialStopped):
                    with owner.private_recipe(directory):pass
            self.assertIsNone(owner._runtime_input_scope);self.assertEqual(acl.call_count,2)
        self.assertEqual(events,['open','open','close','close'])
        with patch.object(dep,'dependency_path',lambda p:p),patch.object(dep,'_opened',opened), \
                patch.object(dep,'_snapshot',side_effect=[snap,snap,(*snap[:3],101,1)]),patch.object(owner,'recipe_acl'):
            with self.assertRaises(c.TrialStopped):
                with owner.private_recipe(directory):pass
            self.assertIsNone(owner._runtime_input_scope)
        with self.assertRaises(c.TrialStopped):owner.prepare_runtime_inputs(value)

    def test_native_reader_ancestor_same_handle_identity_and_borrow_lifetime(self):
        from app.smoke import stage_b_dependencies as dep
        path=r.REPO/'app/synthetic.py';owner=c.NativeBindings(None,lambda *a:None);events=[]
        @contextmanager
        def ancestors(items,**kwargs):
            self.assertEqual(items,[]);self.assertEqual(kwargs['directories'],(path.parent,))
            events.append('ancestors')
            try:yield lambda:None
            finally:events.append('ancestors_returned')
        reader=SimpleNamespace(read_at=lambda offset,size:b'abc'[offset:offset+size])
        @contextmanager
        def retained(observed,*args,**kwargs):
            self.assertEqual(observed,path);self.assertEqual(events,['ancestors'])
            events.append('leaf')
            try:yield 42,reader
            finally:events.append('leaf_returned')
        snap=(42,'a'*32,3,100,1)
        with patch.object(assets,'retain_items',ancestors),patch.object(dep,'dependency_path',side_effect=AssertionError('no transient directory HANDLE')), \
                patch.object(dep,'_retained',retained),patch.object(dep,'_snapshot',return_value=snap) as snapshot:
            with owner._runtime_input_reader(path,cancelled=lambda:False) as (before,read,recheck):
                self.assertEqual(before,snap);self.assertEqual(read(0,3),b'abc')
                with patch.object(threading,'get_ident',return_value=-1),self.assertRaises(c.TrialStopped):read(0,3)
            with self.assertRaises(c.TrialStopped):read(0,3)
            self.assertTrue(all(call.args==(42,reader,path) for call in snapshot.call_args_list))
        self.assertEqual(events,['ancestors','leaf','leaf_returned','ancestors_returned'])

    def test_native_reader_reparse_and_unknown_are_never_success(self):
        from app.smoke import stage_b_dependencies as dep
        owner=c.NativeBindings(None,lambda *a:None);path=r.REPO/'app/synthetic.py'
        with patch.object(assets,'retain_items') as hold:
            with self.assertRaises(ValueError):
                with owner._runtime_input_reader(str(path.parent)+'/../x.py',cancelled=lambda:False):pass
            hold.assert_not_called()
        class HoldFrame(BaseException):pass
        @contextmanager
        def held(*a,**kw):yield lambda:None
        closed=[]
        @contextmanager
        def reparse(*a,**kw):
            try:yield 42,SimpleNamespace()
            finally:closed.append(42)
        with patch.object(assets,'retain_items',held),patch.object(dep,'_retained',reparse), \
                patch.object(dep,'_snapshot',side_effect=ValueError('synthetic reparse or alias leaf')):
            with self.assertRaises(ValueError):
                with owner._runtime_input_reader(path,cancelled=lambda:False):pass
        self.assertEqual(closed,[42])
        @contextmanager
        def unknown(*a,**kw):
            yield 42,SimpleNamespace(read_at=lambda *a:b'abc')
            raise HoldFrame()
        with patch.object(dep,'dependency_path',lambda p:p),patch.object(assets,'retain_items',held), \
                patch.object(dep,'_retained',unknown),patch.object(dep,'_snapshot',return_value=(42,'a'*32,3,100,1)):
            with self.assertRaises(HoldFrame):
                with owner._runtime_input_reader(path,cancelled=lambda:False):pass

    def census_kernel(self, rows, *, first_error=None, next_error=18, close_result=True):
        import ctypes
        rows=iter(rows);last=[0]
        def fill(pointer):
            name,attributes=next(rows)
            pointer._obj.name=name;pointer._obj.attributes=attributes
        def first(pattern,pointer):
            if isinstance(first_error,Exception):raise first_error
            if first_error is not None:last[0]=first_error;return ctypes.c_void_p(-1).value
            fill(pointer);return 42
        def next_file(handle,pointer):
            self.assertEqual(handle,42)
            try:fill(pointer);return True
            except StopIteration:last[0]=next_error;return False
        def close(handle):
            self.assertEqual(handle,42)
            if isinstance(close_result,Exception):raise close_result
            return close_result
        return SimpleNamespace(FindFirstFileW=Mock(side_effect=first),FindNextFileW=Mock(side_effect=next_file),
                               FindClose=Mock(side_effect=close)),last

    def test_native_census_ancestor_limit_reparse_and_return(self):
        import ctypes
        from app.smoke import paths as paths_module
        owner=c.NativeBindings(None,lambda *a:None);directory=r.PYTHON/'DLLs';events=[]
        @contextmanager
        def held(items,**kw):
            self.assertEqual(kw['directories'],(directory,));events.append('held')
            try:yield lambda:None
            finally:events.append('returned')
        for mode in ('normal','limit','cancel','reparse','device','nested','traversal','dot_alias',
                     'next_error','early_close','consumer_cancel','consumer_thread'):
            cancelled=[mode=='cancel']
            rows=[('.',0x10),('..',0x10),('x.dll',0)]
            if mode in {'reparse','device'}:rows[-1]=('x.dll',0x400 if mode=='reparse' else 0x40)
            if mode=='nested':rows[-1]=('nested/x.dll',0)
            if mode=='traversal':rows[-1]=('../x.dll',0)
            if mode=='dot_alias':rows[-1]=('./x.dll',0)
            kernel,last=self.census_kernel(rows,next_error=5 if mode=='next_error' else 18)
            with self.subTest(mode=mode),patch.object(assets,'retain_items',held), \
                    patch.object(paths_module,'_kernel32',kernel),patch.object(ctypes,'get_last_error',lambda:last[0]):
                iterator=owner._runtime_input_names(directory,0 if mode=='limit' else 1,cancelled=lambda:cancelled[0])
                if mode=='early_close':self.assertEqual(next(iterator),directory/'x.dll');iterator.close()
                elif mode.startswith('consumer_'):
                    self.assertEqual(next(iterator),directory/'x.dll');calls=kernel.FindNextFileW.call_count
                    if mode=='consumer_cancel':
                        cancelled[0]=True
                        with self.assertRaises(c.TrialStopped):next(iterator)
                    else:
                        with patch.object(threading,'get_ident',return_value=-1),self.assertRaises(c.TrialStopped):next(iterator)
                    self.assertEqual(kernel.FindNextFileW.call_count,calls)
                elif mode=='normal':self.assertEqual(list(iterator),[directory/'x.dll'])
                else:
                    with self.assertRaises((ValueError,c.TrialStopped)):list(iterator)
                kernel.FindClose.assert_called_once_with(42)
                self.assertEqual(kernel.FindFirstFileW.call_args.args[0],str(directory/'*'))
                self.assertEqual(ctypes.sizeof(kernel.FindFirstFileW.call_args.args[1]._obj),592)
        self.assertEqual(events,['held','returned']*12)

    def test_native_census_acquire_close_unknown_and_empty_are_distinct(self):
        import ctypes
        from app.smoke import paths as paths_module
        from app.services import fresh_private_directory as custody
        class HoldFrame(BaseException):pass
        @contextmanager
        def held(*a,**kw):yield lambda:None
        reasons=[];owner=c.NativeBindings(None,lambda *a:None);directory=r.PYTHON/'DLLs'
        def hold(notify,reason):reasons.append(reason);raise HoldFrame()
        for mode in ('empty','open_error','open_unknown','close_false','close_exception'):
            first_error=2 if mode=='empty' else 5 if mode=='open_error' else OSError('synthetic') if mode=='open_unknown' else None
            closed=False if mode=='close_false' else OSError('synthetic') if mode=='close_exception' else True
            kernel,last=self.census_kernel([('x.dll',0)],first_error=first_error,close_result=closed)
            with self.subTest(mode=mode),patch.object(assets,'retain_items',held),patch.object(paths_module,'_kernel32',kernel), \
                    patch.object(ctypes,'get_last_error',lambda:last[0]),patch.object(custody,'_hold_reported',hold):
                call=lambda:list(owner._runtime_input_names(directory,1,cancelled=lambda:False))
                if mode=='empty':self.assertEqual(call(),[])
                elif mode=='open_error':
                    with self.assertRaises(c.TrialStopped):call()
                else:
                    with self.assertRaises(HoldFrame):call()
            self.assertEqual(kernel.FindClose.call_count,1 if mode.startswith('close') else 0)
        self.assertEqual(reasons,['census_open_unknown','census_close_unknown','census_close_unknown'])

    def test_metadata_missing_duplicate_empty_and_crlf(self):
        value=recipe();path=r.SITE/'synthetic.dist-info/METADATA'
        for body in (b'Name: x\n\n',b'Name: x\nVersion: 1\nVersion: 2\n\n',b'Name: \nVersion: 1\n\n'):
            read,_=self.readers({path:body})
            with self.assertRaises(r.CandidateFailure) as captured:
                r.collect(value,(path,),(),set(),read,lambda *a:(),clock=lambda:0)
            self.assertEqual(captured.exception.facts['phase'],'candidate_metadata')
        body=b'Name: x\r\nVersion: 1\r\n\r\nName: description text\r\n'
        read,_=self.readers({path:body})
        result=r.collect(value,(path,),(),set(),read,lambda *a:(),clock=lambda:0)
        self.assertEqual(result['files'][0]['package'],dict(Name=['x'],Version=['1']))

    def test_stop_fixed_facts_and_partial_write_cannot_issue_success(self):
        value=recipe();owner=self.owner(value)
        owner.writer=lambda *a:(_ for _ in ()).throw(OSError('SYNTHETIC_PRIVATE_NEVER_PUBLISH'))
        fake=dict(preparation_id=value['preparation_id'],admission=False)
        with patch.object(assets,'retain_items',self.source_scope()),patch.object(owner,'host'),patch.object(r,'collect',return_value=(fake,{})):
            result=c.coordinate(value,owner)
        self.assertEqual(result['status'],'STOPPED');self.assertNotIn('SYNTHETIC_PRIVATE',str(result))
        owner=self.owner(value)
        owner.prepare_runtime_inputs=lambda recipe:(_ for _ in ()).throw(r.CandidateFailure(dict(phase='candidate_open',files=0),OSError('private')))
        result=c.coordinate(value,owner)
        self.assertEqual(result['runtime_inputs'],dict(phase='candidate_open',files=0,error_type='OSError'))

    def test_normal_coordinator_still_requires_parent_custody_before_assets(self):
        owner=c.NativeBindings(None,lambda *a:None)
        @contextmanager
        def refused(*a):raise ValueError('synthetic unreviewed parent');yield
        with patch.object(owner,'parent_scope',refused),patch.object(owner,'prepare') as prepare, \
                patch.object(owner,'prepare_runtime_inputs') as candidate:
            result=c.coordinate(dict(plan={}),owner)
        self.assertEqual(result['status'],'STOPPED');self.assertEqual(result['phase'],'parent_custody')
        prepare.assert_not_called();candidate.assert_not_called()

    def test_candidate_save_uses_existing_writer_readback_and_no_admission(self):
        from app.smoke import stage_b_dependencies as dep
        from app.services import emergency_files
        value=recipe();raw=c.encoded(value);directory=Path(value['launch_directory']);saved=[]
        owner=c.NativeBindings(None,None,writer=lambda p,b:saved.append((p,b)))
        @contextmanager
        def destination(*a):yield
        @contextmanager
        def opened(*a,**kw):yield 42,io.BytesIO(raw)
        with patch.object(emergency_files,'WindowsPrivacy',lambda **kw:object()), \
                patch.object(owner,'recipe_destination',destination),patch.object(dep,'_opened',opened), \
                patch.object(dep,'_snapshot',return_value=(42,'a'*32,len(raw),100,1)), \
                patch.object(owner,'recipe_input_acl'),patch.object(c,'check_dependency_sets') as admission:
            owner.save_recipe(directory,raw)
            self.assertEqual(saved,[(directory/'recipe.json',raw)]);admission.assert_not_called()
            value['runtime_plan']=dict(value['runtime_plan'],contract='other')
            with self.assertRaises(ValueError):owner.save_recipe(directory,c.encoded(value))
            self.assertEqual(len(saved),1)

    def test_public_candidate_witness_waits_for_all_outer_scopes(self):
        value=recipe();directory=Path(value['launch_directory'])
        class HoldFrame(BaseException):pass
        for mode in ('normal','recipe_return_failed','recipe_return_unknown','launch_return_failed'):
            events=[]
            class Binding(c.NativeBindings):
                @contextmanager
                def launch_directory(self,*a):
                    events.append('launch_enter')
                    try:yield
                    finally:
                        events.append('launch_return')
                        if mode=='launch_return_failed':raise OSError('synthetic')
                @contextmanager
                def private_recipe(self,*a):
                    yield value
                    events.append('recipe_return')
                    if mode=='recipe_return_failed':raise OSError('synthetic')
                    if mode=='recipe_return_unknown':raise HoldFrame()
                def prepare_runtime_inputs(self,*a):
                    events.append('candidate_prepared')
                    return dict(preparation_id=value['preparation_id'], success_metrics=dict(
                        version=r.SUCCESS_METRICS, **{key:0 for key in r.SUCCESS_NUMBERS}))
            class Log(io.BytesIO):
                def fileno(self):return 42
            @contextmanager
            def noop(*a,**kw):yield Log()
            with patch.object(c,'exclusive_stream',noop),patch.object(c,'protected_stdio',noop),patch.object(c.os,'fsync'):
                call=lambda:c.launch(directory,lambda *a:True,lambda *a:None,
                    bindings_type=lambda *a:Binding(*a,writer=lambda *a:None))
                if mode=='recipe_return_unknown':
                    with self.assertRaises(HoldFrame):call()
                    continue
                result=call()
            self.assertTrue(result['outer_returned'])
            self.assertEqual(result['status'],'RUNTIME_INPUTS_CANDIDATE' if mode=='normal' else 'STOPPED')
            self.assertLess(events.index('candidate_prepared'),events.index('recipe_return'))
            self.assertLess(events.index('recipe_return'),events.index('launch_return'))
