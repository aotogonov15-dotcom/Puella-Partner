"""Synthetic recipe/clock/source only. Real admission and real assets stay shut."""
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.smoke import tts_first_trial_coordinator as coordinator
from app.smoke.tts_source_pin import render_changes
from app.smoke.tts_entry_assets import retain_items
from test_tts_real_entry import synthetic_catalogue  # existing synthetic catalogue
from test_tts_personal_contract import personal_candidate


NOW = datetime(2020, 1, 1, tzinfo=timezone.utc)
PRIVATE = 'SYNTHETIC_PRIVATE_FAILURE_DO_NOT_PRINT'


@pytest.fixture(name='tmp_path')
def short_case_directory(tmp_path_factory):
    return tmp_path_factory.mktemp('c')


def recipe_for(directory):
    seed = directory/'seed'
    seed.mkdir(parents=True)
    plan = personal_candidate(seed)
    old, root = Path(plan['root']), directory/'fresh'
    evidence = Path(plan['repo'])/'outputs/fresh-evidence'
    evidence.parent.mkdir()
    copies = []
    files = []
    for item in plan['files']:
        if item['role'] in {'base', 'codec', 'tokenizer', 'sony', 'reference', 'hub_ref', 'notice'}:
            if Path(item['path']).name in {'sony-license-facts.json', 'personal-local-decision.json'}:
                continue
            original = Path(item['path'])
            item = dict(item, path=str(root/original.relative_to(old)))
            copies.append(dict(source=str(original), destination=item['path']))
        files.append(item)
    for number in range(10):
        source = seed/('notice-%s.txt' % number)
        source.write_bytes(b'synthetic notice')
        destination = root/'licenses'/source.name
        copies.append(dict(source=str(source), destination=str(destination)))
        files.append(coordinator.pin(destination, source.read_bytes()))
    assert len(copies) == 25
    plan.update(root=str(root), evidence=str(evidence), files=files,
                cwd=str(root/'worker'), pin=str(root/'real-tts-pin.json'),
                started_utc='', expires_utc='')
    plan['voice']['reference'] = str(root/'assets/reference.wav')
    plan['rights_records'] = {k:str(root/Path(v).relative_to(old)) for k,v in plan['rights_records'].items()}
    plan['personal_local']['record'] = str(root/'licenses/personal-local-decision.json')
    for key in ('HOME', 'USERPROFILE', 'TEMP', 'TMP', 'HF_HOME', 'TORCH_HOME', 'NUMBA_CACHE_DIR'):
        plan['environment'][key] = str(root/Path(plan['environment'][key]).relative_to(old))
    plan['argv'] = ['-I','-S','-B',plan['entry'],'--reviewed-real',str(root),plan['pin']]
    parent = seed/'synthetic-parent.dll'
    parent.write_bytes(b'synthetic parent dependency')
    parents=[coordinator.pin(parent,parent.read_bytes(),'dependency')]
    return dict(plan=plan, copies=copies, documents=[], parent_files=parents,
                parent_site=str(seed), trial_id='2'*32, launch_directory=str(directory/'launch'),
                dependency_sets=dict(parent=[p['path']for p in parents],worker=[p['path']for p in plan['files']
                    if p['role']in{'interpreter','entry','source','dependency','dll'}]))


class HoldFrame(BaseException):
    """Synthetic unit sentinel, not proof of a real unknown-handle release."""


