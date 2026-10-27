"""Prepared startup contract: synthetic files, Mock clocks, fixed Fake only."""
from contextlib import contextmanager, ExitStack
from datetime import datetime
import threading
import time
from types import SimpleNamespace

import pytest

from app.services.tts_native_resources import _NativeResources
from app.services.tts_service import ActivationOwnedTtsRequestContext, TtsFakeWorkerLaunch
from app.smoke import tts_real_entry
from app.smoke.tts_entry_assets import retain_items
from test_tts_technical_four import active_fixture
from test_tts_real_entry import synthetic_catalogue, NOW
from test_tts_personal_contract import personal_candidate
from test_tts_bulk_custody import items_for
from test_tts_service import service_factory, wait_until, make_real_character_manager, wait_for_session_state
from app.models.character_session import CharacterSessionState
from app.services.character_activation_coordinator import CharacterActivationCoordinator


def test_live_retained_recheck_is_creator_scoped_and_not_restorable(tmp_path):
    items=items_for(tmp_path/'items',3)
    with retain_items(items) as current:
        current()
        errors=[]
        def other():
            try:current()
            except ValueError:errors.append(True)
        thread=threading.Thread(target=other)
        thread.start();thread.join(2)
        assert not thread.is_alive() and errors==[True]
        with pytest.raises(OSError):
            (tmp_path/'items/f0.bin').write_bytes(b'not allowed')
    with pytest.raises(ValueError):current()


def test_live_retained_recheck_preserves_runtime_hardlink_rules(tmp_path,record_property):
    import os
    items=items_for(tmp_path/'linked',1)
    source=tmp_path/'linked/f0.bin';alias=tmp_path/'linked/alias.bin'
    os.link(source,alias)
    assert source.stat().st_nlink==2 and os.path.samefile(source,alias)
    with pytest.raises(ValueError,match='^trial asset hardlink refused$'):
        with retain_items([dict(items[0],role='reference')]):pytest.fail('trial hardlink admitted')
    alias_removed=live_rejected=exit_rejected=False
    try:
        with retain_items(items) as current:
            current()
            with pytest.raises(OSError):alias.write_bytes(b'writer through another name refused')
            # Windows can remove another hardlink name without removing this
            # retained name. Share denial alone is not an inventory guarantee.
            try:alias.unlink()
            except OSError:
                current()
            else:
                alias_removed=True
                with pytest.raises(ValueError,match='^retained asset identity changed$'):current()
                live_rejected=True
    except ValueError as error:
        assert alias_removed and live_rejected
        assert str(error)=='retained asset identity changed'
        exit_rejected=True
    assert exit_rejected is alias_removed
    with pytest.raises(ValueError,match='^retained scope is not current on its creator$'):current()
    if not alias_removed:alias.unlink()
    source.write_bytes(b'write succeeds only after custody returned')
    record_property('real_synthetic_hardlink_pairs',1)
    record_property('alias_delete_result','CHANGE_REJECTED' if alias_removed else 'OS_REFUSED')


@pytest.mark.parametrize('changed',[False,True])
def test_retained_link_metadata_recheck_and_release_with_fake_handles(tmp_path,monkeypatch,changed):
    from io import BytesIO
    from app.smoke import paths,stage_b_dependencies as dependencies
    from app.services import fresh_private_directory
    items=items_for(tmp_path/'fake-links',1)
    payload=(tmp_path/'fake-links/f0.bin').read_bytes()
    acquired=[];released=[];live=set();links=[2]
    def opening(*args):
        handle=len(acquired)+1
        acquired.append(handle);live.add(handle)
        return handle
    def closing(handle):
        assert handle in live
        live.remove(handle);released.append(handle)
        return True
    @contextmanager
    def retained(path,buffer,**kwargs):
        handle=opening()
        try:
            with BytesIO(payload) as reader:yield handle,reader
        finally:closing(handle)
    monkeypatch.setattr(paths,'_kernel32',SimpleNamespace(CreateFileW=opening,CloseHandle=closing))
    monkeypatch.setattr(fresh_private_directory,'_facts',lambda kernel,handle,path:(handle,str(path)))
    monkeypatch.setattr(dependencies,'_retained',retained)
    monkeypatch.setattr(dependencies,'_snapshot',lambda *args:(1,'synthetic',len(payload),100,links[0]))
    live_rejected=False
    if changed:
        with pytest.raises(ValueError,match='^retained asset identity changed$'):
            with retain_items(items) as current:
                current();links[0]=1
                with pytest.raises(ValueError,match='^retained asset identity changed$'):current()
                live_rejected=True
        assert live_rejected
    else:
        with retain_items(items) as current:current()
    with pytest.raises(ValueError,match='^retained scope is not current on its creator$'):current()
    assert acquired and len(released)==len(acquired) and len(set(released))==len(released) and not live


