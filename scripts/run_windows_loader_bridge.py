"""Explicit, fixed diagnostic only. Default invocation never starts native work.

DO NOT RUN until the operator separately approves the exact commit, complete
public runtime pins, manifest SHA and fresh paths. No TTS/source activation.
"""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from importlib.machinery import PathFinder, SourceFileLoader


class SourceOnlyLoader(SourceFileLoader):
    def get_code(self, fullname):
        path=self.get_filename(fullname)
        return self.source_to_code(self.get_data(path),path)


class SourceOnlyFinder:
    def find_spec(self, fullname, path=None, target=None):
        spec=PathFinder.find_spec(fullname,path,target)
        if spec is not None and isinstance(spec.loader,SourceFileLoader):
            spec.loader=SourceOnlyLoader(fullname,spec.origin)
        return spec

if __name__=='__main__':
    # -I omits the script directory. Never add cwd or site-packages.
    sys.path.insert(0,str(Path(__file__).resolve().parent))
    sys.meta_path.insert(0,SourceOnlyFinder())  # before the first sibling/guard import
from sqlite_observer_contract import (parse_contract, PYTHON_PATH, EVIDENCE_ROOT, FIXTURE_ROOT,
    MAX_MANIFEST_BYTES, TIMEOUT_SECONDS)

REPO=Path(__file__).resolve().parents[1]
PIN_ROOT=REPO/'outputs/wlb-pin-01'
BRANCH='codex/current-v2-bounded-real-llm-prep'
GIT='C:/Program Files/Git/cmd/git.exe'
KNOWN=(
    '%SystemDrive%/ProgramData/Microsoft/Windows/Caches/cversions.2.db',
    '%SystemDrive%/ProgramData/Microsoft/Windows/Caches/{6AF0698E-D558-4F6E-9B3C-3716689AF493}.2.ver0x0000000000000001.db',
    '%SystemDrive%/ProgramData/Microsoft/Windows/Caches/{A49919B2-3F19-49C4-BB07-86D81D9376AB}.2.ver0x0000000000000001.db',
    '%SystemDrive%/ProgramData/Microsoft/Windows/Caches/{DDF571F2-BE98-426D-8288-1A9A39C3FDA2}.2.ver0x0000000000000001.db',
    'scripts/phase_d_prepare_local_manifest.py')


def git_state(commit):
    def read(*args, missing=False):
        p=subprocess.run([GIT,'-C',str(REPO),*args],capture_output=True,check=False)
        if p.returncode and not (missing and p.returncode==1): raise ValueError('Git preflight unavailable')
        return p.stdout.decode('utf-8').strip()
    if (Path(read('rev-parse','--show-toplevel'))!=REPO or read('branch','--show-current')!=BRANCH or
        read('rev-parse','HEAD')!=commit or read('diff','--name-only','--no-ext-diff','--no-textconv') or
        read('diff','--cached','--name-only','--no-ext-diff','--no-textconv') or
        set(read('ls-files','--others','--exclude-standard','--full-name').splitlines())!=set(KNOWN) or
        read('remote')!='origin'):
        raise ValueError('Git boundary mismatch')
    url='https://github.com/aotogonov15-dotcom/Puella-Partner.git'
    for args in (('config','--get-all','remote.origin.url'),('remote','get-url','--all','origin'),
                 ('remote','get-url','--push','--all','origin')):
        if read(*args)!=url: raise ValueError('remote mismatch')
    for key in ('remote.origin.pushurl','remote.pushDefault','push.default',
                'branch.'+BRANCH+'.remote','branch.'+BRANCH+'.pushRemote','branch.'+BRANCH+'.merge'):
        if read('config','--get-all',key,missing=True): raise ValueError('unexpected push configuration')
    if read('config','--get-regexp',r'^url\..*\.(insteadOf|pushInsteadOf)$',missing=True):
        raise ValueError('URL rewrite refused')
    tree=ast.parse((REPO/'app/smoke/tts_real_entry.py').read_bytes())
    slots=[n.value for n in tree.body if isinstance(n,ast.Assign) and any(
        isinstance(t,ast.Name) and t.id=='_APPROVED_REAL_PIN' for t in n.targets)]
    if len(slots)!=1 or not isinstance(slots[0],ast.Constant) or slots[0].value is not None:
        raise ValueError('product source seal is not CLOSED')
    return {p:hashlib.sha256((REPO/p).read_bytes()).hexdigest() for p in KNOWN}