class FakeBindings(coordinator.NativeBindings):
    def __init__(self, recipe, mode='success'):
        self.recipe, self.mode = recipe, mode
        self.events = []
        self.current = NOW
        self.gui_calls = 0
        self.active = False
        self.clock_calls = 0
        super().__init__(self.confirmation, self.events.append, writer=self.write)

    def now(self):
        self.clock_calls += 1
        return self.current

    def creation_clock(self):
        return NOW

    @contextmanager
    def launch_directory(self,path):
        from app.services.emergency_files import WindowsPrivacy
        self.launch_path=path
        self.privacy=WindowsPrivacy(strict_release=True)  # existing synthetic substitute
        with self.privacy.fresh_directory(path):yield path

    def recipe_acl(self,handle):
        self.privacy.check(self.launch_path/'recipe.json')

    def write(self, path, data):
        coordinator.exclusive(path, data)
        if self.mode == 'publish_unknown' and path.name == 't0.json':
            raise OSError(PRIVATE)

    @contextmanager
    def parent_scope(self, recipe):
        self.events.append('parent_enter')
        with retain_items(recipe['parent_files']):
            yield
        self.events.append('parent_return')
        if self.mode == 'parent_return_loss':
            raise OSError(PRIVATE)

    @contextmanager
    def active_scope(self, plan):
        self.active = True
        try:
            with super().active_scope(plan):
                yield
        finally:
            self.active = False
            self.events.append('source_return')

    def confirmation(self, stage):
        self.events.append(stage)
        if stage=='before_recipe':
            coordinator.exclusive(self.launch_path/'recipe.json',coordinator.encoded(self.recipe))
            return True
        root = Path(self.recipe['plan']['root'])
        evidence = Path(self.recipe['plan']['evidence'])
        source = Path(coordinator.source_item(self.recipe['plan'])['path'])
        if stage == 'before_t0':
            assert not (evidence/'t0.json').exists()
            return self.mode != 'unavailable'
        if stage == 'before_source_resume':
            if self.mode == 'expired':
                self.current += timedelta(hours=2)
                return True
            if self.mode != 'no_activation':
                source.write_bytes((evidence/'active.review').read_bytes())
            return True
        assert stage == 'after_physical_return' and not self.active
        if self.mode != 'no_reseal':
            source.write_bytes((evidence/'resealed.review').read_bytes())
        return True

    def gui(self, plan):
        self.gui_calls += 1
        if self.mode == 'unknown':
            return dict(physical=False, succeeded=False)
        return dict(physical=True, succeeded=self.mode not in {'oom', 'timeout', 'partial'})

    def hold_unknown(self):
        assert self.active
        self.events.append('unknown_held_before_source_release')
        raise HoldFrame()


def test_preparation_to_publication_source_custody_and_reseal(tmp_path):
    recipe = recipe_for(tmp_path)
    binding = FakeBindings(recipe)
    result = coordinator.coordinate(recipe,binding)
    assert result == dict(status='SUCCEEDED',physical_return=True,resealed=True)
    events = binding.events
    assert events.index('before_t0') < events.index('review_ready') < events.index('before_source_resume')
    assert events.index('source_return') < events.index('reseal_ready') < events.index('parent_return')
    plan = json.loads(Path(recipe['plan']['pin']).read_bytes())
    assert plan['rights']['sony'] == 'UNKNOWN'
    assert binding.gui_calls == 1
    assert Path(coordinator.source_item(plan)['path']).read_bytes().endswith(b'_APPROVED_REAL_PIN = None\n')
    assert not (Path(plan['root'])/'assets/synthetic.wav').exists()
    assert not any(p['path']==recipe['parent_files'][0]['path'] for p in plan['files'])
    # Reentry cannot adopt even this synthetic prepared root or refund T0.
    assert coordinator.coordinate(recipe,binding)['status']=='STOPPED'
    assert binding.gui_calls == 1


@pytest.mark.parametrize('mode',['unavailable','publish_unknown','expired','no_activation','no_reseal','parent_return_loss'])
def test_refusals_keep_failure_evidence_and_never_claim_success(tmp_path,mode,capsys):
    recipe=recipe_for(tmp_path);binding=FakeBindings(recipe,mode)
    result=coordinator.coordinate(recipe,binding)
    assert result['status']=='STOPPED'
    assert not (Path(recipe['plan']['evidence'])/'product-result.json').exists()
    assert PRIVATE not in capsys.readouterr().out
    if mode=='unavailable':
        assert not (Path(recipe['plan']['evidence'])/'t0.json').exists() and binding.clock_calls==0
    if mode=='publish_unknown':
        assert (Path(recipe['plan']['evidence'])/'t0.json').exists() and binding.clock_calls==1
    if mode in {'unavailable','publish_unknown','expired','no_activation'}:
        assert binding.gui_calls==0