def test_creation_veto_runs_after_attributes_before_create_with_fake_kernel():
    from app.smoke.stage_b_process import _DiagnosticProcess
    calls=[]
    def initialize(_buffer,_count,_flags,size):size._obj.value=64;return True
    kernel=SimpleNamespace(InitializeProcThreadAttributeList=initialize,
        UpdateProcThreadAttribute=lambda *_:True,CreateProcessW=lambda *a:calls.append('create') or True,
        DeleteProcThreadAttributeList=lambda *_:calls.append('delete'))
    process=_DiagnosticProcess(kernel)
    def deny():
        assert process._attributes_initialized and process._attributes is not None
        calls.append('veto');return False
    with pytest.raises(Exception):process.start(('fake',),'fake',{},stdio_handles=(11,12,13),before_create=deny)
    assert calls==['veto'] and not process._child_created
    process.close_auxiliary();process.close_auxiliary()
    assert calls==['veto','delete'] and process._attributes is None


def prepared_run(clock,monkeypatch):
    import app.services.tts_native_resources as resources
    monkeypatch.setattr(resources,'time',SimpleNamespace(monotonic=lambda:clock[0]))
    run=_NativeResources(prepared_startup=True)
    run._started=True;run._assets_verified=True;run._verification_stack=object()
    run._prepared_at=clock[0];run._deadline=5000;run.startup_ready_deadline=1200
    run._verification_deadline=clock[0]+5
    run._command=('synthetic',);run._cwd='synthetic';run._environment={}
    run._validate=lambda *args:True
    return run


@pytest.mark.parametrize('advance',[0,4.999,5,5.001])
def test_prepared_hold_is_from_creator_time_not_notification(monkeypatch,advance):
    clock=[10.0];run=prepared_run(clock,monkeypatch)
    clock[0]+=advance
    accepted=run.commit_prepared_start(clock[0],lambda:True)
    assert accepted is (advance<5)
    if accepted:
        assert run._verification_deadline==clock[0]+10
        assert not run.commit_prepared_start(clock[0],lambda:True)


@pytest.mark.parametrize('start',[float('nan'),float('inf'),True,11.0,-1.0])
def test_prepared_start_cannot_reset_clock_with_invalid_or_future_time(monkeypatch,start):
    clock=[10.0];run=prepared_run(clock,monkeypatch)
    assert not run.commit_prepared_start(start,lambda:True)
    assert not run._prepared_continue.is_set()


@pytest.mark.parametrize('remaining',[3600,25])
def test_preparation_registers_owner_before_thread_start_and_clips_deadline(monkeypatch,remaining):
    import app.services.tts_native_resources as resources
    clock=[10.0];run=prepared_run(clock,monkeypatch)
    run._started=False;run._prepared_at=None
    live={};monkeypatch.setattr(resources,'_live',live)
    seen=[]
    def start():
        assert live[run.generation] is run and run._thread_start_invoked
        seen.append(run._verification_deadline)
        raise RuntimeError('synthetic submission return loss')
    run._thread=SimpleNamespace(start=start)
    with pytest.raises(RuntimeError):run.start(('fake',),'fake',{},lambda *a:True,timeout=remaining)
    assert seen==[10+min(300,remaining)]
    assert not run.conclusively_unsubmitted() and live[run.generation] is run
    with pytest.raises(Exception):run.start(('fake',),'fake',{},lambda *a:True)


def test_late_started_delivery_is_not_start_success(monkeypatch):
    clock=[10.0];run=prepared_run(clock,monkeypatch)
    assert run.commit_prepared_start(clock[0],lambda:True)
    run._resumed=True
    clock[0]=19.999;assert run.start_delivery_current()
    clock[0]=20;assert not run.start_delivery_current()


