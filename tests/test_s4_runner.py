"""S4 bounded rehearsal through actual Qt, SQLite and the S3 HTTP stack."""
from dataclasses import replace
import json
import os
import socket
import sqlite3
from threading import Event
from time import monotonic, sleep

import pytest

from app.llm.http_offline import SyntheticBackend, SyntheticNetworkStream
from app.llm.offline import synthetic_events
from app.llm.responses import LLMFailure
from app.s1.model import InitialWrite, TerminalWrite
from app.s1.storage import Sandbox, StorageWorker
from app.s4 import runner
from app.s4.plan import TrialFailure, TrialPlan
from test_s1_gui import wait


@pytest.fixture(autouse=True)
def prohibit_network_and_credentials(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("network attempt prohibited")
    for name in ("create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, denied)
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    original_get, original_item = os._Environ.get, os._Environ.__getitem__
    forbidden = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE"}
    def check(key):
        if key.upper().startswith("OPENAI_") or key.upper() in forbidden:
            raise AssertionError("credential/network environment lookup prohibited")
    def guarded_get(self, key, default=None):
        check(key)
        return original_get(self, key, default)
    def guarded_item(self, key):
        check(key)
        return original_item(self, key)
    monkeypatch.setattr(os._Environ, "get", guarded_get)
    monkeypatch.setattr(os._Environ, "__getitem__", guarded_item)


@pytest.fixture
def rehearsal(qapp, tmp_path):
    trials, gates, faults = [], [], []
    def make(*, hook=None, backend_factory=None, paused=False):
        target = Sandbox.prepare(tmp_path / ("trial-" + str(len(trials))), create=True)
        storage = StorageWorker(target, hook=hook) if hook is not None else None
        trial = runner.create_offline_trial(target, backend_factory=backend_factory,
                                             storage=storage, close_timeout=.03)
        trials.append(trial)
        if paused:
            trial.timer.stop()
            wait(qapp, lambda: trial.controller.can_send)
        return trial
    make.gates, make.faults = gates, faults
    yield make
    for gate in gates:
        gate.set()
    for fault in faults:
        fault[0] = False
    for trial in trials:
        trial.timer.stop()
        for worker in trial.workers:
            worker.stop()
            worker.retry_cleanup()
        for worker in trial.workers:
            wait(qapp, lambda worker=worker: worker.physically_finished, timeout=5)
        controller = trial.controller
        controller.timer.stop()
        controller.storage._store.hook = lambda *_: None
        if not controller.storage.physically_closed:
            if not controller.storage._closing:
                future = controller.storage.submit("close")
                wait(qapp, future.done)
            wait(qapp, lambda: controller.storage.physically_closed)
        trial.credentials.close()


def finished(qapp, trial):
    wait(qapp, lambda: trial.controller.state == "closed", timeout=5)
    return trial.summary()


def rows(trial):
    target = trial.controller.storage.target
    connection = sqlite3.connect(target.database.as_uri() + "?mode=ro", uri=True)
    try:
        return connection.execute("SELECT status,user_text,assistant_text FROM turns ORDER BY accepted_at_us").fetchall()
    finally:
        connection.close()


def backend_body(backend):
    return b"".join(backend.streams[0].writes).split(b"\r\n\r\n", 1)[1]


def wire(events):
    data = b"".join(("event: " + event["type"] + "\ndata: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode()
                    for event in events)
    return (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: " +
            str(len(data)).encode() + b"\r\nConnection: close\r\n\r\n" + data)


def test_full_rehearsal_posts_exact_preview_and_second_stops_without_secrets(qapp, rehearsal):
    trial = rehearsal()
    signals = []
    trial.finished.connect(lambda: signals.append(trial.summary()))
    notices = []
    trial.changed.connect(lambda: notices.append(trial.summary()))
    result = finished(qapp, trial)
    assert result["trial_passed"] and result["normal_exit"]
    assert result["post_attempts"] == result["reserved_posts"] == 2
    assert result["turn_statuses"] == ["SUCCEEDED", "CANCELLED"]
    assert len(signals) == 1 and len(trial.backends) == 2
    assert notices and all(item["wait_state"] != "awaiting_unsaved_decision" for item in notices)
    assert [backend_body(backend) for backend in trial.backends] == [trial.plan.body(0), trial.plan.body(1)]
    saved = rows(trial)
    assert saved[0][0] == "SUCCEEDED" and saved[0][2]
    assert saved[1][0] == "CANCELLED" and saved[1][2] is None
    assert saved[0][1] == trial.plan.inputs[0] and saved[1][1] == trial.plan.inputs[1]
    assert b"synthetic-s4-offline-token" not in trial.controller.storage.target.database.read_bytes()
    assert "synthetic-s4-offline-token" not in json.dumps(result)
    with pytest.raises(LLMFailure):
        trial.credentials()
    assert not trial.controller.send(trial.plan.inputs[0])


def test_second_completed_first_is_preserved_as_success(qapp, rehearsal):
    class FinalOnly(SyntheticBackend):
        def __init__(self):
            super().__init__(delay=0)
            events = list(synthetic_events("合成canonical final"))
            self.wire = wire([events[0], events[-1]])
    trial = rehearsal(backend_factory=lambda index, control: FinalOnly())
    result = finished(qapp, trial)
    assert result["trial_passed"] and result["turn_statuses"] == ["SUCCEEDED", "SUCCEEDED"], result
    assert result["post_attempts"] == 2
    assert rows(trial)[1][2] == "合成canonical final"


def test_initial_commit_is_required_before_reservation_http_or_credential(qapp, rehearsal, monkeypatch):
    entered, release = Event(), Event()
    rehearsal.gates.append(release)
    calls = []
    original = runner.SessionCredentials.__call__
    def track(source):
        calls.append("synthetic-credential")
        return original(source)
    monkeypatch.setattr(runner.SessionCredentials, "__call__", track)
    def hook(stage, command, connection):
        if isinstance(command, InitialWrite) and stage == "before_commit" and not entered.is_set():
            entered.set()
            assert release.wait(4)
    trial = rehearsal(hook=hook)
    wait(qapp, entered.is_set)
    assert trial.budget.reserved_count == trial.budget.post_attempt_count == 0
    assert not trial.backends and not calls
    release.set()
    assert finished(qapp, trial)["trial_passed"]
    assert len(calls) == 2


def test_initial_save_absent_stops_before_any_post(qapp, rehearsal):
    fault = [True]
    rehearsal.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and isinstance(command, InitialWrite) and stage == "before_commit":
            raise OSError("synthetic save failure")
    trial = rehearsal(hook=hook)
    result = finished(qapp, trial)
    assert not result["trial_passed"] and result["normal_exit"]
    assert result["halt_reason"] == "persistence"
    assert result["reserved_posts"] == result["post_attempts"] == 0
    assert not trial.backends and rows(trial) == []


def test_initial_unknown_never_starts_http_and_requires_explicit_reconcile(qapp, rehearsal):
    fault = [True]
    rehearsal.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and isinstance(command, InitialWrite) and stage in ("after_commit", "before_fence"):
            raise OSError("synthetic unknown save")
    trial = rehearsal(hook=hook)
    signals = []
    trial.finished.connect(lambda: signals.append(1))
    wait(qapp, lambda: trial.budget.summary()["halted"])
    assert trial.summary()["halt_reason"] == "persistence" and not trial.summary()["normal_exit"]
    assert not signals and not trial.backends
    assert trial.summary()["wait_state"] == "awaiting_persistence"
    assert trial.budget.reserved_count == 0
    fault[0] = False
    assert trial.controller.retry()
    result = finished(qapp, trial)
    assert result["post_attempts"] == 0 and result["reserved_posts"] == 0 and not result["trial_passed"]
    assert rows(trial)[0][0] == "CANCELLED"


def test_unsaved_final_halts_second_and_manual_save_does_not_call_http(qapp, rehearsal):
    fault = [True]
    rehearsal.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and isinstance(command, TerminalWrite) and stage == "before_commit":
            raise OSError("synthetic terminal save failure")
    trial = rehearsal(hook=hook)
    wait(qapp, lambda: trial.budget.summary()["halted"])
    retained = trial.controller.unsaved_text
    assert retained and trial.summary()["halt_reason"] == "persistence"
    assert trial.summary()["wait_state"] == "awaiting_unsaved_decision"
    assert trial.budget.post_attempt_count == 1 and len(trial.backends) == 1
    assert not trial.summary()["normal_exit"]
    fault[0] = False
    assert trial.controller.retry()
    result = finished(qapp, trial)
    assert result["post_attempts"] == 1 and not result["trial_passed"]
    assert rows(trial)[0][2] == retained


def test_saved_final_cleanup_unconfirmed_never_allows_second(qapp, rehearsal):
    fault = [True]
    rehearsal.faults.append(fault)
    class FaultStream(SyntheticNetworkStream):
        def close(self):
            if fault[0]:
                raise OSError("synthetic private close failure")
            super().close()
    class FaultBackend(SyntheticBackend):
        def connect_tcp(self, *args, **kwargs):
            stream = FaultStream(self.wire, delay=0)
            self.streams.append(stream)
            return stream
    trial = rehearsal(backend_factory=lambda index, control: FaultBackend())
    signals = []
    trial.finished.connect(lambda: signals.append(1))
    wait(qapp, lambda: trial.summary()["halt_reason"] == "unconfirmed")
    assert trial.controller.active.terminal_saved
    assert trial.controller.active.terminal.status == "SUCCEEDED"
    assert trial.budget.post_attempt_count == 1 and trial.budget.reserved_count == 1
    assert not trial.summary()["physical_return_confirmed"] and not signals
    assert trial.summary()["wait_state"] == "awaiting_cleanup"
    notices = []
    trial.changed.connect(lambda: notices.append(trial.summary()))
    trial._notify()
    before = len(notices)
    for _ in range(5):
        trial.tick()
    assert len(notices) == before
    fault[0] = False
    assert trial.controller.retry()
    result = finished(qapp, trial)
    assert result["post_attempts"] == 1 and not result["trial_passed"]
    assert rows(trial)[0][0] == "SUCCEEDED" and rows(trial)[0][2]


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_http_error_never_starts_second_or_saves_error_body(qapp, rehearsal, status):
    class ErrorBackend(SyntheticBackend):
        def __init__(self):
            super().__init__(delay=0)
            self.wire = (b"HTTP/1.1 " + str(status).encode() + b" Error\r\nContent-Length: 22\r\n"
                         b"Connection: close\r\n\r\nsynthetic-private-body")
    trial = rehearsal(backend_factory=lambda index, control: ErrorBackend())
    result = finished(qapp, trial)
    assert result["post_attempts"] == result["reserved_posts"] == 1
    assert result["halt_reason"] == "provider" and not result["trial_passed"]
    assert rows(trial)[0][0] == "FAILED" and rows(trial)[0][2] is None
    assert b"synthetic-private-body" not in trial.controller.storage.target.database.read_bytes()


@pytest.mark.parametrize("field", ["settings", "persona", "name", "history", "large_history", "pristine"])
def test_plan_mismatch_is_rejected_before_initial_save(qapp, rehearsal, field):
    trial = rehearsal(paused=True)
    controller = trial.controller
    if field == "settings":
        controller.llm_settings = replace(controller.llm_settings, model="foreign-offline-model")
    elif field in ("persona", "name"):
        expected = trial.plan.request(0)
        controller.character_source = lambda cid: (("foreign-name" if field == "name" else expected.character_name),
                                                    "foreign-persona" if field == "persona" else expected.persona)
    elif field in ("history", "large_history"):
        original = controller.send
        def modified_send(text):
            controller.snapshot = replace(controller.snapshot, history=((("x" * 32768, "y" * 32768),) * 8 if field == "large_history" else (("synthetic-old", "synthetic-old-reply"),)))
            return original(text)
        controller.send = modified_send
    else:
        controller.snapshot = replace(controller.snapshot, conversations=tuple(
            replace(item, next_seq=2) for item in controller.snapshot.conversations))
    trial.tick()
    result = finished(qapp, trial)
    assert result["halt_reason"] == "validation" and result["reserved_posts"] == result["post_attempts"] == 0
    assert not trial.backends and rows(trial) == []


def test_changed_wire_body_is_rejected_before_network_write(qapp, rehearsal, monkeypatch):
    original = runner._TrialTransport.handle_request
    def corrupted(self, request):
        request._content = request.content.replace(b"gpt-4.1-mini", b"gpt-4.1-MINI")
        return original(self, request)
    monkeypatch.setattr(runner._TrialTransport, "handle_request", corrupted)
    trial = rehearsal()
    result = finished(qapp, trial)
    assert result["halt_reason"] == "validation"
    assert result["reserved_posts"] == 1 and result["post_attempts"] == 0
    assert len(trial.backends) == 1 and not trial.backends[0].streams
    assert rows(trial)[0][0] == "FAILED"


def test_same_target_or_reopened_sandbox_cannot_start_another_instance(qapp, rehearsal, monkeypatch):
    trial = rehearsal()
    assert finished(qapp, trial)["trial_passed"]
    target = trial.controller.storage.target
    claim = (target.root / runner.CLAIM_NAME).read_bytes()
    def forbidden(*args, **kwargs):
        raise AssertionError("storage/controller allocation prohibited on reuse")
    monkeypatch.setattr(runner, "ConversationController", forbidden)
    for candidate in (target, Sandbox.prepare(target.root)):
        with pytest.raises(TrialFailure):
            runner.create_offline_trial(candidate)
    assert (target.root / runner.CLAIM_NAME).read_bytes() == claim
    assert rows(trial)[0][0] == "SUCCEEDED"


def test_unreturned_worker_cannot_emit_finished_or_claim_normal_exit(qapp, rehearsal):
    entered, release = Event(), Event()
    rehearsal.gates.append(release)
    class BlockedStream(SyntheticNetworkStream):
        def read(self, *args, **kwargs):
            entered.set()
            assert release.wait(4)
            return super().read(*args, **kwargs)
    class BlockedBackend(SyntheticBackend):
        def connect_tcp(self, *args, **kwargs):
            stream = BlockedStream(self.wire, delay=0)
            self.streams.append(stream)
            return stream
    trial = rehearsal(backend_factory=lambda index, control: BlockedBackend())
    signals = []
    trial.finished.connect(lambda: signals.append(1))
    wait(qapp, entered.is_set)
    trial.stop()
    wait(qapp, lambda: trial.controller.shutdown_unconfirmed)
    assert not trial.summary()["normal_exit"] and not trial.summary()["physical_return_confirmed"]
    assert not signals and len(trial.backends) == 1
    release.set()
    result = finished(qapp, trial)
    assert result["normal_exit"] and not result["trial_passed"] and result["post_attempts"] == 1


def test_second_no_delta_is_stopped_after_two_seconds_in_owner_order(qapp, rehearsal, monkeypatch):
    offset = [0]
    monkeypatch.setattr(runner, "monotonic", lambda: monotonic() + offset[0])
    class Heartbeats(SyntheticNetworkStream):
        def __init__(self):
            super().__init__(b"", delay=0)
            self.header_sent = False
        def read(self, max_bytes, timeout=None):
            if not self.header_sent:
                self.header_sent = True
                return b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
            sleep(.005)
            return b": heartbeat\n\n"
    class HeartbeatBackend(SyntheticBackend):
        def connect_tcp(self, *args, **kwargs):
            stream = Heartbeats()
            self.streams.append(stream)
            return stream
    trial = rehearsal(backend_factory=lambda index, control: SyntheticBackend() if index == 0 else HeartbeatBackend())
    wait(qapp, lambda: trial.budget.post_attempt_count == 2)
    assert not trial.controller.partial and trial._second_started is not None
    offset[0] = 3
    trial.tick()
    result = finished(qapp, trial)
    assert result["trial_passed"] and result["turn_statuses"] == ["SUCCEEDED", "CANCELLED"]
    assert result["post_attempts"] == 2


def test_final_accepted_before_whole_trial_stop_keeps_save_obligation(qapp, rehearsal):
    entered, release = Event(), Event()
    rehearsal.gates.append(release)
    def hook(stage, command, connection):
        if isinstance(command, TerminalWrite) and stage == "before_commit":
            entered.set()
            assert release.wait(4)
    trial = rehearsal(hook=hook)
    wait(qapp, entered.is_set)
    final = trial.controller.active.completed_text
    assert final
    trial.stop()
    assert trial.controller.active.completed_text == final
    release.set()
    result = finished(qapp, trial)
    assert result["post_attempts"] == 1 and not result["trial_passed"]
    assert rows(trial)[0] == ("SUCCEEDED", trial.plan.inputs[0], final)


def test_first_stop_before_queued_final_ignores_late_result_and_never_starts_second(qapp, rehearsal):
    trial = rehearsal(paused=True)
    def cancel_on_delta():
        if trial.phase == "first_running" and trial.controller.partial:
            trial.stop()
    trial.controller.changed.connect(cancel_on_delta)
    trial.tick()
    result = finished(qapp, trial)
    assert result["post_attempts"] == 1 and not result["trial_passed"]
    assert rows(trial)[0][0] == "CANCELLED" and rows(trial)[0][2] is None


def test_db_close_failure_is_visible_and_trial_does_not_pass_after_retry(qapp, rehearsal):
    fault = [True]
    rehearsal.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and stage == "before_close":
            raise OSError("synthetic DB close failure")
    trial = rehearsal(hook=hook)
    notices, done = [], []
    trial.changed.connect(lambda: notices.append(trial.summary()))
    trial.finished.connect(lambda: done.append(1))
    wait(qapp, lambda: trial.controller.state == "closing_unconfirmed")
    result = trial.summary()
    assert result["wait_state"] == "awaiting_cleanup"
    assert result["halt_reason"] == "unconfirmed" and not result["normal_exit"]
    assert result["generation_return_confirmed"] and not result["storage_closed"]
    assert not result["physical_return_confirmed"]
    assert not done and result["post_attempts"] == 2
    assert any(item["wait_state"] == "awaiting_cleanup" for item in notices)
    fault[0] = False
    assert trial.controller.retry()
    result = finished(qapp, trial)
    assert result["normal_exit"] and not result["trial_passed"]
    assert result["halt_reason"] == "unconfirmed" and result["post_attempts"] == 2


def test_blocked_db_close_reports_cleanup_without_finished(qapp, rehearsal):
    entered, release = Event(), Event()
    rehearsal.gates.append(release)
    def hook(stage, command, connection):
        if stage == "before_close":
            entered.set()
            assert release.wait(4)
    trial = rehearsal(hook=hook)
    notices, done = [], []
    trial.changed.connect(lambda: notices.append(trial.summary()))
    trial.finished.connect(lambda: done.append(1))
    wait(qapp, entered.is_set)
    assert trial.summary()["wait_state"] == "awaiting_cleanup"
    wait(qapp, lambda: trial.controller.shutdown_unconfirmed)
    assert not done and not trial.summary()["normal_exit"]
    assert trial.summary()["generation_return_confirmed"] and not trial.summary()["storage_closed"]
    assert not trial.summary()["physical_return_confirmed"]
    assert any(item["wait_state"] == "awaiting_cleanup" for item in notices)
    release.set()
    result = finished(qapp, trial)
    assert result["normal_exit"] and not result["trial_passed"]
    assert result["halt_reason"] == "unconfirmed" and result["post_attempts"] == 2


def test_terminal_unknown_is_persistence_wait_even_with_retained_final(qapp, rehearsal):
    fault = [True]
    rehearsal.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and isinstance(command, TerminalWrite) and stage in ("after_commit", "before_fence"):
            raise OSError("synthetic terminal unknown")
    trial = rehearsal(hook=hook)
    wait(qapp, lambda: trial.summary()["halt_reason"] == "persistence")
    assert trial.controller.unsaved_text
    assert trial.summary()["wait_state"] == "awaiting_persistence"
    assert not trial.summary()["normal_exit"] and trial.budget.post_attempt_count == 1
    fault[0] = False
    assert trial.controller.retry()
    result = finished(qapp, trial)
    assert result["normal_exit"] and not result["trial_passed"]
    assert result["post_attempts"] == 1 and rows(trial)[0][0] == "SUCCEEDED"


def test_external_second_interruption_is_not_the_planned_stop(qapp, rehearsal):
    entered, release = Event(), Event()
    rehearsal.gates.append(release)
    class BlockedStream(SyntheticNetworkStream):
        def read(self, *args, **kwargs):
            entered.set()
            assert release.wait(4)
            return super().read(*args, **kwargs)
    class BlockedBackend(SyntheticBackend):
        def connect_tcp(self, *args, **kwargs):
            stream = BlockedStream(self.wire, delay=0)
            self.streams.append(stream)
            return stream
    trial = rehearsal(backend_factory=lambda index, control: SyntheticBackend() if index == 0 else BlockedBackend())
    wait(qapp, entered.is_set)
    assert trial.budget.post_attempt_count == 2 and not trial._stop_requested
    trial.controller.interrupt_resume()
    assert not trial._stop_requested
    release.set()
    result = finished(qapp, trial)
    assert result["normal_exit"] and not result["trial_passed"]
    assert result["halt_reason"] == "stopped"
    assert result["turn_statuses"] == ["SUCCEEDED", "CANCELLED"]
    assert result["post_attempts"] == 2


def test_external_cancel_waiting_for_save_cannot_gain_scheduled_stop_after_late_tick(qapp,rehearsal,monkeypatch):
    offset=[0]
    monkeypatch.setattr(runner,'monotonic',lambda:monotonic()+offset[0])
    entered,release=Event(),Event()
    rehearsal.gates.append(release)
    def hook(stage,command,connection):
        if (isinstance(command,TerminalWrite) and command.initial.character_id=='s1-hikari'
                and command.status=='CANCELLED' and stage=='before_commit'):
            entered.set();assert release.wait(4)
    class NoDelta(SyntheticNetworkStream):
        def __init__(self):super().__init__(b'',delay=0);self.header=False
        def read(self,max_bytes,timeout=None):
            if not self.header:
                self.header=True
                return b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n'
            sleep(.002);return b': heartbeat\n\n'
    class HeartbeatBackend(SyntheticBackend):
        def connect_tcp(self,*args,**kwargs):
            stream=NoDelta();self.streams.append(stream);return stream
    trial=rehearsal(hook=hook,backend_factory=lambda i,c:SyntheticBackend() if i==0 else HeartbeatBackend())
    wait(qapp,lambda:trial.budget.post_attempt_count==2)
    trial.controller.interrupt_resume()
    wait(qapp,entered.is_set)
    offset[0]=3;trial.tick()
    assert not trial._stop_requested
    release.set();result=finished(qapp,trial)
    assert not result['trial_passed'] and result['turn_statuses'][1]=='CANCELLED'


def test_second_cancel_before_http_does_not_claim_two_request_coverage(qapp,rehearsal,monkeypatch):
    offset=[0]
    monkeypatch.setattr(runner,'monotonic',lambda:monotonic()+offset[0])
    entered,release=Event(),Event()
    rehearsal.gates.append(release)
    def backend(index,control):
        if index==1:entered.set();assert release.wait(4)
        return SyntheticBackend()
    trial=rehearsal(backend_factory=backend)
    wait(qapp,entered.is_set)
    assert trial.budget.reserved_count==2 and trial.budget.post_attempt_count==1
    offset[0]=3;trial.tick();assert trial._stop_requested
    release.set();result=finished(qapp,trial)
    assert result['normal_exit'] and not result['trial_passed'] and result['post_attempts']==1
