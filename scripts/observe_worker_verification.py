"""検証専用non-debug Job。停止判断までfile/pipe IOを行わず、既存test timeoutを維持。"""

import argparse
import ctypes
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from app.smoke.stage_b_process import _Accounting, _Extended, _ProcessInfo, _StartupInfo


class VerificationHost:
    """外側containmentのみ。test内のexact descendant receiptを代替しない。"""

    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("Windows verification Job required")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([w.LPVOID, w.LPCWSTR], w.HANDLE),
            "SetInformationJobObject": ([w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD], w.BOOL),
            "AssignProcessToJobObject": ([w.HANDLE, w.HANDLE], w.BOOL),
            "CreateProcessW": ([w.LPCWSTR, w.LPWSTR, w.LPVOID, w.LPVOID, w.BOOL, w.DWORD,
                w.LPVOID, w.LPCWSTR, ctypes.POINTER(_StartupInfo), ctypes.POINTER(_ProcessInfo)], w.BOOL),
            "ResumeThread": ([w.HANDLE], w.DWORD),
            "WaitForSingleObject": ([w.HANDLE, w.DWORD], w.DWORD),
            "QueryInformationJobObject": ([w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID], w.BOOL),
            "TerminateJobObject": ([w.HANDLE, w.UINT], w.BOOL),
            "TerminateProcess": ([w.HANDLE, w.UINT], w.BOOL),
            "GetExitCodeProcess": ([w.HANDLE, ctypes.POINTER(w.DWORD)], w.BOOL),
            "GetProcessTimes": ([w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4, w.BOOL),
            "CloseHandle": ([w.HANDLE], w.BOOL),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = args, result
        self.info = _ProcessInfo()
        self.job = None
        self.assigned = False
        self.events = []
        self.returned = False
        self.identity = {}
        self.observation_errors = 0
        self._settle_deadline = None

    def call(self, operation, *args, **fields):
        # Append BEFORE call, complete AFTER. No diagnostic formatting/file IO
        # can delay timeout detection or termination. 1200 s / 100 ms < 20000 rows.
        event = self.note(operation, **fields)
        result = getattr(self.kernel, operation)(*args)
        try:
            event.update(after_ns=time.monotonic_ns(), raw_result=result)
            if not result or operation == "WaitForSingleObject" and result == 0xffffffff:
                event["winerror"] = ctypes.get_last_error()
        except BaseException:
            self.observation_errors += 1
        return result

    def note(self, operation, **fields):
        try:
            event = dict(operation=operation, before_ns=time.monotonic_ns(), **self.identity, **fields)
            self.events.append(event)
            return event
        except BaseException:
            self.observation_errors += 1
            return None

    def accounting(self):
        value = _Accounting()
        if not self.call("QueryInformationJobObject", self.job, 1, ctypes.byref(value),
                         ctypes.sizeof(value), None):
            raise RuntimeError("verification Job accounting unknown")
        try:
            self.events[-1].update(active=value.active, total=value.total, terminated=value.terminated)
        except BaseException:
            self.observation_errors += 1
        return value

    def wait(self, milliseconds):
        raw = self.call("WaitForSingleObject", self.info.process, milliseconds, timeout_ms=milliseconds)
        if raw not in (0, 258):
            raise RuntimeError("verification root wait unknown")
        return raw

    def terminate(self):
        operation = "TerminateJobObject" if self.assigned else "TerminateProcess"
        target = self.job if self.assigned else self.info.process
        if not self.call(operation, target, 124):
            raise RuntimeError("verification termination unknown")

    def settle(self):
        if self._settle_deadline is None:
            self._settle_deadline = time.monotonic() + 10
        deadline = self._settle_deadline
        while True:
            count = self.accounting()
            raw = self.wait(0)
            if count.active == 0 and raw == 0:
                self.returned = True
                self.note("public_post_wait", after_ns=time.monotonic_ns(), raw_result=raw)
                return count
            if time.monotonic() >= deadline:
                raise RuntimeError("verification physical return pending")
            if raw == 258:
                self.wait(20)
            else:
                time.sleep(.02)

    def run(self, command, cwd, environment, *, timeout=1200):
        started = time.monotonic_ns()
        status, code, error = "start_failed", None, None
        count = None
        try:
            self.job = self.call("CreateJobObjectW", None, None)
            if not self.job:
                raise RuntimeError("verification Job unavailable")
            limits = _Extended()
            limits.basic.flags = 0x2000
            if not self.call("SetInformationJobObject", self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise RuntimeError("verification Job configuration failed")
            startup = _StartupInfo()
            startup.cb = ctypes.sizeof(startup)
            block = ctypes.create_unicode_buffer("\0".join(f"{k}={v}" for k, v in sorted(environment.items())) + "\0\0")
            line = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
            if not self.call("CreateProcessW", str(command[0]), line, None, None, False,
                             0x4 | 0x08000000 | 0x400, block, str(cwd),
                             ctypes.byref(startup), ctypes.byref(self.info)):
                raise RuntimeError("verification process unavailable")
            times = [w.FILETIME() for _ in range(4)]
            if not self.call("GetProcessTimes", self.info.process, *(ctypes.byref(t) for t in times)):
                raise RuntimeError("verification process identity unknown")
            self.identity = dict(pid=self.info.pid,
                creation=(times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
            if not self.call("AssignProcessToJobObject", self.job, self.info.process):
                raise RuntimeError("verification Job assignment failed")
            self.assigned = True
            if self.call("ResumeThread", self.info.thread) == 0xffffffff:
                raise RuntimeError("verification resume failed")
            deadline = started + int(timeout * 1_000_000_000)
            next_accounting = started
            status = "running"
            while True:
                now = time.monotonic_ns()
                if now >= deadline:
                    status = "timeout"
                    self.note("stop_decision", decision_ns=now, deadline_ns=deadline, reason=status)
                    self.terminate()
                    break
                if self.wait(min(100, max(1, (deadline - now) // 1_000_000))) == 0:
                    status = "exited"
                    break
                if now >= next_accounting:
                    self.accounting()
                    next_accounting = now + 1_000_000_000
            count = self.accounting()
            self._settle_deadline = time.monotonic() + 10
            if status == "exited" and count.active:
                # Job accounting can lag the signaled outer venv redirector.
                # Reobserve at the existing 100 ms polling cadence, within the
                # same 10 s cleanup budget, before classifying a live descendant.
                event = self.note("accounting_settlement_wait")
                time.sleep(.1)
                if event is not None:
                    event["after_ns"] = time.monotonic_ns()
                count = self.accounting()
            if status == "exited" and count.active:
                status = "residual_processes"
                self.note("stop_decision", reason=status)
                self.terminate()
            count = self.settle()
            value = w.DWORD()
            if not self.call("GetExitCodeProcess", self.info.process, ctypes.byref(value)):
                raise RuntimeError("verification exit code unknown")
            code = value.value
        except BaseException as failure:
            error = failure  # No exception text, paths or locals in observations.
        finally:
            if self.info.process and not self.returned:
                try:
                    self.terminate()
                    count = self.settle()
                except BaseException as failure:
                    error = error or failure
            # KILL_ON_JOB_CLOSE remains a last-resort containment action, never
            # converted into an observed physical-return receipt.
            for handle in (self.info.thread, self.info.process, self.job):
                if handle and not self.call("CloseHandle", handle):
                    error = error or RuntimeError("verification handle cleanup unknown")
        ended = time.monotonic_ns()
        return dict(status=status, host_error=error is not None, observation_errors=self.observation_errors, exit_code=code,
                    return_scope='root-handle-and-job-active-zero', member_identity_coverage='root-only',
                    physical_return=self.returned, job_active=None if count is None else count.active,
                    job_total=None if count is None else count.total, started_ns=started, ended_ns=ended,
                    threshold_seconds=timeout, seconds=(ended-started)/1_000_000_000,
                    **self.identity)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("tests", nargs="+")
    args = parser.parse_args()
    if not args.label.replace("-", "").isalnum():
        parser.error("invalid verification label")
    repo = Path(__file__).resolve().parents[1]
    root = Path(args.root)
    if not root.is_absolute() or root.exists():
        parser.error("a new absolute dedicated root is required")
    out = repo / "outputs" / "stage-c-p2-correction" / args.label
    out.mkdir()
    environment = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "PATH", "USERPROFILE", "HOME",
        "LOCALAPPDATA", "APPDATA", "TEMP", "TMP") if k in os.environ}
    environment.update(PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        QT_QPA_PLATFORM="offscreen", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1", CUDA_VISIBLE_DEVICES="")
    host = VerificationHost()
    report = host.run([sys.executable, "-B", str(repo / "tests" / "worker_verification_entry.py"),
                       str(root), str(out), *args.tests], repo, environment)
    # Only after stop/return/handle cleanup: diagnostic IO cannot postpone stop.
    with (out / "host-events.jsonl").open("x", encoding="utf-8") as file:
        for event in host.events:
            file.write(json.dumps(event) + "\n")
    (out / "host.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report))
    return 0 if (report["status"] == "exited" and report["exit_code"] == 0 and report["physical_return"]
                 and not report["host_error"] and not report["observation_errors"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