def platform_check():
    if (os.name!='nt' or sys.version_info[:3]!=(3,10,20) or sys.maxsize<=2**32 or
        not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode or
        Path(sys.executable)!=Path(PYTHON_PATH) or Path(sys.base_prefix)!=Path(PYTHON_PATH).parent or
        Path(sys.prefix)!=Path(PYTHON_PATH).parent):
        raise ValueError('fixed canonical isolated Windows runtime required')


def _environment(fixture=FIXTURE_ROOT):
    # Never inherit credential/API variables or ambient PATH/HOME/package paths.
    root=Path(fixture)
    env={k:os.environ[k] for k in ('SystemRoot','WINDIR')}
    if Path(env['SystemRoot'])!=Path('C:/Windows') or Path(env['WINDIR'])!=Path('C:/Windows'):
        raise ValueError('fixed Windows root required')
    for key,part in [('HOME','home'),('USERPROFILE','home'),('APPDATA','appdata'),('LOCALAPPDATA','local'),
                     ('TEMP','tmp'),('TMP','tmp')]:
        env[key]=str(root/part)
    env.update(PATH=str(Path('C:/Windows/System32')),PYTHONUTF8='1',PYTHONDONTWRITEBYTECODE='1',
               HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_HUB_DISABLE_TELEMETRY='1',CUDA_VISIBLE_DEVICES='')
    return env


def _read_bounded(path, limit):
    with path.open('rb') as stream: data=stream.read(limit+1)
    if len(data)>limit: raise ValueError('internal record bound exceeded')
    return data


def _internal(role, nonce):
    if __name__!='__main__': raise ValueError('fixed CLI entry required')
    if not re.fullmatch('[0-9a-f]{32}',nonce): raise ValueError('fixed internal nonce required')
    platform_check()
    root=PIN_ROOT if role=='measure' else Path(EVIDENCE_ROOT)
    invocation=json.loads(_read_bounded(root/'invocation.json',4096))
    if invocation['nonce']!=nonce: raise ValueError('internal scope mismatch')
    raw,contract=None,None
    if role!='measure':
        raw=_read_bounded(root/'contract.json',MAX_MANIFEST_BYTES)
        contract=parse_contract(raw,reviewed_sha256=invocation['manifest_sha256'],expected_commit=invocation['commit'])
    if role in {'observer','measure'}: parent=invocation['wrapper_pid']
    else: parent=json.loads(_read_bounded(root/'observer-ready.json',4096))['pid']
    if os.getppid()!=parent: raise ValueError('internal parent mismatch')
    with (root/(role+'-claimed.json')).open('x',encoding='ascii') as claim:
        json.dump(dict(pid=os.getpid(),nonce=nonce),claim)
    os.environ.update(PUELLA_NATIVE_TEST_ROOT=str(root),PUELLA_NATIVE_FIXTURE_ROOT=str(root/'fixtures') if role=='measure' else FIXTURE_ROOT)
    from sqlite_observer_guard import SQLiteObserverGuard
    guard=SQLiteObserverGuard(root,role=role); guard.install()
    import ctypes as c
    from ctypes import wintypes as w
    k=c.WinDLL('kernel32',use_last_error=True)
    k.GetCurrentProcess.argtypes=[]
    k.GetCurrentProcess.restype=w.HANDLE
    k.IsProcessInJob.argtypes=[w.HANDLE,w.HANDLE,c.POINTER(w.BOOL)]; k.IsProcessInJob.restype=w.BOOL
    inside=w.BOOL()
    if not k.IsProcessInJob(k.GetCurrentProcess(),None,c.byref(inside)) or not inside:
        raise ValueError('existing containment Job required')
    from sqlite_observer_native import observer,helper,measure
    try:
        if role=='observer':
            (root/'observer-ready.json').write_text(json.dumps(dict(pid=os.getpid(),nonce=nonce)),encoding='ascii')
            return observer(contract,raw,nonce)
        if role=='measure': return measure(root)
        return helper(contract,nonce)
    finally:
        guard.record('finished',role=role,violations=len(guard.violations))
        if guard.violations: raise ValueError('observer boundary violation')


