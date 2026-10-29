"""Synthetic identities/kernels only. Never query the actual user or runtime."""
import copy
import io
import json
from pathlib import Path
import types
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from scripts import restricted_runtime_preflight as e

SID = 'S-1-5-21-100-200-300-1001'  # explicitly synthetic
OWNER = e.digest(SID.encode())
E = e.digest(b'synthetic-entry')


def manifest():
    pins = {name: E for name in (*e.ALLOWED, *e.CHANGED, 'scripts/restricted_runtime_preflight.py',
            'scripts/trusted_runtime_preflight.py', 'scripts/native_test_guard.py', 'scripts/observe_worker_verification.py')}
    pins.update({'outputs/restricted-runtime-preflight-plan02/scope.json': e.SCOPE_SHA,
                 'outputs/restricted-runtime-preflight-plan02/runtime-plan.json': e.PLAN_SHA,
                 'outputs/final-runtime-preflight-plan01/run-approved.ps1': e.OLD_SHA})
    return dict(version='restricted-public-preflight02-v1', commit='1'*40, entry_sha256=E,
                pins=sorted([k, v] for k, v in pins.items()))


class FakeToken:
    def __init__(self, *, thread=None, sid=SID, admin=False, elevated=0, container=0, token_type=1):
        self.thread, self.values = thread, (sid, admin, elevated, container, token_type)
        self.events, self.error, self.close_ok = [], None, True

    def open_thread(self):
        self.events.append('thread')
        if self.error == 'thread':
            raise OSError('synthetic thread query failure')
        return self.thread

    def open_process(self):
        self.events.append('process')
        if self.error == 'process':
            raise OSError('synthetic token query failure')
        return 21

    def facts(self, token):
        self.events.append(('facts', token))
        if self.error == 'facts':
            raise ValueError('synthetic SID buffer failure')
        return self.values

    def close(self, token):
        self.events.append(('close', token))
        return self.close_ok


