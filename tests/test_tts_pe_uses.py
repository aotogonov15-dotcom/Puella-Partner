"""Synthetic PE architectures/uses; no installed image is opened or loaded."""
from contextlib import contextmanager
import copy
import hashlib
import os
from pathlib import Path
import struct
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from app.smoke import tts_runtime_dependencies as d
from app.smoke import tts_runtime_inputs as r
from app.smoke.tts_bounded_runtime import CONTRACT, PE_CONTRACT, pe_uses, is_bounded, BoundedRuntimeView
from test_tts_bounded_runtime import BoundedFixture
from test_tts_runtime_dependencies import pe_image
import test_tts_runtime_inputs as old_inputs


def image(machine=0x8664, *, edges=False):
    raw = bytearray(pe_image('kernel32.dll' if edges else None,
                             'kernel32.dll' if edges else None,
                             'kernel32.Forward' if edges else None))
    struct.pack_into('<H', raw, 0x84, machine)
    if machine == 0x14c:
        directories = bytes(raw[0x98+112:0x98+240])
        raw[0x98+96:0x98+240] = b'\0'*144
        raw[0x98+96:0x98+224] = directories
        struct.pack_into('<H', raw, 0x98, 0x10b)
        struct.pack_into('<I', raw, 0x98+92, 16)
        section = bytes(raw[0x98+240:0x98+280])
        struct.pack_into('<H', raw, 0x94, 224)
        raw[0x98+224:0x98+264] = section
        if edges:
            # PE32 ILT is four-byte entries; its ordinal flag is bit 31.
            struct.pack_into('<II', raw, 0x400, 0x1280, 0)
            struct.pack_into('<II', raw, 0x600, (1 << 31) | 17, 0)
    return bytes(raw)


def parse(raw, **kwargs):
    return d.inspect_pe(lambda offset, count: raw[offset:offset+count], len(raw), **kwargs)


def add_retained(f, raw, name='arbitrary-name.exe'):
    path = f.base/'retained-only'/name
    f.blobs[path] = raw
    for scope in ('parent', 'worker'):
        f.items[scope].append(f._pin(path, raw))
        f.ledgers[scope]['files'].append(dict(path=str(path), kind='native', reason='retained resource'))
        f.ledgers[scope]['dynamic'].append(dict(path=str(path), state='unknown', reason='native access unproved'))
        if not any(row['kind']=='data' and row['path']==str(path.parent) for row in f.ledgers[scope]['searches']):
            f.ledgers[scope]['searches'].append(dict(kind='data',path=str(path.parent),reason='held resource'))
    return path


