"""Synthetic success counters and existing private-log custody; no runtime I/O."""
from contextlib import contextmanager
import hashlib
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from app.smoke import tts_runtime_inputs as r, tts_first_trial_coordinator as c, tts_entry_assets as assets
from test_tts_eat_io import EatIoTests, exports
from test_tts_stop_diagnostics import StopDiagnosticTests
import test_tts_runtime_inputs as old

SECRET='SYNTHETIC_PRIVATE_PATH_SID_ASSET_NEVER_PUBLISH'


def metrics():
    return dict(version=r.SUCCESS_METRICS, **{key:0 for key in r.SUCCESS_NUMBERS})


def public(value=None):
    return dict(status='RUNTIME_INPUTS_CANDIDATE', admission=False, real_tts='NO_GO',
                complete_profiles=False, runtime_input_metrics=metrics() if value is None else value)


class SuccessMetricsTests(unittest.TestCase):
    def collect(self, bodies, **kwargs):
        return EatIoTests().collect(bodies, with_metrics=True, **kwargs)

    def assert_traces(self, state, bodies):
        m=state.metrics
        physical=[(offset,size) for pe,offset,size in state.fetches if pe]
        self.assertEqual(m['status'],'RECORDED')
        self.assertEqual(m['pe_reads'],len(state.logical))
        self.assertEqual(m['pe_bytes'],sum(size for _,_,size in state.logical))
        self.assertEqual(m['pe_fetch_reads'],len(physical))
        self.assertEqual(m['pe_fetch_bytes'],sum(size for _,size in physical))
        self.assertEqual(m['read_bytes'],sum(map(len,bodies))+m['pe_bytes'])
        self.assertEqual(m['fetch_bytes'],sum(size for _,_,size in state.fetches))
        self.assertEqual(m['files'],len(bodies));self.assertEqual(m['pe_images'],len(bodies))
        self.assertEqual(m['elapsed_ms'],0);self.assertEqual(m['names'],0)
        self.assertEqual(m['limits']['total_pe_reads'],250000)
        self.assertEqual(m['limits']['total_pe_bytes'],128*1024**2)
        self.assertEqual(len(state.closed),len(bodies));self.assertEqual(state.cursor,71)
        self.assertNotIn(SECRET,json.dumps(m));self.assertNotIn('path',m)

    def test_single_image_reports_logical_work_separately_from_fetches(self):
        bodies=[exports()];state=self.collect(bodies)
        self.assert_traces(state,bodies)
        self.assertEqual((state.metrics['pe_reads'],state.metrics['pe_fetch_reads']),(5007,27))
        self.assertEqual((state.metrics['pe_bytes'],state.metrics['pe_fetch_bytes']),(20350,20350))

    def test_multi_image_totals_do_not_reset_per_image(self):
        bodies=[exports(1),exports(257)];state=self.collect(bodies)
        self.assert_traces(state,bodies)
        self.assertEqual(state.metrics['pe_reads'],272)
        self.assertEqual(state.metrics['scope'],'collector-total')

    def test_metrics_leave_candidate_hashes_and_all_entry_checks_unchanged(self):
        for count in (0,1,255,256,257,65536):
            bodies=[exports(count)]
            baseline=EatIoTests().collect(bodies);observed=self.collect(bodies)
            self.assertEqual(c.encoded(baseline.result),c.encoded(observed.result))
            self.assertEqual(baseline.logical,observed.logical)
            self.assertEqual(baseline.fetches,observed.fetches)
            self.assertEqual(baseline.checks,observed.checks)
            self.assertEqual(observed.metrics['pe_reads'],count+7)
            self.assertEqual(observed.result['files'][0]['sha256'],hashlib.sha256(bodies[0]).hexdigest())
            self.assertNotIn('success_metrics',observed.result)

    def test_non_native_hash_and_census_are_in_collection_totals(self):
        body=b'abc';path=r.PYTHON/'synthetic.txt';closed=[]
        @contextmanager
        def reader(_):
            try:yield (42,'a'*32,len(body),100,1),lambda o,n:body[o:o+n],lambda:None
            finally:closed.append(True)
        value=dict(preparation_id='a'*32,profiles=['worker'],targets=[str(path)],runtime_plan={})
        result,m=r.collect(value,(path,),(path.parent,),set(),reader,
            lambda *a:iter((path,path.with_name('other.txt'))),clock=lambda:0,with_metrics=True)
        self.assertEqual((m['files'],m['pe_images'],m['names']),(1,0,2))
        self.assertEqual((m['read_bytes'],m['fetch_bytes'],m['pe_reads'],m['pe_fetch_reads']),(3,3,0,0))
        self.assertEqual(closed,[True]);self.assertFalse(result['admission'])

    def test_success_clock_failure_is_partial_not_zero_or_recorded(self):
        bodies=[exports(1)];calls=[]
        EatIoTests().collect(bodies,clock=lambda:calls.append(1) or 0)
        validation_calls=len(calls)
        for ending in ('raise',float('nan'),float('inf'),-1):
            seen=[]
            def clock():
                seen.append(1)
                if len(seen)<=validation_calls:return 0
                if ending=='raise':raise OSError(SECRET)
                return ending
            state=self.collect(bodies,clock=clock)
            self.assertEqual(state.metrics['status'],'PARTIAL')
            self.assertIsNone(state.metrics['elapsed_ms'])
            self.assertEqual(state.metrics['pe_reads'],8)
            self.assertNotIn(SECRET,json.dumps(state.metrics))

    def test_elapsed_is_collection_time_after_hash_not_a_pe_timer(self):
        elapsed=[0]
        def advance(state,*args):elapsed[0]=1.25
        state=self.collect([exports(1)],trigger=advance,clock=lambda:elapsed[0])
        self.assertEqual(state.metrics['elapsed_ms'],1250)
        self.assertNotIn('image_elapsed_ms',state.metrics)

    def test_whitelist_rejects_unknown_versions_types_and_oversized_numbers(self):
        for value in (None,SECRET,{'version':SECRET}):
            safe=r.safe_success_metrics(value)
            self.assertEqual(safe['status'],'UNKNOWN');self.assertNotIn(SECRET,json.dumps(safe))
        for bad in (True,-1,2**64,float('nan'),float('inf'),SECRET):
            value=dict(metrics(),pe_reads=bad,path=SECRET,exception=SECRET,limits={'path':SECRET})
            safe=r.safe_success_metrics(value)
            self.assertEqual(safe['status'],'PARTIAL');self.assertIsNone(safe['pe_reads'])
            self.assertNotIn(SECRET,json.dumps(safe,allow_nan=False))
        self.assertIsNone(r.safe_success_metrics(dict(metrics(),pe_reads=250001))['pe_reads'])

    def test_read_and_byte_budget_boundaries_still_refuse_before_extra_io(self):
        body=exports(33);baseline=self.collect([body]);needed=baseline.metrics['pe_reads']
        for limit in (needed-1,needed):
            with patch.object(r,'MAX_PE_READS',limit):state=self.collect([body])
            if limit<needed:
                self.assertEqual(state.failure['diagnostic']['reason'],'PE_TOTAL_READ_BUDGET')
                self.assertFalse(hasattr(state,'metrics'))
            else:self.assertEqual(state.metrics['pe_reads'],needed)
        needed_bytes=baseline.metrics['pe_bytes']
        with patch.object(r,'MAX_PE_BYTES',needed_bytes-1):state=self.collect([body])
        self.assertFalse(hasattr(state,'metrics'));self.assertTrue(state.failure['diagnostic']['reason'].endswith('BYTE_BUDGET'))
        self.assertEqual((r.MAX_PE_READS,r.MAX_PE_BYTES),(250000,128*1024**2))

    def test_cancel_identity_and_native_unknown_do_not_emit_success_metrics(self):
        for mode in ('cancel','identity','thread','restore'):
            def trigger(state,offset,*args):
                if offset==0x304:
                    if mode=='cancel':state.cancelled=True
                    if mode=='identity':state.changed=True
            if mode=='restore':
                with self.assertRaises(BaseException) as caught:self.collect([exports(257)],kernel_mode=mode)
                self.assertNotIsInstance(caught.exception,Exception)
            else:
                state=self.collect([exports(257)],trigger=trigger,kernel_mode='thread' if mode=='thread' else None)
                self.assertTrue(hasattr(state,'failure'));self.assertFalse(hasattr(state,'metrics'))
                self.assertEqual(len(state.closed),1)


