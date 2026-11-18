"""S10 Native tests: only fake primitives/kernel and stdlib modelled PCM."""
import ctypes
from ctypes import wintypes as w
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Event, Thread, get_ident
from types import SimpleNamespace as NS
import wave

import pytest

from app.normal.irodori_launch import synthetic_launch_spec, TtsTimeouts
from app.normal.native_peer import NativePeer, Win32Backend, ModelledBackend, offline_native_peer_factory
from app.normal.tts_worker import TtsWorkerError, WorkerSynthesizer


def spec(tmp_path, *, timeout=1):
    root = tmp_path / 'output'
    root.mkdir()
    value = synthetic_launch_spec(output_root=root)
    return replace(value, timeouts=TtsTimeouts(start=timeout, preload=timeout,
        prepare=timeout, generate=timeout, shutdown=timeout))


@pytest.fixture(autouse=True)
def no_real_native(monkeypatch):
    def refused(*args, **kwargs):
        pytest.fail('real Native binding or child creation is forbidden')
    monkeypatch.setattr(ctypes, 'WinDLL', refused)
    import subprocess
    monkeypatch.setattr(subprocess, 'Popen', refused)


def model_synth(value, *, reference=False, fault='none'):
    created = []
    def factory(_model):
        peer = NativePeer(value, backend_factory=partial(ModelledBackend, fault=fault))
        created.append(peer)
        return peer
    # Deliberately nonexistent: the Native model does not read private audio.
    references = {'c': {'files': [str(Path(value.output_root) / 'not-read.wav')]}} if reference else None
    synth = WorkerSynthesizer(peer_factory=factory, model_id=value.model_id,
        references=references, output_dir=value.output_root)
    return synth, created


@pytest.mark.parametrize('reference', [False, True])
def test_modelled_v4_preload_claim_generate_pcm_and_shutdown(tmp_path, reference):
    value = spec(tmp_path)
    synth, created = model_synth(value, reference=reference)
    assert not created
    synth.prepare('c')
    assert synth.ready and len(created) == 1
    peer = created[0]
    assert peer._backend.events[:4] == ['create_suspended', 'assign_job', 'register_exact_root', 'resume']
    output = Path(value.output_root) / 'clip.wav'
    synth.generate('合成の接続確認です。', output)
    with wave.open(str(output), 'rb') as pcm:
        assert pcm.getparams()[:3] == (1, 2, 24000)
        assert pcm.getnframes() == 2400 and pcm.readframes(2400) != bytes(4800)
    synth.close()
    assert peer.returned and not peer.usable and not synth.ready
    assert peer._backend.events[-2:] == ['exact_tree_return', 'release_receipts']
    assert not peer.historical_close_failure


def test_closed_native_entrances_never_bind_or_launch(tmp_path):
    value = spec(tmp_path)
    peer = NativePeer(value)
    assert peer.returned and not peer.usable
    with pytest.raises(TtsWorkerError, match='^real_tts_closed$'):
        peer.request(dict(id='p', type='preload'))
    assert peer.returned
    backend = Win32Backend(value)
    with pytest.raises(TtsWorkerError, match='^real_tts_closed$'):
        backend.start()
    assert backend.returned and not backend.usable
    peer2 = NativePeer(value, backend_factory=Win32Backend)
    with pytest.raises(TtsWorkerError, match='^real_tts_closed$'):
        peer2.request(dict(id='p', type='preload'))
    assert peer2.returned


@pytest.mark.parametrize('fault', ['malformed', 'oversized', 'truncated', 'hang_generate'])
def test_modelled_faults_abort_same_peer_before_raise(tmp_path, fault):
    value = spec(tmp_path)
    if fault == 'hang_generate':
        value = replace(value, timeouts=replace(value.timeouts, generate=.025))
    synth, created = model_synth(value, fault=fault)
    synth.prepare('c')
    peer = created[0]
    with pytest.raises(TtsWorkerError):
        synth.generate('合成', Path(value.output_root) / 'clip.wav')
    assert peer.returned and not synth.ready and created == [peer]
    assert len(peer._pending) == len(peer._lines) == 0
    synth.close()


def test_cancellation_before_start_acquires_no_backend(tmp_path):
    value = spec(tmp_path)
    calls = []
    peer = NativePeer(value, backend_factory=lambda s: calls.append(s))
    cancel = Event(); cancel.set()
    with pytest.raises(TtsWorkerError, match='^audio_cancelled$'):
        peer.request(dict(id='p', type='preload'), cancel)
    assert not calls and peer.returned


def test_cancel_during_generation_returns_same_modelled_resources(tmp_path):
    value = spec(tmp_path)
    cancel = Event()
    class Cancelling(ModelledBackend):
        def _reply(self, frame):
            reply = super()._reply(frame)
            if frame['type'] == 'generate':
                cancel.set()
            return reply
    peer = NativePeer(value, backend_factory=Cancelling)
    synth = WorkerSynthesizer(peer_factory=lambda _: peer,
        model_id=value.model_id, output_dir=value.output_root)
    synth.prepare('c')
    with pytest.raises(TtsWorkerError, match='^audio_cancelled$'):
        synth.generate_cancellable('合成', Path(value.output_root) / 'clip.wav', cancel)
    assert peer.returned and 'stop' in peer._backend.events
    synth.close()


