"""独立診断processだけの寿命管理。Product/TTS/AppClose ownerへ接続しない。"""

from dataclasses import asdict
import ctypes
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from uuid import uuid4

from app.smoke.paths import IsolationError
from app.smoke.stage_b import STAGES


class _Basic(ctypes.Structure):
    _fields_ = [("user", ctypes.c_longlong), ("kernel", ctypes.c_longlong), ("flags", w.DWORD),
                ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t), ("active_limit", w.DWORD),
                ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]


class _IO(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in ("ro", "wo", "oo", "rt", "wt", "ot")]


class _Extended(ctypes.Structure):
    _fields_ = [("basic", _Basic), ("io", _IO), ("process_memory", ctypes.c_size_t),
                ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]


class _Accounting(ctypes.Structure):
    _fields_ = [(name, ctypes.c_longlong) for name in ("user", "kernel", "period_user", "period_kernel")]
    _fields_ += [(name, w.DWORD) for name in ("faults", "total", "active", "terminated")]


class DiagnosticJob:
    def __init__(self):
        if os.name != "nt":
            raise IsolationError("Windows diagnostic Job required")
        self.handle = None
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, w.LPCWSTR], w.HANDLE),
            "SetInformationJobObject": ([w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD], w.BOOL),
            "AssignProcessToJobObject": ([w.HANDLE, w.HANDLE], w.BOOL),
            "QueryInformationJobObject": ([w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p], w.BOOL),
            "TerminateJobObject": ([w.HANDLE, w.UINT], w.BOOL),
            "CloseHandle": ([w.HANDLE], w.BOOL),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = args, result
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise IsolationError("diagnostic Job unavailable")
        limits = _Extended()
        limits.basic.flags = 0x2000  # KILL_ON_JOB_CLOSE, diagnostic process tree only.
        if not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.kernel.CloseHandle(self.handle)
            self.handle = None
            raise IsolationError("diagnostic Job configuration failed")

    def assign_and_resume(self, process):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise IsolationError("diagnostic Job assignment failed")
        # Popen closes its primary thread handle. Resume the suspended process,
        # after Job membership, so the venv redirector cannot escape beforehand.
        native = ctypes.WinDLL("ntdll")
        native.NtResumeProcess.argtypes = [w.HANDLE]
        native.NtResumeProcess.restype = ctypes.c_long
        if native.NtResumeProcess(int(process._handle)) < 0:
            raise IsolationError("diagnostic process resume failed")

    def active(self):
        value = _Accounting()
        if not self.kernel.QueryInformationJobObject(self.handle, 1, ctypes.byref(value), ctypes.sizeof(value), None):
            raise IsolationError("diagnostic process return unknown")
        return value.active

    def terminate(self):
        if not self.kernel.TerminateJobObject(self.handle, 124):
            raise IsolationError("diagnostic termination not confirmed")

    def close(self):
        if self.active():
            raise IsolationError("diagnostic descendants still active")
        if not self.kernel.CloseHandle(self.handle):
            raise IsolationError("diagnostic Job close unconfirmed")
        self.handle = None