class SuccessMetricsOwnerTests(unittest.TestCase):
    def sink(self,mode='normal'):
        return StopDiagnosticTests().sink(mode)

    def test_candidate_file_stays_unchanged_and_metrics_return_only_after_source_release(self):
        value=old.recipe();helper=old.InputTests();owner=helper.owner(value);saved=[];events=[]
        @contextmanager
        def read(path,**kw):
            try:yield (42,'a'*32,3,100,1),lambda o,n:b'abc'[o:o+n],lambda:None
            finally:events.append('reader-return')
        owner.writer=lambda p,b:saved.append((p,json.loads(b)))
        with patch.object(assets,'retain_items',helper.source_scope()),patch.object(owner,'host'), \
                patch.object(owner,'_runtime_input_reader',read),patch.object(owner,'_runtime_input_names',return_value=iter(())):
            result=owner.prepare_runtime_inputs(value)
            with self.assertRaises(c.TrialStopped):owner.prepare_runtime_inputs(value)
        self.assertEqual(events,['reader-return']);self.assertEqual(len(saved),1)
        self.assertNotIn('success_metrics',saved[0][1]);self.assertIn('success_metrics',result)
        self.assertEqual(result['success_metrics']['read_bytes'],3)
        self.assertFalse(result['admission']);self.assertFalse(saved[0][1]['source_activation'])

    def test_record_uses_same_private_stream_and_is_not_an_outer_return_witness(self):
        sink=self.sink();value=metrics();value.update(path=SECRET,exception=SECRET)
        with patch.object(c.os,'fsync') as sync:result=c.record_input_success(sink,public(value))
        record=json.loads(sink.getvalue().split(b'\n')[1])
        self.assertEqual(record['version'],'runtime-input-success-record-v1')
        self.assertEqual(result['metrics_storage'],'SAVED');self.assertEqual(result['status'],'RUNTIME_INPUTS_CANDIDATE')
        self.assertFalse(record['outer_returned']);self.assertNotIn('outer_returned',result)
        self.assertNotIn(SECRET,str(sink.getvalue()));self.assertNotIn(SECRET,json.dumps(result))
        self.assertLessEqual(len(sink.getvalue())-13,8192);sync.assert_called_once_with(42)

    def test_storage_failures_preserve_candidate_but_stop_without_retry(self):
        for mode in ('write','short','flush','fsync','serialize','oversize'):
            sink=self.sink(mode)
            with patch.object(c.os,'fsync',side_effect=OSError(SECRET) if mode=='fsync' else None), \
                    patch.object(c,'encoded',side_effect=RuntimeError(SECRET) if mode=='serialize' else None,
                        wraps=c.encoded if mode not in {'serialize','oversize'} else None,
                        **({'return_value':b'x'*8192} if mode=='oversize' else {})), \
                    patch.object(sink,'write',wraps=sink.write) as write:
                result=c.record_input_success(sink,public())
            self.assertEqual(result['status'],'STOPPED');self.assertEqual(result['metrics_storage'],'UNKNOWN')
            self.assertEqual(result['phase'],'runtime_input_metrics');self.assertFalse(result['admission'])
            self.assertLessEqual(write.call_count,1);self.assertNotIn(SECRET,json.dumps(result))

    def test_unknown_or_partial_metrics_never_issue_success(self):
        for value in ({},dict(metrics(),elapsed_ms=None),dict(metrics(),pe_reads=250001)):
            sink=self.sink()
            with patch.object(c.os,'fsync'):result=c.record_input_success(sink,public(value))
            self.assertEqual(result['status'],'STOPPED');self.assertEqual(result['metrics_storage'],'SAVED')
            self.assertIn(result['runtime_input_metrics']['status'],{'UNKNOWN','PARTIAL'})

    def test_original_stop_and_other_paths_do_not_write_success_record(self):
        for status in ('STOPPED','SUCCEEDED','RECIPE_SAVED','RUNTIME_PARENT_LAYOUT_CANDIDATE'):
            value=dict(status=status);sink=self.sink();before=sink.getvalue()
            self.assertIs(c.record_input_success(sink,value),value);self.assertEqual(sink.getvalue(),before)

    def test_baseexception_hold_is_never_swallowed_by_record_writer(self):
        class Hold(BaseException):pass
        with patch.object(c.os,'fsync',side_effect=Hold()):
            with self.assertRaises(Hold):c.record_input_success(self.sink(),public())

    def test_launch_records_before_recipe_and_owner_return_and_preserves_unknown(self):
        value=old.recipe()
        class Hold(BaseException):pass
        for mode in ('normal','write','recipe-failure','log-unknown','launch-unknown'):
            events=[];sink=self.sink('write' if mode=='write' else 'normal');saved=[]
            class Binding(c.NativeBindings):
                @contextmanager
                def launch_directory(self,*a):
                    try:yield
                    finally:
                        events.append('launch-return')
                        if mode=='launch-unknown':raise Hold()
                @contextmanager
                def private_recipe(self,*a):
                    yield value;events.append('recipe-return')
                    if mode=='recipe-failure':raise OSError(SECRET)
                def prepare_runtime_inputs(self,*a):
                    return dict(preparation_id=value['preparation_id'],success_metrics=metrics())
            @contextmanager
            def log(*a):
                try:yield sink
                finally:
                    saved.append(sink.getvalue());events.append('log-return')
                    if mode=='log-unknown':raise Hold()
            @contextmanager
            def stdio(*a,**kw):yield
            with patch.object(c,'exclusive_stream',log),patch.object(c,'protected_stdio',stdio), \
                    patch.object(c.os,'fsync',side_effect=lambda _:events.append('saved')):
                call=lambda:c.launch(value['launch_directory'],lambda *a:True,lambda *a:None,
                    bindings_type=lambda *a:Binding(*a,writer=lambda *a:None))
                if mode.endswith('unknown'):
                    with self.assertRaises(Hold):call()
                else:
                    result=call();self.assertTrue(result['outer_returned'])
                    self.assertEqual(result['status'],'RUNTIME_INPUTS_CANDIDATE' if mode=='normal' else 'STOPPED')
            if mode!='write':
                record=json.loads(saved[0].split(b'\n')[1]);self.assertFalse(record['outer_returned'])
                self.assertLess(events.index('saved'),events.index('recipe-return'))
            self.assertLess(events.index('recipe-return'),events.index('launch-return'))
