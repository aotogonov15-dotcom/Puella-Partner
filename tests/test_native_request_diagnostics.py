"""Observational equivalence and redaction; no real Worker or timer waits."""
import json
from pathlib import Path
from types import SimpleNamespace as NS
import threading

import pytest
from scripts.native_request_diagnostics import (
    Journal, RequestObserver, REPORT, MAX_FILE, MAX_EVENTS, create_context, finish_host,
)

RUN = '1'*32
CANARY = 'PRIVATE_BODY_REFERENCE_SECRET_CANARY'


class Signal:
    def __init__(self): self.slots = []
    def connect(self, callback): self.slots.append(callback)
    def emit(self, *args):
        for callback in self.slots: callback(*args)


class Timer:
    def __init__(self, callback):
        self.callback = callback
        self.calls = []
        self.ms = 0
    def interval(self): return self.ms
    def isActive(self): return bool(self.calls)
    def start(self, *args):
        self.calls.append(args)
        if args:self.ms = args[0]
        return 17


class Process:
    def __init__(self):
        self.resources = NS(_snapshot=NS(sequence=2, acknowledged=1, delivery_pending=True,
            tree_returned=False, direct_returned=False, stdout_eof=False, stderr_eof=False,
            evidence_captured=False, owner_cleaned=False, thread_returned=False, complete=False,
            status='cleanup', process_count=1, process_created=True, primary_failure=None))
        self.polls = 0
    def _poll_once(self):
        self.polls += 1
        return 29


class Service:
    def __init__(self):
        self._current_worker = NS(process=Process(), generation=1, lifecycle=NS(name='RUNNING'),
            start_timer=None, request_timer=None, shutdown_timer=None, forced_stop_timer=None)
        self._active = type('_QueuedGenerationRequest', (), {})()
        self._closing = self._forced_stopping = self._shutdown_acknowledged = False
        self.generation_failed = Signal()
        self.stderr_received = Signal()
        self.codes = []
    def _make_timer(self, callback): return Timer(callback)
    def _send_active_request(self): return self._current_worker.request_timer.start(6000)
    def _on_generation_timeout(self, worker): self._fail_and_force_stop('generation_timeout', CANARY)
    def _on_start_timeout(self, worker): self._fail_and_force_stop('process_start_timeout', CANARY)
    def _on_process_started(self, worker): return 31
    def _on_process_error(self, worker, error): self._fail_and_force_stop('worker_crashed', CANARY)
    def _on_process_finished(self, worker, code, status): return 37
    def _handle_response(self, response, worker): self._fail_and_force_stop(response['code'], CANARY)
    def _protocol_failure(self, message): self._fail_and_force_stop('protocol_error', message)
    def _fail_and_force_stop(self, code, message):
        self.codes.append(code)
        self.generation_failed.emit(NS(code=code))


def graph(monkeypatch):
    journal = Journal(RUN)
    observer = RequestObserver(journal)
    observer.install(monkeypatch, Service, Process)
    service = Service()
    observer.attach(service, 'synthetic')
    return journal, observer, service


def test_arm_fire_code_phase_and_delegate_order_are_exact(monkeypatch, tmp_path):
    journal, observer, service = graph(monkeypatch)
    worker = service._current_worker
    worker.request_timer = service._make_timer(lambda:service._on_generation_timeout(worker))
    assert service._send_active_request() == 17
    assert worker.request_timer.calls == [(6000,)]
    assert service.codes == []  # observer cannot fire/rearm the timer
    worker.request_timer.callback()
    assert worker.request_timer.calls == [(6000,)] and service.codes == ['generation_timeout']
    events = journal.document()['events']
    chosen = [e for e in events if e['event'] in ('timer-arm-call','timer-arm-return','timer-fire',
              'timeout-handler','failure-entry','failure-signal')]
    assert [e['event'] for e in chosen] == ['timer-arm-call','timer-arm-return','timer-fire',
                                           'timeout-handler','failure-entry','failure-signal']
    assert all(e['phase'] == 'generation' for e in chosen)
    assert chosen[0]['interval_ms'] == chosen[1]['interval_ms'] == 6000
    assert chosen[-1]['code'] == 'generation_timeout' and chosen[-1]['source'] == 'timer'
    assert all(a['observed_parent_ns'] <= b['observed_parent_ns'] for a,b in zip(events,events[1:]))
    observer.close()
    assert 'start' not in vars(worker.request_timer)
    assert journal.save(tmp_path)


