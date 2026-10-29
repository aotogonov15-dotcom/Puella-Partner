"""Unexecuted Windows adapter for one separately approved SQLite observation.

All native imports/calls are inside explicit functions. Offline tests replace
native operations, including helper protocol probes. No native loader execution
or GPU/SQLite exports in those tests.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from contextlib import ExitStack
from itertools import islice

from sqlite_observer_contract import (PYTHON_PATH, SQLITE_PATH, CANONICAL_PYTHON_ROOT,
    EVIDENCE_ROOT, FIXTURE_ROOT, FilePin, require_pin_matches)
from sqlite_loader_observer import (Images, ImageFact, ModuleReferences, StartupCheckpoint,
    require_startup_ack, canonical, require, join)


def measure(root):
    """Future separately approved file observation, not a loader invocation.

    No reference is loaded or version/export called. Candidate values must be
    reviewed outside this process; they never become an execute manifest here.
    """
    import ctypes as c
    from app.smoke.stage_b_dependencies import _retained,_snapshot
    from app.smoke.tts_runtime_dependencies import inspect_pe
    pins={}; dependencies=None
    buffer=c.create_string_buffer(1024*1024)
    for name,path in (('python',Path(PYTHON_PATH)),('sqlite',Path(SQLITE_PATH))):
        with _retained(path,buffer) as (handle,reader):
            before=_snapshot(handle,reader,path)
            require(0<before[2]<=32*1024*1024,'public pin file bound exceeded')
            value=hashlib.sha256()
            for off in range(0,before[2],1024*1024):
                data=reader.read_at(off,min(1024*1024,before[2]-off))
                require(len(data)==min(1024*1024,before[2]-off),'pin short read')
                value.update(data)
            if name=='sqlite':
                facts=inspect_pe(reader.read_at,before[2]); dependencies=facts.edges
            require(_snapshot(handle,reader,path)==before,'public pin changed during observation')
            pins[name]=dict(path=path.as_posix(),size=before[2],sha256=value.hexdigest(),identity=list(before[:2]))
    result=dict(kind='UNREVIEWED_PUBLIC_PIN_CANDIDATE',pins=pins,sqlite_dependencies=dependencies,
                sqlite_version='UNKNOWN_NOT_EXECUTED',sqlite_load_requests=0,real_tts='NO_GO',windows_loader_context='UNKNOWN')
    with (root/'candidate.json').open('xb') as out: out.write(canonical(result))
    return 0


def helper(contract, nonce=None):
    import ctypes as c
    from ctypes import wintypes as w
    from app.smoke.native_release import Release, capture_release
    k=c.WinDLL('kernel32',use_last_error=True)
    k.GetModuleHandleW.argtypes=[w.LPCWSTR]; k.GetModuleHandleW.restype=w.HMODULE
    require(not k.GetModuleHandleW('sqlite3.dll'),'sqlite3 already loaded; borrowed module is never freed')
    k.LoadLibraryExW.argtypes=[w.LPCWSTR,w.HANDLE,w.DWORD]; k.LoadLibraryExW.restype=w.HMODULE
    k.FreeLibrary.argtypes=[w.HMODULE]; k.FreeLibrary.restype=w.BOOL
    capture_release(k,'FreeLibrary')
    k.IsDebuggerPresent.argtypes=[]; k.IsDebuggerPresent.restype=w.BOOL
    k.DebugBreak.argtypes=[]; k.DebugBreak.restype=None
    require(k.IsDebuggerPresent(), 'helper checkpoint requires existing debugger')
    with (Path(EVIDENCE_ROOT)/'helper.jsonl').open('x',encoding='ascii') as output:
        def record(kind,**fields):
            row=dict(kind=kind,at_ns=time.monotonic_ns(),pid=os.getpid(),session=nonce,
                thread=__import__('threading').get_native_id(),**fields)
            output.write(json.dumps(row)+'\n'); output.flush()
            return row
        refs=ModuleReferences(k.LoadLibraryExW,k.FreeLibrary,Release,record,phase=lambda:record('ready'))
        error=None
        try:
            startup=record('startup')  # flushed before stopping; no SQLite requests yet
            k.DebugBreak()  # owner validates live membership before Continue
            with (Path(EVIDENCE_ROOT)/'checkpoint.json').open('rb') as stream:
                ack=stream.read(4097)
            require(len(ack)<=4096,'checkpoint acknowledgement bound exceeded')
            require_startup_ack(startup,json.loads(ack))
            for i in range(4): refs.acquire(i)
        except BaseException as failure:
            error=failure
        finally:
            try: refs.release_all()
            except BaseException as failure: error=error or failure
            record('finished',used=refs.used,uncertain_acquire=refs.uncertain_acquire,
                   free_confirmed=all(s['value'] is None or s['operation'] is not None and
                                     s['operation'].state=='succeeded' for s in refs.refs),failed=error is not None)
        return 0 if error is None else 1


def _inspect_handle(handle, *, targeted, buffer):
    import ctypes as c
    from app.smoke.paths import _kernel32 as k
    from app.smoke.stage_b_dependencies import _snapshot, _NativeReader
    name=c.create_unicode_buffer(32768)
    length=k.GetFinalPathNameByHandleW(handle,name,len(name),0)
    require(0 < length < len(name) and name.value.startswith('\\\\?\\') and
            not name.value.startswith('\\\\?\\UNC'), 'image final path unknown')
    path=Path(name.value[4:])
    allowed = (path in targeted or path.is_relative_to(Path(CANONICAL_PYTHON_ROOT)) or
               path.parent == Path(os.environ['SystemRoot'])/'System32')
    require(allowed and path.suffix.lower() in {'.dll','.pyd','.exe'}, 'image outside fixed public scope')
    require(path.name.lower() != 'sqlite3.dll' or path in targeted, 'ambient sqlite3 image refused')
    reader=_NativeReader(k,handle,buffer,lambda:False,None)
    before=_snapshot(handle,reader,path)
    digest=None
    if path in targeted:
        require(before[2] <= 32*1024*1024,'target image bound refused')
        value=hashlib.sha256()
        for off in range(0,before[2],1024*1024):
            value.update(reader.read_at(off,min(1024*1024,before[2]-off)))
        digest=value.hexdigest()
    require(_snapshot(handle,reader,path)==before,'image HANDLE changed')
    return ImageFact(str(path),before,digest)


def _failure_summary(error):
    """Only trusted repository code locations/types; no message/args/locals."""
    repo=Path(__file__).resolve().parents[1]
    frames=[]
    trace=error.__traceback__
    visited=0
    while trace is not None and len(frames)<16 and visited<32:
        visited+=1
        path=Path(trace.tb_frame.f_code.co_filename)
        if path.is_relative_to(repo/'app') or path.is_relative_to(repo/'scripts'):
            frames.append(dict(source=path.relative_to(repo).as_posix(),
                function=trace.tb_frame.f_code.co_name,line=trace.tb_lineno))
        trace=trace.tb_next
    return dict(type=type(error).__module__+'.'+type(error).__qualname__,frames=frames)


def _known_owner_state(owner, job):
    """Copy cached Python facts only. Never query/poll/reopen an OS object."""
    mapping={} if job is None else getattr(job,'records',{})
    records=list(islice(mapping.values(),16))
    event=None if job is None else getattr(job,'_event',None)
    return dict(scope='cached-state-not-new-native-observation',
        record_count=len(mapping),records=[dict(pid=r.pid,identity_known=r.identity_known,
            creation=((r.created.dwHighDateTime<<32)|r.created.dwLowDateTime) if r.identity_known else None,
            initial_breakpoint=r.initial_breakpoint,exit_seen=r.exit_seen,exit_code=r.exit_code) for r in records],
        records_truncated=len(mapping)>16,
        event=None if event is None else dict(code=event.code,pid=event.pid,tid=event.tid,
            processed=getattr(job,'_event_processed',False),image_observed=getattr(job,'_image_observed',False)),
        last_accounting=None if job is None else getattr(job,'last_accounting',None),
        assigned=False if job is None else getattr(job,'assigned',False),
        exact_return=None if job is None else getattr(job,'return_snapshot',None),
        process_pid=None if owner.process is None else owner.process.pid)


def _publish_failure(root, name, *, error, stage, owner, job, images):
    data=dict(status='UNKNOWN',stage=stage,error=_failure_summary(error),
        known=_known_owner_state(owner,job),image_prefix=list(images.events),
        real_tts='NO_GO',windows_loader_context='UNKNOWN')
    with (root/name).open('xb') as output: output.write(canonical(data))


def _preserve_cleanup_unknown(root, publish=None):
    from app.services.fresh_private_directory import _hold_reported
    def notify(reason):
        try:
            if publish is not None: publish()
        finally:
            (root/'observer-pending.json').write_bytes(canonical(dict(status='UNKNOWN',cleanup_pending=True)))
    _hold_reported(notify, 'observer_cleanup_pending')


def _helper_reports(root):
    with (root/'helper.jsonl').open('rb') as stream:
        data=stream.read(65537)
    require(len(data)<=65536, 'helper report bound exceeded')
    return [json.loads(line) for line in data.decode('ascii').splitlines()]


def _cleanup_and_record(owner, job, checkpoint, root, *, images=None, error=None, stage=None):
    if error is not None:
        try:
            _publish_failure(root,'observer-failure.json',error=error,stage=stage,
                             owner=owner,job=job,images=images)
        except BaseException:
            pass  # Diagnostic IO cannot prevent the existing owner cleanup.
    try:
        owner.cleanup()
    except BaseException as cleanup_error:
        _preserve_cleanup_unknown(root, None if images is None else lambda:_publish_failure(root,
            'observer-cleanup-failure.json',error=cleanup_error,stage='cleanup',owner=owner,job=job,images=images))
    # FakeLoadRun clears its slots on success. Keep the existing Job object only
    # as a data reference, not a second close owner or PID-based reopen.
    (root/'process-return.json').write_bytes(canonical(dict(
        exact=None if job is None else job.return_snapshot,
        owner_cleanup_returned=True, checkpoint=checkpoint.accepted)))


def observer(contract, raw, nonce):
    import ctypes as c
    from app.smoke.stage_b_process import DiagnosticJob, _DiagnosticProcess, FakeLoadRun
    from app.smoke.tts_entry_assets import retain_items
    from app.smoke.tts_runtime_dependencies import inspect_pe, RuntimeLedger
    root,fixtures=Path(EVIDENCE_ROOT),Path(FIXTURE_ROOT)
    a,b=fixtures/'A/sqlite3.dll',fixtures/'B/sqlite3.dll'
    sources=[dict(path=p.path,kind='raw',role='dependency',size=p.size,sha256=p.sha256)
             for p in (contract.python,contract.sqlite)]
    held,pe={},{}
    with ExitStack() as stack:
        def copied(read):
            for p in (a,b): p.parent.mkdir()
            with a.open('xb') as first,b.open('xb') as second:
                for off in range(0,contract.sqlite.size,1024*1024):
                    data=read(Path(SQLITE_PATH),off,min(1024*1024,contract.sqlite.size-off))
                    first.write(data); second.write(data)
            for pin in (contract.python,contract.sqlite):
                pe[Path(pin.path)]=inspect_pe(lambda off,n,p=Path(pin.path):read(p,off,n),pin.size)
            require(pe[Path(SQLITE_PATH)].edges==contract.sqlite_dependencies,'reviewed SQLite PE dependencies differ')
        def source_facts(rows):
            held.update(rows)
            for pin in (contract.python,contract.sqlite):
                facts=held[Path(pin.path)]
                require_pin_matches(pin,FilePin(pin.path,facts[2],pin.sha256,tuple(facts[:2])))
        source_check=stack.enter_context(retain_items(sources,inspect=copied,snapshots=source_facts))
        copies=[dict(path=str(p),kind='raw',role='dependency',size=contract.sqlite.size,sha256=contract.sqlite.sha256) for p in (a,b)]
        copy_check=stack.enter_context(retain_items(copies,snapshots=lambda rows:held.update(rows)))
        require(held[a][:2]!=held[b][:2] and held[a][:2]!=held[Path(SQLITE_PATH)][:2], 'distinct copies required')
        expected={p:ImageFact(str(p),held[p],contract.python.sha256 if p==Path(PYTHON_PATH) else contract.sqlite.sha256)
                  for p in (Path(PYTHON_PATH),a,b)}
        buffer=c.create_string_buffer(1024*1024)
        images=Images(lambda handle:_inspect_handle(handle,targeted=expected,buffer=buffer),expected,clock=time.monotonic_ns)
        checkpoint=StartupCheckpoint(nonce,time.monotonic_ns)
        owner=FakeLoadRun()
        def observe(event):
            source_check(); copy_check()
            if event.code==3: base,handle=event.data.create.base,event.data.create.file
            elif event.code==6: base,handle=event.data.load.base,event.data.load.file
            else: base,handle=event.data.unload_base,None
            images.observe(code=event.code,pid=event.pid,base=base,handle=handle)
            if event.code==6 and Path(images.events[-1]['path']).name.lower()=='sqlite3.dll':
                checkpoint.before_target(owner.job.single_process_snapshot(owner.process))
        def checkpoint_stop(event):
            source_check(); copy_check()
            checkpoint.accept(_helper_reports(root),owner.job.single_process_snapshot(owner.process))
            with (root/'checkpoint.json').open('xb') as output:
                output.write(canonical(checkpoint.accepted))
        start=time.monotonic_ns()
        error=None
        job=None
        stage='job-initialize'
        try:
            job=owner.job=DiagnosticJob.__new__(DiagnosticJob)
            owner.job.__init__(image_observer=observe,checkpoint_observer=checkpoint_stop)
            owner.process=_DiagnosticProcess(owner.job.kernel)
            entry=Path(__file__).with_name('run_windows_loader_bridge.py')
            command=[PYTHON_PATH,'-I','-S','-B',str(entry),'--internal-helper',nonce]
            env=dict(os.environ)
            stage='helper-create'
            owner.process.start(command,root,env,before_create=lambda:source_check() is None and copy_check() is None)
            stage='helper-assign-resume'
            owner.job.assign_and_resume(owner.process)
            deadline=time.monotonic()+180
            stage='debug-events-and-exact-return'
            while not owner.job.physical_return(owner.process):
                require(time.monotonic()<deadline,'observer timeout')
                owner.job.pump(20)
            stage='helper-exit'
            require(owner.process.wait()==0,'helper failed')
            owner.returned_processes=tuple((r.pid,(r.created.dwHighDateTime<<32)|r.created.dwLowDateTime)
                                          for r in owner.job.records.values())
        except BaseException as failure:
            error=failure
        finally:
            _cleanup_and_record(owner,job,checkpoint,root,images=images,error=error,stage=stage)
        end=time.monotonic_ns()
        (root/'images.json').write_bytes(canonical(images.events))
        if error is not None:
            raise error
        reports=checkpoint.finish(_helper_reports(root))
        require(reports[-1]['kind']=='finished' and reports[-1]['used']==4 and not reports[-1]['failed'] and
                not reports[-1]['uncertain_acquire'] and reports[-1]['free_confirmed'],'helper return evidence incomplete')
        require(len(owner.returned_processes)==1,'unexpected process count')
        pid,created=owner.returned_processes[0]
        binding=dict(scope='worker',role='worker',session=nonce,pid=pid,process_created=created,
                     generation=1,creator=__import__('threading').get_ident(),owner='sqlite-diagnostic-job',pin_sha256=contract.manifest_sha256)
        # Explicit limited observation projection, NOT a production validated
        # runtime ledger or full bootstrap dependency inventory. No OS bools.
        projection=root/'projection.json'
        pins=((Path(PYTHON_PATH),contract.python.size,contract.python.sha256),
              (a,contract.sqlite.size,contract.sqlite.sha256),(projection,len(raw),contract.manifest_sha256))
        ledger=RuntimeLedger(frozenset({Path(PYTHON_PATH),a}),frozenset(),(('sqlite3.dll',a),),
            ('observation-projection-not-production-ledger','windows-loader-context'),
            ((Path(PYTHON_PATH),pe[Path(PYTHON_PATH)]),(a,pe[Path(SQLITE_PATH)])), 'worker',pins,projection,())
        normalized,assessment=join(ledger,{p:held[p] for p in ledger.native},binding,images.events,reports,start_ns=start,end_ns=end)
        (root/'projection.json').write_bytes(raw)
        (root/'loader-prefix.json').write_bytes(normalized)
        result=dict(status='OBSERVED_PREFIX_AND_EXPECTED_NEGATIVE',unknown=assessment.unknown,
                    process_returned=owner.returned_processes,retained_scope_return_pending=True,
                    real_tts='NO_GO',windows_loader_context='UNKNOWN')
        (root/'observer-result.json').write_bytes(canonical(result))
    # Only after both existing retained scopes have positively returned.
    with (root/'observer-return.json').open('xb') as output:
        output.write(canonical(dict(retained_scopes_returned=True,real_tts='NO_GO')))
    return 0
