"""S11 operatorの同一compositionを非live・模擬Nativeだけで検証する。"""
from dataclasses import replace
import builtins
import json
import socket
import sqlite3
import subprocess
from threading import Event
from time import monotonic, sleep

from PySide6.QtCore import QTimer

import pytest

from app.normal.irodori_launch import synthetic_launch_spec
from app.normal.tts_worker import TtsWorkerError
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
    def make(clock=monotonic):
        root = tmp_path / ("trial-" + str(len(sessions)))
        launch = replace(synthetic_launch_spec(output_root=root / "chat" / "audio"),
                         work_root=str(root / "runtime"))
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
    from pathlib import Path
    return json.loads((Path(session.plan.root) / "evidence" / name).read_text(encoding="utf-8"))


def test_one_synthetic_turn_uses_normal_worker_native_and_no_speaker(qapp, trial):
    session = trial()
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
    assert load_evidence(session, "result.json")["state"] == "PASS"
    assert load_evidence(session, "closure.json") == result["closure"]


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


def test_unknown_shutdown_records_failure_and_keeps_db_until_same_peer_returns(qapp, trial, monkeypatch):
    session = trial()
    controllers = []
    release, entered = Event(), Event()
    original = operator.SyntheticController
    class Captured(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, close_timeout=.02, **kwargs)
            controllers.append(self)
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
        if not c.shutdown_unconfirmed:
            return
        observation.update(state=c.state, db_closed=c.storage.physically_closed,
            peer_returned=peers[0].returned)
        # UNKNOWN must be persisted while the exact resource owner is retained.
        if session.failure is None:
            return
        observation["record"] = load_evidence(session, "result.json")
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
    assert observation["record"]["state"] == "UNKNOWN"
    assert observation["record"]["owner_retained"] is True
    assert result["state"] == "UNKNOWN" and not result["normal_exit"]
    assert result["closure"]["controller_closed"] and peers[0].returned
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert result["closure"]["state"] == "UNKNOWN"
    assert session.counts["generate"] == 1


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


def test_result_write_failure_still_waits_for_normal_owners(qapp, trial, monkeypatch):
    session = trial()
    def unavailable(_result):
        raise OSError("synthetic evidence failure")
    monkeypatch.setattr(session, "write_result", unavailable)
    result = operator._run(session, lambda spec: modelled_peer_factory(session, spec))
    assert result["state"] == "UNKNOWN" and not result["normal_exit"]
    assert result["failure"] == "s11_evidence_failed"
    assert result["closure"]["controller_closed"]
    assert result["closure"]["storage_closed"] and result["closure"]["audio_closed"]
    assert result["closure"]["evidence_failed"] is True
    assert load_evidence(session, "closure.json") == result["closure"]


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
