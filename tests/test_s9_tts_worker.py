"""S9 worker contracts: fixed stdlib child, no Irodori/runtime/model imports."""
from copy import deepcopy
import json
import os
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

import app.normal.tts_worker as worker
from app.normal.tts_worker import (
    WorkerSynthesizer, TtsWorkerError, _FixedFakePeer, offline_synthesizer_factory,
)
from app.normal.audio import _inspect


def wait(predicate, seconds=4):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        if predicate():
            return
        sleep(.005)
    raise AssertionError("offline worker wait")


@pytest.fixture
def make_synth(tmp_path):
    retained = []
    def make(*, fault="none", timeout=2, references=None, settings=None):
        peers = []
        def factory(model):
            peer = _FixedFakePeer(model, fault=fault, request_timeout=timeout,
                                  shutdown_timeout=.15)
            peers.append(peer)
            return peer
        synth = WorkerSynthesizer(peer_factory=factory, references=references,
                                  settings=settings, output_dir=tmp_path)
        retained.append(synth)
        return synth, peers
    yield make
    for synth in retained:
        if synth._peer is not None:
            synth._peer.abort_and_wait()


def test_constructor_and_both_factories_allocate_nothing_and_real_stays_closed(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *a, **k: calls.append((a, k)))
    synth = WorkerSynthesizer(output_dir=tmp_path)
    factory = offline_synthesizer_factory("synthetic-b", output_dir=tmp_path)
    offline = factory()
    assert not calls and not synth.ready and not offline.ready
    with pytest.raises(TtsWorkerError, match="real_tts_closed"):
        synth.prepare("character-a")
    assert not calls and not synth.ready and synth._peer is None
    synth.close()
    unstarted = _FixedFakePeer("synthetic-a")
    unstarted.close()
    assert not calls and unstarted.returned and not unstarted.historical_close_failure
    with pytest.raises(TtsWorkerError, match="audio_model_refused"):
        offline_synthesizer_factory("C:/private/model.safetensors")


def test_fixed_launch_does_not_inspect_or_inherit_private_environment(monkeypatch, tmp_path):
    allowed = {key: os.environ.get(key) for key in ("SystemRoot", "WINDIR")}
    class Environment:
        def get(self, key, default=None):
            assert key in allowed
            return allowed[key] or default
        def __iter__(self):
            pytest.fail("environment enumerated")
    original = worker.subprocess.Popen
    launches = []
    def popen(command, **kwargs):
        assert command[1:5] == ["-I", "-S", "-B", "-u"]
        assert Path(command[5]).name == "fake_tts_worker.py"
        assert command[6:] == ["synthetic-b", "none"]
        assert set(kwargs["env"]) <= {"SystemRoot", "WINDIR", "PATH"}
        assert kwargs["close_fds"] is True
        if os.name == "nt":
            assert kwargs["creationflags"] & worker.subprocess.CREATE_NO_WINDOW
        process = original(command, **kwargs)
        launches.append(process)
        return process
    monkeypatch.setattr(worker, "os", SimpleNamespace(environ=Environment(), name=os.name, path=os.path))
    monkeypatch.setattr(worker.subprocess, "Popen", popen)
    synth = offline_synthesizer_factory("synthetic-b", output_dir=tmp_path)()
    try:
        synth.prepare("character-a")
        assert synth.ready and len(launches) == 1
        synth.generate("合成の確認です。", tmp_path / "tone.wav")
        assert _inspect(tmp_path / "tone.wav")
    finally:
        synth.close()
    assert launches[0].poll() == 0
    assert all(stream.closed for stream in (launches[0].stdin, launches[0].stdout, launches[0].stderr))


