"""Synthetic EAT fetches versus unchanged logical work; no installed PE I/O."""
from contextlib import contextmanager, nullcontext
import ctypes
import json
import os
from pathlib import Path
import struct
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from app.smoke import tts_runtime_dependencies as d, tts_runtime_inputs as r
from app.smoke import tts_first_trial_coordinator as c, stage_b_dependencies as native, tts_entry_assets as assets
from app.services import fresh_private_directory as fresh
from test_tts_pe_uses import image


def exports(count=5000, *, machine=0x8664, forwarder=None, split=None, gap=0):
    raw=bytearray(image(machine));optional=0x98
    directory=96 if machine==0x14c else 112
    section=optional+(224 if machine==0x14c else 240)
    length=max(0x1000,0x100+count*4)
    raw.extend(b'\0'*max(0,0x200+length-len(raw)))
    struct.pack_into('<IIII',raw,section+8,length,0x1000,length,0x200)
    struct.pack_into('<II',raw,optional+directory,0x1000,0x100)
    struct.pack_into('<I',raw,0x200+20,count);struct.pack_into('<I',raw,0x200+28,0x1100)
    if forwarder is not None:
        struct.pack_into('<I',raw,0x300,0x1080)
        value=forwarder.encode()+b'\0';raw[0x280:0x280+len(value)]=value
    if split is not None:
        first=0x100+split*4+gap;second=count*4-split*4
        tail=bytes(raw[0x300+split*4:0x300+count*4])
        raw.extend(b'\0'*max(0,0x2000+second-len(raw)))
        struct.pack_into('<H',raw,0x86,2)
        struct.pack_into('<IIII',raw,section+8,first,0x1000,first,0x200)
        struct.pack_into('<IIII',raw,section+40+8,second,0x1000+first,second,0x2000)
        raw[0x2000:0x2000+second]=tail
    return bytes(raw)


