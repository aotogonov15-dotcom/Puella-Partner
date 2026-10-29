"""Pure injected public collection; never invokes the production reader/CLI."""
from contextlib import contextmanager
from pathlib import Path
import unittest
from unittest.mock import patch
from scripts import trusted_runtime_preflight as p


class PublicPreflightTests(unittest.TestCase):
    failure_sequence=0
    def failure_root(self):
        type(self).failure_sequence+=1
        root=Path(p.os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])/('failure-%s'%type(self).failure_sequence)
        root.mkdir()
        return root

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

    def test_first_body_failure_survives_reader_cleanup_and_is_saved_without_body(self):
        scope,one,two=self.fixture()
        for rows in scope['profiles'].values():rows.pop()
        first=ValueError('SYNTHETIC_PRIVATE_BODY');second=OSError('SYNTHETIC_SECONDARY_BODY')
        @contextmanager
        def reader(path):
            def read(*a):raise first
            try:yield (42,'a'*32,4,123,1),read,lambda:None
            finally:raise second
        def observe(scope,sha,*,diagnostics):return p.collect(scope,reader,lambda *a:[],diagnostics=diagnostics)
        root=self.failure_root()
        with patch.object(p,'OUTPUT',root),patch.object(p,'observe',observe):
            with self.assertRaises(ValueError) as caught:p.run_observation(scope,'0'*64)
        self.assertIs(caught.exception,first)
        raw=(root/'failed.json').read_bytes();report=p.json.loads(raw)
        self.assertEqual(report['primary']['phase'],'file-hash')
        self.assertEqual(report['primary']['target_index'],1)
        self.assertEqual(report['primary']['exception_type'],'ValueError')
        self.assertGreater(report['primary']['source_line'],0)
        self.assertEqual(report['primary']['processed_files'],0)
        self.assertEqual(report['secondary'][0]['phase'],'file-close')
        self.assertEqual(report['secondary'][0]['exception_type'],'OSError')
        self.assertNotIn(b'SYNTHETIC_',raw)
        self.assertFalse((root/'completed.json').exists())

    def test_confirmed_progress_and_source_parse_failure_have_exact_ordinal(self):
        scope,one,two=self.fixture()
        for rows in scope['profiles'].values():rows.pop()
        state=p.failure_state();bodies={one:b'x=1\n',two:b'def :\n'}
        with self.assertRaises(SyntaxError):p.collect(scope,self.reader(bodies),lambda *a:[],diagnostics=state)
        first=state['primary']
        self.assertEqual((first['phase'],first['target_kind'],first['target_index']),('source-analysis','file',2))
        self.assertEqual(first['processed_files'],1)
        self.assertEqual(first['bytes_hashed'],10);self.assertEqual(first['bytes_read'],20)
        self.assertEqual(first['exception_type'],'SyntaxError')

    def test_guard_finish_secondary_cannot_replace_first_exception(self):
        first=ValueError('private first');second=RuntimeError('private cleanup')
        class Guard:
            violations=[]
            def __init__(self,*a):pass
            def install(self):pass
            def record(self,*a,**k):raise second
        root=self.failure_root();scope,*_=self.fixture()
        with patch.object(p,'OUTPUT',root),patch.object(p,'public_guard_type',return_value=Guard),\
                patch.object(p,'collect',side_effect=first):
            with self.assertRaises(ValueError) as caught:p.run_observation(scope,'0'*64)
        self.assertIs(caught.exception,first)
        report=p.json.loads((root/'failed.json').read_bytes())
        self.assertEqual(report['primary']['exception_type'],'ValueError')
        self.assertEqual(report['secondary'][0]['phase'],'guard-finish')

    def test_diagnostic_save_failure_preserves_original_and_never_retries(self):
        first=ValueError('private first');state=p.failure_state()
        with patch.object(p,'failure_state',return_value=state),patch.object(p,'observe',side_effect=first),\
                patch.object(p,'write_failure',side_effect=PermissionError('private save')) as save:
            with self.assertRaises(ValueError) as caught:p.run_observation({},'0'*64)
        self.assertIs(caught.exception,first);self.assertEqual(save.call_count,1)
        self.assertEqual(state['primary']['exception_type'],'ValueError')
        self.assertEqual(state['secondary'][0]['phase'],'diagnostic-save')

    def test_existing_failed_evidence_is_never_overwritten(self):
        root=self.failure_root();original=b'{"old":"synthetic evidence"}'
        (root/'failed.json').write_bytes(original);first=OSError('original failure')
        with patch.object(p,'OUTPUT',root),patch.object(p,'observe',side_effect=first):
            with self.assertRaises(OSError) as caught:p.run_observation({},'0'*64)
        self.assertIs(caught.exception,first)
        self.assertEqual((root/'failed.json').read_bytes(),original)

    def test_native_reader_enter_failure_is_saved_before_borrowed_cleanup(self):
        from app.smoke import stage_b_dependencies as dependencies
        first=ValueError('private snapshot');second=OSError('private cleanup')
        @contextmanager
        def retained(*a,**k):
            try:yield 123,object()
            finally:raise second
        state=p.failure_state();state.update(phase='file-open',target_kind='file',target_index=1)
        with patch.object(dependencies,'dependency_path',side_effect=lambda v:v),\
                patch.object(dependencies,'_retained',retained),patch.object(dependencies,'_snapshot',side_effect=first):
            with self.assertRaises(ValueError) as caught:
                with p.native_reader(p.SITE/'synthetic.py',diagnostics=state):self.fail('yield after failed snapshot')
        self.assertIs(caught.exception,first)
        self.assertEqual(state['primary']['exception_type'],'ValueError')
        self.assertEqual(state['secondary'][0]['exception_type'],'OSError')
        self.assertEqual(state['secondary'][0]['phase'],'file-close')

    def test_census_failure_is_saved_before_scandir_cleanup(self):
        from types import SimpleNamespace
        from app.smoke import paths
        first=OSError('private stat');second=RuntimeError('private close')
        def stat(**k):raise first
        @contextmanager
        def scan(*a):
            try:yield [SimpleNamespace(stat=stat,path='unused')]
            finally:raise second
        state=p.failure_state();state.update(phase='directory-census',target_kind='directory',target_index=1)
        with patch.object(paths,'check_path'),patch.object(p.os,'scandir',scan):
            with self.assertRaises(OSError) as caught:list(p.names(p.SITE,10,diagnostics=state))
        self.assertIs(caught.exception,first)
        self.assertEqual(state['primary']['exception_type'],'OSError')
        self.assertEqual(state['secondary'][0]['exception_type'],'RuntimeError')
        self.assertEqual(state['secondary'][0]['phase'],'directory-close')

    def test_diagnostic_construction_failure_never_promotes_secondary_to_primary(self):
        state=p.failure_state();first=ValueError('private first');second=RuntimeError('private second')
        with patch.object(p,'_remember_failure',side_effect=MemoryError('private diagnostic')):
            p.remember_failure(state,first)
        p.remember_failure(state,second)
        self.assertIs(state['_primary_error'],first);self.assertIsNone(state['primary'])
        self.assertTrue(state['_recording_failed'])
        self.assertEqual(state['secondary'][0]['exception_type'],'RuntimeError')

    def test_consumer_failure_closes_same_census_before_failure_publication(self):
        scope,one,two=self.fixture()
        for rows in scope['profiles'].values():rows.pop()
        state=p.failure_state();events=[]
        def iterator(directory,limit):
            try:yield directory/'synthetic'
            finally:
                events.append('same-frame-close');state['phase']='directory-close'
                raise RuntimeError('private directory cleanup')
        with patch.object(p,'MAX_NAMES',0),self.assertRaises(ValueError):
            p.collect(scope,self.reader({one:b'x=1\n',two:b'x=2\n'}),iterator,diagnostics=state)
        self.assertEqual(events,['same-frame-close'])
        self.assertEqual(state['primary']['phase'],'directory-census')
        self.assertEqual(state['secondary'][0]['phase'],'directory-close')