def test_same_character_reuses_ready_peer_and_switches_retire_before_new_launch(make_synth, tmp_path):
    synth, peers = make_synth()
    synth.prepare("character-a")
    first = peers[0]
    runtime = synth._runtime
    synth.prepare("character-a")
    assert len(peers) == 1 and synth._runtime == runtime
    synth.generate("synthetic", tmp_path / "one.wav")
    synth.prepare("character-b")
    assert len(peers) == 2 and first.returned and first.process.returncode == 0
    assert synth.ready and synth._runtime != runtime
    second = peers[1]
    synth.model_id = "synthetic-b"
    assert not synth.ready
    synth.prepare("character-b")
    assert second.returned and len(peers) == 3 and peers[-1].model_id == "synthetic-b"
    synth.close()
    assert all(p.returned for p in peers) and not synth.ready


def test_reference_preparation_and_wire_normalization_preserve_caller_snapshot(make_synth, tmp_path):
    reference = tmp_path / "synthetic-reference.bin"
    reference.write_bytes(b"synthetic reference bytes")
    references = {"character-a": {"files": [str(reference)],
                                  "preprocessing": {"max_ref_seconds": None}}}
    values = {"max_ref_seconds": None, "seed": -1}
    before = deepcopy((references, values))
    synth, peers = make_synth(references=references, settings=values)
    synth.prepare("character-a")
    handle, revision = synth._handle, synth._revision
    assert len(handle) == 32 and len(revision) == 64
    synth.generate("synthetic first", tmp_path / "first.wav")
    synth.generate("synthetic second", tmp_path / "second.wav")
    assert synth._handle == handle and synth._revision == revision
    assert _inspect(tmp_path / "first.wav") and _inspect(tmp_path / "second.wav")
    assert (references, values) == before
    synth.close()
    assert peers[0].returned


@pytest.mark.parametrize("fault", ["load_failed", "malformed", "oversized", "wrong_runtime",
                                    "wrong_path", "crash_generate"])
def test_fault_never_leaves_ready_or_a_live_writer(make_synth, tmp_path, fault):
    synth, peers = make_synth(fault=fault)
    with pytest.raises(TtsWorkerError):
        synth.prepare("character-a")
        synth.generate("synthetic", tmp_path / "fault.wav")
    assert not synth.ready and peers[0].returned
    assert all(not t.is_alive() for t in peers[0]._readers + peers[0]._writers)
    synth.close()
    assert not peers[0].historical_close_failure and not synth.historical_close_failure


@pytest.mark.parametrize("fault", ["stderr_flood", "split_utf8"])
def test_bounded_drains_and_utf8_fragmentation_do_not_log_body(make_synth, tmp_path, capfd, fault):
    synth, peers = make_synth(fault=fault)
    synth.prepare("character-a")
    synth.generate("合成本文はログに残しません。", tmp_path / "合成.wav")
    synth.close()
    assert peers[0].returned
    out = capfd.readouterr()
    assert not out.out and not out.err


@pytest.mark.parametrize("operation,fault", [("prepare", "slow_prepare"), ("generate", "hang_generate")])
def test_cancel_returns_only_after_same_process_and_io_return(make_synth, tmp_path, operation, fault):
    synth, peers = make_synth(fault=fault)
    cancel, entered, finished = Event(), Event(), Event()
    facts = {}
    def run():
        try:
            if operation == "prepare":
                entered.set()
                synth.prepare_cancellable("character-a", cancel)
            else:
                synth.prepare("character-a")
                entered.set()
                synth.generate_cancellable("synthetic", tmp_path / "cancelled.wav", cancel)
        except TtsWorkerError as error:
            facts["error"] = error.code
            facts["ready"] = synth.ready
            facts["returned"] = peers[0].returned
        finally:
            synth.close()
            finished.set()
    lane = Thread(target=run, daemon=False)
    lane.start()
    assert entered.wait(3)
    wait(lambda: bool(peers and peers[0].process))
    cancel.set()
    assert finished.wait(4)
    lane.join()
    assert facts == dict(error="audio_cancelled", ready=False, returned=True)
    assert peers[0].returned


