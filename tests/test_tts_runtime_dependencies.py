"""Pure synthetic PE/ledger and mocked custody probes. Never loads a DLL/Qt."""
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import types
import unittest
from unittest.mock import patch

from app.smoke.tts_runtime_dependencies import (inspect_pe, validate_runtime_ledger,
    worker_runtime_inspector, worker_ledger_path)


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def _sdk_modules():
    return {name: module for name, module in tuple(sys.modules.items())
            if name == 'openai' or name.startswith('openai.')}


@contextmanager
def _preloaded_sdk():
    """Bootstrap-shaped module references, no SDK import/constructor/network."""
    from pytest import MonkeyPatch
    sdk, child, nested, neighbor = (types.ModuleType(name) for name in
        ('openai', 'openai._fixture', 'openai._fixture.client', 'openai_extra'))
    def blocked(*args, **kwargs):
        raise RuntimeError('synthetic SDK blocked')
    sdk.OpenAI = blocked
    with MonkeyPatch.context() as monkeypatch:
        for module in (sdk, child, nested, neighbor):
            monkeypatch.setitem(sys.modules, module.__name__, module)
        yield sdk, neighbor


@contextmanager
def _captured_product_guard(root, policy):
    """Reuse product_guard's scoped isolation; production refusal stays intact."""
    import importlib.util
    from pytest import MonkeyPatch
    from app.smoke.stage_b_child import install_guard
    from app.smoke.tts_entry_policy import ProductReadPolicy
    hooks = []
    with MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(sys, 'meta_path', list(sys.meta_path))
        monkeypatch.setattr(sys, 'addaudithook', hooks.append)
        monkeypatch.setattr(importlib.util, 'find_spec', importlib.util.find_spec)
        for name in _sdk_modules():
            monkeypatch.delitem(sys.modules, name)
        monkeypatch.setattr(ProductReadPolicy, 'authorized', lambda _: True)
        install_guard(root, [root], real=True, product_policy=policy)
        yield hooks[0]


def pe_image(imported=None, delay=None, forwarder=None):
    image = bytearray(0x1200)
    image[:2] = b'MZ'
    struct.pack_into('<I', image, 60, 0x80)
    image[0x80:0x84] = b'PE\0\0'
    struct.pack_into('<HHIIIHH', image, 0x84, 0x8664, 1, 0, 0, 0, 240, 0x2022)
    optional = 0x98
    struct.pack_into('<H', image, optional, 0x20b)
    struct.pack_into('<I', image, optional + 60, 0x200)
    struct.pack_into('<I', image, optional + 108, 16)
    struct.pack_into('<IIII', image, optional + 240 + 8, 0x1000, 0x1000, 0x1000, 0x200)
    def text(rva, value):
        data = value.encode() + b'\0'
        image[rva - 0x1000 + 0x200:rva - 0x1000 + 0x200 + len(data)] = data
    if imported:
        struct.pack_into('<II', image, optional + 112 + 8, 0x1100, 40)
        struct.pack_into('<IIIII', image, 0x300, 0x1200, 0, 0, 0x1180, 0x1200)
        text(0x1180, imported)
        struct.pack_into('<Q', image, 0x400, 0x1280)
        text(0x1282, 'LoadLibraryW')
    if delay:
        struct.pack_into('<II', image, optional + 112 + 13 * 8, 0x1300, 64)
        struct.pack_into('<IIIIIIII', image, 0x500, 1, 0x1380, 0, 0x1400, 0x1400, 0, 0, 0)
        text(0x1380, delay)
        struct.pack_into('<Q', image, 0x600, (1 << 63) | 17)
    if forwarder:
        struct.pack_into('<II', image, optional + 112, 0x1500, 0x100)
        struct.pack_into('<I', image, 0x700 + 20, 1)
        struct.pack_into('<I', image, 0x700 + 28, 0x1540)
        struct.pack_into('<I', image, 0x740, 0x1580)
        text(0x1580, forwarder)
    return bytes(image)


class RuntimeDependencyTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])/'runtime'/self._testMethodName
        self.directory.mkdir(parents=True)

    def _guard_state(self):
        import importlib.util
        from app.smoke.tts_entry_policy import ProductReadPolicy
        return dict(modules=_sdk_modules(), meta_path=sys.meta_path, meta_items=tuple(sys.meta_path),
                    find_spec=importlib.util.find_spec, addaudithook=sys.addaudithook,
                    authorized=ProductReadPolicy.authorized,
                    neighbor=sys.modules['openai_extra'], constructor=sys.modules['openai'].OpenAI)

    def _assert_guard_state(self, before):
        import importlib.util
        from app.smoke.tts_entry_policy import ProductReadPolicy
        after = _sdk_modules()
        self.assertEqual(set(after), set(before['modules']))
        for name, module in before['modules'].items():
            self.assertIs(after[name], module)
        self.assertIs(sys.meta_path, before['meta_path'])
        self.assertEqual(tuple(sys.meta_path), before['meta_items'])
        self.assertIs(importlib.util.find_spec, before['find_spec'])
        self.assertIs(sys.addaudithook, before['addaudithook'])
        self.assertIs(ProductReadPolicy.authorized, before['authorized'])
        self.assertIs(sys.modules['openai_extra'], before['neighbor'])
        self.assertIs(sys.modules['openai'].OpenAI, before['constructor'])

    def test_metadata_guard_fixture_restores_bootstrap_preload_and_hooks(self):
        from app.smoke import stage_b_child
        original = stage_b_child.install_guard
        observations = []
        with _preloaded_sdk() as (sdk, neighbor):
            before = self._guard_state()
            def observe(*args, **kwargs):
                observations.append((_sdk_modules(), sys.modules['openai_extra']))
                return original(*args, **kwargs)
            with patch.object(stage_b_child, 'install_guard', observe):
                self.test_guard_refuses_undeclared_metadata_plugin_search_and_read()
            self.assertEqual(len(observations), 1)
            self.assertEqual(observations[0][0], {})
            self.assertIs(observations[0][1], neighbor)
            self._assert_guard_state(before)
            with self.assertRaisesRegex(RuntimeError, 'synthetic SDK blocked'):
                sdk.OpenAI()

    def test_product_guard_fixture_restores_enter_and_body_exceptions(self):
        import importlib.util
        from app.smoke import stage_b_child
        from app.smoke.tts_entry_policy import ProductReadPolicy
        original = stage_b_child.install_guard
        policy = ProductReadPolicy(encoded(dict(root=str(self.directory),
            pin=str(self.directory/'pin.json'), files=[])))
        for phase in ('enter', 'body'):
            with self.subTest(phase=phase), _preloaded_sdk():
                before = self._guard_state()
                installed = []
                def install_then_fail(*args, **kwargs):
                    original(*args, **kwargs)
                    installed.append(True)
                    self.assertEqual(_sdk_modules(), {})
                    self.assertIsNot(sys.meta_path, before['meta_path'])
                    self.assertEqual(len(sys.meta_path), len(before['meta_items']) + 1)
                    self.assertIsNot(importlib.util.find_spec, before['find_spec'])
                    if phase == 'enter':
                        raise RuntimeError('synthetic fixture failure')
                with patch.object(stage_b_child, 'install_guard', install_then_fail):
                    with self.assertRaisesRegex(RuntimeError, 'synthetic fixture failure'):
                        with _captured_product_guard(self.directory, policy):
                            raise RuntimeError('synthetic fixture failure')
                self.assertEqual(installed, [True])
                self._assert_guard_state(before)

    def test_product_guard_still_refuses_preloaded_sdk_without_fixture(self):
        from app.smoke.stage_b_child import install_guard
        from app.smoke.tts_entry_policy import ProductReadPolicy
        from app.smoke.stage_b_diagnostics import GuardRefusal
        policy = ProductReadPolicy(encoded(dict(root=str(self.directory),
            pin=str(self.directory/'pin.json'), files=[])))
        with _preloaded_sdk():
            before = self._guard_state()
            hooks = []
            with patch.object(ProductReadPolicy, 'authorized', return_value=True), \
                    patch.object(sys, 'addaudithook', hooks.append):
                with self.assertRaises(GuardRefusal) as caught:
                    install_guard(self.directory, [self.directory], real=True, product_policy=policy)
            self.assertEqual(caught.exception.guard_source, 'guard_installation')
            self.assertEqual(caught.exception.guard_denylist_id, 'OPENAI')
            self.assertEqual(hooks, [])
            self._assert_guard_state(before)

    def fixture(self, files):
        blobs = {self.directory/name: data for name, data in files.items()}
        records, sites, searches, dynamic = [], [], set(), []
        from app.smoke.tts_dependency_audit import inspect_python
        for path, data in blobs.items():
            kind = ('python' if path.suffix in {'.py', '.pyi'} else 'native' if path.suffix in {'.dll', '.pyd', '.exe'}
                    else 'metadata' if any(p.endswith('.dist-info') for p in path.parts) else 'data')
            records.append(dict(path=str(path), kind=kind, reason='synthetic explicitly selected fixture'))
            searches.add(('dll' if kind == 'native' else 'metadata' if kind == 'metadata' else 'module', str(path.parent)))
            if kind == 'native':
                dynamic.append(dict(path=str(path), state='reviewed', reason='synthetic image; never executed'))
            if kind == 'python':
                for index,s in enumerate(inspect_python(data).sites):
                    sites.append(dict(path=str(path), site=index, line=s.line, kind=s.kind, target=s.target, deferred=s.deferred,
                        phase='synthetic import', state='reviewed', requires=[], reason='synthetic static review'))
        ledger = dict(version='puella-runtime-ledger-v1', scope='worker', files=records, sites=sites,
            searches=[dict(kind=k, path=p, reason='synthetic exact search') for k, p in sorted(searches)], os=[], dynamic=dynamic)
        path = self.directory/'runtime.json'
        def validate():
            blobs[path] = encoded(ledger)
            pins = [dict(path=str(p), role='dependency', kind='raw', size=len(b), sha256=hashlib.sha256(b).hexdigest())
                    for p, b in blobs.items()]
            return validate_runtime_ledger(pins, path, lambda p, o, n: blobs[p][o:o+n], scope='worker')
        return ledger, blobs, path, validate

    def test_static_import_delay_forwarder_and_ordinals(self):
        data = pe_image('peer.dll', 'late.dll', 'other.#17')
        result = inspect_pe(lambda o, n: data[o:o+n], len(data))
        self.assertEqual(result.edges, (('delay', 'late.dll'), ('forwarder', 'other.dll'), ('import', 'peer.dll')))
        self.assertEqual(result.symbols, ('late.dll!#17', 'peer.dll!LoadLibraryW'))

    def test_pe_invalid_architecture_ranges_and_terminators_refused(self):
        original = pe_image('peer.dll')
        mutations = [(0, b'NO'), (0x84, b'\x4c\x01'), (0x98, b'\x0b\x01'),
                     (0x300+12, struct.pack('<I', 0x9000)), (0x98+112+8+4, struct.pack('<I', 20)),
                     (0x98+240+20, struct.pack('<I', 0x1300))]
        for offset, value in mutations:
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                data = bytearray(original); data[offset:offset+len(value)] = value
                inspect_pe(lambda o, n: bytes(data[o:o+n]), len(data))
        with self.assertRaises(ValueError):
            inspect_pe(lambda o, n: original[o:o+n-1], len(original))
        data = bytearray(pe_image(delay='late.dll')); struct.pack_into('<I', data, 0x500, 0)
        with self.assertRaises(ValueError):
            inspect_pe(lambda o, n: bytes(data[o:o+n]), len(data))

    def test_section_overlap_and_unterminated_forwarder_refused(self):
        data = bytearray(pe_image(forwarder='peer.Func'))
        struct.pack_into('<H', data, 0x86, 2)
        data[0x98+280:0x98+320] = data[0x98+240:0x98+280]
        with self.assertRaises(ValueError):
            inspect_pe(lambda o, n: bytes(data[o:o+n]), len(data))
        data = bytearray(pe_image(forwarder='peer.Func')); data[0x780:0x800] = b'X'*128
        with self.assertRaises(ValueError):
            inspect_pe(lambda o, n: bytes(data[o:o+n]), len(data))

    def test_pe_total_work_budget_rejects_repeated_descriptors(self):
        simple = pe_image('peer.dll')
        inspect_pe(lambda o,n:simple[o:o+n],len(simple),max_reads=40)
        repeated = bytearray(simple)
        struct.pack_into('<II',repeated,0x98+112+8,0x1800,21*20)
        for index in range(20):repeated[0xa00+index*20:0xa00+(index+1)*20]=simple[0x300:0x314]
        reads=[]
        def read(offset,size):reads.append((offset,size));return bytes(repeated[offset:offset+size])
        with self.assertRaisesRegex(ValueError,'total work budget'):
            inspect_pe(read,len(repeated),max_reads=40)
        self.assertEqual(len(reads),40)  # No underlying read after exhaustion.
        with self.assertRaisesRegex(ValueError,'total work budget'):
            inspect_pe(read,len(repeated),max_bytes=32)
        with self.assertRaisesRegex(ValueError,'budget refused'):
            inspect_pe(read,len(repeated),max_reads=100001)

    def test_transitive_graph_and_cycles_are_finite_but_not_host_proof(self):
        _, _, _, validate = self.fixture({'a.dll':pe_image('b.dll'), 'b.dll':pe_image(forwarder='a.Func')})
        report = validate()
        self.assertEqual(len(report.pe), 2)
        self.assertEqual(report.resolve_dll('B.DLL'), self.directory/'b.dll')
        self.assertIn('windows-loader-context', report.unknown)
        with self.assertRaisesRegex(ValueError, 'UNKNOWN'):
            report.require_closed()
        for name in ('foreign.dll', '../b.dll', str(self.directory/'b.dll')):
            with self.subTest(name=name), self.assertRaises(ValueError): report.resolve_dll(name)

    def test_pe_work_budget_is_shared_across_ledger_images(self):
        from app.smoke import tts_runtime_dependencies as runtime
        _, _, _, validate=self.fixture({'a.dll':pe_image('b.dll'),'b.dll':pe_image('a.dll')})
        with patch.object(runtime,'MAX_PE_TOTAL_READS',20):
            with self.assertRaisesRegex(ValueError,'runtime PE total work budget'):validate()

    def test_missing_transitive_delay_and_forwarder_dependency_refused(self):
        for arguments in ({'imported':'foreign.dll'}, {'delay':'foreign.dll'}, {'forwarder':'foreign.Func'}):
            _, _, _, validate = self.fixture({'root.dll':pe_image(**arguments)})
            with self.subTest(arguments=arguments), self.assertRaisesRegex(ValueError, 'unresolved PE'):
                validate()

    def test_os_and_dynamic_review_cannot_self_certify_loader(self):
        ledger, _, _, validate = self.fixture({'root.dll':pe_image('kernel32.dll')})
        ledger['os'] = [dict(name='kernel32.dll', reason='OS trust boundary, host unresolved')]
        ledger['dynamic'][0]['state'] = 'unknown'
        result = validate()
        self.assertEqual(set(result.unknown), {'OS-loader','native-dynamic','windows-loader-context'})
        with self.assertRaises(ValueError): result.require_closed()
        ledger['os'][0]['verified'] = True
        with self.assertRaises(ValueError): validate()

    def test_duplicate_basename_and_missing_dynamic_review_refused(self):
        ledger, _, _, validate = self.fixture({'a/same.dll':pe_image(), 'b/same.dll':pe_image()})
        with self.assertRaisesRegex(ValueError, 'ambiguous DLL'): validate()
        ledger['dynamic'].pop()
        with self.assertRaisesRegex(ValueError, 'dynamic review missing'): validate()

    def test_exact_python_stub_metadata_and_source_site_coverage(self):
        ledger, _, _, validate = self.fixture({'pkg/main.py':b'import parent\ndef late():\n import delayed\n helper()\n',
            'pkg/__init__.pyi':b'from . import delayed\n', 'pkg-1.dist-info/entry_points.txt':b'[synthetic]\n'})
        self.assertEqual(len(ledger['sites']), 4)
        self.assertEqual(ledger['sites'][1]['deferred'], True)
        self.assertIsNotNone(validate().require_closed())  # no native/host fact claimed
        ledger['sites'].pop()
        with self.assertRaisesRegex(ValueError, 'site coverage'): validate()

    def test_same_line_repeated_call_sites_remain_distinct(self):
        ledger, _, _, validate = self.fixture({'main.py':b"load('a'); load('b')\nimport x, x\n"})
        self.assertEqual(len(ledger['sites']),4)
        validate().require_closed()

    def test_omitting_one_same_line_call_is_refused(self):
        ledger, _, _, validate = self.fixture({'main.py':b"load('a'); load('b')\n"})
        ledger['sites'].pop()
        with self.assertRaisesRegex(ValueError,'site coverage'):validate()

    def test_undeclared_file_requirement_search_and_unknown_refused(self):
        ledger, _, _, validate = self.fixture({'pkg/main.py':b'import delayed\n', 'pkg-1.dist-info/METADATA':b'Name: pkg'})
        ledger['sites'][0]['state'] = 'unknown'
        with self.assertRaisesRegex(ValueError, 'UNKNOWN'): validate().require_closed()
        ledger['sites'][0]['state'] = 'reviewed'
        ledger['sites'][0]['requires'] = [str(self.directory/'unlisted.dat')]
        with self.assertRaisesRegex(ValueError, 'outside runtime pins'): validate()
        ledger['sites'][0]['requires'] = []
        ledger['searches'].append(dict(kind='plugin', path=str(self.directory/'unlisted.dist-info'), reason='undeclared'))
        with self.assertRaisesRegex(ValueError, 'search outside'): validate()
        ledger['searches'].pop(); ledger['files'].pop()
        with self.assertRaisesRegex(ValueError, 'file coverage'): validate()

    def test_missing_noncanonical_wrong_scope_and_empty_ledger_refused(self):
        path = self.directory/'missing.json'
        with self.assertRaisesRegex(ValueError, 'ledger missing'):
            validate_runtime_ledger([], path, lambda *_: self.fail('unapproved read'), scope='worker')
        ledger, blobs, path, validate = self.fixture({'main.py':b''})
        ledger['scope'] = 'parent'
        with self.assertRaisesRegex(ValueError, 'contract mismatch'): validate()
        ledger['scope'] = 'worker'; ledger['files'].clear()
        with self.assertRaisesRegex(ValueError, 'file coverage'): validate()

    def test_worker_inspector_is_independent_and_missing_ledger_stops(self):
        plan = dict(root=str(self.directory), files=[])
        self.assertEqual(worker_ledger_path(plan), self.directory.with_name(self.directory.name+'.worker-runtime.json'))
        for _ in range(2):  # creator and child each execute, never use a cached report
            with self.assertRaisesRegex(ValueError, 'ledger missing'):
                worker_runtime_inspector(plan)(lambda *_: self.fail('unapproved read'))

    def test_bound_guard_restricts_metadata_plugin_roots_and_expires(self):
        from app.smoke.tts_entry_policy import ProductReadPolicy
        ledger, blobs, _, validate = self.fixture({'pkg/main.py':b'', 'pkg-1.dist-info/entry_points.txt':b''})
        report = validate().require_closed()
        plan = dict(root=str(self.directory), pin=str(self.directory/'pin.json'),
                    files=[dict(path=str(p), role='dependency') for p in blobs])
        policy = ProductReadPolicy(encoded(plan)); policy.bind_runtime(report)
        self.assertTrue(policy.allows_directory(self.directory/'pkg-1.dist-info'))
        self.assertFalse(policy.allows_directory(self.directory/'unlisted.dist-info'))
        self.assertFalse(policy.allows_directory(self.directory/'plugins'))
        self.assertFalse(policy.allows_native(str(self.directory/'pkg/main.py')))
        self.assertTrue(policy.allows_directory(self.directory/'cache/torch'))
        self.assertFalse(policy.scratch_access(self.directory/'cache/torch/new.nbc',body=True))
        policy.unbind_runtime()
        self.assertFalse(policy.allows_directory(self.directory/'pkg-1.dist-info'))
        self.assertFalse(policy.allows_dll_directory(str(self.directory)))

    def test_guard_refuses_undeclared_metadata_plugin_search_and_read(self):
        from app.smoke.tts_entry_policy import ProductReadPolicy
        from app.smoke.stage_b_diagnostics import GuardRefusal
        _,blobs,_,validate=self.fixture({'pkg/main.py':b'','pkg-1.dist-info/entry_points.txt':b''})
        plan=dict(root=str(self.directory),pin=str(self.directory/'pin.json'),
                  files=[dict(path=str(p),role='dependency') for p in blobs])
        policy=ProductReadPolicy(encoded(plan));policy.bind_runtime(validate().require_closed())
        with _captured_product_guard(self.directory, policy) as audit:
            audit('os.listdir',(str(self.directory/'pkg-1.dist-info'),))
            for event,value in (('os.listdir','foreign.dist-info'),('os.scandir','plugins')):
                with self.assertRaises(GuardRefusal):audit(event,(str(self.directory/value),))
            with self.assertRaises(GuardRefusal):
                audit('open',(str(self.directory/'foreign.dist-info/entry_points.txt'),'r',os.O_RDONLY))

    @contextmanager
    def custody(self, *, inspect, changed=None, cancelled=lambda:False, read=None):
        from app.smoke import tts_entry_assets as assets, stage_b_dependencies as deps, paths
        from app.services import fresh_private_directory as fresh
        data = b'synthetic'; path = self.directory/'pinned.dat'
        facts = (1, 'fixture-id', len(data), 1, 1)
        reader = types.SimpleNamespace(read_at=read or (lambda offset, size:data[offset:offset+size]))
        @contextmanager
        def retained(*args, **kwargs): yield 101, reader
        kernel = types.SimpleNamespace(CreateFileW=lambda *a:100)
        def snapshot(*args): return changed[0] if changed else facts
        with ExitStack() as mocks:
            for module, name, value in ((paths,'_kernel32',kernel), (deps,'_retained',retained),
                (deps,'_snapshot',snapshot), (fresh,'_facts',lambda *a:(1,)), (fresh,'_close',lambda *a,**k:None),
                (assets,'check_item',lambda *a,**k:None)):
                mocks.enter_context(patch.object(module,name,value))
            with assets.retain_items([dict(path=str(path),role='dependency')], inspect=inspect, cancelled=cancelled) as recheck:
                yield recheck

    def test_retained_borrow_same_thread_only_callback_and_identity(self):
        import threading
        borrowed = []
        def inspect(read):
            borrowed.append(read)
            self.assertEqual(read(self.directory/'pinned.dat', 1, 3), b'ynt')
            with patch.object(threading,'get_ident',return_value=-1), self.assertRaises(ValueError):
                read(self.directory/'pinned.dat', 0, 1)
            with self.assertRaises(ValueError): read(self.directory/'pinned.dat', 0, 100)
            with self.assertRaises(KeyError): read(self.directory/'unlisted.dat', 0, 1)
        with self.custody(inspect=inspect):
            with self.assertRaises(ValueError): borrowed[0](self.directory/'pinned.dat',0,1)
        with self.assertRaises(ValueError): borrowed[0](self.directory/'pinned.dat',0,1)

    def test_failed_inspection_never_yields_and_cancel_is_preserved(self):
        reached = []
        def fail(_): raise ValueError('synthetic UNKNOWN')
        with self.assertRaisesRegex(ValueError,'UNKNOWN'):
            with self.custody(inspect=fail): reached.append('live')
        self.assertEqual(reached, [])
        with self.assertRaisesRegex(ValueError,'cancelled'):
            with self.custody(inspect=lambda _:None,cancelled=lambda:True): reached.append('live')

    def test_borrow_rechecks_identity_short_read_and_late_cancellation(self):
        initial = (1,'fixture-id',9,1,1)
        changed = [initial]
        def inspect(read):
            changed[0] = (2,'changed-id',9,1,1)
            try:
                with self.assertRaisesRegex(ValueError,'identity changed'):
                    read(self.directory/'pinned.dat',0,1)
            finally:
                changed[0] = initial
        with self.custody(inspect=inspect,changed=changed): pass
        with self.assertRaisesRegex(ValueError,'short read'):
            with self.custody(inspect=lambda read:read(self.directory/'pinned.dat',0,1),read=lambda *_:b''):
                self.fail('short read must not yield')
        cancelled = [False]
        def cancel(read):
            cancelled[0] = True
            read(self.directory/'pinned.dat',0,1)
        with self.assertRaisesRegex(ValueError,'cancelled'):
            with self.custody(inspect=cancel,cancelled=lambda:cancelled[0]):
                self.fail('cancel must not yield')

    def test_native_reader_restores_existing_cursor_and_holds_unknown(self):
        from app.smoke.stage_b_dependencies import _NativeReader
        from app.services import fresh_private_directory as fresh
        import ctypes
        cursor = [71]
        class Seek:
            fail_restore = False
            def __call__(self, handle, offset, output, mode):
                if mode == 1:
                    output._obj.value = cursor[0]
                else:
                    if self.fail_restore and offset == 71:return False
                    cursor[0] = offset
                return True
        seek = Seek()
        reader = _NativeReader(types.SimpleNamespace(SetFilePointerEx=seek),101,None,lambda:False,None)
        observed = []
        reader.read = lambda n:(observed.append((cursor[0],n)) or b'xy')
        self.assertEqual(reader.read_at(3,2),b'xy')
        self.assertEqual(observed,[(3,2)])
        self.assertEqual(cursor[0],71)
        seek.fail_restore = True
        with patch.object(fresh,'_hold_reported',side_effect=RuntimeError('held UNKNOWN')) as hold:
            with self.assertRaisesRegex(RuntimeError,'UNKNOWN'): reader.read_at(4,2)
            self.assertEqual(hold.call_args.args,(None,'file_cursor_unknown'))
        seek.fail_restore=False
        reader.cancelled=lambda:True
        with self.assertRaisesRegex(Exception,'cancelled'): reader.read_at(0,1)

    def test_creator_and_worker_cannot_advance_when_ledger_is_missing(self):
        from app.smoke import tts_real_entry as entry, tts_entry_assets as assets
        plan = dict(root=str(self.directory), files=[])
        entered=[]
        @contextmanager
        def retained(*args, **kwargs):
            entered.append('independent inspection')
            kwargs['inspect'](lambda *_:self.fail('unapproved read'))
            yield lambda:None
        owner=object.__new__(entry._EntryBindings)
        owner._policy=types.SimpleNamespace(bind_runtime=lambda _:self.fail('bound unresolved'),unbind_runtime=lambda:None)
        with patch.object(assets,'retain_inventory',retained), patch.object(assets,'asset_inventory') as inventory, \
                patch.object(entry.RealTtsLaunch,'admitted',return_value=True), patch.object(entry._EntryBindings,'_check'):
            with self.assertRaisesRegex(ValueError,'ledger missing'):
                with entry.RealTtsLaunch(encoded(plan)).verification_scope(lambda:False):self.fail('creator advanced')
            with self.assertRaisesRegex(ValueError,'ledger missing'):
                with owner.dependency_scope(plan):self.fail('worker advanced')
            inventory.assert_not_called()
        self.assertEqual(entered,['independent inspection','independent inspection'])

    def test_active_source_is_normalized_without_truncating_embedded_plan(self):
        source = b'import synthetic\n_APPROVED_REAL_PIN = None\n'
        ledger, blobs, ledger_path, validate = self.fixture({'entry.py':source})
        validate()
        path = self.directory/'entry.py'
        pin_bytes = encoded(dict(synthetic='x'*10000))
        blobs[path] = source.replace(b'None',repr(pin_bytes).encode('ascii'))
        pins=[dict(path=str(p),role='dependency',kind='seal' if p==path else 'raw',
                   size=len(source) if p==path else len(b),sha256=hashlib.sha256(source if p==path else b).hexdigest())
              for p,b in blobs.items()]
        report=validate_runtime_ledger(pins,ledger_path,lambda p,o,n:blobs[p][o:o+n],scope='worker',pin_bytes=pin_bytes)
        report.require_closed()
        with self.assertRaisesRegex(ValueError,'source binding'):
            validate_runtime_ledger(pins,ledger_path,lambda p,o,n:blobs[p][o:o+n],scope='worker')

    def test_parent_inspector_precedes_host_and_thirdparty_scope(self):
        from app.smoke import tts_first_trial_coordinator as coordinator
        from app.smoke import tts_entry_assets as assets, tts_runtime_dependencies as runtime
        repo = Path(coordinator.__file__).resolve().parents[2]
        site = self.directory/'site'
        required = [Path(sys.executable),Path(coordinator.__file__),repo/'scripts/run_real_tts_first_trial.py',
                    site/'PySide6/QtCore.pyd',site/'PySide6/Qt6Core.dll']
        recipe = dict(plan=dict(repo=str(repo),interpreter=sys.executable,
                               files=[dict(path=str(repo/'app/smoke/tts_real_entry.py'),role='source',kind='seal')]),
                      parent_files=[dict(path=str(p),kind='raw') for p in required], parent_site=str(site),
                      launch_directory=str(self.directory/'launch'))
        called=[]
        @contextmanager
        def retained(*args, **kwargs):
            called.append('retain'); kwargs['inspect'](lambda *_:b'')
            yield
        owner = types.SimpleNamespace(host=lambda:called.append('HOST'),publish=lambda _:None)
        with patch.object(coordinator,'check_dependency_sets'), patch.object(assets,'retain_items',retained), \
                patch.object(runtime,'validate_runtime_ledger',side_effect=ValueError('synthetic UNKNOWN')) as validate:
            with self.assertRaisesRegex(ValueError,'UNKNOWN'):
                with coordinator.NativeBindings.parent_scope(owner,recipe): called.append('thirdparty')
        self.assertEqual(called,['retain'])
        self.assertEqual(validate.call_args.kwargs['scope'],'parent')
