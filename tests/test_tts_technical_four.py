"""Synthetic source/pins/cache and fixed native Fake, no real execution."""
from contextlib import contextmanager
from datetime import datetime
import hashlib
from pathlib import Path
import os
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer

from test_tts_real_entry import candidate, NOW, synthetic_catalogue
from test_tts_service import service_factory, wait_until
from app.smoke import tts_real_entry, tts_entry_assets
from app.smoke.tts_real_entry import canonical, validate_plan, RealTtsLaunch
from app.smoke.tts_source_pin import normalized_source, render_changes, verify_changes
from app.smoke.tts_entry_policy import ProductReadPolicy, retain_scratch
from app.services.tts_native_resources import _NativeResources
from app.services.tts_service import TtsFakeWorkerLaunch


def active_fixture(tmp_path,monkeypatch):
    from app.smoke import tts_runtime_dependencies
    # This fixture exercises source/custody/lease ownership with synthetic
    # non-PE placeholders. It does not certify a runtime ledger. The separate
    # runtime dependency suite exercises the mandatory inspector and rejection.
    monkeypatch.setattr(tts_runtime_dependencies,'worker_runtime_inspector',
                        lambda plan,**kwargs:lambda read_at:None)
    plan=candidate(tmp_path)
    source=Path(next(p['path'] for p in plan['files'] if p['kind']=='seal'))
    sealed=source.read_bytes()
    artefacts=render_changes(sealed,plan)
    source.write_bytes(artefacts['active']) # Synthetic fixture only; production source remains None.
    clock=[NOW]
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return clock[0]
    monkeypatch.setattr(tts_real_entry,'datetime',Clock)
    monkeypatch.setattr(tts_real_entry,'_APPROVED_REAL_PIN',canonical(plan))
    return plan,RealTtsLaunch(canonical(plan)),source,sealed,artefacts,clock


def test_complete_pin_includes_bound_source_and_reversible_raw_diffs(tmp_path,monkeypatch):
    plan,launch,source,sealed,artefacts,clock=active_fixture(tmp_path,monkeypatch)
    assert launch.admitted()
    validate_plan(plan,now=NOW)
    assert normalized_source(source.read_bytes(),canonical(plan),require_active=True)==sealed
    verify_changes(sealed,plan,artefacts)
    assert artefacts['resealed']==sealed and artefacts['activation_diff'] and artefacts['reseal_diff']
    # Raw postimage digests are output evidence, never fed back into the plan.
    assert hashlib.sha256(artefacts['active']).digest()!=hashlib.sha256(sealed).digest()
    with launch.verification_scope(lambda:False):
        with pytest.raises(OSError):source.write_bytes(sealed)


@pytest.mark.parametrize('change',['slot','outside','duplicate','annotation','chained','spelling','dynamic','recipe','diff','postimage','kind','target'])
def test_source_slot_recipe_and_actual_artefact_tampering_is_refused(tmp_path,monkeypatch,change):
    p,launch,source,sealed,artefacts,clock=active_fixture(tmp_path,monkeypatch)
    if change=='slot':source.write_bytes(source.read_bytes().replace(repr(canonical(p)).encode('ascii'),b"b'wrong'"))
    if change=='outside':source.write_bytes(source.read_bytes()+b'\nchanged = True\n')
    if change=='duplicate':source.write_bytes(source.read_bytes()+b'\n_APPROVED_REAL_PIN = None\n')
    if change=='annotation':source.write_bytes(source.read_bytes().replace(b'_APPROVED_REAL_PIN =',b'_APPROVED_REAL_PIN: bytes ='))
    if change=='chained':source.write_bytes(source.read_bytes().replace(b'_APPROVED_REAL_PIN =',b'_APPROVED_REAL_PIN = other ='))
    if change=='spelling':source.write_bytes(sealed.replace(b'None',b'(None)'))
    if change=='dynamic':source.write_bytes(sealed.replace(b'None',b'bytes()'))
    if change=='recipe':p['activation_diff']['after']='arbitrary'
    if change=='kind':next(i for i in p['files'] if i['kind']=='seal')['kind']='raw'
    if change=='target':p['reseal_diff']['target']=str(Path(p['root'])/'other.py')
    if change in {'diff','postimage'}:
        artefacts['activation_diff' if change=='diff' else 'active']+=b'changed'
        with pytest.raises(ValueError):verify_changes(sealed,p,artefacts)
    else:
        with pytest.raises((ValueError,SyntaxError)):validate_plan(p,now=NOW)


