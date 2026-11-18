"""S11 operatorの同一compositionを非live・模擬Nativeだけで検証する。"""
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import builtins
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
from threading import Event, get_ident
from time import monotonic, sleep

from PySide6.QtCore import QTimer

import pytest

from app.normal.irodori_launch import synthetic_launch_spec
from app.normal.tts_worker import TtsWorkerError
from app.s11 import evidence
from app.s11.gate import TrialPlan, TrialSession
import app.s11.operator as operator
from app.s11.transport import modelled_peer_factory


@pytest.fixture(autouse=True)
def no_live_io(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("S11 preparation forbids live I/O")
    monkeypatch.setattr(subprocess, "Popen", denied)
    for name in ("create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, denied)
    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, denied)
    import winreg
    for name in ("OpenKey", "QueryValueEx", "EnumValue"):
        monkeypatch.setattr(winreg, name, denied)
    from app.normal import native_peer
    monkeypatch.setattr(native_peer, "_load_win32_primitives", denied)
    from app.s11 import gate
    monkeypatch.setattr(gate, "approved_run", denied)
    original_import = builtins.__import__
    def checked_import(name, *args, **kwargs):
        if name.split(".")[0] in {"torch", "irodori_tts", "transformers",
                "huggingface_hub", "silentcipher", "sounddevice"}:
            raise AssertionError("real model/device import forbidden")
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", checked_import)


@pytest.fixture
def trial(tmp_path):
    sessions = []
    def make(clock=monotonic, *, shutdown_timeout=None):
        root = tmp_path / ("trial-" + str(len(sessions)))
        launch = replace(synthetic_launch_spec(output_root=root / "chat" / "audio"),
                         work_root=str(root / "runtime"))
        if shutdown_timeout is not None:
            launch = replace(launch, timeouts=replace(launch.timeouts, shutdown=shutdown_timeout))
        plan = TrialPlan(launch, str(root), (),
            dict(name="synthetic GPU", uuid="synthetic-uuid", pci_bus_id="synthetic-pci"))
        session = TrialSession(plan, live=False, clock=clock)
        session.initialize()
        sessions.append(session)
        return session
    return make


def rows(session):
    database = __import__("pathlib").Path(session.plan.root) / "chat/conversations/conversations.sqlite3"
    connection = sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        return connection.execute(
            "SELECT status,user_text,assistant_text FROM turns ORDER BY accepted_at_us").fetchall()
    finally:
        connection.close()


def load_evidence(session, name):
    return json.loads((Path(session.plan.root) / "evidence" / name).read_text(encoding="utf-8"))


def test_one_synthetic_turn_uses_normal_worker_native_and_no_speaker(qapp, trial, monkeypatch):
    session = trial()
    published = []
    publish = evidence._publish
    def observed_publish(staging, path):
        assert not path.exists()
        assert json.loads(staging.read_bytes())["state"] == "PASS"
        assert (path.parent / "closure.json").exists() is (path.name == "result.json")
        publish(staging, path)
        published.append(path.name)
    monkeypatch.setattr(evidence, "_publish", observed_publish)
    peers = []
    frames = []
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        request = peer.request
        def observed(frame, cancel_event=None):
            frames.append(frame)
            return request(frame, cancel_event)
        peer.request = observed
        peers.append(peer)
        return peer
    result = operator._run(session, factory)
    assert result["state"] == "PASS" and result["normal_exit"]
    assert result["accepted_turns"] == result["synthetic_generation_count"] == 1
    assert result["sink_receipts"] == 1 and result["real_playback"] == 0
    assert result["counts"] == dict(start=1, worker=1, preload=1,
        claim_character=1, generate=1, shutdown=1)
    assert result["closure"]["controller_closed"]
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert len(peers) == 1 and peers[0].returned
    assert [frame["type"] for frame in frames] == ["preload", "claim_character", "generate"]
    generated = frames[-1]
    assert generated["text"] == session.plan.speech
    assert generated["settings"] == session.plan.settings
    assert generated["no_ref"] is True
    assert frames[1]["character_voice"] == {"kind": "base"}
    assert rows(session) == [("SUCCEEDED", session.plan.user, session.plan.assistant)]
    metadata = result["wav_metadata"][0]
    assert metadata["frames"] > 0 and metadata["file_bytes"] > 44
    assert metadata["sample_rate"] >= 8000 and len(metadata["sha256"]) == 64
    committed, closure = evidence.verify_pass_evidence(session.plan, result)
    assert committed["state"] == "PASS" and closure == result["closure"]
    path = Path(session.plan.root) / "evidence" / "closure.json"
    assert committed["closure_sha256"] == sha256(path.read_bytes()).hexdigest()
    assert published == ["closure.json", "result.json"]
    assert not list(path.parent.glob("*.pending"))


def test_catalog_and_producer_reject_other_character_or_second_turn(qapp, trial, monkeypatch):
    session = trial()
    captured = []
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured.append(self)
    # Rejection goes through the same send guard before any second write/producer.
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    result = operator._run(session, lambda spec: modelled_peer_factory(session, spec))
    c = captured[0]
    assert c.catalog.characters[0][0] == session.plan.character_id
    assert len(c.catalog.characters) == 1
    with pytest.raises(ValueError, match="s11_character_refused"):
        c.catalog.get("s1-akari")
    assert not c.send("別の発言")
    assert not c.send(session.plan.user)
    assert len(rows(session)) == 1 and result["state"] == "PASS"


def test_deadline_during_preload_closes_same_owner_without_turn(qapp, trial):
    clock = [0.0]
    session = trial(lambda: clock[0])
    entered = Event()
    peers = []
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        request = peer.inner.request
        def held(frame, cancel_event=None):
            if frame["type"] == "preload":
                entered.set()
                stop = monotonic() + 3
                while not cancel_event.is_set() and monotonic() < stop:
                    sleep(.001)
                raise TtsWorkerError("audio_cancelled")
            return request(frame, cancel_event)
        peer.inner.request = held
        peers.append(peer)
        return peer
    timer = QTimer()
    timer.setInterval(5)
    def expire():
        if entered.is_set():
            clock[0] = 601
            timer.stop()
    timer.timeout.connect(expire)
    timer.start()
    result = operator._run(session, factory)
    timer.stop()
    assert result["state"] == "UNKNOWN" and result["deadline_exceeded"] is True
    assert result["failure"] in {"s11_deadline", "s11_request_failed"}
    assert result["closure"]["deadline_exceeded"] is True
    assert result["accepted_turns"] == result["synthetic_generation_count"] == 0
    assert session.counts["preload"] == 1
    assert session.counts["generate"] == 0 and session.counts["claim_character"] == 0
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert len(peers) == 1 and peers[0].returned
    assert rows(session) == []


@pytest.mark.parametrize("notification", ["controller", "audio"])
@pytest.mark.parametrize("expire", [False, True])
def test_shutdown_wait_notification_keeps_owner_until_return_or_actual_failure(
        qapp, trial, monkeypatch, notification, expire):
    from pathlib import Path
    clock = [0.0]
    session = trial(lambda: clock[0])
    controllers = []
    release, entered = Event(), Event()
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, close_timeout=.02 if notification == "controller" else 100, **kwargs)
            controllers.append(self)
        def begin_close(self):
            super().begin_close()
            if notification == "audio":
                # Advance only the notification clock; no Native budget changes.
                self.audio._wait_started = monotonic() - 3
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    peers = []
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        close = peer.close
        def held():
            entered.set()
            release.wait(4)  # Test-only release guard; assertion below detects missed observation.
            return close()
        peer.close = held
        peers.append(peer)
        return peer
    observation = {}
    timer = QTimer()
    timer.setInterval(5)
    def check():
        if not controllers or not entered.is_set():
            return
        c = controllers[0]
        evidence = Path(session.plan.root) / "evidence"
        if not (evidence / "close-wait.json").exists():
            return
        if not observation:
            observation.update(state=c.state, db_closed=c.storage.physically_closed,
                peer_returned=peers[0].returned, failure=session.failure,
                result_exists=(evidence / "result.json").exists(),
                wait=load_evidence(session, "close-wait.json"))
        if expire:
            clock[0] = 601
            if not (evidence / "result.json").exists():
                return
            observation["record"] = load_evidence(session, "result.json")
            observation["result_bytes"] = (evidence / "result.json").read_bytes()
        release.set()
        timer.stop()
    timer.timeout.connect(check)
    timer.start()
    try:
        result = operator._run(session, factory)
    finally:
        release.set()
        timer.stop()
    assert observation["state"] != "closed"
    assert not observation["db_closed"] and not observation["peer_returned"]
    assert observation["failure"] is None and not observation["result_exists"]
    assert observation["wait"]["observation"] == "WAITING"
    assert observation["wait"]["final_verdict"] is False
    assert result["state"] == ("UNKNOWN" if expire else "PASS")
    assert result["normal_exit"] is not expire
    assert result["close_wait_observed"] and result["closure"]["close_wait_observed"]
    if expire:
        first = observation["record"]
        assert first["schema"] == "puella-s11-result-v1" and first["state"] == "UNKNOWN"
        assert first["owner_retained"] is True and "closure_sha256" not in first
        assert (Path(session.plan.root) / "evidence/result.json").read_bytes() == observation["result_bytes"]
        assert {key: value for key, value in result.items() if key != "closure"} == first
        assert result["failure"] == "s11_deadline"
    assert result["closure"]["controller_closed"] and peers[0].returned
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert result["closure"]["state"] == result["state"]
    assert session.counts["generate"] == session.counts["shutdown"] == 1