@pytest.mark.parametrize('fault', ['shutdown_failed', 'shutdown_crash_after_ack'])
def test_shutdown_failure_history_survives_same_peer_cleanup_retry(tmp_path, fault):
    value = spec(tmp_path)
    synth, created = model_synth(value, fault=fault)
    synth.prepare('c')
    peer = created[0]
    with pytest.raises(TtsWorkerError):
        synth.close()
    assert peer.returned and peer.historical_close_failure and synth.historical_close_failure
    before = list(peer._backend.events)
    synth.close()
    assert peer.historical_close_failure and before == peer._backend.events


@pytest.mark.parametrize('number', [1, 1.0])
def test_numeric_shutdown_reply_does_not_ack_or_release_early(tmp_path, number):
    value = spec(tmp_path)

    class NumericAck(ModelledBackend):
        def _reply(self, frame):
            reply = super()._reply(frame)
            if frame['type'] == 'shutdown':
                reply['ok'] = number
                self._exit_pending = False
            return reply

    observations = []
    peer = NativePeer(value, backend_factory=NumericAck, close_observer=observations.append)
    synth = WorkerSynthesizer(peer_factory=lambda _: peer, model_id=value.model_id,
                              output_dir=value.output_root)
    synth.prepare('c')
    with pytest.raises(TtsWorkerError, match='^audio_worker_close_failed$'):
        synth.close()
    assert [record['phase'] for record in observations] == ['started', 'abort_wait', 'returned']
    assert not observations[1]['returned']
    assert observations[2]['returned'] and observations[2]['historical_close_failure']
    assert observations[2]['failure'] == 'audio_worker_close_failed'
    events = peer._backend.events
    assert events.index('stop') < events.index('exact_tree_return') < events.index('release_receipts')
    assert synth.historical_close_failure
    synth.close()
    assert peer.historical_close_failure


@pytest.mark.parametrize('interruption', [OSError, KeyboardInterrupt, SystemExit])
def test_close_observer_failure_keeps_creator_and_normal_shutdown(tmp_path, interruption):
    value = spec(tmp_path)
    observations, lanes = [], []
    def unavailable(record):
        observations.append(record)
        lanes.append(get_ident())
        raise interruption("private diagnostic exception")
    peer = NativePeer(value, backend_factory=ModelledBackend, close_observer=unavailable)
    synth = WorkerSynthesizer(peer_factory=lambda _: peer, model_id=value.model_id,
                              output_dir=value.output_root)
    synth.prepare('c')
    synth.close()
    before = list(peer._backend.events)
    peer.close()
    assert peer.returned and peer.close_observation_failed
    assert not peer.historical_close_failure and peer._backend.exit_code == 0
    assert [record['phase'] for record in observations] == ['started', 'shutdown_ack', 'return_wait', 'returned']
    assert lanes == [get_ident()] * 4 and before == peer._backend.events
    assert observations[-1]['returned'] and observations[-1]['failure'] is None
    assert all(record['native'] is None for record in observations)


@pytest.mark.parametrize('interruption', [None, KeyboardInterrupt, SystemExit])
def test_shutdown_ack_does_not_hide_timeout_or_abort_return_observations(tmp_path, interruption):
    value = spec(tmp_path, timeout=.02)
    class HeldUntilAbort(ModelledBackend):
        def _reply(self, frame):
            reply = super()._reply(frame)
            if frame['type'] == 'shutdown':
                self._exit_pending = False
            return reply
    observations = []
    def observe(record):
        observations.append(record)
        if record['phase'] == 'abort_wait' and interruption is not None:
            raise interruption("private diagnostic interruption")
    peer = NativePeer(value, backend_factory=HeldUntilAbort, close_observer=observe)
    synth = WorkerSynthesizer(peer_factory=lambda _: peer, model_id=value.model_id,
                              output_dir=value.output_root)
    synth.prepare('c')
    with pytest.raises(TtsWorkerError, match='^audio_worker_timeout$'):
        synth.close()
    assert [r['phase'] for r in observations] == ['started', 'shutdown_ack', 'return_wait', 'abort_wait', 'returned']
    assert not observations[-2]['returned']
    assert observations[-2]['failure'] == 'audio_worker_timeout'
    assert observations[-1]['returned'] and observations[-1]['historical_close_failure']
    assert observations[-1]['failure'] == 'audio_worker_timeout'
    assert peer.close_observation_failed is (interruption is not None)
    synth.close()
    assert len(observations) == 5 and peer.returned


