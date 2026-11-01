"""Windows real Qt, guarded stdlib Fake; no real runtime or asset access."""
import time
import traceback
import json
import subprocess
import sys
import threading
from pathlib import Path
import pytest
from shiboken6 import isValid
from app.services.tts_native_resources import _NativeResources
from app.smoke.paths import IsolationError
from app.smoke.stage_b_process import _DiagnosticProcess
from app.models.character_session import CharacterSessionState
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from test_tts_service import make_real_character_manager, wait_for_session_state

from app.services.tts_service import TtsFakeWorkerLaunch
from test_tts_service import service_factory, reference_audio, wait_until
from scripts.native_request_diagnostics import RequestObserver, run_journal, quiet


@pytest.fixture(autouse=True)
def request_diagnostic(request, monkeypatch):
    if request.node.originalname != 'test_native_failure_timeout_and_protocol_close_without_restart':
        yield None
        return
    import os
    root = Path(os.environ['PUELLA_NATIVE_TEST_ROOT'])
    journal = quiet(run_journal, root)
    observer = quiet(RequestObserver, journal) if journal is not None else None
    if observer is not None:
        quiet(observer.install, monkeypatch)
    try:
        yield observer
    finally:
        quiet(lambda: observer.close())
        quiet(lambda: journal.save(root))  # after service_factory's existing teardown


@pytest.mark.parametrize('code',[0,5,87])
def test_pipe_server_error_is_retained_before_cleanup_without_retry(monkeypatch,code):
    import ctypes
    from types import SimpleNamespace
    from app.smoke.tts_native_pipe import Pipe, INVALID
    calls=[]
    def convert(sddl,revision,pointer,size):
        assert sddl=='D:P(A;;GA;;;SY)(A;;GA;;;OW)' and revision==1 and size is None
        pointer._obj.value=123  # Synthetic descriptor, never passed to Windows.
        return True
    def create(*args):
        calls.append('create')
        ctypes.set_last_error(code)
        return INVALID
    def free(value):
        assert value==123
        calls.append('free')
        ctypes.set_last_error(99)
        return None
    def no_close(value):pytest.fail('unallocated pipe handle closed')
    kernel=SimpleNamespace(CreateNamedPipeW=create,LocalFree=free,CloseHandle=no_close)
    before=ctypes.get_last_error()
    try:
        with monkeypatch.context() as model:
            model.setattr(ctypes,'WinDLL',lambda name,**kw:SimpleNamespace(
                ConvertStringSecurityDescriptorToSecurityDescriptorW=convert))
            pipe=Pipe(kernel,'stdin')
            with pytest.raises(IsolationError,match='overlapped pipe unavailable'):pipe.prepare()
            assert pipe.server_error==code and pipe.parent is None and not pipe.pending
            pipe.close();pipe.close()
            assert calls==['create','free'] and pipe.server_error==code
    finally:ctypes.set_last_error(before)


def test_native_preload_generate_and_exact_return(qapp, service_factory, reference_audio):
    service = service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    results = []
    failures = []
    service.generation_succeeded.connect(results.append)
    service.generation_failed.connect(failures.append)
    service.generate("合成の接続確認です。", reference_audio, request_id="native-one")
    wait_until(qapp, lambda: bool(results or failures), timeout=12)
    run = service._process.resources
    diagnostic = (run._primary, type(run._primary_exception).__name__,
                  [(name,getattr(pipe,"client_error",None)) for name,pipe in run.pipes.items()],
                  [(Path(f.filename).name,f.lineno,f.name) for f in traceback.extract_tb(run._primary_exception.__traceback__)]
                  if run._primary_exception is not None else [])
    assert results, ([(f.code, f.stage, f.reason) for f in failures], diagnostic)
    service.shutdown()
    wait_until(qapp, service.is_quiescent, timeout=12)
    native = service._process
    snapshot, _ = native.resources.observe()
    assert snapshot.complete
    assert snapshot.tree_returned and snapshot.thread_returned
    assert snapshot.stdout_eof and snapshot.stderr_eof
    assert not native.resources._thread.is_alive()
    assert not hasattr(native.resources, "_observer")