def main(argv=None, *, execute=None):
    args=list(sys.argv[1:] if argv is None else argv)
    if len(args)==2 and args[0] in ('--internal-observer','--internal-helper','--internal-measure'):
        return _internal(args[0].removeprefix('--internal-'),args[1])
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute-native',action='store_true')
    parser.add_argument('--measure-public-pins',action='store_true')
    parser.add_argument('--contract-sha256')
    parser.add_argument('--commit')
    options=parser.parse_args(args)
    if options.measure_public_pins:
        if options.execute_native or options.contract_sha256 or not re.fullmatch('[0-9a-f]{40}',options.commit or ''):
            raise ValueError('measurement and DLL observation are separate approvals')
        if execute is not None: return execute('measure',options.commit)
        if __name__!='__main__': raise ValueError('fixed CLI entry required')
        platform_check(); before=git_state(options.commit)
        if PIN_ROOT.exists(): raise ValueError('measurement slot already consumed; no retry')
        for parent in PIN_ROOT.parents:
            if parent.stat().st_file_attributes & 0x400: raise ValueError('reparse ancestor refused')
        PIN_ROOT.mkdir(); fixture=PIN_ROOT/'fixtures'; fixture.mkdir()
        for p in ('home','tmp','local','appdata'): (fixture/p).mkdir()
        from uuid import uuid4
        nonce=uuid4().hex
        (PIN_ROOT/'invocation.json').write_text(json.dumps(dict(nonce=nonce,wrapper_pid=os.getpid(),commit=options.commit)),encoding='ascii')
        sys.path.insert(0,str(REPO))
        from scripts.observe_worker_verification import VerificationHost
        host=VerificationHost()
        result=host.run([PYTHON_PATH,'-I','-S','-B',str(Path(__file__)),'--internal-measure',nonce],
                        PIN_ROOT,_environment(fixture),timeout=TIMEOUT_SECONDS)
        (PIN_ROOT/'host.json').write_text(json.dumps(result,indent=2),encoding='ascii')
        (PIN_ROOT/'host-events.json').write_text(json.dumps(host.events),encoding='ascii')
        if git_state(options.commit)!=before: raise ValueError('protected file mismatch after measurement')
        if not (result['status']=='exited' and result['exit_code']==0 and result['physical_return'] and
                result['job_active']==0 and not result['host_error'] and not result['observation_errors']):
            raise ValueError('measurement STOP/UNKNOWN; no retry')
        print('PUBLIC_PIN_CANDIDATE_ONLY; DLL_OBSERVATION_NOT_STARTED')
        return 0
    if not options.execute_native:
        raise ValueError('native observation disabled; separate operator approval required')
    # Validation before Windows bindings, path creation, file reads or factories.
    raw=sys.stdin.buffer.read(MAX_MANIFEST_BYTES+1)
    contract=parse_contract(raw,reviewed_sha256=options.contract_sha256,expected_commit=options.commit)
    if execute is not None: return execute(contract,raw)  # pure Offline injection
    if __name__!='__main__': raise ValueError('fixed CLI entry required')
    platform_check()
    before=git_state(contract.commit)
    root,fixture=Path(EVIDENCE_ROOT),Path(FIXTURE_ROOT)
    if root.exists() or fixture.exists(): raise ValueError('single-use roots already exist; do not retry')
    # Refuse aliases on existing ancestors. New directories contain only public
    # diagnostics; inherited DACL is retained, no existing ACL is changed.
    for path in (root,fixture):
        for parent in path.parents:
            if parent.stat().st_file_attributes & 0x400: raise ValueError('reparse ancestor refused')
    root.mkdir(); fixture.mkdir()
    for p in ('home','tmp','local','appdata'): (fixture/p).mkdir()
    (root/'contract.json').write_bytes(raw)
    from uuid import uuid4
    nonce=uuid4().hex
    (root/'invocation.json').write_text(json.dumps(dict(nonce=nonce,wrapper_pid=os.getpid(),
        commit=contract.commit,manifest_sha256=contract.manifest_sha256)),encoding='ascii')
    sys.path.insert(0,str(REPO))
    from scripts.observe_worker_verification import VerificationHost
    host=VerificationHost()
    result=host.run([PYTHON_PATH,'-I','-S','-B',str(Path(__file__)), '--internal-observer',nonce],
                    root,_environment(),timeout=TIMEOUT_SECONDS)
    (root/'host.json').write_text(json.dumps(result,indent=2),encoding='ascii')
    (root/'host-events.json').write_text(json.dumps(host.events),encoding='ascii')
    if git_state(contract.commit)!=before: raise ValueError('protected file mismatch after observation')
    if not (result['status']=='exited' and result['exit_code']==0 and result['physical_return'] and
            result['job_active']==0 and not result['host_error'] and not result['observation_errors']):
        raise ValueError('STOP/UNKNOWN; no retry')
    print('BOUNDED_SQLITE_OBSERVATION_RETURNED; REAL_TTS_NO_GO; LOADER_UNKNOWN')
    return 0


if __name__=='__main__':
    raise SystemExit(main())