def test_stderr_flood_is_drained_without_body_retention(tmp_path):
    value = spec(tmp_path)
    synth, created = model_synth(value, fault='stderr_flood')
    synth.prepare('c')
    synth.generate('合成', Path(value.output_root) / 'clip.wav')
    backend = created[0]._backend
    assert backend.discarded_stderr_bytes == 1024 * 1024
    assert all('stderr' not in k or isinstance(v, (int, bool)) for k, v in vars(backend).items())
    synth.close()


def test_offline_native_factory_is_explicit_model_only(tmp_path):
    peer = offline_native_peer_factory(spec(tmp_path))
    assert peer._backend is None
    peer.close()
    assert peer.returned


class PrimitiveModel:
    """Injected primitive classes and a synthetic kernel, no WinDLL binding."""
    def __init__(self):
        self.log = []
        self.owner = None
        self.control = dict(direct=False, tree=False, eof=False, io=False, cancelled=False,
            normal_after_cancel=False, resume=1, assign=True, duplicate=True, times=True,
            job_fail=False, create_fail=False, acquired_fail=False, close_fail=None,
            unknown_close=None, evidence_fail=False, descendant_exit=0, connect_pending=False)
        model = self
        class Kernel:
            def AssignProcessToJobObject(self, job, process):
                assert model.owner.job.handle == job and model.owner.process._handle == process
                model.log.append('assign')
                return model.control['assign']
            def GetCurrentProcess(self): return 1
            def DuplicateHandle(self, current, handle, target, result, access, inherit, flags):
                assert model.owner.job.records[7].handle is result._obj
                model.log.append('duplicate')
                if model.control['duplicate']: result._obj.value = 72
                return model.control['duplicate']
            def GetProcessTimes(self, handle, created, *other):
                model.log.append('creation_time'); created._obj.dwLowDateTime = 99
                return model.control['times']
            def ResumeThread(self, handle):
                assert model.owner.job.assigned and model.owner.job.records[7].identity_known
                model.log.append('resume')
                return model.control['resume']
            def IsProcessInJob(self, process, job, member):
                member._obj.value = bool(model.control['assign']); return True
        kernel = Kernel()
        class Record:
            def __init__(self, pid):
                self.pid, self.handle, self.created = pid, w.HANDLE(), w.FILETIME()
                self.identity_known, self.exit_seen, self.exit_code = False, False, None
        class Job:
            def __init__(self):
                assert model.owner.job is self
                self.kernel, self.handle, self.records, self.assigned = kernel, 90, {}, False
                self.verified = False
                model.log.append('job')
                if model.control['job_fail']: raise RuntimeError('synthetic')
            def pump(self, timeout):
                model.log.append('pump')
                if model.control['tree']:
                    for record in self.records.values():
                        record.exit_seen, record.exit_code = True, model.control['descendant_exit']
            def physical_return(self, process):
                returned = (model.control['tree'] and model.control['direct']
                    and all(r.identity_known and r.exit_seen for r in self.records.values()))
                # Before an unstarted/failed root has a debug CREATE, termination
                # still models the creator observing that exact root event.
                if process is None or not process._child_created:
                    returned = True
                elif model.control['tree'] and not self.records:
                    record = Record(process.pid); record.handle.value = 72
                    record.identity_known = record.exit_seen = True; record.exit_code = 0
                    self.records[process.pid] = record
                    returned = bool(model.control['direct'])
                elif model.control['tree']:
                    for r in self.records.values():
                        r.identity_known = r.exit_seen = True
                    returned = bool(model.control['direct'])
                self.verified = returned
                return returned
            def exception_evidence(self):
                model.log.append('evidence')
                if model.control['evidence_fail']: raise RuntimeError('synthetic')
                return ()
            def terminate(self): model.log.append('terminate_job')
            def close(self):
                assert self.verified or not self.records
                if self.handle is not None:
                    model.log.append('close_job'); self.handle = None
        class Process:
            def __init__(self, kernel):
                self.info, self.pid, self._handle, self._child_created = NS(thread=71), 7, 70, False
                self.closed = False
            def start(self, command, cwd, environment, **kwargs):
                assert model.owner.process is self and len(kwargs['stdio_handles']) == 3
                model.captured = command, cwd, environment, kwargs
                model.log.append('create_suspended')
                if model.control['create_fail']: raise RuntimeError('synthetic')
                self._child_created = True
                if model.control['acquired_fail']: raise RuntimeError('synthetic')
            def poll(self): return 0 if model.control['direct'] else None
            def kill(self): model.log.append('terminate_direct')
            def close(self):
                if not self.closed:
                    self.closed = True; model.log.append('close_process')
        class Pipe:
            def __init__(self, kernel, name):
                self.stream = name
                self.parent, self.child = 101, 102
                self.kind, self.pending, self.eof = 'connect', False, False
                self.cancel_requested = False
                self.buffer = None
                self._close_unknown = self._closed = self._normal_delivered = False
            def prepare(self):
                assert model.owner.pipes[self.stream] is self
                model.log.append('prepare_' + self.stream)
                self.pending = model.control['connect_pending']
            def close_child(self): self.child = None
            def issue(self, data=None):
                assert not self.pending
                self.pending, self.buffer = True, data
                self.kind = 'write' if data is not None else 'read'
                self.cancel_requested = False
            def cancel(self):
                if self.pending:
                    self.cancel_requested = True
                    model.log.append('cancel_' + self.stream)
            def poll(self):
                if not self.pending: return None
                if self.kind == 'connect':
                    self.pending = False
                    return 'connect', 0, b'', 0
                if self.cancel_requested and not model.control['cancelled']: return None
                if self.cancel_requested and model.control['normal_after_cancel'] and not self._normal_delivered:
                    self._normal_delivered = True; self.pending = False
                    if self.kind == 'write': return 'write', len(self.buffer), b'', 0
                    return 'read', 8, b'retained', 0
                if self.cancel_requested:
                    self.pending = False
                    return self.kind, 0, b'', 995
                if self.kind == 'write' and model.control['io']:
                    self.pending = False
                    return 'write', len(self.buffer), b'', 0
                if self.kind == 'read' and model.control['eof']:
                    self.pending, self.eof = False, True
                    return 'read', 0, b'', 0
                return None
            def close(self):
                assert not self.pending
                if self._close_unknown or model.control['unknown_close'] == self.stream:
                    self._close_unknown = True
                    raise RuntimeError('unknown receipt')
                if model.control['close_fail'] == self.stream:
                    raise RuntimeError('false receipt')
                if not self._closed:
                    self._closed, self.parent = True, None
                    model.log.append('close_' + self.stream)
        self.primitives = NS(Job=Job, Process=Process, Record=Record, Pipe=Pipe,
                             configure=lambda kernel: self.log.append('configure'))

    def backend(self, value):
        self.owner = Win32Backend(value, primitives=self.primitives)
        return self.owner

    def complete(self, backend):
        self.control.update(direct=True, tree=True, eof=True, io=True, cancelled=True)
        backend.stop()
        for _ in range(12):
            backend.poll()
            if backend.returned: return
        pytest.fail('modelled primitives did not settle')


