"""Compile saved public names into one read scope and a separate runtime plan.

No installed-runtime IO, import resolution, hash reuse, copy or admission.
"""
from pathlib import PureWindowsPath as Path
import re

from app.smoke.tts_bounded_scope import select_saved_scope

REPO=Path('C:/onseiAi/Puella-Partner')
PYTHON=Path('C:/Users/aotog/AppData/Roaming/uv/python/cpython-3.10.20-windows-x86_64-none')
SITE=Path('C:/onseiAi/Irodori-TTS-cuda-demo/Lib/site-packages')
UPSTREAM=Path('C:/onseiAi/Irodori-TTS/irodori_tts')
PARENT_LAYOUT=REPO/'outputs/real-tts-parent-runtime-v2'
VC_PYTHON=frozenset({'vcruntime140.dll','vcruntime140_1.dll'})
VC_QT=frozenset({'concrt140.dll','msvcp140.dll','msvcp140_1.dll','msvcp140_2.dll',
                 'msvcp140_codecvt_ids.dll','vcamp140.dll','vccorlib140.dll','vcomp140.dll'})
VC=VC_PYTHON|VC_QT
OS_FILES={Path('C:/Windows/System32')/n for n in ('kernel32.dll','kernelbase.dll','ntdll.dll','ucrtbase.dll','nvcuda.dll')}
SKIP_PARTS={'test','tests','benchmarks','__pycache__','idlelib','turtledemo','ensurepip'}
EXTRA_SOURCE=('app/smoke/tts_bounded_runtime.py','app/smoke/tts_bounded_scope.py',
              'app/smoke/tts_final_scope.py','scripts/prepare_final_runtime_preflight.py')


def module_name(path):
    """Filename mapping only. Invalid/test/template paths are not import grants."""
    if path.suffix.lower() not in {'.py','.pyd'}:return None
    if path.is_relative_to(SITE):parts=list(path.relative_to(SITE).parts)
    elif path.is_relative_to(PYTHON/'Lib'):parts=list(path.relative_to(PYTHON/'Lib').parts)
    elif path.is_relative_to(PYTHON/'DLLs'):parts=[path.name]
    elif path.is_relative_to(REPO/'app'):parts=list(path.relative_to(REPO).parts)
    elif path.is_relative_to(UPSTREAM):parts=['irodori_tts',*path.relative_to(UPSTREAM).parts]
    else:return None
    if any(p.lower() in SKIP_PARTS for p in parts[:-1]):return None
    leaf=parts.pop();stem=leaf[:-len(path.suffix)]
    if path.suffix.lower()=='.pyd':stem=re.sub(r'\.(?:cp\d+|abi\d+).*$', '',stem)
    package=stem=='__init__'
    if not package:parts.append(stem)
    if not parts or any(not re.fullmatch(r'[A-Za-z_]\w*',p) for p in parts):return None
    return '.'.join(parts),package


