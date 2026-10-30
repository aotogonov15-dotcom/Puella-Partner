"""Versioned export RVA/raw coverage. Synthetic bytes/fake custody only."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import struct
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from app.smoke import tts_runtime_dependencies as d, tts_runtime_inputs as r, tts_runtime_trust as trust
from app.smoke import tts_first_trial_coordinator as c, tts_real_entry as entry, tts_entry_assets as assets
from app.smoke.tts_bounded_runtime import CONTRACT, PE_CONTRACT, EXPORT_CONTRACT, BoundedRuntimeView, is_bounded
from test_tts_bounded_runtime import BoundedFixture
from test_tts_eat_io import exports, EatIoTests
from test_tts_pe_uses import PeUseTests, add_retained

POLICY='raw-mapped-v1'
LARGE=5392208


def span_image(length=LARGE, *, machine=0x8664, count=1, forwarder=False):
    raw=bytearray(exports(count,machine=machine))
    section=0x98+(224 if machine==0x14c else 240);base=96 if machine==0x14c else 112
    size=max(4096,length)
    raw.extend(b'\0'*max(0,0x200+size-len(raw)))
    struct.pack_into('<IIII',raw,section+8,size,0x1000,size,0x200)
    struct.pack_into('<I',raw,0x98+base+4,length)
    if forwarder:
        target=0x1000+1024**2+128
        struct.pack_into('<I',raw,0x300,target)
        value=b'kernel32.Forward\0';offset=target-0x1000+0x200
        raw[offset:offset+len(value)]=value
    return bytes(raw)


def split_span(*, gap=0, first=512, length=1024):
    raw=bytearray(exports(0));raw.extend(b'\0'*max(0,0x1200-len(raw)))
    struct.pack_into('<H',raw,0x86,2)
    struct.pack_into('<IIII',raw,0x188+8,first,0x1000,first,0x200)
    struct.pack_into('<IIII',raw,0x188+40+8,length-first,0x1000+first+gap,length-first,0x1000)
    struct.pack_into('<I',raw,0x98+116,length)
    return bytes(raw)


def parse(raw, **kwargs):
    calls=[]
    def read(offset,count):calls.append((offset,count));return raw[offset:offset+count]
    return d.inspect_pe(read,len(raw),**kwargs),calls


class ExportSpanParserTests(unittest.TestCase):
    def reason(self,raw,expected,**kwargs):
        with self.assertRaises(d.PeRefusal) as caught:
            parse(raw,diagnostics=True,export_policy=POLICY,**kwargs)
        self.assertEqual(caught.exception.reason,expected)
        return caught.exception

    def test_default_policy_keeps_old_size_rejection_and_small_facts_trace(self):
        for length in (40,1024**2):
            raw=span_image(length)
            old,old_trace=parse(raw);new,new_trace=parse(raw,export_policy=POLICY)
            self.assertEqual(old,new);self.assertEqual(old_trace,new_trace)
        for length in (1024**2+1,LARGE):
            with self.assertRaisesRegex(ValueError,'PE export directory limit') as error:parse(span_image(length))
            self.assertIs(type(error.exception),ValueError)
        for policy in ('unknown',None,[],True):
            with self.assertRaises(d.PeRefusal) as error:parse(exports(),export_policy=policy,diagnostics=True)
            self.assertEqual(error.exception.reason,'PE_EXPORT_POLICY')

    def test_large_span_all_architectures_only_reads_required_fields(self):
        for machine in (0x14c,0xaa64,0x8664):
            raw=span_image(machine=machine,forwarder=True)
            facts,calls=parse(raw,retained=True,export_policy=POLICY)
            self.assertEqual(facts.machine,machine);self.assertEqual(facts.edges,(('forwarder','kernel32.dll'),))
            self.assertTrue(all(count<=4096 for _,count in calls))
            self.assertLess(sum(n for _,n in calls),2048)  # NOT a whole-span read.
            if machine!=0x8664:self.reason(raw,'PE_MACHINE',retained=False)

    def test_directory_minimum_incomplete_and_half_open_32bit_end(self):
        self.reason(span_image(39),'PE_EXPORT_DIRECTORY_MINIMUM')
        parse(span_image(40),export_policy=POLICY)
        self.reason(span_image(0),'PE_EXPORT_DIRECTORY')
        raw=bytearray(span_image(4096,count=0));start=2**32-4096
        struct.pack_into('<I',raw,0x188+12,start);struct.pack_into('<I',raw,0x98+112,start)
        self.assertEqual(parse(bytes(raw),export_policy=POLICY)[0],parse(bytes(raw))[0])
        struct.pack_into('<I',raw,0x98+116,4097)
        error=self.reason(bytes(raw),'PE_EXPORT_RVA_RANGE')
        self.assertEqual(error.numbers['observed'],2**32+1)

    def test_raw_coverage_allows_noncontiguous_file_offsets_but_not_rva_holes(self):
        parse(split_span(),export_policy=POLICY)
        reversed_rows=bytearray(split_span())
        first,second=bytes(reversed_rows[0x188:0x1b0]),bytes(reversed_rows[0x1b0:0x1d8])
        reversed_rows[0x188:0x1b0],reversed_rows[0x1b0:0x1d8]=second,first
        self.assertEqual(parse(bytes(reversed_rows),export_policy=POLICY)[0],parse(split_span(),export_policy=POLICY)[0])
        raw=split_span(gap=1)
        parse(raw)  # Old policy only mapped the header; v4 is stricter here.
        self.reason(raw,'PE_EXPORT_RAW_SPAN')
        raw=bytearray(span_image(512,count=0))
        struct.pack_into('<I',raw,0x188+8,512);struct.pack_into('<I',raw,0x188+16,256)
        parse(bytes(raw));self.reason(bytes(raw),'PE_EXPORT_RAW_SPAN')  # virtual zero-fill
        raw=bytearray(span_image(8192,count=0));struct.pack_into('<I',raw,0x188+16,4096)
        self.reason(bytes(raw),'PE_EXPORT_RAW_SPAN')

    def test_existing_header_forwarder_and_overlap_rejections_remain(self):
        raw=split_span(first=20,length=128)
        self.reason(raw,'PE_RVA_MAPPING')  # 40-byte header crosses raw sections.
        raw=bytearray(split_span());struct.pack_into('<I',raw,0x188+40+12,0x11ff)
        self.reason(bytes(raw),'PE_RVA_OVERLAP')
        raw=bytearray(split_span());struct.pack_into('<I',raw,0x188+40+20,0x3ff)
        self.reason(bytes(raw),'PE_RAW_OVERLAP')
        raw=bytearray(split_span());struct.pack_into('<I',raw,0x200+20,1)
        struct.pack_into('<I',raw,0x300,0x11f0)
        text=b'kernel32.Forwarder\0';raw[0x3f0:0x400]=text[:16];raw[0x1000:0x1000+len(text)-16]=text[16:]
        self.reason(bytes(raw),'PE_STRING_TERMINATOR')

    def test_96_metadata_intervals_add_no_read_requests(self):
        raw=bytearray(0x6000);raw[:0x188]=exports(0)[:0x188]
        struct.pack_into('<H',raw,0x86,96);struct.pack_into('<I',raw,0x98+60,0x1200)
        struct.pack_into('<II',raw,0x98+112,0x10000,96*64)
        for index in range(96):struct.pack_into('<IIII',raw,0x188+index*40+8,64,0x10000+index*64,64,0x2000+index*128)
        old,calls=parse(bytes(raw));new,new_calls=parse(bytes(raw),export_policy=POLICY)
        self.assertEqual(old,new);self.assertEqual(calls,new_calls);self.assertEqual(len(calls),102)

    def test_all_eat_entries_count_and_forwarder_work_still_hits_budget(self):
        raw=span_image(count=65536)
        facts,calls=parse(raw,export_policy=POLICY)
        self.assertFalse(facts.edges);self.assertEqual(len(calls),65543)
        self.assertEqual(sum(n for _,n in calls),262494)
        self.reason(span_image(count=65537),'PE_EXPORT_FUNCTION_LIMIT')
        raw=bytearray(span_image(count=15000));target=0x1000+1024**2
        raw[0x200+1024**2:0x200+1024**2+4096]=b'kernel32.'+b'X'*(4095-9)+b'\0'
        for index in range(15000):struct.pack_into('<I',raw,0x300+index*4,target)
        # Work refusal precedes accepting/deduplicating repeated long strings.
        self.reason(bytes(raw),'PE_IMAGE_READ_BUDGET')

    def test_large_span_cache_budget_cancel_identity_and_cursor_hold(self):
        helper=EatIoTests('test_cost_and_full_logical_trace_unchanged_for_all_formats')
        raw=span_image(count=5000,forwarder=True)
        old=helper.collect([raw],cached=False,export_policy=POLICY)
        new=helper.collect([raw],export_policy=POLICY)
        self.assertEqual(old.result,new.result);self.assertTrue(old.logical==new.logical)
        self.assertEqual(old.checks,new.checks)
        self.assertEqual(sum(1 for pe,_,_ in old.reads if pe),5008)
        self.assertEqual(sum(1 for pe,_,_ in new.reads if pe),28)
        for mode in ('cancel','deadline','identity','thread'):
            def trigger(state,offset,count,end):
                if end is not None and offset==0x304:
                    if mode=='cancel':state.cancelled=True
                    if mode=='deadline':state.time=901
                    if mode=='identity':state.changed=True
            failed=helper.collect([raw],trigger=trigger,kernel_mode=mode,export_policy=POLICY)
            self.assertEqual(failed.failure['files'],0);self.assertEqual(len(failed.closed),1)
        for mode in ('short','failed'):
            failed=helper.collect([raw],kernel_mode=mode,export_policy=POLICY)
            self.assertEqual(failed.failure['files'],0);self.assertEqual(failed.cursor,71)
        with self.assertRaises(BaseException) as caught:helper.collect([raw],kernel_mode='restore',export_policy=POLICY)
        self.assertEqual(type(caught.exception).__name__,'Hold')
        with patch.object(r,'MAX_PE_READS',20):
            failed=helper.collect([raw],export_policy=POLICY)
        self.assertEqual(failed.failure['pe_reads'],20)
        with patch.object(r,'MAX_PE_BYTES',354):failed=helper.collect([raw],export_policy=POLICY)
        self.assertLessEqual(failed.failure['pe_fetch_bytes'],354)
        self.assertEqual((r.MAX_PE_READS,r.MAX_PE_BYTES),(250000,128*1024**2))


def large_fixture():
    f=BoundedFixture(contract=EXPORT_CONTRACT);raw=span_image(forwarder=True)
    f.blobs[f.dll]=raw
    for scope in ('parent','worker'):
        f.items[scope]=[f._pin(f.dll,raw) if p['path']==str(f.dll) else p for p in f.items[scope]]
    f.sync()
    return f


class ExportSpanContractTests(unittest.TestCase):
    def test_parent_and_worker_v4_qualification_and_all_retained_formats(self):
        f=large_fixture()
        for machine in (0x14c,0xaa64,0x8664):add_retained(f,span_image(machine=machine,forwarder=True),'resource%d.exe'%machine)
        f.sync()
        for scope in ('parent','worker'):
            evidence=f.validate(scope)
            self.assertEqual(dict(evidence.ledger.pe)[f.dll].edges,(('forwarder','kernel32.dll'),))
            self.assertIn('windows-loader-context',evidence.ledger.unknown)
            for path in evidence.ledger.native:
                if path.name.startswith('resource'):self.assertFalse(evidence.allows_native(path))
        self.assertIsNone(entry._APPROVED_REAL_PIN)
        with self.assertRaises(entry.RealTtsNotAuthorized):
            with entry.RealTtsLaunch(f.plan_bytes).verification_scope(lambda:False):self.fail('CLOSED source admitted')

    def test_cross_version_record_ledger_and_execution_context_are_rejected(self):
        for contract in (CONTRACT,PE_CONTRACT):
            f=BoundedFixture(contract=contract);raw=span_image()
            f.blobs[f.dll]=raw
            for scope in ('parent','worker'):f.items[scope]=[f._pin(f.dll,raw) if p['path']==str(f.dll) else p for p in f.items[scope]]
            with self.assertRaisesRegex(ValueError,'PE export directory limit'):f.sync()
        f=large_fixture();f.ledgers['worker']['version']='puella-bounded-runtime-ledger-v3'
        with self.assertRaisesRegex(ValueError,'contract mismatch'):f.sync()
        f=BoundedFixture(contract=PE_CONTRACT);f.ledgers['worker']['version']='puella-bounded-runtime-ledger-v4'
        with self.assertRaisesRegex(ValueError,'contract mismatch'):f.sync()
        f=large_fixture();f.record['version']=PE_CONTRACT;f.refresh()
        with self.assertRaises(ValueError):f.validate()
        f=large_fixture()
        with self.assertRaisesRegex(ValueError,'exact execution context'):
            d.validate_runtime_ledger(f.items['worker'],f.ledger_paths['worker'],f.read_at,
                                      scope='worker',pin_bytes=b'fixture',contract=EXPORT_CONTRACT)

    def test_v4_pin_identity_safety_source_and_edge_failures_still_stop(self):
        f=large_fixture();old=f.held[f.dll];f.held[f.dll]=(old[0],old[1],old[2],old[3]+1,old[4])
        with self.assertRaises(ValueError):f.validate()
        f=large_fixture();f.record['profiles']['worker']['inventory'][0]['sha256']='0'*64;f.refresh()
        with self.assertRaises(ValueError):f.validate()
        f=large_fixture();f.plan['files']=[p for p in f.plan['files'] if not p['path'].endswith('tts_bounded_runtime.py')]
        with self.assertRaisesRegex(ValueError,'safety source'):trust.validate_runtime_contract(f.plan)
        f=large_fixture();f.ledgers['worker']['os']=[]
        with self.assertRaisesRegex(ValueError,'unresolved PE dependency'):f.sync()

    def test_new_contract_installs_real_parent_and_worker_views_and_expires(self):
        repo=Path(c.__file__).resolve().parents[2];site=Path('C:/synthetic/v4-site');directory=Path('C:/synthetic/v4-launch')
        required=[Path(sys.executable),Path(c.__file__),repo/'scripts/run_real_tts_first_trial.py',
                  site/'PySide6/QtCore.pyd',site/'PySide6/Qt6Core.dll']
        recipe=dict(plan=dict(version=6,repo=str(repo),interpreter=sys.executable,
            runtime_contract=dict(id=EXPORT_CONTRACT,record=str(directory/'record.json')),
            files=[dict(path=str(repo/'app/smoke/tts_real_entry.py'),role='source',kind='seal')]),
            parent_files=[dict(path=str(p),kind='raw') for p in required],parent_site=str(site),launch_directory=str(directory))
        binding=c.NativeBindings(None,lambda *a:None);binding._recipe_envelope=(b'fixture',(42,))
        qualified=NS(ledger=NS(ledger_path=directory/'parent-runtime.json'),check_execution=lambda *a:None)
        @contextmanager
        def parent_held(*args,**kwargs):
            kwargs['snapshots'](((directory/'recipe.json',(42,)),));kwargs['inspect'](lambda *a:b'')
            yield lambda:None
        before=list(sys.path)
        with patch.object(c,'check_dependency_sets'),patch.object(binding,'_parent_runtime_items',return_value=recipe['parent_files']), \
                patch.object(binding,'host'),patch.object(assets,'retain_items',parent_held), \
                patch.object(trust,'validate_trusted_runtime',return_value=qualified):
            with binding.parent_scope(recipe):self.assertEqual(sys.path,before)
        self.assertIsNone(binding._trusted_parent);self.assertEqual(sys.path,before)
        f=large_fixture();views=[];helper=PeUseTests('test_v3_parent_installs_real_view_before_gui_and_expires_after_return')
        binding=c.NativeBindings(None,lambda *a:None);binding._trusted_parent=(f.validate('parent'),lambda:None)
        def gui(*args,**kwargs):
            self.assertTrue(views[-1].active);self.assertIn(views[-1],sys.meta_path)
            return dict(physical=True,succeeded=True)
        with patch.object(c,'fresh_real_factory',return_value=(object(),NS(admitted=lambda:True))),patch.object(binding,'_admit_trusted_parent'), \
                patch('app.smoke.tts_bounded_runtime.BoundedRuntimeView',helper.real_view(views)),patch.object(c,'run_gui',gui):
            self.assertTrue(binding.gui(f.plan)['succeeded'])
        self.assertFalse(views[-1].active)
        evidence=f.validate();events=[]
        @contextmanager
        def retained(plan,**kwargs):
            kwargs['snapshots'](f.held.items());kwargs['inspect'](f.read_at);events.append('independent')
            try:yield lambda:None
            finally:self.assertFalse(views[-1].active);events.append('release')
        @contextmanager
        def empty(*args,**kwargs):yield
        worker=object.__new__(entry._EntryBindings);worker._loader=NS(installed=empty,activate=empty)
        worker._policy=NS(bind_runtime=lambda *a,**k:None,unbind_runtime=lambda:events.append('unbind'),authorized=lambda:True)
        def inspector(plan,*,accept,held):
            def inspect(read):self.assertTrue(held());accept(evidence)
            return inspect
        with patch.object(entry._EntryBindings,'_check'),patch.object(assets,'retain_inventory',retained), \
                patch.object(assets,'asset_inventory'),patch('app.smoke.tts_entry_policy.retain_scratch',empty), \
                patch('app.smoke.tts_runtime_dependencies.worker_runtime_inspector',inspector), \
                patch('app.smoke.tts_bounded_runtime.BoundedRuntimeView',helper.real_view(views)),patch.object(os,'add_dll_directory',empty):
            with self.assertRaisesRegex(RuntimeError,'cancel'):
                with worker.dependency_scope(f.plan):
                    self.assertTrue(views[-1].active);raise RuntimeError('cancel')
        self.assertEqual(events,['independent','unbind','release'])
        with self.assertRaises(ValueError):views[-1].check()
        self.assertTrue(is_bounded(f.plan))


class ExportSpanCandidateTests(unittest.TestCase):
    def value(self):
        helper=PeUseTests('test_new_candidate_keeps_hash_identity_and_every_architecture')
        value=helper.candidate(target_suffix='torch/lib/torch_cpu.dll');value['stage']=r.EXPORT_STAGE
        return helper,value

    def test_decode_coordinate_collect_uses_new_stage_without_admission(self):
        helper,value=self.value();decoded=c.decode_private_recipe(Path(value['launch_directory']),c.encoded(value))
        result=[]
        def prepare(recipe):
            actual,_=helper.collect(recipe,span_image(forwarder=True));result.append(actual);return actual
        bindings=NS(publish=lambda *a:None,prepare_runtime_inputs=prepare)
        public=c.coordinate(decoded,bindings)
        self.assertEqual(public['status'],'RUNTIME_INPUTS_CANDIDATE');self.assertFalse(public['admission'])
        self.assertEqual(result[0]['version'],'puella-runtime-inputs-candidate-v3')
        self.assertFalse(result[0]['complete_profiles']);self.assertEqual(result[0]['real_tts'],'NO_GO')
        row=result[0]['files'][0];self.assertEqual(row['pe']['use'],'load')
        self.assertEqual(row['sha256'],hashlib.sha256(span_image(forwarder=True)).hexdigest())

    def test_old_stage_refusal_active_machine_and_identity_are_preserved(self):
        helper,value=self.value();value['stage']=r.PE_STAGE
        with self.assertRaises(r.CandidateFailure) as caught:helper.collect(value,span_image())
        self.assertEqual(caught.exception.facts['diagnostic']['reason'],'PE_EXPORT_DIRECTORY_LIMIT')
        helper,value=self.value()
        with self.assertRaises(r.CandidateFailure):helper.collect(value,span_image(machine=0x14c))
        with self.assertRaises(r.CandidateFailure):helper.collect(value,span_image(),changed=True)
        value['export_policy']=POLICY
        with self.assertRaises(ValueError):r.validate_spec(value,Path(value['launch_directory']))