@pytest.mark.parametrize('mode',['oom','timeout','partial'])
def test_failed_gui_reseals_only_after_known_return(tmp_path,mode):
    recipe=recipe_for(tmp_path);binding=FakeBindings(recipe,mode)
    result=coordinator.coordinate(recipe,binding)
    assert result==dict(status='STOPPED',physical_return=True,resealed=True)
    assert binding.gui_calls==1


def test_unknown_holds_same_source_scope_without_reseal(tmp_path):
    recipe=recipe_for(tmp_path);binding=FakeBindings(recipe,'unknown')
    with pytest.raises(HoldFrame):coordinator.coordinate(recipe,binding)
    assert 'unknown_held_before_source_release' in binding.events
    assert 'reseal_ready' not in binding.events
    # Sentinel unwinds only this unit fixture; actual primitive does not return.
    assert not (Path(recipe['plan']['evidence'])/'product-result.json').exists()


def test_real_factory_rejects_warmed_alias_before_reload(monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules,'app.smoke.tts_first_trial',SimpleNamespace())
    monkeypatch.setattr(coordinator.importlib,'reload',lambda *_:pytest.fail('warm factory reloaded'))
    with pytest.raises(coordinator.TrialStopped):coordinator.fresh_real_factory(b'{}')


def test_fresh_factory_uses_new_class_and_order(monkeypatch):
    import sys
    monkeypatch.delitem(sys.modules,'app.smoke.tts_first_trial',raising=False)
    events=[]
    class NewLaunch:
        def __init__(self,data):events.append('new-launch')
        def admitted(self):return True
    new=SimpleNamespace(RealTtsLaunch=NewLaunch)
    factory=SimpleNamespace(RealTtsLaunch=NewLaunch)
    def importing(name):
        events.append(name)
        return new if name.endswith('tts_real_entry') else factory
    monkeypatch.setattr(coordinator.importlib,'import_module',importing)
    monkeypatch.setattr(coordinator.importlib,'reload',lambda module:(events.append('reload')or new))
    found,launch=coordinator.fresh_real_factory(b'synthetic')
    assert found is factory and type(launch)is NewLaunch
    assert events==['app.smoke.tts_real_entry','reload','new-launch','app.smoke.tts_first_trial']


@pytest.mark.parametrize('case',['success','oom','timeout','partial','unknown','late_poll_error',
                               'late_exit','late_primary','late_cleanup'])