def compile_scope(saved):
    selected=select_saved_scope(saved)
    original={profile:{Path(r['path']):r['reason'] for r in rows} for profile,rows in saved['profiles'].items()}
    profiles={};read_profiles={};census=set();conflicts=[]
    for profile in ('parent','worker'):
        files={Path(r['path']):r['reason'] for r in selected['profiles'][profile]['files']}
        initial=set(files)
        files={p:r for p,r in files.items() if not any(s.lower() in SKIP_PARTS for s in p.parts)
               and p.suffix.lower() not in {'.pyc','.whl'} and p!=REPO/'scripts/phase_d_prepare_local_manifest.py'}
        for relative in EXTRA_SOURCE:files[REPO/relative]='reviewed bounded scope/collector safety source'
        # Native directory census must cover ALL direct native candidates at
        # an effective source directory. These reads do not select those files
        # into the later isolated parent layout.
        native_dirs={p.parent for p in files if p.suffix.lower() in {'.dll','.pyd','.exe'}}
        for path in original[profile]:
            if path.parent in native_dirs and path.suffix.lower() in {'.dll','.pyd','.exe'}:
                files.setdefault(path,'direct native neighbour: retained observation, not an import grant')
        targets={};reads=dict(files);module_candidates={};excluded=[];module_keys={}
        for source,reason in sorted(files.items()):
            if source in OS_FILES:continue  # Individual OS trust, never application binding/search.
            target=source
            if profile=='parent' and source.is_relative_to(SITE):
                top=source.relative_to(SITE).parts[0]
                if top in {'PySide6','shiboken6'}:
                    if source.name.lower() in VC:
                        # Retain each original candidate for independent review;
                        # only the selected provenance supplies the target.
                        if source.name.lower() in VC_PYTHON or top=='shiboken6':continue
                        target=PARENT_LAYOUT/'bin'/source.name
                    else:
                        # Observed unused Qt natives are NOT copied into the
                        # future isolated package. Module-level selection stays
                        # the earlier explicit Qt component selection.
                        if source not in initial:continue
                        target=PARENT_LAYOUT/'site-packages'/source.relative_to(SITE)
            if target in targets:raise ValueError('duplicate final target')
            classification=('plugin-native' if 'plugins' in target.parts and target.suffix.lower() in {'.dll','.pyd'} else
                'native' if target.suffix.lower() in {'.dll','.pyd','.exe'} else
                'metadata' if any(p.endswith('.dist-info') for p in target.parts) else
                'source' if target.suffix.lower()=='.py' else 'stub' if target.suffix.lower()=='.pyi' else 'data')
            targets[target]=dict(source=str(source),target=str(target),classification=classification,reason=reason)
            mapped=module_name(source)
            if mapped:
                name,package=mapped
                if name.casefold() in module_keys:
                    previous=module_candidates[module_keys[name.casefold()]]
                    old=Path(previous['path'])
                    if name!=previous['name'] or {old.suffix.lower(),target.suffix.lower()}!={'.py','.pyd'}:
                        raise ValueError('module origin collision')
                    # CPython's extension-before-source precedence is explicit;
                    # the nonselected source remains pinned data, never fallback.
                    if old.suffix.lower()=='.pyd':continue
                    excluded.append(dict(name=name,path=str(old),reason='extension-before-source; no fallback'))
                module_keys[name.casefold()]=name
                module_candidates[name]=dict(name=name,path=str(target),package=package,reason=reason)
        namespace=SITE/'scipy/sparse/linalg/_propack'
        if profile=='worker' and any(namespace in p.parents for p in targets):
            module_candidates['scipy.sparse.linalg._propack']=dict(name='scipy.sparse.linalg._propack',
                path=str(namespace),package=True,namespace=True,reason='explicit SciPy PROPACK extension namespace; held ancestors/children only')
        # Bootstrap is executed as __main__, not as an ambient scripts package.
        entry=REPO/('scripts/run_real_tts_first_trial.py' if profile=='parent' else 'app/smoke/worker_bootstrap.py')
        if entry not in targets:raise ValueError('bootstrap entry absent')
        module_candidates['__main__']=dict(name='__main__',path=str(entry),package=False,reason='fixed process entry')
        # Python/data distributions often ship helper/test .py trees without
        # importable parent packages. Keep their bytes as data, never invent a
        # namespace grant to make the map appear complete.
        changed=True
        while changed:
            changed=False
            for name,row in list(module_candidates.items()):
                if '.' in name and (name.rsplit('.',1)[0] not in module_candidates or
                        not module_candidates[name.rsplit('.',1)[0]]['package']):
                    excluded.append(dict(name=name,path=row['path'],reason='no declared package parent; data only'))
                    del module_candidates[name];changed=True
        required={'app','app.smoke','__main__'}
        required.update({'PySide6','PySide6.QtCore','PySide6.QtGui','PySide6.QtWidgets','PySide6.QtMultimedia','shiboken6'}
                        if profile=='parent' else {'app.smoke.tts_real_entry','irodori_tts','irodori_tts.local_worker','irodori_tts.voice_engine',
                        'irodori_tts.tokenizer','irodori_tts.watermark','torch','transformers','silentcipher'})
        missing=sorted(required-set(module_candidates))
        # Parent target entry module is separately source-held by the existing
        # activation scope and is not duplicated in parent runtime pins.
        if profile=='parent':
            module_candidates.pop('app.smoke.tts_real_entry',None)
            targets.pop(REPO/'app/smoke/tts_real_entry.py',None)
        native={p for p in targets if p.suffix.lower() in {'.dll','.pyd','.exe'}}
        bindings={}
        for p in sorted(native):
            if p.suffix.lower()=='.dll':
                if p.name.lower() in bindings:raise ValueError('final DLL collision')
                bindings[p.name.lower()]=str(p)
        searches={kind:set() for kind in ('module','data','metadata','plugin','dll')}
        for row in module_candidates.values():
            searches['module'].add(str(Path(row['path']) if row.get('namespace') else Path(row['path']).parent))
        for target in targets:
            searches['data'].add(str(target.parent))
            for parent in target.parents:
                if parent.name.endswith('.dist-info'):searches['metadata'].add(str(parent))
            if 'plugins' in target.parts:
                # Qt libraryPaths expects the root containing platforms/ etc.
                root=next(p for p in target.parents if p.name=='plugins')
                searches['plugin'].add(str(root))
        searches['dll']={str(p.parent) for p in native}
        # Only native-neighbour census and selected metadata/data directories;
        # no recursive ancestor census and no System32 enumeration.
        dirs=native_dirs|{p.parent for p in reads if p.name=='METADATA'}
        census.update(p for p in dirs if not p.is_relative_to(Path('C:/Windows')))
        profiles[profile]=dict(inputs=list(targets.values()),modules=sorted(module_candidates.values(),key=lambda r:r['name']),
            searches={k:sorted(v) for k,v in searches.items()},dll_bindings=[dict(name=n,path=p,reason='fixed profile target') for n,p in sorted(bindings.items())],
            data_only_python=excluded,missing_required_modules=missing,
            os=[dict(name=p.name.lower(),path=str(p),classification='driver' if p.name.lower()=='nvcuda.dll' else 'os',
                     reason='individual Windows/driver interface; actual image selection UNKNOWN') for p in sorted(OS_FILES)])
        read_profiles[profile]=[dict(path=str(p),reason=r) for p,r in sorted(reads.items())]
    for name in sorted(VC):
        candidates=sorted(str(p) for p in original['parent'] if p.name.lower()==name)
        source=PYTHON/name if name in VC_PYTHON else SITE/'PySide6'/name
        target=source if name in VC_PYTHON else PARENT_LAYOUT/'bin'/name
        conflicts.append(dict(name=name,candidates=candidates,selected_source=str(source),target=str(target),
            basis='canonical interpreter bootstrap' if name in VC_PYTHON else 'Qt vendor distribution for Qt/shiboken process',
            condition='requires isolated Qt/shiboken target without other VC copies',
            current_layout='BLOCKED',future_abi='UNKNOWN'))
    return dict(version='puella-final-runtime-plan-v2',contract='personal-local-bounded-runtime-v2',
        profiles=profiles,dll_resolution=conflicts,parent_layout=str(PARENT_LAYOUT),
        observation_scope=dict(version='bounded-public-runtime-preflight-v2',provenance='saved public names + fixed first-generation route',
            profiles=read_profiles,census_directories=sorted(str(p) for p in census)),
        execution='BLOCKED_PENDING_OBSERVATION_AND_SEPARATELY_APPROVED_LAYOUT',
        dependency_closure='UNKNOWN',windows_loader_context='UNKNOWN',target_pins='must be freshly acquired after any approved copy')
