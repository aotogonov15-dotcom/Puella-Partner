"""Synthetic failure classification/persistence; never opens installed runtime."""
from contextlib import contextmanager
import io
import json
import struct
import unittest
from unittest.mock import patch

from app.smoke import tts_runtime_inputs as r, tts_runtime_dependencies as d, tts_first_trial_coordinator as c
from app.smoke.paths import IsolationError
from test_tts_runtime_dependencies import pe_image
from test_tts_pe_uses import image
import test_tts_runtime_inputs as old

SECRET='SYNTHETIC_PRIVATE_PATH_SID_ASSET_NEVER_PUBLISH'


class StopDiagnosticTests(unittest.TestCase):
    def stopped(self, body=None, *, pe_read=None, clock=lambda:0, cancelled=lambda:False, **kwargs):
        body=pe_image() if body is None else body
        path=r.PYTHON/'DLLs/synthetic.dll'; calls=[];closed=[]
        @contextmanager
        def reader(path):
            def at(offset,size):
                calls.append((offset,size))
                return pe_read(offset,size) if pe_read and len(calls)>1 else body[offset:offset+size]
            try:yield (42,'a'*32,len(body),100,1),at,lambda:None
            finally:closed.append(True)
        with self.assertRaises(r.CandidateFailure) as caught:
            r.collect(old.recipe(),(path,),(),{path},reader,lambda *a:(),clock=clock,cancelled=cancelled,**kwargs)
        self.assertEqual(closed,[True])
        result=c._stopped(caught.exception,'runtime_inputs')
        self.assertEqual(result['status'],'STOPPED');self.assertNotIn(SECRET,json.dumps(result))
        return result['runtime_inputs'],calls

    def test_parser_fixed_reasons_and_observed_limits_keep_default_rejections(self):
        cases=[]
        raw=bytearray(pe_image());raw[0:2]=b'ZZ';cases.append((bytes(raw),'PE_DOS_SIGNATURE','PE DOS header missing'))
        raw=bytearray(pe_image());struct.pack_into('<H',raw,0x84,0x14c);cases.append((bytes(raw),'PE_MACHINE','PE AMD64 optional header required'))
        raw=bytearray(pe_image(forwarder='peer.F'));struct.pack_into('<I',raw,0x98+116,1048577)
        cases.append((bytes(raw),'PE_EXPORT_DIRECTORY_LIMIT','PE export directory limit'))
        raw=bytearray(pe_image(forwarder='peer.F'));struct.pack_into('<I',raw,0x700+20,65537)
        cases.append((bytes(raw),'PE_EXPORT_FUNCTION_LIMIT','PE export limit'))
        for raw,reason,message in cases:
            with self.subTest(reason=reason):
                facts,_=self.stopped(raw)
                self.assertEqual(facts['diagnostic']['reason'],reason)
                with self.assertRaises(ValueError) as error:d.inspect_pe(lambda o,n:raw[o:o+n],len(raw))
                self.assertIs(type(error.exception),ValueError);self.assertEqual(error.exception.args,(message,))
        self.assertEqual(facts['diagnostic']['observed'],65537)
        self.assertEqual(facts['diagnostic']['limit_max'],65536)

    def test_short_read_has_charged_request_start_stop_and_elapsed(self):
        facts,calls=self.stopped(pe_read=lambda o,n:b'')
        diag=facts['diagnostic']
        self.assertEqual(diag['reason'],'INPUT_SHORT_READ')
        self.assertEqual((diag['pe_start_reads'],diag['pe_start_bytes']),(0,0))
        self.assertEqual((diag['pe_stop_reads'],diag['pe_stop_bytes'],diag['image_reads'],diag['image_bytes']),(1,2,1,2))
        self.assertEqual(diag['elapsed_ms'],0)
        self.assertEqual(diag['limits']['total_pe_reads'],250000)
        self.assertEqual(diag['limits']['total_pe_bytes'],128*1024**2)

    def test_diagnostic_mode_keeps_accepted_facts_and_read_trace_identical(self):
        for machine in (0x14c,0xaa64,0x8664):
            raw=image(machine,edges=True);traces=[];facts=[]
            for enabled in (False,True):
                trace=[]
                def read(offset,count):trace.append((offset,count));return raw[offset:offset+count]
                facts.append(d.inspect_pe(read,len(raw),retained=True,diagnostics=enabled));traces.append(trace)
            self.assertEqual(facts[0],facts[1]);self.assertEqual(traces[0],traces[1])

    def test_second_image_counters_do_not_restart_the_aggregate(self):
        paths=(r.PYTHON/'first.dll',r.PYTHON/'second.dll');body=pe_image();bad=b'ZZ'+body[2:]
        @contextmanager
        def reader(path):
            raw=body if path==paths[0] else bad
            yield (42,'a'*32,len(raw),100,1),lambda offset,count:raw[offset:offset+count],lambda:None
        with self.assertRaises(r.CandidateFailure) as caught:
            r.collect(old.recipe(),paths,(),set(paths),reader,lambda *a:(),clock=lambda:0)
        diag=caught.exception.facts['diagnostic']
        self.assertEqual((diag['pe_start_reads'],diag['pe_stop_reads'],diag['image_reads']),(6,7,1))
        self.assertEqual((diag['pe_start_bytes'],diag['pe_stop_bytes'],diag['image_bytes']),(310,312,2))

    def test_win32_read_failure_uses_real_reader_with_fake_kernel(self):
        import ctypes
        from app.smoke.stage_b_dependencies import _NativeReader
        class Kernel:
            def ReadFile(self,*args):return False
        reader=_NativeReader(Kernel(),42,ctypes.create_string_buffer(32),lambda:False,lambda *a:None)
        with patch.object(ctypes,'get_last_error',return_value=5):
            facts,_=self.stopped(pe_read=lambda o,n:reader.read(n))
        self.assertEqual(facts['diagnostic']['reason'],'WIN32_READ')

    def test_native_cursor_metadata_and_unknown_text_are_separated_without_rendering(self):
        for message,reason in (('native dependency cursor unknown','WIN32_CURSOR'),
                ('native dependency seek failed','WIN32_SEEK'),('dependency identity unknown','WIN32_IDENTITY'),
                ('dependency metadata unknown','WIN32_METADATA'),(SECRET,'UNKNOWN')):
            def refused(*args):raise IsolationError(message)
            with self.subTest(reason=reason):
                facts,_=self.stopped(pe_read=refused)
                self.assertEqual(facts['diagnostic']['reason'],reason)
        class PrivateError(ValueError):
            def __str__(self):raise AssertionError('must never render exception')
        def refused(*args):raise PrivateError(SECRET)
        facts,_=self.stopped(pe_read=refused)
        self.assertEqual(facts['diagnostic']['reason'],'UNKNOWN')

    def test_deadline_cancellation_and_parent_deadline_remain_distinct(self):
        ticks=iter((0,0,0,901,901))
        facts,_=self.stopped(clock=lambda:next(ticks))
        self.assertEqual(facts['diagnostic']['reason'],'DEADLINE')
        self.assertEqual(facts['diagnostic']['elapsed_ms'],901000)
        for kind in ('CANCELLED','PARENT_DEADLINE'):
            signals=iter((False,False,True))
            facts,_=self.stopped(cancelled=lambda:next(signals),cancel_reason=kind)
            self.assertEqual(facts['diagnostic']['reason'],kind)
        def refused(*args):raise IsolationError('verification cancelled')
        facts,_=self.stopped(pe_read=refused,cancel_reason='PARENT_DEADLINE')
        self.assertEqual(facts['diagnostic']['reason'],'PARENT_DEADLINE')

    def test_clock_failure_and_nonfinite_timing_do_not_replace_first_stop(self):
        state={'bad':False}
        def at(*args):state['bad']=True;return b'ZZ'
        def clock():
            if state['bad']:raise RuntimeError(SECRET)
            return 0
        facts,_=self.stopped(pe_read=at,clock=clock)
        self.assertEqual(facts['diagnostic']['reason'],'PE_DOS_SIGNATURE')
        self.assertIsNone(facts['diagnostic']['elapsed_ms']);self.assertEqual(facts['diagnostic']['status'],'PARTIAL')
        ticks=iter((0,float('nan'),float('inf')))
        # Stops before opening a file; no claim that this is a measured deadline.
        path=r.PYTHON/'synthetic.dll'
        with self.assertRaises(r.CandidateFailure) as caught:
            r.collect(old.recipe(),(path,),(),{path},lambda *a:self.fail('no read'),lambda *a:(),clock=lambda:next(ticks))
        self.assertEqual(caught.exception.facts['diagnostic']['reason'],'CLOCK_UNKNOWN')

    def test_single_and_total_budgets_are_distinct_and_precede_reader(self):
        real=d.inspect_pe
        for kind in ('reads','bytes'):
            def parser(read,size,**kwargs):return real(read,size,**kwargs,**({'max_reads':2} if kind=='reads' else {'max_bytes':2}))
            with patch.object(d,'inspect_pe',parser):facts,calls=self.stopped()
            self.assertEqual(facts['diagnostic']['reason'],'PE_IMAGE_READ_BUDGET' if kind=='reads' else 'PE_IMAGE_BYTE_BUDGET')
            self.assertEqual(facts['diagnostic']['limit_max'],2)
            self.assertEqual(facts['diagnostic']['image_reads'],2 if kind=='reads' else 1)
        for kind in ('reads','bytes'):
            with patch.object(r,'MAX_PE_READS',2 if kind=='reads' else 250000),patch.object(r,'MAX_PE_BYTES',2 if kind=='bytes' else 128*1024**2):
                facts,calls=self.stopped()
            self.assertEqual(facts['diagnostic']['reason'],'PE_TOTAL_READ_BUDGET' if kind=='reads' else 'PE_TOTAL_BYTE_BUDGET')
            self.assertEqual(facts['diagnostic']['image_reads'],2 if kind=='reads' else 1)
        with patch.object(r,'MAX_READ',len(pe_image())):facts,_=self.stopped()
        self.assertEqual(facts['diagnostic']['reason'],'INPUT_READ_BUDGET')

    def test_public_boundary_filters_mutation_unknown_fields_and_nonfinite_numbers(self):
        failure=r.CandidateFailure(dict(phase='candidate_pe',files=1,secret=SECRET),ValueError(SECRET),
            dict(reason='PE_RANGE',elapsed_ms=0,observed=SECRET,limit_max=2**100,extra=SECRET))
        failure.facts['path']=SECRET
        failure.facts['diagnostic'].update(extra={SECRET:SECRET},reason=SECRET,elapsed_ms=float('nan'),
                                           limits=dict(secret=SECRET,total_pe_reads=True,total_pe_bytes=float('inf')))
        result=c._stopped(failure,'runtime_inputs');raw=json.dumps(result,allow_nan=False)
        self.assertNotIn(SECRET,raw);self.assertNotIn('NaN',raw);self.assertNotIn('Infinity',raw)
        self.assertEqual(result['runtime_inputs']['diagnostic']['reason'],'UNKNOWN')
        self.assertIsNone(result['runtime_inputs']['diagnostic']['limits']['total_pe_reads'])
        with patch.object(r,'safe_diagnostic',side_effect=RuntimeError(SECRET)):
            facts,_=self.stopped(body=b'not a PE')
        self.assertEqual(facts['diagnostic']['status'],'UNKNOWN')

    def sink(self,mode):
        class Sink(io.BytesIO):
            def write(self,raw):
                if mode=='write':raise OSError(SECRET)
                if mode=='short':return max(0,len(raw)-1)
                return super().write(raw)
            def flush(self):
                if mode=='flush':raise OSError(SECRET)
                return super().flush()
            def fileno(self):return 42
        sink=Sink(b'prior capture');sink.seek(0,2)
        return sink

    def result(self):
        error=r.CandidateFailure(dict(phase='candidate_pe',files=0),ValueError(SECRET),dict(reason='INPUT_SHORT_READ',elapsed_ms=0))
        return c._stopped(error,'runtime_inputs')

    def test_existing_private_log_records_fixed_stop_before_return_without_new_file(self):
        sink=self.sink('normal');result=self.result()
        with patch.object(c.os,'fsync') as synced:public=c.record_input_stop(sink,result)
        record=json.loads(sink.getvalue().split(b'\n')[1])
        self.assertEqual(record['status'],'STOPPED');self.assertFalse(record['outer_returned'])
        self.assertEqual(public['diagnostic_storage'],'SAVED');self.assertNotIn(SECRET,str(sink.getvalue()))
        self.assertTrue(sink.getvalue().startswith(b'prior capture\n'));self.assertLessEqual(len(sink.getvalue())-13,8192)
        synced.assert_called_once_with(42)

    def test_storage_failure_never_loses_original_stop_or_retries(self):
        for mode in ('write','short','flush','fsync','serialize','oversize'):
            sink=self.sink(mode);result=self.result()
            with patch.object(c.os,'fsync',side_effect=OSError(SECRET) if mode=='fsync' else None), \
                    patch.object(c,'encoded',side_effect=RuntimeError(SECRET) if mode=='serialize' else None,
                                 wraps=c.encoded if mode not in {'serialize','oversize'} else None,
                                 **({'return_value':b'x'*8192} if mode=='oversize' else {})):
                public=c.record_input_stop(sink,result)
            self.assertEqual(public['status'],'STOPPED');self.assertEqual(public['diagnostic_storage'],'UNKNOWN')
            self.assertEqual(public['runtime_inputs'],result['runtime_inputs']);self.assertNotIn(SECRET,json.dumps(public))

    def test_unknown_release_is_not_caught_by_diagnostic_writer(self):
        class HoldFrame(BaseException):pass
        sink=self.sink('normal')
        with patch.object(c.os,'fsync',side_effect=HoldFrame()):
            with self.assertRaises(HoldFrame):c.record_input_stop(sink,self.result())

    def test_launch_uses_same_log_before_recipe_and_owner_return(self):
        value=old.recipe();events=[];saved=[]
        class HoldFrame(BaseException):pass
        for mode in ('normal','recipe_failure','close_unknown'):
            events.clear();saved.clear();sink=self.sink('normal')
            class Bindings(c.NativeBindings):
                @contextmanager
                def launch_directory(self,*args):
                    events.append('launch-enter')
                    try:yield
                    finally:events.append('launch-return')
                @contextmanager
                def private_recipe(self,*args):
                    try:yield value
                    finally:
                        events.append('recipe-return')
                        if mode=='recipe_failure':raise OSError(SECRET)
                def prepare_runtime_inputs(self,*args):
                    raise r.CandidateFailure(dict(phase='candidate_pe',files=0),ValueError(SECRET),
                        dict(reason='INPUT_SHORT_READ',elapsed_ms=0))
            @contextmanager
            def log_stream(*args):
                try:yield sink
                finally:
                    saved.append(sink.getvalue());events.append('log-close')
                    if mode=='close_unknown':raise HoldFrame()
            @contextmanager
            def stdio(*args,**kwargs):yield
            def synced(fd):
                self.assertEqual(fd,42);events.append('record-saved')
            with patch.object(c,'exclusive_stream',log_stream),patch.object(c,'protected_stdio',stdio),patch.object(c.os,'fsync',synced):
                call=lambda:c.launch(value['launch_directory'],lambda *a:True,lambda *a:None,
                                    bindings_type=lambda *a:Bindings(*a,writer=lambda *a:None))
                if mode=='close_unknown':
                    with self.assertRaises(HoldFrame):call()
                else:
                    public=call();self.assertEqual(public['status'],'STOPPED');self.assertTrue(public['outer_returned'])
            record=json.loads(saved[0].split(b'\n')[1]);self.assertFalse(record['outer_returned'])
            self.assertEqual(record['runtime_inputs']['diagnostic']['reason'],'INPUT_SHORT_READ')
            self.assertLess(events.index('record-saved'),events.index('recipe-return'))
            self.assertLess(events.index('recipe-return'),events.index('launch-return'))
            self.assertLess(events.index('launch-return'),events.index('log-close'))

    def test_parent_deadline_context_and_normal_or_layout_results_are_not_logged(self):
        case=old.InputTests();value=old.recipe();owner=case.owner(value)
        with patch('app.smoke.tts_entry_assets.retain_items',case.source_scope()),patch.object(owner,'host'), \
                patch.object(r,'collect',return_value=(dict(preparation_id=value['preparation_id']),{})) as collect:
            owner.prepare_runtime_inputs(value)
        self.assertEqual(collect.call_args.kwargs['cancel_reason'],'PARENT_DEADLINE')
        self.assertTrue(collect.call_args.kwargs['with_metrics'])
        for result in (dict(status='SUCCEEDED'),dict(status='STOPPED',phase='runtime_parent_layout',runtime_inputs={})):
            sink=self.sink('normal');self.assertIs(c.record_input_stop(sink,result),result)
            self.assertEqual(sink.getvalue(),b'prior capture')