def test_windows_fake_gui_whole_coordinator(qapp,tmp_path,monkeypatch,case):
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QMessageBox
    from app.smoke.paths import SmokePaths
    from app.smoke import tts_first_trial
    from app.services.offline_responses import FirstTtsTrialStream
    from app.services.tts_native_resources import _NativeResources
    from app.services.tts_service import TtsService
    from app.smoke.paths import IsolationError
    if case.startswith('late_') and case!='late_poll_error':
        from app.smoke.tts_trial_observer import FirstTrialObserver
        from dataclasses import replace
        original=FirstTrialObserver.snapshot
        def recorded_shutdown_failure(observer):
            result=original(observer)
            if result.get('qt_disposed'):
                resource=observer.tts._process.resources
                if case=='late_exit':resource.process.returncode=9
                elif case=='late_primary':resource._snapshot=replace(resource._snapshot,primary_failure='synthetic')
                else:resource._snapshot=replace(resource._snapshot,cleanup_errors=('synthetic',))
            return result
        monkeypatch.setattr(FirstTrialObserver,'snapshot',recorded_shutdown_failure)

    assert qapp.platformName() == 'windows'
    recipe=recipe_for(tmp_path)
    if case in {'oom','timeout'}:
        monkeypatch.setattr(FirstTtsTrialStream,'TEXT','__cuda_oom__' if case=='oom' else '__slow_error__')
    if case=='timeout':
        original=TtsService.__init__
        def short_fake(self,*args,**kwargs):
            assert kwargs.get('fake_worker_launch') is not None
            kwargs['generation_timeout_ms']=80
            original(self,*args,**kwargs)
        monkeypatch.setattr(TtsService,'__init__',short_fake)
    if case=='partial':
        original=_NativeResources._configure_job
        def partial(self):
            original(self)
            raise RuntimeError(PRIVATE)
        monkeypatch.setattr(_NativeResources,'_configure_job',partial)
    held=[False]
    preparing=__import__('threading').Event()
    if case=='close_preparing':
        original_scope=_NativeResources._verification_scope
        @contextmanager
        def preparing_scope(resource):
            with original_scope(resource) as check:
                preparing.set()
                while not resource._stop.wait(.005):
                    if resource._verification_cancelled():break
                raise IsolationError('synthetic close during preparation')
                yield check
        monkeypatch.setattr(_NativeResources,'_verification_scope',preparing_scope)
    if case=='unknown':
        original=_NativeResources.poll_return
        def unknown(self):
            if held[0]:raise IsolationError('synthetic unknown witness')
            return original(self)
        monkeypatch.setattr(_NativeResources,'poll_return',unknown)
    observations=[]
    monkeypatch.setattr(QMessageBox,'question',lambda *_a,**_k:QMessageBox.StandardButton.Yes)
    class QtBindings(FakeBindings):
        def gui(self,plan):
            self.gui_calls+=1
            def drive(app,graph,observer,stop):
                window,close,sessions,orchestrator=graph
                startup=window.persistent_startup
                stage=['startup']
                timer=QTimer(window);timer.setInterval(10)
                def release():
                    assert self.active and 'reseal_ready' not in self.events
                    assert not (Path(plan['evidence'])/'product-result.json').exists()
                    observations.append('unknown_blocked_before_release')
                    held[0]=False
                def tick():
                    if close.is_closing:return
                    if case=='close_preparing' and preparing.is_set():
                        observations.append('close_owned_preparation')
                        stage[0]='closing';window.close()
                        assert not window.product_composition.tts.is_quiescent()
                        return
                    if stage[0]=='startup' and startup.settings is not None and startup._start_result is not None:
                        if startup.page=='title':startup.title_screen.enter.click()
                        stage[0]='selecting'
                        startup.select_character(startup.profiles['smoke-test'],text_only=False)
                    elif stage[0]=='selecting' and startup.page=='create_main':
                        stage[0]='ready';startup.create_main()
                    elif stage[0]=='ready' and startup.sending_ready:
                        stage[0]='sent'
                        window.message_input.setText('合成の接続確認')
                        QTest.mouseClick(window.send_button,Qt.MouseButton.LeftButton)
                    elif stage[0]=='sent' and observer.counts['playback_finished']==1:
                        stage[0]='closing'
                        if case=='late_poll_error':
                            # No subsequent coordinator tick may be assumed.
                            window.product_composition.tts._process.poll_error=OSError(PRIVATE)
                        if case=='unknown':
                            held[0]=True
                            QTimer.singleShot(120,app,release)
                        window.close()
                timer.timeout.connect(tick);timer.start()
                QTimer.singleShot(15000,window,stop)  # fixture watchdog uses existing close, never quit
            result=coordinator.run_gui(plan,factory=tts_first_trial,paths=SmokePaths(plan['root']),
                                       drive=drive,now=self.now)
            observations.append(result)
            return result
    binding=QtBindings(recipe)
    result=coordinator.launch(Path(recipe['launch_directory']),binding.confirmation,binding.events.append,
                              bindings_type=lambda *_:binding)
    assert result['physical_return'] and result['resealed']
    assert result['status']==('SUCCEEDED' if case=='success' else 'STOPPED')
    assert binding.gui_calls==1
    product=json.loads(Path(recipe['plan']['evidence'],'product-result.json').read_bytes())
    assert product['launch_return_pending'] is True
    assert result['outer_returned'] is True
    gui=observations[-1]
    assert gui['physical']
    assert gui['process_tree_returned'] and gui['pipes_returned'] and gui['thread_returned']
    if case=='success':assert gui['saved'] and gui['displayed']
    if case=='unknown':assert 'unknown_blocked_before_release' in observations
    if case=='close_preparing':assert 'close_owned_preparation' in observations
    if case=='late_poll_error':assert gui['poll_unknown']
    if case in {'late_exit','late_primary','late_cleanup'}:assert gui['native_failed']
    if case in {'oom','timeout','partial'}:assert gui['close_requests']==1


