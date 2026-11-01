"""Bounded, body-free observations for the fixed Native REQUEST test only.

No process control or return observation lives here. Native/Qt operations are
delegated once to their existing owners; this module only copies metadata.
"""
import contextvars
import json
import os
from pathlib import Path
import threading
import time
import weakref

CONTEXT = 'request-diagnostic-context.json'
REPORT = 'request-diagnostics.json'
MAX_FILE = 262144
MAX_RETAINED = 196608
MAX_EVENTS = 256
CODES = frozenset(('worker_crashed', 'generation_timeout', 'process_start_timeout',
    'preload_timeout', 'prepare_timeout', 'claim_timeout', 'protocol_error',
    'unexpected_eof', 'runtime_unavailable', 'failed_to_start'))
TOKENS = CODES | frozenset(('UNKNOWN', 'NONE', 'generation', 'preload', 'claim', 'prepare',
    'STARTING', 'RUNNING', 'STOPPING', 'STOPPED', 'RETIRING', 'RETIRED', 'NEW', 'reserved',
    'running', 'cleanup', 'cleaned', 'start', 'cancelled', 'worker_exit',
    'process-error', 'process-exit', 'worker-response', 'protocol', 'timer',
    'service', 'start_timer', 'request_timer', 'shutdown_timer', 'forced_stop_timer',
    'crash', 'timeout', 'invalid_utf8', 'malformed', 'synthetic'))
EVENTS = frozenset(('case', 'request-call', 'process-started', 'send', 'response',
    'response-return', 'timer-arm-call', 'timer-arm-return', 'timer-fire', 'timeout-handler',
    'failure-entry', 'failure-signal', 'process-error', 'process-exit', 'protocol',
    'marker', 'assertion', 'body-exit', 'owner', 'case-end'))
FIELDS = frozenset(('phase', 'lifecycle', 'generation', 'closing', 'forced_stopping',
    'timer', 'timer_id', 'interval_ms', 'active', 'source', 'code', 'code_known',
    'exit_code', 'marker_seen', 'after_assertion', 'late_missing_marker', 'assertion_observed', 'scenario',
    'exception_active', 'shutdown_ack_observed', 'sequence', 'acknowledged',
    'delivery_pending', 'tree_returned', 'direct_returned', 'stdout_eof', 'stderr_eof',
    'evidence_captured', 'owner_cleaned', 'thread_returned', 'complete', 'status',
    'process_count', 'process_created', 'primary', 'owner_observed', 'complete_observed'))


def quiet(callback, *args, **kwargs):
    try:
        return callback(*args, **kwargs)
    except Exception:
        return None  # Never replace the original callback/exception/assertion.


def valid_id(value):
    return type(value) is str and len(value) == 32 and all(c in '0123456789abcdef' for c in value)


def create_context(root, run_id):
    def write():
        if not valid_id(run_id):
            return False
        (Path(root)/CONTEXT).write_text(json.dumps({'run_id': run_id}), encoding='utf-8')
        return True
    return quiet(write) is True


class Journal:
    def __init__(self, run_id, clock=time.monotonic_ns):
        self.run_id = run_id if valid_id(run_id) else 'UNKNOWN'
        self.clock = clock
        self.pid = os.getpid()
        self.lock = threading.Lock()
        self.events = []
        self.retained = self.dropped = self.errors = self.cases = 0
        self.contended = False

    def emit(self, event, case, **facts):
        if not self.lock.acquire(blocking=False):
            self.contended = True  # conservative loss flag, no callback wait
            return False
        try:
            if len(self.events) >= MAX_EVENTS:
                self.dropped += 1
                return False
            safe = {}
            for key, value in facts.items():
                if key not in FIELDS:
                    continue
                if type(value) is str:
                    value = value if value in TOKENS else 'UNKNOWN'
                elif type(value) not in (bool, int) or not -(2**63) <= value < 2**63:
                    value = 'UNKNOWN'
                safe[key] = value
            stamp = self.clock()
            row = dict(order=len(self.events)+1,
                       observed_parent_ns=stamp if type(stamp) is int and stamp >= 0 else 'UNKNOWN',
                       thread=threading.get_ident(), case=case if type(case) is int else 0,
                       event=event if event in EVENTS else 'UNKNOWN', **safe)
            size = len(json.dumps(row, separators=(',', ':')).encode('utf-8'))
            if size > 1024 or self.retained+size > MAX_RETAINED:
                self.dropped += 1
                return False
            self.events.append(row)
            self.retained += size
            return True
        except Exception:
            self.errors += 1
            return False
        finally:
            self.lock.release()

    def next_case(self):
        with self.lock:
            self.cases += 1
            return self.cases

    def document(self):
        with self.lock:
            return dict(run_id=self.run_id, pid=self.pid,
                clock_domain='pytest-parent-monotonic; no cross-process clock alignment',
                code_observation='TtsService.generation_failed; source is handler context, not root cause',
                marker_observation='parent stderr callback, not child time or real Worker ACK',
                events=list(self.events), dropped=self.dropped, contended=self.contended,
                diagnostic_errors=self.errors,
                host='UNKNOWN')

    def save(self, root):
        def write():
            data = json.dumps(self.document(), separators=(',', ':')).encode('utf-8')
            if len(data) > MAX_FILE:
                return False
            (Path(root)/REPORT).write_bytes(data)
            return True
        return quiet(write) is True