@pytest.mark.parametrize('expire_at',[25,1200])
def test_session_deadline_owns_retirement_and_rejects_late_results(qapp,tmp_path,monkeypatch,expire_at):
    import app.models.character_session as model
    import app.services.character_session_manager as management
    from test_character_session import make_manager_environment,make_profile,emit_preload_success
    clock=[100.0];proxy=SimpleNamespace(monotonic=lambda:clock[0])
    monkeypatch.setattr(model,'time',proxy);monkeypatch.setattr(management,'time',proxy)
    tts,manager=make_manager_environment(tmp_path)
    tts.prepared_startup=True;tts.initialization_deadline=lambda:clock[0]+expire_at
    session=manager.reserve_session(manager.resolve_activation(make_profile('a','voice-a')))
    try:
        manager.begin_session(session)
        assert session.initialization_started_at==100 and session.initialization_deadline==100+expire_at
        assert session.worker_generation is not None
        clock[0]=100+expire_at
        emit_preload_success(tts,session)
        assert session.state is CharacterSessionState.CLOSING
        assert session.failure.code=='session_ready_timeout'
        assert tts.retire_calls and not session.can_accept_speech
        assert not session.runtime_retirement_complete
    finally:manager._initialization_timer.stop()


def test_total_clock_precedes_reentrant_begin_notifications(qapp,tmp_path,monkeypatch):
    import app.models.character_session as model
    import app.services.character_session_manager as management
    from test_character_session import make_manager_environment,make_profile
    clock=[10.0];proxy=SimpleNamespace(monotonic=lambda:clock[0])
    monkeypatch.setattr(model,'time',proxy);monkeypatch.setattr(management,'time',proxy)
    tts,manager=make_manager_environment(tmp_path)
    tts.prepared_startup=True;tts.initialization_deadline=lambda:clock[0]+1200
    session=manager.reserve_session(manager.resolve_activation(make_profile('a','voice-a')))
    manager.current_session_changed.connect(lambda current:clock.__setitem__(0,1210.0))
    try:
        manager.begin_session(session)
        assert session.failure.code=='session_ready_timeout'
        assert not tts.preload_calls and not session.can_accept_speech
    finally:manager._initialization_timer.stop()


def test_ready_linearization_resamples_clock_and_active_does_not_reexpire(tmp_path,monkeypatch):
    import app.models.character_session as model
    from test_character_session import make_spec,make_binding,RUNTIME
    clock=[9.0];monkeypatch.setattr(model,'time',SimpleNamespace(monotonic=lambda:clock[0]))
    session=model.CharacterSession(make_spec(tmp_path/'synthetic.wav'))
    session.worker_generation=1;session.runtime_generation=RUNTIME;session.initialization_deadline=10
    clock[0]=10
    with pytest.raises(RuntimeError):session.activate(make_binding(session))
    assert session.neutral_binding is None and not session.can_accept_speech
    clock[0]=9;session.activate(make_binding(session))
    clock[0]=20;assert session.initialization_current() and session.can_accept_speech


@pytest.mark.parametrize('action',['stop','hold_expire','start_expire','total_expire','deny'])
def test_commit_rechecks_after_authority_callback(monkeypatch,action):
    clock=[10.0];run=prepared_run(clock,monkeypatch)
    def authorize():
        if action=='stop':run.stop()
        if action=='hold_expire':clock[0]+=5
        if action=='start_expire':clock[0]+=10
        if action=='total_expire':run.startup_ready_deadline=clock[0]
        return action!='deny'
    assert not run.commit_prepared_start(clock[0],authorize)
    assert not run._prepared_continue.is_set() and not run._created


def test_validation_cannot_extend_expired_prepared_hold(monkeypatch):
    clock=[10.0];run=prepared_run(clock,monkeypatch)
    def validate(*_):clock[0]=15;return True
    run._validate=validate
    assert not run.commit_prepared_start(10,lambda:True)
    assert run._start_committed_at is None and not run._prepared_continue.is_set()


def test_source_check_cannot_extend_asset_preparation_deadline(monkeypatch):
    clock=[10.0];run=prepared_run(clock,monkeypatch)
    run._prepared_at=None;run._verification_deadline=310
    def admitted():clock[0]=310;return True
    run._real_launch=SimpleNamespace(admitted=admitted)
    with pytest.raises(Exception):run._continue_prepared(lambda:pytest.fail('late recheck'))
    assert run._prepared_at is None and run._verification_deadline==310
    assert run._verification_timeout=='asset_prepare_timeout'