def test_synthetic_assertion_failure_late_marker_and_no_payload(monkeypatch, tmp_path):
    journal, observer, service = graph(monkeypatch)
    observer.assertion(False)
    with pytest.raises(AssertionError, match='original REQUEST assertion'):
        assert False, 'original REQUEST assertion'
    # Simulated existing cleanup delivery; the observer performs no wait/read.
    service.stderr_received.emit('REQ')
    service.stderr_received.emit('UEST:{"text":"'+CANARY+'"}\n')
    service._handle_response({'code':CANARY}, service._current_worker)
    assert service.codes == [CANARY]  # unknown source code preserved for consumer
    process = service._current_worker.process
    assert process._poll_once() == 29 and process.polls == 1
    observer.close()
    assert journal.save(tmp_path)
    data = (tmp_path/REPORT).read_text(encoding='utf-8')
    assert CANARY not in data and '"text"' not in data
    events = json.loads(data)['events']
    assert any(e['event']=='assertion' and e['marker_seen'] is False for e in events)
    assert any(e['event']=='marker' and e['after_assertion'] is True and e['late_missing_marker'] is True for e in events)
    assert any(e['event']=='failure-signal' and e['code']=='UNKNOWN' and e['code_known'] is False for e in events)
    assert any(e['event']=='owner' and e['complete'] is False and e['acknowledged']==1 for e in events)
    assert json.loads(data)['host'] == 'UNKNOWN'


def test_marker_before_assertion_is_not_late(monkeypatch):
    journal, observer, service = graph(monkeypatch)
    service.stderr_received.emit('REQUEST:'+CANARY)
    observer.assertion(True)
    service.stderr_received.emit('REQUEST:'+CANARY)  # unrelated later marker is not a missing-marker recovery
    observer.close()
    marker = next(e for e in journal.document()['events'] if e['event']=='marker')
    assert marker['after_assertion'] is False
    assert all(e['late_missing_marker'] is False for e in journal.document()['events'] if e['event']=='marker')


def test_diagnostic_failure_does_not_replace_original_exception_or_code(monkeypatch, tmp_path):
    journal, observer, service = graph(monkeypatch)
    original = RuntimeError('original callback error')
    def raises(): raise original
    timer = service._make_timer(raises)
    monkeypatch.setattr(journal, 'emit', lambda *_a, **_k: (_ for _ in ()).throw(OSError(CANARY)))
    with pytest.raises(RuntimeError) as caught: timer.callback()
    assert caught.value is original
    assert timer.start(6000) == 17 and timer.calls == [(6000,)]
    service._on_generation_timeout(service._current_worker)
    assert service.codes == ['generation_timeout']
    monkeypatch.setattr(Path, 'write_bytes', lambda *_a, **_k: (_ for _ in ()).throw(OSError(CANARY)))
    assert journal.save(tmp_path) is False
    with pytest.raises(AssertionError, match='original assertion'):
        assert False, 'original assertion'
    observer.close()


def test_concurrent_journal_is_bounded_and_unknown_values_are_redacted(tmp_path):
    journal = Journal(RUN)
    def emit():
        for _ in range(150): journal.emit('failure-signal', 1, code=CANARY, payload=CANARY)
    threads = [threading.Thread(target=emit) for _ in range(4)]
    for thread in threads:thread.start()
    for thread in threads:thread.join(5)
    assert all(not thread.is_alive() for thread in threads)
    doc = journal.document()
    assert len(doc['events']) <= MAX_EVENTS and (doc['dropped'] > 0 or doc['contended'])
    assert len({e['order'] for e in doc['events']}) == len(doc['events'])
    assert journal.save(tmp_path) and (tmp_path/REPORT).stat().st_size <= MAX_FILE
    assert CANARY not in (tmp_path/REPORT).read_text(encoding='utf-8')


