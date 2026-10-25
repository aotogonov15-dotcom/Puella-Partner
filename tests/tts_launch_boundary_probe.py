"""Cold, guarded console boundary probe. Synthetic bytes/paths only."""
from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import json
import atexit
import os
from pathlib import Path
import subprocess
import sys
import time

SENTINEL = b'SYNTHETIC_PRIVATE_BOUNDARY_SENTINEL'
CHILD = b'SYNTHETIC_PRIVATE_CHILD_BOUNDARY'


def emit(payload=SENTINEL):
    kernel=c.WinDLL('kernel32',use_last_error=True)
    kernel.GetStdHandle.argtypes=[w.DWORD];kernel.GetStdHandle.restype=w.HANDLE
    kernel.WriteFile.argtypes=[w.HANDLE,w.LPCVOID,w.DWORD,c.POINTER(w.DWORD),w.LPVOID]
    kernel.WriteFile.restype=w.BOOL
    for fd,key in ((1,0xfffffff5),(2,0xfffffff4)):
        os.write(fd,payload)
        count=w.DWORD()
        if not kernel.WriteFile(kernel.GetStdHandle(key),payload,len(payload),c.byref(count),None):
            raise RuntimeError('fixed native write failed')
        if count.value!=len(payload):raise RuntimeError('fixed native short write')