class RestrictedPreflightTests(unittest.TestCase):
    def test_binding_change_or_deletion_during_child_is_detected_by_post(self):
        raw = e.canonical(manifest()); mh = e.digest(raw)
        auth = e.canonical(dict(version='public-preflight02-owner-v1', owner_sid_sha256=OWNER,
                               manifest_sha256=mh, entry_sha256=E))
        for target in ('launch.json', 'owner-authorization.json', 'entry'):
            values = {e.BUNDLE/'launch.json': raw, e.BUNDLE/'owner-authorization.json': auth}
            changed = [False]
            def read(path, *args):
                if changed[0] and path.name == target:
                    raise FileNotFoundError('synthetic deleted binding')
                return values[path]
            def collect():
                changed[0] = True
            with patch.object(e, 'read_small', side_effect=read), \
                    patch.object(e, 'file_hash', side_effect=lambda p: '0'*64 if changed[0] and target == 'entry' else E):
                report = e.orchestrate([('identity', lambda: None), ('bindings', lambda: e.bindings(E, mh, e.digest(auth)))],
                                       lambda: None, collect, lambda r: None)
            self.assertEqual(report['status'], 'STOP_NO_RETRY')
            self.assertEqual(report['post'][-1]['stage'], 'post_bindings')
            self.assertFalse(report['post'][-1]['passed'])

    def test_manifest_and_independently_bound_owner(self):
        raw = e.canonical(manifest()); mhash = e.digest(raw)
        self.assertEqual(e.validate_manifest(raw, mhash, E), manifest())
        a = dict(version='public-preflight02-owner-v1', owner_sid_sha256=OWNER,
                 manifest_sha256=mhash, entry_sha256=E)
        auth = e.canonical(a)
        self.assertEqual(e.validate_authorization(auth, e.digest(auth), mhash, E), OWNER)
        for field in ('owner_sid_sha256', 'manifest_sha256', 'entry_sha256'):
            for bad in (None, 'UNSET', '2'*64):
                altered = dict(a, **{field: bad}); b = e.canonical(altered)
                # A different, well-formed owner is a valid *different binding*;
                # its authorization digest must be independently approved.
                if field == 'owner_sid_sha256' and bad == '2'*64:
                    with self.assertRaises(e.Refused):
                        e.validate_authorization(b, e.digest(auth), mhash, E)
                else:
                    with self.assertRaises(e.Refused):
                        e.validate_authorization(b, e.digest(b), mhash, E)

    def test_entry_manifest_hash_and_path_substitution_rejected(self):
        raw = e.canonical(manifest())
        for mhash, entry in [('0'*64, E), (e.digest(raw), '0'*64)]:
            with self.assertRaises(e.Refused):
                e.validate_manifest(raw, mhash, entry)
        for path in ('../escape.py', 'scripts/../escape.py', 'C:/escape.py', 'outputs/other.json'):
            m = manifest(); m['pins'].append([path, E]); altered = e.canonical(m)
            with self.assertRaises(e.Refused):
                e.validate_manifest(altered, e.digest(altered), E)

    def test_missing_owner_refuses_before_native_runtime_or_child(self):
        raw = e.canonical(manifest()); mhash = e.digest(raw)
        def read(path, *args):
            if path == e.BUNDLE/'launch.json':
                return raw
            raise FileNotFoundError('synthetic absent authorization')
        with patch.object(e.sys, 'argv', ['entry', '--entry-sha256', E, '--manifest-sha256', mhash,
                                         '--authorization-sha256', '1'*64]), \
                patch.object(e.sys, 'executable', str(e.PYTHON)), \
                patch.object(e, 'file_hash', return_value=E), patch.object(e, 'read_small', side_effect=read), \
                patch.object(e, 'WinTokenApi') as native, patch.object(e, 'check_runtime') as runtime, \
                patch.object(e, 'collect02') as child, redirect_stdout(io.StringIO()):
            self.assertEqual(e.main(), 1)
        native.assert_not_called(); runtime.assert_not_called(); child.assert_not_called()

    def test_interpreter_and_entry_changes_refuse_before_token(self):
        with patch.object(e, 'file_hash', return_value='0'*64):
            with self.assertRaises(e.Refused):
                e.check_runtime()
        with patch.object(e.sys, 'argv', ['entry', '--entry-sha256', E, '--manifest-sha256', E,
                                         '--authorization-sha256', E]), \
                patch.object(e.sys, 'executable', str(e.PYTHON)), patch.object(e, 'file_hash', return_value='0'*64), \
                patch.object(e, 'WinTokenApi') as native, redirect_stdout(io.StringIO()):
            self.assertEqual(e.main(), 1)
        native.assert_not_called()

    def test_identity_match_and_all_rejections_close_owned_token(self):
        good = FakeToken(); e.check_identity(good, OWNER)
        self.assertEqual(good.events[-1], ('close', 21))
        cases = [dict(sid='S-1-5-21-100-200-300-1002'), dict(sid='S-1-5-18'), dict(admin=True),
                 dict(elevated=1), dict(container=1), dict(token_type=2), dict(thread=22)]
        for changes in cases:
            api = FakeToken(**changes)
            with self.subTest(changes=changes), self.assertRaises(e.Refused):
                e.check_identity(api, OWNER)
            self.assertEqual(api.events[-1], ('close', 22 if 'thread' in changes else 21))
        empty = FakeToken()
        with self.assertRaises(e.Refused):
            e.check_identity(empty, None)
        self.assertEqual(empty.events, [])

    def test_token_acquisition_query_and_close_failures(self):
        for where in ('thread', 'process', 'facts'):
            api = FakeToken(); api.error = where
            with self.subTest(where=where), self.assertRaises((OSError, ValueError)):
                e.check_identity(api, OWNER)
            self.assertEqual(('close', 21) in api.events, where == 'facts')
        api = FakeToken(); api.error = 'facts'; api.close_ok = False
        with self.assertRaises(e.Refused) as captured:
            e.check_identity(api, OWNER)
        self.assertTrue(captured.exception.release_unknown)
        self.assertIsInstance(captured.exception.primary, ValueError)
        self.assertEqual(api.events.count(('close', 21)), 1)
        self.assertTrue(e.failure('identity', captured.exception)['token_release_unknown'])

    def exercise(self, fail_pre=None, fail_post=(), collect_error=False, existing=False, publish_error=False):
        events, calls, records = [], {}, []
        def check(name):
            calls[name] = calls.get(name, 0)+1
            events.append(name)
            if calls[name] == 1 and name == fail_pre or calls[name] == 2 and name in fail_post:
                raise ValueError('synthetic refusal')
        def claim():
            events.append('claim')
            if existing:
                raise FileExistsError('synthetic existing slot')
        def collect():
            events.append('child')
            if collect_error:
                raise RuntimeError('synthetic TIMEOUT/UNKNOWN or startup failure')
        def publish(report):
            records.append(copy.deepcopy(report))
            if publish_error:
                raise OSError('synthetic output failure')
        names = ('identity', 'repo', 'runtime', 'pins', 'paths')
        result = e.orchestrate([(n, lambda n=n: check(n)) for n in names], claim, collect, publish)
        return result, events, calls, records

    def test_normal_conditions_claim_once_one_child_all_postchecks(self):
        report, events, calls, records = self.exercise()
        self.assertEqual(report['status'], 'UNREVIEWED_CANDIDATE_ONLY')
        self.assertEqual(events.count('claim'), 1); self.assertEqual(events.count('child'), 1)
        self.assertEqual(set(calls.values()), {2}); self.assertEqual(len(records), 1)

    def test_pre_refusal_never_launches_child(self):
        for stage in ('identity', 'repo', 'runtime', 'pins', 'paths'):
            report, events, calls, records = self.exercise(fail_pre=stage)
            self.assertEqual(report['status'], 'STOP_NO_RETRY')
            self.assertNotIn('child', events); self.assertNotIn('claim', events)
            if stage != 'identity':
                self.assertEqual(len(report['post']), 5)
            else:
                self.assertEqual(events, ['identity'])

    def test_duplicate_slot_and_partial_bootstrap_no_reuse(self):
        report, events, calls, records = self.exercise(existing=True)
        self.assertEqual(report['primary']['stage'], 'claim'); self.assertFalse(records)
        self.assertNotIn('child', events); self.assertEqual(len(report['post']), 5)
        report, events, calls, records = self.exercise(collect_error=True)
        self.assertTrue(report['claimed']); self.assertEqual(events.count('child'), 1)
        self.assertEqual(len(report['post']), 5); self.assertEqual(report['status'], 'STOP_NO_RETRY')

    def test_post_failures_do_not_hide_primary_or_skip_other_checks(self):
        report, events, calls, records = self.exercise(collect_error=True, fail_post=('identity', 'repo', 'runtime', 'pins'))
        self.assertEqual(report['primary']['stage'], 'collect')
        self.assertEqual(len(report['post']), 5)
        self.assertEqual(sum(not p['passed'] for p in report['post']), 4)
        report, *_ = self.exercise(fail_post=('pins',))
        self.assertEqual(report['status'], 'STOP_NO_RETRY')
        report, *_ = self.exercise(publish_error=True)
        self.assertEqual(report['status'], 'STOP_NO_RETRY'); self.assertIn('publication_failed', report)

    def test_runtime_and_pin_difference_are_fail_closed(self):
        with patch.object(e, 'file_hash', return_value=E), patch.object(e, 'read_small', return_value=b'\n_APPROVED_REAL_PIN = None\n'):
            with self.assertRaises(e.Refused):
                e.check_pins(manifest())  # scope/plan digests differ
        with patch.object(e, 'file_hash', side_effect=lambda p: dict(e.RUNTIME)[str(p)]):
            e.check_runtime()

    def test_repository_branch_head_remote_and_protection_sets(self):
        table = {
            ('rev-parse', '--show-toplevel'): [str(e.REPO).replace('\\', '/')],
            ('branch', '--show-current'): [e.BRANCH], ('rev-parse', 'HEAD'): ['1'*40],
            ('diff', '--cached', '--name-only', '--no-ext-diff'): [],
            ('diff', '--name-only', '--no-ext-diff'): list(e.CHANGED),
            ('ls-files', '--others', '--exclude-standard', '--full-name'): list(e.ALLOWED),
            ('rev-parse', '--verify', 'refs/remotes/origin/main'): [e.ORIGIN_MAIN],
            ('for-each-ref', '--format=%(upstream)', 'refs/heads/'+e.BRANCH): [''], ('remote',): ['origin'],
            ('config', '--name-only', '--get-regexp', r'^remote\..*\.(url|pushurl)$'): ['remote.origin.url'],
            ('config', '--get-all', 'remote.origin.url'): [e.ORIGIN],
            ('remote', 'get-url', '--all', 'origin'): [e.ORIGIN],
            ('remote', 'get-url', '--push', '--all', 'origin'): [e.ORIGIN]}
        def read(args, missing=False):
            if tuple(args) not in table:
                self.assertTrue(missing)
            return table.get(tuple(args), [])
        e.check_repo('1'*40, read)
        for key in table:
            original = table[key]
            table[key] = ['wrong']
            with self.subTest(command=key), self.assertRaises(e.Refused):
                e.check_repo('1'*40, read)
            table[key] = original

    def test_native_sid_buffer_limits_without_native_queries(self):
        import ctypes as c
        api = e.WinTokenApi.__new__(e.WinTokenApi); api.c = c
        raw = bytes((1, 2, 0, 0, 0, 0, 0, 5))+ (21).to_bytes(4, 'little')+(1001).to_bytes(4, 'little')
        buffer = c.create_string_buffer(raw)
        self.assertEqual(api.sid(buffer, len(raw), c.addressof(buffer)), 'S-1-5-21-1001')
        for pointer, size in ((0, len(raw)), (c.addressof(buffer)-1, len(raw)), (c.addressof(buffer), 8)):
            with self.assertRaises(e.Refused):
                api.sid(buffer, size, pointer)

    def test_native_adapter_uses_owned_query_handles_and_bounds(self):
        # Adapted from Astra's independent fake-kernel probe. No WinDLL call.
        import ctypes as c
        from ctypes import wintypes as w
        class Fn:
            def __init__(self, fn): self.fn = fn
            def __call__(self, *args): return self.fn(*args)
        k, a = types.SimpleNamespace(), types.SimpleNamespace()
        events, last = [], [0]
        options = dict(thread=False, process=True, query=True, close=True, admin=0,
                       elevated=0, container=0, token_type=1, malformed=False)
        def ptr(value, kind): return c.cast(value, c.POINTER(kind))
        def opened(thread, handle):
            events.append('thread' if thread else 'process')
            if thread and not options['thread']:
                last[0] = 1008; return 0
            if not thread and not options['process']:
                last[0] = 5; return 0
            ptr(handle, w.HANDLE)[0] = 31 if thread else 32
            return 1
        def sid_bytes(numbers):
            return bytes((1, len(numbers), 0, 0, 0, 0, 0, 5))+b''.join(n.to_bytes(4, 'little') for n in numbers)
        class Group(c.Structure):
            _fields_ = [('sid', c.c_void_p), ('attributes', w.DWORD)]
        class Groups(c.Structure):
            _fields_ = [('count', w.DWORD), ('rows', Group*1)]
        def info(token, kind, buffer, capacity, returned):
            if kind == 1:
                content = sid_bytes([21, 100, 200, 300, 1001]); offset = c.sizeof(Group)
            elif kind == 2:
                content = sid_bytes([32, 544]); offset = Groups.rows.offset+c.sizeof(Group)
            else:
                content = options[{20: 'elevated', 29: 'container', 8: 'token_type'}[kind]].to_bytes(4, 'little'); offset = 0
            need = offset+len(content); ptr(returned, w.DWORD)[0] = need
            if not buffer:
                last[0] = 122; return 0
            if not options['query']: return 0
            c.memmove(c.addressof(buffer)+offset, content, len(content))
            if kind in (1, 2):
                row = Group.from_buffer(buffer, 0 if kind == 1 else Groups.rows.offset)
                row.sid = c.addressof(buffer)+(need if options['malformed'] else offset)
                row.attributes = options['admin']
                if kind == 2: w.DWORD.from_buffer(buffer).value = 1
            return 1
        k.GetCurrentProcess = Fn(lambda: -1); k.GetCurrentThread = Fn(lambda: -2)
        k.CloseHandle = Fn(lambda h: events.append(('close', h)) or options['close'])
        a.OpenThreadToken = Fn(lambda _t, _a, _s, h: opened(True, h))
        a.OpenProcessToken = Fn(lambda _p, _a, h: opened(False, h))
        a.GetTokenInformation = Fn(info)
        with patch.object(c, 'get_last_error', side_effect=lambda: last[0]):
            api = e.WinTokenApi((k, a)); e.check_identity(api, OWNER)
            self.assertFalse(api.live_tokens)
            for name, value in [('thread', True), ('process', False), ('query', False), ('admin', 4),
                                ('elevated', 1), ('container', 1), ('token_type', 2), ('malformed', True), ('close', False)]:
                old = options[name]; options[name] = value; events.clear()
                with self.subTest(name=name), self.assertRaises(e.Refused):
                    e.check_identity(api, OWNER)
                closes = [event for event in events if isinstance(event, tuple)]
                self.assertEqual(closes, [] if name == 'process' else [('close', 31 if name == 'thread' else 32)])
                if name == 'close': self.assertEqual(api.live_tokens, {32})
                options[name] = old
            options['admin'] = 16  # deny-only is not enabled membership
            e.check_identity(api, OWNER)
            self.assertFalse(api.live_tokens)

    def test_collector_host_routes_and_return_failure_preserve_existing_owner(self):
        import os
        from scripts import trusted_runtime_preflight as p
        from scripts import observe_worker_verification as host_module
        base = Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])/'restricted-host'
        base.mkdir()
        for index, (version, restricted, ok) in enumerate([
                ('public-runtime-preflight-v1', False, True),
                ('bounded-public-runtime-preflight-v2', False, True),
                ('bounded-public-runtime-preflight-v2', True, True),
                ('bounded-public-runtime-preflight-v2', True, False)]):
            root = base/str(index); calls = []
            class Host:
                events = []
                def run(self, command, cwd, env, *, timeout):
                    calls.append((command, cwd, env, timeout))
                    if ok: (root/'completed.json').write_bytes(b'{}')
                    return dict(status='exited' if ok else 'timeout', exit_code=0 if ok else 124,
                                physical_return=ok, job_active=0 if ok else None,
                                host_error=False, observation_errors=0)
            with patch.object(p, 'OUTPUT', root), patch.object(host_module, 'VerificationHost', Host):
                if ok:
                    p.run_host(dict(version=version), E, restricted=restricted)
                else:
                    with self.assertRaises(ValueError):
                        p.run_host(dict(version=version), E, restricted=restricted)
                with self.assertRaises(ValueError):
                    p.run_host(dict(version=version), E, restricted=restricted)
            self.assertEqual(len(calls), 1)
            command, cwd, env, timeout = calls[0]
            expected = '--internal-bounded02-read' if restricted else (
                '--internal-bounded-read' if version == 'bounded-public-runtime-preflight-v2' else '--internal-read')
            self.assertEqual(command[-2], expected); self.assertEqual(timeout, 900)
            self.assertTrue((root/'host.json').exists())

    def test_preparer_freezes_non_executable_owner_unset_without_protected_reads(self):
        from scripts import prepare_restricted_runtime_preflight as prepare
        names = set(e.ALLOWED) | set(e.CHANGED) | {'scripts/trusted_runtime_preflight.py',
                'scripts/native_test_guard.py', 'scripts/observe_worker_verification.py'}
        names.update('app/synthetic_%d.py' % i for i in range(134-len(names)))
        wrapper = '\n'.join("@('%s','%s')" % (name, E) for name in sorted(names))
        data = dict(scope={'synthetic': 'scope'}, plan={'synthetic': 'plan'}, wrapper=wrapper)
        reads = []
        def source(name):
            reads.append(name); return E
        with patch.object(e, 'OLD_SHA', e.digest(wrapper.encode())), \
                patch.object(e, 'SCOPE_SHA', e.digest(e.canonical(data['scope']))), \
                patch.object(e, 'PLAN_SHA', e.digest(e.canonical(data['plan']))):
            artifacts = prepare.build(data, '1'*40, source)
        self.assertFalse(set(reads) & (set(e.ALLOWED) | set(e.CHANGED)))
        self.assertNotIn('owner-authorization.json', artifacts)
        self.assertIsNone(json.loads(artifacts['owner-authorization.template.json'])['owner_sid_sha256'])
        self.assertFalse(json.loads(artifacts['freeze-record.json'])['executable'])
        self.assertTrue(artifacts['start-command.txt'].startswith(b'throw '))
