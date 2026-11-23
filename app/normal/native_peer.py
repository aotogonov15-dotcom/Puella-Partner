"""Normal Irodori transport and a strictly offline Native model.

The production entrance stays CLOSED. Win32 imports and resource acquisition are
lazy; tests inject primitives into the same resource algorithm. No legacy Owner,
authority, Qt, observer or return thread is used here.
"""
from collections import deque
import ctypes
from ctypes import wintypes as w
import hashlib
from itertools import islice
import json
import math
from pathlib import Path
import struct
from threading import get_ident
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4
import wave

from app.normal.tts_worker import MAX_WIRE_BYTES, TtsWorkerError, _unique_object, close_failure_code


_STREAMS = ("stdin", "stdout", "stderr")


def require_native_launch(spec):
    """No setting, JSON, environment or existing authority can open this gate."""
    raise TtsWorkerError("real_tts_closed")


def _closed_backend_factory(spec):
    if require_native_launch(spec) is not True:
        raise TtsWorkerError("real_tts_closed")
    from .irodori_launch import validate_launch_layout
    validate_launch_layout(spec)
    return Win32Backend(spec, primitives=_load_win32_primitives())


def _load_win32_primitives():
    """Concrete assembly dependency, reached only after the CLOSED launch gate."""
    from app.smoke.stage_b_process import DiagnosticJob, _DiagnosticProcess, _ProcessRecord
    from app.smoke.tts_native_pipe import Pipe, configure
    return SimpleNamespace(Job=DiagnosticJob, Process=_DiagnosticProcess,
                           Record=_ProcessRecord, Pipe=Pipe, configure=configure)


def _attempt_all(actions):
    failed = False
    for action in actions:
        try:
            action()
        except Exception:
            failed = True
    if failed:
        raise TtsWorkerError("audio_native_cleanup_pending")