def finish_host(root, run_id, result):
    """After existing Host return, copy its result without promoting inner ACK."""
    def finish():
        path = Path(root)/REPORT
        with path.open('rb') as stream:
            raw = stream.read(MAX_FILE+1)
        if len(raw) > MAX_FILE:
            return 'UNKNOWN'
        data = json.loads(raw)
        if data.get('run_id') != run_id or not valid_id(run_id):
            return 'UNKNOWN'
        types = dict(exit_code=int, physical_return=bool, job_active=int,
                     host_error=bool, observation_errors=int)
        data['host'] = {key: result[key] if type(result.get(key)) is kind else 'UNKNOWN'
                        for key, kind in types.items()}
        encoded = json.dumps(data, separators=(',', ':')).encode('utf-8')
        if len(encoded) > MAX_FILE:
            return 'UNKNOWN'
        path.write_bytes(encoded)
        return 'recorded'
    return quiet(finish) or 'UNKNOWN'


_journals = {}


def run_journal(root):
    root = Path(root)
    if root not in _journals:
        def read_id():
            with (root/CONTEXT).open('rb') as stream:
                raw = stream.read(129)
            return json.loads(raw)['run_id'] if len(raw) <= 128 else 'UNKNOWN'
        _journals[root] = Journal(quiet(read_id))
    return _journals[root]