@pytest.mark.parametrize('available', [False, True])
def test_close_observation_bounds_exact_snapshot_and_marks_unavailable(tmp_path, available):
    import json
    model = PrimitiveModel()
    value = spec(tmp_path)
    backend = model.backend(value)
    backend.start()
    model.complete(backend)
    if available:
        # Synthetic cached receipt exercises publication only, never a Win32 call.
        backend.job.return_snapshot = dict(job_total=20, job_active=0, direct_pid=7,
            direct_wait=0, private_image='private path must be omitted', members=[
                dict(pid=i + 7, creation=i + 99, exit_event=0, wait=0,
                     private_image='private path must be omitted') for i in range(20)])
    observations = []
    peer = NativePeer(value, close_observer=observations.append)
    peer._backend = backend
    before = list(model.log)
    with pytest.raises(TtsWorkerError, match='^audio_worker_close_failed$'):
        peer.close()  # Cached exit without a shutdown ACK stays a failure.
    assert peer.returned and peer.historical_close_failure and before == model.log
    record = observations[-1]['native']
    assert record['direct_returned'] and record['tree_returned']
    assert record['exception_evidence_known'] and record['exception_count'] == 0
    assert record['exact_return_available'] is available
    if available:
        assert len(record['exact_return']['members']) == 16
        assert record['exact_return']['members_omitted'] == 4
        assert record['exact_return']['job_total'] == 20
    else:
        assert record['exact_return'] is None
    assert 'private path' not in json.dumps(observations)


def test_production_resource_algorithm_registers_slots_and_assigns_before_resume(tmp_path):
    model = PrimitiveModel(); value = spec(tmp_path); backend = model.backend(value)
    backend.start()
    order = [name for name in model.log if name in
             {'create_suspended', 'assign', 'duplicate', 'creation_time', 'resume'}]
    assert order == ['create_suspended', 'assign', 'duplicate', 'creation_time', 'resume']
    assert model.captured[:3] == (value.command, value.cwd, dict(value.environment))
    assert backend.job.records[7].created.dwLowDateTime == 99
    model.complete(backend)
    assert backend.returned and backend.writer_complete