def test_before_copy_capacity_source_and_destination_refusals(tmp_path,monkeypatch):
    recipe=recipe_for(tmp_path)
    monkeypatch.setattr(coordinator.shutil,'disk_usage',lambda _:SimpleNamespace(free=0))
    binding=FakeBindings(recipe)
    assert coordinator.coordinate(recipe,binding)['status']=='STOPPED'
    assert not Path(recipe['plan']['root']).exists()
    assert not Path(recipe['plan']['evidence']).exists()
    assert binding.clock_calls==binding.gui_calls==0


def test_partial_composition_uses_captured_owner_once(qapp,tmp_path):
    calls=[]
    root=SimpleNamespace(qt_disposed=False)
    def abort():calls.append('abort');root.qt_disposed=True
    root.abort_factory=abort
    def failing(app,paths,composition_observer):
        composition_observer(root)
        raise RuntimeError(PRIVATE)
    factory=SimpleNamespace(compose_fake_first_trial=failing)
    result=coordinator.run_gui({},factory=factory,paths=object())
    assert result['physical'] and not result['succeeded'] and calls==['abort']


def test_runtime_fd_output_is_private_and_restored(tmp_path):
    import os
    directory=tmp_path/'evidence';directory.mkdir()
    binding=coordinator.NativeBindings(None,None)
    with binding.runtime_scope({'plan':{'evidence':str(directory)}}):
        os.write(1,PRIVATE.encode());os.write(2,PRIVATE.encode())
    assert (directory/'parent-runtime.private.log').read_bytes()==(PRIVATE*2).encode()


def test_t0_publication_never_replaces_previous_record(tmp_path):
    recipe=recipe_for(tmp_path);binding=FakeBindings(recipe)
    assert coordinator.coordinate(recipe,binding)['status']=='SUCCEEDED'
    plan=json.loads(Path(recipe['plan']['pin']).read_bytes())
    before=Path(plan['evidence'],'t0.json').read_bytes()
    with pytest.raises(coordinator.TrialStopped):coordinator.publish_window(plan,NOW+timedelta(seconds=1))
    assert Path(plan['evidence'],'t0.json').read_bytes()==before


@pytest.mark.parametrize('field',['destination','document','pin'])
def test_lexical_escapes_refused_before_private_creation(tmp_path,field):
    recipe=recipe_for(tmp_path);root=Path(recipe['plan']['root'])
    escaped=str(root/'licenses/../../escaped')
    if field=='destination':recipe['copies'][-1]['destination']=escaped
    elif field=='document':recipe['documents']=[dict(path=escaped,text='synthetic')]
    else:recipe['plan']['pin']=escaped
    result=coordinator.coordinate(recipe,FakeBindings(recipe))
    assert result['status']=='STOPPED'
    assert not root.exists() and not Path(recipe['plan']['evidence']).exists()