def test_gui_admission_and_live_witness_do_no_file_or_native_observation(tmp_path,monkeypatch):
    p,launch,source,sealed,artefacts,clock=active_fixture(tmp_path,monkeypatch)
    # The coordinator validates the plan before importing/starting the GUI.
    # Bootstrap validator/stdlib imports independently of test ordering; keep
    # this launch's facts cold, and do not retain/hash any file here.
    validate_plan(p,now=NOW,verify_files=False)
    assert launch._facts is None
    run=_NativeResources(real_launch=launch)
    # Synthetic retained-scope receipt; this test asserts the fresh predicates
    # perform no I/O. Actual Windows retention is tested separately below.
    run._started=True;run._verification_stack=object();run._assets_verified=True
    run._verified_target=(run.generation,id(launch),launch.plan_bytes);run._deadline=time.monotonic()+60
    run._verification_deadline=time.monotonic()+10;run._resumed=False
    with monkeypatch.context() as no_io:
        for name in ['open','read_bytes','stat','lstat','rglob']:
            no_io.setattr(Path,name,lambda *a,**k:pytest.fail('I/O on GUI admission'))
        assert launch.admitted()
        assert launch.matches((p['interpreter'],*p['argv']),p['cwd'],p['environment'])
        assert run.verification_current(launch)
        other=_NativeResources(real_launch=launch)
        assert not other.verification_current(launch)
        run.stop();assert not run.verification_current(launch)
        no_io.setattr(tts_real_entry,'_APPROVED_REAL_PIN',None)
        assert not launch.admitted()


def test_cold_large_inventory_keeps_all_rows_without_revalidating_each_checkpoint(tmp_path,monkeypatch,record_property):
    p,_,_,_,_,_=active_fixture(tmp_path,monkeypatch)
    # Metadata-only synthetic dependency rows, not private assets or a claim
    # that all these files have been physically retained. No real hash scan.
    wanted=6279
    for i in range(wanted-len(p['files'])):
        p['files'].append(dict(role='dependency',path=str(Path(p['root'])/'synthetic-code'/f'{i}.py'),
                               size=1,sha256=hashlib.sha256(b'x').hexdigest(),kind='raw'))
    wire=canonical(p)
    # Separate equal bytes exercise exact source comparison too, not just `is`.
    monkeypatch.setattr(tts_real_entry,'_APPROVED_REAL_PIN',wire.decode().encode())
    launch=RealTtsLaunch(wire)
    validate=tts_real_entry._validate_plan;checks=[]
    def counted(plan,**kw):
        checks.append((len(plan['files']),kw['verify_files']))
        return validate(plan,**kw)
    monkeypatch.setattr(tts_real_entry,'_validate_plan',counted)
    run=_NativeResources(real_launch=launch)
    started=time.monotonic()
    run._verification_deadline=started+10
    for _ in range(4*wanted):assert not run._verification_cancelled()
    elapsed=time.monotonic()-started
    assert elapsed<10 and checks==[(wanted,False)]
    assert not run._started and not run._assets_verified and not run._created
    assert launch.matches((p['interpreter'],*p['argv']),p['cwd'],p['environment'])
    assert launch.remaining_seconds()==1800
    assert checks==[(wanted,False)]
    for key,value in dict(synthetic_file_rows=wanted,cancellation_checks=4*wanted,
                          full_structural_validations=len(checks),cold_seconds=elapsed).items():
        record_property(key,value)