def test_close_progress_observation_does_not_query_or_claim_physical_return(tmp_path):
    import json
    model = PrimitiveModel()
    value = spec(tmp_path)
    backend = model.backend(value)
    backend.start()
    backend.job.last_accounting = (20, 20, 0)
    backend.job.records = {
        pid: NS(pid=pid, identity_known=True, created=w.FILETIME(pid + 90, 0),
                exit_seen=False, exit_code=None) for pid in range(7, 27)
    }
    def event_ready(timeout):
        model.log.append('pump')
        return True
    backend.job.pump = event_ready
    backend.poll()
    observations = []
    peer = NativePeer(value, close_observer=observations.append)
    peer._backend = backend
    before = list(model.log)
    peer._observe_close('return_wait')
    assert model.log == before
    observed = observations[0]
    assert isinstance(observed['observed_at'], float)
    assert not peer.returned and not observed['returned']
    native = observed['native']
    assert native['debug_events_pumped'] == 1
    assert native['last_job_accounting'] == dict(total=20, active=20, terminated=0)
    assert not native['exact_return_available'] and native['exact_return'] is None
    assert len(native['observed_members']) == 16 and native['observed_members_omitted'] == 4
    assert all(member['exit_seen'] is False for member in native['observed_members'])
    assert set(native['observed_members'][0]) == {'pid', 'creation', 'identity_known', 'exit_seen', 'exit_code'}
    assert 'private' not in json.dumps(observations)
    # Observing live state does not settle anything; the existing owner remains.
    backend.job.records = {7: NS(pid=7, identity_known=True, created=w.FILETIME(99, 0),
                                exit_seen=False, exit_code=None)}
    model.complete(backend)
    assert peer.returned


def test_last_debug_event_time_is_cached_only_after_successful_pump(tmp_path, monkeypatch):
    from app.normal import native_peer
    clock = [10.0]
    monkeypatch.setattr(native_peer, 'monotonic', lambda: clock[0])
    model = PrimitiveModel()
    backend = model.backend(spec(tmp_path))
    backend.start()
    original_pump = backend.job.pump
    ready = [False]
    backend.job.pump = lambda timeout: ready[0]
    observations = []
    peer = NativePeer(backend.spec, close_observer=observations.append)
    peer._backend = backend
    backend.poll()
    peer._observe_close('started')
    assert observations[-1]['native']['debug_events_pumped'] == 0
    assert observations[-1]['native']['last_debug_event_pumped_at'] is None
    clock[0], ready[0] = 20.0, True
    backend.poll()
    clock[0], ready[0] = 30.0, False
    backend.poll()
    before = list(model.log)
    peer._observe_close('return_wait')
    assert model.log == before and not peer.returned
    assert observations[-1]['observed_at'] == 30.0
    assert observations[-1]['native']['debug_events_pumped'] == 1
    assert observations[-1]['native']['last_debug_event_pumped_at'] == 20.0
    def failed_pump(timeout):
        raise RuntimeError('synthetic continuation failure')
    backend.job.pump = failed_pump
    with pytest.raises(RuntimeError):
        backend.poll()
    peer._observe_close('abort_wait')
    assert observations[-1]['native']['last_debug_event_pumped_at'] == 20.0
    assert observations[-1]['native']['debug_events_pumped'] == 1
    backend.job.pump = original_pump
    model.complete(backend)
    assert peer.returned


@pytest.mark.parametrize('resumed', [0, 2, 0xffffffff])
def test_unexpected_resume_keeps_same_exact_root_for_cleanup(tmp_path, resumed):
    model = PrimitiveModel(); model.control['resume'] = resumed
    backend = model.backend(spec(tmp_path))
    with pytest.raises(TtsWorkerError, match='^audio_native_resume_unknown$'): backend.start()
    job, process, record = backend.job, backend.process, backend.job.records[7]
    assert record.handle.value == 72 and not backend.usable
    model.complete(backend)
    assert backend.returned and backend.job is job and backend.process is process


@pytest.mark.parametrize('failure', ['job_fail', 'create_fail', 'acquired_fail', 'assign', 'duplicate', 'times'])
def test_partial_start_failure_retains_slots_until_same_cleanup(tmp_path, failure):
    model = PrimitiveModel(); model.control[failure] = failure not in {'assign', 'duplicate', 'times'}
    backend = model.backend(spec(tmp_path))
    with pytest.raises(Exception): backend.start()
    job, process, pipes = backend.job, backend.process, dict(backend.pipes)
    model.complete(backend)
    assert backend.returned and backend.job is job and backend.process is process
    assert backend.pipes == pipes
    if failure == 'assign': assert 'terminate_direct' in model.log


def test_cancel_waits_for_completion_and_keeps_normal_after_cancel_bytes(tmp_path):
    model = PrimitiveModel(); backend = model.backend(spec(tmp_path)); backend.start()
    backend.write(b'payload'); backend.poll()
    assert backend.pipes['stdin'].pending and not backend.writer_complete
    backend.stop()
    model.control.update(direct=True, tree=True)
    backend.poll()
    assert not backend.returned and all(p.pending for p in backend.pipes.values())
    model.control.update(cancelled=True, normal_after_cancel=True, eof=True)
    events = backend.poll()
    assert events == (b'retained',)  # stderr content never crosses the boundary
    assert backend.writer_complete
    for _ in range(4): backend.poll()
    assert backend.returned and backend.stdout_eof and backend.stderr_eof


def test_direct_exit_and_pipe_eof_do_not_replace_exact_child_tree_return(tmp_path):
    model = PrimitiveModel(); backend = model.backend(spec(tmp_path)); backend.start()
    model.control.update(direct=True, eof=True)
    for _ in range(4): backend.poll()
    assert not backend.returned and backend.job.handle == 90
    model.control['tree'] = True
    backend.poll()
    assert backend.returned