class FakeLoadRun:
    """同期CLI専用。通知に依存せずwait/Job active=0までexact slotを保持する。"""
    def __init__(self):
        self.process = None
        self.job = None
        self._lock = threading.Lock()
        self._shutdown = threading.Event()

    def shutdown(self):
        # Idempotent latch. The running frame retains termination/wait custody.
        self._shutdown.set()

    def cleanup(self):
        if not self._lock.acquire(blocking=False):
            raise IsolationError("diagnostic cleanup while frame active")
        try:
            self._cleanup_owned()
        finally:
            self._lock.release()

    def _cleanup_owned(self):
        process, job = self.process, self.job
        if process is not None and getattr(process, "_child_created", False):
            if process.poll() is None:
                # Includes the suspended, not-yet-assigned start-failure case.
                process.kill()
            process.wait(timeout=10)
        if job is not None and getattr(job, "handle", None):
            if job.active():
                job.terminate()
            deadline = time.monotonic() + 10
            while job.active():
                if time.monotonic() >= deadline:
                    raise IsolationError("diagnostic physical return pending")
                time.sleep(0.02)
            job.close()
        if process is not None and getattr(process, "_child_created", False):
            # CPython Popen normally releases this on GC. Here we own it explicitly.
            process._handle.Close()
        self.process = self.job = None

    def run(self, plan, *, scenario="success", timeout=30, _after_start=None):
        if scenario not in {"success", "failure", "hang", "abnormal"} or not 0 < timeout <= 120:
            raise IsolationError("invalid fake diagnostic options")
        if not self._lock.acquire(blocking=False):
            raise IsolationError("diagnostic already active")
        try:
            if self._shutdown.is_set() or self.process is not None or self.job is not None:
                raise IsolationError("diagnostic shutdown or cleanup pending")
            paths = plan.validate()
            environment = plan.environment(paths)
            configuration = paths.inside(paths.root / "stage-b-plan.json")
            # A previous plan can be reused only with exact explicit inputs.
            if configuration.exists():
                if json.loads(configuration.read_text(encoding="utf-8")) != asdict(plan):
                    raise IsolationError("different dedicated load plan")
            else:
                with configuration.open("x", encoding="utf-8") as file:
                    json.dump(asdict(plan), file)
            name = uuid4().hex + ".json"
            result_file = paths.inside(paths.logs / name)
            outcome = "start_failed"
            native_exit = None
            try:
                # Retain both wrappers BEFORE their constructors/start calls.
                self.job = DiagnosticJob.__new__(DiagnosticJob)
                self.job.__init__()
                self.process = subprocess.Popen.__new__(subprocess.Popen)
                self.process.__init__([plan.python, "-I", "-B", "-S",
                    str(Path(__file__).with_name("stage_b_child.py")), str(configuration), name, scenario],
                    cwd=paths.cwd, env=environment, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=0x00000004 | subprocess.CREATE_NO_WINDOW)  # CREATE_SUSPENDED
                self.job.assign_and_resume(self.process)
                outcome = "failed"
                if _after_start is not None:
                    _after_start(self)
                deadline = time.monotonic() + timeout
                while self.process.poll() is None:
                    if self._shutdown.is_set():
                        outcome = "shutdown"
                        break
                    if time.monotonic() >= deadline:
                        outcome = "timeout"
                        break
                    time.sleep(0.02)
                else:
                    native_exit = self.process.wait()
                    outcome = "ok" if native_exit == 0 else "failed" if native_exit == 1 else "abnormal"
            except Exception:
                pass  # Body-free typed outcome only; no raw exception/stdout/stderr log.
            finally:
                process = self.process
                self._cleanup_owned()  # Failure retains exact slots; reentry stays closed.
                if process is not None and getattr(process, "_child_created", False):
                    native_exit = process.returncode
            report = dict(status=outcome, native_exit=native_exit, physical_return=True,
                          watermark="disabled", real_model_load=False, synthetic=plan.synthetic,
                          silentcipher_checkpoint_loaded=False, child_report=False,
                          pid=getattr(process, "pid", None), job_active_after=0,
                          windows_exit_hex=None if native_exit is None else f"0x{native_exit & 0xffffffff:08X}")
            if result_file.exists():
                child = json.loads(result_file.read_text(encoding="utf-8"))
                expected = dict(status="ok", watermark="disabled", silentcipher_checkpoint_loaded=False,
                    real_model_load=False, synthetic=plan.synthetic, loaded=list(STAGES), closed=list(reversed(STAGES)),
                    offline_files=6)
                report["child_report"] = child == expected
            if outcome == "ok" and not report["child_report"]:
                report["status"] = "failed"
            return report
        finally:
            self._lock.release()