def run(mode,directory):
    if mode=='inherited':emit(CHILD);return 0
    if mode not in {'success','shutdown','cli_shutdown','import_error','partial','timeout','return_error','unknown','capture_unknown','setup_unknown'}:
        raise ValueError('fixed case required')
    if not(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):raise ValueError('cold required')
    fixture=Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])
    if not directory.is_relative_to(fixture):raise ValueError('fixture required')
    directory.mkdir()
    from app.smoke import tts_first_trial_coordinator as module
    from app.services import emergency_files
    from app.services.fresh_private_directory import _hold_unknown
    if any(k in sys.modules for k in ('PySide6','shiboken6','app.services.conversation_store')):
        raise RuntimeError('privacy/coordinator import was not cold')
    launch_dir=directory/'launch'
    events=[]
    console=os.fdopen(os.dup(1),'wb',buffering=0)
    class FixtureAbort(BaseException):pass
    def held():
        # Synthetic UNKNOWN remains blocked until the test controller ends the
        # fixture. Never a production permission to release UNKNOWN ownership.
        (directory/'unknown-ready').write_bytes(b'fixture')
        while not(directory/'end-fixture').exists():time.sleep(.01)
        raise FixtureAbort()
    if mode in {'unknown','capture_unknown','setup_unknown'}:
        from app.services import fresh_private_directory
        fresh_private_directory._hold_unknown=held
    class Bindings(module.NativeBindings):
        @contextmanager
        def launch_directory(self,path):
            path.mkdir()  # explicit synthetic privacy; no real SID/ACL
            emit()  # bootstrap before private log is safely suppressed
            try:yield path
            finally:
                emit();events.append('outer_custody_return')
                if mode in {'unknown','capture_unknown'}:
                    if mode=='unknown':
                        held()
                if mode=='return_error':raise OSError('synthetic private exception')
        @contextmanager
        def private_recipe(self,path):
            emit();yield {'synthetic':True}
            emit();events.append('recipe_return')
    def product(recipe,binding):
        emit()
        if mode=='import_error':
            class RefuseFirstQt:
                def find_spec(self,fullname,path=None,target=None):
                    if fullname=='PySide6.QtCore':
                        emit()  # failure inside the first dependency import
                        raise ImportError('synthetic private import exception')
            sys.meta_path.insert(0,RefuseFirstQt())
        from PySide6.QtCore import qVersion
        if not qVersion():raise ValueError('Qt positive control')
        emit();events.append('qt_first_import')
        if mode in {'shutdown','cli_shutdown'}:
            def shutdown():
                emit()
                (directory/'shutdown-observed').write_bytes(b'callback completed')
            atexit.register(shutdown)
        if mode=='partial':raise OSError('synthetic private exception')
        child=subprocess.run([sys.executable,'-B',str(Path(__file__)),'inherited',str(directory)])
        if child.returncode!=0:raise ValueError('guarded child failed')
        events.append('child_return')
        if mode=='timeout':raise TimeoutError('synthetic private exception')
        return dict(status='SUCCEEDED',physical_return=True,resealed=True)
    module.coordinate=product  # boundary-only; actual product path tested separately
    close=os.close
    windll=c.WinDLL
    if mode=='setup_unknown':
        from types import SimpleNamespace
        count=[0]
        def loader(name,*a,**k):
            real=windll(name,*a,**k)
            if name!='kernel32':return real
            def setting(*args):
                count[0]+=1
                return False if count[0]==2 else real.SetStdHandle(*args)
            return SimpleNamespace(GetStdHandle=real.GetStdHandle,SetStdHandle=setting)
        c.WinDLL=loader
    if mode=='capture_unknown':
        failed=[False]
        def loss(fd):
            if not failed[0]:
                failed[0]=True
                raise OSError('synthetic close unknown')
            close(fd)
        module.os.close=loss  # capture retains same stream/descriptors indefinitely
    try:
        try:
            if mode=='cli_shutdown':
                import importlib.util
                entry_path=Path(__file__).resolve().parents[1]/'scripts/run_real_tts_first_trial.py'
                spec=importlib.util.spec_from_file_location('actual_cli_boundary_probe',entry_path)
                entry=importlib.util.module_from_spec(spec);spec.loader.exec_module(entry)
                original_launch=module.launch;argv=sys.argv;recorded=[]
                def bound(path,confirm,publish,*,permanent=False):
                    if permanent is not True:raise ValueError('CLI did not keep shutdown protection')
                    result=original_launch(path,confirm,publish,bindings_type=Bindings,permanent=True)
                    recorded.append(result);return result
                module.launch=bound;sys.argv=[str(entry_path),str(launch_dir)]
                try:code=entry.main()
                finally:module.launch=original_launch;sys.argv=argv
                if code!=0 or not recorded:raise ValueError('CLI failed')
                result=recorded[0]
            else:
                result=module.launch(launch_dir,lambda _:True,lambda _:None,bindings_type=Bindings,
                                     permanent=mode=='shutdown')
        except FixtureAbort:console.close();return 2
    finally:module.os.close=close;c.WinDLL=windll
    raw=(launch_dir/'parent-runtime.private.log').read_bytes()
    if SENTINEL not in raw:raise ValueError('private positive control missing')
    if 'child_return'in events and CHILD not in raw:raise ValueError('private child positive control missing')
    facts=dict(result=result,private_recorded=True,qt_imported='qt_first_import'in events,
               child_returned='child_return'in events,outer_custody_returned='outer_custody_return'in events,
               real_sid_acl_gpu_model=0)
    (directory/'facts.json').write_text(json.dumps(facts))
    kernel=c.WinDLL('kernel32',use_last_error=True)
    kernel.GetStdHandle.restype=w.HANDLE
    kernel.WriteFile.argtypes=[w.HANDLE,w.LPCVOID,w.DWORD,c.POINTER(w.DWORD),w.LPVOID]
    public=b'PUBLIC_NATIVE_WITNESS\n';count=w.DWORD()
    import msvcrt
    target=msvcrt.get_osfhandle(console.fileno()) if mode in {'shutdown','cli_shutdown'} else kernel.GetStdHandle(0xfffffff5)
    if not kernel.WriteFile(target,public,len(public),c.byref(count),None):
        raise ValueError('native stdout restoration failed')
    console.write(b'PUBLIC_FINAL_WITNESS\n');console.close()
    return 0


if __name__=='__main__':raise SystemExit(run(sys.argv[1],Path(sys.argv[2])))
