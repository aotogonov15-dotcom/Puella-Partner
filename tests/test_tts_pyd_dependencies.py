"""Explicit PYD dependency contract: synthetic bytes and saved declarations only."""
import hashlib
import ctypes
from pathlib import Path
import unittest
from unittest.mock import patch

from app.smoke import tts_runtime_dependencies as d, tts_runtime_inputs as r
from app.smoke import tts_first_trial_coordinator as c
from app.smoke.tts_bounded_runtime import NAME_CONTRACT, EXPORT_CONTRACT, BoundedRuntimeView
from test_tts_bounded_runtime import BoundedFixture
from test_tts_runtime_dependencies import pe_image
import test_tts_runtime_inputs as old


def add_pyd(f, *, binding=True, module=True):
    target=f.base/'runtime/peer.pyd';body=pe_image()
    f.blobs[target]=body
    f.blobs[f.dll]=pe_image(imported='peer.pyd')
    for scope in ('parent','worker'):
        f.items[scope]=[f._pin(f.dll,f.blobs[f.dll]) if Path(p['path'])==f.dll else p for p in f.items[scope]]
        f.items[scope].append(f._pin(target,body))
        ledger=f.ledgers[scope]
        ledger['files'].append(dict(path=str(target),kind='native',reason='synthetic retained PYD'))
        ledger['dynamic'].append(dict(path=str(target),state='unknown',reason='synthetic no native execution'))
        if module:ledger['modules'].append(dict(name='synthetic_peer',path=str(target),package=False,reason='synthetic exact map'))
        if binding:ledger['dll_bindings'].append(dict(name='PEER.PYD',path=str(target),reason='explicit synthetic dependency'))
    return target


class PydParserTests(unittest.TestCase):
    def parse(self, raw, **options):
        return d.inspect_pe(lambda o,n:raw[o:o+n],len(raw),**options)

    def test_import_and_delay_accept_pyd_only_in_new_policy(self):
        for kind in ('imported','delay'):
            raw=pe_image(**{kind:'Peer.PYD'})
            with self.subTest(kind=kind):
                with self.assertRaises(ValueError):self.parse(raw)
                result=self.parse(raw,name_policy=d.PYD_NAMES)
                self.assertEqual(result.edges,((('import' if kind=='imported' else 'delay'),'peer.pyd'),))

    def test_forwarder_default_explicit_extensions_and_ordinal(self):
        for value,target in (('peer.Func','peer.dll'),('peer.#27','peer.dll'),('peer.dll.Func','peer.dll'),('peer.PYD.Func','peer.pyd')):
            with self.subTest(value=value):
                self.assertEqual(self.parse(pe_image(forwarder=value),name_policy=d.PYD_NAMES).edges,(('forwarder',target),))
        self.assertEqual(self.parse(pe_image(forwarder='peer.pyd.Func')).edges,(('forwarder','peer.pyd.dll'),))

    def test_path_invalid_extension_empty_and_ambiguous_names_refused(self):
        for name in ('peer','peer.exe','peer.pyd.dll/evil','../peer.pyd','C:peer.pyd','peer..pyd','peer@host.pyd'):
            for kind in ('imported','delay'):
                with self.subTest(name=name,kind=kind),self.assertRaises(ValueError):
                    self.parse(pe_image(**{kind:name}),name_policy=d.PYD_NAMES)
        for forwarder in ('peer.exe.Func','peer.other.Func','.Func','peer.','no-dot','../peer.Func'):
            with self.subTest(forwarder=forwarder),self.assertRaises(ValueError):
                self.parse(pe_image(forwarder=forwarder),name_policy=d.PYD_NAMES)

    def test_name_policy_does_not_change_reads_symbols_or_budgets(self):
        raw=pe_image('peer.dll','late.dll','other.#17')
        traces=[]
        for policy in (d.DLL_NAMES,d.PYD_NAMES):
            calls=[]
            result=d.inspect_pe(lambda o,n:(calls.append((o,n)) or raw[o:o+n]),len(raw),name_policy=policy)
            traces.append((result,calls))
            with self.assertRaises(ValueError):self.parse(raw,name_policy=policy,max_reads=7)
            with self.assertRaises(ValueError):self.parse(raw,name_policy=policy,max_bytes=64)
        self.assertEqual(traces[0],traces[1])
        with self.assertRaises(ValueError):self.parse(raw,name_policy='unknown')
        with self.assertRaises(ValueError):d._name('peer.pyd')