def test_close_false_retries_same_resource_without_reclosing_successes(tmp_path):
    model = PrimitiveModel(); backend = model.backend(spec(tmp_path)); backend.start()
    model.control.update(direct=True, tree=True, eof=True, close_fail='stdout')
    backend.poll()
    with pytest.raises(TtsWorkerError): backend.poll()
    stdout, job, process = backend.pipes['stdout'], backend.job, backend.process
    assert not backend.returned and stdout.parent == 101
    assert model.log.count('close_job') == model.log.count('close_process') == 1
    model.control['close_fail'] = None
    backend.poll(); backend.poll()
    assert backend.returned and backend.pipes['stdout'] is stdout
    assert backend.job is job and backend.process is process
    assert model.log.count('close_job') == model.log.count('close_process') == 1


def test_unknown_release_never_becomes_returned_or_replaced(tmp_path):
    model = PrimitiveModel(); backend = model.backend(spec(tmp_path)); backend.start()
    model.control.update(direct=True, tree=True, eof=True, unknown_close='stdout')
    backend.poll()
    stdout = backend.pipes['stdout']
    for _ in range(3):
        with pytest.raises(TtsWorkerError): backend.poll()
        assert not backend.returned and backend.pipes['stdout'] is stdout
    assert 'close_stdout' not in model.log


def test_return_evidence_acquisition_retries_after_tree_has_returned(tmp_path):
    model = PrimitiveModel(); backend = model.backend(spec(tmp_path)); backend.start()
    model.control.update(direct=True, tree=True, eof=True, evidence_fail=True)
    with pytest.raises(TtsWorkerError): backend.poll()
    assert backend._tree_returned and backend._evidence is None and not backend.returned
    model.control['evidence_fail'] = False
    for _ in range(3): backend.poll()
    assert backend.returned and model.log.count('evidence') == 2


def test_nonzero_descendant_prevents_normal_shutdown_success(tmp_path):
    model = PrimitiveModel(); backend = model.backend(spec(tmp_path)); backend.start()
    model.control.update(direct=True, tree=True, eof=True, descendant_exit=9)
    for _ in range(3): backend.poll()
    assert backend.returned and backend.exit_code == 0 and not backend.normal_exit


def test_native_creator_thread_is_required_for_debug_io_and_cleanup(tmp_path):
    model = PrimitiveModel(); backend = model.backend(spec(tmp_path)); backend.start()
    errors = []
    def foreign():
        for action in (backend.poll, backend.stop, lambda: backend.write(b'x')):
            try: action()
            except TtsWorkerError as error: errors.append(error.code)
    before = list(model.log)
    thread = Thread(target=foreign); thread.start(); thread.join()
    assert errors == ['audio_worker_lane'] * 3 and before == model.log
    model.complete(backend)



def test_closed_production_assembly_with_only_fake_loader_and_primitives(tmp_path, monkeypatch):
    import app.normal.native_peer as native
    value = spec(tmp_path); model = PrimitiveModel(); calls = []
    def gate(launch):
        assert launch is value
        calls.append('test_gate')
        return True
    def loader():
        calls.append('test_loader')
        return model.primitives
    monkeypatch.setattr(native, 'require_native_launch', gate)
    monkeypatch.setattr(native, '_load_win32_primitives', loader)
    import app.normal.irodori_launch as launch
    monkeypatch.setattr(launch, 'validate_launch_layout', lambda spec: calls.append('test_layout'))
    backend = native._closed_backend_factory(value)
    model.owner = backend
    assert calls == ['test_gate', 'test_layout', 'test_loader'] and not model.log
    backend.start(); model.complete(backend)
    assert backend.returned


def test_closed_gate_precedes_loader_even_with_environment_configuration(tmp_path, monkeypatch):
    import app.normal.native_peer as native
    calls = []
    monkeypatch.setattr(native, '_load_win32_primitives', lambda: calls.append('forbidden'))
    monkeypatch.setenv('PUELLA_ENABLE_NATIVE', '1')
    monkeypatch.setenv('PUELLA_REAL_TTS', 'true')
    with pytest.raises(TtsWorkerError, match='^real_tts_closed$'):
        native._closed_backend_factory(spec(tmp_path))
    assert not calls


def test_partial_job_release_with_closed_job_handle_still_retains_record_custody(tmp_path):
    model = PrimitiveModel(); backend = model.backend(spec(tmp_path)); backend.start()
    job = backend.job
    original = job.close
    calls = []
    failed = [True]
    def close_record_then_job():
        calls.append(job)
        original()  # Job HANDLE closes even while a record close fails.
        if failed[0]:
            raise RuntimeError('synthetic record close false')
    job.close = close_record_then_job
    model.control.update(direct=True, tree=True, eof=True)
    backend.poll()
    with pytest.raises(TtsWorkerError): backend.poll()
    assert job.handle is None and not backend.returned
    with pytest.raises(TtsWorkerError): backend.poll()
    assert not backend.returned and calls == [job, job]
    failed[0] = False
    backend.poll()
    assert backend.returned and calls == [job, job, job]