def test_pre_cancel_does_not_allocate_a_peer(make_synth):
    synth, peers = make_synth()
    cancel = Event(); cancel.set()
    with pytest.raises(TtsWorkerError, match="audio_cancelled"):
        synth.prepare_cancellable("character-a", cancel)
    assert not peers and not synth.ready


def test_timeout_stops_writer_and_explicit_new_prepare_uses_fresh_peer(make_synth, tmp_path):
    synth, peers = make_synth(fault="hang_generate", timeout=.5)
    synth.prepare("character-a")
    with pytest.raises(TtsWorkerError, match="audio_worker_timeout"):
        synth.generate("synthetic", tmp_path / "timeout.wav")
    assert peers[0].returned and not synth.ready
    synth.prepare("character-a")
    assert peers[0].returned and len(peers) == 2 and synth.ready
    synth.close()


@pytest.mark.parametrize("fault", ["shutdown_failed", "late_shutdown_ack", "shutdown_crash_after_ack"])
def test_failed_close_retains_peer_and_retry_never_resends_shutdown(make_synth, fault):
    synth, peers = make_synth(fault=fault)
    synth.prepare("character-a")
    peer = peers[0]
    calls = []
    original = peer.request
    def request(frame, cancel_event=None):
        calls.append(frame["type"])
        return original(frame, cancel_event)
    peer.request = request
    with pytest.raises(TtsWorkerError):
        synth.close()
    assert synth._peer is peer and peer.returned
    assert synth.historical_close_failure and peer.historical_close_failure
    synth.close()
    assert calls == ["shutdown"] and len(peers) == 1
    assert synth._peer is None and synth.historical_close_failure


@pytest.mark.parametrize("clean_exit", [True, False], ids=["exit-zero", "abnormal-exit"])
def test_exit_before_shutdown_ack_fails_after_exact_peer_returns(make_synth, monkeypatch, clean_exit):
    synth, peers = make_synth()
    synth.prepare("character-a")
    peer = peers[0]
    process = peer.process
    if clean_exit:
        process.stdin.close()
    else:
        process.kill()
    assert (process.wait(timeout=4) == 0) is clean_exit

    def unexpected_request(*args, **kwargs):
        pytest.fail("shutdown must not be sent to the exited process")

    monkeypatch.setattr(peer, "request", unexpected_request)
    with pytest.raises(TtsWorkerError, match="^audio_worker_close_failed$"):
        synth.close()
    assert synth._peer is peer and peer.process is process and peer.returned
    assert peer.historical_close_failure and synth.historical_close_failure

    synth.close()
    assert synth._peer is None and len(peers) == 1
    assert peer.historical_close_failure and synth.historical_close_failure


def test_intentionally_aborted_peer_closes_without_shutdown_or_failure(make_synth, monkeypatch):
    synth, peers = make_synth()
    synth.prepare("character-a")
    peer = peers[0]
    peer.abort_and_wait()
    assert peer.returned

    def unexpected_request(*args, **kwargs):
        pytest.fail("shutdown must not be sent to the aborted process")

    monkeypatch.setattr(peer, "request", unexpected_request)
    synth.close()
    assert synth._peer is None
    assert not peer.historical_close_failure and not synth.historical_close_failure


def test_offline_peer_requires_boolean_shutdown_ack(make_synth, monkeypatch):
    synth, peers = make_synth()
    synth.prepare("character-a")
    peer = peers[0]
    request = peer.request

    def numeric_ack(frame, cancel_event=None):
        reply = request(frame, cancel_event)
        if frame["type"] == "shutdown":
            reply["ok"] = 1
        return reply

    monkeypatch.setattr(peer, "request", numeric_ack)
    with pytest.raises(TtsWorkerError, match="^audio_worker_close_failed$"):
        synth.close()
    assert peer.returned and peer.historical_close_failure and synth.historical_close_failure