class PydContractTests(unittest.TestCase):
    def fixture(self):
        f=BoundedFixture(contract=NAME_CONTRACT);target=add_pyd(f);f.sync();return f,target

    def test_parent_worker_explicit_held_binding_and_unknown_preserved(self):
        f,target=self.fixture()
        for scope in ('parent','worker'):
            evidence=f.validate(scope)
            self.assertEqual(evidence.ledger.name_policy,d.PYD_NAMES)
            self.assertEqual(evidence.resolve_dll('PEER.PYD'),target)
            self.assertTrue(evidence.allows_native(target))
            self.assertIn(('import','peer.pyd'),dict(evidence.ledger.pe)[f.dll].edges)
            with self.assertRaisesRegex(ValueError,'UNKNOWN'):evidence.ledger.require_closed()
            with self.assertRaises(ValueError):evidence.resolve_dll('undeclared.pyd')

    def test_module_map_alone_does_not_authorize_dependency(self):
        f=BoundedFixture(contract=NAME_CONTRACT);add_pyd(f,binding=False)
        with self.assertRaisesRegex(ValueError,'unresolved PE dependency'):f.sync()

    def test_explicit_native_binding_can_supply_load_use_without_python_import(self):
        f=BoundedFixture(contract=NAME_CONTRACT);target=add_pyd(f,module=False);f.sync()
        self.assertEqual(f.validate().resolve_dll('peer.pyd'),target)

    def test_wrong_path_unheld_pin_and_missing_search_refused(self):
        for mode in ('wrong_path','unheld','search'):
            f,target=self.fixture()
            ledger=f.ledgers['worker']
            if mode=='wrong_path':ledger['dll_bindings'][-1]['path']=str(target.with_name('other.pyd'))
            elif mode=='unheld':ledger['files']=[p for p in ledger['files'] if p['path']!=str(target)]
            else:ledger['searches']=[p for p in ledger['searches'] if p['kind']!='dll']
            with self.subTest(mode=mode),self.assertRaises(ValueError):f.sync()

    def test_duplicate_basename_in_fixed_search_context_refused(self):
        f,target=self.fixture();other=f.base/'other/peer.pyd';body=pe_image();f.blobs[other]=body
        for scope in ('parent','worker'):
            ledger=f.ledgers[scope];f.items[scope].append(f._pin(other,body))
            ledger['files'].append(dict(path=str(other),kind='native',reason='synthetic duplicate'))
            ledger['dynamic'].append(dict(path=str(other),state='unknown',reason='synthetic duplicate'))
            ledger['searches'].append(dict(path=str(other.parent),kind='dll',reason='synthetic context'))
        with self.assertRaisesRegex(ValueError,'ambiguous PYD'):f.sync()

    def test_legacy_contract_and_mixed_ledger_versions_refused(self):
        f=BoundedFixture(contract=EXPORT_CONTRACT);add_pyd(f)
        with self.assertRaises(ValueError):f.sync()
        f,target=self.fixture();f.ledgers['worker']['version']='puella-bounded-runtime-ledger-v4'
        with self.assertRaisesRegex(ValueError,'contract mismatch'):f.sync()

    def test_identity_pin_and_use_remain_required(self):
        for mode in ('identity','pin'):
            f,target=self.fixture()
            if mode=='identity':
                prior=f.held[target];f.held[target]=(*prior[:3],prior[3]+1,prior[4])
            else:f.items['worker'][-1]['sha256']='0'*64
            with self.subTest(mode=mode),self.assertRaises(ValueError):f.validate()
        f,target=self.fixture();raw=bytearray(f.blobs[target]);raw[0x84:0x86]=b'\x64\xaa';f.blobs[target]=bytes(raw)
        for scope in ('parent','worker'):
            f.items[scope]=[f._pin(target,bytes(raw)) if Path(p['path'])==target else p for p in f.items[scope]]
        with self.assertRaises(ValueError):f.sync()

    def test_bare_pyd_uses_exact_binding_and_cannot_survive_revocation(self):
        f,target=self.fixture();allowed=[True];calls=[]
        evidence=f.validate('parent');view=BoundedRuntimeView(evidence,lambda:None,authorized=lambda:allowed[0])
        view.raw_listdir=lambda path:[p.name for p in f.blobs if p.parent==path]
        def fake_load(name,**kwargs):calls.append((name,kwargs));return 'synthetic-not-loaded'
        # Exclude only unrelated preloaded test modules, as the existing fixture
        # does. The real installed load closure and revocation checks still run.
        with patch.object(view,'check_preloaded',lambda:None),patch.object(ctypes,'CDLL',fake_load),patch.object(ctypes,'WinDLL',fake_load):
            with view.installed():
                borrowed=ctypes.CDLL
                self.assertEqual(ctypes.CDLL('PEER.PYD'),'synthetic-not-loaded')
                with self.assertRaises(ValueError):ctypes.WinDLL('foreign.pyd')
                allowed[0]=False
                with self.assertRaises(ValueError):ctypes.CDLL('peer.pyd')
            with self.assertRaises(ValueError):borrowed('peer.pyd')
        self.assertEqual(calls,[(str(target),dict(winmode=0x1100))])