@pytest.mark.parametrize('change',['revoke','expire','before-start'])
def test_static_facts_do_not_cache_live_source_or_time(tmp_path,monkeypatch,change):
    p,launch,_,_,_,clock=active_fixture(tmp_path,monkeypatch)
    assert launch.admitted()
    if change=='revoke':monkeypatch.setattr(tts_real_entry,'_APPROVED_REAL_PIN',None)
    if change=='expire':clock[0]=datetime(2020,1,1,1,tzinfo=NOW.tzinfo)
    if change=='before-start':clock[0]=datetime(2019,12,31,23,59,tzinfo=NOW.tzinfo)
    assert not launch.admitted()
    assert not launch.matches((p['interpreter'],*p['argv']),p['cwd'],p['environment'])
    with pytest.raises(tts_real_entry.RealTtsNotAuthorized):launch.remaining_seconds()


@pytest.mark.parametrize('change',['revoke','expire','error'])
def test_cold_compile_rechecks_live_conditions_and_fails_closed(tmp_path,monkeypatch,change):
    p,launch,_,_,_,clock=active_fixture(tmp_path,monkeypatch)
    validate=tts_real_entry._validate_plan
    def changed(plan,**kwargs):
        validate(plan,**kwargs)
        if change=='revoke':monkeypatch.setattr(tts_real_entry,'_APPROVED_REAL_PIN',None)
        if change=='expire':clock[0]=datetime(2020,1,1,1,tzinfo=NOW.tzinfo)
        if change=='error':raise RuntimeError('synthetic validation unavailable')
    monkeypatch.setattr(tts_real_entry,'_validate_plan',changed)
    assert not launch.admitted()


@pytest.mark.parametrize('change',['command','cwd','environment'])
def test_warm_static_facts_still_compare_exact_launch_target(tmp_path,monkeypatch,change):
    p,launch,*_=active_fixture(tmp_path,monkeypatch)
    assert launch.admitted()
    command=(p['interpreter'],*p['argv']);cwd=p['cwd'];env=dict(p['environment'])
    if change=='command':command=(*command,'--unapproved')
    if change=='cwd':cwd=p['root']
    if change=='environment':env['OPENAI_API_KEY']='synthetic-forbidden'
    assert not launch.matches(command,cwd,env)


def test_static_facts_are_bound_to_instance_bytes_not_mutable_input_or_old_source(tmp_path,monkeypatch):
    p,launch,*_=active_fixture(tmp_path,monkeypatch)
    assert launch.admitted()
    p['limits']['generate']=2
    # Mutating the caller's dict cannot mutate the launch or grant new limits.
    assert launch.admitted()
    invalid=RealTtsLaunch(canonical(p))
    monkeypatch.setattr(tts_real_entry,'_APPROVED_REAL_PIN',invalid.plan_bytes)
    assert not launch.admitted() and not invalid.admitted()
    assert not RealTtsLaunch(b'{}').admitted()
    with pytest.raises(AttributeError):launch._facts.end=NOW


@pytest.mark.parametrize('change',['equal','different','none','mutable','subclass'])
def test_source_reference_fastpath_requires_current_exact_immutable_bytes(tmp_path,monkeypatch,change):
    p,launch,*_=active_fixture(tmp_path,monkeypatch)
    assert launch.admitted()
    original=tts_real_entry._APPROVED_REAL_PIN
    class BytesSubclass(bytes):pass
    other={'equal':original.decode().encode(),'different':original+b' ',
           'none':None,'mutable':bytearray(original),'subclass':BytesSubclass(original)}[change]
    assert other is not original
    monkeypatch.setattr(tts_real_entry,'_APPROVED_REAL_PIN',other)
    assert launch.admitted() is (change=='equal')


def test_cached_structure_never_substitutes_for_retained_file_validation(tmp_path,monkeypatch):
    p,launch,*_=active_fixture(tmp_path,monkeypatch)
    assert launch.admitted()
    path=Path(next(i['path'] for i in p['files'] if i['role']=='dependency'))
    path.write_bytes(b'synthetic tamper after metadata validation')
    with pytest.raises(ValueError):
        with launch.verification_scope(lambda:False):pytest.fail('physical check was cached')