def test_copy_close_unknown_holds_writer_before_any_custody_return(tmp_path,monkeypatch):
    from app.services import fresh_private_directory
    recipe=recipe_for(tmp_path);binding=FakeBindings(recipe)
    destination=Path(recipe['copies'][0]['destination'])
    opened=[];close_calls=[];held=[]
    real_open=Path.open
    class UnknownClose:
        def __getattr__(self,name):return getattr(opened[0],name)
        def close(self):close_calls.append(1);raise OSError(PRIVATE)
    def opening(path,*args,**kwargs):
        file=real_open(path,*args,**kwargs)
        if path==destination and args==('xb',):
            opened.append(file);return UnknownClose()
        return file
    def hold():
        assert not opened[0].closed and 'parent_return' not in binding.events
        assert binding.clock_calls==binding.gui_calls==0
        assert not Path(recipe['plan']['evidence'],'t0.json').exists()
        held.append(True);raise HoldFrame()
    monkeypatch.setattr(Path,'open',opening)
    monkeypatch.setattr(fresh_private_directory,'_hold_unknown',hold)
    try:
        with pytest.raises(HoldFrame):coordinator.coordinate(recipe,binding)
        assert held==[True] and close_calls==[1]
    finally:
        # Unit sentinel unwinds; never a production UNKNOWN recovery rule.
        for file in opened:file.close()


@pytest.mark.parametrize('mode',['acl','noncanonical','stale_t0','preexisting'])
def test_launch_recipe_refusals_precede_copy_and_t0(tmp_path,mode):
    recipe=recipe_for(tmp_path)
    class Refusing(FakeBindings):
        def recipe_acl(self,handle):
            super().recipe_acl(handle)
            if mode=='acl':raise OSError(PRIVATE)
        def confirmation(self,stage):
            if stage=='before_recipe':
                if mode=='stale_t0':self.recipe['plan']['started_utc']='2020-01-01T00:00:00Z'
                data=coordinator.encoded(self.recipe)+(b'\n'if mode=='noncanonical'else b'')
                coordinator.exclusive(self.launch_path/'recipe.json',data)
                return True
            return super().confirmation(stage)
    binding=Refusing(recipe)
    if mode=='preexisting':Path(recipe['launch_directory']).mkdir()
    result=coordinator.launch(Path(recipe['launch_directory']),binding.confirmation,binding.events.append,
                              bindings_type=lambda *_:binding)
    assert result['status']=='STOPPED' and result['outer_returned']
    assert binding.clock_calls==binding.gui_calls==0
    assert not Path(recipe['plan']['root']).exists() and not Path(recipe['plan']['evidence']).exists()


@pytest.mark.parametrize('mode',['success','noncanonical','oversize','stale_t0','wrong_executable',
    'existing','acl','record','record_links','identity','write','readback'])
