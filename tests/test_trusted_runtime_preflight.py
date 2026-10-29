"""Pure injected public collection; never invokes the production reader/CLI."""
from contextlib import contextmanager
from pathlib import Path
import unittest
from unittest.mock import patch
from scripts import trusted_runtime_preflight as p


class PublicPreflightTests(unittest.TestCase):
    def fixture(self):
        one=p.SITE/'synthetic/a.py';two=p.SITE/'synthetic/pkg.pyi'
        scope=dict(version='public-runtime-preflight-v1',provenance='synthetic only',profiles={
            'parent':[dict(path=str(one),reason='synthetic'),dict(path=str(p.PYTHON),reason='synthetic')],
            'worker':[dict(path=str(two),reason='synthetic'),dict(path=str(p.PYTHON),reason='synthetic')]})
        return scope,one,two

    def test_exact_scope_profile_and_private_boundaries(self):
        scope,one,two=self.fixture()
        scope['profiles']['parent'].extend(dict(path=str(v),reason='synthetic bootstrap') for v in p.BOOTSTRAP)
        raw=p.canonical(scope)
        self.assertEqual(p.validate_scope(raw,p.hashlib.sha256(raw).hexdigest()),scope)
        for path in (p.SITE/'x/model.ckpt',p.UPSTREAM/'reference/a.py',p.REPO/'outputs/a.py',
                     p.SITE/'x/.env',Path('C:/outside/x.py'),p.SITE/'PySide6/QtCore.pyd'):
            other=p.json.loads(raw);other['profiles']['worker'][0]['path']=str(path);data=p.canonical(other)
            with self.subTest(path=path),self.assertRaises(ValueError):p.validate_scope(data,p.hashlib.sha256(data).hexdigest())
        with self.assertRaises(ValueError):p.validate_scope(raw,'0'*64)
        scope['profiles']['parent'].append(scope['profiles']['parent'][0]);raw=p.canonical(scope)
        with self.assertRaises(ValueError):p.validate_scope(raw,p.hashlib.sha256(raw).hexdigest())

    def test_missing_bootstrap_source_is_rejected_before_measurement(self):
        scope,one,two=self.fixture();raw=p.canonical(scope)
        with self.assertRaises(ValueError):p.validate_scope(raw,p.hashlib.sha256(raw).hexdigest())

    def test_mid_collection_failure_never_creates_completed_evidence(self):
        root=Path(p.os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])/'incomplete'
        root.mkdir();(root/'started.json').write_bytes(b'synthetic incomplete')
        events=[]
        class Guard:
            violations=[]
            def __init__(self,*a):pass
            def install(self):pass
            def record(self,*a,**k):events.append(a[0])
        scope,one,two=self.fixture()
        with patch.object(p,'OUTPUT',root),patch.object(p,'public_guard_type',return_value=Guard),\
                patch.object(p,'collect',side_effect=ValueError('synthetic incomplete')):
            with self.assertRaises(ValueError):p.observe(scope,'0'*64)
        self.assertFalse((root/'completed.json').exists());self.assertFalse((root/'candidate.json').exists())
        self.assertEqual((root/'started.json').read_bytes(),b'synthetic incomplete')
        self.assertEqual(events,['finished'])

    def reader(self,bodies,*,short=False,changed=False):
        @contextmanager
        def read(path):
            body=bodies[path]
            def at(offset,size):return body[offset:offset+size-(1 if short else 0)]
            def check():
                if changed:raise ValueError('synthetic changed identity')
            yield (42,'a'*32,len(body),123,1),at,check
        return read

    def test_hash_identity_ast_metadata_and_profiles_are_candidates_only(self):
        scope,one,two=self.fixture()
        # Replace exe with source for this pure collection. No synthetic PE is
        # needed here; existing inspect_pe regression covers bounded PE parsing.
        for rows in scope['profiles'].values():rows.pop()
        metadata=p.SITE/'synthetic-1.dist-info/METADATA'
        scope['profiles']['worker'].append(dict(path=str(metadata),reason='synthetic'))
        bodies={one:b'import example\n',two:b'from .child import value\n',metadata:b'Name: synthetic\nVersion: 1\n\n'}
        result=p.collect(scope,self.reader(bodies),lambda d,n:[],clock=lambda:1)
        self.assertEqual(result['profiles']['parent']['files'][0]['sha256'],p.hashlib.sha256(bodies[one]).hexdigest())
        self.assertEqual(len(result['profiles']['worker']['files']),2)
        self.assertTrue(result['profiles']['parent']['files'][0]['source_sites'])
        self.assertFalse(result['trust_record_created']);self.assertEqual(result['candidate_dll_loads'],0)
        self.assertEqual(result['windows_loader_context'],'UNKNOWN');self.assertNotEqual(result['admission'],'PASS')

    def test_short_read_identity_change_missing_and_timeout_never_return_success(self):
        scope,one,two=self.fixture()
        for rows in scope['profiles'].values():rows.pop()
        bodies={one:b'x=1\n',two:b'x=2\n'}
        for short,changed in ((True,False),(False,True)):
            with self.subTest(short=short,changed=changed),self.assertRaises(ValueError):
                p.collect(scope,self.reader(bodies,short=short,changed=changed),lambda d,n:[])
        with self.assertRaises(KeyError):p.collect(scope,self.reader({}),lambda d,n:[])
        clock=iter((0,901))
        with self.assertRaises(ValueError):p.collect(scope,self.reader(bodies),lambda d,n:[],clock=lambda:next(clock))
        with patch.object(p,'MAX_TOTAL_BYTES',1),self.assertRaises(ValueError):
            p.collect(scope,self.reader(bodies),lambda d,n:[])
        with patch.object(p,'MAX_NAMES',0),self.assertRaises(ValueError):
            p.collect(scope,self.reader(bodies),lambda d,n:[d/'new.txt'])

    def test_duplicate_dll_candidates_are_preserved_without_runtime_admission(self):
        from test_tts_runtime_trust import _pe
        paths=[p.SITE/'a/shared.dll',p.SITE/'b/shared.dll']
        scope=dict(profiles=dict(parent=[dict(path=str(v),reason='synthetic') for v in paths],
                                 worker=[dict(path=str(paths[0]),reason='synthetic')]))
        result=p.collect(scope,self.reader({v:_pe() for v in paths}),lambda d,n:[])
        self.assertEqual(result['profiles']['parent']['duplicate_basenames']['shared.dll'],[str(v) for v in paths])
        self.assertEqual(result['profiles']['worker']['duplicate_basenames'],{})
        self.assertTrue(result['admission'].startswith('BLOCKED'))

    def test_production_entry_never_executes_from_library_or_missing_approval(self):
        with patch.object(p,'native_reader') as reader:
            with self.assertRaises(ValueError):p.main([])
            with self.assertRaises(ValueError):p.main(['--execute-public-preflight','--scope-sha256','0'*64])
            reader.assert_not_called()

    def test_empty_public_file_is_hashed_and_inspected(self):
        scope,one,two=self.fixture()
        for rows in scope['profiles'].values():rows.pop()
        result=p.collect(scope,self.reader({one:b'',two:b''}),lambda d,n:[])
        row=result['profiles']['parent']['files'][0]
        self.assertEqual(row['size'],0);self.assertEqual(row['source_sites'],[])
        self.assertEqual(row['sha256'],p.hashlib.sha256(b'').hexdigest())

    def test_names_reject_reparse_symlink_and_special_files(self):
        import stat
        from types import SimpleNamespace
        from app.smoke import paths
        directory=p.SITE/'synthetic';leaf=directory/'item'
        for mode,attributes in ((stat.S_IFREG,0x400),(stat.S_IFLNK,0),(stat.S_IFIFO,0)):
            @contextmanager
            def scan(*a):yield [SimpleNamespace(path=str(leaf),stat=lambda **k:SimpleNamespace(st_mode=mode,st_file_attributes=attributes))]
            with self.subTest(mode=mode,attributes=attributes),patch.object(paths,'check_path'),\
                    patch.object(p.os,'scandir',scan),self.assertRaises(ValueError):list(p.names(directory,1))

    def test_read_and_name_budgets_precede_the_next_actual_operation(self):
        from types import SimpleNamespace
        from app.smoke import paths
        scope,one,two=self.fixture()
        for rows in scope['profiles'].values():rows.pop()
        with patch.object(p,'MAX_TOTAL_BYTES',8),self.assertRaises(ValueError):
            p.collect(scope,self.reader({one:b'x=1\n',two:b'x=2\n'}),lambda d,n:[])
        calls=[]
        @contextmanager
        def scan(*a):yield [SimpleNamespace(path='synthetic',stat=lambda **k:calls.append('stat'))]
        with patch.object(paths,'check_path'),patch.object(p.os,'scandir',scan),self.assertRaises(ValueError):
            list(p.names(p.SITE,0))
        self.assertEqual(calls,[])

    def test_public_guard_refuses_unapproved_import_load_read_and_effect(self):
        scope,one,two=self.fixture();cls=p.public_guard_type(scope)
        guard=object.__new__(cls)
        from types import SimpleNamespace
        guard._fixed_native_lookup=SimpleNamespace(get=lambda:False)
        guard.path=lambda value:Path(value);guard.writable=lambda value:False
        def deny(*a):raise ValueError('synthetic guard refusal')
        guard.deny=deny
        for event,args in (('open',(str(p.SITE/'private/.env'),'r',0)),
                           ('ctypes.dlopen',('torch_cuda.dll',)),('import',('torch',None)),
                           ('subprocess.Popen',()),('os.putenv',('PATH','changed'))):
            with self.subTest(event=event),self.assertRaises(ValueError):guard.audit(event,args)
