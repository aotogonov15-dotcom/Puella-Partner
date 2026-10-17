"""非機密の観測のみ。判定、timeout、assertion、ownerの進捗を変更しない。"""

import ctypes
from ctypes import wintypes as w
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time

import pytest


_EMERGENCY_ASSERTIONS = {"ER_NORMAL_SAFE_QUIT": "safe_quit",
                         "ER_NORMAL_OWNER_THREAD_CLEANUP": "owner_thread_cleanup",
                         "ER_NORMAL_EMPTY_CHECKPOINT": "empty_checkpoint"}
_EMERGENCY_BOOLEANS = ("safe_quit", "owner_thread_cleanup", "empty_checkpoint", "quit_called",
                       "qt_disposed", "storage_physically_closed", "emergency_settled")


def _emergency_fields(value):
    if type(value) is not dict:
        return {}
    fields = {key: value[key] for key in _EMERGENCY_BOOLEANS if type(value.get(key)) is bool}
    fields.update((key, value[key]) for key in ("destroyed_count", "destroyed_off_owner_count")
                  if type(value.get(key)) is int)
    return fields


class Observer:
    def __init__(self, output, *, native=True, redact_failures=False):
        self.file = (output / "test-events.jsonl").open("x", encoding="utf-8")
        self.output = output
        self.node = None
        self.errors = 0
        self.originals = []
        self.lock = threading.RLock()
        self.job_sequence = 0
        self.thread_jobs = {}
        self.native = native
        self.redact_failures = redact_failures
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.GetProcessId.argtypes, self.kernel.GetProcessId.restype = [w.HANDLE], w.DWORD
        self.kernel.GetProcessTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4
        self.kernel.GetProcessTimes.restype = w.BOOL
        self.kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
        self.kernel.WaitForSingleObject.restype = w.DWORD

    def emit(self, operation, **fields):
        try:
            row = json.dumps(dict(operation=operation, ns=time.monotonic_ns(), thread=threading.get_ident(),
                observer_pid=os.getpid(), node=self.node, **fields)) + "\n"
            with self.lock:
                self.file.write(row)
                self.file.flush()
        except BaseException:
            self.errors += 1  # Observations never replace an original exception.

    def identity(self, handle):
        try:
            value = getattr(handle, "value", handle)
            pid = self.kernel.GetProcessId(value)
            times = [w.FILETIME() for _ in range(4)]
            if pid and self.kernel.GetProcessTimes(value, *(ctypes.byref(t) for t in times)):
                return dict(pid=pid, creation=(times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
        except BaseException:
            pass  # Unknown identity is recorded as unknown, never as process absence.
        return dict(pid=None, creation=None)

    def replace(self, target, name, replacement):
        self.originals.append((target, name, getattr(target, name)))
        setattr(target, name, replacement)

    def _instrument_kernel(self, kernel, job_key):
        for name in ("WaitForSingleObject", "WaitForDebugEvent", "ContinueDebugEvent",
                     "TerminateJobObject", "TerminateProcess", "QueryInformationJobObject"):
            original = getattr(kernel, name)
            def call(*args, _name=name, _original=original):
                incoming_error = ctypes.get_last_error()
                self.thread_jobs[threading.get_ident()] = job_key
                fields = dict(job=job_key)
                if _name in {"WaitForSingleObject", "TerminateProcess"}:
                    fields.update(self.identity(args[0]))
                self.emit(_name + "_before", **fields)
                ctypes.set_last_error(incoming_error)
                result = None
                try:
                    result = _original(*args)
                    return result
                finally:
                    saved_error = ctypes.get_last_error()
                    try:
                        fields.update(raw_result=result, winerror=saved_error)
                        if _name == "WaitForSingleObject":
                            fields["timeout_ms"] = args[1]
                        elif _name == "WaitForDebugEvent" and result:
                            event = args[0]._obj
                            fields.update(debug_code=event.code, pid=event.pid, tid=event.tid)
                        elif _name == "ContinueDebugEvent":
                            fields.update(pid=args[0], tid=args[1], continue_status=args[2])
                        elif _name == "QueryInformationJobObject" and result and args[1] == 1:
                            count = args[2]._obj
                            fields.update(active=count.active, total=count.total, terminated=count.terminated)
                        self.emit(_name + "_after", **fields)
                    except BaseException:
                        self.errors += 1
                    finally:
                        ctypes.set_last_error(saved_error)
            # Each Job owns its WinDLL instance. No shared native contract change.
            setattr(kernel, name, call)

    def pytest_sessionstart(self, session):
        if not self.native:
            return  # Node/failure/probe observations only; no Popen/Win32/owner wrapping.
        from app.smoke.stage_b_process import DiagnosticJob, FakeLoadRun
        from app.smoke.stage_c import _Pipes, _Stopped
        initialize = DiagnosticJob.__init__
        def init(job):
            initialize(job)
            self.job_sequence += 1
            job._verification_job_key = self.job_sequence
            self.thread_jobs[threading.get_ident()] = self.job_sequence
            self._instrument_kernel(job.kernel, self.job_sequence)
        self.replace(DiagnosticJob, "__init__", init)
        read = _Pipes.read
        def pipe_read(pipes, name):
            previous = pipes.eof[name]
            result = read(pipes, name)
            if pipes.eof[name] and not previous:
                self.emit("pipe_eof", stream=name)
            return result
        self.replace(_Pipes, "read", pipe_read)
        stopped = _Stopped.__init__
        def stop(error, status):
            self.emit("worker_stop_decision", reason=status if status in
                      {"timeout", "cancelled", "pipe_eof", "worker_exit"} else "UNKNOWN",
                      job=self.thread_jobs.get(threading.get_ident()))
            stopped(error, status)
        self.replace(_Stopped, "__init__", stop)
        cleanup = FakeLoadRun._cleanup_owned
        def owned_cleanup(owner):
            job = getattr(owner.job, "_verification_job_key", None)
            self.emit("owned_cleanup_before", job=job)
            try:
                return cleanup(owner)
            finally:
                self.emit("owned_cleanup_after", job_retained=owner.job is not None,
                          process_retained=owner.process is not None, job=job)
        self.replace(FakeLoadRun, "_cleanup_owned", owned_cleanup)
        for name in ("wait", "communicate"):
            original = getattr(subprocess.Popen, name)
            def public(process, *args, _name=name, _original=original, **kwargs):
                incoming_error = ctypes.get_last_error()
                identity = self.identity(process._handle)
                self.emit("public_" + _name + "_before", **identity)
                ctypes.set_last_error(incoming_error)
                returned = False
                try:
                    result = _original(process, *args, **kwargs)
                    returned = True
                    return result
                finally:
                    saved_error = ctypes.get_last_error()
                    try:
                        raw = self.kernel.WaitForSingleObject(int(process._handle), 0)
                        self.emit("public_" + _name + "_after", returned=returned,
                                  raw_wait=raw, returncode=process.returncode, **identity)
                    except BaseException:
                        self.errors += 1
                    finally:
                        ctypes.set_last_error(saved_error)
            self.replace(subprocess.Popen, name, public)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item):
        module = item.module
        if (item.originalname or item.name) != "test_normal_close_waits_file_worker_and_qt_owner_cleanup" or module.__name__ != "test_emergency_recovery":
            yield
            return
        original = module.probe
        def observed(*args, **kwargs):
            out = original(*args, **kwargs)
            self.emit("emergency_probe_return", **_emergency_fields(out))
            return out
        module.probe = observed
        try:
            yield
        finally:
            module.probe = original

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        result = yield
        report = result.get_result()
        if call.excinfo is not None and report.failed:
            try:
                error = call.excinfo.value
                frames = list(call.excinfo.traceback)
                site = frames[-1]
                # Code identity only: never persist absolute paths or exception text.
                name = Path(str(site.path)).name
                source = name if re.fullmatch(r"[A-Za-z0-9_]+\.py", name) else "UNKNOWN"
                fields = dict(exception_type=type(error).__name__, source=source, line=site.lineno + 1)
                args = error.args
                tag = args[0].partition("\n")[0] if len(args) == 1 and type(args[0]) is str else None
                fields["assertion"] = tag if tag in _EMERGENCY_ASSERTIONS else "UNKNOWN"
                for frame in frames:
                    if Path(str(frame.path)).name == "test_emergency_recovery.py":
                        fields.update(_emergency_fields(frame.frame.f_locals.get("out")))
                if fields["assertion"] != "UNKNOWN":
                    fields.update(expected=True, actual=fields.get(_EMERGENCY_ASSERTIONS[tag]))
                self.emit("test_failure", **fields)
            except BaseException:
                self.errors += 1
            if self.redact_failures:
                # Diagnostic-only mode preserves the failed verdict and call.excinfo.
                # Prevent pytest/JUnit from serializing raw locals, paths or bodies.
                report.longrepr = "Verification failure; fixed fields in test-events.jsonl"
                report.sections = []

    def pytest_runtest_logstart(self, nodeid, location):
        self.node = hashlib.sha256(nodeid.encode("utf-8")).hexdigest()
        # Never persist parameter IDs or absolute filenames.
        function = nodeid.split("::")[-1].split("[", 1)[0]
        self.emit("test_start", function=function if re.fullmatch(r"[A-Za-z0-9_]+", function) else "UNKNOWN")

    def pytest_runtest_logreport(self, report):
        self.emit("test_phase_end", phase=report.when, outcome=report.outcome)

    def pytest_runtest_logfinish(self, nodeid, location):
        self.emit("test_end")
        self.node = None

    def finish(self):
        for target, name, original in reversed(self.originals):
            setattr(target, name, original)
        self.emit("observer_finish", errors=self.errors)
        self.file.close()
        (self.output / "observer.json").write_text(json.dumps(dict(errors=self.errors)), encoding="utf-8")