def test_scratch_reads_are_live_scoped_and_never_persistent_inputs(tmp_path,monkeypatch):
    p,launch,*_=active_fixture(tmp_path,monkeypatch);policy=ProductReadPolicy(canonical(p))
    scratch=Path(p['root'])/'cache/numba';file=scratch/'generated.nbc'
    assert not policy.allows_read(file)
    with retain_scratch(p,policy=policy):
        file.write_bytes(b'synthetic JIT cache, not actual machine code')
        assert policy.allows_read(file) and policy.allows_write(file)
        assert policy.allows_open(file,reading=True,writing=True)
        for name in ['payload.py','payload.pyc','payload.pyd','payload.dll','weight.pt','weight.ckpt','weight.bin']:
            assert not policy.allows_open(scratch/name,reading=True,writing=True)
        alias=scratch/'foreign.nbi';os.link(Path(p['voice']['reference']),alias)
        with pytest.raises(ValueError):policy.allows_read(alias)
    assert not policy.allows_read(file)
    # No cleanup/adoption: previous generation contents make the next scope fail.
    with pytest.raises(ValueError):
        with retain_scratch(p,policy=policy):pytest.fail('persistent scratch reused')
    assert file.exists()


def test_scratch_supports_installed_numba_probe_atomic_write_and_read_contract(tmp_path,monkeypatch):
    import tempfile
    p,launch,*_=active_fixture(tmp_path,monkeypatch);policy=ProductReadPolicy(canonical(p))
    directory=Path(p['root'])/'cache/numba'
    with retain_scratch(p,policy=policy):
        with pytest.raises(OSError):directory.rename(directory.with_name('numba-swapped'))
        # Same stdlib probe API as _CacheLocator.ensure_cache_path, no Numba import.
        with tempfile.NamedTemporaryFile(dir=directory) as probe:
            assert policy.allows_open(Path(probe.name),reading=True,writing=True)
        for suffix in ['nbi','nbc']:
            final=directory/('synthetic.py310.'+suffix)
            temporary=Path(str(final)+'.tmp.'+'a'*16)
            assert policy.allows_open(temporary,reading=False,writing=True)
            temporary.write_bytes(b'synthetic cache bytes')
            assert policy.allows_write(temporary) and policy.allows_write(final)
            os.replace(temporary,final)
            assert policy.allows_open(final,reading=True,writing=False)
            assert final.read_bytes()==b'synthetic cache bytes'
        for name in ['payload.py.tmp.'+'a'*16,'data.nbc.tmp.unbounded','tmp-too-broad']:
            assert not policy.allows_open(directory/name,reading=True,writing=True)


@pytest.mark.parametrize('change',['pin','import-root','reference','rights','dll-path'])
def test_scratch_cannot_be_promoted_to_code_models_reference_or_authority(tmp_path,change):
    p=candidate(tmp_path);scratch=Path(p['root'])/'cache/torch'
    if change=='pin':p['files'][0]['path']=str(scratch/'interpreter.exe')
    if change=='import-root':p['site_packages']=str(scratch)
    if change=='reference':p['voice']['reference']=str(scratch/'reference.wav')
    if change=='rights':p['rights_records']['sony']=str(scratch/'rights.json')
    if change=='dll-path':p['environment']['PATH']=str(scratch)
    with pytest.raises(ValueError):validate_plan(p,now=NOW,verify_files=False)


def test_scratch_late_reparse_is_rejected_each_access(tmp_path,monkeypatch):
    p,launch,*_=active_fixture(tmp_path,monkeypatch);policy=ProductReadPolicy(canonical(p))
    path=Path(p['root'])/'cache/torch/late.nbi';original=Path.lstat
    with retain_scratch(p,policy=policy):
        path.write_bytes(b'synthetic')
        def stat(leaf,*args,**kwargs):
            info=original(leaf,*args,**kwargs)
            if leaf==path:return SimpleNamespace(st_mode=info.st_mode,st_nlink=info.st_nlink,st_file_attributes=0x400)
            return info
        monkeypatch.setattr(Path,'lstat',stat)
        with pytest.raises(ValueError):policy.allows_read(path)


