"""Schema 6 assembly with synthetic files/owners only; no Qt or native worker."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from app.smoke import tts_real_entry as entry
from app.smoke import tts_entry_assets as assets
from app.smoke import tts_first_trial_coordinator as coordinator
from app.smoke.tts_personal_contract import SCOPE, personal_conditions, record_documents
from app.smoke.tts_runtime_trust import CONTRACT, SAFETY_SOURCES
from tts_candidate_fixture import candidate, synthetic_bytes

NOW=datetime(2020,1,1,0,30,tzinfo=timezone.utc)


def trusted_candidate(directory):
    plan=candidate(directory)
    plan.update(version=6,scope=SCOPE,startup_contract='prepared-lease-v1')
    plan['rights']['sony']='UNKNOWN'
    plan['rights_records']['sony']=str(Path(plan['root'])/'licenses/sony-license-facts.json')
    plan['personal_local']=personal_conditions(plan)
    plan['timeouts'].update(asset_prepare=300000,prepared_hold=5000,session_ready=1200000)
    plan['environment']['TORCH_DEVICE_BACKEND_AUTOLOAD']='0'
    for relative in (*SAFETY_SOURCES,'app/smoke/tts_personal_contract.py'):
        path=Path(plan['repo'])/relative
        path.write_bytes(b'# synthetic fixed safety source; never imported\n')
        plan['files'].append(coordinator.pin(path,path.read_bytes(),'source'))
    record=directory/'runtime-trust.json'
    record.write_bytes(b'{}')  # Structural candidate only, cannot pass runtime admission.
    plan['runtime_contract']=dict(id=CONTRACT,record=str(record))
    plan['files'].append(coordinator.pin(record,b'{}','dependency'))
    for path,data in record_documents(plan).items():
        path.write_bytes(data)
        plan['files'].append(coordinator.pin(path,data))
    from app.smoke.tts_source_pin import transitions
    plan['activation_diff'],plan['reseal_diff']=transitions(plan)
    return plan


class TrustedIntegrationTests(unittest.TestCase):
    sequence=0
    def setUp(self):
        type(self).sequence+=1
        self.directory=Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])/'i'/str(type(self).sequence)
        self.directory.mkdir(parents=True)
        catalogue=tuple(replace(a,size=len(synthetic_bytes(a)),sha256=hashlib.sha256(synthetic_bytes(a)).hexdigest())
                        for a in assets.PUBLIC_ASSETS)
        self.patch=patch.object(assets,'PUBLIC_ASSETS',catalogue)
        self.patch.start();self.addCleanup(self.patch.stop)
        self.plan=trusted_candidate(self.directory)

    @contextmanager
    def active(self):
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):return NOW
        with patch.object(entry,'datetime',Clock),patch.object(entry,'_APPROVED_REAL_PIN',entry.canonical(self.plan)):
            yield entry.RealTtsLaunch(entry.canonical(self.plan))

    def test_new_schema_is_prepared_but_closed_until_exact_source(self):
        launch=entry.validate_plan(self.plan,now=NOW,verify_files=False)
        self.assertTrue(launch.prepared_startup)
        self.assertFalse(launch.admitted())
        with self.active() as active:
            self.assertTrue(active.admitted())
            self.assertEqual(active.tts_options()['worker_environment']['TORCH_DEVICE_BACKEND_AUTOLOAD'],'0')
            with patch.object(entry,'_APPROVED_REAL_PIN',None):self.assertFalse(active.admitted())
            changed=json.loads(entry.canonical(self.plan));changed['expires_utc']='2020-01-01T00:00:01Z'
            with patch.object(entry,'_APPROVED_REAL_PIN',entry.canonical(changed)):
                self.assertFalse(entry.RealTtsLaunch(entry.canonical(changed)).admitted())

    def test_runtime_contract_never_extends_old_schema_or_weakens_fields(self):
        for change in ('old3','old4','old5','extra','contract-id','record-role','record-missing','backend','safety-source'):
            p=json.loads(entry.canonical(self.plan))
            if change.startswith('old'):p['version']=int(change[-1])
            elif change=='extra':p['runtime_contract']['allow_unknown']=True
            elif change=='contract-id':p['runtime_contract']['id']='other'
            elif change=='record-role':next(x for x in p['files'] if x['path']==p['runtime_contract']['record'])['role']='source'
            elif change=='record-missing':p['files']=[x for x in p['files'] if x['path']!=p['runtime_contract']['record']]
            elif change=='backend':p['environment']['TORCH_DEVICE_BACKEND_AUTOLOAD']='1'
            else:p['files']=[x for x in p['files'] if not x['path'].endswith('tts_trusted_loader.py')]
            with self.subTest(change=change),self.assertRaises(ValueError):entry.validate_plan(p,now=NOW,verify_files=False)

    def test_creator_inspects_its_own_snapshots_and_rechecks_same_lease(self):
        events=[]
        @contextmanager
        def retain(plan,**kwargs):
            kwargs['snapshots'](((Path('synthetic'),(1,'1'*32,1,1,1)),))
            kwargs['inspect']('creator-reader')
            events.append('held')
            yield lambda:events.append('recheck')
            events.append('released')
        @contextmanager
        def scratch(*args,**kwargs):yield
        def inspector(plan,*,held,**kwargs):
            def inspect(reader):
                self.assertEqual(reader,'creator-reader')
                self.assertEqual(len(held()),1);events.append('creator-inspected')
            return inspect
        with self.active() as launch,patch.object(assets,'retain_inventory',retain),\
                patch.object(assets,'asset_inventory'),patch('app.smoke.tts_entry_policy.retain_scratch',scratch),\
                patch('app.smoke.tts_runtime_dependencies.worker_runtime_inspector',inspector):
            with launch.verification_scope(lambda:False) as current:current()
        self.assertEqual(events,['creator-inspected','held','recheck','released'])

    def test_worker_bootstrap_precedes_guard_without_application_load(self):
        events=[]
        bindings=object.__new__(entry._EntryBindings)
        with patch.object(entry._EntryBindings,'_check'),\
                patch('app.smoke.tts_trusted_loader.prepare_loader_bootstrap',lambda p:events.append('bootstrap') or object()),\
                patch('app.smoke.tts_trusted_loader.TrustedLoaderAdapter',lambda *a:events.append('adapter') or object()),\
                patch('app.smoke.stage_b_child.install_guard',lambda *a,**k:events.append('guard')):
            self.assertTrue(bindings.establish_isolation(self.plan))
        self.assertEqual(events,['bootstrap','adapter','guard'])

    def test_worker_independent_validation_activates_only_inside_retained_scope(self):
        events=[];evidence=NS(ledger=object())
        @contextmanager
        def retain(plan,**kwargs):
            kwargs['snapshots'](((Path('worker'),(2,'2'*32,2,2,1)),))
            kwargs['inspect']('worker-reader');events.append('held')
            try:yield lambda:events.append('same-handle-recheck')
            finally:events.append('release')
        @contextmanager
        def empty(*a,**k):yield
        def inspector(plan,*,accept,held):
            def inspect(reader):
                self.assertEqual(reader,'worker-reader');self.assertIn(Path('worker'),held())
                events.append('worker-inspected');accept(evidence)
            return inspect
        class Loader:
            @contextmanager
            def installed(self):
                events.append('installed')
                try:yield
                finally:events.append('restored')
            @contextmanager
            def activate(self,found,*,recheck):
                self_outer.assertIs(found,evidence);recheck();events.append('active')
                try:yield
                finally:events.append('revoked')
        self_outer=self
        bindings=object.__new__(entry._EntryBindings)
        bindings._loader=Loader()
        bindings._policy=NS(bind_runtime=lambda *a,**k:events.append('bound'),unbind_runtime=lambda:events.append('unbound'))
        before=list(__import__('sys').path)
        with patch.object(entry._EntryBindings,'_check'),patch.object(assets,'retain_inventory',retain),\
                patch.object(assets,'asset_inventory'),patch('app.smoke.tts_entry_policy.retain_scratch',empty),\
                patch('app.smoke.tts_runtime_dependencies.worker_runtime_inspector',inspector),\
                patch.object(os,'add_dll_directory',empty):
            with self.assertRaisesRegex(RuntimeError,'synthetic'):
                with bindings.dependency_scope(self.plan):
                    events.append('imports');raise RuntimeError('synthetic')
        self.assertEqual(events,['worker-inspected','bound','held','installed','same-handle-recheck','active',
                                 'imports','unbound','revoked','restored','release'])
        self.assertEqual(__import__('sys').path,before)

    def test_parent_qualification_is_not_late_source_admission(self):
        owner=coordinator.NativeBindings(lambda _:True,lambda _:None)
        plan=self.plan;wire=entry.canonical(plan);events=[]
        launch=NS(plan_bytes=wire,admitted=lambda:True)
        evidence=NS(profile='parent',plan_bytes=wire,check_execution=lambda *a:events.append('environment'))
        with self.assertRaises(coordinator.TrialStopped):owner._admit_trusted_parent(plan,launch)
        owner._trusted_parent=(evidence,lambda:events.append('retained'))
        owner._admit_trusted_parent(plan,launch)
        self.assertEqual(events,['retained','environment'])
        changed=json.loads(wire);changed['commit']='2'*40
        with self.assertRaises(coordinator.TrialStopped):
            owner._admit_trusted_parent(changed,NS(plan_bytes=entry.canonical(changed),admitted=lambda:True))
        with self.assertRaises(coordinator.TrialStopped):
            owner._admit_trusted_parent(plan,NS(plan_bytes=wire,admitted=lambda:False))

    def test_no_parent_qualification_means_no_qt_or_gui(self):
        owner=coordinator.NativeBindings(lambda _:True,lambda _:None)
        launch=NS(plan_bytes=entry.canonical(self.plan),admitted=lambda:True)
        with patch.object(coordinator,'fresh_real_factory',return_value=(object(),launch)),\
                patch.object(coordinator,'run_gui') as run:
            result=owner.gui(self.plan)
        self.assertFalse(result['succeeded']);run.assert_not_called()
        self.assertEqual(result['dependency_closure'],'UNKNOWN')
        self.assertEqual(result['windows_loader_context'],'UNKNOWN')

    def test_successful_fake_gui_cannot_promote_closure_unknown(self):
        owner=coordinator.NativeBindings(lambda _:True,lambda _:None)
        with patch.object(coordinator,'fresh_real_factory',return_value=(object(),object())),\
                patch.object(owner,'_admit_trusted_parent'),\
                patch.object(coordinator,'run_gui',return_value=dict(physical=True,succeeded=True)):
            result=owner.gui(self.plan)
        self.assertTrue(result['succeeded'])
        self.assertEqual(result['runtime_contract'],CONTRACT)
        self.assertEqual(result['dependency_closure'],'UNKNOWN')
        self.assertEqual(result['windows_loader_context'],'UNKNOWN')

    def test_live_private_recipe_envelopes_do_not_create_record_hash_cycle(self):
        from test_tts_runtime_trust import SyntheticTrustedRuntime
        from app.smoke import stage_b_dependencies as dependencies
        from app.smoke.tts_runtime_trust import TrustedRuntimeEvidence
        import sys
        fixture=SyntheticTrustedRuntime(parent_entry=True)
        fixture.plan['evidence']=str(fixture.base/'evidence')
        fixture.rebind_plan()
        directory=fixture.base
        # Launch must be disjoint from root/evidence; move only the caller
        # envelope and parent ledger to the already-fixed ledger directory.
        directory=fixture.base/'launch'
        old=fixture.ledger_paths['parent'];new=directory/'parent-runtime.json'
        fixture.blobs[new]=fixture.blobs.pop(old)
        for item in fixture.items['parent']:
            if item['path']==str(old):item['path']=str(new)
        profile=fixture.record['profiles']['parent'];profile['ledger']=str(new)
        for item in profile['inventory']:
            if item['path']==str(old):item['path']=str(new)
        fixture.ledger_paths['parent']=new
        fixture.refresh()
        # Preserve synthetic identity when only the fixture ledger path moves.
        ledger_row=next(p for p in profile['inventory'] if p['path']==str(new))
        ledger_row['identity']=list(fixture.held[new]);fixture.refresh()
        recipe=dict(plan=fixture.plan,parent_files=fixture.items['parent'],parent_site=str(fixture.base/'qt'),
                    launch_directory=str(directory),dependency_sets=dict(
                    parent=[p['path'] for p in fixture.items['parent']],worker=[p['path'] for p in fixture.items['worker']]))
        raw=coordinator.encoded(recipe);path=directory/'recipe.json'
        before=(42,'a'*32,len(raw),123,1);events=[]
        owner=coordinator.NativeBindings(lambda _:True,events.append)
        owner.launch_record=b'{"synthetic_creation":true}'
        @contextmanager
        def opened(*a,**k):yield 123,io.BytesIO(raw)
        @contextmanager
        def retained(items,**kwargs):
            self.assertEqual(len(items),len(fixture.items['parent'])+2)
            snapshots=dict(fixture.held);snapshots[path]=before
            other=directory/'launch-created.json';snapshots[other]=(42,'b'*32,len(owner.launch_record),123,1)
            kwargs['snapshots'](snapshots.items())
            kwargs['inspect'](fixture.read_at)
            events.append('retained-envelope-and-runtime')
            try:yield lambda:events.append('rechecked')
            finally:events.append('released')
        with patch.object(dependencies,'dependency_path',lambda p:p),patch.object(dependencies,'_opened',opened),\
                patch.object(dependencies,'_snapshot',lambda *a:before),patch.object(owner,'recipe_acl'),\
                patch.object(coordinator,'__file__',str(fixture.repo/'app/smoke/tts_first_trial_coordinator.py')),\
                patch.object(sys,'executable',str(fixture.python)),patch.object(assets,'retain_items',retained),\
                patch.object(owner,'host'),patch.object(TrustedRuntimeEvidence,'check_execution'):
            with owner.private_recipe(directory) as decoded:
                self.assertEqual(owner._parent_runtime_items(decoded),fixture.items['parent'])
                with owner.parent_scope(decoded):
                    evidence,recheck=owner._trusted_parent
                    self.assertEqual(evidence.profile,'parent');recheck()
                    self.assertIn('retained-envelope-and-runtime',events)
                self.assertIsNone(owner._trusted_parent)
                changed=json.loads(coordinator.encoded(decoded))
                changed['parent_files'][-2]['sha256']='0'*64
                with self.assertRaises(coordinator.TrialStopped):owner._parent_runtime_items(changed)
                owner._recipe_envelope=(owner._recipe_envelope[0],(43,*before[1:]))
                with self.assertRaises(coordinator.TrialStopped):
                    with owner.parent_scope(decoded):self.fail('changed envelope identity admitted')
            self.assertIsNone(owner._recipe_envelope)
            with self.assertRaises(coordinator.TrialStopped):owner._parent_runtime_items(decoded)
        self.assertIn('released',events)