class Win32Backend:
    """One creator owns all debug events, I/O and exact resource slots.

    Without explicitly injected test primitives start is permanently CLOSED.
    The concrete production dependencies above are never selected automatically.
    Primitive close methods retain their own release receipts across retries.
    """
    def __init__(self, spec, *, primitives=None, admission_check=None):
        if admission_check is not None and not callable(admission_check):
            raise ValueError("audio_admission_refused")
        self.spec, self._primitives = spec, primitives
        self._admission_check = admission_check
        self.job = self.process = None
        self.pipes = {}
        self._owner = None
        self._attempted = self._started = self._stopping = self._cleaned = False
        self._tree_returned = self._direct_returned = False
        self._debug_events_pumped = 0
        self._last_debug_event_pumped_at = None
        self._evidence = None
        self._input = b""
        self._cancelled = set()
        self.stdout_eof = self.stderr_eof = False
        self.exit_code = None

    def _lane(self):
        if self._owner != get_ident():
            raise TtsWorkerError("audio_worker_lane")

    @property
    def returned(self):
        return self._cleaned

    @property
    def usable(self):
        return self._started and not self._stopping and not self._cleaned and self.exit_code is None

    @property
    def normal_exit(self):
        return (self._tree_returned and self._evidence == () and self.exit_code == 0
                and all(r.exit_code == 0 for r in self.job.records.values()))

    @property
    def writer_complete(self):
        pipe = self.pipes.get("stdin")
        return not self._input and (pipe is None or not pipe.pending)

    def start(self):
        if self._primitives is None:
            self._owner, self._cleaned = get_ident(), True
            raise TtsWorkerError("real_tts_closed")
        if self._attempted:
            raise TtsWorkerError("audio_worker_start_consumed")
        self._owner, self._attempted = get_ident(), True
        p = self._primitives
        if self._admission_check is not None:
            self._admission_check()
        # Store partial construction BEFORE any constructor can acquire a handle.
        self.job = p.Job.__new__(p.Job)
        self.job.__init__()
        k = self.job.kernel
        p.configure(k)
        for name in _STREAMS:
            self.pipes[name] = p.Pipe.__new__(p.Pipe)
            self.pipes[name].__init__(k, name)
            self.pipes[name].prepare()
        self.process = p.Process.__new__(p.Process)
        self.process.__init__(k)
        options = {}
        if self._admission_check is not None:
            options["before_create"] = self._admission_check
        self.process.start(self.spec.command, self.spec.cwd, dict(self.spec.environment),
                           stdio_handles=tuple(self.pipes[n].child for n in _STREAMS), **options)
        for pipe in self.pipes.values():
            pipe.close_child()
        if not k.AssignProcessToJobObject(self.job.handle, self.process._handle):
            raise TtsWorkerError("audio_native_job_assignment")
        self.job.assigned = True
        # CREATE debug events need not be available while the root is suspended.
        record = p.Record(self.process.pid)
        self.job.records[self.process.pid] = record
        current = k.GetCurrentProcess()
        if not k.DuplicateHandle(current, self.process._handle, current,
                                 ctypes.byref(record.handle), 0, False, 2):
            raise TtsWorkerError("audio_native_root_pending")
        times = [w.FILETIME() for _ in range(3)]
        if not k.GetProcessTimes(record.handle, ctypes.byref(record.created),
                                 *(ctypes.byref(t) for t in times)):
            raise TtsWorkerError("audio_native_root_pending")
        record.identity_known = True
        if self._admission_check is not None:
            self._admission_check()
        if k.ResumeThread(self.process.info.thread) != 1:
            raise TtsWorkerError("audio_native_resume_unknown")
        self._started = True

    def write(self, data):
        self._lane()
        pipe = self.pipes.get("stdin")
        writing = pipe is not None and pipe.pending and pipe.kind == "write"
        # A connect request can still be pending after CreateProcess. Queue
        # the first bootstrap bytes; poll completes connect before WriteFile.
        if not self.usable or self._input or writing or type(data) is not bytes:
            raise TtsWorkerError("audio_native_write_refused")
        if not data or len(data) > MAX_WIRE_BYTES:
            raise TtsWorkerError("audio_request_limit")
        self._input = data

    def _completion(self, name, result, events):
        if result is None:
            return
        kind, size, data, error = result
        if kind == "write":
            if not error:
                if size <= 0 or size > len(self._input):
                    raise TtsWorkerError("audio_native_write_progress")
                self._input = self._input[size:]
            elif not self._stopping:
                raise TtsWorkerError("audio_native_stdin_closed")
        elif kind == "read":
            # stderr is drained without retaining or publishing its body.
            if name == "stdout" and data:
                events.append(data)
            pipe = self.pipes[name]
            if pipe.eof:
                if name == "stdout":
                    self.stdout_eof = True
                else:
                    self.stderr_eof = True

    def _pipe_io(self, name, pipe, events):
        self._completion(name, pipe.poll(), events)
        created = self.process is not None and self.process._child_created
        if self._stopping and name not in self._cancelled:
            pipe.close_child()
            pipe.cancel()
            self._cancelled.add(name)
        if not created:
            if pipe.pending:
                pipe.cancel()
            return
        if pipe.pending or pipe.eof or not pipe.parent:
            return
        if pipe.kind == "connect":
            pipe.kind = None
        if name == "stdin":
            if self._stopping:
                self._input = b""
            elif self._input:
                self._completion(name, pipe.issue(self._input[:1024]), events)
        else:
            self._completion(name, pipe.issue(), events)

    def _settle(self):
        if self._tree_returned:
            if self._evidence is None and self.job is not None:
                self._evidence = self.job.exception_evidence()
            return
        if self.job is None or not getattr(self.job, "handle", None):
            # The Job was registered before process construction was possible.
            self._tree_returned = self._direct_returned = True
            self._evidence = ()
            return
        created = self.process is not None and self.process._child_created
        if not created:
            self._direct_returned = True
        elif not self._direct_returned:
            code = self.process.poll()
            if code is not None:
                self.exit_code, self._direct_returned = code, True
        if self.job.physical_return(self.process):
            self._tree_returned = True
        if self._tree_returned:
            self._evidence = self.job.exception_evidence()

    def _cleanup(self):
        if self._cleaned or not self._tree_returned or not self._direct_returned or self._evidence is None:
            return
        created = self.process is not None and self.process._child_created
        if any(p.pending for p in self.pipes.values()):
            return
        if created and not (self.stdout_eof and self.stderr_eof):
            return
        actions = [p.close for p in self.pipes.values()]
        if self.job is not None and (getattr(self.job, "handle", None)
                                     or getattr(self.job, "records", None)):
            actions.append(self.job.close)
        if self.process is not None:
            actions.append(self.process.close)
        _attempt_all(actions)
        self._cleaned = True
        self._input = b""

    def poll(self):
        self._lane()
        if self._cleaned:
            return ()
        if self.job is not None and getattr(self.job, "handle", None) and not self._tree_returned:
            if self.job.pump(0):
                self._debug_events_pumped += 1
                self._last_debug_event_pumped_at = monotonic()
        events = []
        # Independent streams must still progress after one stream fails.
        failure = None
        for name, pipe in self.pipes.items():
            try:
                self._pipe_io(name, pipe, events)
            except Exception as error:
                failure = error
        if self._stopping:
            try:
                self.stop()
            except Exception as error:
                failure = error
        try:
            self._settle()
            self._cleanup()
        except Exception as error:
            failure = error
        if failure is not None:
            raise TtsWorkerError("audio_native_pending") from None
        return tuple(events)

    def stop(self):
        self._lane()
        self._stopping = True
        if self._cleaned or self._tree_returned:
            return
        actions = []
        job, process = self.job, self.process
        if process is not None and process._child_created and not job.assigned:
            def stop_direct():
                member = w.BOOL()
                if not job.kernel.IsProcessInJob(process._handle, job.handle, ctypes.byref(member)):
                    raise TtsWorkerError("audio_native_membership_pending")
                job.assigned = bool(member.value)
                if not job.assigned:
                    process.kill()
            actions.append(stop_direct)
        if job is not None and getattr(job, "handle", None):
            actions.append(job.terminate)
        _attempt_all(actions)