def test_guard_refuses_scratch_import_search_and_native_library(tmp_path,monkeypatch):
    import importlib.util
    from app.smoke.stage_b_child import install_guard
    from app.smoke.stage_b_diagnostics import GuardRefusal
    p,launch,*_=active_fixture(tmp_path,monkeypatch);policy=ProductReadPolicy(canonical(p));audits=[]
    monkeypatch.setattr(sys,'meta_path',list(sys.meta_path));monkeypatch.setattr(sys,'addaudithook',audits.append)
    monkeypatch.setattr(importlib.util,'find_spec',importlib.util.find_spec)
    for name in list(sys.modules):
        if name=='openai' or name.startswith('openai.'):monkeypatch.delitem(sys.modules,name)
    install_guard(Path(p['root']),[Path(p['root'])],real=True,model_files=[Path(i['path']) for i in p['files']],product_policy=policy)
    scratch=Path(p['root'])/'cache/numba'
    with retain_scratch(p,policy=policy):
        with pytest.raises(GuardRefusal):sys.meta_path[0].find_spec('synthetic_module',[str(scratch)])
        with pytest.raises(GuardRefusal):audits[0]('ctypes.dlopen',(str(scratch/'payload.dll'),))


@pytest.mark.parametrize('directory',['cwd','HOME','TEMP','upstream','site_packages'])
def test_full_launch_directory_retention_refuses_late_reparse(tmp_path,monkeypatch,directory):
    p,launch,*_=active_fixture(tmp_path,monkeypatch)
    target=Path(p[directory] if directory in p else p['environment'][directory])
    original=Path.lstat
    def late(path,*a,**kw):
        info=original(path,*a,**kw)
        if path==target:return SimpleNamespace(st_mode=info.st_mode,st_nlink=info.st_nlink,st_file_attributes=0x400)
        return info
    monkeypatch.setattr(Path,'lstat',late)
    with pytest.raises(ValueError):
        with launch.verification_scope(lambda:False):pytest.fail('launch directory alias admitted')


def test_launch_directories_cannot_be_replaced_while_worker_custody_is_live(tmp_path,monkeypatch):
    p,launch,*_=active_fixture(tmp_path,monkeypatch)
    with launch.verification_scope(lambda:False):
        for value in [p['cwd'],p['upstream'],p['site_packages'],p['environment']['HOME'],p['environment']['TEMP']]:
            path=Path(value)
            with pytest.raises(OSError):path.rename(path.with_name(path.name+'-swapped'))


def test_two_component_os_directory_keeps_physical_checks_without_real_os_access(tmp_path,monkeypatch):
    from app.smoke import paths
    from app.services import fresh_private_directory as fresh
    from app.smoke.tts_source_pin import lexical_path
    p=candidate(tmp_path)
    target=Path(tmp_path.anchor)/'synthetic-os'
    assert len(target.parts)==2
    with pytest.raises(ValueError):lexical_path(target) # Trial roots still require >= 3.
    p['environment']['SystemRoot']=p['environment']['WINDIR']=str(target)
    p['environment']['PATH']=os.pathsep.join([str(tmp_path/'synthetic-os/System32'),str(target)])
    Path(p['pin']).write_bytes(canonical(p))
    validate_plan(p,now=NOW,verify_files=False)
    checked=[];opened=[];closed=[]
    check=paths.check_path
    def inspect(path):
        checked.append(path)
        if path!=target:check(path)
    kernel=paths._kernel32
    class Model:
        def __getattr__(self,name):return getattr(kernel,name)
        def CreateFileW(self,path,access,share,security,disposition,flags,template):
            if access!=0x81:
                return kernel.CreateFileW(path,access,share,security,disposition,flags,template)
            assert share==3 and disposition==3
            opened.append(Path(path));return len(opened)+0x70000000
    monkeypatch.setattr(paths,'check_path',inspect)
    monkeypatch.setattr(paths,'_kernel32',Model())
    monkeypatch.setattr(fresh,'_facts',lambda kernel,handle,path:(handle,str(path)))
    original_close=fresh._close
    def close(kernel,handle,**kwargs):
        if 0x70000000 < handle <= 0x70000000+len(opened):closed.append(handle)
        else:original_close(kernel,handle,**kwargs)  # File leases now close natively too.
    monkeypatch.setattr(fresh,'_close',close)
    with tts_entry_assets.retain_inventory(p):
        assert target in checked and target in opened
    assert len(closed)==len(opened)