def test_host_correlation_cannot_promote_inner_return(tmp_path):
    assert create_context(tmp_path, RUN)
    journal = Journal(RUN)
    journal.emit('owner', 1, complete=False, thread_returned=False)
    assert journal.save(tmp_path)
    host = dict(exit_code=1,physical_return=True,job_active=0,host_error=False,observation_errors=0)
    assert finish_host(tmp_path, '2'*32, host) == 'UNKNOWN'
    assert json.loads((tmp_path/REPORT).read_text())['host'] == 'UNKNOWN'
    assert finish_host(tmp_path, RUN, host) == 'recorded'
    data = json.loads((tmp_path/REPORT).read_text())
    assert data['host']['exit_code']==1 and data['host']['job_active']==0
    assert data['events'][0]['complete'] is False


def test_clock_and_malformed_artifact_failures_are_unknown(tmp_path):
    journal = Journal(RUN, clock=lambda:(_ for _ in ()).throw(OSError(CANARY)))
    assert journal.emit('case', 1) is False
    assert journal.document()['diagnostic_errors'] == 1
    (tmp_path/REPORT).write_text(CANARY)
    assert finish_host(tmp_path, RUN, {}) == 'UNKNOWN'


@pytest.mark.parametrize('fault', ['vars', 'weakref', 'attribute'])
def test_timer_decoration_failure_preserves_original_timer_and_exception(monkeypatch, fault):
    import scripts.native_request_diagnostics as diagnostic
    if fault == 'attribute':
        class Unadorned(Timer):
            def __setattr__(self, name, value):
                if name == 'start': raise OSError(CANARY)
                return super().__setattr__(name, value)
        monkeypatch.setattr(Service, '_make_timer', lambda self, callback:Unadorned(callback))
    journal, observer, service = graph(monkeypatch)
    original = RuntimeError('original undecorated callback')
    def callback():raise original
    with monkeypatch.context() as injection:
        def refused(*_a, **_k):raise OSError(CANARY)
        if fault == 'vars':injection.setattr(diagnostic, 'vars', refused, raising=False)
        elif fault == 'weakref':injection.setattr(diagnostic.weakref, 'ref', refused)
        timer = service._make_timer(callback)
    assert timer.start(6000) == 17 and timer.calls == [(6000,)]
    with pytest.raises(RuntimeError) as caught:timer.callback()
    assert caught.value is original
    assert CANARY not in json.dumps(journal.document())
    observer.close()


def test_same_timer_rearm_arguments_and_callback_count_unchanged(monkeypatch):
    journal, observer, service = graph(monkeypatch)
    calls = []
    timer = service._make_timer(lambda:calls.append('original'))
    service._current_worker.request_timer = timer
    assert timer.start(6000) == timer.start() == timer.start(700) == 17
    assert timer.calls == [(6000,), (), (700,)]
    assert calls == []
    timer.callback()
    assert calls == ['original']
    observer.close()


def test_poll_exception_wins_over_diagnostic_exception(monkeypatch):
    original = RuntimeError('original poll failure')
    def failed(_process):raise original
    monkeypatch.setattr(Process, '_poll_once', failed)
    journal, observer, service = graph(monkeypatch)
    monkeypatch.setattr(observer, 'owner', lambda *_:(_ for _ in ()).throw(OSError(CANARY)))
    with pytest.raises(RuntimeError) as caught:service._current_worker.process._poll_once()
    assert caught.value is original
    observer.close()


def test_record_contention_drops_without_wait_and_close_stops_observation(monkeypatch):
    journal, observer, service = graph(monkeypatch)
    with journal.lock:
        assert journal.emit('case', 1) is False
    assert journal.document()['contended'] is True
    observer.close()
    before = journal.document()['events']
    service.stderr_received.emit('REQUEST:'+CANARY)
    service._on_generation_timeout(service._current_worker)
    assert journal.document()['events'] == before
    assert service.codes == ['generation_timeout']