@pytest.mark.parametrize("fault", ["shutdown_failed", "shutdown_crash_after_ack"])
@pytest.mark.parametrize("evidence_failure,interruption", [(None, None),
    ("native", OSError), ("native", KeyboardInterrupt), ("native", SystemExit),
    ("audio", OSError), ("audio", KeyboardInterrupt), ("audio", SystemExit)])
def test_failed_close_rechecks_same_worker_once_preserving_unknown(
        qapp, trial, monkeypatch, fault, evidence_failure, interruption):
    from app.normal.native_peer import ModelledBackend
    import app.s11.transport as transport
    session = trial()
    peers, calls, requests, retained = [], [], [], []
    original = operator.SyntheticController
    class Captured(original):
        def retry_audio_cleanup(self):
            retained.append(dict(worker=self.audio._worker,
                db_closed=self.storage.physically_closed, audio_closed=self.audio.physically_closed,
                state=self.state, result=load_evidence(session, "result.json"),
                failure=self.audio.last_close_failure))
            return super().retry_audio_cleanup()
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        def backend(candidate):
            value = ModelledBackend(candidate, fault=fault)
            reply = value._reply
            def observed(frame):
                requests.append(frame["type"])
                return reply(frame)
            value._reply = observed
            return value
        peer.inner._factory = backend
        close = peer.close
        def observed_close():
            calls.append(get_ident())
            return close()
        peer.close = observed_close
        peers.append(peer)
        return peer
    if evidence_failure:
        source = transport if evidence_failure == "native" else operator
        write = source.write_once
        failed_writes = []
        def unavailable(path, record):
            if path.name.startswith(evidence_failure + "-close-"):
                failed_writes.append(path.name)
                raise interruption("private exception text must never be recorded")
            return write(path, record)
        monkeypatch.setattr(source, "write_once", unavailable)
    result = operator._run(session, factory)
    assert len(peers) == 1 and len(retained) == 1 and len(calls) == 2
    assert calls == [retained[0]["worker"].thread.ident] * 2
    assert retained[0]["state"] != "closed"
    assert not retained[0]["db_closed"] and not retained[0]["audio_closed"]
    assert retained[0]["failure"] == "audio_worker_close_failed"
    first = retained[0]["result"]
    assert first["state"] == "UNKNOWN" and first["owner_retained"] is True
    assert load_evidence(session, "result.json") == first
    assert result["state"] == result["closure"]["state"] == "UNKNOWN"
    assert not result["normal_exit"] and peers[0].returned
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert result["closure"]["evidence_failed"] is bool(evidence_failure)
    if evidence_failure == "audio":
        assert "audio-close-recheck.json" in failed_writes
    assert requests == ["preload", "claim_character", "generate", "shutdown"]
    assert result["counts"] == dict(start=1, worker=1, preload=1, claim_character=1,
        generate=1, shutdown=1)
    assert len(rows(session)) == result["sink_receipts"] == 1
    if evidence_failure != "native":
        returned = load_evidence(session, "native-close-returned.json")
        assert returned["returned"] and returned["historical_close_failure"]
        assert returned["failure"] == "audio_worker_close_failed"
        assert returned["native"] is None  # A model is not an exact Win32 receipt.
    if evidence_failure != "audio":
        assert load_evidence(session, "audio-close-failed.json")["failure"] == "audio_worker_close_failed"
        recheck = load_evidence(session, "audio-close-recheck.json")
        assert recheck["cleanup_recheck_used"] and not recheck["storage_closed"]
    from pathlib import Path
    evidence = Path(session.plan.root) / "evidence"
    assert len(list(evidence.glob("native-close-*.json"))) <= 5
    assert "private exception text" not in "".join(p.read_text(encoding="utf-8") for p in evidence.glob("*.json"))