@pytest.mark.parametrize("point",["job","pipe","suspended","assigned"])
def test_partial_native_start_returns_all_owned_resources(qapp,service_factory,reference_audio,monkeypatch,point):
    if point=='job':
        monkeypatch.setattr(_NativeResources,'_configure_job',lambda self:(_ for _ in ()).throw(RuntimeError('synthetic failure')))
    elif point=='pipe':
        from app.smoke.tts_native_pipe import Pipe
        original=Pipe.prepare
        def prepare(pipe): original(pipe); raise RuntimeError('synthetic partial pipe')
        monkeypatch.setattr(Pipe,'prepare',prepare)
    elif point=='suspended':
        original=_DiagnosticProcess.start
        def start(process,*a,**k):original(process,*a,**k);raise RuntimeError('synthetic create return loss')
        monkeypatch.setattr(_DiagnosticProcess,'start',start)
    else:
        monkeypatch.setattr(_NativeResources,'_after_pump',lambda self:(_ for _ in ()).throw(RuntimeError('synthetic pre-resume')))
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    service.generate('合成',reference_audio)
    wait_until(qapp,lambda:service._process._finished_emitted,timeout=12)
    service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    run=service._process.resources; snap,_=run.observe()
    assert snap.complete and not run._thread.is_alive()
    assert all(not p.pending for p in run.pipes.values())


@pytest.mark.parametrize('text',['__crash__','__timeout__','__invalid_utf8__','__malformed__'])
def test_native_failure_timeout_and_protocol_close_without_restart(qapp,service_factory,reference_audio,text,request_diagnostic):
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options(),generation_timeout_ms=6000)
    quiet(lambda: request_diagnostic.attach(service, {'__crash__':'crash', '__timeout__':'timeout',
          '__invalid_utf8__':'invalid_utf8', '__malformed__':'malformed'}[text]))
    failures=[];service.generation_failed.connect(failures.append)
    stderr=[];service.stderr_received.connect(stderr.append)
    quiet(lambda: request_diagnostic.note('request-call'))
    service.generate(text,reference_audio)
    wait_until(qapp,lambda:bool(failures),timeout=12)
    quiet(lambda: request_diagnostic.assertion('REQUEST:' in ''.join(stderr)))
    assert 'REQUEST:' in ''.join(stderr) # actual Fake path, not cold-start timeout
    service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    snap,_=service._process.resources.observe()
    assert snap.complete and service._worker_generation==1


def test_unknown_thread_return_blocks_quiescence_until_exact_observation(qapp,service_factory,reference_audio,monkeypatch):
    hold=[True];original=_NativeResources.poll_return
    def observe(run):
        if hold[0]:raise IsolationError('synthetic unknown witness')
        return original(run)
    monkeypatch.setattr(_NativeResources,'poll_return',observe)
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    results=[];service.generation_succeeded.connect(results.append)
    try:
        service.generate('合成',reference_audio)
        wait_until(qapp,lambda:bool(results),timeout=12)
        service.shutdown()
        wait_until(qapp,lambda:service._process.resources._owner_cleaned,timeout=12)
        assert not service.is_quiescent()
        assert service._process.resources.thread_handle.value
    finally:
        hold[0]=False
        service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    assert service._process.resources.observe()[0].complete


def test_native_session_ready_and_character_retirement(qapp,service_factory,tmp_path):
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    manager,profiles=make_real_character_manager(service,tmp_path)
    coordinator=CharacterActivationCoordinator()
    plan=manager.resolve_activation(profiles['a'])
    activation=coordinator.accept(plan).attempt
    session=manager.reserve_session(plan)
    assert manager.bind_work_admission(session,activation)
    manager.begin_session(session)
    wait_for_session_state(manager,session,CharacterSessionState.ACTIVE)
    assert coordinator.commit(activation).outcome.value=='committed'
    assert session.can_accept_speech
    manager.close_current('character_switch')
    wait_for_session_state(manager,session,CharacterSessionState.CLOSED)
    assert service._process.resources.observe()[0].complete
    service.shutdown();wait_until(qapp,service.is_quiescent)