class PeUseTests(unittest.TestCase):
    def test_architecture_and_full_import_delay_forwarder_for_every_retained_format(self):
        for machine in (0x14c, 0xaa64, 0x8664):
            with self.subTest(machine=machine):
                facts = parse(image(machine, edges=True), retained=True)
                self.assertEqual(facts.machine, machine)
                self.assertEqual(facts.magic, 0x10b if machine == 0x14c else 0x20b)
                self.assertEqual(set(facts.edges), {('import','kernel32.dll'), ('delay','kernel32.dll'),
                                                  ('forwarder','kernel32.dll')})
                self.assertEqual(set(facts.symbols), {'kernel32.dll!LoadLibraryW','kernel32.dll!#17'})
        for machine in (0x14c, 0xaa64):
            with self.assertRaises(ValueError):parse(image(machine))
        self.assertEqual(parse(image()), parse(image(), retained=True))

    def test_unknown_machine_magic_truncation_overlap_and_invalid_import_are_refused(self):
        bad = [image(0x1c4), image(0xa641), image()[:100]]
        for machine in (0x14c, 0xaa64, 0x8664):
            for offset, value, fmt in ((0x98, 0x10b if machine != 0x14c else 0x20b, '<H'),
                                       (0x98+(224 if machine==0x14c else 240)+12, 0x10, '<I'),
                                       (0x300, 0xffffff, '<I')):
                raw = bytearray(image(machine, edges=True)); struct.pack_into(fmt, raw, offset, value); bad.append(bytes(raw))
        for raw in bad:
            with self.subTest(raw=raw[:8]), self.assertRaises(ValueError):parse(raw, retained=True)

    def test_single_image_budget_is_enforced_before_underlying_read(self):
        for machine in (0x14c, 0xaa64, 0x8664):
            raw = image(machine, edges=True)
            calls = []
            def read(offset, count):
                calls.append((offset,count)); return raw[offset:offset+count]
            with self.assertRaises(ValueError):d.inspect_pe(read, len(raw), retained=True, max_reads=2)
            self.assertEqual(len(calls), 2)
            calls.clear()
            with self.assertRaises(ValueError):d.inspect_pe(read, len(raw), retained=True, max_bytes=2)
            self.assertEqual(calls, [(0,2)])
        for changes in ({'max_reads':100001}, {'max_bytes':64*1024**2+1}, {'retained':1}):
            with self.assertRaises(ValueError):parse(image(), **changes)

    def test_retained_invalid_delay_forwarder_and_thunk_are_not_empty_success(self):
        for machine in (0x14c,0xaa64,0x8664):
            for kind in ('delay','forwarder','thunk'):
                raw=bytearray(image(machine,edges=True))
                if kind=='delay':struct.pack_into('<I',raw,0x500,0)
                elif kind=='forwarder':raw[0x780:0x787]=b'no-dot\0'
                else:struct.pack_into('<I' if machine==0x14c else '<Q',raw,0x400,0x7fffffff)
                with self.subTest(machine=machine,kind=kind),self.assertRaises(ValueError):parse(bytes(raw),retained=True)

    def test_permission_classification_not_filename_or_machine_guess(self):
        root = Path('C:/synthetic/runtime')
        native = {root/name for name in ('python.exe','cli-32.exe','cli-64.exe','engine.pyd','engine.dll','plugins/extra.exe')}
        uses = pe_uses(native, [dict(path=str(root/'engine.pyd'))], {'engine.dll':root/'engine.dll'},
                       {('plugin',root/'plugins')}, [root/'python.exe'])
        self.assertEqual(uses[root/'python.exe']['use'],'execute')
        self.assertEqual(uses[root/'cli-32.exe']['use'],'retained')
        self.assertEqual(uses[root/'cli-64.exe']['use'],'retained')
        self.assertTrue(all(uses[root/p]['use']=='load' for p in ('engine.pyd','engine.dll','plugins/extra.exe')))
        with self.assertRaises(ValueError):pe_uses(native, [], {}, set(), [])
        with self.assertRaises(ValueError):pe_uses(native, [], {}, set(), [root/'missing.exe'])
        with self.assertRaises(ValueError):pe_uses(native, [dict(path=str(root/'missing.pyd'))], {}, set(), [root/'python.exe'])

    def test_v3_parent_and_worker_retain_every_format_but_never_allow_its_load(self):
        for machine in (0x14c, 0xaa64, 0x8664):
            f = BoundedFixture(contract=PE_CONTRACT)
            path = add_retained(f, image(machine, edges=True), 'cli-64.exe')
            f.sync()
            for scope in ('parent','worker'):
                evidence = f.validate(scope)
                self.assertIn(path, evidence.ledger.native)
                self.assertEqual(dict(evidence.ledger.pe)[path].machine, machine)
                self.assertFalse(evidence.allows_native(path))
                with self.assertRaises(ValueError):evidence.resolve_dll(path.name)
                self.assertTrue(evidence.allows_native(f.dll))
                with self.assertRaises(ValueError):
                    evidence.check_execution((str(path),*evidence.execution_argv[1:]),
                                             evidence.execution_cwd,dict(evidence.execution_environment))

    def test_promoting_a_retained_unsupported_image_to_any_active_use_stops(self):
        for machine in (0x14c, 0xaa64):
            for use in ('execute','interpreter','module','dll','plugin'):
                with self.subTest(machine=machine,use=use):
                    f = BoundedFixture(contract=PE_CONTRACT)
                    suffix = '.pyd' if use=='module' else '.dll' if use=='dll' else '.exe'
                    path = add_retained(f,image(machine),'resource'+suffix)
                    for scope in ('parent','worker'):
                        if use=='execute':f.record['profiles'][scope]['execution']['argv'][0]=str(path)
                        if use=='interpreter':next(p for p in f.items[scope] if p['path']==str(path))['role']='interpreter'
                        if use=='module':
                            f.ledgers[scope]['modules'].append(dict(name='resource',path=str(path),package=False,reason='synthetic extension'))
                            f.ledgers[scope]['searches'].extend(dict(kind=kind,path=str(path.parent),reason='synthetic extension root') for kind in ('module','dll'))
                        if use=='dll':
                            f.ledgers[scope]['dll_bindings'].append(dict(name=path.name,path=str(path),reason='synthetic load'))
                            f.ledgers[scope]['searches'].append(dict(kind='dll',path=str(path.parent),reason='synthetic load root'))
                        if use=='plugin':f.ledgers[scope]['searches'].append(dict(kind='plugin',path=str(path.parent),reason='synthetic plugin root'))
                    with self.assertRaises(ValueError):f.sync()

    def test_retained_dependency_edges_must_still_resolve(self):
        f = BoundedFixture(contract=PE_CONTRACT)
        raw = bytearray(image(0x14c, edges=True))
        raw[0x380:0x380+13] = b'foreignx.dll\0'
        add_retained(f,bytes(raw))
        with self.assertRaisesRegex(ValueError,'unresolved PE dependency'):f.sync()

    def test_old_contract_and_cross_version_ledgers_keep_refusing_retained_x86(self):
        for contract in (CONTRACT, PE_CONTRACT):
            f = BoundedFixture(contract=contract)
            add_retained(f,image(0x14c))
            if contract==CONTRACT:
                with self.assertRaises(ValueError):f.sync()
            else:
                f.sync()
                for scope in ('parent','worker'):
                    f.ledgers[scope]['version']='puella-bounded-runtime-ledger-v2'
                with self.assertRaisesRegex(ValueError,'contract mismatch'):f.sync()

    def test_v3_identity_pin_and_unknown_binding_are_not_relaxed(self):
        f = BoundedFixture(contract=PE_CONTRACT); path=add_retained(f,image(0x14c)); f.sync()
        old=f.held[path]; f.held[path]=(old[0],old[1],old[2],old[3]+1,old[4])
        with self.assertRaisesRegex(ValueError,'identity mismatch'):f.validate('worker')
        f.held[path]=old
        row=f.record['profiles']['worker']['inventory']
        next(p for p in row if p['path']==str(path))['sha256']='0'*64
        f.refresh()
        with self.assertRaisesRegex(ValueError,'pin mismatch'):f.validate('worker')

    def candidate(self, *, new=True, target_suffix='setuptools/cli-32.exe'):
        value = copy.deepcopy(old_inputs.recipe())
        value['targets'] = [next(p['target'] for p in value['runtime_plan']['profiles']['worker']['inputs']
                                 if (p['target']==str(r.PYTHON/'python.exe') if target_suffix=='python.exe' else
                                     p['target'].replace('\\','/').endswith(target_suffix)))]
        if new:
            value.update(stage=r.PE_STAGE,execution_targets={'worker':[str(r.PYTHON/'python.exe')]})
        return value

    def collect(self, value, body, *, changed=False):
        paths,dirs,native=r.validate_spec(value,Path(value['launch_directory']))
        path=paths[0]; closed=[]
        @contextmanager
        def read(requested):
            self.assertEqual(requested,path)
            def recheck():
                if changed:raise ValueError('synthetic identity changed')
            try:yield (42,'a'*32,len(body),100,1),lambda offset,count:body[offset:offset+count],recheck
            finally:closed.append(path)
        names=lambda directory,limit:iter(sorted(p for p in native if p.parent==directory))
        try:return r.collect(value,paths,dirs,native,read,names,clock=lambda:0),closed
        finally:self.assertEqual(closed,[path])

    def test_new_candidate_keeps_hash_identity_and_every_architecture(self):
        for machine in (0x14c,0xaa64,0x8664):
            body=image(machine,edges=True); value=self.candidate()
            result,closed=self.collect(value,body)
            row=result['files'][0]
            self.assertEqual(row['sha256'],hashlib.sha256(body).hexdigest())
            self.assertEqual(row['size'],len(body));self.assertEqual(row['identity'],[42,'a'*32,len(body),100,1])
            self.assertEqual(row['pe']['machine'],machine);self.assertEqual(row['pe']['use'],'retained')
            self.assertEqual(len(row['pe']['edges']),3)
            self.assertEqual(result['version'],'puella-runtime-inputs-candidate-v2')
            self.assertFalse(result['admission']);self.assertFalse(result['source_activation'])
            self.assertEqual(result['real_tts'],'NO_GO')
        with self.assertRaises(r.CandidateFailure):self.collect(self.candidate(new=False),image(0x14c))

    def test_candidate_rejects_unknown_execution_skip_fields_and_inconsistent_collection_scope(self):
        for change in ('execution','skip','stage'):
            value=self.candidate()
            if change=='execution':value['execution_targets']['worker']=[value['targets'][0]]
            elif change=='skip':value['skip_pe']=value['targets']
            else:value['stage']=r.STAGE
            with self.assertRaises(ValueError):r.validate_spec(value,Path(value['launch_directory']))
        value=self.candidate(); paths,dirs,native=r.validate_spec(value,Path(value['launch_directory']))
        with self.assertRaises(r.CandidateFailure):
            r.collect(value,paths,(),native,lambda *a:self.fail('must refuse before read'),lambda *a:(),clock=lambda:0)

    def test_candidate_active_executable_and_identity_mismatch_still_stop(self):
        value=self.candidate(target_suffix='python.exe')
        with self.assertRaises(r.CandidateFailure):self.collect(value,image(0x14c))
        with self.assertRaises(r.CandidateFailure):self.collect(self.candidate(),image(0xaa64),changed=True)
        with self.assertRaises(r.CandidateFailure):self.collect(self.candidate(),b'not a PE image')

    def test_aggregate_pe_read_and_byte_caps_are_preserved_for_candidate_and_product(self):
        self.assertEqual((r.MAX_PE_BYTES,r.MAX_PE_READS),(128*1024**2,250000))
        self.assertEqual((d.MAX_PE_TOTAL_BYTES,d.MAX_PE_TOTAL_READS),(128*1024**2,250000))
        for module, read_name, byte_name in ((r,'MAX_PE_READS','MAX_PE_BYTES'),(d,'MAX_PE_TOTAL_READS','MAX_PE_TOTAL_BYTES')):
            for which in ('reads','bytes'):
                f=BoundedFixture(contract=PE_CONTRACT) if module is d else None
                with patch.object(module,read_name,2 if which=='reads' else 250000), \
                        patch.object(module,byte_name,2 if which=='bytes' else 128*1024**2):
                    with self.assertRaises(ValueError):
                        if module is r:self.collect(self.candidate(),image(0xaa64))
                        else:f.validate('worker')

    def real_view(self, views):
        class View(BoundedRuntimeView):
            def __init__(self,*args,**kwargs):
                super().__init__(*args,**kwargs)
                # Exclude only unrelated preloaded test-harness modules.
                # Actual construction, installation, audit and expiry run.
                self.check_preloaded=lambda:None
                # Synthetic directory census, with the actual comparison intact.
                self.raw_listdir=lambda root:[p.name for p,_,_ in self.evidence.ledger.pins if p.parent==root]
                # Qt is outside this Offline probe; the existing Qt/plugin
                # synthetic regressions cover its ordering and mismatch checks.
                self.configure_qt_plugins=lambda:None
                views.append(self)
        return View

    def test_v3_parent_installs_real_view_before_gui_and_expires_after_return(self):
        from app.smoke import tts_first_trial_coordinator as c
        f=BoundedFixture(contract=PE_CONTRACT); evidence=f.validate('parent'); views=[]
        bindings=c.NativeBindings(None,None);bindings._trusted_parent=(evidence,lambda:None)
        def gui(*args,**kwargs):
            self.assertTrue(views[0].active);self.assertIn(views[0],sys.meta_path)
            self.assertIsNone(views[0].find_spec('undeclared'))
            with self.assertRaises(ValueError):views[0].find_spec('openai')
            return dict(physical=True,succeeded=True)
        before=(sys.meta_path,sys.path,os.listdir,os.scandir)
        with patch.object(c,'fresh_real_factory',return_value=(object(),NS(admitted=lambda:True))), \
                patch.object(bindings,'_admit_trusted_parent'), \
                patch('app.smoke.tts_bounded_runtime.BoundedRuntimeView',self.real_view(views)), \
                patch.object(c,'run_gui',gui):
            self.assertTrue(bindings.gui(f.plan)['succeeded'])
        self.assertEqual(len(views),1);self.assertFalse(views[0].active)
        self.assertEqual(before,(sys.meta_path,sys.path,os.listdir,os.scandir))
        with self.assertRaises(ValueError):views[0].check()

    def test_v3_worker_real_view_is_inside_independent_custody_and_cancel_return(self):
        from app.smoke import tts_real_entry as e, tts_entry_assets as assets
        f=BoundedFixture(contract=PE_CONTRACT);evidence=f.validate();views=[];events=[]
        @contextmanager
        def retained(plan,**kwargs):
            kwargs['snapshots'](f.held.items());kwargs['inspect'](f.read_at);events.append('held')
            try:yield lambda:None
            finally:
                self.assertFalse(views[0].active);events.append('release')
        @contextmanager
        def empty(*args,**kwargs):yield
        class Loader:
            installed=empty
            activate=empty
        bindings=object.__new__(e._EntryBindings);bindings._loader=Loader()
        bindings._policy=NS(bind_runtime=lambda *a,**k:None,unbind_runtime=lambda:events.append('unbind'),authorized=lambda:True)
        def inspector(plan,*,accept,held):
            def inspect(reader):
                self.assertTrue(held());accept(evidence);events.append('independent-inspect')
            return inspect
        before=(sys.meta_path,sys.path,os.listdir,os.scandir)
        with patch.object(e._EntryBindings,'_check'),patch.object(assets,'retain_inventory',retained), \
                patch.object(assets,'asset_inventory'),patch('app.smoke.tts_entry_policy.retain_scratch',empty), \
                patch('app.smoke.tts_runtime_dependencies.worker_runtime_inspector',inspector), \
                patch('app.smoke.tts_bounded_runtime.BoundedRuntimeView',self.real_view(views)), \
                patch.object(os,'add_dll_directory',empty):
            with self.assertRaisesRegex(RuntimeError,'cancel'):
                with bindings.dependency_scope(f.plan):
                    self.assertIn(views[0],sys.meta_path);self.assertTrue(views[0].active)
                    raise RuntimeError('cancel')
        self.assertEqual(events,['independent-inspect','held','unbind','release'])
        self.assertEqual(before,(sys.meta_path,sys.path,os.listdir,os.scandir))
        with self.assertRaises(ValueError):views[0].check()

    def test_v3_uses_existing_bounded_view_and_unknown_contracts_are_not_bounded(self):
        self.assertTrue(is_bounded({'version':6,'runtime_contract':{'id':PE_CONTRACT}}))
        self.assertTrue(is_bounded({'version':6,'runtime_contract':{'id':CONTRACT}}))
        self.assertFalse(is_bounded({'version':6,'runtime_contract':{'id':'unknown'}}))

    def test_actual_250000th_request_is_last_underlying_read_for_both_paths(self):
        value=self.candidate()
        value['targets']=sorted([str(r.PYTHON/'python.exe'),value['targets'][0],
                                next(p['target'] for p in value['runtime_plan']['profiles']['worker']['inputs']
                                     if p['target'].replace('\\','/').endswith('setuptools/cli-arm64.exe'))])
        paths,dirs,native=r.validate_spec(value,Path(value['launch_directory']))
        body=image();counter=[0]
        @contextmanager
        def reader(path):
            def at(offset,count):
                if count==0:counter[0]+=1
                return body[offset:offset+count]
            yield (42,'a'*32,len(body),100,1),at,lambda:None
        def exercise(read,size,**kwargs):
            for _ in range(100000):read(0,0)
            return d.PeEvidence((),())
        with patch.object(d,'inspect_pe',exercise),self.assertRaises(r.CandidateFailure) as stopped:
            r.collect(value,paths,dirs,native,reader,lambda *a:(),clock=lambda:0)
        self.assertEqual(counter[0],250000)
        self.assertEqual(stopped.exception.facts['pe_reads'],250000)
        f=BoundedFixture(contract=PE_CONTRACT);add_retained(f,image());f.sync()
        original=f.read_at;counter[0]=0
        def at(path,offset,count):
            if count==0:counter[0]+=1
            return original(path,offset,count)
        f.read_at=at
        with patch.object(d,'inspect_pe',exercise),self.assertRaisesRegex(ValueError,'total work budget'):
            f.validate('worker')
        self.assertEqual(counter[0],250000)