class NativePeer:
    """S9 peer contract; return/raise never outruns native resource return."""
    def __init__(self, spec, *, backend_factory=None, close_observer=None):
        self.spec = spec
        self._factory = backend_factory if backend_factory is not None else _closed_backend_factory
        self._backend = None
        self._owner = None
        self._attempted = self._busy = self._aborted = False
        self._pending = bytearray()
        self._lines = deque()
        self._fault = None
        self._shutdown_attempted = self._close_reported = False
        self.historical_close_failure = False
        self._close_observer = close_observer
        self._close_observations = set()
        self.close_observation_failed = False

    def _observe_close(self, phase, failure=None):
        # Existing creator only: no poll/query, ownership change or extra thread.
        # A fixed phase is attempted once, including failed evidence writes.
        if self._close_observer is None or phase in self._close_observations:
            return
        self._close_observations.add(phase)
        try:
            backend = self._backend
            record = dict(phase=phase, observed_at=monotonic(), backend_allocated=backend is not None,
                returned=self.returned, shutdown_attempted=self._shutdown_attempted,
                historical_close_failure=self.historical_close_failure,
                native=None,
                failure=None if failure is None else close_failure_code(TtsWorkerError(failure)))
            if backend is not None:
                record.update(exit_code=backend.exit_code, stdout_eof=backend.stdout_eof,
                    stderr_eof=backend.stderr_eof, writer_complete=backend.writer_complete)
            if isinstance(backend, Win32Backend):
                exact = getattr(backend.job, "return_snapshot", None)
                members = exact["members"] if exact is not None else []
                observed_records = getattr(backend.job, "records", {})
                observed = list(islice(observed_records.values(), 16))
                accounting = getattr(backend.job, "last_accounting", None)
                record["native"] = dict(direct_returned=backend._direct_returned,
                    tree_returned=backend._tree_returned,
                    debug_events_pumped=backend._debug_events_pumped,
                    last_debug_event_pumped_at=backend._last_debug_event_pumped_at,
                    last_job_accounting=None if accounting is None else dict(
                        zip(("total", "active", "terminated"), accounting)),
                    observed_members=[dict(pid=member.pid, identity_known=member.identity_known,
                        creation=(member.created.dwHighDateTime << 32) | member.created.dwLowDateTime,
                        exit_seen=member.exit_seen, exit_code=member.exit_code) for member in observed],
                    observed_members_omitted=max(0, len(observed_records) - len(observed)),
                    exception_evidence_known=backend._evidence is not None,
                    exception_count=None if backend._evidence is None else len(backend._evidence),
                    exact_return_available=exact is not None,
                    exact_return=None if exact is None else {
                        **{key: exact[key] for key in ("job_total", "job_active", "direct_pid", "direct_wait")},
                        "members": [{key: member[key] for key in ("pid", "creation", "exit_event", "wait")}
                                    for member in members[:16]],
                        "members_omitted": max(0, len(members) - 16)})
            self._close_observer(record)
        except BaseException:
            # Even an interrupted diagnostic cannot bypass exact resource
            # return on this lane; its failure is reported after cleanup.
            self.close_observation_failed = True

    def _lane(self):
        if self._owner is None:
            self._owner = get_ident()
        if self._owner != get_ident():
            raise TtsWorkerError("audio_worker_lane")

    @property
    def returned(self):
        return self._backend is None or self._backend.returned

    @property
    def usable(self):
        return (self._backend is not None and self._backend.usable and self._fault is None
                and not self._shutdown_attempted)

    def _poll(self):
        for chunk in self._backend.poll():
            if type(chunk) is not bytes or len(chunk) > 8192:
                raise TtsWorkerError("audio_protocol_error")
            self._pending.extend(chunk)
            while b"\n" in self._pending:
                line, _, tail = self._pending.partition(b"\n")
                self._pending = bytearray(tail)
                if not line or len(line) > MAX_WIRE_BYTES or len(self._lines) >= 8:
                    raise TtsWorkerError("audio_protocol_error")
                self._lines.append(bytes(line))
            if len(self._pending) > MAX_WIRE_BYTES:
                raise TtsWorkerError("audio_protocol_error")
        if self._backend.stdout_eof and self._pending:
            raise TtsWorkerError("audio_protocol_error")

    def _send(self, data, deadline, cancel_event=None):
        self._backend.write(data)
        while not self._backend.writer_complete:
            self._check(deadline, cancel_event)
            self._poll()
            sleep(.001)

    def _check(self, deadline, cancel_event):
        if cancel_event is not None and cancel_event.is_set():
            raise TtsWorkerError("audio_cancelled")
        if monotonic() >= deadline:
            raise TtsWorkerError("audio_worker_timeout")

    def _start(self, cancel_event):
        if self._backend is not None:
            return
        if self._attempted:
            raise TtsWorkerError("audio_worker_unavailable")
        self._attempted = True
        deadline = monotonic() + self.spec.timeouts.start
        # Factories are allocation-free; retain the backend BEFORE start can acquire.
        self._backend = self._factory(self.spec)
        self._backend.start()
        self._check(deadline, cancel_event)
        self._send(self.spec.bootstrap_frame, deadline, cancel_event)
        self._check(deadline, cancel_event)
        if self._lines or self._pending:
            raise TtsWorkerError("audio_protocol_error")

    def request(self, frame, cancel_event=None):
        self._lane()
        if self._busy or self._fault is not None:
            raise TtsWorkerError("audio_worker_unavailable")
        self._busy = True
        try:
            if type(frame) is not dict or type(frame.get("id")) is not str:
                raise TtsWorkerError("audio_request_refused")
            data = (json.dumps(frame, ensure_ascii=False, allow_nan=False,
                               separators=(",", ":")) + "\n").encode("utf-8")
            if len(data) > MAX_WIRE_BYTES:
                raise TtsWorkerError("audio_request_limit")
            if cancel_event is not None and cancel_event.is_set():
                raise TtsWorkerError("audio_cancelled")
            self._start(cancel_event)
            if not self._backend.usable or self._lines or self._pending:
                raise TtsWorkerError("audio_worker_unavailable")
            kind = frame.get("type")
            timeout_name = {"preload": "preload", "generate": "generate",
                            "shutdown": "shutdown"}.get(kind, "prepare")
            deadline = monotonic() + getattr(self.spec.timeouts, timeout_name)
            self._send(data, deadline, cancel_event)
            while not self._lines:
                self._check(deadline, cancel_event)
                self._poll()
                if not self._lines and self._backend.stdout_eof:
                    raise TtsWorkerError("audio_worker_eof")
                sleep(.001)
            self._check(deadline, cancel_event)
            if len(self._lines) != 1 or self._pending:
                raise TtsWorkerError("audio_protocol_error")
            reply = json.loads(self._lines.popleft().decode("utf-8"),
                               object_pairs_hook=_unique_object,
                               parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            if type(reply) is not dict:
                raise TtsWorkerError("audio_protocol_error")
            return reply
        except BaseException as error:
            code = error.code if isinstance(error, TtsWorkerError) else "audio_protocol_error"
            self._fault = self._fault or code
            self.abort_and_wait()
            raise TtsWorkerError(code) from None
        finally:
            self._busy = False

    def abort_and_wait(self):
        self._lane()
        backend = self._backend
        if backend is None:
            return
        if not backend.returned:
            self._aborted = True
            if "started" in self._close_observations:
                self._observe_close("abort_wait", self._fault)
        # Cancellation/deadline is not a physical return receipt. Keep this
        # same creator frame and exact backend until all cleanup has returned.
        while not backend.returned:
            try:
                backend.stop()
            except Exception:
                pass
            try:
                self._poll()
            except Exception:
                self._fault = self._fault or "audio_native_pending"
                # Protocol bytes are no longer adopted, but drain I/O to EOF.
                self._pending.clear()
                self._lines.clear()
            if not backend.returned:
                sleep(.001)
        self._pending.clear()
        self._lines.clear()

    def close(self):
        self._lane()
        self._observe_close("started")
        backend = self._backend
        if backend is None:
            self._observe_close("returned")
            return
        failure = None
        if (backend.returned and not self._shutdown_attempted and not self._aborted
                and self._fault is None):
            failure = "audio_worker_close_failed"  # Exit/EOF without a shutdown ACK.
        if not self._shutdown_attempted and not backend.returned:
            self._shutdown_attempted = True
            request_id = uuid4().hex
            try:
                reply = self.request(dict(id=request_id, type="shutdown"))
                if reply.get("ok") is not True or reply != dict(id=request_id, ok=True):
                    raise TtsWorkerError("audio_worker_close_failed")
                deadline = monotonic() + self.spec.timeouts.shutdown
                self._observe_close("shutdown_ack")
                self._observe_close("return_wait")
                while not backend.returned:
                    self._check(deadline, None)
                    self._poll()
                    # A poll may finish exact cleanup only after the deadline.
                    # Retain that failure even though no further stop is needed.
                    self._check(deadline, None)
                    if not backend.returned:
                        sleep(.001)
                if (backend.exit_code != 0 or not backend.normal_exit
                        or not backend.stdout_eof or not backend.stderr_eof
                        or not backend.writer_complete or self._lines or self._pending):
                    raise TtsWorkerError("audio_worker_close_failed")
            except BaseException as error:
                failure = error.code if isinstance(error, TtsWorkerError) else "audio_worker_close_failed"
        if failure is not None and not backend.returned:
            self._observe_close("abort_wait", failure)
        self.abort_and_wait()
        if failure is not None:
            self.historical_close_failure = True
        self._observe_close("returned", failure)
        if failure is not None:
            if not self._close_reported:
                self._close_reported = True
                raise TtsWorkerError(failure) from None


class ModelledBackend:
    """Finite, stdlib-only Native model. No process, DLL, model or GPU calls.

    PCM and reference revisions are synthetic fixtures, never voice inference or
    validation of a real reference file. Private reference contents are not read.
    """
    def __init__(self, spec, *, fault="none"):
        if spec.model_id not in ("synthetic-a", "synthetic-b"):
            raise TtsWorkerError("audio_fixture_refused")
        if fault not in {"none", "malformed", "oversized", "stderr_flood", "hang_generate",
                         "shutdown_failed", "shutdown_crash_after_ack", "truncated"}:
            raise TtsWorkerError("audio_fixture_refused")
        self.spec, self.fault = spec, fault
        self._owner = None
        self._started = self._stopping = self._returned = False
        self._write = b""
        self._wire = bytearray()
        self._out = bytearray()
        self._bootstrap = False
        self._exit_pending = False
        self.stdout_eof = self.stderr_eof = False
        self.exit_code = None
        self.runtime = uuid4().hex
        self._loaded, self._claim, self._handles = False, None, {}
        self.events = []
        self.discarded_stderr_bytes = 0

    @property
    def returned(self):
        return self._returned

    @property
    def usable(self):
        return self._started and not self._stopping and not self._exit_pending and not self._returned

    @property
    def normal_exit(self):
        return self._returned and self.exit_code == 0

    @property
    def writer_complete(self):
        return not self._write

    def _lane(self):
        if self._owner != get_ident():
            raise TtsWorkerError("audio_worker_lane")

    def start(self):
        if self._started:
            raise TtsWorkerError("audio_worker_start_consumed")
        self._owner, self._started = get_ident(), True
        self.events.extend(("create_suspended", "assign_job", "register_exact_root", "resume"))

    def write(self, data):
        self._lane()
        if not self.usable or self._write:
            raise TtsWorkerError("audio_native_write_refused")
        self._write = data

    def stop(self):
        self._lane()
        if not self._returned:
            self._stopping = True
            self._exit_pending = True
            if "stop" not in self.events:
                self.events.append("stop")
            self.exit_code = self.exit_code if self.exit_code is not None else 124

    def _revision(self, reference, settings=None):
        from app.normal.fake_tts_worker import PREPROCESSING
        if (type(reference) is not dict or set(reference) - {"files", "preprocessing"}
                or type(reference.get("files")) is not list or len(reference["files"]) != 1
                or type(reference["files"][0]) is not str):
            raise ValueError()
        preprocessing = dict(PREPROCESSING)
        preprocessing.update({k: v for k, v in (settings or {}).items() if k in preprocessing})
        raw = reference.get("preprocessing", {})
        if type(raw) is not dict or set(raw) - preprocessing.keys():
            raise ValueError()
        if any(raw[k] != settings[k] for k in raw.keys() & (settings or {}).keys()):
            raise ValueError()
        preprocessing.update(raw)
        if preprocessing["ref_normalize_db"] is not None:
            preprocessing["ref_ensure_max"] = False
        value = dict(files=reference["files"], preprocessing=preprocessing, synthetic=True)
        return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()

    def _reply(self, request):
        from app.normal.fake_tts_worker import FIELDS, settings
        identity, kind = request.get("id"), request.get("type")
        if (type(identity) is not str or not identity or kind not in FIELDS
                or set(request) - FIELDS[kind]):
            raise ValueError()
        reply = dict(id=identity, ok=True)
        if kind == "shutdown":
            self._exit_pending = True
            self.exit_code = 9 if self.fault == "shutdown_crash_after_ack" else 0
            if self.fault == "shutdown_failed":
                return dict(id=identity, ok=False, error=dict(code="synthetic_close", message="synthetic"))
            return reply
        if kind == "preload":
            if request.get("character_session_mode") != "explicit":
                raise ValueError()
            if Path(request["output_dir"]).resolve() != Path(self.spec.output_root).resolve():
                raise ValueError()
            reply.update(ready=True, already_loaded=self._loaded, protocol_version=4,
                         capabilities=["no_ref", "prepared_voice_handles", "character_sessions"],
                         runtime_generation=self.runtime, character_session_mode="explicit",
                         character_state="character_locked" if self._claim else "unclaimed")
            self._loaded = True
        elif kind == "claim_character":
            claim = request.get("character_session_id")
            if (not self._loaded or request.get("runtime_generation") != self.runtime
                    or type(claim) is not str or not claim
                    or request.get("character_voice") != {"kind": "base"}
                    or self._claim not in (None, claim)):
                raise ValueError()
            reply.update(runtime_generation=self.runtime, character_session_id=claim,
                         character_state="character_locked", voice_kind="base",
                         already_claimed=self._claim is not None)
            self._claim = claim
        else:
            if (not self._loaded or not self._claim or request.get("runtime_generation") != self.runtime
                    or request.get("character_session_id") != self._claim):
                raise ValueError()
            if kind == "prepare_voice":
                revision = self._revision(request["reference"])
                hit = revision in self._handles
                handle = self._handles.setdefault(revision, uuid4().hex)
                reply.update(prepared_voice_id=handle, runtime_generation=self.runtime,
                             reference_revision=revision, cache_hit=hit)
            elif kind == "generate":
                text = request.get("text")
                if type(text) is not str or not text.strip() or len(text.encode("utf-8")) > 32768:
                    raise ValueError()
                values = settings(request.get("settings", {}))
                no_ref = request.get("no_ref", False)
                if type(no_ref) is not bool:
                    raise ValueError()
                handle = revision = None
                hit = False
                if no_ref:
                    if any(k in request for k in ("reference", "prepared_voice_id", "reference_revision")):
                        raise ValueError()
                elif "reference" not in request:
                    handle = request.get("prepared_voice_id")
                    revision = next((rev for rev, candidate in self._handles.items() if handle == candidate), None)
                    if revision is None or "reference_revision" in request:
                        raise ValueError()
                    hit = True
                else:
                    revision = self._revision(request["reference"], values)
                    if request.get("reference_revision") != revision:
                        raise ValueError()
                    hit = revision in self._handles
                    handle = self._handles.setdefault(revision, uuid4().hex)
                output = Path(request["output_path"])
                root = Path(self.spec.output_root).resolve()
                if not output.is_absolute() or not output.resolve().is_relative_to(root):
                    raise ValueError()
                frequency = 440 if self.spec.model_id == "synthetic-a" else 660
                pcm = b"".join(struct.pack("<h", int(600 * math.sin(2 * math.pi * frequency * i / 24000)))
                               for i in range(2400))
                with wave.open(str(output), "wb") as target:
                    target.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                    target.writeframes(pcm)
                reply.update(output_path=str(output.resolve()), used_seed=values.get("seed", 1234),
                             generation_seconds=.001, prepared_voice_id=handle,
                             runtime_generation=self.runtime, reference_revision=revision,
                             cached=not no_ref, cache_hit=hit)
        return reply

    def poll(self):
        self._lane()
        if self._returned:
            return ()
        if self._write:
            if self._stopping:
                self._write = b""  # explicit modelled cancellation completion
                self.events.append("write_cancel_completed")
            else:
                chunk, self._write = self._write[:1024], self._write[1024:]
                self._wire.extend(chunk)
                if b"\n" in self._wire:
                    line, _, tail = self._wire.partition(b"\n")
                    self._wire = bytearray(tail)
                    if not self._bootstrap:
                        if bytes(line) + b"\n" != self.spec.bootstrap_frame:
                            raise TtsWorkerError("audio_bootstrap_refused")
                        self._bootstrap = True
                    else:
                        request = json.loads(line)
                        kind = request.get("type")
                        if self.fault == "hang_generate" and kind == "generate":
                            return ()
                        try:
                            reply = self._reply(request)
                        except Exception:
                            reply = dict(id=request.get("id"), ok=False,
                                         error=dict(code="synthetic_refused", message="synthetic"))
                        data = (json.dumps(reply, ensure_ascii=False) + "\n").encode()
                        if kind == "generate":
                            if self.fault == "malformed":
                                data = b"{invalid\n"
                            elif self.fault == "oversized":
                                data = b"x" * (MAX_WIRE_BYTES + 1)
                            elif self.fault == "truncated":
                                data = b"{\"id\":\"cut"
                                self._exit_pending, self.exit_code = True, 1
                            elif self.fault == "stderr_flood":
                                self.discarded_stderr_bytes += 1024 * 1024
                        self._out.extend(data)
        data, self._out = bytes(self._out[:4096]), self._out[4096:]
        if self._exit_pending and not self._out and not self._write:
            self.stdout_eof = self.stderr_eof = True
            self._returned = True
            self.events.extend(("stdout_eof", "stderr_eof", "exact_tree_return", "release_receipts"))
        return (data,) if data else ()


def offline_native_peer_factory(spec):
    """Explicit synthetic factory; never selects or binds the Win32 backend."""
    return NativePeer(spec, backend_factory=ModelledBackend)
