"""Saved plan and fake file/owner probes only. No installed runtime is opened."""
from contextlib import contextmanager
import io
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

from app.smoke import tts_runtime_layout as layout
from app.smoke import tts_runtime_inputs as inputs
from app.smoke import tts_first_trial_coordinator as c
from app.smoke import tts_entry_assets as assets
from test_tts_runtime_inputs import recipe,InputTests


def spec():
    value=recipe()
    return {k:(layout.STAGE if k=='stage' else v) for k,v in value.items() if k not in {'profiles','targets'}}


class LayoutTests(unittest.TestCase):
    def test_offline_bundle_has_four_native_calls_and_exact_nonexecuting_pins(self):
        from scripts.prepare_runtime_layout_plan import build,BOOTSTRAP,RUNTIME
        value=spec();out=inputs.REPO/'outputs/runtime-final-preparation-plan-synthetic'
        seen=[]
        def source_hash(name):seen.append(name);return 'a'*64
        documents,record=build(value['runtime_plan'],b'_APPROVED_REAL_PIN = None\n','a'*40,out,'b'*32,'c'*32,source_hash)
        manifest=json.loads(documents['manifest.json'])
        self.assertEqual(set(seen),set(BOOTSTRAP)|{'app/smoke/tts_real_entry.py'})
        self.assertEqual(record['manifest_sha256'],hashlib.sha256(documents['manifest.json']).hexdigest())
        self.assertEqual(record['approval_sha256'],hashlib.sha256(documents['approval-request.txt']).hexdigest())
        self.assertEqual(len(record['commands']),4)
        for row in manifest['artifacts']:
            self.assertEqual(hashlib.sha256(documents[row['name']]).hexdigest(),row['sha256'])
        for name,sha in record['commands'].items():
            raw=documents[name];self.assertEqual(hashlib.sha256(raw).hexdigest(),sha)
            text=raw.decode();self.assertIn('finally { & $check }',text)
            self.assertIn('128MB',text);self.assertIn('ReparsePoint',text)
            self.assertNotIn('ExecutionPolicy',text);self.assertNotIn('Invoke-Expression',text)
            if '-save-' in name:self.assertEqual(text.count(' < '),1);self.assertIn('cmd.exe',text)
            else:self.assertNotIn('cmd.exe',text)
        for name in ('layout-recipe.json','inputs-recipe.json'):
            self.assertLess(len(documents[name]),c.MAX_RECIPE)
        self.assertFalse(manifest['admission']);self.assertFalse(record['executed'])
        self.assertEqual(manifest['runtime_pins'],'prior-expected-values-not-newly-measured')
        self.assertTrue(all(not p.startswith(str(inputs.REPO)) for p,_ in RUNTIME))
        with self.assertRaises(ValueError):build(value['runtime_plan'],b'_APPROVED_REAL_PIN = b"active"\n','a'*40,out,'b'*32,'c'*32,source_hash)

    def test_fixed_56_copy_map_and_complete_candidate_plan(self):
        value=spec();pairs,directories=layout.validate_spec(value,Path(value['launch_directory']))
        self.assertEqual(len(pairs),56);self.assertEqual(directories[0],inputs.PARENT)
        self.assertEqual(len({dst for _,dst in pairs}),56)
        self.assertEqual(len([dst for _,dst in pairs if dst.parent==inputs.PARENT/'bin']),8)
        self.assertFalse(any(dst.name.startswith('vcruntime') for _,dst in pairs))
        for src,dst in pairs:
            self.assertTrue(dst.is_relative_to(inputs.PARENT));self.assertNotEqual(src,dst)
        for mode in ('plan','stage','extra','launch'):
            changed=dict(value)
            if mode=='plan':changed['runtime_plan']=dict(value['runtime_plan'],target_pins='TRUSTED')
            elif mode=='stage':changed['stage']=inputs.STAGE
            elif mode=='extra':changed['copies']=[]
            else:changed['launch_directory']=str(inputs.REPO/'outputs/public-runtime-bounded-02')
            with self.subTest(mode=mode),self.assertRaises(ValueError):
                layout.validate_spec(changed,Path(changed['launch_directory']))
        bundle=layout.recipes(value['runtime_plan'],value['closed_source'],layout_id='b'*32,inputs_id='c'*32)
        self.assertEqual(bundle['counts']['copies'],56);self.assertEqual(bundle['counts']['targets'],10346)
        self.assertFalse(bundle['admission']);self.assertEqual(bundle['status'],'UNAPPROVED')
        self.assertEqual(c.decode_private_recipe(Path(bundle['layout_recipe']['launch_directory']),c.encoded(bundle['layout_recipe'])),bundle['layout_recipe'])
        with self.assertRaises(ValueError):inputs.validate_spec(value,Path(value['launch_directory']))
        with self.assertRaises(ValueError):layout.recipes(value['runtime_plan'],value['closed_source'],layout_id='b'*32,inputs_id='b'*32)

    def io(self,pairs,*,mode=None):
        data={src:('synthetic '+str(i)).encode() for i,(src,_) in enumerate(pairs)}
        sources={src:i+1 for i,(src,_) in enumerate(pairs)}
        targets={dst:i+1001 for i,(_,dst) in enumerate(pairs)}
        events=[]
        @contextmanager
        def read(path):
            events.append(('read',path));body=data[path]
            is_target=path in targets
            identifier=targets[path] if is_target else sources[path]
            if mode=='same_identity' and is_target:identifier=identifier-1000
            before=(42,format(identifier,'032x'),len(body),100,2 if not is_target or mode=='target_links' else 1)
            def at(offset,size):
                value=body[offset:offset+size]
                if mode=='short' and not is_target:return value[:-1]
                if mode=='readback' and is_target:return b'x'*size
                return value
            def recheck():
                if mode=='source_changed' and not is_target:raise ValueError('synthetic identity difference')
            try:yield before,at,recheck
            finally:events.append(('read_returned',path))
        @contextmanager
        def write(path):
            events.append(('write',path))
            if path in data:raise FileExistsError('synthetic collision')
            stream=io.BytesIO()
            try:
                yield (lambda block:0) if mode=='short_write' else stream.write
                data[path]=stream.getvalue()
            finally:
                events.append(('write_returned',path))
                if mode=='writer_close':raise OSError('synthetic close failure')
        return read,write,data,events

    def test_transfer_receipt_has_fresh_target_identity_and_no_admission(self):
        value=spec();pairs,_=layout.validate_spec(value,Path(value['launch_directory']))
        read,write,data,events=self.io(pairs)
        result=layout.place(value,pairs,read,write,clock=lambda:0)
        self.assertEqual(len(result['files']),56);self.assertFalse(result['admission'])
        self.assertEqual(result['status'],'UNREVIEWED');self.assertEqual(result['real_tts'],'NO_GO')
        for row in result['files']:
            self.assertNotEqual(row['source_identity'][:2],row['target_identity'][:2])
            self.assertEqual(data[Path(row['source'])],data[Path(row['target'])])
        self.assertEqual(sum(event[0]=='write' for event in events),56)
        from app.smoke.tts_runtime_trust import validate_runtime_contract
        with self.assertRaises(ValueError):validate_runtime_contract(result)

    def test_mismatch_partial_failure_and_limits_never_continue_copy(self):
        value=spec();pairs,_=layout.validate_spec(value,Path(value['launch_directory']))
        for mode in ('short','short_write','readback','same_identity','target_links','source_changed','writer_close','size','write_budget','read_budget','deadline','cancel','existing'):
            read,write,data,events=self.io(pairs,mode=mode)
            if mode=='existing':data[pairs[0][1]]=b'preserve'
            ticks=iter((0,901)) if mode=='deadline' else None
            with self.subTest(mode=mode),patch.object(layout,'MAX_FILE',0 if mode=='size' else layout.MAX_FILE), \
                    patch.object(layout,'MAX_WRITE',0 if mode=='write_budget' else layout.MAX_WRITE), \
                    patch.object(layout,'MAX_READ',0 if mode=='read_budget' else layout.MAX_READ):
                with self.assertRaises(inputs.CandidateFailure):
                    layout.place(value,pairs,read,write,cancelled=lambda:mode=='cancel',
                                 clock=(lambda:next(ticks)) if ticks else (lambda:0))
            self.assertLessEqual(sum(event[0]=='write' for event in events),1)
            if mode=='existing':self.assertEqual(data[pairs[0][1]],b'preserve')

    def owner(self,value):return InputTests.owner(self,value)

    def test_native_layout_holds_all_fresh_dirs_and_ends_before_other_stages(self):
        value=spec();pairs,directories=layout.validate_spec(value,Path(value['launch_directory']))
        owner=self.owner(value);events=[];saved=[]
        @contextmanager
        def fresh(path):
            events.append(('enter',path))
            try:yield path
            finally:events.append(('return',path))
        owner.privacy=SimpleNamespace(fresh_directory=fresh)
        owner.writer=lambda p,b:saved.append(p)
        fake=dict(preparation_id=value['preparation_id'],admission=False)
        with patch.object(assets,'retain_items',InputTests.source_scope(self)),patch.object(owner,'host'), \
                patch.object(layout,'place',return_value=fake) as place,patch.object(owner,'prepare_runtime_inputs') as candidate, \
                patch.object(owner,'parent_scope') as parent,patch.object(owner,'prepare') as prepare,patch.object(owner,'gui') as gui:
            result=c.coordinate(value,owner)
            with self.assertRaises(c.TrialStopped):owner.prepare_runtime_layout(value)
        self.assertEqual(result['status'],'RUNTIME_PARENT_LAYOUT_CANDIDATE');self.assertFalse(result['admission'])
        self.assertEqual(events,[('enter',p) for p in directories]+[('return',p) for p in reversed(directories)])
        self.assertEqual(saved,[Path(value['launch_directory'])/'parent-layout.candidate.json'])
        candidate.assert_not_called();parent.assert_not_called();prepare.assert_not_called();gui.assert_not_called()
        self.assertEqual(place.call_args.args[1],pairs)

    def test_native_layout_scope_source_and_unknown_refuse_success(self):
        value=spec()
        class HoldFrame(BaseException):pass
        for mode in ('scope','thread','generation','pin','active','existing','close_unknown'):
            owner=self.owner(value)
            if mode=='scope':owner._runtime_input_scope=None
            if mode=='thread':owner._runtime_input_scope['creator']+=1
            if mode=='generation':owner._runtime_input_scope['raw']=b'other'
            @contextmanager
            def fresh(path):
                if mode=='existing':raise FileExistsError('synthetic existing layout')
                yield path
                if mode=='close_unknown':raise HoldFrame()
            owner.privacy=SimpleNamespace(fresh_directory=fresh)
            from app.smoke import tts_real_entry
            with self.subTest(mode=mode),patch.object(assets,'retain_items',InputTests.source_scope(self,mismatch=mode=='pin')), \
                    patch.object(owner,'host'),patch.object(tts_real_entry,'_APPROVED_REAL_PIN',b'active' if mode=='active' else None), \
                    patch.object(layout,'place',return_value=dict(preparation_id=value['preparation_id'])) as place:
                if mode=='close_unknown':
                    with self.assertRaises(HoldFrame):c.coordinate(value,owner)
                else:
                    self.assertEqual(c.coordinate(value,owner)['status'],'STOPPED');place.assert_not_called()

    def test_exclusive_writer_durability_and_borrow_lifetime(self):
        owner=c.NativeBindings(None,None);events=[]
        class Stream(io.BytesIO):
            def fileno(self):return 42
        @contextmanager
        def opened(*a):
            events.append('open')
            try:yield Stream()
            finally:events.append('close')
        with patch.object(c,'exclusive_stream',opened),patch.object(c.os,'fsync') as fsync:
            with owner._runtime_layout_writer(inputs.PARENT/'bin/synthetic.dll',cancelled=lambda:False) as write:
                self.assertEqual(write(b'abc'),3)
            fsync.assert_called_once_with(42)
            with self.assertRaises(c.TrialStopped):write(b'abc')
        self.assertEqual(events,['open','close'])
