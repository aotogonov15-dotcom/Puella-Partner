"""TtsService内部の単一generation資源。別Worker/Session/cleanup serviceを作らない。"""
from collections import deque
from dataclasses import dataclass, replace
import ctypes
from ctypes import wintypes as w
import json
import math
import os
from pathlib import Path
import sys
import threading
import time
from contextlib import ExitStack, nullcontext
from uuid import uuid4

from app.smoke.paths import IsolationError
from app.smoke.stage_b_process import DiagnosticJob, _DiagnosticProcess, _ProcessRecord
from app.smoke.tts_native_pipe import Pipe, configure

from app.smoke.native_release import CleanupPending, Release, capture_release, release_many

MAX_BYTES = 262144
MAX_EVENTS = 512
MAX_FRAME = 65536
REQUEST = (json.dumps(dict(id=1, command="echo", value="あい"), ensure_ascii=False) + "\n").encode("utf-8")
_live = {}  # 未帰還/未受領slot。Qt receiverの寿命に所有権を依存させない。
_live_lock = threading.Lock()


@dataclass(frozen=True)
class Event:
    sequence: int
    kind: str
    data: bytes = b""
    detail: int = 0


@dataclass(frozen=True)
class Snapshot:
    sequence: int = 0
    acknowledged: int = 0
    delivery_pending: bool = False
    status: str = "reserved"
    primary_failure: str | None = None
    cleanup_errors: tuple = ()
    tree_returned: bool = False
    direct_returned: bool = False
    stdout_eof: bool = False
    stderr_eof: bool = False
    evidence_captured: bool = False
    owner_cleaned: bool = False
    thread_returned: bool = False
    pump_ticks: int = 0
    write_completions: int = 0
    pending_write_ticks: int = 0
    cancel_completions: int = 0
    normal_after_cancel: int = 0
    retained_bytes: int = 0
    discarded_after_failure: int = 0
    process_count: int = 0
    process_created: bool = False

    @property
    def complete(self):
        return (self.tree_returned and (not self.process_created or self.stdout_eof and self.stderr_eof) and self.evidence_captured
                and self.owner_cleaned and self.thread_returned and self.acknowledged == self.sequence
                and not self.delivery_pending)