def test_repeated_close_failure_retains_owner_without_unbounded_rechecks(qapp, trial, monkeypatch):
    session = trial()
    peers, controllers, calls = [], [], []
    blocked = [True]
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            controllers.append(self)
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        close = peer.inner.close
        def fail_after_return():
            calls.append(get_ident())
            close()
            if blocked[0]:
                raise TtsWorkerError("private untrusted code")
        peer.inner.close = fail_after_return
        peers.append(peer)
        return peer
    observation = {}
    timer = QTimer()
    timer.setInterval(5)
    def check():
        if len(calls) < 2:
            return
        c = controllers[0]
        if "at" not in observation:
            observation["at"] = monotonic()
        if monotonic() - observation["at"] < .1:
            return
        observation.update(calls=len(calls), state=c.state,
            db_closed=c.storage.physically_closed, audio_closed=c.audio.physically_closed,
            last_failure=c.audio.last_close_failure, result=load_evidence(session, "result.json"))
        # Test teardown releases the existing worker explicitly after proving
        # that ordinary operator polling has spent its sole automatic recheck.
        blocked[0] = False
        c.retry_audio_cleanup()
        timer.stop()
    timer.timeout.connect(check)
    timer.start()
    try:
        result = operator._run(session, factory)
    finally:
        blocked[0] = False
        timer.stop()
    assert observation["calls"] == 2 and len(calls) == 3
    assert len(set(calls)) == 1 and observation["state"] != "closed"
    assert not observation["db_closed"] and not observation["audio_closed"]
    assert observation["last_failure"] == "audio_close_exception"
    assert observation["result"]["state"] == "UNKNOWN"
    assert observation["result"]["owner_retained"] is True
    assert result["state"] == result["closure"]["state"] == "UNKNOWN"
    assert peers[0].returned and result["closure"]["storage_closed"]
    assert result["counts"]["generate"] == result["counts"]["preload"] == result["counts"]["shutdown"] == 1


def test_ack_wait_keeps_native_owner_without_queueing_recheck(qapp, trial, monkeypatch):
    from pathlib import Path
    from app.normal.native_peer import ModelledBackend
    session = trial()
    controllers, peers, closes = [], [], []
    entered, release = Event(), Event()
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, close_timeout=.02, **kwargs)
            controllers.append(self)
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    class HeldReturn(ModelledBackend):
        def _reply(self, frame):
            reply = super()._reply(frame)
            if frame['type'] == 'shutdown':
                self._exit_pending = False
                entered.set()
            return reply
        def poll(self):
            if entered.is_set() and release.is_set():
                self._exit_pending = True
            return super().poll()
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        peer.inner._factory = HeldReturn
        close = peer.close
        def observed_close():
            closes.append(get_ident())
            return close()
        peer.close = observed_close
        peers.append(peer)
        return peer
    observation = {}
    timer = QTimer()
    timer.setInterval(5)
    def check():
        evidence = Path(session.plan.root) / 'evidence'
        if not entered.is_set() or not (evidence / 'close-wait.json').exists():
            return
        c = controllers[0]
        observation.update(db_closed=c.storage.physically_closed,
            audio_closed=c.audio.physically_closed, queued=c.audio._worker.commands.qsize(),
            close_calls=len(closes), failure=c.audio.last_close_failure,
            result_exists=(evidence / 'result.json').exists(),
            wait=load_evidence(session, 'native-close-return_wait.json'),
            recheck_recorded=(evidence / 'audio-close-recheck.json').exists())
        release.set()
        timer.stop()
    timer.timeout.connect(check)
    timer.start()
    try:
        result = operator._run(session, factory)
    finally:
        release.set()
        timer.stop()
    assert not observation['db_closed'] and not observation['audio_closed']
    assert observation['close_calls'] == 1 and observation['queued'] == 0
    assert observation['failure'] is None and not observation['recheck_recorded']
    assert observation['wait']['shutdown_attempted'] and not observation['wait']['returned']
    assert not observation['result_exists']
    assert result['state'] == result['closure']['state'] == 'PASS'
    assert peers[0].returned and len(closes) == 1
    assert result['closure']['audio_closed'] and result['closure']['storage_closed']
    assert result['counts']['shutdown'] == result['counts']['generate'] == 1