@pytest.mark.parametrize('phase',['prepare','hold','start'])
def test_known_phase_timeout_keeps_fixed_diagnostic_without_late_start(monkeypatch,phase):
    clock=[10.0];run=prepared_run(clock,monkeypatch)
    if phase=='prepare':run._prepared_at=None;run._verification_deadline=310;clock[0]=310
    elif phase=='hold':clock[0]=15
    else:
        assert run.commit_prepared_start(10,lambda:True)
        clock[0]=20
    assert run._verification_cancelled()
    assert run._verification_timeout=={'prepare':'asset_prepare_timeout','hold':'prepared_hold_timeout','start':'process_start_timeout'}[phase]
    assert not run._created


@pytest.mark.parametrize('action',['expire','expire-false','stop'])
def test_final_resume_validation_cannot_cross_deadline_or_stop(monkeypatch,action):
    clock=[10.0];run=prepared_run(clock,monkeypatch)
    assert run.commit_prepared_start(10,lambda:True)
    run._resume_ready=True;run._resumed=False
    calls=[];checks=[]
    run.job=SimpleNamespace(kernel=SimpleNamespace(ResumeThread=lambda _:calls.append(True) or 1))
    run.process=SimpleNamespace(info=SimpleNamespace(thread=object()))
    def validate(*_):
        checks.append(True)
        if len(checks)==2:
            if action.startswith('expire'):clock[0]=20
            else:run.stop()
        return action!='expire-false' or len(checks)!=2
    run._validate=validate
    run.resume(lambda:True)
    assert checks==[True,True] and not calls and not run._resumed
    assert run.observe()[0].primary_failure==('process_start_timeout' if action.startswith('expire') else 'resume_denied_after_authorize')


def test_expired_false_target_is_not_misclassified_as_ordinary_denial(monkeypatch):
    clock=[10.0];run=prepared_run(clock,monkeypatch)
    def validate(*_):clock[0]=15;return False
    run._validate=validate
    assert not run.commit_prepared_start(10,lambda:True)
    assert run._verification_timeout=='prepared_hold_timeout'
    assert not run._prepared_continue.is_set()


@pytest.mark.parametrize('point',['initial','return'])
def test_resume_timeout_is_canonical_before_or_after_os_call(monkeypatch,point):
    clock=[10.0];run=prepared_run(clock,monkeypatch)
    assert run.commit_prepared_start(10,lambda:True)
    run._resume_ready=True;run._resumed=False;calls=[]
    def resume(_):calls.append(True);clock[0]=20;return 1
    run.job=SimpleNamespace(kernel=SimpleNamespace(ResumeThread=resume))
    run.process=SimpleNamespace(info=SimpleNamespace(thread=object()))
    if point=='initial':clock[0]=20
    run.resume(lambda:True)
    assert calls==([] if point=='initial' else [True])
    assert run.observe()[0].primary_failure=='process_start_timeout'
    assert not any(event.kind=='resumed' for event in run.observe()[1])


def test_service_preserves_typed_prepared_timeout_on_crash_signal(qapp,service_factory,monkeypatch):
    from PySide6.QtCore import QProcess
    service=service_factory();failures=[]
    resources=SimpleNamespace(observe=lambda:(SimpleNamespace(primary_failure='process_start_timeout'),()))
    worker=SimpleNamespace(process=SimpleNamespace(resources=resources))
    with monkeypatch.context() as m:
        m.setattr(service,'_prepared_startup',True)
        m.setattr(service,'_worker_callback_may_mutate',lambda _:True)
        m.setattr(service,'_fail_and_force_stop',lambda code,_:failures.append(code))
        service._on_process_error(worker,QProcess.ProcessError.Crashed)
    assert failures==['process_start_timeout']


