"""Temporary synthetic bytes only; actual Windows handles, no SID/ACL/GPU."""
from pathlib import Path
from types import SimpleNamespace
import hashlib
import os
import pytest

from test_tts_real_entry import candidate, NOW, synthetic_catalogue
from app.smoke.tts_real_entry import validate_plan, canonical, RealTtsNotAuthorized, _EntryBindings
from app.smoke.tts_entry_assets import retain_inventory, check_pin_stream
from app.smoke.tts_entry_policy import ProductReadPolicy


@pytest.fixture(name='tmp_path')
def short_case_directory(tmp_path_factory):
    return tmp_path_factory.mktemp('a')


@pytest.mark.parametrize('change', ['sony-missing','sony-extra','revision','reference','notice','rights-record','unknown-role','old-version','lexical-path','env-traversal','extra-cache','base-repin','role-smuggling'])
def test_asset_closure_is_not_an_arbitrary_self_pinned_file_list(tmp_path, change):
    plan=candidate(tmp_path)
    if change=='sony-missing':plan['files']=[p for p in plan['files'] if not p['path'].endswith('enc_c.ckpt')]
    if change=='sony-extra':
        item=dict(next(p for p in plan['files'] if p['role']=='sony'));item['path']=str(tmp_path/'other.ckpt')
        Path(item['path']).write_bytes(b'synthetic-sony');plan['files'].append(item)
    if change=='revision':
        item=next(p for p in plan['files'] if p['role']=='hub_ref');Path(item['path']).write_bytes(b'0'*40)
        item.update(size=40,sha256=hashlib.sha256(b'0'*40).hexdigest())
    if change=='reference':plan['files']=[p for p in plan['files'] if p['role']!='reference']
    if change=='notice':next(p for p in plan['files'] if p['role']=='notice')['role']='source'
    if change=='rights-record':plan['rights_records']['sony']='not-pinned'
    if change=='unknown-role':plan['files'][0]['role']='arbitrary'
    if change=='old-version':plan['version']=1
    if change=='lexical-path':plan['files'][0]['path']=plan['root']+'/worker/../interpreter'
    if change=='env-traversal':plan['environment']['HOME']=plan['root']+'/../ambient-home'
    if change=='extra-cache':(Path(plan['root'])/'cache/hf/hub/unpinned.bin').write_bytes(b'unknown')
    if change=='base-repin':
        item=next(p for p in plan['files'] if p['role']=='base');Path(item['path']).write_bytes(b'other-base')
        item.update(size=10,sha256=hashlib.sha256(b'other-base').hexdigest())
    if change=='role-smuggling':
        path=Path(plan['root'])/'Models/extra.ckpt';path.write_bytes(b'extra')
        plan['files'].append(dict(role='dependency',path=str(path),size=5,sha256=hashlib.sha256(b'extra').hexdigest(),kind='raw'))
    with pytest.raises((ValueError,OSError)):validate_plan(plan,now=NOW)


def test_product_profile_cannot_authorize_itself_or_change_stage_b_default(tmp_path):
    from app.smoke.stage_b_child import install_guard
    from app.smoke.stage_b_diagnostics import GuardRefusal
    p=candidate(tmp_path);policy=ProductReadPolicy(canonical(p))
    assert not policy.authorized()
    # Refusal precedes meta_path / audit side effects, even with a valid candidate.
    import sys
    before=list(sys.meta_path)
    with pytest.raises(GuardRefusal):install_guard(Path(p['root']),[],real=True,product_policy=policy)
    assert sys.meta_path==before
    with pytest.raises(RealTtsNotAuthorized):_EntryBindings()


def test_product_policy_is_exact_for_reads_and_keeps_all_assets_immutable(tmp_path):
    p=candidate(tmp_path);policy=ProductReadPolicy(canonical(p));root=Path(p['root'])
    for item in p['files']:
        assert policy.allows_read(item['path'])
        assert not policy.allows_write(item['path'])
    for name in ['cache/hf/hub','Models','assets','licenses']:
        assert not policy.allows_write(root/name/'new')
        assert not policy.allows_write(root/name)
    assert not policy.allows_read(root/'worker/unlisted.py')
    assert not policy.allows_write(root.parent/'outside')
    assert not policy.allows_write(root)
    assert policy.allows_write(root/'wav/generated.wav')
    assert not policy.allows_write(root/'cache/numba/runtime-cache') # No live fresh-scratch scope yet.
    assert policy.allows_directory(root/'Models')