@pytest.mark.parametrize("fault", ["player", "controller-observer"])
def test_actual_audio_fault_before_notification_stays_unknown(qapp, trial, monkeypatch, fault):
    session = trial()
    controllers, peers = [], []
    entered, release = Event(), Event()
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, close_timeout=100, **kwargs)
            controllers.append(self)
        def begin_close(self):
            super().begin_close()
            if fault == "player":
                self.audio._player_unknown = True
            else:
                self._audio_fault = "synthetic observer failure"
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        close = peer.close
        def held():
            entered.set()
            release.wait(4)
            return close()
        peer.close = held
        peers.append(peer)
        return peer
    observation = {}
    timer = QTimer()
    timer.setInterval(5)
    def check():
        if not entered.is_set() or session.failure is None:
            return
        c = controllers[0]
        observation.update(record=load_evidence(session, "result.json"),
            db_closed=c.storage.physically_closed, peer_returned=peers[0].returned,
            faulted=c.audio_cleanup_faulted, elapsed_notice=c.shutdown_unconfirmed)
        # Test-only resolution after proving that actual faults were latched.
        c.audio._player_unknown = False
        c._audio_fault = ""
        release.set()
        timer.stop()
    timer.timeout.connect(check)
    timer.start()
    try:
        result = operator._run(session, factory)
    finally:
        release.set()
        timer.stop()
    assert observation["faulted"] and not observation["elapsed_notice"]
    assert not observation["db_closed"] and not observation["peer_returned"]
    assert observation["record"]["failure"] == "s11_owner_unconfirmed"
    assert observation["record"]["owner_retained"]
    assert load_evidence(session, "result.json") == observation["record"]
    assert result["state"] == result["closure"]["state"] == "UNKNOWN"
    assert not result["close_wait_observed"] and peers[0].returned


@pytest.mark.parametrize("interruption", [OSError, KeyboardInterrupt, SystemExit])
def test_close_wait_write_interruption_latches_unknown_and_keeps_owner(qapp, trial, monkeypatch, interruption):
    session = trial()
    controllers, peers, attempts = [], [], []
    entered, release = Event(), Event()
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, close_timeout=.02, **kwargs)
            controllers.append(self)
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    write = operator.write_once
    def unavailable(path, record):
        if path.name == "close-wait.json":
            attempts.append(1)
            raise interruption("private diagnostic text")
        return write(path, record)
    monkeypatch.setattr(operator, "write_once", unavailable)
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        close = peer.close
        def held():
            entered.set()
            release.wait(4)
            return close()
        peer.close = held
        peers.append(peer)
        return peer
    observation = {}
    timer = QTimer()
    timer.setInterval(5)
    def check():
        if not entered.is_set() or not session.failure:
            return
        from pathlib import Path
        if not (Path(session.plan.root) / "evidence/result.json").exists():
            return
        c = controllers[0]
        observation.update(record=load_evidence(session, "result.json"),
            db_closed=c.storage.physically_closed, peer_returned=peers[0].returned)
        release.set()
        timer.stop()
    timer.timeout.connect(check)
    timer.start()
    try:
        result = operator._run(session, factory)
    finally:
        release.set()
        timer.stop()
    assert attempts == [1]
    assert not observation["db_closed"] and not observation["peer_returned"]
    assert observation["record"]["failure"] == "s11_evidence_failed"
    assert load_evidence(session, "result.json") == observation["record"]
    assert result["state"] == result["closure"]["state"] == "UNKNOWN"
    assert result["closure"]["evidence_failed"] and result["close_wait_observed"]
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert session.counts["shutdown"] == session.counts["generate"] == 1


@pytest.mark.parametrize("fault", ["last-close-failure", "audio-observer", "session", "evidence", "deadline"])
def test_closed_observation_cannot_hide_actual_failure(qapp, trial, monkeypatch, fault):
    clock = [0.0]
    session = trial(lambda: clock[0])
    original = operator.SyntheticController
    class FaultAtClose(original):
        def _announce(self, state, message):
            super()._announce(state, message)
            if state == "closed":
                if fault == "last-close-failure":
                    self.audio.last_close_failure = "audio_worker_close_failed"
                elif fault == "audio-observer":
                    self._audio_fault = "synthetic observer failure"
                elif fault == "session":
                    session.fail("s11_close_failed")
                elif fault == "evidence":
                    session.close_evidence_failed = True
                else:
                    clock[0] = 601
    monkeypatch.setattr(operator, "SyntheticController", FaultAtClose)
    result = operator._run(session, lambda spec: modelled_peer_factory(session, spec))
    expected = {"last-close-failure": "s11_owner_unconfirmed", "audio-observer": "s11_owner_unconfirmed",
        "session": "s11_close_failed", "evidence": "s11_evidence_failed", "deadline": "s11_deadline"}
    assert result["state"] == result["closure"]["state"] == "UNKNOWN"
    assert result["failure"] == expected[fault] and not result["normal_exit"]
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert load_evidence(session, "result.json")["state"] == "UNKNOWN"


def test_storage_close_unconfirmed_stays_unknown_after_same_worker_retry(qapp, trial, monkeypatch):
    from app.normal.storage import NormalStore
    session = trial()
    controllers, close_lanes = [], []
    close = NormalStore.close
    def unconfirmed_once(store):
        close_lanes.append(get_ident())
        return False if len(close_lanes) == 1 else close(store)
    monkeypatch.setattr(NormalStore, "close", unconfirmed_once)
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            controllers.append(self)
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    observation = {}
    timer = QTimer()
    timer.setInterval(5)
    def check():
        if not controllers or not session.failure:
            return
        c = controllers[0]
        if c.state != "closing_unconfirmed":
            return
        observation.update(record=load_evidence(session, "result.json"),
            db_closed=c.storage.physically_closed, audio_closed=c.audio.physically_closed)
        c.retry()  # Explicit test-only retry on the same StorageWorker.
        timer.stop()
    timer.timeout.connect(check)
    timer.start()
    try:
        result = operator._run(session, lambda spec: modelled_peer_factory(session, spec))
    finally:
        timer.stop()
    assert len(close_lanes) == 2 and len(set(close_lanes)) == 1
    assert not observation["db_closed"] and observation["audio_closed"]
    assert observation["record"]["owner_retained"]
    assert load_evidence(session, "result.json") == observation["record"]
    assert result["state"] == result["closure"]["state"] == "UNKNOWN"
    assert result["failure"] == "s11_owner_unconfirmed" and result["closure"]["storage_closed"]