@pytest.mark.parametrize('phase',['reserved','queued'])
def test_timeout_before_materialization_reuses_exact_preload_retirement(qapp,tmp_path,monkeypatch,phase):
    import app.models.character_session as model
    import app.services.character_session_manager as management
    from test_character_session import make_manager_environment,make_profile
    clock=[10.0];proxy=SimpleNamespace(monotonic=lambda:clock[0])
    monkeypatch.setattr(model,'time',proxy);monkeypatch.setattr(management,'time',proxy)
    tts,manager=make_manager_environment(tmp_path)
    tts.prepared_startup=True;tts.initialization_deadline=lambda:1210
    tts.next_worker_generation=None
    session=manager.reserve_session(manager.resolve_activation(make_profile('a','voice-a')))
    def expire(event):
        if event.stage=='awaiting_asset_preparation':clock[0]=1210;manager._observe_initialization()
    if phase=='reserved':manager.session_event.connect(expire)
    try:
        manager.begin_session(session)
        if phase=='queued':clock[0]=1210;manager._observe_initialization()
        assert not session.can_accept_speech and session.failure.code=='session_ready_timeout'
        if phase=='reserved':
            assert not tts.preload_calls and session.runtime_retirement_complete
        else:
            assert len(tts.retire_preload_calls)==1 and session.retirement_handoff_complete
            from app.services.tts_service import TtsPreloadCancellation
            tts.preload_cancelled.emit(TtsPreloadCancellation(session.preload_attempt_id,'deadline'))
            assert session.runtime_retirement_complete
    finally:manager._initialization_timer.stop()


@pytest.mark.parametrize('change',['source','utc'])
def test_final_ready_checks_live_source_and_utc(qapp,tmp_path,monkeypatch,change):
    import app.models.character_session as model
    import app.services.character_session_manager as management
    from test_character_session import make_manager_environment,make_profile,activate_session
    plan_dir=tmp_path/'plan';plan_dir.mkdir();plan=prepared_candidate(plan_dir)
    wire=tts_real_entry.canonical(plan);utc=[NOW]
    class UTC(datetime):
        @classmethod
        def now(cls,tz=None):return utc[0]
    monkeypatch.setattr(tts_real_entry,'datetime',UTC)
    monkeypatch.setattr(tts_real_entry,'_APPROVED_REAL_PIN',wire)
    launch=tts_real_entry.RealTtsLaunch(wire);assert launch.admitted()
    clock=[10.0];proxy=SimpleNamespace(monotonic=lambda:clock[0])
    monkeypatch.setattr(model,'time',proxy);monkeypatch.setattr(management,'time',proxy)
    env_dir=tmp_path/'session';env_dir.mkdir();tts,manager=make_manager_environment(env_dir)
    tts.prepared_startup=True;tts.initialization_deadline=lambda:1210
    tts.initialization_source_current=launch.admitted
    session=manager.reserve_session(manager.resolve_activation(make_profile('a','voice-a')))
    def revoke(event):
        if event.stage=='neutral_prepare_completed':
            if change=='source':monkeypatch.setattr(tts_real_entry,'_APPROVED_REAL_PIN',None)
            else:utc[0]=datetime(2020,1,1,1,tzinfo=NOW.tzinfo)
    manager.session_event.connect(revoke)
    try:
        manager.begin_session(session);activate_session(tts,session)
        assert not session.can_accept_speech and session.state is CharacterSessionState.CLOSING
        assert session.failure.code=='worker_not_admitted' and tts.retire_calls
    finally:manager._initialization_timer.stop()


def test_unknown_initialization_window_has_safe_status(qapp,tmp_path):
    from test_character_session import make_manager_environment,make_profile
    tts,manager=make_manager_environment(tmp_path);tts.prepared_startup=True
    def unavailable():raise RuntimeError('synthetic window unavailable')
    tts.initialization_deadline=unavailable
    session=manager.reserve_session(manager.resolve_activation(make_profile('a','voice-a')))
    manager.begin_session(session)
    assert session.state is CharacterSessionState.FAILED
    assert manager.startup_status()['remaining'] is None


def test_startup_gui_reports_total_and_unknown_budget_without_overwriting_close(qapp):
    from PySide6.QtWidgets import QMainWindow
    from app.main_window import MainWindow
    window=QMainWindow();window.accepts_new_interactions=True
    try:
        status=dict(stage='asset_preparing',elapsed=74,remaining=1126,state='initializing')
        MainWindow.show_tts_startup_status(window,status)
        text=window.statusBar().currentMessage()
        assert '安全確認中' in text and '01:14' in text and '18:46' in text
        status.update(stage='asset_preparation_failed',remaining=None,state='failed')
        MainWindow.show_tts_startup_status(window,status)
        assert '失敗' in window.statusBar().currentMessage() and '未確認' in window.statusBar().currentMessage()
        window.accepts_new_interactions=False;window.statusBar().showMessage('終了処理中')
        MainWindow.show_tts_startup_status(window,status)
        assert window.statusBar().currentMessage()=='終了処理中'
    finally:window.close();window.deleteLater()