@pytest.mark.parametrize('product',[False,True])
def test_existing_guard_hooks_apply_distinct_diagnostic_and_product_profiles(tmp_path,monkeypatch,product):
    import sys,importlib.util
    from app.smoke.stage_b_child import install_guard
    from app.smoke.stage_b_diagnostics import GuardRefusal
    p=candidate(tmp_path);root=Path(p['root']);audits=[]
    # Capture only the inner hook. The runner's already-installed outer native
    # guard remains live. No model import, socket, registry or activation occurs.
    monkeypatch.setattr(sys,'meta_path',list(sys.meta_path))
    monkeypatch.setattr(sys,'addaudithook',audits.append)
    monkeypatch.setattr(importlib.util,'find_spec',importlib.util.find_spec)
    for name in list(sys.modules):
        if name=='openai' or name.startswith('openai.'):
            monkeypatch.delitem(sys.modules,name)
    monkeypatch.setattr(ProductReadPolicy,'authorized',lambda self:True) # Synthetic source gate ONLY.
    policy=ProductReadPolicy(canonical(p)) if product else None
    install_guard(root,[root],real=True,model_files=[Path(f['path']) for f in p['files'] if product or f['role']!='sony'],product_policy=policy)
    boundary=sys.meta_path[0];audit=audits[0]
    for module in ['irodori_tts.voice_engine','irodori_tts.inference_runtime','irodori_tts.watermark','silentcipher.server']:
        if product:assert boundary.find_spec(module) is None
        else:
            with pytest.raises(GuardRefusal):boundary.find_spec(module)
    with pytest.raises(GuardRefusal):boundary.find_spec('openai')
    sony=next(f['path'] for f in p['files'] if f['role']=='sony')
    if product:audit('open',(sony,'r',os.O_RDONLY))
    else:
        with pytest.raises(GuardRefusal):audit('open',(sony,'r',os.O_RDONLY))
    for event,args in [('open',(str(root/'Models/unpinned.ckpt'),'r',0)),
                       ('open',(p['voice']['reference'],'w',os.O_WRONLY|os.O_TRUNC)),
                       ('os.rename',(p['voice']['reference'],str(root/'stolen.wav'))),
                       ('socket.connect',()),('winreg.OpenKey',()),('subprocess.Popen',())]:
        if not product and event in {'open','os.rename'} and 'reference' in str(args):continue
        with pytest.raises(GuardRefusal):audit(event,args)
    if product:
        audit('open',(str(root/'wav/generated.wav'),'w',os.O_WRONLY|os.O_CREAT))
        for path in (root/'worker/unpinned.py',root/'worker/unpinned.ckpt',root/'cache/numba/cache.dat'):
            with pytest.raises(GuardRefusal):audit('open',(str(path),'r+',os.O_RDWR))


def test_pin_hashing_streams_without_whole_model_allocation(tmp_path, monkeypatch):
    path=tmp_path/'synthetic.bin';data=b'synthetic'*1000000;path.write_bytes(data)
    monkeypatch.setattr(Path,'read_bytes',lambda self:pytest.fail('whole file allocation'))
    check_pin_stream(path,len(data),hashlib.sha256(data).hexdigest())
    with pytest.raises(ValueError):check_pin_stream(path,len(data)+1,hashlib.sha256(data).hexdigest())


def test_windows_custody_denies_write_delete_and_parent_swap_until_scope_returns(tmp_path):
    p=candidate(tmp_path);validate_plan(p,now=NOW)
    leaf=Path(p['voice']['reference']);parent=leaf.parent
    with retain_inventory(p):
        assert leaf.read_bytes()==b'synthetic-reference'
        with pytest.raises(OSError):leaf.write_bytes(b'changed')
        with pytest.raises(OSError):leaf.unlink()
        with pytest.raises(OSError):parent.rename(parent.with_name('replaced-assets'))
    leaf.write_bytes(b'after-return')
    assert leaf.read_bytes()==b'after-return'


def test_partial_custody_failure_releases_only_this_scope(tmp_path):
    p=candidate(tmp_path);p['files'][-1]['sha256']='0'*64
    with pytest.raises(ValueError):
        with retain_inventory(p):pytest.fail('corrupt asset admitted')
    # Partial exit did not repair/delete/adopt anything; handles were returned.
    for item in p['files']:
        path=Path(item['path']);data=path.read_bytes();path.write_bytes(data)


def test_trial_asset_hardlink_is_refused_under_retained_handle(tmp_path):
    p=candidate(tmp_path);ref=Path(p['voice']['reference'])
    os.link(ref,tmp_path/'alias.wav')
    with pytest.raises(ValueError):
        with retain_inventory(p):pytest.fail('hardlink admitted')
    assert ref.exists()


def test_readonly_runtime_leaf_hardlink_remains_supported(tmp_path):
    p=candidate(tmp_path);leaf=Path(next(i['path'] for i in p['files'] if i['role']=='dependency'))
    os.link(leaf,tmp_path/'runtime-alias')
    validate_plan(p,now=NOW)
    with retain_inventory(p):
        assert leaf.read_bytes()==b'synthetic-dependency'
        with pytest.raises(OSError):(tmp_path/'runtime-alias').write_bytes(b'wrong')