def test_native_appclose_reuses_existing_global_barrier(qapp,tmp_path,monkeypatch):
    import test_app_close_coordinator as existing
    services=[];failures=[]
    original=existing.TtsService
    def create(**options):
        options['start_timeout_ms']=10000
        options['generation_timeout_ms']=10000
        service=original(**options);services.append(service)
        service.generation_failed.connect(failures.append)
        return service
    monkeypatch.setattr(existing,'TtsService',create)
    monkeypatch.setattr(TtsFakeWorkerLaunch,'contract_tests',classmethod(lambda cls:cls.native_contract_tests()))
    # Drive Qt and give the native creating thread Python execution time.
    # Use the same bounded native wait helper as the other transport tests.
    monkeypatch.setattr(existing,'wait_until',lambda predicate,timeout_ms=5000:
                        wait_until(qapp,predicate,timeout=12))
    try:
        existing.test_real_qprocess_active_tts_shutdown_reaches_global_barrier(qapp,tmp_path)
    except AssertionError:
        service=services[0];run=service._process.resources
        raise AssertionError(([(f.code,f.stage,f.reason) for f in failures],
             None if run is None else (run._primary,run._resumed,run.observe()[0],type(service._process.poll_error).__name__))) from None
    finally:
        for service in services:
            if isValid(service):
                service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
            else:
                assert service._process.resources.observe()[0].complete


def test_native_generate_limit_is_not_refunded(qapp,service_factory,reference_audio):
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    results=[];failures=[]
    service.generation_succeeded.connect(results.append);service.generation_failed.connect(failures.append)
    service.generate('合成1',reference_audio)
    wait_until(qapp,lambda:bool(results),timeout=12)
    service.generate('合成2',reference_audio)
    assert len(failures)==1 and failures[0].reason=='single_generation_consumed'
    service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)


def test_revocation_at_resume_prevents_execution(qapp,service_factory,reference_audio,monkeypatch):
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    original=_NativeResources.resume
    def resume(run,authorize):
        service.latch_admission_closed()
        original(run,authorize)
    monkeypatch.setattr(_NativeResources,'resume',resume)
    service.generate('合成',reference_audio)
    wait_until(qapp,lambda:service._process._finished_emitted,timeout=12)
    service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    run=service._process.resources
    assert run._created and not run._resumed and run.observe()[0].complete


def test_thread_close_return_loss_does_not_rewait_or_reclose(qapp,service_factory,reference_audio):
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    results=[];service.generation_succeeded.connect(results.append)
    service.generate('合成',reference_audio)
    wait_until(qapp,lambda:bool(results),timeout=12)
    run=service._process.resources;kernel=run._witness_kernel
    waits=[];closes=[]
    class Witness:
        def WaitForSingleObject(self,handle,timeout):
            assert not closes
            result=kernel.WaitForSingleObject(handle,timeout)
            if result==0:waits.append(True)
            return result
        def CloseHandle(self,handle):
            assert not closes
            result=kernel.CloseHandle(handle)
            assert result
            closes.append(True)
            raise RuntimeError('synthetic successful close return loss')
    run._witness_kernel=Witness()
    service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    assert waits==closes==[True]
    assert run.observe()[0].complete and run._input==b''


def test_missing_snapshot_ack_blocks_appclose_until_same_owner_receives(qapp,service_factory,reference_audio,monkeypatch):
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    results=[];service.generation_succeeded.connect(results.append)
    service.generate('合成',reference_audio)
    wait_until(qapp,lambda:bool(results),timeout=12)
    run=service._process.resources;original=run.acknowledge;hold=[True]
    def ack(sequence):
        if not hold[0]:original(sequence)
    monkeypatch.setattr(run,'acknowledge',ack)
    try:
        service.shutdown()
        wait_until(qapp,lambda:run._owner_cleaned,timeout=12)
        assert not service.is_quiescent() and not run.observe()[0].complete
        assert run._thread.is_alive()
    finally:
        hold[0]=False
        wait_until(qapp,service.is_quiescent,timeout=12)
    assert run.observe()[0].complete


