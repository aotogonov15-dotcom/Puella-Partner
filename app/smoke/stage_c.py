"""Stage C専用の同期Fake診断。製品Session/Runtime/保存authorityは持たない。"""

from dataclasses import dataclass
import ctypes
from ctypes import wintypes as w
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from uuid import uuid4
import wave

from app.smoke.paths import IsolationError, SmokePaths, normalized_absolute
from app.smoke.stage_b_process import DiagnosticJob, FakeLoadRun, _DiagnosticProcess
from app.smoke.stage_c_child import SCENARIOS


ENTRYPOINT = Path(__file__).with_name("worker_bootstrap.py").resolve()
MAX_FRAME = 65536


@dataclass(frozen=True)
class WorkerPlan:
    python: str
    entrypoint: str
    root: str
    backend: str = "fake"

    def validate(self):
        # This check precedes root preparation, subprocess creation and imports.
        if self.backend != "fake":
            raise IsolationError("Stage C real worker disabled")
        python = normalized_absolute(self.python)
        entrypoint = normalized_absolute(self.entrypoint)
        if not python.is_file() or entrypoint != ENTRYPOINT or not entrypoint.is_file():
            raise IsolationError("explicit Python and approved entrypoint required")
        return SmokePaths(self.root).prepare()


class _Pipes:
    """Reader threadを作らない。PeekNamedPipeでdebug ownerのblockingを避ける。"""

    def __init__(self, kernel):
        self.kernel = kernel
        self.fds = {}
        self.created = set()
        self.eof = {"stdout": False, "stderr": False}
        self.bytes_read = {"stdout": 0, "stderr": 0}
        kernel.PeekNamedPipe.argtypes = [w.HANDLE, w.LPVOID, w.DWORD,
                                       w.LPVOID, ctypes.POINTER(w.DWORD), w.LPVOID]
        kernel.PeekNamedPipe.restype = w.BOOL

    def prepare(self):
        import msvcrt
        for name in ("stdin", "stdout", "stderr"):
            read, write = os.pipe()
            self.fds[name + "_read"] = read
            self.fds[name + "_write"] = write
            self.created.add(name)
            child = read if name == "stdin" else write
            os.set_inheritable(child, True)
        return tuple(msvcrt.get_osfhandle(self.fds[name + suffix]) for name, suffix in
                     (("stdin", "_read"), ("stdout", "_write"), ("stderr", "_write")))

    def close_child_ends(self, *, skip=()):
        return self.close(names=("stdin_read", "stdout_write", "stderr_write"), skip=skip)

    def close_fd(self, name):
        if name in self.fds:
            os.close(self.fds[name])
            del self.fds[name]

    def send(self, request):
        frame = (json.dumps(request, ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")
        # One outstanding frame, <= anonymous pipe capacity. No writer thread.
        if len(frame) > 4096:
            raise IsolationError("Stage C request too large")
        if os.write(self.fds["stdin_write"], frame) != len(frame):
            raise IsolationError("Stage C incomplete request write")

    def read(self, name):
        import msvcrt
        if name not in self.created:
            return b""  # No reader/writer existed; this is not an EOF witness.
        if self.eof[name]:
            return b""
        available = w.DWORD()
        handle = msvcrt.get_osfhandle(self.fds[name + "_read"])
        if not self.kernel.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None):
            if ctypes.get_last_error() == 109:  # ERROR_BROKEN_PIPE is EOF, not process return.
                self.eof[name] = True
                return b""
            raise IsolationError("Stage C pipe observation unknown")
        if not available.value:
            return b""
        data = os.read(self.fds[name + "_read"], min(available.value, 8192))
        self.bytes_read[name] += len(data)
        return data

    def drained(self):
        return all(name not in self.created or self.eof[name] for name in self.eof)

    def close(self, *, names=None, skip=()):
        failures = {}
        for name in tuple(self.fds) if names is None else names:
            if name not in skip:
                try:
                    self.close_fd(name)
                except BaseException as error:
                    failures[name] = error
        return failures


class WorkerCleanupError(IsolationError):
    """本文なしの失敗通知。primary例外と個別cleanup例外は文字列化せず保持する。"""

    def __init__(self, owner):
        super().__init__(f"Stage C cleanup pending or unknown; primary={owner.primary_status}")
        self.primary_status = owner.primary_status
        self.primary_exception = owner.primary_exception
        self.cleanup_complete = owner.cleanup_status == "complete"
        self.pending_resources = owner.pending_resources


class _WorkerJob(DiagnosticJob):
    """Stage Cだけの解放gate。OS帰還と証拠取得は独立し、空tupleも取得済み。"""

    def __init__(self):
        self.captured_exceptions = None
        super().__init__()

    def exception_evidence(self):
        if self.captured_exceptions is None:
            # Publish only after successful acquisition, while native handles live.
            self.captured_exceptions = super().exception_evidence()
        return self.captured_exceptions

    def close(self):
        # The shared owner can reach close with verified=True after an earlier
        # acquisition failure (or graceful return). Never release before capture.
        self.exception_evidence()
        super().close()


class IsolatedWorkerRun(FakeLoadRun):
    """Stage B exact tree ownerを再利用。run/cleanupは同一creating thread限定。

    shutdownだけは他threadから呼べる単調latch。失敗時もprocess/pipe/output slotを
    保持し、cleanupの再呼出しで回収する。未知の帰還を成功reportへ変換しない。
    """

    def __init__(self):
        super().__init__()
        self.pipes = None
        self.output = None
        self._output_reserved = False
        self._thread = None
        self.physical_return = False
        self.pipe_eof = {"stdout": False, "stderr": False}
        self.pipe_created = {"stdin": False, "stdout": False, "stderr": False}
        self._buffer = b""
        self.returned_exit_codes = ()
        self.eof_before_return = False
        self.primary_status = None
        self.primary_exception = None
        self.cleanup_status = "not_started"
        self.cleanup_errors = {}
        self.cleanup_diagnostics = []
        self.pending_resources = ()
        self._startup_close_errors = {}
        self._evidence_job = None
        self._diagnostic_error = None

    def _on_thread(self):
        if self._thread is not None and self._thread != threading.get_ident():
            raise IsolationError("Stage C requires creating thread")

    def _read(self):
        self._buffer += self.pipes.read("stdout")
        self.pipes.read("stderr")  # bounded read, content deliberately discarded
        self.pipe_eof = dict(self.pipes.eof)
        if self.pipe_eof["stdout"] and self.process is not None and self.process.poll() is None:
            self.eof_before_return = True
        if len(self._buffer) > MAX_FRAME:
            raise IsolationError("Stage C protocol error")

    def _exchange(self, request, deadline):
        if self._shutdown.is_set():
            raise _Stopped("cancelled")
        self.pipes.send(request)
        while True:
            if self._shutdown.is_set():
                raise _Stopped("cancelled")
            self.job.pump(10)
            self._read()
            if self._shutdown.is_set():
                raise _Stopped("cancelled")
            if b"\n" in self._buffer:
                line, self._buffer = self._buffer.split(b"\n", 1)
                # A duplicate or unsolicited second response is never queued for reuse.
                if self._buffer:
                    raise IsolationError("Stage C protocol error")
                try:
                    response = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeError):
                    raise IsolationError("Stage C protocol error") from None
                if (type(response) is not dict or response.get("id") != request["id"]
                        or response.get("ok") is not True):
                    raise IsolationError("Stage C response mismatch")
                return response
            if self.pipe_eof["stdout"]:
                raise _Stopped("pipe_eof")
            if self.process.poll() is not None:
                # EOF and an outer redirector exit are independent observations.
                raise _Stopped("worker_exit")
            if time.monotonic() >= deadline:
                raise _Stopped("timeout")

    def _cleanup_owned(self):
        self._on_thread()
        errors = {}
        pipe_errors, self._startup_close_errors = self._startup_close_errors, {}
        if self.pipes is not None:
            self.pipe_created = {name: name in self.pipes.created for name in self.pipe_created}
            pipe_errors.update(self.pipes.close_child_ends(skip=pipe_errors))
            pipe_errors.update(self.pipes.close(names=("stdin_write",), skip=pipe_errors))
        # A pipe close failure must never prevent the existing exact tree owner
        # from issuing stop and observing OS return. Stage B itself is unchanged.
        job = self.job
        try:
            super()._cleanup_owned()
            self.physical_return = True
        except BaseException as error:
            errors["process_cleanup"] = error
            # verified is an exact OS witness, even if later evidence/handle
            # cleanup failed. Remaining process/Job slots still block completion.
            self.physical_return |= bool(job is not None and getattr(job, "verified", False))
        if job is not None and self.physical_return:
            self._evidence_job = job
        if self._evidence_job is not None:
            try:
                self._capture_return(self._evidence_job)
                self._evidence_job = None
            except BaseException as error:
                errors["process_evidence"] = error
        drained = self.pipes is None
        if self.pipes is not None and self.physical_return:
            deadline = time.monotonic() + 2
            for name in ("stdout", "stderr"):
                # A failed parent writer close prevents EOF. Keep that exact pair
                # for retry; continue draining and closing the other resources.
                if name + "_write" in self.pipes.fds:
                    continue
                try:
                    while name in self.pipes.created and not self.pipes.eof[name]:
                        self.pipes.read(name)
                        if time.monotonic() >= deadline:
                            raise IsolationError("Stage C pipe cleanup pending")
                except BaseException as error:
                    errors["pipe_drain." + name] = error
            self.pipe_eof = dict(self.pipes.eof)
            drained = self.pipes.drained()
            eligible = [name for name in self.pipes.fds if not name.endswith("_read")
                        or name == "stdin_read" or self.pipes.eof[name[:-5]]]
            pipe_errors.update(self.pipes.close(names=eligible, skip=pipe_errors))
            if not self.pipes.fds and drained:
                self.pipes = None
        errors.update(("pipe_close." + name, error) for name, error in pipe_errors.items())
        if self.output is not None and self.physical_return and drained:
            # Only this run's exclusively reserved synthetic artifact; no registry handoff.
            from app.smoke.paths import check_path
            try:
                if self._output_reserved:
                    check_path(self.output)
                    self.output.unlink(missing_ok=True)
                self.output = None
                self._output_reserved = False
            except BaseException as error:
                errors["artifact_unlink"] = error
        self.cleanup_errors.update(errors)
        # Diagnostics happen only after all independently possible cleanup.
        try:
            self.cleanup_diagnostics = self._cleanup_summary()
            self._diagnostic_error = None
        except BaseException as error:
            self._diagnostic_error = error
            self.cleanup_errors["cleanup_diagnostics"] = error
            errors["cleanup_diagnostics"] = error
        pending = [name for name, item in (("process", self.process), ("job", self.job),
            ("output", self.output), ("return_evidence", self._evidence_job),
            ("cleanup_diagnostics", self._diagnostic_error)) if item is not None]
        if self.pipes is not None:
            pending.extend("pipe." + name for name in self.pipes.fds)
            if not self.pipes.drained():
                pending.append("pipe_eof")
        self.pending_resources = tuple(pending)
        self.cleanup_status = "pending" if self.pending_resources else "complete"
        if errors or self.pending_resources:
            raise WorkerCleanupError(self) from None

    def _capture_return(self, job):
        evidence = job.captured_exceptions
        if evidence is None:
            if job.verified or job.handle or job.records:
                raise IsolationError("Stage C exception evidence pending")
            evidence = ()  # Job construction failed before any native custody.
        self.returned_exceptions = evidence
        self.returned_processes = tuple((r.pid, (r.created.dwHighDateTime << 32) |
            r.created.dwLowDateTime) for r in job.records.values())
        self.returned_exit_codes = tuple((r.pid, (r.created.dwHighDateTime << 32) |
            r.created.dwLowDateTime, r.exit_code) for r in job.records.values())

    def _cleanup_summary(self):
        return sorted(self.cleanup_errors)  # Fixed operation IDs, never exception text.

    def run(self, plan, *, scenario="success", timeout=10, _after_start=None):
        if scenario not in SCENARIOS or type(timeout) not in (int, float) or not 0 < timeout <= 30:
            raise IsolationError("invalid Stage C diagnostic options")
        self._on_thread()
        if not self._lock.acquire(blocking=False):
            raise IsolationError("Stage C already active")
        try:
            if self._shutdown.is_set() or any(x is not None for x in (self.process, self.job, self.pipes,
                    self.output, self._evidence_job, self._diagnostic_error)):
                raise IsolationError("Stage C shutdown or cleanup pending")
            paths = plan.validate()
            environment = paths.environment()
            self._thread = threading.get_ident()
            self.physical_return = False
            self.pipe_eof = {"stdout": False, "stderr": False}
            self.pipe_created = {"stdin": False, "stdout": False, "stderr": False}
            self.returned_processes = self.returned_exceptions = ()
            self.returned_exit_codes = ()
            self.eof_before_return = False
            self._buffer = b""
            self.primary_status, self.primary_exception = None, None
            self.cleanup_status = "not_started"
            self.cleanup_errors = {}
            self.cleanup_diagnostics = []
            self.pending_resources = ()
            run_id, session = uuid4().hex, uuid4().hex
            status, code = "start_failed", None
            completed = []
            unexpected_output = False
            try:
                self.output = paths.inside(paths.wav / (run_id + ".wav"))
                with self.output.open("xb"):
                    self._output_reserved = True
                self.job = _WorkerJob.__new__(_WorkerJob)
                self.job.__init__()
                self.pipes = _Pipes(self.job.kernel)
                handles = self.pipes.prepare()
                self.process = _DiagnosticProcess(self.job.kernel)
                self.process.start([plan.python, "-I", "-B", "-S", plan.entrypoint,
                    "--stage-c-fake", str(paths.root), scenario], paths.cwd, environment,
                    stdio_handles=handles)
                self._startup_close_errors = self.pipes.close_child_ends()
                if self._startup_close_errors:
                    raise next(iter(self._startup_close_errors.values()))
                self.job.assign_and_resume(self.process)
                if _after_start is not None:
                    _after_start(self)
                status = "protocol_error"
                deadline = time.monotonic() + timeout

                def exchange(kind, **fields):
                    response = self._exchange(dict(id=f"{run_id}-{len(completed)}", type=kind, **fields), deadline)
                    completed.append(kind)
                    return response

                preload = exchange("preload", output_dir=str(paths.wav), character_session_mode="explicit")
                generation = preload.get("runtime_generation")
                if (preload.get("ready") is not True or preload.get("already_loaded") is not False
                        or type(preload.get("protocol_version")) is not int or preload["protocol_version"] != 4
                        or preload.get("capabilities") != ["no_ref", "prepared_voice_handles", "character_sessions"]
                        or generation != "1" * 32 or preload.get("character_session_mode") != "explicit"
                        or preload.get("character_state") != "unclaimed"):
                    raise IsolationError("Stage C capability mismatch")
                claim = exchange("claim_character", runtime_generation=generation,
                    character_session_id=session, character_voice={"kind": "base"})
                if (claim.get("runtime_generation") != generation or claim.get("character_session_id") != session
                        or claim.get("character_state") != "character_locked" or claim.get("voice_kind") != "base"
                        or claim.get("already_claimed") is not False):
                    raise IsolationError("Stage C claim mismatch")
                reference = dict(files=[str(paths.assets / "synthetic.wav")], preprocessing={})
                prepared = exchange("prepare_voice", runtime_generation=generation,
                    character_session_id=session, reference=reference)
                revision = hashlib.sha256((paths.assets / "synthetic.wav").read_bytes() + b"\0{}").hexdigest()
                handle = prepared.get("prepared_voice_id")
                if (prepared.get("runtime_generation") != generation or handle != f"{10:032x}"
                        or prepared.get("reference_revision") != revision or prepared.get("cache_hit") is not False):
                    raise IsolationError("Stage C prepared voice mismatch")
                generated = exchange("generate", runtime_generation=generation, character_session_id=session,
                    prepared_voice_id=handle, text="Stage C synthetic probe.", output_path=str(self.output))
                if (generated.get("runtime_generation") != generation or generated.get("prepared_voice_id") != handle
                        or generated.get("reference_revision") != revision or generated.get("output_path") != str(self.output)):
                    raise IsolationError("Stage C artifact mismatch")
                with wave.open(str(self.output), "rb") as audio:
                    if audio.getparams()[:4] != (1, 2, 24000, 2400) or any(audio.readframes(2400)):
                        raise IsolationError("Stage C synthetic artifact invalid")
                exchange("shutdown")
                self.pipes.close_fd("stdin_write")
                while True:
                    if self._shutdown.is_set():
                        raise _Stopped("cancelled")
                    self.job.pump(10)
                    self._read()
                    unexpected_output |= bool(self._buffer)
                    if self.job.physical_return(self.process) and all(self.pipe_eof.values()):
                        break
                    if time.monotonic() >= deadline:
                        raise _Stopped("timeout")
                code = self.process.poll()
                status = "ok" if code == 0 and not unexpected_output else "protocol_error"
            except _Stopped as error:
                status = error.status
                self.primary_exception = error
            except Exception as error:
                self.primary_exception = error  # Retained privately, never stringified/logged.
            except BaseException as error:
                status = "interrupted"
                self.primary_exception = error
                raise
            finally:
                self.primary_status = status
                process = self.process
                pipes = self.pipes
                self._cleanup_owned()  # Failure escapes; exact slots stay owned for retry.
                if process is not None:
                    code = process.returncode
            return dict(status=status, native_exit=code, completed=completed,
                primary_status=self.primary_status, cleanup_status=self.cleanup_status,
                cleanup_errors=self.cleanup_diagnostics,
                pending_resources=self.pending_resources,
                physical_return=self.physical_return, pipe_eof=dict(self.pipe_eof),
                pipe_created=dict(self.pipe_created),
                verified_processes=len(self.returned_processes), returned_processes=self.returned_processes,
                process_exits=self.returned_exit_codes, eof_before_return=self.eof_before_return,
                stderr_bytes=0 if pipes is None else pipes.bytes_read["stderr"],
                synthetic=True, product_ready=False, real_worker_enabled=False,
                silentcipher_checkpoint_loaded=False, output_cleaned=self.output is None)
        finally:
            self._lock.release()


class _Stopped(Exception):
    def __init__(self, status):
        self.status = status