def test_descriptor_adoption_unknown_never_closes_or_retries_handle(tmp_path,monkeypatch):
    from app.smoke import stage_b_dependencies
    from app.smoke import paths
    from app.services import fresh_private_directory
    import msvcrt
    events=[]
    class Held(BaseException):pass
    monkeypatch.setattr(paths,'_kernel32',SimpleNamespace(CreateFileW=lambda *a:123456,
                                                       CloseHandle=lambda *a:events.append('close')))
    def adopt(*a):events.append('adopted-then-lost');raise RuntimeError('synthetic return loss')
    monkeypatch.setattr(msvcrt,'open_osfhandle',adopt)
    def held():events.append('held-unknown');raise Held()
    monkeypatch.setattr(fresh_private_directory,'_hold_unknown',held)
    with pytest.raises(Held):
        with stage_b_dependencies._opened(tmp_path/'synthetic',strict_release=True):pytest.fail('unproven adoption')
    assert events==['adopted-then-lost','held-unknown']


@pytest.mark.parametrize('phase',['create','fdopen','close'])
def test_native_handoff_or_close_unknown_retains_same_frame(tmp_path,monkeypatch,phase):
    from app.smoke import stage_b_dependencies
    from app.smoke import paths
    from app.services import fresh_private_directory
    import msvcrt
    events=[]
    class Held(BaseException):pass
    def lost(*args):events.append(phase+'-return-lost');raise RuntimeError('synthetic unknown')
    def held():events.append('held-unknown');raise Held()
    monkeypatch.setattr(fresh_private_directory,'_hold_unknown',held)
    monkeypatch.setattr(paths,'_kernel32',SimpleNamespace(CreateFileW=lost if phase=='create' else lambda *a:123456,
                                                       CloseHandle=lambda *a:events.append('native-close')))
    monkeypatch.setattr(msvcrt,'open_osfhandle',lambda *a:765432)
    class File:
        def close(self):events.append('file-close');raise RuntimeError('close return lost')
    monkeypatch.setattr(os,'fdopen',lost if phase=='fdopen' else lambda *a:File())
    with pytest.raises(Held):
        with stage_b_dependencies._opened(tmp_path/'synthetic',strict_release=True):
            events.append('scope-entered')
    expected=['scope-entered','file-close','held-unknown'] if phase=='close' else [phase+'-return-lost','held-unknown']
    assert events==expected


def test_custody_scope_encloses_worker_and_dependency_teardown(tmp_path,monkeypatch):
    from contextlib import contextmanager
    from app.smoke import tts_real_entry, tts_entry_assets
    p=candidate(tmp_path);events=[]
    adapter=_EntryBindings.__new__(_EntryBindings)
    monkeypatch.setattr(adapter,'_check',lambda *args:None) # Effects stay Synthetic.
    @contextmanager
    def retain(plan,**kwargs):
        events.append('held')
        try:yield
        finally:events.append('released')
    monkeypatch.setattr(tts_entry_assets,'retain_inventory',retain)
    adapter._policy=ProductReadPolicy(canonical(p))
    monkeypatch.setattr(ProductReadPolicy,'authorized',lambda self:True)
    @contextmanager
    def dll(path):
        events.append('dll-open')
        try:yield
        finally:events.append('dll-close')
    monkeypatch.setattr(os,'add_dll_directory',dll)
    with adapter.dependency_scope(p):events.append('worker-loop')
    assert events==['held','dll-open','worker-loop','dll-close','released']


def test_windows_retained_pe_inspection_borrows_same_handle_and_expires(tmp_path):
    """Requires a separately approved Native host run; never loads this image."""
    from test_tts_runtime_dependencies import pe_image
    from app.smoke.tts_runtime_dependencies import inspect_pe
    from app.smoke.tts_entry_assets import retain_items
    path=tmp_path/'synthetic.dll';data=pe_image('unresolved.dll');path.write_bytes(data)
    item=dict(path=str(path),role='dll',kind='raw',size=len(data),sha256=hashlib.sha256(data).hexdigest())
    borrowed=[]
    def inspect(read):
        borrowed.append(read)
        facts=inspect_pe(lambda offset,size:read(path,offset,size),len(data))
        assert facts.edges==( ('import','unresolved.dll'), )
    with retain_items([item],inspect=inspect) as recheck:
        recheck()
        with pytest.raises(OSError):path.write_bytes(b'changed')
        with pytest.raises(ValueError):borrowed[0](path,0,2)
    with pytest.raises(ValueError):borrowed[0](path,0,2)
    path.write_bytes(data)  # Same owner returned custody; no retained HANDLE.