def test_native_stop_retires_exact_inflight_request(qapp,service_factory,reference_audio):
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    stderr=[];service.stderr_received.connect(stderr.append)
    service.generate('__timeout__',reference_audio,request_id='stop-native')
    wait_until(qapp,lambda:'stop-native' in ''.join(stderr),timeout=12)
    run=service._process.resources
    wait_until(qapp,lambda:run.pipes['stdout'].pending and run.pipes['stderr'].pending,timeout=12)
    service.cancel_pending(['stop-native'])
    service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    snap,_=run.observe()
    assert service._worker_generation==1 and snap.complete and snap.cancel_completions>0


def test_existing_normal_gui_path_with_native_fake_and_fake_media(tmp_path):
    # Reuse the reviewed Windows GUI/store/final-only/Media/AppClose probe.
    # Only its fixed Fake transport and short single-generation final change.
    script=tmp_path/'native_gui_probe.py'
    script.write_text('''import sys
from pathlib import Path
import normal_gui_send_probe as probe
from app.services.tts_service import TtsFakeWorkerLaunch
probe.worker_launch=lambda paths:TtsFakeWorkerLaunch.native_contract_tests()
probe.FakeStream.TEXT='合成の確認です。'
raise SystemExit(probe.run('fake',Path(sys.argv[1])))
''',encoding='utf-8')
    result=subprocess.run([sys.executable,'-B',str(script),str(tmp_path/'gui')],capture_output=True,timeout=30)
    assert result.returncode==0,(result.returncode,result.stderr.decode('utf-8',errors='replace'))
    out=json.loads(result.stdout.decode('utf-8').strip().splitlines()[-1])
    assert out['platform']=='windows' and out['ready'] and out['visible']
    assert out['receipt']=='accepted' and out['terminal']=='SUCCEEDED'
    assert out['display_matches_store'] and out['final_only_speech']
    assert out['speech_requests']==out['playback_starts']==1
    assert all(out['checks'].values()) and out['destroyed_on_owner_thread']


def test_thread_start_success_return_loss_keeps_same_resource_owner(qapp,service_factory,reference_audio,monkeypatch):
    original=threading.Thread.start;starts=[]
    def start(thread):
        original(thread)
        if thread.name=='TtsNativeResources':
            starts.append(thread)
            raise RuntimeError('synthetic Thread.start return loss')
    monkeypatch.setattr(threading.Thread,'start',start)
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    service.generate('合成',reference_audio)
    wait_until(qapp,lambda:service._process.resources is not None,timeout=12)
    service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    run=service._process.resources
    assert starts==[run._thread] and not run._thread.is_alive() and run.observe()[0].complete


def test_owner_witness_unknown_keeps_thread_until_same_slot_is_verified(qapp,service_factory,reference_audio,monkeypatch):
    hold=threading.Event();original=_NativeResources._ensure_thread_witness
    def ensure(run):
        if not hold.is_set():raise IsolationError('synthetic witness unavailable')
        original(run)
    monkeypatch.setattr(_NativeResources,'_ensure_thread_witness',ensure)
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    try:
        service.generate('合成',reference_audio)
        wait_until(qapp,lambda:service._process.resources is not None,timeout=12)
        run=service._process.resources
        wait_until(qapp,lambda:run._owner_cleaned,timeout=12)
        assert run._thread.is_alive() and not service.is_quiescent() and not run._created
    finally:
        hold.set();service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    assert run.observe()[0].complete and run._witness_known


def test_owner_close_bool_failure_retains_signaled_witness(qapp,service_factory,reference_audio):
    import ctypes
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    results=[];service.generation_succeeded.connect(results.append)
    service.generate('合成',reference_audio);wait_until(qapp,lambda:bool(results),timeout=12)
    run=service._process.resources;k=run._witness_kernel;calls=[]
    class Witness:
        def WaitForSingleObject(self,h,t):return k.WaitForSingleObject(h,t)
        def CloseHandle(self,h):
            calls.append(True)
            if len(calls)==1:ctypes.set_last_error(5);return 0
            return k.CloseHandle(h)
    run._witness_kernel=Witness()
    service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    assert len(calls)==2 and run.observe()[0].complete