def test_waiting_return_tick_audio_poll_failure_is_latched_before_gui_resolves_it(qapp, trial, monkeypatch):
    from pathlib import Path
    from app.normal.audio import AudioPipeline
    session = trial()
    controllers, peers, injected, retained = [], [], [], []
    entered, release = Event(), Event()
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, close_timeout=.02, **kwargs)
            self.in_storage_close = False
            controllers.append(self)
        def _begin_storage_close(self):
            self.in_storage_close = True
            try:
                return super()._begin_storage_close()
            finally:
                self.in_storage_close = False
        def _audio_call(self, method, *args):
            result = super()._audio_call(method, *args)
            if injected and self.in_storage_close and self._audio_fault:
                retained.append(self.audio_observer_failed)
            return result
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    poll = AudioPipeline.poll
    def fail_once_after_return(audio):
        value = poll(audio)
        if (release.is_set() and controllers[0].in_storage_close
                and audio.physically_closed and not injected):
            injected.append(1)
            raise RuntimeError("private observer exception")
        return value
    monkeypatch.setattr(AudioPipeline, "poll", fail_once_after_return)
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        close = peer.close
        def held():
            entered.set()
            release.wait(4)
            return close()
        peer.close = held
        peers.append(peer)
        return peer
    wait_seen = []
    timer = QTimer()
    timer.setInterval(5)
    def check():
        if entered.is_set() and (Path(session.plan.root) / "evidence/close-wait.json").exists():
            wait_seen.append(1)
            release.set()
            timer.stop()
    timer.timeout.connect(check)
    timer.start()
    try:
        result = operator._run(session, factory)
    finally:
        release.set()
        timer.stop()
    assert wait_seen == injected == [1] and retained and all(retained)
    assert controllers[0].audio_observer_failed and not controllers[0]._audio_fault
    assert result["state"] == result["closure"]["state"] == "UNKNOWN"
    assert result["failure"] == "s11_owner_unconfirmed" and result["close_wait_observed"]
    assert load_evidence(session, "result.json")["state"] == "UNKNOWN"
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert peers[0].returned and session.counts["shutdown"] == session.counts["generate"] == 1


def test_storage_close_exception_cannot_be_hidden_by_same_poll_retry(qapp, trial, monkeypatch):
    from pathlib import Path
    from app.normal.storage import NormalStore
    session = trial()
    controllers, close_lanes, states = [], [], []
    entered, release = Event(), Event()
    close = NormalStore.close
    def interrupted_once(store):
        close_lanes.append(get_ident())
        if len(close_lanes) == 1:
            raise RuntimeError("private storage close exception")
        return close(store)
    monkeypatch.setattr(NormalStore, "close", interrupted_once)
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, close_timeout=.02, **kwargs)
            controllers.append(self)
        def _announce(self, state, message):
            states.append(state)
            super()._announce(state, message)
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        close_peer = peer.close
        def held():
            entered.set()
            release.wait(4)
            return close_peer()
        peer.close = held
        return peer
    timer = QTimer()
    timer.setInterval(5)
    def check():
        if entered.is_set() and (Path(session.plan.root) / "evidence/close-wait.json").exists():
            release.set()
            timer.stop()
    timer.timeout.connect(check)
    timer.start()
    try:
        result = operator._run(session, factory)
    finally:
        release.set()
        timer.stop()
    assert len(close_lanes) == 2 and len(set(close_lanes)) == 1
    assert "failed" in states and states[-1] == "closed"
    assert controllers[0].owner_failure_observed
    assert result["state"] == result["closure"]["state"] == "UNKNOWN"
    assert result["failure"] == "s11_owner_unconfirmed" and result["close_wait_observed"]
    assert load_evidence(session, "result.json")["state"] == "UNKNOWN"
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]