@pytest.mark.parametrize('change',['missing','corrupt','hardlink','reparse'])
def test_plan_file_is_exact_retained_input_without_self_hash(tmp_path,monkeypatch,change):
    p,launch,*_=active_fixture(tmp_path,monkeypatch);pin=Path(p['pin'])
    assert pin not in {Path(item['path']) for item in p['files']}
    if change=='missing':pin.unlink()
    if change=='corrupt':pin.write_bytes(pin.read_bytes()+b' ')
    if change=='hardlink':os.link(pin,pin.with_suffix('.alias'))
    if change=='reparse':
        # Bulk checks now bind native HANDLE metadata rather than trusting a
        # repeated pre-open lstat. Inject at that actual observation boundary.
        import ctypes
        from app.smoke import paths
        kernel=paths._kernel32
        class Alias:
            def __getattr__(self,name):return getattr(kernel,name)
            def GetFileInformationByHandleEx(self,handle,kind,value,size):
                result=kernel.GetFileInformationByHandleEx(handle,kind,value,size)
                name=ctypes.create_unicode_buffer(32768)
                length=kernel.GetFinalPathNameByHandleW(handle,name,len(name),0)
                if result and kind==9 and length and name.value[4:]==str(pin):
                    ctypes.cast(value,ctypes.POINTER(paths._FileAttributeTagInfo)).contents.attributes |= 0x400
                return result
        monkeypatch.setattr(paths,'_kernel32',Alias())
    with pytest.raises((ValueError,OSError)):
        with launch.verification_scope(lambda:False):pytest.fail('changed plan admitted')


def test_plan_custody_and_policy_keep_control_file_immutable(tmp_path,monkeypatch):
    p,launch,*_=active_fixture(tmp_path,monkeypatch);pin=Path(p['pin']);policy=ProductReadPolicy(canonical(p))
    assert policy.allows_read(pin) and not policy.allows_write(pin)
    assert not policy.allows_open(pin,reading=True,writing=True)
    with launch.verification_scope(lambda:False):
        with pytest.raises(OSError):pin.write_bytes(b'changed')
        assert pin.read_bytes()==canonical(p)


def test_main_defers_plan_read_to_retained_dependency_scope(tmp_path,monkeypatch):
    p,launch,*_=active_fixture(tmp_path,monkeypatch);calls=[]
    monkeypatch.setattr(tts_real_entry,'_EntryBindings',lambda:object())
    monkeypatch.setattr(tts_real_entry,'assemble_entry',lambda plan,**kw:calls.append(plan))
    monkeypatch.setattr(Path,'read_bytes',lambda *a,**kw:pytest.fail('unchecked early body read'))
    tts_real_entry.main('--reviewed-real',p['root'],p['pin'])
    assert calls==[p]


@pytest.mark.parametrize('change',['start-expiry','source-expiry','stop','revoke'])
def test_resume_rechecks_after_synchronous_authority_callback(tmp_path,monkeypatch,change):
    p,launch,*rest=active_fixture(tmp_path,monkeypatch);clock=rest[-1]
    run=_NativeResources(real_launch=launch)
    run._started=True;run._verification_stack=object();run._assets_verified=True
    run._verified_target=(run.generation,id(launch),launch.plan_bytes)
    run._deadline=time.monotonic()+60;run._verification_deadline=time.monotonic()+10
    run._resume_ready=True;run._resumed=False
    resumed=[]
    run.job=SimpleNamespace(kernel=SimpleNamespace(ResumeThread=lambda h:resumed.append(1) or 1))
    run.process=SimpleNamespace(info=SimpleNamespace(thread=123))
    run._command=();run._cwd=Path(p['cwd']);run._environment={}
    run._validate=lambda *a:run.verification_current(launch)
    def authorize():
        if change=='start-expiry':run._verification_deadline=time.monotonic()-1
        if change=='source-expiry':clock[0]=datetime(2020,1,1,2,tzinfo=NOW.tzinfo)
        if change=='stop':run.stop()
        if change=='revoke':monkeypatch.setattr(tts_real_entry,'_APPROVED_REAL_PIN',None)
        return True
    run.resume(authorize)
    assert not resumed and not run._resumed and run._stop.is_set()


