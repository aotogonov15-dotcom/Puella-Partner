"""Synthetic preparation only; never opens the private reference/model assets."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.services.offline_responses import FakeClient,FakeStream,FirstTtsTrialStream
from app.services.streaming_text_chunker import StreamingTextChunker
from app.smoke.tts_diagnostics import scan_marker,WATERMARK_MARKER,WorkerDiagnostic
from app.smoke.tts_first_trial import compose_first_trial
from app.smoke.tts_real_entry import RealTtsLaunch,RealTtsNotAuthorized,_EntryBindings,validate_plan
from test_tts_real_entry import candidate,NOW,synthetic_catalogue
from test_tts_service import service_factory


def test_fixed_first_trial_response_is_exactly_one_existing_speech_chunk():
    legacy=FakeClient().create().output_text
    assert legacy==FakeStream.TEXT
    client=FakeClient(first_tts_trial=True,record_requests=False)
    assert type(client) is FakeClient
    stream=client.stream();text=stream.get_final_response().output_text
    chunks=StreamingTextChunker();parts=chunks.feed(text)+chunks.finish()
    assert len(parts)==1 and parts[0].speech_text==text==FirstTtsTrialStream.TEXT
    assert FakeClient(first_tts_trial=True).create().output_text==text and client.calls==[]
    with pytest.raises(RuntimeError):client.create()
    assert hashlib.sha256(text.encode()).digest()==hashlib.sha256(parts[0].speech_text.encode()).digest()
    with pytest.raises(ValueError):FakeClient(first_tts_trial='enable')


def test_one_shot_fake_client_serializes_concurrent_response_entry():
    from concurrent.futures import ThreadPoolExecutor
    client=FakeClient(first_tts_trial=True,record_requests=False)
    def invoke(_):
        try:client.create();return True
        except RuntimeError:return False
    with ThreadPoolExecutor(max_workers=2) as pool:assert sum(pool.map(invoke,range(4)))==1


def test_existing_service_admission_stays_closed_after_consumer_failure():
    from app.services.openai_chat_service import OpenAIChatService,OpenAIChatServiceCancelled
    service=OpenAIChatService.offline_fake(first_tts_trial=True)
    def fail(_):raise RuntimeError('synthetic consumer failure')
    with pytest.raises(Exception):service.stream_reply_with_metrics('synthetic',on_delta=fail)
    assert not service.accepts_new_requests
    with pytest.raises(OpenAIChatServiceCancelled):service.stream_reply_with_metrics('synthetic second')
    with pytest.raises(RuntimeError):service._client.with_options().create()


@pytest.mark.parametrize('value',[None,object(),RealTtsLaunch(b'{}')])
def test_closed_composition_has_no_path_or_qt_side_effects(monkeypatch,value):
    for name in ('open','stat','lstat','read_bytes','resolve'):
        monkeypatch.setattr(Path,name,lambda *a,**kw:pytest.fail('path observation before gate'))
    with pytest.raises(RealTtsNotAuthorized):compose_first_trial(object(),value)


def test_unknown_sony_or_reference_cannot_become_a_local_exception(tmp_path):
    plan=candidate(tmp_path)
    for key in ('sony','reference'):
        plan['rights'][key]=False
        with pytest.raises(ValueError):validate_plan(plan,now=NOW,verify_files=False)
        plan['rights'][key]=True
    plan['local_risk_accepted']=True
    with pytest.raises(ValueError):validate_plan(plan,now=NOW,verify_files=False)


@pytest.mark.parametrize('split',range(len(WATERMARK_MARKER)+1))
def test_marker_split_and_noise_never_retain_body(split):
    text='synthetic private text/path not for diagnostics'+WATERMARK_MARKER
    prefix,count=scan_marker(0,text[:-len(WATERMARK_MARKER)]+WATERMARK_MARKER[:split])
    prefix,count2=scan_marker(prefix,WATERMARK_MARKER[split:])
    assert (prefix,count+count2)==(0,1)
    assert scan_marker(0,WATERMARK_MARKER*2)==(0,2)
    assert scan_marker(0,'unknown marker')==(0,0)
    assert scan_marker(0,WATERMARK_MARKER[:-1])[1]==0


def test_diagnostic_gate_and_unknown_event_are_closed(monkeypatch):
    with pytest.raises(RealTtsNotAuthorized):_EntryBindings.observe('watermark_encoded')
    monkeypatch.setattr(_EntryBindings,'_check',lambda *a:None)
    import io
    output=io.StringIO();monkeypatch.setattr(sys,'stderr',output)
    _EntryBindings.observe('watermark_encoded')
    assert output.getvalue()==WATERMARK_MARKER
    with pytest.raises(ValueError):_EntryBindings.observe('synthetic secret')
    assert output.getvalue()==WATERMARK_MARKER


def test_stderr_diagnostic_keeps_exact_old_worker_identity(qapp,service_factory,monkeypatch):
    service=service_factory();events=[];chunks=[WATERMARK_MARKER[:5],WATERMARK_MARKER[5:]]
    worker=SimpleNamespace(generation=7,diagnostic_prefix=0,stderr_tail='',
        process=SimpleNamespace(readAllStandardError=lambda:chunks.pop(0).encode()))
    monkeypatch.setattr(service,'_worker_callback_may_mutate',lambda w:True)
    service.worker_diagnostic.connect(events.append)
    service._drain_stderr(worker);assert not events
    service.stderr_received.connect(lambda _:setattr(worker,'generation',8))
    service._drain_stderr(worker)
    assert events==[WorkerDiagnostic(7)]
    monkeypatch.setattr(service,'_worker_callback_may_mutate',lambda w:False)
    service._drain_stderr(worker);assert events==[WorkerDiagnostic(7)]
    service.shutdown();assert service.is_quiescent()


def test_observer_refuses_late_generation_and_duplicates_without_driving(qapp):
    from app.smoke.tts_trial_observer import FirstTrialObserver
    observer=FirstTrialObserver.__new__(FirstTrialObserver)
    observer.tts=SimpleNamespace(_current_worker=SimpleNamespace(generation=1))
    observer.unknown=False;observer._diagnostic_generation=None
    observer.counts={'watermark_encode_reported':0}
    observer._diagnostic(WorkerDiagnostic(2))
    assert observer.unknown and observer.counts['watermark_encode_reported']==0
    observer.unknown=False
    observer._diagnostic(WorkerDiagnostic(1));observer._diagnostic(WorkerDiagnostic(1))
    assert observer.unknown and observer.counts['watermark_encode_reported']==2


def test_first_trial_composition_reuses_windows_gui_store_native_and_cleanup(tmp_path):
    script=tmp_path/'first_tts_gui.py'
    script.write_text('''from pathlib import Path
import sys
import normal_gui_send_probe as probe
raise SystemExit(probe.run('fake',Path(sys.argv[1]),first_tts_trial=True))
''',encoding='utf-8')
    result=subprocess.run([sys.executable,'-B',str(script),str(tmp_path/'gui')],capture_output=True,timeout=35)
    assert result.returncode==0,result.stderr.decode('utf-8',errors='replace')
    out=json.loads(result.stdout.decode('utf-8').strip().splitlines()[-1])
    assert out['ready'] and out['receipt']=='accepted' and out['terminal']=='SUCCEEDED'
    assert out['display_matches_store'] and out['final_only_speech']
    assert out['speech_requests']==out['playback_starts']==1
    assert all(out['checks'].values()) and out['destroyed_on_owner_thread']
    facts=out['first_tts_trial']
    assert facts['generated']==facts['generation_accepted']==facts['playback_started']==facts['playback_finished']==facts['source_released']==1
    assert facts['watermark_encode_reported']==0 # Fake is not real watermark evidence.
    assert facts['tts_quiet'] and facts['wav_registry_closed'] and facts['natives_disposed']


def test_first_trial_partial_constructor_uses_existing_factory_cleanup(tmp_path):
    script=tmp_path/'first_tts_partial.py'
    script.write_text('''import json
from pathlib import Path
import sys
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid
from app.smoke.paths import SmokePaths
from app.smoke.tts_first_trial import compose_fake_first_trial
from app.product_composition import ProductComposition
from app.services.tts_service import TtsService
app=QApplication([])
paths=SmokePaths(Path(sys.argv[1])/'s').prepare()
roots=[];create=ProductComposition.__init__;initialize=TtsService.__init__
def root(self,*a,**kw):
    create(self,*a,**kw);roots.append(self)
def fail(self,*a,**kw):
    initialize(self,*a,**kw);raise RuntimeError('synthetic partial constructor')
ProductComposition.__init__=root;TtsService.__init__=fail
try:compose_fake_first_trial(app,paths)
except RuntimeError:pass
else:raise AssertionError('expected constructor failure')
owned=roots[0]
assert owned.qt_disposed and owned.store.observe().physically_closed
assert all(not isValid(p) for p in owned._construction_objects)
print(json.dumps(dict(qt_disposed=True,store_closed=True,natives_returned=True)))
''',encoding='utf-8')
    result=subprocess.run([sys.executable,'-B',str(script),str(tmp_path/'partial')],capture_output=True,timeout=25)
    assert result.returncode==0,result.stderr.decode('utf-8',errors='replace')
    assert all(json.loads(result.stdout.decode().strip().splitlines()[-1]).values())