def test_reply_is_not_returned_while_corresponding_writer_is_still_outstanding(tmp_path):
    value = spec(tmp_path, timeout=1)
    writer_pending, release, completed = Event(), Event(), Event()
    peers, failures = [], []
    class DelayedWriter(ModelledBackend):
        @property
        def writer_complete(self):
            return super().writer_complete and (not writer_pending.is_set() or release.is_set())
        def _reply(self, frame):
            reply = super()._reply(frame)
            if frame['type'] == 'generate': writer_pending.set()
            return reply
    def run():
        peer = NativePeer(value, backend_factory=DelayedWriter); peers.append(peer)
        synth = WorkerSynthesizer(peer_factory=lambda _: peer, model_id=value.model_id,
                                  output_dir=value.output_root)
        try:
            synth.prepare('c')
            synth.generate('synthetic', Path(value.output_root) / 'clip.wav')
            completed.set()
        except BaseException as error:
            failures.append(error)
        finally:
            synth.close()
    thread = Thread(target=run); thread.start()
    try:
        assert writer_pending.wait(2)
        assert thread.is_alive() and not completed.is_set() and not peers[0].returned
    finally:
        release.set(); thread.join(2)
    assert not thread.is_alive() and completed.is_set() and not failures and peers[0].returned


def test_cancel_does_not_return_while_native_cleanup_is_still_unknown(tmp_path):
    value = spec(tmp_path, timeout=1)
    cancel, stopped, release, done = Event(), Event(), Event(), Event()
    peers, results = [], []
    class HeldReturn(ModelledBackend):
        def _reply(self, frame):
            reply = super()._reply(frame)
            if frame['type'] == 'generate': cancel.set()
            return reply
        def stop(self):
            super().stop(); stopped.set()
        @property
        def returned(self):
            return super().returned and release.is_set()
    def run():
        peer = NativePeer(value, backend_factory=HeldReturn); peers.append(peer)
        synth = WorkerSynthesizer(peer_factory=lambda _: peer, model_id=value.model_id,
                                  output_dir=value.output_root)
        try:
            synth.prepare('c')
            synth.generate_cancellable('synthetic', Path(value.output_root) / 'clip.wav', cancel)
        except TtsWorkerError as error:
            results.append(error.code)
        finally:
            synth.close(); done.set()
    thread = Thread(target=run); thread.start()
    try:
        assert stopped.wait(2)
        assert thread.is_alive() and not done.is_set() and not peers[0].returned
    finally:
        release.set(); thread.join(2)
    assert not thread.is_alive() and done.is_set() and results == ['audio_cancelled']
    assert peers[0].returned



@pytest.mark.parametrize('operation', ['start', 'preload', 'claim_character'])
def test_operation_deadline_uses_clock_without_promoting_late_completion(tmp_path, monkeypatch, operation):
    import app.normal.native_peer as native
    value = spec(tmp_path)
    clock = [10.0]
    monkeypatch.setattr(native, 'monotonic', lambda: clock[0])
    class Late(ModelledBackend):
        def start(self):
            super().start()
            if operation == 'start': clock[0] += 2
        def _reply(self, frame):
            reply = super()._reply(frame)
            if frame['type'] == operation: clock[0] += 2
            return reply
    peer = NativePeer(value, backend_factory=Late)
    synth = WorkerSynthesizer(peer_factory=lambda _: peer, model_id=value.model_id,
                              output_dir=value.output_root)
    with pytest.raises(TtsWorkerError, match='^audio_worker_timeout$'):
        synth.prepare('c')
    assert peer.returned and not synth.ready
    if operation == 'start': assert peer._backend._bootstrap is False
    synth.close()


@pytest.mark.parametrize('return_after_ack', [.999, 1.0, 1.001])
def test_shutdown_return_poll_cannot_promote_late_physical_return(tmp_path, monkeypatch, return_after_ack):
    import app.normal.native_peer as native
    value = spec(tmp_path, timeout=1)
    clock, observations, shutdowns = [10.0], [], []
    monkeypatch.setattr(native, 'monotonic', lambda: clock[0])
    # A post-return sleep must not turn an already timely receipt into timeout.
    def sleep(_):
        if peer.returned:
            clock[0] += 2
    monkeypatch.setattr(native, 'sleep', sleep)
    class DelayedReturn(ModelledBackend):
        ack_sent = False
        def _reply(self, frame):
            reply = super()._reply(frame)
            if frame['type'] == 'shutdown':
                shutdowns.append(frame['id'])
                self.ack_sent = True
                self._exit_pending = False
            return reply
        def poll(self):
            if self.ack_sent and not self.returned:
                self._exit_pending = True
                clock[0] += return_after_ack
            return super().poll()
    peer = NativePeer(value, backend_factory=DelayedReturn, close_observer=observations.append)
    synth = WorkerSynthesizer(peer_factory=lambda _: peer, model_id=value.model_id,
                              output_dir=value.output_root)
    synth.prepare('c')
    backend = peer._backend
    if return_after_ack >= 1:
        with pytest.raises(TtsWorkerError, match='^audio_worker_timeout$'):
            synth.close()
    else:
        synth.close()
    assert peer.returned and backend.normal_exit
    assert backend.stdout_eof and backend.stderr_eof and backend.writer_complete
    assert peer.historical_close_failure is (return_after_ack >= 1)
    assert synth.historical_close_failure is (return_after_ack >= 1)
    assert [row['phase'] for row in observations] == [
        'started', 'shutdown_ack', 'return_wait', 'returned']
    assert observations[-1]['failure'] == ('audio_worker_timeout' if return_after_ack >= 1 else None)
    assert 'stop' not in backend.events  # Late observation needs no stop of an already returned tree.
    before = list(backend.events)
    synth.close()
    assert peer._backend is backend and len(shutdowns) == 1 and backend.events == before
    assert peer.historical_close_failure is (return_after_ack >= 1)