class PydCandidateTests(unittest.TestCase):
    def value(self):
        value=old.recipe();value.update(stage=r.NAME_STAGE,execution_targets={'worker':[str(r.PYTHON/'python.exe')]})
        source=r.SITE/'torchaudio/lib/_torchaudio.pyd';target=r.SITE/'torchaudio/lib/libtorchaudio.pyd'
        value['targets']=sorted(map(str,(source,target)))
        value['pyd_bindings']={'worker':[dict(name='LIBTORCHAUDIO.PYD',path=str(target),reason='explicit synthetic observation binding')]}
        return value,source,target

    def collect(self,value,source,target,*,kind='imported',changed=False):
        bodies={source:pe_image(**{kind:'libtorchaudio.pyd' if kind!='forwarder' else 'libtorchaudio.pyd.Func'}),target:pe_image()}
        read,calls=old.InputTests().readers(bodies,changed=changed)
        paths,directories,native=r.validate_spec(value,Path(value['launch_directory']))
        names=lambda directory,limit:(p for p in sorted(native) if p.parent==directory)
        result=r.collect(value,paths,directories,native,read,names,clock=lambda:0,with_metrics=True)
        return result,bodies,calls

    def test_decode_collect_version_explicit_binding_hash_and_identity(self):
        for kind in ('imported','delay','forwarder'):
            value,source,target=self.value()
            c.decode_private_recipe(Path(value['launch_directory']),c.encoded(value))
            (candidate,metrics),bodies,calls=self.collect(value,source,target,kind=kind)
            self.assertEqual(candidate['version'],'puella-runtime-inputs-candidate-v4')
            self.assertEqual(candidate['pyd_bindings']['worker'],[dict(name='libtorchaudio.pyd',path=str(target))])
            self.assertEqual(metrics['files'],2);self.assertEqual(metrics['pe_images'],2)
            for row in candidate['files']:
                self.assertEqual(row['sha256'],hashlib.sha256(bodies[Path(row['path'])]).hexdigest())
                self.assertEqual(row['identity'][2],row['size'])
            self.assertFalse(candidate['admission']);self.assertFalse(candidate['source_activation'])

    def test_missing_binding_is_fixed_stop_even_when_module_mapped(self):
        value,source,target=self.value();value['pyd_bindings']['worker']=[]
        with self.assertRaises(r.CandidateFailure) as caught:self.collect(value,source,target)
        self.assertEqual(caught.exception.facts['diagnostic']['reason'],'PYD_DEPENDENCY_BINDING')

    def test_binding_missing_target_use_search_and_fields_refused(self):
        for mode in ('missing','extra','target','not_load','case_alias'):
            value,source,target=self.value()
            if mode=='missing':value.pop('pyd_bindings')
            elif mode=='extra':value['pyd_bindings']['parent']=[]
            elif mode=='target':value['targets']=[str(source)]
            elif mode=='not_load':value['pyd_bindings']['worker'][0]['path']=str(r.PYTHON/'python.exe')
            else:value['pyd_bindings']['worker'][0]['path']=str(target).upper()
            with self.subTest(mode=mode),self.assertRaises((ValueError,KeyError)):
                r.validate_spec(value,Path(value['launch_directory']))

    def test_old_stage_and_identity_refusal_preserved(self):
        value,source,target=self.value();value['stage']=r.EXPORT_STAGE
        with self.assertRaises(ValueError):r.validate_spec(value,Path(value['launch_directory']))
        value.pop('pyd_bindings')
        with self.assertRaises(r.CandidateFailure) as caught:self.collect(value,source,target)
        self.assertEqual(caught.exception.facts['diagnostic']['reason'],'PE_DLL_BASENAME')
        value,source,target=self.value()
        with self.assertRaises(r.CandidateFailure):self.collect(value,source,target,changed=True)
