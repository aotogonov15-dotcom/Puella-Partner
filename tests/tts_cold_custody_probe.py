"""Fresh -I -S -B scope probe; synthetic assets, original custody and ordering.

Launched only through the existing native test guard. No real model/runtime,
SID/ACL, production pin, or source activation. Qt is a post-custody positive
control only, not evidence for the real TTS dependency closure.
"""
import importlib
import importlib.machinery
import json
import os
from pathlib import Path
import sys


def run(mode, directory):
    if mode not in {'success','missing','partial','unknown'}:
        raise ValueError('fixed synthetic probe case required')
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        raise RuntimeError('cold interpreter flags required')
    repo=Path(__file__).resolve().parents[1]
    fixture=Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT']).resolve()
    directory=directory.resolve()
    if not directory.is_relative_to(fixture):raise ValueError('isolated fixture required')
    directory.mkdir(parents=True)
    # NativeTestGuard remains installed. Its discovery paths must not make a
    # cold entry warm; no prepare_offline/pytest/PySide import has run here.
    sys.path[:]=[str(repo),*(p for p in sys.path if p and 'site-packages' not in Path(p).parts
                          and not Path(p).is_relative_to(repo))]
    forbidden_before=('PySide6','shiboken6','pytest','torch','torchaudio','irodori_tts',
                      'app.services.emergency_files','app.services.conversation_store','sqlite3')
    def loaded_before():
        return sorted(n for n in sys.modules if any(n==p or n.startswith(p+'.') for p in forbidden_before))
    assert not loaded_before()
    phase={'dependencies':False};blocked=[]
    class BeforeCustody:
        def find_spec(self,fullname,path=None,target=None):
            top=fullname.split('.')[0]
            if not phase['dependencies'] and top!='app' and top not in sys.stdlib_module_names:
                # Stdlib copy probes absent org.python on CPython. A missing
                # spec cannot execute third-party code; keep its normal miss.
                known={'PySide6','shiboken6','pytest','torch','torchaudio','irodori_tts'}
                if top in known or importlib.machinery.PathFinder.find_spec(fullname,path) is not None:
                    blocked.append(fullname)
                    raise ImportError('third-party import before retained custody')
    boundary=BeforeCustody()
    sys.meta_path.insert(0,boundary)

    from dataclasses import replace
    import hashlib
    from types import SimpleNamespace
    from app.smoke import tts_entry_assets as assets
    from app.smoke import tts_first_trial_coordinator  # same stdlib-only cold boundary
    from app.smoke.tts_entry_policy import ProductReadPolicy
    from app.smoke.tts_real_entry import _EntryBindings, RealTtsLaunch, canonical
    from app.smoke import tts_real_entry
    assert tts_real_entry._APPROVED_REAL_PIN is None
    original_catalogue=assets.PUBLIC_ASSETS
    def dummy(asset):return ('independent-synthetic:'+asset.filename).encode('ascii')
    assets.PUBLIC_ASSETS=tuple(replace(a,size=len(dummy(a)),sha256=hashlib.sha256(dummy(a)).hexdigest())
                              for a in original_catalogue)
    root=directory/'root'
    for name in ('worker','home','tmp','cache/torch','cache/numba','upstream','fixtures'):
        (root/name).mkdir(parents=True)
    evidence=directory/'evidence';evidence.mkdir()
    site=repo/'.venv/Lib/site-packages'
    payloads={root/'cache/hf/hub'/a.relative:(a.role,dummy(a)) for a in assets.PUBLIC_ASSETS}
    payloads.update({root/'cache/hf/hub'/a.relative.parts[0]/'refs/main':('hub_ref',a.revision.encode())
                     for a in assets.PUBLIC_ASSETS})
    payloads.update({root/'Models/44_1_khz/73999_iteration'/n:('sony',b'synthetic-checkpoint')
                     for n in ('enc_c.ckpt','dec_c.ckpt','dec_m_0.ckpt','hparams.yaml')})
    reference=root/'assets/reference.wav'
    payloads.update({reference:('reference',b'not-audio-synthetic-reference'),
                    root/'licenses/notice.txt':('notice',b'synthetic-notice'),
                    root/'fixtures/dependency.py':('dependency',b'# synthetic dependency\n')})
    files=[]
    for path,(role,data) in payloads.items():
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(data)
        files.append(dict(path=str(path),role=role,kind='raw',size=len(data),sha256=hashlib.sha256(data).hexdigest()))
    library=root/'upstream/cold_fake_library.py'
    library.write_text('VALUE = "synthetic-post-custody"\n',encoding='utf-8')
    files.append(dict(path=str(library),role='dependency',kind='raw',size=library.stat().st_size,
                      sha256=hashlib.sha256(library.read_bytes()).hexdigest()))
    system=Path(os.environ['SystemRoot'])
    plan=dict(scope='synthetic-scope-never-real-authority',root=str(root),evidence=str(evidence),
              repo=str(repo),upstream=str(root/'upstream'),site_packages=str(site),cwd=str(root/'worker'),
              interpreter=str(root/'fixtures/not-an-interpreter'),entry=str(root/'fixtures/not-an-entry'),
              pin=str(root/'synthetic-control.json'),files=files,voice=dict(reference=str(reference)),
              environment=dict(HOME=str(root/'home'),USERPROFILE=str(root/'home'),TEMP=str(root/'tmp'),
                 TMP=str(root/'tmp'),HF_HOME=str(root/'cache/hf'),TORCH_HOME=str(root/'cache/torch'),
                 NUMBA_CACHE_DIR=str(root/'cache/numba'),SystemRoot=str(system),WINDIR=str(system),
                 PATH=str(system/'System32')+os.pathsep+str(system)))
    if mode=='partial':files[-1]['sha256']='0'*64
    Path(plan['pin']).write_bytes(canonical(plan))
    assert not RealTtsLaunch(canonical(plan)).admitted()
    # Synthetic adapter only; real source seal remains None and the outer guard
    # refuses all real TTS/GPU modules even after the dependency path is set.
    adapter=_EntryBindings.__new__(_EntryBindings)
    adapter._check=lambda *args:None
    adapter._policy=ProductReadPolicy(canonical(plan))
    original_authorized=ProductReadPolicy.authorized
    ProductReadPolicy.authorized=lambda self: self.plan_bytes==canonical(plan)
    before_path=list(sys.path);entered=False;outcome='UNEXPECTED_ERROR';error_type=None
    imports_before=[];app_sources=[];extensions_before=[];fake_close_calls=[];fake_hold=[];error_sites=[]
    def sites(error):
        import traceback
        return [(Path(f.filename).name,f.lineno,f.name) for f in traceback.extract_tb(error.__traceback__)]
    class SyntheticUnknown(BaseException):pass
    try:
        with adapter.dependency_scope(plan):  # unmocked retain_inventory AND retain_scratch
            entered=True
            imports_before=loaded_before()
            assert not imports_before and not blocked
            assert 'app.services.fresh_private_directory' in sys.modules
            app_sources=sorted(getattr(m,'__file__','') for n,m in sys.modules.items() if n.startswith('app.'))
            extensions_before=sorted(getattr(m,'__file__','') for m in sys.modules.values()
                                     if str(getattr(m,'__file__','')).lower().endswith('.pyd'))
            assert sys.path[:3]==[str(site),str(repo),str(root/'upstream')]
            try:reference.write_bytes(b'forbidden-during-custody')
            except OSError:pass
            else:raise AssertionError('custody did not hold the reference')
            if mode=='unknown':
                fresh=sys.modules['app.services.fresh_private_directory']
                original_hold=fresh._hold_unknown
                def held():fake_hold.append('held');raise SyntheticUnknown()
                def close(handle):fake_close_calls.append(handle);return False
                try:
                    fresh._hold_unknown=held
                    fresh._close(SimpleNamespace(CloseHandle=close),123456)  # fake handle only
                finally:fresh._hold_unknown=original_hold
            phase['dependencies']=True
            if mode=='missing':importlib.import_module('synthetic_missing_custody_library')
            assert importlib.import_module('cold_fake_library').VALUE=='synthetic-post-custody'
            from PySide6 import QtCore
            import shiboken6
            assert QtCore.qVersion() and shiboken6.__file__
        outcome='COMPLETED'
    except SyntheticUnknown:outcome='SYNTHETIC_UNKNOWN_HELD'
    except ModuleNotFoundError as error:outcome='DEPENDENCY_REFUSED';error_type=type(error).__name__;error_sites=sites(error)
    except ValueError as error:outcome='CUSTODY_REFUSED';error_type=type(error).__name__;error_sites=sites(error)
    except BaseException as error:error_type=type(error).__name__;error_sites=sites(error)
    finally:
        ProductReadPolicy.authorized=original_authorized
        assets.PUBLIC_ASSETS=original_catalogue
        sys.meta_path.remove(boundary)
    path_restored=sys.path==before_path
    # Actual OS read handles from THIS fixture scope must have returned; no
    # repair/deletion/real asset access, only same synthetic bytes after close.
    leases_returned=True
    for item in files:
        path=Path(item['path'])
        try:path.write_bytes(path.read_bytes())
        except OSError:leases_returned=False
    facts=dict(mode=mode,outcome=outcome,error_type=error_type,error_sites=error_sites,scope_entered=entered,
        flags=dict(isolated=sys.flags.isolated,no_site=sys.flags.no_site,no_bytecode=sys.dont_write_bytecode),
        interpreter=sys.executable,base_interpreter=sys._base_executable,base_prefix=sys.base_prefix,
        source_seal_closed=tts_real_entry._APPROVED_REAL_PIN is None,
        blocked_before_custody=blocked,unwanted_imports_before_dependency_phase=imports_before,
        path_restored=path_restored,fixture_read_leases_returned=leases_returned,
        app_sources_before_dependencies=app_sources,extension_sources_before_dependencies=extensions_before,
        post_custody_qt_positive_control=mode=='success'and outcome=='COMPLETED',
        fake_unknown_close_calls=len(fake_close_calls),fake_unknown_holds=len(fake_hold),
        actual_native_unknown=False,model_gpu_credential_sid_acl=0)
    (directory/'result.json').write_text(json.dumps(facts,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in facts.items()if k not in {
        'app_sources_before_dependencies','extension_sources_before_dependencies','interpreter',
        'base_interpreter','base_prefix'}}),flush=True)
    expected={'success':'COMPLETED','missing':'DEPENDENCY_REFUSED','partial':'CUSTODY_REFUSED',
              'unknown':'SYNTHETIC_UNKNOWN_HELD'}[mode]
    return 0 if (outcome==expected and path_restored and leases_returned and not blocked
                 and (mode!='unknown'or fake_close_calls==[123456]and fake_hold==['held'])) else 2


if __name__=='__main__':
    raise SystemExit(run(sys.argv[1],Path(sys.argv[2])))