def test_outside_output_namespace_and_input_limit_are_refused_before_write(make_synth, tmp_path):
    synth, peers = make_synth()
    synth.prepare("character-a")
    with pytest.raises(TtsWorkerError, match="audio_output_refused"):
        synth.generate("synthetic", tmp_path.parent / "foreign.wav")
    with pytest.raises(TtsWorkerError, match="audio_text_refused"):
        synth.generate("x" * 32769, tmp_path / "oversized.wav")
    assert synth.ready and not (tmp_path / "oversized.wav").exists()
    synth.close()


def test_independent_peer_rejects_fictional_model_field_and_conflicting_claim(tmp_path):
    peer = _FixedFakePeer("synthetic-a", shutdown_timeout=.15)
    try:
        reply = peer.request(dict(id="bad", type="preload", output_dir=str(tmp_path),
                                  character_session_mode="explicit", model="invented"))
        assert reply["ok"] is False
        ready = peer.request(dict(id="load", type="preload", output_dir=str(tmp_path),
                                  character_session_mode="explicit"))
        runtime = ready["runtime_generation"]
        first = peer.request(dict(id="claim", type="claim_character", runtime_generation=runtime,
                                  character_session_id="a", character_voice={"kind": "base"}))
        assert first["ok"] is True
        conflict = peer.request(dict(id="other", type="claim_character", runtime_generation=runtime,
                                     character_session_id="b", character_voice={"kind": "base"}))
        assert conflict["ok"] is False
    finally:
        peer.close()
    assert peer.returned



def test_generate_success_waits_for_the_actual_request_writer(make_synth, tmp_path, monkeypatch):
    synth, peers = make_synth()
    written, release, done = Event(), Event(), Event()
    original = worker._FixedFakePeer._write
    facts = {}
    def write(peer, data):
        original(peer, data)
        if json.loads(data)["type"] == "generate":
            written.set()
            assert release.wait(4)
    monkeypatch.setattr(worker._FixedFakePeer, "_write", write)
    def lane():
        try:
            synth.prepare("character-a")
            synth.generate("synthetic", tmp_path / "written.wav")
            facts["returned_writer"] = all(not t.is_alive() for t in peers[0]._writers)
            synth.close()
        finally:
            done.set()
    thread = Thread(target=lane, daemon=False)
    thread.start()
    try:
        assert written.wait(3)
        wait(lambda: (tmp_path / "written.wav").exists())
        assert not done.is_set() and any(t.is_alive() for t in peers[0]._writers)
    finally:
        release.set()
    assert done.wait(4)
    thread.join()
    assert facts["returned_writer"] and peers[0].returned


def test_cancellation_keeps_same_peer_until_reader_thread_actually_returns(make_synth, tmp_path, monkeypatch):
    synth, peers = make_synth(fault="hang_generate")
    read_return, release, prepared, done = Event(), Event(), Event(), Event()
    cancel = Event()
    original = worker._FixedFakePeer._read
    facts = {}
    def read(peer, stream, finished, stdout):
        original(peer, stream, finished, stdout)
        if stdout:
            read_return.set()
            assert release.wait(4)
    monkeypatch.setattr(worker._FixedFakePeer, "_read", read)
    def lane():
        try:
            synth.prepare("character-a")
            prepared.set()
            synth.generate_cancellable("synthetic", tmp_path / "held.wav", cancel)
        except TtsWorkerError as error:
            facts["code"] = error.code
            facts["returned"] = peers[0].returned
        finally:
            synth.close()
            done.set()
    thread = Thread(target=lane, daemon=False)
    thread.start()
    try:
        assert prepared.wait(3)
        cancel.set()
        assert read_return.wait(3)
        assert peers[0].process.poll() is not None
        assert not peers[0].returned and not done.is_set()
        assert synth._peer is peers[0] and len(peers) == 1
    finally:
        release.set()
    assert done.wait(4)
    thread.join()
    assert facts == dict(code="audio_cancelled", returned=True)



