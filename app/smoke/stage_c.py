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
            child = read if name == "stdin" else write
            os.set_inheritable(child, True)
        return tuple(msvcrt.get_osfhandle(self.fds[name + suffix]) for name, suffix in
                     (("stdin", "_read"), ("stdout", "_write"), ("stderr", "_write")))

    def close_child_ends(self):
        for name in ("stdin_read", "stdout_write", "stderr_write"):
            self.close_fd(name)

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

    def close(self):
        for name in tuple(self.fds):
            self.close_fd(name)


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
        self._buffer = b""
        self.returned_exit_codes = ()
        self.eof_before_return = False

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
        if self.pipes is not None:
            self.pipes.close_child_ends()
            self.pipes.close_fd("stdin_write")
        # A graceful wait may already have verified the Job before cleanup entry.
        if self.job is not None and getattr(self.job, "verified", False):
            self.returned_processes = tuple((r.pid, (r.created.dwHighDateTime << 32) |
                r.created.dwLowDateTime) for r in self.job.records.values())
            self.returned_exceptions = self.job.exception_evidence()
        # Pumps debug events through exact OS return, including partial creation.
        job = self.job
        super()._cleanup_owned()
        if job is not None:
            self.returned_exit_codes = tuple((r.pid, (r.created.dwHighDateTime << 32) |
                r.created.dwLowDateTime, r.exit_code) for r in job.records.values())
        self.physical_return = True
        if self.pipes is not None:
            deadline = time.monotonic() + 2
            while not all(self.pipes.eof.values()):
                # Drain after physical return. Bytes cannot be attributed to a new request.
                for name in ("stdout", "stderr"):
                    self.pipes.read(name)
                self.pipe_eof = dict(self.pipes.eof)
                if time.monotonic() >= deadline:
                    raise IsolationError("Stage C pipe cleanup pending")
            self.pipes.close()
            self.pipes = None
        if self.output is not None:
            # Only this run's exclusively reserved synthetic artifact; no registry handoff.
            from app.smoke.paths import check_path
            if self._output_reserved:
                check_path(self.output)
                self.output.unlink(missing_ok=True)
            self.output = None
            self._output_reserved = False

    def run(self, plan, *, scenario="success", timeout=10, _after_start=None):
        if scenario not in SCENARIOS or type(timeout) not in (int, float) or not 0 < timeout <= 30:
            raise IsolationError("invalid Stage C diagnostic options")
        self._on_thread()
        if not self._lock.acquire(blocking=False):
            raise IsolationError("Stage C already active")
        try:
            if self._shutdown.is_set() or any(x is not None for x in (self.process, self.job, self.pipes, self.output)):
                raise IsolationError("Stage C shutdown or cleanup pending")
            paths = plan.validate()
            environment = paths.environment()
            self._thread = threading.get_ident()
            self.physical_return = False
            self.pipe_eof = {"stdout": False, "stderr": False}
            self.returned_processes = self.returned_exceptions = ()
            self.returned_exit_codes = ()
            self.eof_before_return = False
            self._buffer = b""
            run_id, session = uuid4().hex, uuid4().hex
            status, code = "start_failed", None
            completed = []
            unexpected_output = False
            try:
                self.output = paths.inside(paths.wav / (run_id + ".wav"))
                with self.output.open("xb"):
                    self._output_reserved = True
                self.job = DiagnosticJob.__new__(DiagnosticJob)
                self.job.__init__()
                self.pipes = _Pipes(self.job.kernel)
                handles = self.pipes.prepare()
                self.process = _DiagnosticProcess(self.job.kernel)
                self.process.start([plan.python, "-I", "-B", "-S", plan.entrypoint,
                    "--stage-c-fake", str(paths.root), scenario], paths.cwd, environment,
                    stdio_handles=handles)
                self.pipes.close_child_ends()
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
            except Exception:
                pass  # Fixed outcome only. No request, raw exception, stdout/stderr persistence.
            finally:
                process = self.process
                pipes = self.pipes
                self._cleanup_owned()  # Failure escapes; exact slots stay owned for retry.
                if process is not None:
                    code = process.returncode
            return dict(status=status, native_exit=code, completed=completed,
                physical_return=self.physical_return, pipe_eof=dict(self.pipe_eof),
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