def test_prepared_start_rejection_never_refunds_transport_attempt(qapp,monkeypatch):
    from app.services.tts_native_transport import NativeTtsProcess
    process=NativeTtsProcess(prepared_startup=True)
    checks=[];failures=[]
    monkeypatch.setattr(process,'_admitted',lambda *args:checks.append(True) or False)
    process.errorOccurred.connect(failures.append)
    process.start();process.start()
    assert checks==[True] and len(failures)==2 and process.resources is None
    assert process._start_invocation_consumed
    process.deleteLater()


@pytest.mark.parametrize('kind',['preload','claim','prepare'])
@pytest.mark.parametrize('boundary',['response','terminal'])
def test_individual_deadline_wins_over_undelivered_qtimer(qapp,service_factory,tmp_path,monkeypatch,kind,boundary):
    import app.services.tts_service as module
    clock=[600.0];monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=lambda:clock[0]))
    if kind=='preload':request=module._QueuedPreloadRequest('phase',None)
    elif kind=='claim':request=module._QueuedCharacterClaimRequest('phase','session','runtime',1,module.TtsCharacterVoice.base())
    else:request=module._QueuedPrepareVoiceRequest('phase',module.VoiceReferenceSnapshot.create(tmp_path/'fake.wav',{}),0,False)
    service=service_factory();worker=SimpleNamespace(request_deadline=('phase',600.0),active_request=None)
    failures=[]
    with monkeypatch.context() as m:
        m.setattr(service,'_prepared_startup',True);m.setattr(service,'_current_worker',worker);m.setattr(service,'_active',request)
        m.setattr(service,'_worker_callback_may_mutate',lambda _:True)
        def fail(code,_message):failures.append(code);request.terminal_kind='failed'
        m.setattr(service,'_fail_and_force_stop',fail)
        if boundary=='response':assert not service._handle_response(dict(id='phase',ok=True),worker)
        else:assert not service._claim_terminal(request,'succeeded')
        assert failures==[{'preload':'preload_timeout','claim':'claim_timeout','prepare':'prepare_timeout'}[kind]]
        assert request.terminal_kind=='failed'


def test_prepared_schema_does_not_reinterpret_legacy_pin(tmp_path,monkeypatch):
    plan,launch,*_=active_fixture(tmp_path,monkeypatch)
    assert not launch.prepared_startup
    # Only pure structural checks here; source transitions are regenerated by
    # the existing source-pin tests, never applied to the product source.
    plan['version']=5;plan['startup_contract']='prepared-lease-v1'
    wire=tts_real_entry.canonical(plan)
    other=tts_real_entry.RealTtsLaunch(wire)
    assert other.prepared_startup
    assert not other.admitted()  # Old source bytes cannot authorize this plan.
    assert not tts_real_entry.RealTtsLaunch(b'invalid').prepared_startup


def prepared_candidate(tmp_path):
    plan=personal_candidate(tmp_path)
    plan.update(version=5,startup_contract='prepared-lease-v1')
    plan['timeouts'].update(asset_prepare=300000,prepared_hold=5000,session_ready=1200000)
    from app.smoke.tts_source_pin import transitions
    plan['activation_diff'],plan['reseal_diff']=transitions(plan)
    return plan


@pytest.mark.parametrize('change',[None,'asset_prepare','prepared_hold','session_ready','start','preload','marker','old-schema','extra-timeout'])
def test_new_pin_binds_exact_contract_without_old_authority(tmp_path,change):
    plan=prepared_candidate(tmp_path)
    if change in {'asset_prepare','prepared_hold','session_ready','start','preload'}:plan['timeouts'][change]+=1
    if change=='marker':plan['startup_contract']='cold'
    if change=='old-schema':plan['version']=4
    if change=='extra-timeout':plan['timeouts']['another']=1
    if change is None:
        launch=tts_real_entry.validate_plan(plan,now=NOW,verify_files=False)
        assert launch.prepared_startup and not launch.admitted()
    else:
        with pytest.raises(ValueError):tts_real_entry.validate_plan(plan,now=NOW,verify_files=False)