@pytest.mark.parametrize("interruption", [None, OSError, KeyboardInterrupt, SystemExit])
def test_native_timeout_latches_unknown_during_held_abort_even_if_observation_write_fails(
        qapp, trial, monkeypatch, interruption):
    from pathlib import Path
    from app.normal.native_peer import ModelledBackend
    import app.s11.transport as transport
    session = trial(shutdown_timeout=.04)
    controllers, peers, close_lanes, write_attempts = [], [], [], []
    stop_entered, release = Event(), Event()
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, close_timeout=.01, **kwargs)
            controllers.append(self)
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    class HeldAbort(ModelledBackend):
        def _reply(self, frame):
            value = super()._reply(frame)
            if frame["type"] == "shutdown":
                self._exit_pending = False
            return value
        def stop(self):
            stop_entered.set()
            if release.is_set():
                return super().stop()
    write = transport.write_once
    def unavailable(path, record):
        if path.name == "native-close-abort_wait.json":
            write_attempts.append(record)
            if interruption is not None:
                raise interruption("private timeout observation")
        return write(path, record)
    monkeypatch.setattr(transport, "write_once", unavailable)
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        peer.inner._factory = HeldAbort
        close = peer.close
        def observed():
            close_lanes.append(get_ident())
            return close()
        peer.close = observed
        peers.append(peer)
        return peer
    observation = {}
    timer = QTimer()
    timer.setInterval(5)
    def check():
        evidence = Path(session.plan.root) / "evidence"
        if not stop_entered.is_set() or not (evidence / "result.json").exists():
            return
        c = controllers[0]
        if not observation:
            observation.update(at=monotonic(), record=load_evidence(session, "result.json"),
                peer_returned=peers[0].returned, db_closed=c.storage.physically_closed)
        if monotonic() - observation["at"] < .05:
            return
        observation.update(still_retained=not peers[0].returned and not c.storage.physically_closed,
            record_unchanged=load_evidence(session, "result.json") == observation["record"])
        release.set()
        timer.stop()
    timer.timeout.connect(check)
    timer.start()
    try:
        result = operator._run(session, factory)
    finally:
        release.set()
        timer.stop()
    assert len(write_attempts) == 1
    assert write_attempts[0]["failure"] == "audio_worker_timeout" and not write_attempts[0]["returned"]
    assert not observation["peer_returned"] and not observation["db_closed"]
    assert observation["still_retained"] and observation["record_unchanged"]
    assert observation["record"]["state"] == "UNKNOWN"
    assert observation["record"]["failure"] == "s11_close_failed"
    assert observation["record"]["owner_retained"] and not observation["record"]["deadline_exceeded"]
    assert load_evidence(session, "result.json") == observation["record"]
    assert result["state"] == result["closure"]["state"] == "UNKNOWN"
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert result["closure"]["evidence_failed"] is (interruption is not None)
    assert len(close_lanes) == 2 and len(set(close_lanes)) == 1
    assert session.counts["shutdown"] == session.counts["generate"] == 1


def test_safe_sink_refuses_invalid_wav_without_creating_hardware(tmp_path):
    path = tmp_path / "invalid.wav"
    path.write_bytes(b"x" * 44)
    sink = operator.SafeSink(tmp_path)
    with pytest.raises(ValueError):
        sink.play(path, playback_id="synthetic", start_authorized=lambda: True)
    assert sink.receipts == [] and sink.poll() == ()
    assert not sink.physically_closed
    sink.shutdown()
    assert sink.physically_closed and sink.is_quiescent()


def test_preparation_never_calls_live_operator(qapp, trial, monkeypatch):
    session = trial()
    def denied(*args, **kwargs):
        raise AssertionError("the live trusted operator is forbidden in preparation")
    monkeypatch.setattr(operator, "run_approved_trial", denied)
    result = operator._run(session, lambda spec: modelled_peer_factory(session, spec))
    assert result["state"] == "PASS" and result["live"] is False


@pytest.mark.parametrize("name", ["closure.json", "result.json"])
@pytest.mark.parametrize("boundary", ["fsync", "publish"])
def test_final_evidence_io_failure_cannot_commit_pass(qapp, trial, monkeypatch, name, boundary):
    session = trial()
    root = Path(session.plan.root) / "evidence"
    failed = []
    if boundary == "fsync":
        prepare = operator.prepared_record
        @contextmanager
        def inject_fsync(path, value):
            if path.name != name:
                with prepare(path, value) as publish:
                    yield publish
                return
            def fail_fsync(_fd):
                # Bytes may already be visible in staging, but no JSON target
                # can have been installed until both preparations succeed.
                assert json.loads(path.with_suffix(".pending").read_bytes())["state"] == "PASS"
                assert not (root / "closure.json").exists() and not (root / "result.json").exists()
                failed.append(path.name)
                raise OSError("synthetic fsync failure")
            with monkeypatch.context() as mp:
                mp.setattr(evidence.os, "fsync", fail_fsync)
                with prepare(path, value) as publish:
                    yield publish
        monkeypatch.setattr(operator, "prepared_record", inject_fsync)
    else:
        publish = evidence._publish
        def inject_publication(staging, path):
            if path.name == name:
                failed.append(path.name)
                raise KeyboardInterrupt("synthetic publication interruption")
            publish(staging, path)
        monkeypatch.setattr(evidence, "_publish", inject_publication)

    result = operator._run(session, lambda spec: modelled_peer_factory(session, spec))
    assert failed == [name]
    assert result["state"] == "UNKNOWN" and not result["normal_exit"]
    assert result["failure"] == "s11_evidence_failed"
    assert result["closure"]["controller_closed"]
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert rows(session) == [("SUCCEEDED", session.plan.user, session.plan.assistant)]
    assert not (root / "result.json").exists() and not list(root.glob("*.pending"))
    if name == "result.json" and boundary == "publish":
        assert load_evidence(session, "closure.json") == result["closure"]
        assert result["closure"]["state"] == "PASS"  # Only a provisional witness.
    else:
        assert not (root / "closure.json").exists() and result["closure"]["evidence_failed"]
    with pytest.raises(TtsWorkerError, match="s11_final_evidence_unconfirmed"):
        evidence.verify_pass_evidence(session.plan, result)