class RequestObserver:
    """Installed by one test fixture, retained through its existing teardown."""
    def __init__(self, journal):
        self.journal = journal
        self.case = journal.next_case()
        self.services = weakref.WeakSet()
        self.processes = weakref.WeakSet()
        self.source = contextvars.ContextVar('request-diagnostic-source', default='UNKNOWN')
        self.asserted = False
        self.missing_at_assertion = False
        self.marker_seen = False
        self.closed = self.owner_seen = self.complete_seen = False
        self.prefix = 0
        self.timers = []
        self.owner_states = weakref.WeakKeyDictionary()

    def note(self, event, **facts):
        if not self.closed:
            return quiet(self.journal.emit, event, self.case, **facts)

    def state(self, service):
        worker = service._current_worker
        if worker is not None:
            self.processes.add(worker.process)
        active = service._active
        phases = {'_QueuedGenerationRequest': 'generation', '_QueuedPreloadRequest': 'preload',
                  '_QueuedPrepareVoiceRequest': 'prepare', '_QueuedCharacterClaimRequest': 'claim'}
        return dict(phase='NONE' if active is None else phases.get(type(active).__name__, 'UNKNOWN'),
            lifecycle='NONE' if worker is None else worker.lifecycle.name,
            generation=0 if worker is None else worker.generation,
            closing=service._closing, forced_stopping=service._forced_stopping,
            shutdown_ack_observed=service._shutdown_acknowledged)

    def service_event(self, event, service, **facts):
        quiet(lambda: self.note(event, **self.state(service), **facts))

    def attach(self, service, scenario):
        self.services.add(service)
        self.service_event('case', service, scenario=scenario)
        ref = weakref.ref(service)
        def failed(failure):
            def record():
                known = type(failure.code) is str and failure.code in CODES
                self.service_event('failure-signal', ref(), code=failure.code if known else 'UNKNOWN',
                                   code_known=known, source=self.source.get())
            quiet(record)
        service.generation_failed.connect(failed)
        service.stderr_received.connect(self.stderr)

    def stderr(self, text):
        def scan():
            # Retain only a matched-prefix integer, never a body/payload tail.
            marker = 'REQUEST:'
            for char in text:
                self.prefix = self.prefix+1 if char == marker[self.prefix] else int(char == marker[0])
                if self.prefix == len(marker):
                    self.prefix = 0
                    self.marker_seen = True
                    self.note('marker', after_assertion=self.asserted,
                              late_missing_marker=self.asserted and self.missing_at_assertion)
        quiet(scan)

    def assertion(self, present):
        self.asserted = True
        self.missing_at_assertion = not present
        self.note('assertion', marker_seen=present, assertion_observed=True)

    def owner(self, process):
        def observe():
            if process not in self.processes or process.resources is None:
                return
            snap = process.resources._snapshot  # immutable copied facts; no OS poll/ACK
            facts = {name: getattr(snap, name) for name in (
                'sequence', 'acknowledged', 'delivery_pending', 'tree_returned', 'direct_returned',
                'stdout_eof', 'stderr_eof', 'evidence_captured', 'owner_cleaned', 'thread_returned',
                'complete', 'status', 'process_count', 'process_created')}
            facts['primary'] = snap.primary_failure or 'NONE'
            self.owner_seen = True
            self.complete_seen |= snap.complete
            if self.owner_states.get(process) != facts:
                self.owner_states[process] = facts
                self.note('owner', **facts)
        quiet(observe)

    def install(self, patch, service_type=None, process_type=None):
        if service_type is None:
            from app.services.tts_service import TtsService as service_type
            from app.services.tts_native_transport import NativeTtsProcess as process_type
        observer = self
        methods = {'_on_process_started': ('process-started', None),
            '_send_active_request': ('send', None), '_handle_response': ('response', 'worker-response'),
            '_on_generation_timeout': ('timeout-handler', 'timer'), '_on_start_timeout': ('timeout-handler', 'timer'),
            '_on_process_error': ('process-error', 'process-error'),
            '_on_process_finished': ('process-exit', 'process-exit'),
            '_protocol_failure': ('protocol', 'protocol'), '_fail_and_force_stop': ('failure-entry', None)}
        for name, (event, source) in methods.items():
            original = getattr(service_type, name)
            def wrapped(service, *args, _original=original, _event=event, _source=source, **kwargs):
                if service not in observer.services:
                    return _original(service, *args, **kwargs)
                facts = {'source': (quiet(observer.source.get) or 'UNKNOWN') if _source is None else _source}
                if _event == 'failure-entry':
                    facts['code'] = args[0] if args and type(args[0]) is str and args[0] in CODES else 'UNKNOWN'
                if _event == 'process-exit':
                    facts['exit_code'] = args[1] if len(args) > 1 and type(args[1]) is int else 'UNKNOWN'
                quiet(observer.service_event, _event, service, **facts)
                token = quiet(observer.source.set, facts['source'])
                try:
                    return _original(service, *args, **kwargs)
                finally:
                    if token is not None:
                        quiet(observer.source.reset, token)
                    if _event == 'response':
                        quiet(observer.service_event, 'response-return', service)
            patch.setattr(service_type, name, wrapped)
        original_make = service_type._make_timer
        def make(service, callback):
            if service not in observer.services:
                return original_make(service, callback)
            observe_fire = [None]
            def fired():
                quiet(lambda: observe_fire[0]())
                return callback()
            timer = original_make(service, fired)
            def decorate():
                ref = weakref.ref(timer)
                number = len(observer.timers)+1
                def timer_event(event, interval=None):
                    native = ref()
                    worker = service._current_worker
                    label = next((n for n in ('start_timer', 'request_timer', 'shutdown_timer', 'forced_stop_timer')
                        if worker is not None and getattr(worker, n) is native), 'UNKNOWN')
                    observer.service_event(event, service, timer=label, timer_id=number,
                        interval_ms=native.interval() if interval is None else interval, active=native.isActive())
                observe_fire[0] = lambda: timer_event('timer-fire')
                if 'start' not in vars(timer):
                    start = type(timer).start
                    def arm(*args):
                        quiet(timer_event, 'timer-arm-call', args[0] if args and type(args[0]) is int else None)
                        result = start(ref(), *args)
                        quiet(timer_event, 'timer-arm-return')
                        return result
                    timer.start = arm
                    observer.timers.append(ref)
            quiet(decorate)
            return timer
        patch.setattr(service_type, '_make_timer', make)
        original_poll = process_type._poll_once
        def poll(process, *args, **kwargs):
            try:
                return original_poll(process, *args, **kwargs)
            finally:
                quiet(observer.owner, process)
        patch.setattr(process_type, '_poll_once', poll)

    def close(self):
        # Restore only Python method shadows; no QObject/Native disposal here.
        for ref in self.timers:
            def restore():
                timer = ref()
                if timer is not None:
                    del timer.start
            quiet(restore)
        self.note('case-end', marker_seen=self.marker_seen, assertion_observed=self.asserted,
                  owner_observed=self.owner_seen, complete_observed=self.complete_seen)
        self.closed = True