def start_session(service,tmp_path):
    manager,profiles=make_real_character_manager(service,tmp_path)
    coordinator=CharacterActivationCoordinator()
    plan=manager.resolve_activation(profiles['a'])
    activation=coordinator.accept(plan).attempt
    session=manager.reserve_session(plan)
    assert manager.bind_work_admission(session,activation)
    manager.begin_session(session)
    return manager,session,coordinator,activation


def test_prepared_native_session_keeps_creator_lease_through_return(qapp,service_factory,tmp_path,monkeypatch):
    service=service_factory(**TtsFakeWorkerLaunch.prepared_native_contract_tests().tts_options())
    held=[];events=[]
    @contextmanager
    def scope(run):
        held.append(run.generation);events.append(('enter',threading.get_ident()))
        try:
            def recheck():
                assert held==[run.generation]
                events.append(('recheck',threading.get_ident()))
            yield recheck
        finally:
            events.append(('close',threading.get_ident()));held.remove(run.generation)
    monkeypatch.setattr(_NativeResources,'_verification_scope',scope)
    manager,session,coordinator,activation=start_session(service,tmp_path)
    try:
        wait_for_session_state(manager,session,CharacterSessionState.ACTIVE)
        run=service._process.resources
        assert run._prepared_at is not None and run._start_committed_at>=run._prepared_at
        assert held==[run.generation] and run._created and run._resumed
        assert [x[0] for x in events]==['enter','recheck']
        assert len({x[1] for x in events})==1
    finally:
        service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    assert not held and events[-1][0]=='close'
    assert len({x[1] for x in events})==1 and run.observe()[0].complete


@pytest.mark.parametrize('case',['success','oom','partial','unknown','close_preparing'])
def test_prepared_native_gui_fake_speech_store_and_appclose(qapp,tmp_path,monkeypatch,case):
    import test_tts_first_trial_coordinator as existing
    monkeypatch.setattr(TtsFakeWorkerLaunch,'native_contract_tests',classmethod(lambda cls:cls.prepared_native_contract_tests()))
    existing.test_windows_fake_gui_whole_coordinator(qapp,tmp_path,monkeypatch,case)


@pytest.mark.parametrize('count',[8290,16673])
def test_prepared_native_scale_continuous_leases(qapp,service_factory,tmp_path,monkeypatch,record_property,count):
    import ctypes,msvcrt
    from app.smoke import paths
    from app.smoke.stage_b_dependencies import READ_BUFFER_SIZE
    from test_tts_bulk_custody import KernelProxy
    items=items_for(tmp_path/'scale',count)
    kernel=paths._kernel32;live=set();totals=dict(opened=0,closed=0,crt=0);threads=[];checks=[]
    buffers=[];allocate=ctypes.create_string_buffer
    def buffer(size,*args):
        if size==READ_BUFFER_SIZE:buffers.append(size)
        return allocate(size,*args)
    def opening(*args):
        handle=kernel.CreateFileW(*args)
        if handle not in (None,ctypes.c_void_p(-1).value):
            assert handle not in live;live.add(handle);totals['opened']+=1
        return handle
    def closing(handle):
        assert handle in live
        result=kernel.CloseHandle(handle)
        if result:live.remove(handle);totals['closed']+=1
        return result
    def crt(*_):totals['crt']+=1;pytest.fail('bulk CRT transfer')
    monkeypatch.setattr(paths,'_kernel32',KernelProxy(kernel,CreateFileW=opening,CloseHandle=closing))
    monkeypatch.setattr(msvcrt,'open_osfhandle',crt)
    monkeypatch.setattr(ctypes,'create_string_buffer',buffer)
    @contextmanager
    def scope(resource):
        threads.append(threading.get_ident())
        with ExitStack() as stack:
            retained=[stack.enter_context(retain_items(items,cancelled=resource._verification_cancelled))]
            if count==16673:
                retained.append(stack.enter_context(retain_items(items[:8290],cancelled=resource._verification_cancelled)))
            acquired=totals['opened']
            def recheck():
                for check in retained:check()
                checks.append(threading.get_ident())
                assert totals['opened']==acquired and totals['closed']==0
            yield recheck
            assert live and totals['closed']==0
    monkeypatch.setattr(_NativeResources,'_verification_scope',scope)
    service=service_factory(**TtsFakeWorkerLaunch.prepared_native_contract_tests().tts_options())
    manager,session,coordinator,activation=start_session(service,tmp_path)
    results=[];failures=[]
    service.generation_succeeded.connect(results.append);service.generation_failed.connect(failures.append)
    try:
        wait_until(qapp,lambda:session.state is not CharacterSessionState.INITIALIZING,timeout=330)
        assert session.state is CharacterSessionState.ACTIVE
        run=service._process.resources
        metrics=run.startup_metrics()
        assert metrics['asset_prepare_seconds']<300 and metrics['prepared_hold_seconds']<5
        assert metrics['prepared_start_seconds']<10
        assert live and checks==threads and totals['closed']==0
        service.generate('合成の接続確認',session.spec.neutral.reference_audio,
                         request_id='scale-generation',character_session_id=session.character_session_id,
                         runtime_generation=session.runtime_generation,worker_generation=session.worker_generation)
        wait_until(qapp,lambda:bool(results or failures),timeout=12)
        assert results and not failures and live
    finally:
        service.shutdown();wait_until(qapp,service.is_quiescent,timeout=20)
    assert not live and totals['opened']==totals['closed'] and totals['crt']==0
    assert buffers==[READ_BUFFER_SIZE]*(2 if count==16673 else 1)
    assert service._process.resources.observe()[0].complete
    for key,value in dict(files=count,overlap=8290 if count==16673 else 0,**totals,unreturned=len(live),**metrics).items():
        record_property(key,value)


