"""メモリ内の合成値だけで固定 manifest の拒否境界を確認する。"""
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
import hashlib
import json
import unittest

import sqlite_observer_contract as contract


SYNTHETIC_COMMIT = 'a' * 40


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')


def synthetic_manifest():
    # None of these synthetic pins is evidence about an installed file.
    return dict(
        version=contract.VERSION,
        commit=SYNTHETIC_COMMIT,
        python=dict(path=contract.PYTHON_PATH, size=100, sha256='b' * 64, identity=[1, 'c' * 32]),
        sqlite=dict(path=contract.SQLITE_PATH, size=200, sha256='d' * 64, identity=[1, 'e' * 32]),
        sqlite_dependencies=[dict(kind='import', name='synthetic-runtime.dll')],
        evidence_root=contract.EVIDENCE_ROOT,
        fixture_root=contract.FIXTURE_ROOT,
        requests=[dict(target=r.target, flags=r.flags) for r in contract.REQUESTS],
        timeout_seconds=180,
        settle_timeout_seconds=10,
    )


class SQLiteContractTests(unittest.TestCase):
    def test_consumed_host01_namespaces_are_not_future_execution_candidates(self):
        self.assertEqual(contract.EVIDENCE_ROOT,'C:/onseiAi/Puella-Partner/outputs/wlb-host-02')
        self.assertEqual(contract.FIXTURE_ROOT,'C:/onseiAi/PP-WlbHost-02')
        for field,value in (('evidence_root','C:/onseiAi/Puella-Partner/outputs/wlb-host-01'),
                            ('fixture_root','C:/onseiAi/PP-WlbHost-01')):
            self.refuse(lambda m:m.__setitem__(field,value))

    def setUp(self):
        self.manifest = synthetic_manifest()

    def parse(self, value=None, *, raw=None, reviewed_sha256=None, expected_commit=SYNTHETIC_COMMIT):
        if raw is None:
            raw = canonical(self.manifest if value is None else value)
        return contract.parse_contract(
            raw, reviewed_sha256=hashlib.sha256(raw).hexdigest() if reviewed_sha256 is None else reviewed_sha256,
            expected_commit=expected_commit)

    def refuse(self, mutate):
        value = deepcopy(self.manifest)
        mutate(value)
        with self.assertRaises(ValueError):
            self.parse(value)

    def test_fully_specified_claim_is_immutable_and_has_no_approval(self):
        before = deepcopy(self.manifest)
        result = self.parse()
        self.assertEqual(result.commit, SYNTHETIC_COMMIT)
        self.assertEqual(result.python.identity, (1, 'c' * 32))
        self.assertEqual(result.sqlite_dependencies, (('import', 'synthetic-runtime.dll'),))
        self.assertEqual(result.requests, contract.REQUESTS)
        self.assertEqual((result.timeout_seconds, result.settle_timeout_seconds), (180, 10))
        self.assertFalse(hasattr(result, 'approved'))
        self.assertFalse(hasattr(result, 'execute_native'))
        self.assertEqual(self.manifest, before)
        with self.assertRaises(FrozenInstanceError):
            result.commit = 'f' * 40
        with self.assertRaises(FrozenInstanceError):
            result.sqlite.size = 300
        with self.assertRaises(FrozenInstanceError):
            result.requests[0].flags = 0
        with self.assertRaises(TypeError):
            result.sqlite.identity[0] = 2

    def test_all_manifest_fields_are_required_and_unknown_fields_are_refused(self):
        for field in self.manifest:
            with self.subTest(missing=field):
                self.refuse(lambda d: d.pop(field))
        for field in ('approved', 'execute_native', 'retry', 'search_directories', 'version_info'):
            with self.subTest(extra=field):
                self.refuse(lambda d: d.__setitem__(field, True))
        for value in ('puella-sqlite-observer-v2', None, 1, True):
            with self.subTest(version=value):
                self.refuse(lambda d: d.__setitem__('version', value))

    def test_independent_review_digest_and_commit_cannot_be_omitted_or_backfilled(self):
        raw = canonical(self.manifest)
        digest = hashlib.sha256(raw).hexdigest()
        with self.assertRaises(TypeError):
            contract.parse_contract(raw)
        for invalid in (None, '', 'UNKNOWN', '0' * 64, 'B' * 64, b'b' * 64, True):
            with self.subTest(digest=invalid), self.assertRaises(ValueError):
                contract.parse_contract(raw, reviewed_sha256=invalid, expected_commit=SYNTHETIC_COMMIT)
        with self.assertRaisesRegex(ValueError, 'SHA256 mismatch'):
            contract.parse_contract(raw, reviewed_sha256='f' * 64, expected_commit=SYNTHETIC_COMMIT)
        for invalid in (None, '', 'UNKNOWN', '0' * 40, 'A' * 40, 'a' * 39, True):
            with self.subTest(commit=invalid), self.assertRaises(ValueError):
                contract.parse_contract(raw, reviewed_sha256=digest, expected_commit=invalid)
        with self.assertRaisesRegex(ValueError, 'commit mismatch'):
            self.parse(expected_commit='f' * 40)
        for invalid in (None, 'UNKNOWN', '0' * 40, 'A' * 40, 'a' * 41, True):
            with self.subTest(manifest_commit=invalid):
                self.refuse(lambda d: d.__setitem__('commit', invalid))

    def test_canonical_json_rejects_duplicate_fields_whitespace_and_alternate_encodings(self):
        raw = canonical(self.manifest)
        alternatives = (
            raw + b'\n', b' ' + raw,
            json.dumps(self.manifest).encode('ascii'),
            b'{"version":"ignored",' + raw[1:],
            raw.replace(b'"size":100', b'"size":1e2'),
            raw.replace(b'"size":100', b'"size":NaN'),
            raw.replace(b'"size":100', b'"size":Infinity'),
            raw.replace(b'"size":100', b'"size":-Infinity'),
            b'\xef\xbb\xbf' + raw,
            raw.decode('ascii').encode('utf-16'),
            b'{"version":"\xff"}',
            b'{', b'null', b'[]', b'true',
        )
        for alternative in alternatives:
            with self.subTest(raw=alternative[:50]), self.assertRaises(ValueError):
                self.parse(raw=alternative)

    def test_manifest_input_is_bytes_and_has_a_hard_size_bound(self):
        for raw in (None, b'', '', bytearray(b'{}'), memoryview(b'{}')):
            with self.subTest(type=type(raw)), self.assertRaises(ValueError):
                contract.parse_contract(raw, reviewed_sha256='b' * 64, expected_commit=SYNTHETIC_COMMIT)
        with self.assertRaisesRegex(ValueError, 'byte bound'):
            self.parse(raw=b'x' * (contract.MAX_MANIFEST_BYTES + 1))
        with self.assertRaisesRegex(ValueError, 'JSON refused'):
            self.parse(raw=b'x' * contract.MAX_MANIFEST_BYTES)
        with self.assertRaises(ValueError):
            self.parse(raw=b'[' * 1100 + b']' * 1100)

    def test_pin_schema_requires_every_field_without_unknown_claims(self):
        for role in ('python', 'sqlite'):
            for field in ('path', 'size', 'sha256', 'identity'):
                with self.subTest(role=role, missing=field):
                    self.refuse(lambda d: d[role].pop(field))
            for field in ('approved', 'version', 'written_ns', 'links', 'dependencies'):
                with self.subTest(role=role, extra=field):
                    self.refuse(lambda d: d[role].__setitem__(field, None))
            for value in (None, [], 'UNKNOWN'):
                with self.subTest(role=role, pin=value):
                    self.refuse(lambda d: d.__setitem__(role, value))

    def test_pin_sizes_and_digests_refuse_unknown_bool_zero_and_out_of_range(self):
        for role in ('python', 'sqlite'):
            for size in (None, 'UNKNOWN', True, False, 0, -1, 1.0, contract.MAX_FILE_BYTES+1, 2**64):
                with self.subTest(role=role, size=size):
                    self.refuse(lambda d: d[role].__setitem__('size', size))
            for digest in (None, '', 'UNKNOWN', '0' * 64, 'B' * 64, 'b' * 63, 'b' * 65, True):
                with self.subTest(role=role, digest=digest):
                    self.refuse(lambda d: d[role].__setitem__('sha256', digest))

    def test_unknown_or_malformed_file_identity_is_never_accepted(self):
        identities = (None, 'UNKNOWN', [], [1], [1, 'e' * 32, 3],
                      [None, 'e' * 32], [True, 'e' * 32], [0, 'e' * 32], [-1, 'e' * 32],
                      [2**64, 'e' * 32], [1, None], [1, 'UNKNOWN'], [1, '0' * 32],
                      [1, 'E' * 32], [1, 'e' * 31], [1, 'e' * 33],
                      {'volume': 1, 'file_id': 'e' * 32})
        for identity in identities:
            for role in ('python', 'sqlite'):
                with self.subTest(role=role, identity=identity):
                    self.refuse(lambda d: d[role].__setitem__('identity', identity))
        self.refuse(lambda d: d['sqlite'].__setitem__('identity', d['python']['identity']))

    def test_only_exact_fixed_windows_paths_are_accepted_without_io(self):
        for role in ('python', 'sqlite'):
            expected = self.manifest[role]['path']
            alternatives = (None, 'UNKNOWN', expected.lower(), expected.replace('/', '\\'),
                            expected + '/', expected + ':stream', expected + '\x00',
                            expected.replace('/python/', '/python/../python/'),
                            expected.replace('3.10.20', '3.10'),
                            '//server/share/sqlite3.dll', '//?/C:/synthetic/sqlite3.dll', 'sqlite3.dll')
            for path in alternatives:
                with self.subTest(role=role, path=path):
                    self.refuse(lambda d: d[role].__setitem__('path', path))
        for field in ('evidence_root', 'fixture_root'):
            for path in (None, self.manifest[field] + '/', self.manifest[field] + '/..',
                         self.manifest[field].replace('wlb-host-01', 'rtl-host-02'),
                         self.manifest[field].replace('PP-WlbHost-01', 'PP-WlbHost-02')):
                if path == self.manifest[field]:
                    continue
                with self.subTest(field=field, path=path):
                    self.refuse(lambda d: d.__setitem__(field, path))
        self.refuse(lambda d: d['python'].__setitem__('path', contract.SQLITE_PATH))
        self.refuse(lambda d: d['sqlite'].__setitem__('path', contract.PYTHON_PATH))

    def test_request_count_order_targets_and_flags_have_no_fallback(self):
        for requests in (None, [], self.manifest['requests'][:3],
                         self.manifest['requests'] + [self.manifest['requests'][0]]):
            with self.subTest(requests=requests):
                self.refuse(lambda d: d.__setitem__('requests', requests))
        for index in range(4):
            for target in ('B/sqlite3.dll', 'A/sqlite3.dll', 'sqlite3.dll',
                           'C:/ambient/sqlite3.dll', 'A/../B/sqlite3.dll', None):
                if target == self.manifest['requests'][index]['target']:
                    continue
                with self.subTest(index=index, target=target):
                    self.refuse(lambda d: d['requests'][index].__setitem__('target', target))
            for flags in (None, True, 0, 8, 0x100, 0x1000, -1, 2**32, '0x900', 2304.0):
                with self.subTest(index=index, flags=flags):
                    self.refuse(lambda d: d['requests'][index].__setitem__('flags', flags))
            self.refuse(lambda d: d['requests'][index].__setitem__('search', ['B']))
            self.refuse(lambda d: d['requests'][index].pop('flags'))
        self.refuse(lambda d: d['requests'].reverse())
        self.assertEqual([r.release_before for r in contract.REQUESTS], [False, False, True, True])
        self.assertEqual([r.expected_negative for r in contract.REQUESTS], [False, False, False, True])
        self.assertEqual([r.flags for r in contract.REQUESTS], [0x900, 0x800, 0x900, 0x900])

    def test_timeouts_cannot_be_relaxed_tuned_or_boolean(self):
        for field in ('timeout_seconds', 'settle_timeout_seconds'):
            for value in (None, 'UNKNOWN', True, False, 0, -1, 1.0,
                          self.manifest[field] - 1, self.manifest[field] + 1):
                with self.subTest(field=field, value=value):
                    self.refuse(lambda d: d.__setitem__(field, value))

    def test_sqlite_dependency_edges_are_explicit_bounded_and_canonical(self):
        invalid = (None, [], 'UNKNOWN', [None], [{}],
                   [dict(kind='dynamic', name='synthetic-runtime.dll')],
                   [dict(kind='import', name='Synthetic-Runtime.DLL')],
                   [dict(kind='import', name='C:/synthetic/runtime.dll')],
                   [dict(kind='import', name='../runtime.dll')],
                   [dict(kind='import', name='UNKNOWN')],
                   [dict(kind='import', name='x' * 129 + '.dll')],
                   [dict(kind='import', name='runtime.dll', approved=True)],
                   self.manifest['sqlite_dependencies'] * 2,
                   [dict(kind='import', name='z.dll'), dict(kind='import', name='a.dll')],
                   [dict(kind='import', name='d%03d.dll' % i)
                    for i in range(contract.MAX_SQLITE_DEPENDENCIES + 1)])
        for dependencies in invalid:
            with self.subTest(dependencies=dependencies):
                self.refuse(lambda d: d.__setitem__('sqlite_dependencies', dependencies))
        self.manifest['sqlite_dependencies'] = [dict(kind=k, name='synthetic-runtime.dll')
                                                for k in ('delay', 'forwarder', 'import')]
        self.assertEqual(len(self.parse().sqlite_dependencies), 3)

    def test_runtime_pin_comparison_uses_independent_values_and_never_fills_reviewed_pin(self):
        reviewed = self.parse().sqlite
        measured = replace(reviewed)
        self.assertIsNone(contract.require_pin_matches(reviewed, measured))
        for changed in (replace(measured, size=201), replace(measured, sha256='f' * 64),
                        replace(measured, identity=(2, 'e' * 32)),
                        replace(measured, identity=(1, 'f' * 32)), self.parse().python):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                contract.require_pin_matches(reviewed, changed)
        for malformed in (None, {}, replace(reviewed, size=True), replace(reviewed, sha256=None),
                          replace(reviewed, identity=[1, 'e' * 32]),
                          replace(reviewed, identity=(1, None)),
                          replace(reviewed, path='C:/unreviewed/sqlite3.dll')):
            for first, second in ((malformed, measured), (reviewed, malformed)):
                with self.subTest(first=first, second=second), self.assertRaises(ValueError):
                    contract.require_pin_matches(first, second)
        self.assertEqual(reviewed, self.parse().sqlite)