@pytest.mark.parametrize("boundary", ["result-fsync", "closure-publish"])
def test_deadline_crossing_during_final_evidence_does_not_publish_pass(
        qapp, trial, monkeypatch, boundary):
    now = [0.0]
    session = trial(lambda: now[0])
    root = Path(session.plan.root) / "evidence"
    moved = []
    if boundary == "result-fsync":
        prepare = operator.prepared_record
        fsync = evidence.os.fsync
        @contextmanager
        def slow_result(path, value):
            if path.name != "result.json" or value["state"] != "PASS":
                with prepare(path, value) as publish:
                    yield publish
                return
            def slow_fsync(fd):
                fsync(fd)
                now[0] = 600.0
                moved.append(True)
            with monkeypatch.context() as mp:
                mp.setattr(evidence.os, "fsync", slow_fsync)
                with prepare(path, value) as publish:
                    yield publish
        monkeypatch.setattr(operator, "prepared_record", slow_result)
    else:
        publish = evidence._publish
        def slow_closure(staging, path):
            publish(staging, path)
            if path.name == "closure.json":
                now[0] = 600.0
                moved.append(True)
        monkeypatch.setattr(evidence, "_publish", slow_closure)
    result = operator._run(session, lambda spec: modelled_peer_factory(session, spec))
    assert moved and result["state"] == "UNKNOWN" and result["deadline_exceeded"]
    assert result["failure"] == "s11_deadline" and not result["normal_exit"]
    assert load_evidence(session, "result.json") == {key: value for key, value in result.items() if key != "closure"}
    closure = load_evidence(session, "closure.json")
    assert result["closure"] == closure
    assert closure["deadline_exceeded"] is (boundary == "result-fsync")
    assert closure["state"] == ("UNKNOWN" if boundary == "result-fsync" else "PASS")
    assert "closure_sha256" not in result and not list(root.glob("*.pending"))
    with pytest.raises(TtsWorkerError, match="s11_final_evidence_unconfirmed"):
        evidence.verify_pass_evidence(session.plan, result)


@pytest.mark.parametrize("interrupted", [False, True])
def test_authoritative_publication_is_the_commit_point(qapp, trial, monkeypatch, interrupted):
    now = [0.0]
    session = trial(lambda: now[0])
    publish = evidence._publish
    def complete_then_advance_clock(staging, path):
        publish(staging, path)
        if path.name == "result.json":
            now[0] = 600.0
            if interrupted:
                raise OSError("synthetic move reporting interruption")
    monkeypatch.setattr(evidence, "_publish", complete_then_advance_clock)

    result = operator._run(session, lambda spec: modelled_peer_factory(session, spec))
    assert session.expired and session.failure is None
    committed, closure = evidence.verify_pass_evidence(session.plan, result)
    assert committed["state"] == closure["state"] == "PASS"
    assert committed["deadline_exceeded"] is closure["deadline_exceeded"] is False


@pytest.mark.parametrize("fault", ["missing", "malformed", "unbound-legacy", "foreign-plan", "pending",
                                  "wrong-hash", "wrong-deadline", "return-mismatch"])
def test_final_pair_verifier_rejects_incomplete_or_mismatched_pass(qapp, trial, fault):
    session = trial()
    output = operator._run(session, lambda spec: modelled_peer_factory(session, spec))
    result, closure = evidence.verify_pass_evidence(session.plan, output)
    root = Path(session.plan.root) / "evidence"
    if fault == "missing":
        (root / "closure.json").unlink()
    elif fault == "malformed":
        (root / "result.json").write_bytes(b'{"state":"PASS"')
    elif fault == "pending":
        (root / "result.pending").write_bytes(b'{"state":"PASS"')
    elif fault == "return-mismatch":
        output["accepted_turns"] = 0
    else:
        if fault == "unbound-legacy":
            del result["closure_sha256"]
        elif fault == "foreign-plan":
            result["plan"] = closure["plan"] = "f" * 64
            (root / "closure.json").write_bytes(evidence.record_bytes(closure))
            result["closure_sha256"] = sha256(evidence.record_bytes(closure)).hexdigest()
        elif fault == "wrong-hash":
            result["closure_sha256"] = "f" * 64
        elif fault == "wrong-deadline":
            closure["deadline_exceeded"] = True
            (root / "closure.json").write_bytes(evidence.record_bytes(closure))
            result["closure_sha256"] = sha256(evidence.record_bytes(closure)).hexdigest()
        (root / "result.json").write_bytes(evidence.record_bytes(result))
        output = dict(result, closure=closure)
    with pytest.raises(TtsWorkerError, match="s11_final_evidence_unconfirmed"):
        evidence.verify_pass_evidence(session.plan, output)


@pytest.mark.parametrize("already_present", ["result.json", "result.pending"])
def test_exclusive_evidence_never_overwrites_existing_file(tmp_path, already_present):
    occupied = tmp_path / already_present
    occupied.write_bytes(b"original")
    with pytest.raises(OSError):
        evidence.publish_record(tmp_path / "result.json", {"state": "UNKNOWN"})
    assert occupied.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [occupied]


def test_unconfirmed_published_closure_never_gets_a_result(qapp, trial, monkeypatch):
    session = trial()
    root = Path(session.plan.root) / "evidence"
    publish = evidence._publish
    def corrupt_closure(staging, path):
        publish(staging, path)
        if path.name == "closure.json":
            path.write_bytes(b'{"state":"PASS"')
    monkeypatch.setattr(evidence, "_publish", corrupt_closure)
    result = operator._run(session, lambda spec: modelled_peer_factory(session, spec))
    assert result["state"] == "UNKNOWN" and result["failure"] == "s11_evidence_failed"
    assert result["closure"]["evidence_failed"] and result["closure"]["controller_closed"]
    assert not (root / "result.json").exists() and not list(root.glob("*.pending"))


@pytest.mark.parametrize("interruption", [OSError, KeyboardInterrupt, SystemExit])
def test_native_observation_write_failure_keeps_normal_return_but_result_unknown(
        qapp, trial, monkeypatch, interruption):
    import app.s11.transport as transport
    session = trial()
    peers = []
    write = transport.write_once
    def unavailable(path, record):
        if path.name.startswith("native-close-"):
            raise interruption("private diagnostic exception")
        return write(path, record)
    monkeypatch.setattr(transport, "write_once", unavailable)
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        peers.append(peer)
        return peer
    result = operator._run(session, factory)
    assert result["state"] == result["closure"]["state"] == "UNKNOWN"
    assert result["failure"] == "s11_evidence_failed" and not result["normal_exit"]
    assert result["closure"]["evidence_failed"] and result["closure"]["audio_closed"]
    assert result["closure"]["storage_closed"] and peers[0].returned
    assert not peers[0].historical_close_failure and peers[0].inner._backend.exit_code == 0
    assert result["counts"]["generate"] == result["counts"]["shutdown"] == 1


