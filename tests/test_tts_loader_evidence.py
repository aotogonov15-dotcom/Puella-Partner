"""Pure in-memory ledger/loader claims. No DLL/process/host observation."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import unittest

from app.smoke.tts_runtime_dependencies import validate_runtime_ledger
from test_tts_runtime_dependencies import pe_image


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


class LoaderEvidenceTests(unittest.TestCase):
    def setUp(self):
        root = Path('C:/synthetic/loader')
        self.a, self.b, self.ledger_path = root/'a.dll', root/'b.dll', root/'runtime.json'
        blobs = {self.a: pe_image('b.dll'), self.b: pe_image()}
        record = dict(version='puella-runtime-ledger-v1', scope='worker', sites=[], os=[],
            files=[dict(path=str(p), kind='native', reason='unexecuted synthetic PE') for p in blobs],
            searches=[dict(path=str(root), kind='dll', reason='fixed synthetic search')],
            dynamic=[dict(path=str(p), state='reviewed', reason='unexecuted synthetic PE') for p in blobs])
        blobs[self.ledger_path] = canonical(record)
        pins = [dict(path=str(p), role='dependency', kind='raw', size=len(v), sha256=hashlib.sha256(v).hexdigest())
                for p, v in blobs.items()]
        self.blobs, self.record = blobs, record
        self.ledger = validate_runtime_ledger(pins, self.ledger_path, lambda p,o,n: blobs[p][o:o+n], scope='worker')
        self.held = {self.a: (1, '01'*16, len(blobs[self.a]), 100, 1),
                     self.b: (1, '02'*16, len(blobs[self.b]), 100, 1)}
        self.binding = dict(scope='worker', role='worker', session='synthetic-observer', pid=101,
            process_created=77, generation=3, creator=42, owner='existing-native-slot', pin_sha256='a'*64)
        self.evidence = dict(version='puella-loader-observations-v1', binding=deepcopy(self.binding),
            ledger_sha256=hashlib.sha256(blobs[self.ledger_path]).hexdigest(),
            window=dict(start_ns=1, end_ns=100, start='process-create', end='process-exit', lost=0), events=[])
        self.event('map', instance='a1', path=str(self.a), snapshot=list(self.held[self.a]),
            sha256=hashlib.sha256(blobs[self.a]).hexdigest(), origin='image-event-handle', os_name=None)
        self.event('request', request='r1', source='a1', target='b.dll', edge='import', flags=0,
                   directories=[str(root)])
        self.event('map', instance='b1', path=str(self.b), snapshot=list(self.held[self.b]),
            sha256=hashlib.sha256(blobs[self.b]).hexdigest(), origin='image-event-handle', os_name=None)
        self.event('resolve', request='r1', instance='b1', reused=False)

    def event(self, kind, **fields):
        number = len(self.evidence['events']) + 1
        self.evidence['events'].append(dict(seq=number, at_ns=number + 1, kind=kind, **fields))

    def check(self, evidence=None, held=None, ledger=None, binding=None):
        return (ledger or self.ledger).correlate_loader_evidence(
            self.held if held is None else held, canonical(self.evidence if evidence is None else evidence),
            binding=self.binding if binding is None else binding)

    def refuse(self, mutate):
        data = deepcopy(self.evidence)
        mutate(data)
        with self.assertRaises(ValueError):
            self.check(data)

    def test_selected_identity_matches_but_never_authorizes(self):
        before = deepcopy(self.evidence), deepcopy(self.held), self.ledger
        result = self.check()
        self.assertEqual((result.mapped, result.resolved, result.missing_pe), (2, 1, ()))
        self.assertTrue({'observer-provenance', 'windows-loader-context', 'runtime-abi'} <= set(result.unknown))
        self.assertEqual((self.evidence, self.held, self.ledger), before)
        with self.assertRaisesRegex(ValueError, 'UNKNOWN'):
            self.ledger.require_closed()

    def test_identity_size_hash_and_reopen_are_distinguished(self):
        for field, value in [('snapshot', [1, '03'*16, 4608, 100, 1]), ('sha256', '0'*64)]:
            with self.subTest(field=field):
                self.refuse(lambda d: d['events'][2].__setitem__(field, value))
        for index, value in [(0, 2), (2, 4609), (3, 101), (4, 2)]:
            with self.subTest(index=index):
                self.refuse(lambda d: d['events'][2]['snapshot'].__setitem__(index, value))
        self.evidence['events'][2]['origin'] = 'reopened-path'
        self.assertIn('mapped-file-identity-unproved', self.check().unknown)

    def test_scope_process_generation_creator_owner_and_pin_are_exact(self):
        for key, value in [('scope','parent'), ('role','coordinator'), ('pid',102), ('process_created',78),
                ('generation',4), ('creator',43), ('owner','foreign-slot'), ('session','old-run'), ('pin_sha256','b'*64)]:
            with self.subTest(key=key):
                self.refuse(lambda d: d['binding'].__setitem__(key, value))
        self.refuse(lambda d: d.__setitem__('ledger_sha256', 'c'*64))
        self.refuse(lambda d: d['binding'].__setitem__('pid', True))
        with self.assertRaises(ValueError):
            self.check(binding=dict(self.binding, scope='parent'))

    def test_retained_snapshot_set_must_be_independent_and_complete(self):
        with self.assertRaises(ValueError): self.check(held={})
        with self.assertRaises(ValueError): self.check(held={self.a:self.held[self.a]})
        with self.assertRaises(ValueError): self.check(held={**self.held, self.ledger_path:self.held[self.a]})
        with self.assertRaises(ValueError): self.check(held={**self.held, self.b:(1,'02'*16,1,100,1)})

    def test_undeclared_image_target_and_search_are_refused(self):
        self.refuse(lambda d: d['events'][2].__setitem__('path', 'C:/foreign/b.dll'))
        self.refuse(lambda d: d['events'][1].__setitem__('target', 'foreign.dll'))
        self.refuse(lambda d: d['events'][1].__setitem__('target', 'C:/foreign/b.dll'))
        self.refuse(lambda d: d['events'][1].__setitem__('directories', ['C:/ambient/path']))
        self.refuse(lambda d: d['events'][1].__setitem__('edge', 'delay'))

    def test_loaded_module_reuse_and_stale_unloaded_instance(self):
        self.refuse(lambda d: d['events'][3].__setitem__('reused', True))
        self.event('request', request='r2', source='a1', target=str(self.b), edge='dynamic', flags=0, directories=[])
        self.event('resolve', request='r2', instance='b1', reused=True)
        self.assertEqual(self.check().resolved, 2)
        self.assertIn('dynamic-site-coverage', self.check().unknown)
        self.event('unmap', instance='b1')
        self.event('request', request='r3', source='a1', target='b.dll', edge='dynamic', flags=0, directories=[])
        self.event('resolve', request='r3', instance='b1', reused=True)
        # A historical b1 record cannot satisfy a request after its unmap.
        with self.assertRaises(ValueError): self.check()

    def test_unload_reload_requires_new_instance_and_exact_identity(self):
        self.event('unmap', instance='b1')
        self.event('request', request='r2', source='a1', target='b.dll', edge='dynamic', flags=0, directories=[])
        self.event('map', **{k:v for k,v in self.evidence['events'][2].items() if k not in {'kind','seq','at_ns'}})
        with self.assertRaises(ValueError): self.check()
        self.evidence['events'][-1]['instance'] = 'b2'
        self.event('resolve', request='r2', instance='b2', reused=False)
        self.assertEqual((self.check().mapped, self.check().unmapped), (3,1))
        self.refuse(lambda d: d['events'][-1].__setitem__('reused', True))

    def test_missing_lost_late_ready_and_snapshot_evidence_remain_unknown(self):
        self.evidence['events'] = self.evidence['events'][:1]
        result = self.check()
        self.assertIn('unobserved-PE-edge', result.unknown)
        self.assertIn('unobserved-pinned-image', result.unknown)
        self.evidence['events'][0]['origin'] = 'snapshot'
        self.assertIn('mapped-file-identity-unproved', self.check().unknown)
        for field, value in [('lost',1), ('start','late-attach'), ('end','ready')]:
            with self.subTest(field=field):
                data = deepcopy(self.evidence); data['window'][field] = value
                self.assertIn('incomplete-observation-window', self.check(data).unknown)

    def test_delay_and_forwarder_edges_require_their_own_request_evidence(self):
        from app.smoke.tts_runtime_dependencies import PeEvidence
        ledger = replace(self.ledger, pe=((self.a,PeEvidence((('delay','b.dll'),('forwarder','b.dll')),())),
                                         (self.b,PeEvidence((),()))))
        self.evidence['events'][1]['edge'] = 'delay'
        result = self.check(ledger=ledger)
        self.assertEqual(result.missing_pe, ((self.a,'forwarder','b.dll'),))
        self.event('request', request='f1', source='a1', target='b.dll', edge='forwarder', flags=0, directories=[])
        self.event('resolve', request='f1', instance='b1', reused=True)
        self.assertEqual(self.check(ledger=ledger).missing_pe, ())

    def test_os_declared_name_is_unproven_not_trusted_system32(self):
        self.ledger = replace(self.ledger, os_names=('api-ms-synthetic.dll',))
        self.event('map', instance='os1', path='C:/Windows/System32/provider.dll', snapshot=[2,'03'*16,1,100,1],
                   sha256='d'*64, origin='image-event-handle', os_name='API-MS-SYNTHETIC.DLL')
        self.event('request', request='os-r1', source='a1', target='api-ms-synthetic.dll', edge='dynamic', flags=0, directories=[])
        self.event('resolve', request='os-r1', instance='os1', reused=True)
        self.assertIn('OS-image-selection', self.check().unknown)
        self.refuse(lambda d: d['events'][4].__setitem__('os_name', 'other.dll'))

    def test_order_bounds_duplicates_unfinished_and_malformed_refuse(self):
        self.refuse(lambda d: d['events'][2].__setitem__('seq', 1))
        self.refuse(lambda d: d['events'][2].__setitem__('at_ns', 0))
        self.refuse(lambda d: d['events'][2].__setitem__('at_ns', 101))
        self.refuse(lambda d: d['events'][2].__setitem__('instance', 'a1'))
        self.refuse(lambda d: d['events'][3].__setitem__('instance', 'a1'))
        self.refuse(lambda d: d['events'][1].__setitem__('source', 'not-mapped'))
        self.refuse(lambda d: d['events'][1].__setitem__('flags', -1))
        self.refuse(lambda d: d.__setitem__('extra', True))
        self.evidence['events'].pop()
        self.assertIn('unfinished-loader-request', self.check().unknown)
        from app.smoke.tts_loader_evidence import MAX_RECORD, MAX_EVENTS
        with self.assertRaises(ValueError):
            self.ledger.correlate_loader_evidence(self.held,b' '*(MAX_RECORD+1),binding=self.binding)
        self.evidence['events'] = [{}]*(MAX_EVENTS+1)
        with self.assertRaises(ValueError): self.check()
        with self.assertRaises(ValueError):
            self.ledger.correlate_loader_evidence(self.held,b'{}',binding=self.binding)

    def test_parent_cannot_reuse_worker_observation(self):
        parent = replace(self.ledger, scope='parent')
        with self.assertRaises(ValueError): self.check(ledger=parent)
        binding = dict(self.binding, scope='parent', role='coordinator')
        data = deepcopy(self.evidence); data['binding'] = deepcopy(binding)
        self.assertIn('windows-loader-context', self.check(data, ledger=parent, binding=binding).unknown)

    def test_unknown_scope_is_refused_by_ledger_and_correlator(self):
        record = deepcopy(self.record); record['scope'] = 'foreign-scope'
        blobs = dict(self.blobs); blobs[self.ledger_path] = canonical(record)
        pins = [dict(path=str(p), role='dependency', kind='raw', size=len(v), sha256=hashlib.sha256(v).hexdigest())
                for p,v in blobs.items()]
        with self.subTest(boundary='ledger'), self.assertRaisesRegex(ValueError, 'scope'):
            validate_runtime_ledger(pins, self.ledger_path, lambda p,o,n: blobs[p][o:o+n], scope='foreign-scope')
        binding = dict(self.binding, scope='foreign-scope')
        data = deepcopy(self.evidence); data['binding'] = binding
        with self.subTest(boundary='correlator'), self.assertRaisesRegex(ValueError, 'scope'):
            self.check(data, ledger=replace(self.ledger, scope='foreign-scope'), binding=binding)
