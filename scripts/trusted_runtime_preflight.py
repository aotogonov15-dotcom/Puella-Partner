"""Explicit future public FILE observation. Importing this module does no I/O.

Candidate facts are not a schema6 record or launch authority. No ML import,
candidate DLL load, version/export call, environment discovery or asset copy.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sys
import time

REPO=Path('C:/onseiAi/Puella-Partner')
PYTHON=Path('C:/Users/aotog/AppData/Roaming/uv/python/cpython-3.10.20-windows-x86_64-none/python.exe')
SITE=Path('C:/onseiAi/Irodori-TTS-cuda-demo/Lib/site-packages')
UPSTREAM=Path('C:/onseiAi/Irodori-TTS/irodori_tts')
FFMPEG=Path('C:/onseiAi/Puella-Smoke/dependencies/ffmpeg/btbn-n8.1.3-18-20261015-lgpl-shared/extracted/ffmpeg-n8.1.3-18-g46d899d7a0-win64-lgpl-shared-8.1/bin')
ROOTS=(PYTHON.parent,SITE,UPSTREAM,FFMPEG,REPO/'app',REPO/'scripts')
OS_FILES=tuple(Path('C:/Windows/System32')/name for name in
               ('kernel32.dll','kernelbase.dll','ntdll.dll','ucrtbase.dll','nvcuda.dll'))
PUBLIC_CA=(SITE/'certifi/cacert.pem',SITE/'grpc/_cython/_credentials/roots.pem')
BOOTSTRAP=tuple(REPO/name for name in (
    'scripts/trusted_runtime_preflight.py','scripts/native_test_guard.py','scripts/observe_worker_verification.py',
    'app/__init__.py','app/smoke/__init__.py','app/services/__init__.py',
    'app/smoke/stage_b_process.py','app/smoke/stage_b_dependencies.py','app/smoke/paths.py',
    'app/smoke/stage_b.py','app/smoke/stage_b_assets.py','app/smoke/stage_b_diagnostics.py','app/smoke/stage_b_pins.json',
    'app/smoke/tts_source_pin.py','app/smoke/tts_runtime_dependencies.py','app/smoke/tts_runtime_trust.py',
    'app/smoke/tts_dependency_audit.py','app/smoke/native_release.py','app/services/fresh_private_directory.py'))
OUTPUT=REPO/'outputs/trusted-runtime-preflight-01'
PLAN=REPO/'outputs/trusted-runtime-preflight-plan01/scope.json'
MAX_FILES=30000
MAX_FILE_BYTES=2*1024**3
MAX_TOTAL_BYTES=32*1024**3
MAX_NAMES=150000
MAX_SITES=2000000
MAX_RESULT=512*1024**2
TIMEOUT=900
BOUNDED_PLAN=REPO/'outputs/final-runtime-preflight-plan01/scope.json'
BOUNDED_OUTPUT=REPO/'outputs/public-runtime-bounded-01'
RESTRICTED_PLAN=REPO/'outputs/restricted-runtime-preflight-plan02/scope.json'
RESTRICTED_OUTPUT=REPO/'outputs/public-runtime-bounded-02'


def require(value):
    if not value:raise ValueError('public preflight refused')


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False).encode()


def failure_state():
    # Freeze the existing body-free type vocabulary before the guard/collection.
    from app.smoke.stage_b_diagnostics import TYPES,GuardRefusal
    return dict(phase='startup',target_kind='none',target_index=None,processed_files=0,
                bytes_hashed=0,bytes_read=0,primary=None,secondary=[],_seen=set(),
                _types={**TYPES,SyntaxError:'SyntaxError',RecursionError:'RecursionError',
                        GuardRefusal:'GuardRefusal'},_primary_error=None,_recording_failed=False)


def remember_failure(state,error):
    """Keep the first exception before __exit__/finished/publication can fail.
    Only fixed code identifiers, line numbers and counters are serialized.
    The live exception remains local to this existing child call, never a pin
    or a resource owner. No exception message, source text, path or locals.
    """
    if state['_primary_error'] is None:state['_primary_error']=error
    try:_remember_failure(state,error)
    except BaseException:
        state['_recording_failed']=True  # Diagnostic failure cannot replace the original.


def _remember_failure(state,error):
    if id(error) in state['_seen'] or (error is not state['_primary_error'] and len(state['secondary'])>=8):return
    state['_seen'].add(id(error))
    sources={str(Path(__file__)):'collector',
        str(REPO/'app/smoke/tts_runtime_dependencies.py'):'pe_parser',
        str(REPO/'app/smoke/tts_dependency_audit.py'):'source_parser',
        str(REPO/'app/smoke/stage_b_dependencies.py'):'file_reader',
        str(REPO/'app/services/fresh_private_directory.py'):'file_cleanup'}
    source,line='UNKNOWN',0
    tb=BaseException.__traceback__.__get__(error)
    while tb is not None:
        if tb.tb_frame.f_code.co_filename in sources:
            source,line=sources[tb.tb_frame.f_code.co_filename],tb.tb_lineno
        tb=tb.tb_next
    fact={key:state[key] for key in ('phase','target_kind','target_index','processed_files','bytes_hashed','bytes_read')}
    cls=type(error)
    kind=state['_types'].get(cls,'OTHER')
    if kind=='OTHER':
        kind={('app.smoke.paths','IsolationError'):'IsolationError',('struct','error'):'struct.error'}.get(
            (type.__getattribute__(cls,'__module__'),type.__getattribute__(cls,'__name__')),'OTHER')
    fact.update(exception_type=kind,source=source,source_line=line)
    if error is state['_primary_error']:
        state['primary']=fact
    elif len(state['secondary'])<8:state['secondary'].append(fact)


def write_failure(state):
    raw=canonical(dict(status='STOP_NO_RETRY',diagnostics_version=1,
                       primary=state['primary'],secondary=state['secondary'],
                       diagnostics_unavailable=state['_recording_failed']))
    # Exclusive, single attempt. A failed/partial diagnostic is not success and
    # never justifies replacing Evidence or retrying the collector.
    with (OUTPUT/'failed.json').open('xb') as stream:
        require(stream.write(raw)==len(raw));stream.flush();os.fsync(stream.fileno())


def public_path(raw):
    from app.smoke.tts_source_pin import lexical_path
    path=lexical_path(raw)
    require(path in OS_FILES or any(path.is_relative_to(root) for root in ROOTS))
    require(not any(part.lower() in {'.git'} or part.lower().startswith('.env') for part in path.parts))
    # transformers/models and Partner app/models contain public SOURCE, not
    # model assets. Upstream's private asset roots are outside iro­dori_tts.
    if path.is_relative_to(UPSTREAM):
        require(path.relative_to(UPSTREAM).parts[0].lower() not in
                {'models','reference','references','assets','outputs'})
    require(path in PUBLIC_CA or path.suffix.lower() not in
            {'.pt','.pth','.ckpt','.safetensors','.wav','.mp3','.flac','.pem','.key'})
    return path


def validate_scope(raw,sha256):
    require(type(raw) is bytes and len(raw)<=16*1024**2 and hashlib.sha256(raw).hexdigest()==sha256)
    scope=json.loads(raw)
    bounded=scope.get('version')=='bounded-public-runtime-preflight-v2'
    require(canonical(scope)==raw and set(scope)=={'version','provenance','profiles'}|({'census_directories'} if bounded else set()))
    require((bounded or scope['version']=='public-runtime-preflight-v1') and set(scope['profiles'])=={'parent','worker'})
    union=set()
    for profile,rows in scope['profiles'].items():
        require(type(rows) is list and rows and len(rows)<=MAX_FILES)
        paths=[]
        for row in rows:
            require(type(row) is dict and set(row)=={'path','reason'})
            require(type(row['reason']) is str and row['reason'].strip())
            paths.append(public_path(row['path']))
        require(len(paths)==len(set(paths)))
        union.update(paths)
    require(len(union)<=MAX_FILES and PYTHON in union)
    require(set(BOOTSTRAP)<=union)
    require(not any(Path(row['path']).is_relative_to(SITE/'PySide6') or
                    Path(row['path']).is_relative_to(SITE/'shiboken6') for row in scope['profiles']['worker']))
    if bounded:
        selected=[Path(r['path']) for rows in scope['profiles'].values() for r in rows]
        expected={p.parent for p in selected if p not in OS_FILES and
                  (p.suffix.lower() in {'.exe','.dll','.pyd'} or p.name=='METADATA')}
        census=scope['census_directories']
        require(type(census) is list and len(census)==len(set(census))
                and {public_path(p) for p in census}==expected
                and not any(Path(p).is_relative_to(Path('C:/Windows')) for p in census))
    return scope


def scope_directories(scope,paths):
    if scope.get('version')=='bounded-public-runtime-preflight-v2':
        return {Path(p) for p in scope['census_directories'] if any(Path(p)==path.parent for path in paths)}
    return directories(paths)


def directories(paths):
    result=set()
    for path in paths:
        if path in OS_FILES:continue  # Never enumerate System32 or DriverStore.
        root=next(root for root in ROOTS if path.is_relative_to(root))
        current=path.parent
        while current==root or current.is_relative_to(root):
            result.add(current)
            if current==root:break
            current=current.parent
    return result


def collect(scope,read_file,list_names,*,clock=time.monotonic,diagnostics=None):
    """Injected readers enable pure tests. Each production reader borrows one
    existing retained HANDLE, hashes and parses it, and rechecks before return.
    Snapshots across different files are not claimed to be simultaneous leases.
    """
    state=failure_state() if diagnostics is None else diagnostics
    state['phase']='parser-import'
    from app.smoke.tts_runtime_dependencies import inspect_pe
    from app.smoke.tts_dependency_audit import inspect_python
    start=clock();total=0;read_bytes=0;sites=0;facts={};names=[];pe_reads=0;pe_bytes=0
    paths=sorted({public_path(row['path']) for rows in scope['profiles'].values() for row in rows})
    require(len(paths)<=MAX_FILES)
    def deadline():require(clock()-start<TIMEOUT)
    for target_index,path in enumerate(paths,1):
        state.update(phase='file-open',target_kind='file',target_index=target_index)
        deadline()
        try:
            with read_file(path) as (before,raw_read,recheck):
                try:
                    state['phase']='file-identity'
                    from app.smoke.tts_runtime_trust import _snapshot
                    before=_snapshot(before)
                    require(len(before)==5 and type(before[2]) is int and 0<=before[2]<=MAX_FILE_BYTES)
                    total+=before[2];require(total<=MAX_TOTAL_BYTES)
                    def read_at(offset,size):
                        nonlocal read_bytes
                        deadline();require(type(size) is int and size>=0 and read_bytes+size<=MAX_TOTAL_BYTES)
                        read_bytes+=size
                        block=raw_read(offset,size);require(type(block) is bytes and len(block)==size)
                        state['bytes_read']+=size
                        return block
                    state['phase']='file-hash'
                    digest=hashlib.sha256()
                    for offset in range(0,before[2],1024**2):
                        deadline();size=min(1024**2,before[2]-offset)
                        block=read_at(offset,size);digest.update(block);state['bytes_hashed']+=size
                    row=dict(path=str(path),size=before[2],sha256=digest.hexdigest(),identity=list(before),
                             native_file_version='UNKNOWN_NOT_PARSED')
                    if path.suffix.lower() in {'.exe','.dll','.pyd'}:
                        state['phase']='pe-analysis'
                        def pe_read(offset,size):
                            nonlocal pe_reads,pe_bytes
                            deadline();pe_reads+=1;pe_bytes+=size
                            require(pe_reads<=250000 and pe_bytes<=128*1024**2)
                            return read_at(offset,size)
                        pe=inspect_pe(pe_read,before[2]);row['pe']=dict(edges=pe.edges,symbols=pe.symbols)
                    elif path.suffix.lower() in {'.py','.pyi'} and scope.get('version')!='bounded-public-runtime-preflight-v2':
                        state['phase']='source-analysis'
                        require(before[2]<=4*1024**2)
                        source=inspect_python(read_at(0,before[2]))
                        sites+=len(source.sites);require(sites<=MAX_SITES)
                        row['source_sites']=[dict(site=i,line=s.line,kind=s.kind,target=s.target,deferred=s.deferred)
                                             for i,s in enumerate(source.sites)]
                    elif path.name=='METADATA':
                        state['phase']='metadata-analysis'
                        require(before[2]<=4*1024**2)
                        headers=read_at(0,before[2]).decode('utf-8').split('\n\n',1)[0].splitlines()
                        row['package']={key:[v[len(key)+2:] for v in headers if v.startswith(key+': ')]
                                        for key in ('Name','Version')}
                    state['phase']='file-recheck';recheck()
                except BaseException as error:
                    remember_failure(state,error)
                    raise
                finally:state['phase']='file-close'
        except BaseException as error:
            remember_failure(state,error)
            raise state['_primary_error']
        facts[path]=row;state['processed_files']+=1
    for target_index,directory in enumerate(sorted(scope_directories(scope,paths)),1):
        state.update(phase='directory-census',target_kind='directory',target_index=target_index)
        deadline()
        iterator=iter(list_names(directory,MAX_NAMES-len(names)))
        iteration_failed=False
        observed_native=set()
        try:
            for name in iterator:
                deadline();require(len(names)<MAX_NAMES)
                names.append(str(name))  # Names/metadata only. Never follow new directories.
                if scope.get('version')=='bounded-public-runtime-preflight-v2' and Path(name).suffix.lower() in {'.dll','.pyd','.exe'}:
                    observed_native.add(Path(name))
                    require(Path(name) in facts)  # No automatic acquisition of a new native name.
            if scope.get('version')=='bounded-public-runtime-preflight-v2':
                expected_native={p for p in paths if p.parent==directory and p.suffix.lower() in {'.dll','.pyd','.exe'}}
                require(observed_native==expected_native)
        except BaseException as error:
            iteration_failed=True;remember_failure(state,error)
            raise state['_primary_error']
        finally:
            close=getattr(iterator,'close',None)
            if close is not None:
                try:close()  # Finish the SAME census frame before publishing failure.
                except BaseException as error:
                    remember_failure(state,error)
                    if not iteration_failed:raise state['_primary_error']
    state.update(phase='profile-assembly',target_kind='none',target_index=None)
    profiles={}
    for profile,rows in scope['profiles'].items():
        selected=[facts[Path(row['path'])] for row in rows]
        bindings={}
        for row in selected:
            p=Path(row['path'])
            if p.suffix.lower()=='.dll':bindings.setdefault(p.name.lower(),[]).append(str(p))
        profiles[profile]=dict(files=selected,dll_candidates=bindings,
            duplicate_basenames={name:values for name,values in bindings.items() if len(values)>1},
            census_directories=sorted(str(p) for p in scope_directories(scope,[Path(row['path']) for row in rows])))
    return dict(kind='UNREVIEWED_BOUNDED_RUNTIME_CANDIDATE' if scope.get('version')=='bounded-public-runtime-preflight-v2'
                else 'UNREVIEWED_PUBLIC_RUNTIME_CANDIDATE',profiles=profiles,census_names=names,
        unlisted_names=sorted(set(names)-{str(v) for v in paths}-{str(v) for v in scope_directories(scope,paths)}),
        bytes_hashed=total,bytes_read=read_bytes,admission='BLOCKED_PENDING_SCOPE_AND_TRUST_REVIEW',
        candidate_dll_loads=0,ml_imports=0,real_tts='NO_GO',windows_loader_context='UNKNOWN',
        gpu='UNKNOWN_NOT_QUERIED',driver='UNKNOWN_NOT_QUERIED',trust_record_created=False)


@contextmanager
def native_reader(path,*,diagnostics=None):
    import ctypes
    from app.smoke.stage_b_dependencies import _retained,_snapshot,dependency_path
    path=dependency_path(public_path(str(path)))
    buffer=ctypes.create_string_buffer(1024**2)
    try:
        with _retained(path,buffer) as (handle,reader):
            try:
                before=_snapshot(handle,reader,path)
                def recheck():require(_snapshot(handle,reader,path)==before)
                def read_at(offset,size):
                    recheck();data=reader.read_at(offset,size);require(len(data)==size);recheck();return data
                yield before,read_at,recheck
                recheck()
            except BaseException as error:
                if diagnostics is not None:remember_failure(diagnostics,error)
                raise
            finally:
                if diagnostics is not None:diagnostics['phase']='file-close'
    except BaseException as error:
        if diagnostics is not None:
            remember_failure(diagnostics,error)
            raise diagnostics['_primary_error']
        raise


def names(directory,limit,*,diagnostics=None):
    import stat
    from app.smoke.paths import check_path
    check_path(directory)
    try:
        with os.scandir(directory) as entries:
            try:
                count=0
                for entry in entries:
                    require(count<limit);count+=1
                    info=entry.stat(follow_symlinks=False)
                    require(not stat.S_ISLNK(info.st_mode) and not getattr(info,'st_file_attributes',0)&0x400)
                    require(stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                    yield Path(entry.path)
            except GeneratorExit:raise  # Iterator close is not a first processing failure.
            except BaseException as error:
                if diagnostics is not None:remember_failure(diagnostics,error)
                raise
            finally:
                if diagnostics is not None:diagnostics['phase']='directory-close'
    except GeneratorExit:raise
    except BaseException as error:
        if diagnostics is not None:
            remember_failure(diagnostics,error)
            raise diagnostics['_primary_error']
        raise


def public_guard_type(scope):
    """Existing guard plus exact public read set; constructing a type does no I/O."""
    from scripts.native_test_guard import NativeTestGuard
    allowed={public_path(row['path']) for rows in scope['profiles'].values() for row in rows}
    class PublicGuard(NativeTestGuard):
        def audit(self,event,args):
            if event=='open' and isinstance(args[0],(str,bytes)) and os.fsdecode(args[0]).lower()!=os.devnull:
                p=self.path(args[0])
                if not (self.writable(p) or p in allowed):self.deny('public-read-outside-scope')
            if event in {'subprocess.Popen','_winapi.CreateProcess','os.putenv','os.unsetenv','os.add_dll_directory'}:
                self.deny('public-effect')
            super().audit(event,args)
        def install(self):
            require('ctypes' not in sys.modules)
            sys.addaudithook(self.audit)
            self.record('ready',candidate_loads=0)
    return PublicGuard


def observe(scope,sha256,*,diagnostics=None):
    state=failure_state() if diagnostics is None else diagnostics
    state['phase']='guard-install'
    guard=public_guard_type(scope)(OUTPUT);guard.install()
    primary_failed=False
    try:
        result=collect(scope,lambda path:native_reader(path,diagnostics=state),
                       lambda path,limit:names(path,limit,diagnostics=state),diagnostics=state)
        state.update(phase='result-metadata',target_kind='none',target_index=None)
        result.update(python_version=sys.version,os_build=list(sys.getwindowsversion()[:5]),scope_sha256=sha256)
        require(not guard.violations)
        state['phase']='result-encoding'
        raw=canonical(result)
        require(len(raw)<=MAX_RESULT)
        state['phase']='candidate-write'
        with (OUTPUT/'candidate.json').open('xb') as stream:
            try:stream.write(raw);stream.flush();os.fsync(stream.fileno())
            except BaseException as error:
                remember_failure(state,error)
                raise
        state['phase']='completed-write'
        with (OUTPUT/'completed.json').open('xb') as stream:
            try:
                stream.write(canonical(dict(status='ACQUIRED_CANDIDATE_ONLY',scope_sha256=sha256,
                    candidate_sha256=hashlib.sha256(raw).hexdigest())))
            except BaseException as error:
                remember_failure(state,error)
                raise
        return 0
    except BaseException as error:
        primary_failed=True;remember_failure(state,error)
        raise state['_primary_error']
    finally:
        state.update(phase='guard-finish',target_kind='none',target_index=None)
        try:guard.record('finished',violations=len(guard.violations))
        except BaseException as error:
            remember_failure(state,error)
            if not primary_failed:raise


def run_observation(scope,sha256):
    """Existing internal-read failure boundary, no new execution entry/owner."""
    state=failure_state()
    try:return observe(scope,sha256,diagnostics=state)
    except BaseException as error:
        remember_failure(state,error)
        try:
            state.update(phase='diagnostic-save',target_kind='none',target_index=None)
            write_failure(state)
        except BaseException as diagnostic_error:
            remember_failure(state,diagnostic_error)  # no retry/replace/fallback file
        raise state['_primary_error']


def main(argv=None):
    """No default execution. The future wrapper supplies the reviewed digest.
    No environment mutation: clean child environment is supplied by the parent.
    """
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('--execute-public-preflight',action='store_true')
    parser.add_argument('--scope-sha256')
    parser.add_argument('--internal-read')
    parser.add_argument('--execute-bounded-preflight',action='store_true')
    parser.add_argument('--internal-bounded-read')
    parser.add_argument('--internal-bounded02-read')
    args=parser.parse_args(argv)
    require(__name__=='__main__' and sum((args.execute_public_preflight,bool(args.internal_read),
                args.execute_bounded_preflight,bool(args.internal_bounded_read),bool(args.internal_bounded02_read)))==1)
    bounded=args.execute_bounded_preflight or bool(args.internal_bounded_read) or bool(args.internal_bounded02_read)
    if bounded:
        global PLAN,OUTPUT,MAX_FILES,MAX_TOTAL_BYTES,MAX_NAMES,MAX_RESULT
        PLAN,OUTPUT=BOUNDED_PLAN,BOUNDED_OUTPUT
        MAX_FILES,MAX_TOTAL_BYTES,MAX_NAMES,MAX_RESULT=15000,16*1024**3,60000,128*1024**2
        if args.internal_bounded02_read:
            PLAN,OUTPUT=RESTRICTED_PLAN,RESTRICTED_OUTPUT
    require(os.name=='nt' and sys.version_info[:2]==(3,10) and Path(sys.executable)==PYTHON
            and sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode)
    require(Path.cwd()==REPO)
    # The wrapper checks ancestry, source hashes, non-admin token, repository
    # and fixed interpreter before this explicit entry. No API accepts new roots.
    raw=PLAN.read_bytes();scope=validate_scope(raw,args.scope_sha256)
    require((scope['version']=='bounded-public-runtime-preflight-v2')==bool(bounded))
    internal=(args.internal_bounded02_read or args.internal_bounded_read) if bounded else args.internal_read
    if internal:
        invocation=json.loads((OUTPUT/'started.json').read_bytes())
        require(invocation['nonce']==internal and invocation['parent']==os.getppid()
                and invocation['scope_sha256']==args.scope_sha256)
        with (OUTPUT/'claimed.json').open('xb') as stream:stream.write(canonical(dict(pid=os.getpid())))
        return run_observation(scope,args.scope_sha256)
    return run_host(scope,args.scope_sha256)


def run_bounded02(scope_sha256):
    """Called only by the pinned 02 launcher after its independent PRE checks.
    No new public CLI/owner; the existing host launches one existing reader.
    """
    global PLAN,OUTPUT,MAX_FILES,MAX_TOTAL_BYTES,MAX_NAMES,MAX_RESULT
    PLAN,OUTPUT=RESTRICTED_PLAN,RESTRICTED_OUTPUT
    MAX_FILES,MAX_TOTAL_BYTES,MAX_NAMES,MAX_RESULT=15000,16*1024**3,60000,128*1024**2
    require(os.name=='nt' and sys.version_info[:2]==(3,10) and Path(sys.executable)==PYTHON
            and sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode and Path.cwd()==REPO)
    scope=validate_scope(PLAN.read_bytes(),scope_sha256)
    require(scope['version']=='bounded-public-runtime-preflight-v2' and OUTPUT.is_dir())
    return run_host(scope,scope_sha256,claimed=True,restricted=True)


def run_host(scope,scope_sha256,*,claimed=False,restricted=False):
    if not claimed:
        require(not OUTPUT.exists())
        OUTPUT.mkdir()
    fixture=OUTPUT/'fixtures';fixture.mkdir()
    for name in ('home','tmp'):(fixture/name).mkdir()
    import uuid
    nonce=uuid.uuid4().hex
    with (OUTPUT/'started.json').open('xb') as stream:
        stream.write(canonical(dict(scope_sha256=scope_sha256,status='INCOMPLETE',nonce=nonce,parent=os.getpid())))
    env=dict(SystemRoot='C:\\Windows',WINDIR='C:\\Windows',PATH='C:\\Windows\\System32',
        HOME=str(fixture/'home'),USERPROFILE=str(fixture/'home'),TEMP=str(fixture/'tmp'),TMP=str(fixture/'tmp'),
        PUELLA_NATIVE_TEST_ROOT=str(OUTPUT),PUELLA_NATIVE_FIXTURE_ROOT=str(fixture))
    from scripts.observe_worker_verification import VerificationHost
    host=VerificationHost()
    result=host.run([str(PYTHON),'-I','-S','-B',str(Path(__file__)),
        '--scope-sha256',scope_sha256,'--internal-bounded02-read' if restricted else
        ('--internal-bounded-read' if scope['version']=='bounded-public-runtime-preflight-v2' else '--internal-read'),nonce],REPO,env,timeout=TIMEOUT)
    with (OUTPUT/'host.json').open('xb') as stream:stream.write(canonical(result))
    with (OUTPUT/'host-events.json').open('xb') as stream:stream.write(canonical(host.events))
    require(result['status']=='exited' and result['exit_code']==0 and result['physical_return'] is True
            and result['job_active']==0 and result['host_error'] is False and result['observation_errors']==0)
    require((OUTPUT/'completed.json').is_file() and not (OUTPUT/'failed.json').exists())
    return 0


if __name__=='__main__':
    from importlib.machinery import PathFinder,SourceFileLoader
    class SourceOnly(SourceFileLoader):
        def get_code(self,fullname):return self.source_to_code(self.get_data(self.path),self.path)
    class Finder:
        def find_spec(self,fullname,path=None,target=None):
            spec=PathFinder.find_spec(fullname,path,target)
            if spec is not None and isinstance(spec.loader,SourceFileLoader):
                spec.loader=SourceOnly(fullname,spec.origin)
            return spec
    sys.meta_path.insert(0,Finder())
    sys.path.insert(0,str(REPO))
    raise SystemExit(main())
