"""Entirely synthetic in-memory schema 6 fixtures. No DLL/file/runtime load."""
from dataclasses import FrozenInstanceError
import hashlib
import json
from pathlib import Path
import struct
import unittest

from app.smoke.tts_dependency_audit import inspect_python
from app.smoke.tts_runtime_dependencies import (
    RUNTIME_ROLES, SEARCH_KINDS, RuntimeLedger, validate_runtime_ledger, worker_runtime_inspector,
)
from app.smoke.tts_runtime_trust import (
    CONDITIONS, CONTRACT, LOAD_FLAGS, SAFETY_SOURCES, TrustedRuntimeEvidence,
    parent_plan_binding, validate_runtime_contract, validate_trusted_runtime,
)


def encoded(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()


def _pe():
    image = bytearray(0x1200)
    image[:2] = b'MZ'
    struct.pack_into('<I', image, 60, 0x80)
    image[0x80:0x84] = b'PE\0\0'
    struct.pack_into('<HHIIIHH', image, 0x84, 0x8664, 1, 0, 0, 0, 240, 0x2022)
    struct.pack_into('<H', image, 0x98, 0x20b)
    struct.pack_into('<I', image, 0x98 + 60, 0x200)
    struct.pack_into('<I', image, 0x98 + 108, 16)
    struct.pack_into('<IIII', image, 0x98 + 240 + 8, 0x1000, 0x1000, 0x1000, 0x200)
    return bytes(image)


class SyntheticTrustedRuntime:
    """Reusable synthetic facts, with bytes/identity distinct from real runtime.

    mutate record then refresh() to re-pin only its outer raw pin. Tests can
    independently change held or plan/items to exercise mismatches.
    """
    def __init__(self, *, parent_entry=False, base=None):
        self.base = Path('C:/schema6-offline-fixture') if base is None else Path(base)
        self.repo, self.root = self.base/'repo', self.base/'trial'
        self.record_path = self.base/'runtime-trust.json'
        self.ledger_paths = dict(parent=self.base/'parent-runtime.json', worker=self.base/'trial.worker-runtime.json')
        self.source = self.repo/'app/smoke/tts_real_entry.py'
        self.python = self.base/'runtime/python.exe'
        self.dll = self.base/'runtime/synthetic.dll'
        self.os_path = self.base/'system/System32/kernel32.dll'
        common = {self.repo/path: b'# synthetic safety source; never executed\n' for path in SAFETY_SOURCES}
        common.update({self.python: _pe(), self.dll: _pe(),
                       self.base/'runtime/entry.py': b'import synthetic_package\n'})
        self.blobs = dict(common)
        self.normalized = b'_APPROVED_REAL_PIN = None\n'
        self.blobs[self.source] = self.normalized.replace(b'None', repr(b'fixture').encode())
        self.blobs[self.record_path] = b'{}'
        self.items = {}
        self.ledgers = {}
        self.held = {}
        self._identities = {}
        for scope in ('parent', 'worker'):
            selected = {**common, self.record_path: b'{}'}
            if parent_entry and scope=='parent':
                selected.update({self.repo/'app/smoke/tts_first_trial_coordinator.py':b'# synthetic coordinator\n',
                    self.repo/'scripts/run_real_tts_first_trial.py':b'# synthetic entry\n',
                    self.base/'qt/PySide6/QtCore.pyd':_pe(),self.base/'qt/PySide6/Qt6Core.dll':_pe()})
            if scope == 'worker':
                selected[self.source] = self.normalized
            ledger_path = self.ledger_paths[scope]
            files, sites, dynamic = [], [], []
            for path, body in selected.items():
                kind = 'python' if path.suffix == '.py' else 'native' if path.suffix in {'.dll', '.exe', '.pyd'} else 'data'
                files.append(dict(path=str(path), kind=kind, reason='synthetic offline inventory'))
                if kind == 'python':
                    for index, site in enumerate(inspect_python(body).sites):
                        sites.append(dict(path=str(path), site=index, line=site.line, kind=site.kind,
                            target=site.target, deferred=site.deferred, phase='synthetic-only',
                            state='unknown', requires=[], reason='synthetic unresolved site'))
                if kind == 'native':
                    dynamic.append(dict(path=str(path), state='unknown', reason='synthetic no runtime observation'))
            searches = [dict(kind=kind, path=str(self.base/'runtime'), reason='synthetic explicit search')
                        for kind in sorted(SEARCH_KINDS)]
            if parent_entry and scope=='parent':
                searches.append(dict(kind='dll',path=str(self.base/'qt/PySide6'),reason='synthetic Qt search'))
            self.ledgers[scope] = dict(version='puella-runtime-ledger-v1', scope=scope, files=files,
                sites=sites, dynamic=dynamic, searches=searches,
                os=[dict(name='kernel32.dll', reason='synthetic OS dependency')])
            self.blobs[ledger_path] = encoded(self.ledgers[scope])
            selected[ledger_path] = self.blobs[ledger_path]
            self.blobs.update({path:body for path,body in selected.items() if path!=self.source})
            self.items[scope] = [self._pin(path, body) for path, body in selected.items()]
        env = dict(SystemRoot=str(self.base/'system'), WINDIR=str(self.base/'system'),
                   PATH=str(self.python.parent) + ';' + str(self.os_path.parent),
                   HOME=str(self.root/'home'), USERPROFILE=str(self.root/'home'),
                   TEMP=str(self.root/'tmp'), TMP=str(self.root/'tmp'), HF_HUB_OFFLINE='1',
                   TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1', TORCH_DEVICE_BACKEND_AUTOLOAD='0')
        self.plan = dict(version=6, startup_contract='prepared-lease-v1',
            runtime_contract=dict(id=CONTRACT, record=str(self.record_path)), repo=str(self.repo),
            root=str(self.root), interpreter=str(self.python),
            argv=['-I', '-S', '-B', str(self.base/'runtime/entry.py')], cwd=str(self.root),
            environment=env, files=self.items['worker'], started_utc='', expires_utc='',
            activation_diff='', reseal_diff='')
        profiles = {}
        for scope, items in self.items.items():
            ledger = validate_runtime_ledger(items, self.ledger_paths[scope], self.read_at,
                                             scope=scope, pin_bytes=b'fixture')
            inventory = []
            for item in items:
                path = Path(item['path'])
                if path == self.record_path:
                    continue
                inventory.append(dict(item, identity=None if item['kind'] == 'seal' else list(self.identity(path, item['size']))))
            profiles[scope] = dict(ledger=str(self.ledger_paths[scope]), inventory=inventory,
                searches={kind: [row['path'] for row in self.ledgers[scope]['searches'] if row['kind']==kind]
                          for kind in SEARCH_KINDS},
                native=[dict(path=str(path), name=path.name.lower()) for path in sorted(ledger.native)],
                os=[dict(name='kernel32.dll', path=str(self.os_path), classification='os', reason='synthetic explicit OS trust')],
                unknown=[dict(detail.record(), reason='synthetic subject accepted for offline fixture only')
                         for detail in ledger.unknown_details],
                execution=dict(argv=[str(self.python), *self.plan['argv']], cwd=str(self.root), environment=dict(env)),
                load_flags=LOAD_FLAGS)
        self.record = dict(version=CONTRACT, conditions=dict(CONDITIONS), profiles=profiles)
        self.refresh()

    def identity(self, path, size):
        if path not in self._identities:
            self._identities[path] = len(self._identities) + 1
        return (42, f'{self._identities[path]:032x}', size, 123456, 1)

    def _pin(self, path, body):
        return dict(path=str(path), role='source' if path == self.source else
                    'interpreter' if path == self.python else 'dll' if path == self.dll else 'dependency',
                    kind='seal' if path == self.source else 'raw', size=len(body), sha256=hashlib.sha256(body).hexdigest())

    def refresh(self):
        self.blobs[self.record_path] = encoded(self.record)
        record_pin = self._pin(self.record_path, self.blobs[self.record_path])
        for scope, items in self.items.items():
            self.items[scope] = [record_pin if Path(item['path']) == self.record_path else item for item in items]
        self.plan['files'] = self.items['worker']
        self.rebind_plan()
        self.held = {path: self.identity(path, len(body)) for path, body in self.blobs.items()}

    def rebind_plan(self):
        self.plan_bytes = encoded(self.plan)
        self.blobs[self.source] = self.normalized.replace(b'None', repr(self.plan_bytes).encode())
        if self.held:
            self.held[self.source] = self.identity(self.source, len(self.blobs[self.source]))

    def read_at(self, path, offset, size):
        return self.blobs[path][offset:offset+size]

    def validate(self, scope='worker'):
        return validate_trusted_runtime(self.items[scope], self.record_path, self.read_at,
                                       scope=scope, pin_bytes=self.plan_bytes, held=self.held)


class TrustedRuntimeTests(unittest.TestCase):
    def test_explicit_admission_keeps_every_unknown_and_immutable_binding(self):
        fixture = SyntheticTrustedRuntime()
        result = fixture.validate()
        self.assertIs(type(result), TrustedRuntimeEvidence)
        self.assertIs(type(result.ledger), RuntimeLedger)
        with self.assertRaisesRegex(ValueError, 'UNKNOWN'):
            result.ledger.require_closed()
        self.assertIn('windows-loader-context', result.ledger.unknown)
        self.assertEqual({d.category for d in result.ledger.unknown_details},
                         {'source-site', 'native-dynamic', 'OS-loader', 'windows-loader-context'})
        self.assertIs(result.validate_binding(fixture.plan_bytes, result.ledger), result)
        self.assertEqual(result.resolve_dll('SYNTHETIC.DLL'), fixture.dll)
        self.assertEqual(result.resolve_dll('KERNEL32.DLL'), fixture.os_path)
        self.assertTrue(result.allows_native(fixture.os_path))
        self.assertFalse(result.allows_native(fixture.base/'system32/other.dll'))
        with self.assertRaises(FrozenInstanceError):
            result.profile = 'parent'
        with self.assertRaises(ValueError):
            result.validate_binding(fixture.plan_bytes+b' ', result.ledger)

    def test_unknown_missing_extra_duplicate_wrong_profile_and_subject_refused(self):
        for mutation in ('missing', 'extra', 'duplicate', 'profile', 'source_hash', 'site', 'native_path', 'os_name'):
            with self.subTest(mutation=mutation):
                fixture = SyntheticTrustedRuntime()
                rows = fixture.record['profiles']['worker']['unknown']
                if mutation == 'missing': rows.pop()
                elif mutation == 'extra': rows.append(dict(rows[0], category='unobserved-category'))
                elif mutation == 'duplicate': rows.append(dict(rows[0]))
                elif mutation == 'profile': rows[0]['profile'] = 'parent'
                else:
                    row = next(r for r in rows if r.get(mutation if mutation != 'source_hash' else 'source_sha256') is not None)
                    key = 'source_sha256' if mutation == 'source_hash' else mutation
                    row[key] = 999 if key == 'site' else 'f'*64 if key == 'source_sha256' else str(fixture.base/'wrong.dll')
                fixture.refresh()
                with self.assertRaisesRegex(ValueError, 'UNKNOWN'):
                    fixture.validate()

    def test_inventory_identity_pin_and_search_mismatches_refused(self):
        for mutation in ('missing', 'duplicate', 'hash', 'identity', 'identity_missing', 'search', 'native', 'os', 'flags'):
            with self.subTest(mutation=mutation):
                fixture = SyntheticTrustedRuntime()
                profile = fixture.record['profiles']['worker']
                if mutation == 'missing': profile['inventory'].pop()
                elif mutation == 'duplicate': profile['inventory'].append(dict(profile['inventory'][0]))
                elif mutation == 'hash': profile['inventory'][0]['sha256'] = 'f'*64
                elif mutation == 'identity': profile['inventory'][0]['identity'][3] += 1
                elif mutation == 'identity_missing': profile['inventory'][0]['identity'] = None
                elif mutation == 'search': profile['searches']['metadata'] = []
                elif mutation == 'native': profile['native'].pop()
                elif mutation == 'os': profile['os'] = []
                elif mutation == 'flags': profile['load_flags'] = 0
                fixture.refresh()
                with self.assertRaises(ValueError):
                    fixture.validate()

    def test_raw_record_outer_pin_and_same_scope_snapshots_required(self):
        fixture = SyntheticTrustedRuntime()
        fixture.blobs[fixture.record_path] += b' '
        fixture.items['worker'][next(i for i,p in enumerate(fixture.items['worker']) if Path(p['path']) == fixture.record_path)]['size'] += 1
        fixture.rebind_plan()
        with self.assertRaisesRegex(ValueError, 'record pin'):
            fixture.validate()
        fixture = SyntheticTrustedRuntime()
        fixture.held.pop(fixture.dll)
        with self.assertRaisesRegex(ValueError, 'snapshots'):
            fixture.validate()

    def test_active_seal_uses_normalized_pin_not_pre_activation_metadata(self):
        fixture = SyntheticTrustedRuntime()
        fixture.held[fixture.source] = (77, 'a'*32, len(fixture.blobs[fixture.source]), 999999, 1)
        fixture.validate()
        row = next(r for r in fixture.record['profiles']['worker']['inventory'] if Path(r['path']) == fixture.source)
        row['identity'] = list(fixture.held[fixture.source])
        fixture.refresh()
        with self.assertRaisesRegex(ValueError, 'seal identity'):
            fixture.validate()

    def test_worker_dispatch_is_independent_and_ordinary_profiles_stay_closed(self):
        fixture = SyntheticTrustedRuntime()
        accepted = []
        inspect = worker_runtime_inspector(fixture.plan, held=lambda: fixture.held, accept=accepted.append)
        inspect(fixture.read_at)
        inspect(fixture.read_at)
        self.assertEqual(len(accepted), 2)
        self.assertIsNot(accepted[0], accepted[1])
        self.assertIsNot(accepted[0].ledger, accepted[1].ledger)
        for version in (3, 4, 5):
            with self.subTest(version=version):
                plan = dict(fixture.plan, version=version)
                wire = encoded(plan)
                fixture.blobs[fixture.source] = fixture.normalized.replace(b'None', repr(wire).encode())
                with self.assertRaisesRegex(ValueError, 'UNKNOWN'):
                    worker_runtime_inspector(plan)(fixture.read_at)

    def test_parent_and_worker_validation_cannot_reuse_profile_or_execution(self):
        fixture = SyntheticTrustedRuntime()
        parent, worker = fixture.validate('parent'), fixture.validate('worker')
        self.assertEqual((parent.profile, worker.profile), ('parent', 'worker'))
        with self.assertRaises(ValueError):
            parent.validate_binding(fixture.plan_bytes, worker.ledger)
        fixture.record['profiles']['worker']['execution']['environment']['QT_QPA_PLATFORM'] = 'offscreen'
        fixture.refresh()
        with self.assertRaisesRegex(ValueError, 'environment'):
            fixture.validate()
        fixture = SyntheticTrustedRuntime()
        fixture.record['profiles']['worker']['execution']['environment']['UNREVIEWED_PLUGIN'] = '1'
        fixture.refresh()
        with self.assertRaisesRegex(ValueError, 'environment'):
            fixture.validate()

    def test_os_rows_cannot_reclassify_application_dlls_or_ambient_paths(self):
        names = dict(vcruntime='vcruntime140.dll', msvcp='msvcp140.dll', ffi='libffi-8.dll',
            sqlite='sqlite3.dll', python='python310.dll', torch='torch.dll', cudart='cudart64_12.dll',
            driver_as_os='nvcuda.dll', avcodec='avcodec-61.dll', avformat='avformat-61.dll',
            avutil='avutil-59.dll', avdevice='avdevice-61.dll', avfilter='avfilter-10.dll',
            swresample='swresample-5.dll', swscale='swscale-8.dll', postproc='postproc-58.dll',
            libavcodec='libavcodec.dll')
        for mutation in ('outside_os', 'outside_driver', *names):
            with self.subTest(mutation=mutation):
                fixture = SyntheticTrustedRuntime()
                # Both profiles are parsed independently before selecting one.
                profile = fixture.record['profiles']['worker']
                row = profile['os'][0]
                if mutation == 'outside_os': row['path'] = str(fixture.base/'other/kernel32.dll')
                elif mutation == 'outside_driver':
                    row.update(classification='driver', path=str(fixture.base/'other/kernel32.dll'))
                else:
                    name = names[mutation]
                    row.update(name=name, path=str(fixture.base/'system/System32'/name))
                if mutation in {'outside_os', 'outside_driver'}:
                    profile['execution']['environment']['PATH'] = (
                        str(fixture.python.parent) + ';' + str(Path(row['path']).parent))
                fixture.refresh()
                with self.assertRaisesRegex(ValueError, 'OS'):
                    fixture.validate()

    def test_unknown_driver_name_inside_windows_root_is_not_an_allowed_driver(self):
        fixture = SyntheticTrustedRuntime()
        profile = fixture.record['profiles']['worker']
        profile['os'][0].update(name='synthetic-application.dll', classification='driver',
            path=str(fixture.base/'system/System32/synthetic-application.dll'))
        fixture.refresh()
        with self.assertRaisesRegex(ValueError, 'OS classification/path mismatch'):
            fixture.validate()

    def test_parent_binding_only_ignores_exact_coordinator_generated_changes(self):
        fixture = SyntheticTrustedRuntime()
        parent = fixture.validate('parent')
        before = parent_plan_binding(fixture.plan)
        fixture.plan.update(started_utc='2026-10-29T00:00:00Z', expires_utc='2026-10-29T01:00:00Z')
        fixture.plan['files'] = [*fixture.plan['files'], dict(path=str(fixture.root/'licenses/parent-inputs.json'),
            role='notice', kind='raw', size=7, sha256='a'*64)]
        fixture.rebind_plan()
        self.assertEqual(before, parent_plan_binding(fixture.plan))
        parent.validate_parent_launch(fixture.plan_bytes)
        fixture.plan['files'][0] = dict(fixture.plan['files'][0], sha256='f'*64)
        fixture.rebind_plan()
        with self.assertRaisesRegex(ValueError, 'context mismatch'):
            parent.validate_parent_launch(fixture.plan_bytes)

    def test_contract_requires_exact_id_record_pin_and_safety_sources(self):
        for mutation in ('id', 'relative', 'kind', 'role', 'source'):
            with self.subTest(mutation=mutation):
                fixture = SyntheticTrustedRuntime()
                if mutation == 'id': fixture.plan['runtime_contract']['id'] = 'allow-unknown'
                elif mutation == 'relative': fixture.plan['runtime_contract']['record'] = 'runtime-trust.json'
                elif mutation == 'source': fixture.plan['files'] = fixture.plan['files'][1:]
                else:
                    row = next(r for r in fixture.plan['files'] if Path(r['path']) == fixture.record_path)
                    row[mutation] = 'seal' if mutation == 'kind' else 'notice'
                with self.assertRaises(ValueError):
                    validate_runtime_contract(fixture.plan)