def test_callback_start_expiry_returns_real_suspended_fake_tree(qapp,service_factory,monkeypatch):
    resume=_NativeResources.resume
    def expire_after_authorize(run,authorize):
        def late():
            result=authorize()
            run._verification_deadline=time.monotonic()-1
            return result
        return resume(run,late)
    monkeypatch.setattr(_NativeResources,'resume',expire_after_authorize)
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    results=[];failures=[]
    service.generation_succeeded.connect(results.append);service.generation_failed.connect(failures.append)
    service.generate('synthetic',no_ref=True)
    wait_until(qapp,lambda:bool(results or failures),timeout=12)
    run=service._process.resources
    assert failures and not results and run._created and not run._resumed
    service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    assert run.observe()[0].complete and not run._thread.is_alive()


@pytest.mark.parametrize('outcome',['success','stop','expiry','revoke','timeout','failure','close-hold'])
def test_hash_on_existing_creator_keeps_qt_responsive_and_cleanup_owned(qapp,service_factory,tmp_path,monkeypatch,outcome):
    p,launch,source,sealed,artefacts,clock=active_fixture(tmp_path,monkeypatch)
    entered=threading.Event();gate=threading.Event();closing=threading.Event();release=threading.Event();events=[]
    check=tts_entry_assets.check_item
    def slow(path,item,pin,**kwargs):
        if item['role']=='base':
            events.append(('hash',threading.get_ident()));entered.set()
            while not gate.wait(.005):
                if kwargs['cancelled']():raise ValueError('synthetic verification cancelled')
            if outcome=='failure':raise ValueError('synthetic bad pin')
        return check(path,item,pin,**kwargs)
    monkeypatch.setattr(tts_entry_assets,'check_item',slow)
    @contextmanager
    def scope(run):
        with launch.verification_scope(lambda:run._verification_cancelled() or not launch.admitted()):
            events.append(('held',threading.get_ident()))
            try:yield
            finally:
                if outcome=='close-hold':
                    closing.set();release.wait(10)
                events.append(('release',threading.get_ident()))
    monkeypatch.setattr(_NativeResources,'_verification_scope',scope)
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    results=[];failures=[];ticks=[];timer=QTimer();timer.setInterval(5);timer.timeout.connect(lambda:ticks.append(1));timer.start()
    service.generation_succeeded.connect(results.append);service.generation_failed.connect(failures.append)
    try:
        service.generate('synthetic',no_ref=True)
        wait_until(qapp,lambda:entered.is_set() and len(ticks)>=4,timeout=3)
        run=service._process.resources
        assert run._thread.is_alive() and not run._created and events[0][1]!=threading.get_ident()
        assert not run._assets_verified and not service.is_quiescent()
        if outcome=='stop':service.shutdown()
        if outcome=='expiry':clock[0]=datetime(2020,1,1,2,tzinfo=NOW.tzinfo)
        if outcome=='revoke':monkeypatch.setattr(tts_real_entry,'_APPROVED_REAL_PIN',None)
        if outcome=='timeout':run._verification_deadline=time.monotonic()-1
        gate.set()
        if outcome in {'success','close-hold'}:
            wait_until(qapp,lambda:bool(results or failures),timeout=12)
            assert results and run._assets_verified
            with pytest.raises(OSError):source.write_bytes(sealed)
        service.shutdown()
        if outcome=='close-hold':
            wait_until(qapp,closing.is_set,timeout=12)
            assert not run._assets_verified and not service.is_quiescent() and run._thread.is_alive()
            release.set()
        wait_until(qapp,service.is_quiescent,timeout=12)
        assert run.observe()[0].complete and not run._thread.is_alive() and not run._assets_verified
        if outcome not in {'success','close-hold'}:assert not run._created and not results
    finally:
        gate.set();release.set();timer.stop();service.shutdown()
        wait_until(qapp,service.is_quiescent,timeout=12)