@pytest.mark.parametrize('values', [
    {'ref_normalize_db': -20.0}, {'ref_normalize_db': None},
    {'ref_ensure_max': False}, {'max_ref_seconds': 4.5},
    {'ref_normalize_db': -20.0, 'ref_ensure_max': False, 'max_ref_seconds': 4.5},
])
def test_reference_settings_are_fixed_before_prepare_and_reused_for_generate(make_synth, tmp_path, values):
    reference=tmp_path/'synthetic-preprocessing-reference.bin'
    reference.write_bytes(b'synthetic reference preprocessing bytes')
    references={'character-a': {'files': [str(reference)]}}
    before=deepcopy((references,values))
    synth,peers=make_synth(references=references,settings=values)
    synth.prepare('character-a')
    revision=synth._revision
    synth.generate('synthetic preprocessing',tmp_path/'configured.wav')
    assert synth._revision==revision and synth.ready
    assert _inspect(tmp_path/'configured.wav')
    assert (references,values)==before
    synth.close()
    assert peers[0].returned


def test_conflicting_reference_settings_are_rejected_before_any_peer_creation(make_synth, tmp_path):
    reference=tmp_path/'synthetic-conflict-reference.bin'
    reference.write_bytes(b'synthetic conflict bytes')
    references={'character-a': {'files':[str(reference)],'preprocessing':{'max_ref_seconds':4.5}}}
    values={'max_ref_seconds':30.0}
    before=deepcopy((references,values))
    synth,peers=make_synth(references=references,settings=values)
    with pytest.raises(ValueError):
        synth.prepare('character-a')
    assert peers==[] and not synth.ready and (references,values)==before


@pytest.mark.parametrize('fault, cache_hit', [('evict_prepared', False), ('replace_resident', True)])
def test_evicted_prepared_handle_is_replaced_only_by_verified_fallback(make_synth, tmp_path, fault, cache_hit):
    reference=tmp_path/'synthetic-eviction-reference.bin'
    reference.write_bytes(b'synthetic eviction bytes')
    synth,peers=make_synth(fault=fault,references={'character-a':{'files':[str(reference)]}})
    synth.prepare('character-a')
    original=synth._handle
    revision=synth._revision
    request=peers[0].request
    replies=[]
    def recorded(frame,cancel_event=None):
        reply=request(frame,cancel_event)
        if frame['type']=='generate':
            replies.append(reply['cache_hit'])
        return reply
    peers[0].request=recorded
    synth.generate('synthetic fallback',tmp_path/'fallback.wav')
    assert replies==[cache_hit]
    replacement=synth._handle
    assert replacement!=original and synth._revision==revision and synth.ready
    synth.generate('synthetic resident',tmp_path/'resident.wav')
    assert synth._handle==replacement and synth._revision==revision and len(peers)==1
    assert _inspect(tmp_path/'fallback.wav') and _inspect(tmp_path/'resident.wav')
    synth.close()
    assert peers[0].returned


@pytest.mark.parametrize('field',['runtime_generation','reference_revision'])
def test_fallback_still_requires_same_runtime_and_reference(make_synth,tmp_path,field):
    reference=tmp_path/'synthetic-fallback-check.bin'
    reference.write_bytes(b'synthetic fallback check bytes')
    synth,peers=make_synth(references={'character-a':{'files':[str(reference)]}})
    synth.prepare('character-a')
    peer=peers[0]
    request=peer.request
    def replaced(frame,cancel_event=None):
        reply=request(frame,cancel_event)
        if frame['type']=='generate':
            reply['cache_hit']=False
            reply['prepared_voice_id']='f'*32
            reply[field]='0'*64
        return reply
    peer.request=replaced
    with pytest.raises(TtsWorkerError,match='audio_protocol_error'):
        synth.generate('synthetic invalid fallback',tmp_path/'invalid-fallback.wav')
    assert peer.returned and not synth.ready