class EatIoTests(unittest.TestCase):
    def setUp(self):
        self.directory=Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])/'eat-io'/self._testMethodName
        self.directory.mkdir(parents=True)

    def collect(self, bodies, *, cached=True, trigger=None, clock=None, kernel_mode=None, retained=False,
                with_metrics=False, **limits):
        paths=tuple(r.PYTHON/('synthetic-%d.dll'%i) for i in range(len(bodies)))
        recipe=dict(preparation_id='a'*32,runtime_plan={},profiles=['worker'],targets=[str(p) for p in paths])
        state=NS(logical=[],fetches=[],reads=[],seeks=[],checks=0,closed=[],cancelled=False,time=0,
                 changed=False,parsing=False,image=-1,callbacks=[],cursor=71)
        body_by_path=dict(zip(paths,bodies));real=d.inspect_pe
        class Seek:
            def __call__(self,handle,offset,output,mode):
                state.seeks.append((state.parsing,mode,offset))
                if mode==1:output._obj.value=state.cursor
                else:
                    if kernel_mode=='restore' and state.parsing and offset==71:return False
                    state.cursor=offset
                return True
        class Kernel:
            SetFilePointerEx=Seek()
            def ReadFile(self,handle,buffer,count,received,unused):
                raw=bodies[state.image];offset=state.cursor
                state.reads.append((state.parsing,offset,count))
                if kernel_mode=='failed' and state.parsing and offset==0x300:return False
                value=raw[offset:offset+count]
                if kernel_mode=='short' and state.parsing and offset>=0x300:value=b''
                if kernel_mode=='partial' and len(value)>2:value=value[:2]
                ctypes.memmove(buffer,value,len(value));received._obj.value=len(value);state.cursor+=len(value)
                return True
        @contextmanager
        def ancestor(*args,**kwargs):yield lambda:None
        @contextmanager
        def held(path,buffer,**kwargs):
            state.image=paths.index(path)
            reader=native._NativeReader(Kernel(),42,buffer,kwargs['cancelled'],kwargs['on_unknown'])
            original=reader.read_at
            def fetch(offset,count):
                state.fetches.append((state.parsing,offset,count))
                return original(offset,count)
            reader.read_at=fetch
            try:yield 42,reader
            finally:state.closed.append(path)
        def snapshot(handle,reader,path):
            state.checks+=1
            return (42,'a'*32,len(body_by_path[path]),101 if state.changed else 100,1)
        def parser(read,size,**kwargs):
            eat=kwargs['eat_read'];state.callbacks.append(eat)
            def invoke(offset,count,end=None):
                state.logical.append((state.image,offset,count))
                if trigger:trigger(state,offset,count,end)
                context=patch.object(threading,'get_ident',return_value=-1) if kernel_mode=='thread' and end is not None and offset==0x304 else nullcontext()
                with context:return read(offset,count) if end is None else eat(offset,count,end)
            kwargs['eat_read']=(lambda o,n,e:invoke(o,n,e)) if cached else None
            if retained:kwargs['retained']=True
            kwargs.update(limits)
            state.parsing=True
            try:return real(lambda o,n:invoke(o,n),size,**kwargs)
            finally:state.parsing=False
        class Hold(BaseException):pass
        state.Hold=Hold
        def hold(*args):raise Hold()
        owner=c.NativeBindings(None,lambda *a:None)
        with patch.object(assets,'retain_items',ancestor),patch.object(native,'_retained',held), \
                patch.object(native,'_snapshot',snapshot),patch.object(d,'inspect_pe',parser), \
                patch.object(fresh,'_hold_reported',hold),patch.object(ctypes,'get_last_error',return_value=5):
            try:
                state.result=r.collect(recipe,paths,(),set(paths),
                    lambda p:owner._runtime_input_reader(p,cancelled=lambda:state.cancelled),lambda *a:(),
                    cancelled=lambda:state.cancelled,clock=(lambda:state.time) if clock is None else clock,
                    with_metrics=with_metrics)
                if with_metrics:state.result,state.metrics=state.result
            except r.CandidateFailure as error:state.failure=error.facts
        return state

    def test_cost_and_full_logical_trace_unchanged_for_all_formats(self):
        for machine in (0x14c,0xaa64,0x8664):
            body=exports(machine=machine)
            old=self.collect([body],cached=False,retained=True);new=self.collect([body],retained=True)
            self.assertEqual(old.result,new.result);self.assertTrue(old.logical==new.logical,'logical trace differs')
            self.assertEqual(old.checks,new.checks);self.assertEqual(new.closed,list((r.PYTHON/'synthetic-0.dll',)))
            before=[row for row in old.reads if row[0]];after=[row for row in new.reads if row[0]]
            self.assertEqual((len(before),len(after)),(5007,27))
            self.assertEqual(sum(n for _,_,n in before),20334 if machine==0x14c else 20350)
            self.assertEqual(sum(n for _,_,n in before),sum(n for _,_,n in after))
            self.assertEqual(sum(1 for pe,_,_ in old.seeks if pe),3*5007)
            self.assertEqual(sum(1 for pe,_,_ in new.seeks if pe),3*27)
            self.assertEqual(new.cursor,71)
        (self.directory/'comparison.json').write_text(json.dumps(dict(entries=5000,logical_before=5007,
            logical_after=5007,fake_ReadFile_before=5007,fake_ReadFile_after=27,PE_bytes_before=20350,
            PE_bytes_after=20350,same_identity_checks=True,real_runtime_read=False)),encoding='utf-8')

    def test_window_boundaries_zero_and_maximum_entries(self):
        for count in (0,1,255,256,257,65536):
            raw=exports(count);old=self.collect([raw],cached=False);new=self.collect([raw])
            self.assertEqual(old.result,new.result);self.assertTrue(old.logical==new.logical,'logical trace differs')
            eats=[(offset,size) for pe,offset,size in new.fetches if pe and offset>=0x300]
            self.assertEqual(sum(n for _,n in eats),count*4)
            self.assertTrue(all(0x300<=o and o+n<=0x300+count*4 and n<=1024 for o,n in eats))
        for cached in (False,True):
            state=self.collect([exports(65537)],cached=cached)
            self.assertEqual(state.failure['diagnostic']['reason'],'PE_EXPORT_FUNCTION_LIMIT')
            self.assertFalse(any(pe and o>=0x300 for pe,o,n in state.fetches))

    def test_forwarder_interleaving_and_malformed_entry_are_still_checked(self):
        for value in ('peer.Target','peer.#17','bad'):
            old=self.collect([exports(257,forwarder=value)],cached=False)
            new=self.collect([exports(257,forwarder=value)])
            self.assertTrue(old.logical==new.logical,'logical trace differs')
            if value=='bad':
                self.assertEqual(new.failure['diagnostic']['reason'],'PE_FORWARDER')
                self.assertGreater(new.failure['pe_fetch_bytes'],new.failure['pe_bytes'])
            else:self.assertEqual(old.result,new.result)
        raw=bytearray(exports())
        for slot,index in enumerate((0,255,256,4999)):
            rva=0x1050+slot*16;value=(chr(97+slot)+'.Target').encode()+b'\0'
            raw[rva-0x1000+0x200:rva-0x1000+0x200+len(value)]=value
            struct.pack_into('<I',raw,0x300+index*4,rva)
        old=self.collect([bytes(raw)],cached=False);new=self.collect([bytes(raw)])
        self.assertEqual(old.result,new.result);self.assertTrue(old.logical==new.logical,'logical trace differs')
        self.assertEqual(new.result['files'][0]['pe']['edges'],tuple(('forwarder',x+'.dll') for x in 'abcd'))
        raw[0x280:0x284]=b'bad\0'  # Last EAT entry still rejects, after cache boundary crossings.
        struct.pack_into('<I',raw,0x300+4999*4,0x1080)
        for cached in (False,True):
            state=self.collect([bytes(raw)],cached=cached)
            self.assertEqual(state.failure['diagnostic']['reason'],'PE_FORWARDER')

    def test_raw_section_split_and_unaligned_entry_never_read_padding(self):
        for gap in (0,3):
            body=exports(257,split=1,gap=gap)
            old=self.collect([body],cached=False);new=self.collect([body])
            self.assertTrue(old.logical==new.logical,'logical trace differs')
            if gap:self.assertEqual(new.failure['diagnostic']['reason'],'PE_RVA_MAPPING')
            else:self.assertEqual(old.result,new.result)
            self.assertTrue(all(o+n<=0x304 or o>=0x2000 for pe,o,n in new.fetches if pe and o>=0x300))

    def test_short_read_native_failure_and_cursor_unknown_do_not_escape(self):
        for mode,reason in (('short','INPUT_SHORT_READ'),('failed','WIN32_READ')):
            new=self.collect([exports(257)],kernel_mode=mode)
            self.assertEqual(new.failure['diagnostic']['reason'],reason)
            self.assertEqual(len(new.closed),1);self.assertEqual(new.cursor,71)
        with self.assertRaises(BaseException) as caught:self.collect([exports(257)],kernel_mode='restore')
        self.assertEqual(type(caught.exception).__name__,'Hold')

    def test_partial_positive_reads_are_not_confused_with_fetch_count(self):
        new=self.collect([exports(10)],kernel_mode='partial')
        self.assertFalse(new.result['admission'])
        self.assertGreater(len(new.reads),len(new.fetches))

    def test_cache_hit_keeps_cancel_deadline_identity_and_creator_checks(self):
        for mode in ('cancel','deadline','identity','thread'):
            def trigger(state,offset,count,end):
                if end is not None and offset==0x304:
                    if mode=='cancel':state.cancelled=True
                    if mode=='deadline':state.time=901
                    if mode=='identity':state.changed=True
            new=self.collect([exports(257)],trigger=trigger,kernel_mode=mode)
            self.assertEqual(new.failure['phase'],'candidate_pe');self.assertEqual(new.failure['files'],0)
            if mode in ('cancel','deadline'):
                self.assertEqual(new.failure['diagnostic']['reason'],'CANCELLED' if mode=='cancel' else 'DEADLINE')
            self.assertEqual(len(new.closed),1)
            self.assertEqual(sum(1 for pe,o,n in new.fetches if pe and o>=0x300),1)

    def test_callback_cannot_revive_in_next_image_or_after_collection(self):
        checked=[]
        def trigger(state,offset,count,end):
            if state.image==1 and not checked:
                with self.assertRaises(ValueError):state.callbacks[0](0x300,4,0x304)
                checked.append(True)
        new=self.collect([exports(257),exports(257)],trigger=trigger)
        self.assertEqual(checked,[True]);self.assertEqual(len(new.result['files']),2)
        for callback in new.callbacks:
            with self.assertRaises(ValueError):callback(0x300,4,0x304)

    def test_logical_read_and_byte_caps_still_refuse_before_excess_work(self):
        for which in ('reads','bytes'):
            with patch.object(r,'MAX_PE_READS',20 if which=='reads' else 250000), \
                    patch.object(r,'MAX_PE_BYTES',354 if which=='bytes' else 128*1024**2):
                old=self.collect([exports(257)],cached=False);new=self.collect([exports(257)])
            self.assertTrue(old.logical==new.logical,'logical trace differs')
            self.assertEqual(old.failure['diagnostic']['reason'],new.failure['diagnostic']['reason'])
            self.assertEqual(new.failure['pe_reads'],20 if which=='reads' else 8)
            self.assertLessEqual(new.failure['pe_fetch_bytes'],128*1024**2 if which=='reads' else 354)
        self.assertEqual((r.MAX_PE_READS,r.MAX_PE_BYTES),(250000,128*1024**2))
        for limits in (dict(max_reads=20),dict(max_bytes=1000)):
            old=self.collect([exports(257)],cached=False,**limits);new=self.collect([exports(257)],**limits)
            self.assertTrue(old.logical==new.logical,'logical trace differs')
            self.assertEqual(old.failure['diagnostic']['reason'],new.failure['diagnostic']['reason'])
            self.assertLessEqual(new.failure['diagnostic']['image_fetch_bytes'],limits.get('max_bytes',64*1024**2))

    def test_physical_prefetch_is_precharged_and_window_shrinks_near_cap(self):
        # Exactly the complete logical/physical cost; no new refusal at the boundary.
        raw=exports(100,forwarder='peer.Target');limit=350+400+128
        with patch.object(r,'MAX_PE_BYTES',limit):
            old=self.collect([raw],cached=False);new=self.collect([raw])
        self.assertEqual(old.result,new.result);self.assertTrue(old.logical==new.logical,'logical trace differs')
        with patch.object(r,'MAX_PE_BYTES',600):new=self.collect([raw])
        self.assertEqual(new.failure['diagnostic']['reason'],'PE_FETCH_BYTE_BUDGET')
        self.assertLessEqual(new.failure['pe_fetch_bytes'],600)
        self.assertTrue(new.failure['pe_bytes']<new.failure['pe_fetch_bytes'])
        self.assertLessEqual(sum(n for pe,o,n in new.fetches if pe),600)
        # Hash plus PE: physical accounting cannot borrow future logical capacity.
        with patch.object(r,'MAX_READ',len(raw)+600):new=self.collect([raw])
        self.assertEqual(new.failure['diagnostic']['reason'],'INPUT_FETCH_BUDGET')
        self.assertLessEqual(new.failure['fetch_bytes'],len(raw)+600)