def test_bounded_recipe_save_refusals_preserve_inputs_without_execution(tmp_path,monkeypatch,mode):
    import ctypes
    from ctypes import wintypes
    import io
    import sys
    from app.services import emergency_files,fresh_private_directory
    from app.smoke import stage_b_dependencies
    recipe=recipe_for(tmp_path)
    repo=Path(recipe['plan']['repo'])
    launch=repo/'outputs/launch';launch.mkdir()
    recipe['launch_directory']=str(launch)
    recipe['plan']['interpreter']=sys.executable
    monkeypatch.setattr(coordinator,'__file__',str(repo/'app/smoke/tts_first_trial_coordinator.py'))
    created=coordinator.encoded(dict(created_utc='2020-01-01T00:00:00Z',
        retain_until_utc='2020-01-31T00:00:00Z',automatic_delete_authorized=False))
    (launch/'launch-created.json').write_bytes(created if mode!='record'else b'{}')
    target=launch/'recipe.json'
    if mode=='existing':target.write_bytes(b'previous-synthetic-recipe')
    if mode=='stale_t0':recipe['plan']['started_utc']='2020-01-01T00:00:00Z'
    if mode=='wrong_executable':recipe['plan']['interpreter']=str(tmp_path/'not-python.exe')
    raw=coordinator.encoded(recipe)
    if mode=='noncanonical':raw+=b'\n'
    if mode=='oversize':raw=b'x'*(coordinator.MAX_RECIPE+1)
    class Privacy:
        def __init__(self,**_):
            self.k=ctypes.WinDLL('kernel32',use_last_error=True)
            self.k.CloseHandle.argtypes=[wintypes.HANDLE]
    monkeypatch.setattr(emergency_files,'WindowsPrivacy',Privacy)
    writes=[];acl=[]
    class Binding(coordinator.NativeBindings):
        def recipe_input_acl(self,handle,*,directory=False):
            acl.append(directory)
            if mode=='acl':raise OSError(PRIVATE)
    binding=Binding(None,None)
    def writer(path,data):
        writes.append(path)
        if mode=='write':
            coordinator.exclusive(path,data[:7]);raise OSError(PRIVATE)
        coordinator.exclusive(path,data+(b'changed'if mode=='readback'else b''))
    binding.writer=writer
    snapshot=stage_b_dependencies._snapshot
    def observed(handle,file,path):
        values=snapshot(handle,file,path)
        return (*values[:4],2) if mode=='record_links'and path.name=='launch-created.json'else values
    monkeypatch.setattr(stage_b_dependencies,'_snapshot',observed)
    facts=fresh_private_directory._facts
    def changed(kernel,handle,path):
        result=facts(kernel,handle,path)
        return (result[0]+1,result[1]) if mode=='identity'and path==launch and writes else result
    monkeypatch.setattr(fresh_private_directory,'_facts',changed)
    result=coordinator.save_private_recipe(launch,io.BytesIO(raw),bindings_type=lambda *_:binding)
    assert result['status']==('RECIPE_SAVED'if mode=='success'else 'STOPPED')
    assert result['outer_returned'] and len(writes)<=1
    assert PRIVATE not in json.dumps(result)
    if mode!='success':assert type(result['source_line'])is int and result['source_line']>0
    assert not Path(recipe['plan']['root']).exists() and not Path(recipe['plan']['evidence']).exists()
    if mode in {'success','identity','write','readback'}:assert len(writes)==1 and acl[0]is True
    if mode=='existing':assert target.read_bytes()==b'previous-synthetic-recipe'
    if mode in {'noncanonical','oversize','stale_t0','wrong_executable','acl','record','record_links'}:
        assert not target.exists() and not writes
    # Read scopes really returned; same synthetic record can be reopened to write.
    (launch/'launch-created.json').write_bytes((launch/'launch-created.json').read_bytes())


def test_failure_close_claims_before_synchronous_reentry():
    class Signal:
        def __init__(self):self.slots=[]
        def connect(self,slot):self.slots.append(slot)
        def emit(self):
            for slot in self.slots:slot()
    names=('preload_failed','preload_cancelled','character_claim_failed','character_claim_cancelled',
           'prepare_failed','prepare_cancelled','generation_failed','generation_cancelled','runtime_lost')
    tts=SimpleNamespace(**{name:Signal() for name in names})
    player=SimpleNamespace(playback_failed=Signal(),source_release_failed=Signal())
    calls=[]
    close=SimpleNamespace(is_closing=False)
    close.request_close=lambda:(calls.append('close'),tts.generation_failed.emit())
    window=SimpleNamespace(product_composition=SimpleNamespace(tts=tts,player=player))
    facts,stop=coordinator.failure_close((window,close,None,None))
    tts.preload_failed.emit();player.playback_failed.emit();stop()
    assert facts==dict(failed=True,close_requests=1) and calls==['close']