class _NativeResources:
    """既存TtsServiceだけが駆動する単一generation・一回起動の内部資源slot。"""
    def __init__(self, *, real_launch=None, local_launch=None, prepared_startup=False):
        if os.name != "nt":
            raise IsolationError("Windows Fake native owner required")
        self.generation = uuid4().hex
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._receiver_limit = threading.Event()
        self._retry = threading.Event()
        self._witness_ready = threading.Event()
        self._snapshot = Snapshot()
        self._events = deque()
        self._notifier = None
        self._wake_pending = False
        self._started = False
        self._thread_start_invoked = False
        self._delivery_sequence = self._delivery_confirmed = 0
        self.job = self.process = None
        self.pipes = {}
        self.thread_handle = w.HANDLE()  # return observer専有witness、native cleanupとは別。
        self.native_thread_id = None
        self._thread_signaled = False
        self._witness_known = False
        self._thread = threading.Thread(target=self._run, name="TtsNativeResources", daemon=False)

        self._frame = bytearray()
        self._write_offset = 0
        self._writes = 0
        self._pending_write_ticks = 0
        self._pump_ticks = 0
        self._cancelled = set()
        self._terminated = False
        self._tree_returned = False
        self._direct_returned = False
        self._evidence = None
        self._owner_cleaned = False
        self._errors = set()
        self._observer_errors = set()
        self._discarded = 0
        self._primary = None
        self._primary_exception = None
        self._cleanup_exceptions = {}
        self._exit_published = False
        self._exits = ()
        self._created = False
        self._real_launch = real_launch
        self._local_launch = local_launch
        self._assets_verified = False
        self._verification_stack = None
        self._verified_target = None
        self.prepared_startup = bool(prepared_startup)
        self._prepared_at = None
        self._preparation_started_at = None
        self._start_committed_at = None
        self._resumed_at = None
        self._started_received_at = None
        self._verification_timeout = None
        self._prepared_continue = threading.Event()
        self.startup_ready_deadline = float('inf')
        self.start_domain_lock = threading.RLock()

    def start(self, command, cwd, environment, validate, *, timeout=3600):
        with self._lock:
            if self._started or self._stop.is_set():
                raise IsolationError("native start already consumed")
            self._started = True
            self._command, self._cwd, self._environment = tuple(command), cwd, dict(environment)
            self._validate = validate
            self._preparation_started_at = time.monotonic()
            if self._local_launch is not None:
                from app.services.personal_local_trial import local_launch_types
                if (type(self._local_launch) not in local_launch_types() or self._real_launch is not None
                        or not self._local_launch.admitted() or timeout != self._local_launch.config.worker_lifetime):
                    raise IsolationError('local native target refused')
                self._deadline = self._preparation_started_at+timeout
            else:
                self._deadline = self._preparation_started_at+min(3600,max(0,timeout))
            self._verification_deadline = min(self._deadline,self.startup_ready_deadline,
                                              self._preparation_started_at+(300 if self.prepared_startup else 10))
            self._input = b""
            self._resume_ready = False
            self._resumed = False
            with _live_lock:
                _live[self.generation] = self
        # The slot remains owned on Thread.start return loss. Never retry start.
        self._thread_start_invoked = True
        self._thread.start()

    def conclusively_unsubmitted(self):
        with self._lock:
            return (not self._thread_start_invoked and self.job is None and self.process is None
                    and not self.pipes and not self.thread_handle.value)

    def discard_unsubmitted(self):
        if not self.conclusively_unsubmitted():raise IsolationError('native submission may exist')
        with _live_lock:
            if _live.get(self.generation) is self:_live.pop(self.generation)

    def startup_metrics(self):
        with self._lock:
            def duration(start,end):return None if start is None or end is None else max(0,end-start)
            return dict(asset_prepare_seconds=duration(self._preparation_started_at,self._prepared_at),
                        prepared_hold_seconds=duration(self._prepared_at,self._start_committed_at),
                        prepared_start_seconds=duration(self._start_committed_at,self._started_received_at),
                        resume_seconds=duration(self._start_committed_at,self._resumed_at))

    def start_delivery_current(self):
        with self._lock:
            source_current=(self._real_launch is None or self._real_launch.admitted()) and (
                self._local_current(require_lease=True))
            return (not self._stop.is_set() and self._resumed
                    and source_current and self._handoff_ready() and time.monotonic()<self._verification_deadline)

    def _handoff_required(self):
        from app.services.personal_local_trial import is_trial
        return is_trial(self._local_launch) and self._local_launch.requires_handoff

    def _handoff_ready(self):
        return not self._handoff_required() or self._local_launch.handoff_ready(self)

    def accept_started_delivery(self):
        with self._lock:
            if not self.start_delivery_current():return False
            received=time.monotonic()
            if received>=self._verification_deadline:return False
            if self._started_received_at is None:self._started_received_at=received
            return True

    def commit_prepared_start(self, started_at, authorize):
        """Same live slot, one continuation; the GUI performs no physical I/O."""
        with self.start_domain_lock, self._lock:
            now=time.monotonic()
            if (not self.prepared_startup or self._prepared_at is None
                    or self._start_committed_at is not None or self._stop.is_set()
                    or self._verification_cancelled()
                    or type(started_at) not in (int,float) or not math.isfinite(started_at)
                    or started_at<self._prepared_at or started_at>now or now >= min(self._prepared_at+5,started_at+10,
                                                   self._deadline,self.startup_ready_deadline)):
                return False
            allowed=authorize()
            cancelled=self._verification_cancelled()
            if not allowed or cancelled:return False
            if (not self._target_current()
                    or time.monotonic()>=min(self._prepared_at+5,started_at+10,self._deadline,self.startup_ready_deadline)):
                self.stop()
                return False
            self._start_committed_at=started_at
            self._verification_deadline=min(started_at+10,self._deadline,self.startup_ready_deadline)
            self._prepared_continue.set()
            return True

    def _continue_prepared(self, recheck):
        with self._lock:
            if self._verification_cancelled():raise IsolationError('asset preparation expired')
            completed_at=time.monotonic()
            if completed_at>=self._verification_deadline:raise IsolationError('asset preparation expired')
            self._prepared_at=completed_at
            self._verification_deadline=min(self._prepared_at+5,self._deadline,self.startup_ready_deadline)
            self._append('prepared')
        while not self._prepared_continue.wait(.005):
            if self._verification_cancelled():raise IsolationError('prepared hold expired')
        if self._verification_cancelled():raise IsolationError('prepared start cancelled')
        if recheck is not None:recheck()  # Same creator, still inside the original ExitStack.
        if self._verification_cancelled():raise IsolationError('prepared recheck expired')

    def write(self, data):
        with self.start_domain_lock, self._lock:
            if self._stop.is_set() or not self._handoff_ready() or len(self._input) + len(data) > MAX_BYTES:
                return -1
            if self._local_launch is not None and not self._local_launch.admitted():return -1
            from app.services.personal_local_trial import is_trial
            if is_trial(self._local_launch) and not self.verification_current(self._local_launch):return -1
            if self._real_launch is not None and not self.verification_current(self._real_launch):return -1
            if is_trial(self._local_launch) and not self._local_launch.accept_frame(data):return -1
            self._input += bytes(data)
        self._retry.set()
        return len(data)

    def verification_current(self, launch):
        """Live custody witness, not a cached positive admission result."""
        with self._lock:
            from app.services.personal_local_trial import is_trial
            owns_launch = self._local_launch is launch if is_trial(launch) else self._real_launch is launch
            physical=(self._started and self._verification_stack is not None and self._assets_verified
                    and owns_launch and self._verified_target==(self.generation,id(launch),launch.plan_bytes)
                    and not self._stop.is_set()
                    and time.monotonic()<self._deadline and (self._resumed or time.monotonic()<self._verification_deadline))
            if not physical:return False
            if is_trial(launch) and self._handoff_required():
                return launch.native_current(self,require_lease=True,lease_first=True)
            return (launch.admitted() and (not is_trial(launch) or launch.lease_current())
                    and (not self._handoff_required() or launch.native_current(self)))

    def _local_current(self, *, require_lease=False):
        if self._local_launch is None:return True
        from app.services.personal_local_trial import is_trial
        if self._handoff_required():
            return self._local_launch.native_current(self,require_lease=require_lease)
        if require_lease and is_trial(self._local_launch):return self._local_launch.lease_current()
        return self._local_launch.admitted()

    def _verification_cancelled(self):
        source_current=(self._real_launch is None or self._real_launch.admitted()) and (
            self._local_current(require_lease=self._assets_verified))
        stopped=self._stop.is_set()
        expired=time.monotonic()>=min(self._verification_deadline,getattr(self,'_deadline',float('inf')),self.startup_ready_deadline)
        if self.prepared_startup and source_current and not stopped and expired:
            with self._lock:
                if self._verification_timeout is None:
                    self._verification_timeout=('asset_prepare_timeout' if self._prepared_at is None else
                                                'prepared_hold_timeout' if self._start_committed_at is None else
                                                'process_start_timeout')
        return not source_current or stopped or expired

    def _target_current(self):
        valid=self._validate(self._command,self._cwd,self._environment)
        cancelled=self._verification_cancelled()  # Also classify an expired false verdict.
        return valid and not cancelled

    def _verification_scope(self):
        # Same creator thread and owner slot; no additional executor/observer.
        if self._local_launch is not None:
            from app.services.personal_local_trial import local_launch_types, is_trial
            if type(self._local_launch) not in local_launch_types() or not self._local_launch.admitted():
                raise IsolationError('local native authority refused')
            if is_trial(self._local_launch):
                return self._local_launch.verification_scope(self._verification_cancelled)
            return nullcontext()  # Fixed guarded Fake has no real assets to retain.
        if self._real_launch is None:return nullcontext()
        from app.smoke.tts_real_entry import RealTtsLaunch
        if type(self._real_launch) is not RealTtsLaunch:raise IsolationError('fixed real target required')
        return self._real_launch.verification_scope(self._verification_cancelled)

    def stop(self):
        with self._lock:
            self._stop.set()
            self._retry.set()

    def retry_cleanup(self):
        self._retry.set()  # creating threadを起こすだけ。呼出threadでcleanupしない。

    def receiver_limit(self):
        self._receiver_limit.set()
        self.stop()

    def set_notifier(self, notifier):
        with self._lock:
            self._notifier = notifier
            self._wake_pending = False

    def observe(self):
        with self._lock:
            self._wake_pending = False
            return self._snapshot, tuple(self._events)

    def acknowledge(self, sequence):
        with self._lock:
            if type(sequence) is not int or not self._snapshot.acknowledged <= sequence <= self._snapshot.sequence:
                raise IsolationError("Fake acknowledgement out of range")
            while self._events and self._events[0].sequence <= sequence:
                self._events.popleft()
            self._snapshot = replace(self._snapshot, acknowledged=sequence,
                                     retained_bytes=sum(len(e.data) for e in self._events))
        self._release_if_complete()

    def _retain_delivery(self, sequence):
        with self._lock:
            if not self._delivery_sequence <= sequence <= self._snapshot.sequence:
                raise IsolationError("Fake receiver receipt out of range")
            self._delivery_sequence = sequence
            self._snapshot = replace(self._snapshot, delivery_pending=sequence > self._delivery_confirmed)

    def _confirm_delivery(self, sequence):
        with self._lock:
            if not self._delivery_confirmed <= sequence <= self._snapshot.acknowledged:
                raise IsolationError("Fake receiver acknowledgement unconfirmed")
            self._delivery_confirmed = sequence
            self._snapshot = replace(self._snapshot, delivery_pending=self._delivery_sequence > sequence)
        self._release_if_complete()

    def _release_if_complete(self):
        with self._lock:
            done = self._snapshot.complete
        if done:
            with _live_lock:
                _live.pop(self.generation, None)

    def _fail(self, operation, *, cleanup=False, error=None):
        with self._lock:
            if self._primary is None:
                self._primary = operation
                self._primary_exception = error
                # failureもcanonicalな順序を持つ。上限時用metadata slotを一つ予約。
                self._append("failure." + operation)
            elif operation == "output_limit":
                self._errors.add(operation)
            if cleanup:
                self._errors.add(operation)
                if error is not None:
                    self._cleanup_exceptions.setdefault(operation, error)
            self._snapshot = replace(self._snapshot, primary_failure=self._primary,
                                     cleanup_errors=tuple(sorted(self._errors | self._observer_errors)))
        self._stop.set()

    def _append(self, kind, data=b"", detail=0):
        with self._lock:
            used = self._snapshot.retained_bytes
            limit = MAX_EVENTS if kind.startswith("failure.") else MAX_EVENTS - 1
            if len(self._events) >= limit or used + len(data) > MAX_BYTES:
                self._discarded += len(data)
                self._fail("output_limit")
                return False
            seq = self._snapshot.sequence + 1
            self._events.append(Event(seq, kind, data, detail))
            self._snapshot = replace(self._snapshot, sequence=seq, retained_bytes=used + len(data))
        return True

    def _publish(self):
        # lock内でOS/Qt/callbackを呼ばない。
        with self._lock:
            self._snapshot = replace(self._snapshot,
                status="cleaned" if self._owner_cleaned else "cleanup" if self._stop.is_set() else "running",
                primary_failure=self._primary, cleanup_errors=tuple(sorted(self._errors | self._observer_errors)),
                tree_returned=self._tree_returned, direct_returned=self._direct_returned,
                stdout_eof=self.pipes.get("stdout") is not None and self.pipes["stdout"].eof,
                stderr_eof=self.pipes.get("stderr") is not None and self.pipes["stderr"].eof,
                evidence_captured=self._evidence is not None, owner_cleaned=self._owner_cleaned,
                pump_ticks=self._pump_ticks, write_completions=self._writes,
                pending_write_ticks=self._pending_write_ticks, discarded_after_failure=self._discarded,
                cancel_completions=sum(p.cancel_completions for p in self.pipes.values()),
                normal_after_cancel=sum(p.normal_after_cancel for p in self.pipes.values()),
                process_count=len(self.job.records) if self.job is not None else 0)
            self._snapshot = replace(self._snapshot, process_created=self._created)
            callback = self._notifier if not self._wake_pending else None
            if callback is not None:
                self._wake_pending = True
            sequence = self._snapshot.sequence
        if callback is not None:
            try:
                callback(sequence)  # payloadなしのhint、喪失してもjournalは維持。
            except Exception:
                pass

    def _configure_job(self):
        """Fault-injection用private seam。汎用worker/commandの入口ではない。"""

    def _after_pump(self):
        """独立複製handle probe用private seam。"""

    def _start_native(self):
        self.job = DiagnosticJob.__new__(DiagnosticJob)
        self.job.__init__()
        k = self.job.kernel
        configure(k)
        current = k.GetCurrentProcess()
        self._configure_job()
        for name in ("stdin", "stdout", "stderr"):
            pipe = self.pipes[name] = Pipe(k, name)
            pipe.prepare()
        self.process = _DiagnosticProcess(k)
        if not self._target_current():
            raise IsolationError("native launch no longer admitted")
        try:
            def create():
                self.process.start(self._command, self._cwd, self._environment,
                    stdio_handles=tuple(self.pipes[n].child for n in ("stdin", "stdout", "stderr")),
                    before_create=self._target_current)
            if self._local_launch is None:
                create()
            else:
                with self.start_domain_lock, self._lock, self._local_launch.effect_scope() as admitted:
                    if not admitted:raise IsolationError('local creation no longer admitted')
                    create()
        finally:
            self._created = self.process._child_created
        for pipe in self.pipes.values():
            pipe.close_child()
        if not k.AssignProcessToJobObject(self.job.handle, self.process._handle):
            raise IsolationError("Fake pre-run Job assignment failed")
        self.job.assigned = True
        # CREATE debug eventはsuspended中に届く前提を置かない。CreateProcessの
        # 出力handleからrootのexact recordを先に確保し、後のCREATE eventと共有。
        record = self.job.records[self.process.pid] = _ProcessRecord(self.process.pid)
        if not k.DuplicateHandle(current, self.process._handle, current, ctypes.byref(record.handle), 0, False, 2):
            raise IsolationError("Fake root registration pending")
        times = [w.FILETIME() for _ in range(3)]
        if not k.GetProcessTimes(record.handle, ctypes.byref(record.created), *(ctypes.byref(t) for t in times)):
            raise IsolationError("Fake suspended root identity pending")
        record.identity_known = True
        self._after_pump()
        self._resume_ready = True

    def resume(self, authorize):
        """GUI TtsService commits exact authority and Resume in one owner frame.

        ResumeThread is thread-independent. Debug pump/cleanup stay exclusively
        on the creating thread; no GUI debug wait, I/O or join is performed.
        """
        with self.start_domain_lock, self._lock:
            if not self._resume_ready or self._resumed or self._stop.is_set():
                return
            if time.monotonic()>=self._verification_deadline:
                self._fail('process_start_timeout' if self.prepared_startup else 'start_timeout')
                return
            if not self._target_current():
                self._fail(self._verification_timeout or "resume_denied")
                return
            allowed=authorize()
            cancelled=self._verification_cancelled()
            if not allowed or cancelled:
                self._fail(self._verification_timeout or "resume_denied")
                return
            # Authority callbacks can synchronously stop/revoke or consume wall
            # time. A lock does not freeze either clock or source permission.
            if not self._target_current():
                self._fail(self._verification_timeout or 'resume_denied_after_authorize')
                return
            if self._local_launch is None:
                resumed = self.job.kernel.ResumeThread(self.process.info.thread)
            else:
                with self._local_launch.effect_scope() as current:
                    if not current or not self._target_current():
                        self._fail('resume_denied')
                        return
                    resumed = self.job.kernel.ResumeThread(self.process.info.thread)
            if resumed != 1:
                raise IsolationError("native resume unknown")
            self._resumed = True
            self._resumed_at = time.monotonic()
            if self._resumed_at>=self._verification_deadline:
                self._fail('process_start_timeout' if self.prepared_startup else 'start_timeout_after_resume')
                return
            if not self._local_current(require_lease=True):
                self._fail('local_authorization_expired')
                return
            if self._handoff_required():
                self._input += self._local_launch.handoff_offer(self)
                self._retry.set()
            else:self._append("resumed")

    def _receive(self, name, data):
        if data:
            if name=='stdout' and self._handoff_required() and not self._handoff_ready():
                try:
                    response=self._local_launch.handoff_receive(self,data)
                    if response:
                        with self._lock:self._input+=response
                    elif response==b'':self._append('resumed')
                except Exception:
                    self._local_launch.revoke();self._fail('bootstrap_refused')
                return
            self._append(name, data)

    def _completion(self, name, result):
        if result is None:
            return
        kind, size, data, error = result
        if kind == "write" and not error:
            if size <= 0:
                raise IsolationError("Fake write made no progress")
            with self._lock:
                self._input = self._input[size:]
                self._write_offset = 0
            self._writes += 1
        elif kind == "read":
            self._receive(name, data)
            pipe = self.pipes[name]
            if pipe.eof:
                if name == "stdout" and self._frame:
                    self._fail("protocol")
                self._append(name + "_eof")
        if kind == "write" and error in (109, 232) and not self._stop.is_set():
            self._fail("stdin_closed")

    def _io(self):
        for name, pipe in self.pipes.items():
            if self._stop.is_set():
                try:
                    pipe.close_child()
                except Exception as error:
                    self._fail("io." + name, cleanup=True, error=error)
            try:
                self._pipe_io(name, pipe)
            except Exception as error:
                self._fail("io." + name, cleanup=True, error=error)

    def _pipe_io(self, name, pipe):
        created = self._created
        if not created:
            if pipe.pending:
                pipe.cancel()
                pipe.poll()
            if not pipe.pending:
                pipe.close()
            return
        self._completion(name, pipe.poll())
        if pipe.pending:
            self._pending_write_ticks += name == "stdin" and pipe.kind == "write"
        if self._stop.is_set() and name not in self._cancelled:
            pipe.cancel()
            self._cancelled.add(name)
        if not pipe.parent or pipe.pending or pipe.eof or pipe.kind == "connect":
            if pipe.kind == "connect" and not pipe.pending:
                pipe.kind = None
            else:
                return
        if name == "stdin":
            if not self._stop.is_set() and self._write_offset < len(self._input):
                with self._lock:
                    if self._local_launch is None:
                        self._completion(name, pipe.issue(self._input[self._write_offset:self._write_offset + 1024]))
                    else:
                        with self._local_launch.effect_scope() as current:
                            from app.services.personal_local_trial import is_trial
                            if not current or is_trial(self._local_launch) and not self.verification_current(self._local_launch):
                                self._fail('local_authorization_expired')
                                return
                            if not self._stop.is_set():
                                self._completion(name, pipe.issue(self._input[self._write_offset:self._write_offset + 1024]))
            elif self._stop.is_set() and not pipe.pending:
                pipe.close()
        elif not pipe.eof:
            self._completion(name, pipe.issue())

    def _stop_native(self):
        job, process = self.job, self.process
        if job is None or self._tree_returned:
            return
        errors = []
        if process is not None and process._child_created:
            if not job.assigned:
                try:
                    member = w.BOOL()
                    if not job.kernel.IsProcessInJob(process._handle, job.handle, ctypes.byref(member)):
                        raise IsolationError("Fake partial-start membership pending")
                    job.assigned = bool(member)
                except Exception as error:
                    errors.append(error)
            if not job.assigned:
                try:
                    process.kill()
                except Exception as error:
                    errors.append(error)
        if getattr(job, "handle", None):
            try:
                job.terminate()  # accounting失敗と独立。BOOL成功だけをlatch。
                self._terminated = job.stop_operation.state == "succeeded"
            except Exception as error:
                errors.append(error)
        if errors:
            raise CleanupPending("Fake stop pending", errors)

    def _settle(self):
        job, process = self.job, self.process
        if self._tree_returned and self._evidence is not None:
            return
        if job is None or not getattr(job, "handle", None):
            # No process can have been started before the Job constructor succeeded.
            self._tree_returned = self._direct_returned = True
            self._evidence = ()
            return
        created = process is not None and process._child_created
        if not created:
            self._direct_returned = True
        if created and not self._direct_returned:
            self._direct_returned = process.poll() is not None
        if not self._tree_returned and job.physical_return(process):
            self._tree_returned = True
            self._exits = tuple((r.pid, r.exit_code) for r in job.records.values())
            if not self._stop.is_set() and any(code != 0 for _, code in self._exits):
                self._fail("worker_exit")
        if self._tree_returned:
            self._evidence = job.exception_evidence()

    def _close_native(self):
        if not self._tree_returned or self._evidence is None:
            return False
        for pipe in self.pipes.values():
            if pipe.pending or (self.process is not None and self.process._child_created and pipe.stream != "stdin" and not pipe.eof):
                return False
        actions = [pipe.close for pipe in self.pipes.values()]
        if self.job is not None:
            actions.append(self.job.close)
        if self.process is not None:
            # direct/tree帰還はここへの入口で既に取得済み。close途中再試行で
            # 成功済みprocess handleをwaitし直さない。
            actions.append(self.process.close)
        release_many(actions)
        if not self._exit_published:
            self._append("settled", detail=len(self._exits))
            self._exit_published = True
        self._owner_cleaned = True
        return True

    def _run(self):
        self.native_thread_id = threading.get_native_id()
        try:
            # Job constructor failureより前にreturn observer専有witnessを作る。
            k = self._witness_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            for name in ("GetCurrentProcess", "GetCurrentThread"):
                getattr(k, name).argtypes, getattr(k, name).restype = [], w.HANDLE
            k.DuplicateHandle.argtypes = [w.HANDLE, w.HANDLE, w.HANDLE, ctypes.POINTER(w.HANDLE), w.DWORD, w.BOOL, w.DWORD]
            k.DuplicateHandle.restype = w.BOOL
            k.WaitForSingleObject.argtypes, k.WaitForSingleObject.restype = [w.HANDLE, w.DWORD], w.DWORD
            k.GetThreadId.argtypes,k.GetThreadId.restype=[w.HANDLE],w.DWORD
            k.CloseHandle.argtypes, k.CloseHandle.restype = [w.HANDLE], w.BOOL
            capture_release(k)
            self._ensure_thread_witness()
            self._verification_stack = ExitStack()
            recheck=self._verification_stack.enter_context(self._verification_scope())
            if self._verification_cancelled():raise IsolationError('verification cancelled')
            with self._lock:
                self._assets_verified=True
                if self._real_launch is not None:
                    self._verified_target=(self.generation,id(self._real_launch),self._real_launch.plan_bytes)
                from app.services.personal_local_trial import is_trial
                if is_trial(self._local_launch):
                    self._verified_target=(self.generation,id(self._local_launch),self._local_launch.plan_bytes)
            if self.prepared_startup:self._continue_prepared(recheck)
            self._start_native()
        except Exception as error:
            self._fail(self._verification_timeout or "start", error=error)
        deadline = self._deadline
        published = False
        while not self._owner_cleaned or not published or self._snapshot.acknowledged != self._snapshot.sequence or not self._witness_known:
            if not self._witness_known:
                try:self._ensure_thread_witness()
                except Exception as error:self._fail('thread_witness',cleanup=True,error=error)
            if self._receiver_limit.is_set():
                self._fail("receiver_limit")
            if (self._handoff_required() and not self._handoff_ready() and not self._stop.is_set()
                    and time.monotonic()>=self._verification_deadline):
                self._fail('process_start_timeout')
            if time.monotonic() >= deadline and not self._stop.is_set():
                self._fail("timeout")
            if not self._local_current(require_lease=self._assets_verified) and not self._stop.is_set():
                self._fail('local_authorization_expired')
            if self._stop.is_set() and self._primary is None:
                self._fail("cancelled")
            if self.job is not None and getattr(self.job, "handle", None) and not self._tree_returned:
                try:
                    self.job.pump(2)
                    self._pump_ticks += 1
                    self._after_pump()
                except Exception as error:
                    self._fail("debug", cleanup=True, error=error)
            try:
                self._io()
            except Exception:
                self._fail("io", cleanup=True)
            if self._stop.is_set():
                try:
                    self._stop_native()
                except Exception as error:
                    self._fail("stop", cleanup=True, error=error)
            try:
                self._settle()
            except Exception as error:
                self._fail("evidence", cleanup=True, error=error)
            try:
                self._close_native()
            except Exception as error:
                self._fail("close", cleanup=True, error=error)
            if self._owner_cleaned and self._verification_stack is not None:
                # Invalidate before the first handle release. Unknown native
                # releases retain this frame through the existing primitive.
                with self._lock:
                    self._assets_verified=False
                    self._verified_target=None
                stack=self._verification_stack
                self._verification_stack=None
                try:stack.close()
                except Exception as error:self._fail('verification_close',cleanup=True,error=error)
            try:
                self._publish()
                published = True
            except Exception:
                published = False
                self._fail("publication", cleanup=True)
            if not self._owner_cleaned or not published or self._snapshot.acknowledged != self._snapshot.sequence:
                self._retry.wait(.002 if not self._tree_returned else .02)
                self._retry.clear()
        self._witness_ready.set()
        # 必須evidence/native handle/I/O cleanupはここまで同一creating threadが所有。

    def _ensure_thread_witness(self):
        k=self._witness_kernel
        if not self.thread_handle.value:
            current=k.GetCurrentProcess()
            if not k.DuplicateHandle(current,k.GetCurrentThread(),current,ctypes.byref(self.thread_handle),0,False,2):
                raise IsolationError('native thread witness pending')
        if k.GetThreadId(self.thread_handle)!=self.native_thread_id:
            raise IsolationError('native thread witness identity unknown')
        self._witness_known=True
        self._witness_ready.set()

    def poll_return(self):
        """GUI owner zero-time observation; no return observer thread."""
        if self._snapshot.thread_returned:
            return True
        if not self._witness_known or not self.thread_handle.value and not self._thread_signaled:
            return False
        k = self._witness_kernel
        if not self._thread_signaled:
            result = k.WaitForSingleObject(self.thread_handle, 0)
            if result == 258:
                return False
            if result != 0:
                raise IsolationError("native owner thread return unknown")
            self._thread_signaled = True
        if not hasattr(self, "_thread_release"):
            self._thread_release = Release(self.thread_handle)
        self._thread_release.run(k.CloseHandle)
        self.thread_handle.value = None
        with self._lock:
            self._snapshot = replace(self._snapshot, thread_returned=True)
            self._input = b""
        records = () if self.job is None else tuple(
            (r.pid,(r.created.dwHighDateTime << 32)|r.created.dwLowDateTime,r.exit_code)
            for r in self.job.records.values())
        sys.audit("puella.native_fake_return",None if self.process is None else self.process.pid,
                  records,self._created,self._resumed,self._snapshot.complete)
        self._release_if_complete()
        return True

    _guarded_poll_return_code = poll_return.__code__