@pytest.mark.parametrize('bootstrap_duration', [.999, 1.0, 1.001])
def test_bootstrap_completion_cannot_reset_an_expired_start_budget(tmp_path, monkeypatch, bootstrap_duration):
    import app.normal.native_peer as native
    value = spec(tmp_path, timeout=1)
    clock, requests = [10.0], []
    monkeypatch.setattr(native, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(native, 'sleep', lambda _: None)
    class DelayedBootstrap(ModelledBackend):
        def poll(self):
            was_bootstrapped = self._bootstrap
            result = super().poll()
            if self._bootstrap and not was_bootstrapped:
                clock[0] += bootstrap_duration
            return result
        def _reply(self, frame):
            requests.append(frame['type'])
            return super()._reply(frame)
    peer = NativePeer(value, backend_factory=DelayedBootstrap)
    synth = WorkerSynthesizer(peer_factory=lambda _: peer, model_id=value.model_id,
                              output_dir=value.output_root)
    if bootstrap_duration >= 1:
        with pytest.raises(TtsWorkerError, match='^audio_worker_timeout$'):
            synth.prepare('c')
        assert not requests and peer.returned and not synth.ready
        assert peer._backend.events.count('stop') == 1
    else:
        synth.prepare('c')
        assert synth.ready and requests == ['preload', 'claim_character']
    backend = peer._backend
    synth.close()
    assert peer._backend is backend and peer.returned
    assert requests == ([] if bootstrap_duration >= 1 else ['preload', 'claim_character', 'shutdown'])


def test_spontaneous_exit_and_eof_without_shutdown_ack_is_close_failure(tmp_path):
    value = spec(tmp_path)
    synth, peers = model_synth(value)
    synth.prepare('c')
    peer = peers[0]
    peer._backend._exit_pending, peer._backend.exit_code = True, 0
    peer._poll()
    assert peer.returned and peer._backend.stdout_eof and peer._backend.stderr_eof
    with pytest.raises(TtsWorkerError, match='^audio_worker_close_failed$'):
        synth.close()
    assert peer.historical_close_failure
    synth.close()


def test_intentional_abort_can_be_reconfirmed_without_a_new_shutdown(tmp_path):
    value = spec(tmp_path)
    synth, peers = model_synth(value)
    synth.prepare('c')
    peer = peers[0]
    peer.abort_and_wait()
    before = list(peer._backend.events)
    synth.close()
    assert peer.returned and not peer.historical_close_failure and before == peer._backend.events



def test_bootstrap_can_queue_while_named_pipe_connect_is_still_pending(tmp_path):
    model = PrimitiveModel(); model.control['connect_pending'] = True
    backend = model.backend(spec(tmp_path)); backend.start()
    assert backend.pipes['stdin'].pending and backend.pipes['stdin'].kind == 'connect'
    backend.write(b'private bootstrap\n')
    assert not backend.writer_complete
    backend.poll()
    assert backend.pipes['stdin'].pending and backend.pipes['stdin'].kind == 'write'
    with pytest.raises(TtsWorkerError, match='^audio_native_write_refused$'):
        backend.write(b'cannot overwrite pending writer')
    model.control['io'] = True
    backend.poll()
    assert backend.writer_complete
    model.complete(backend)
    assert backend.returned


def test_layout_failure_precedes_native_loader(tmp_path, monkeypatch):
    import app.normal.native_peer as native
    import app.normal.irodori_launch as launch
    calls = []
    monkeypatch.setattr(native, 'require_native_launch', lambda spec: True)
    monkeypatch.setattr(native, '_load_win32_primitives', lambda: calls.append('forbidden'))
    def missing(spec): raise ValueError('irodori_layout_unavailable')
    monkeypatch.setattr(launch, 'validate_launch_layout', missing)
    with pytest.raises(ValueError, match='^irodori_layout_unavailable$'):
        native._closed_backend_factory(spec(tmp_path))
    assert not calls