def test_utf8_protocol_split_inside_multibyte_sequence(qapp,service_factory,reference_audio,tmp_path,monkeypatch):
    original=_NativeResources._receive;splits=[]
    def receive(run,name,data):
        index=next((i for i,b in enumerate(data) if b>=0x80),None)
        if name=='stdout' and index is not None:
            original(run,name,data[:index+1]);original(run,name,data[index+1:]);splits.append(True)
        else:original(run,name,data)
    monkeypatch.setattr(_NativeResources,'_receive',receive)
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options(),output_dir=tmp_path/'合成音声')
    results=[];service.generation_succeeded.connect(results.append)
    service.generate('合成',reference_audio);wait_until(qapp,lambda:bool(results),timeout=12)
    assert splits and '合成音声' in str(results[0].output_path)
    service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    assert service._process.resources.observe()[0].complete


def test_direct_exit_does_not_finalize_live_descendant(qapp,service_factory,reference_audio):
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    results=[];service.generation_succeeded.connect(results.append)
    try:
        service.generate('__descendant_after_success__',reference_audio)
        wait_until(qapp,lambda:bool(results) and service._process.resources._direct_returned,timeout=12)
        run=service._process.resources;snap,_=run.observe()
        assert not snap.tree_returned and not snap.complete and not service._process._finished_emitted
    finally:
        service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    snap,_=run.observe()
    assert snap.complete and snap.process_count>=4 and snap.stdout_eof and snap.stderr_eof


def test_destroyed_native_receiver_keeps_pending_until_exact_resource_drain(tmp_path):
    script=tmp_path/'receiver_loss.py'
    script.write_text('''import time
from pathlib import Path
from PySide6.QtCore import QCoreApplication,QEvent
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid
from app.services.tts_service import TtsService,TtsFakeWorkerLaunch
from app.services.tts_native_resources import _live
app=QApplication([])
service=TtsService(**TtsFakeWorkerLaunch.native_contract_tests().tts_options(),output_dir=Path(__file__).parent/'out')
service.generate('synthetic',no_ref=True)
end=time.monotonic()+12
native=service._process
while native.resources is None and time.monotonic()<end:app.processEvents();time.sleep(.005)
run=native.resources
while not run._resumed and time.monotonic()<end:app.processEvents();time.sleep(.005)
assert run._resumed
native.deleteLater();QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
assert not isValid(native)
run.stop()
while not run._owner_cleaned and time.monotonic()<end:time.sleep(.005)
assert run._owner_cleaned and run.generation in _live and not service.is_quiescent()
while not run.observe()[0].complete and time.monotonic()<end:
 snap,_=run.observe();run.acknowledge(snap.sequence);run.poll_return();time.sleep(.005)
assert run.observe()[0].complete and run.generation not in _live
assert not service.is_quiescent() # no fabricated finished/normal AppClose
''',encoding='utf-8')
    result=subprocess.run([sys.executable,'-B',str(script)],capture_output=True,timeout=20)
    assert result.returncode==0,(result.returncode,result.stderr.decode('utf-8',errors='replace'))


def test_actual_io_completion_after_cancel_is_retained(qapp,service_factory,reference_audio,monkeypatch):
    from app.smoke.tts_native_pipe import Pipe
    original=Pipe.poll;observed=[]
    def poll(pipe):
        # A real event proves this operation already completed in the kernel,
        # before its result is collected. CancelIoEx must not discard it.
        if (pipe.stream=='stdout' and pipe.pending and pipe.kind=='read' and not pipe.cancel_requested
                and pipe.kernel.WaitForSingleObject(pipe.overlapped.event,0)==0):
            pipe.cancel();observed.append(True)
        return original(pipe)
    monkeypatch.setattr(Pipe,'poll',poll)
    service=service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    results=[];service.generation_succeeded.connect(results.append)
    service.generate('合成',reference_audio);wait_until(qapp,lambda:bool(results),timeout=12)
    service.shutdown();wait_until(qapp,service.is_quiescent,timeout=12)
    snap,_=service._process.resources.observe()
    assert observed and snap.normal_after_cancel>0 and snap.complete