def test_nested_event_loop_exit_cannot_return_with_live_controller(qapp, trial, monkeypatch):
    session = trial()
    original = operator._Operator
    class Interrupted(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            QTimer.singleShot(0, self.loop.quit)
    monkeypatch.setattr(operator, "_Operator", Interrupted)
    result = operator._run(session, lambda spec: modelled_peer_factory(session, spec))
    assert result["state"] == "UNKNOWN" and not result["normal_exit"]
    assert result["failure"] == "s11_event_loop_interrupted"
    assert result["closure"]["controller_closed"]
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert result["synthetic_generation_count"] == 0


@pytest.mark.parametrize("expire", [False, True], ids=["committed", "deadline"])
def test_main_creation_waits_for_same_db_owner_before_audio(qapp, trial, monkeypatch, expire):
    from app.normal.storage import NormalStore
    clock = [0.0]
    session = trial(lambda: clock[0])
    entered, release = Event(), Event()
    controllers, peers, calls = [], [], []
    create = NormalStore.create_main
    def held(store, *args, **kwargs):
        calls.append(args[0])
        assert store.connection.execute("SELECT COUNT(*) FROM conversations").fetchone() == (0,)
        entered.set()
        assert release.wait(4)
        return create(store, *args, **kwargs)
    monkeypatch.setattr(NormalStore, "create_main", held)
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            controllers.append(self)
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        peers.append(peer)
        return peer
    observation = {}
    timer = QTimer()
    timer.setInterval(5)
    def check():
        if not entered.is_set():
            return
        c = controllers[0]
        if not observation:
            observation.update(db_closed=c.storage.physically_closed,
                conversations=c.snapshot.conversations, selected=c.snapshot.selected,
                can_send=c.can_send, peers=len(peers), sends=c.send_count)
        if expire:
            clock[0] = 601
            if session.failure is None:
                return
            observation["closing"] = c.closing
            observation["db_closed_while_pending"] = c.storage.physically_closed
        release.set()
        timer.stop()
    timer.timeout.connect(check)
    timer.start()
    try:
        result = operator._run(session, factory)
    finally:
        release.set()
        timer.stop()
    assert entered.is_set() and calls == [session.plan.character_id]
    assert observation["conversations"] == () and observation["selected"] == ""
    assert not observation["can_send"] and not observation["db_closed"]
    assert observation["peers"] == observation["sends"] == 0
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    database = __import__("pathlib").Path(session.plan.root) / "chat/conversations/conversations.sqlite3"
    connection = sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        assert connection.execute(
            "SELECT character_id,role FROM normal_conversation_roles").fetchall() == [
                (session.plan.character_id, "MAIN")]
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        connection.close()
    if expire:
        assert observation["closing"] and not observation["db_closed_while_pending"]
        assert result["state"] == "UNKNOWN" and result["failure"] == "s11_deadline"
        assert result["accepted_turns"] == result["synthetic_generation_count"] == 0
        assert peers == [] and rows(session) == []
    else:
        assert result["state"] == "PASS"
        assert result["accepted_turns"] == result["synthetic_generation_count"] == 1
        assert len(peers) == 1 and peers[0].returned
        assert rows(session) == [("SUCCEEDED", session.plan.user, session.plan.assistant)]


@pytest.mark.parametrize("outcome", ["absent", "pending", "exception", "wrong-role"])
def test_main_creation_failure_never_starts_tts_or_retries(qapp, trial, monkeypatch, outcome):
    from app.normal.conversations import ConversationResult
    from app.normal.storage import NormalStore
    session = trial()
    calls, peers = [], []
    create = NormalStore.create_main
    def failed(store, *args, **kwargs):
        calls.append(args[0])
        if outcome == "exception":
            raise OSError("synthetic MAIN failure")
        if outcome == "absent":
            return ConversationResult("absent", store.snapshot())
        result = create(store, *args, **kwargs)
        if outcome == "pending":
            # Model a committed write whose result cannot yet be confirmed.
            return ConversationResult("pending", code="synthetic_unconfirmed")
        snapshot = replace(result.snapshot, conversations=tuple(
            replace(c, role="SUB") for c in result.snapshot.conversations))
        return replace(result, snapshot=snapshot)
    monkeypatch.setattr(NormalStore, "create_main", failed)
    controllers, observation = [], {}
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            controllers.append(self)
    monkeypatch.setattr(operator, "SyntheticController", Captured)
    timer = QTimer()
    timer.setInterval(5)
    def confirm():
        if controllers and session.failure and controllers[0]._conversation_unconfirmed:
            c = controllers[0]
            observation.update(closing=c.closing, db_closed=c.storage.physically_closed,
                recorded=load_evidence(session, "result.json")["state"])
            # Test-only confirmation releases the existing UNKNOWN close barrier.
            # It checks the same DB intent, never creates a second MAIN.
            observation["reconcile"] = c.reconcile_conversations()
            timer.stop()
    timer.timeout.connect(confirm)
    timer.start()
    try:
        result = operator._run(session, lambda spec: peers.append(spec))
    finally:
        timer.stop()
    assert calls == [session.plan.character_id] and peers == []
    if outcome in ("pending", "exception"):
        assert observation == dict(closing=True, db_closed=False, recorded="UNKNOWN", reconcile=True)
    assert result["state"] == "UNKNOWN" and not result["normal_exit"]
    expected = "s11_owner_unconfirmed" if outcome in ("pending", "exception") else "s11_main_creation_failed"
    assert result["failure"] == expected
    assert result["counts"] == dict(start=1, preload=0,
        claim_character=0, generate=0, shutdown=0)
    assert result["counts"].get("worker", 0) == 0
    assert result["accepted_turns"] == result["synthetic_generation_count"] == 0
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert rows(session) == []