@pytest.mark.parametrize('action',['cancel','switch','shutdown'])
def test_prepared_native_stop_before_process_creation(qapp,service_factory,tmp_path,monkeypatch,action):
    entered=threading.Event()
    @contextmanager
    def scope(resource):
        entered.set()
        while not resource._stop.wait(.005):
            if resource._verification_cancelled():break
        raise RuntimeError('synthetic preparation cancelled')
        yield
    monkeypatch.setattr(_NativeResources,'_verification_scope',scope)
    service=service_factory(**TtsFakeWorkerLaunch.prepared_native_contract_tests().tts_options())
    manager,session,coordinator,activation=start_session(service,tmp_path)
    try:
        wait_until(qapp,entered.is_set,timeout=5)
        if action=='cancel':
            manager.close_session(session,'session_initialization_failed')
        elif action=='switch':manager.close_current('character_switch')
        else:service.shutdown()
        wait_until(qapp,lambda:service._process._finished_emitted,timeout=12)
        assert not service._process.resources._created and not session.can_accept_speech
    finally:
        service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    assert service._process.resources.observe()[0].complete


def test_prepared_native_denial_after_attributes_returns_auxiliary_once(qapp,service_factory,tmp_path,monkeypatch):
    from app.smoke.stage_b_process import _DiagnosticProcess
    start,close=_DiagnosticProcess.start,_DiagnosticProcess.close_auxiliary
    denied=[];closed=[]
    def starting(process,*args,**kwargs):
        def deny():
            assert process._attributes_initialized and process._attributes is not None
            denied.append(True)
            return False
        kwargs['before_create']=deny
        return start(process,*args,**kwargs)
    def closing(process):
        if process._attributes_initialized:closed.append(True)
        return close(process)
    monkeypatch.setattr(_DiagnosticProcess,'start',starting)
    monkeypatch.setattr(_DiagnosticProcess,'close_auxiliary',closing)
    service=service_factory(**TtsFakeWorkerLaunch.prepared_native_contract_tests().tts_options())
    manager,session,coordinator,activation=start_session(service,tmp_path)
    try:
        wait_until(qapp,lambda:service._process._finished_emitted,timeout=12)
        run=service._process.resources
        assert denied==[True] and closed==[True] and not run._created and not run._resumed
        assert not run.process._attributes_initialized and run.process._attributes is None
    finally:
        service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    snapshot,_=run.observe()
    assert snapshot.complete and snapshot.thread_returned and not run._thread.is_alive()
    assert all(not pipe.pending for pipe in run.pipes.values())
