"""診断とTtsService内部で共用するnative primitive。FakeLoadRun自体は独立CLI owner。"""

from dataclasses import asdict, dataclass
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
from app.smoke.stage_b_diagnostics import DIAGNOSTICS_VERSION, valid_diagnostics
from app.smoke.native_release import CleanupPending, Stop, capture_release, release_slot, release_many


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


class _ExceptionRecord(ctypes.Structure):
    _fields_ = [("code", w.DWORD), ("flags", w.DWORD), ("record", w.LPVOID),
               ("address", w.LPVOID), ("count", w.DWORD), ("parameters", ctypes.c_size_t * 15)]


class _ExceptionInfo(ctypes.Structure):
    _fields_ = [("record", _ExceptionRecord), ("first_chance", w.DWORD)]


class _CreateInfo(ctypes.Structure):
    _fields_ = [("file", w.HANDLE), ("process", w.HANDLE), ("thread", w.HANDLE),
               ("base", w.LPVOID), ("offset", w.DWORD), ("size", w.DWORD),
               ("local", w.LPVOID), ("start", w.LPVOID), ("image", w.LPVOID), ("unicode", w.WORD)]


class _LoadDllInfo(ctypes.Structure):
    _fields_ = [("file", w.HANDLE), ("base", w.LPVOID), ("offset", w.DWORD),
               ("size", w.DWORD), ("image", w.LPVOID), ("unicode", w.WORD)]


class _DebugUnion(ctypes.Union):
    _fields_ = [("create", _CreateInfo), ("exception", _ExceptionInfo), ("file", w.HANDLE),
                ("exit_code", w.DWORD), ("load", _LoadDllInfo), ("unload_base", w.LPVOID)]


class _DebugEvent(ctypes.Structure):
    _fields_ = [("code", w.DWORD), ("pid", w.DWORD), ("tid", w.DWORD), ("data", _DebugUnion)]


class _ProcessRecord:
    def __init__(self, pid):
        self.pid = pid
        # Output storage belongs to the owner BEFORE DuplicateHandle is called.
        self.handle = w.HANDLE()
        self.created = w.FILETIME()
        self.identity_known = False
        self.initial_breakpoint = False
        self.exit_seen = False
        self.exit_code = None
        self.second_chance = set()


class _ProcessInfo(ctypes.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


class _StartupInfo(ctypes.Structure):
    _fields_ = [("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR)]
    _fields_ += [(name, w.DWORD) for name in ("x", "y", "width", "height", "columns", "rows", "fill", "flags")]
    _fields_ += [("show", w.WORD), ("reserved_size", w.WORD), ("reserved_data", w.LPVOID)]
    _fields_ += [(name, w.HANDLE) for name in ("stdin", "stdout", "stderr")]


class _StartupEx(ctypes.Structure):
    _fields_ = [("info", _StartupInfo), ("attributes", w.LPVOID)]


class _DiagnosticProcess:
    """FakeLoadRunの資源slot。CreateProcessの出力をOS呼出し前に保持する。"""
    def __init__(self, kernel):
        self.kernel = kernel
        self.info = _ProcessInfo()
        self.returncode = None
        self._stdio = None
        self._attributes = None
        self._attributes_initialized = False
        self._termination_requested = False
        self.stop_operation = Stop()
        self._releases = {}

    @property
    def _child_created(self):
        return bool(self.info.process)

    @property
    def _handle(self):
        return self.info.process

    @property
    def pid(self):
        return self.info.pid or None

    def start(self, args, cwd, environment, *, stdio_handles=None, before_create=None):
        import msvcrt
        startup = _StartupEx()
        startup.info.cb = ctypes.sizeof(startup)
        startup.info.flags = 0x100  # STARTF_USESTDHANDLES, all three go to private NUL.
        if stdio_handles is None:
            self._stdio = open(os.devnull, 'r+b', buffering=0)
            handle = msvcrt.get_osfhandle(self._stdio.fileno())
            os.set_handle_inheritable(handle, True)
            stdio_handles = (handle, handle, handle)
        startup.info.stdin, startup.info.stdout, startup.info.stderr = stdio_handles
        size = ctypes.c_size_t()
        self.kernel.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        self._attributes = ctypes.create_string_buffer(size.value)
        if not self.kernel.InitializeProcThreadAttributeList(self._attributes, 1, 0, ctypes.byref(size)):
            raise IsolationError("diagnostic handle list unavailable")
        self._attributes_initialized = True
        inherited = (w.HANDLE * len(set(stdio_handles)))(*dict.fromkeys(stdio_handles))
        if not self.kernel.UpdateProcThreadAttribute(self._attributes, 0, 0x20002,
                ctypes.byref(inherited), ctypes.sizeof(inherited), None, None):
            raise IsolationError("diagnostic handle inheritance refused")
        startup.attributes = ctypes.cast(self._attributes, w.LPVOID)
        command = ctypes.create_unicode_buffer(subprocess.list2cmdline(args))
        env = ctypes.create_unicode_buffer('\0'.join(f'{k}={v}' for k, v in sorted(environment.items())) + '\0\0')
        # SUSPENDED + DEBUG_PROCESS + NO_WINDOW + UNICODE_ENVIRONMENT + EXTENDED_STARTUPINFO.
        # No Python tuple/local handoff between OS creation and owner registration.
        if before_create is not None and not before_create():
            raise IsolationError('diagnostic creation no longer admitted')
        if not self.kernel.CreateProcessW(str(args[0]), command, None, None, True,
                0x4 | 0x1 | 0x08000000 | 0x400 | 0x80000, env, str(cwd),
                ctypes.byref(startup), ctypes.byref(self.info)):
            raise IsolationError("diagnostic creation failed")
        self.close_auxiliary()

    _guarded_start_code = start.__code__

    def close_auxiliary(self):
        if self._attributes_initialized:
            self.kernel.DeleteProcThreadAttributeList(self._attributes)
            self._attributes_initialized = False
        self._attributes = None
        if self._stdio is not None:
            self._stdio.close()
            self._stdio = None

    def poll(self):
        result = self.kernel.WaitForSingleObject(self._handle, 0)
        if result == 258:
            return None
        if result != 0:
            raise IsolationError("diagnostic direct handle wait unknown")
        code = w.DWORD()
        if not self.kernel.GetExitCodeProcess(self._handle, ctypes.byref(code)):
            raise IsolationError("diagnostic exit code unknown")
        self.returncode = code.value
        return self.returncode

    def kill(self):
        # accounting/exit-code取得は独立停止の前提ではない。
        if self.returncode is None:
            self.stop_operation.run(self.kernel.TerminateProcess, self._handle)
            self._termination_requested = self.stop_operation.state == "succeeded"

    def wait(self, timeout=0):
        if self.poll() is None:
            raise IsolationError("diagnostic direct physical return pending")
        return self.returncode

    def close(self):
        self.close_auxiliary()
        release_many(lambda name=name: release_slot(self._releases, name, self.info, name,
                     self.kernel.CloseHandle) for name in ('thread', 'process'))


class DiagnosticJob:
    def __init__(self, *, image_observer=None, checkpoint_observer=None):
        if os.name != "nt":
            raise IsolationError("Windows diagnostic Job required")
        self.handle = None
        self.records = {}
        self._event = None
        self._event_processed = False
        self._image_observer = image_observer
        self._image_observed = False
        self._checkpoint_observer = checkpoint_observer
        self._checkpoint_attempted = False
        self._checkpoint_accepted = False
        self.return_snapshot = None
        self.last_accounting = None  # cached observation, never a return receipt
        self._continue_status = 0x00010002
        self._thread = threading.get_ident()
        self.verified = False
        self.captured_exceptions = None
        self.assigned = False
        self.stop_operation = Stop()
        self._releases = {}
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, w.LPCWSTR], w.HANDLE),
            "SetInformationJobObject": ([w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD], w.BOOL),
            "AssignProcessToJobObject": ([w.HANDLE, w.HANDLE], w.BOOL),
            "QueryInformationJobObject": ([w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p], w.BOOL),
            "TerminateJobObject": ([w.HANDLE, w.UINT], w.BOOL),
            "CloseHandle": ([w.HANDLE], w.BOOL),
            "WaitForSingleObject": ([w.HANDLE, w.DWORD], w.DWORD),
            "WaitForDebugEvent": ([ctypes.POINTER(_DebugEvent), w.DWORD], w.BOOL),
            "ContinueDebugEvent": ([w.DWORD, w.DWORD, w.DWORD], w.BOOL),
            "GetCurrentProcess": ([], w.HANDLE),
            "DuplicateHandle": ([w.HANDLE, w.HANDLE, w.HANDLE, ctypes.POINTER(w.HANDLE), w.DWORD, w.BOOL, w.DWORD], w.BOOL),
            "GetProcessTimes": ([w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4, w.BOOL),
            "IsProcessInJob": ([w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)], w.BOOL),
            "CreateProcessW": ([w.LPCWSTR, w.LPWSTR, w.LPVOID, w.LPVOID, w.BOOL, w.DWORD,
                w.LPVOID, w.LPCWSTR, ctypes.POINTER(_StartupEx), ctypes.POINTER(_ProcessInfo)], w.BOOL),
            "InitializeProcThreadAttributeList": ([w.LPVOID, w.DWORD, w.DWORD, ctypes.POINTER(ctypes.c_size_t)], w.BOOL),
            "UpdateProcThreadAttribute": ([w.LPVOID, w.DWORD, ctypes.c_size_t, w.LPVOID, ctypes.c_size_t, w.LPVOID, w.LPVOID], w.BOOL),
            "DeleteProcThreadAttributeList": ([w.LPVOID], None),
            "ResumeThread": ([w.HANDLE], w.DWORD),
            "TerminateProcess": ([w.HANDLE, w.UINT], w.BOOL),
            "GetExitCodeProcess": ([w.HANDLE, ctypes.POINTER(w.DWORD)], w.BOOL),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = args, result
        capture_release(self.kernel)
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise IsolationError("diagnostic Job unavailable")
        limits = _Extended()
        limits.basic.flags = 0x2000  # KILL_ON_JOB_CLOSE, diagnostic process tree only.
        if not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            # 部分構築ownerが取得済みhandleを保持する。二次closeは外側cleanupへ。
            raise IsolationError("diagnostic Job configuration failed")

    def assign_and_resume(self, process):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise IsolationError("diagnostic Job assignment failed")
        self.assigned = True
        if self.kernel.ResumeThread(process.info.thread) == 0xffffffff:
            raise IsolationError("diagnostic process resume failed")

    def accounting(self):
        value = _Accounting()
        if not self.kernel.QueryInformationJobObject(self.handle, 1, ctypes.byref(value), ctypes.sizeof(value), None):
            raise IsolationError("diagnostic process return unknown")
        self.last_accounting = (value.total, value.active, value.terminated)
        return value

    def active(self):
        return self.accounting().active

    def pump(self, timeout=0):
        """Creation event blocks user entry: retain exact handle before Continue.

        Debug event handles are OS-owned and close on EXIT/Continue. Our duplicate
        stays open through kernel shutdown. No PID-based reopen/absence inference.
        This CLI's creating thread alone may service this diagnostic debug tree.
        """
        if threading.get_ident() != self._thread:
            raise IsolationError("diagnostic cleanup requires creating thread")
        if self._event is None:
            self._event = _DebugEvent()
            self._event_processed = False
            self._image_observed = False
            self._checkpoint_attempted = False
            self._checkpoint_accepted = False
            if not self.kernel.WaitForDebugEvent(ctypes.byref(self._event), timeout):
                self._event = None
                if ctypes.get_last_error() == 121:  # ERROR_SEM_TIMEOUT, no event.
                    return False
                raise IsolationError("diagnostic event observation unknown")
        event = self._event
        if (not self._image_observed and self._image_observer is not None
                and event.code in (3, 6, 7)):
            # Borrow only; the existing event owner still closes file HANDLEs.
            # Latch BEFORE callback. On failure keep this event pending, so the
            # caller can terminate before cleanup continues it. Never re-observe.
            self._image_observed = True
            self._image_observer(event)
        if not self._event_processed:
            if event.code == 3:  # CREATE_PROCESS_DEBUG_EVENT
                record = self.records.setdefault(event.pid, _ProcessRecord(event.pid))
                if not record.handle.value:
                    current = self.kernel.GetCurrentProcess()
                    if not self.kernel.DuplicateHandle(current, event.data.create.process, current,
                            ctypes.byref(record.handle), 0, False, 2):  # DUPLICATE_SAME_ACCESS
                        raise IsolationError("diagnostic exact handle pending")
                if not record.identity_known:
                    exit_time, kernel_time, user_time = w.FILETIME(), w.FILETIME(), w.FILETIME()
                    if not self.kernel.GetProcessTimes(record.handle, ctypes.byref(record.created),
                            ctypes.byref(exit_time), ctypes.byref(kernel_time), ctypes.byref(user_time)):
                        raise IsolationError("diagnostic process identity unknown")
                    record.identity_known = True
                if self.assigned:
                    member = w.BOOL()
                    if not self.kernel.IsProcessInJob(record.handle, self.handle, ctypes.byref(member)) or not member:
                        raise IsolationError("diagnostic descendant membership unknown")
                if event.data.create.file:
                    release_slot(self._releases, "image", event.data.create, "file", self.kernel.CloseHandle)
            elif event.code == 6 and event.data.file:  # LOAD_DLL_DEBUG_EVENT
                release_slot(self._releases, "image", event.data, "file", self.kernel.CloseHandle)
            elif event.code == 5:  # EXIT_PROCESS is logical; duplicate may still WAIT_TIMEOUT.
                self.records[event.pid].exit_seen = True
                self.records[event.pid].exit_code = event.data.exit_code
            self._continue_status = 0x00010002  # DBG_CONTINUE
            if event.code == 1:
                record = self.records[event.pid]
                code = event.data.exception.record.code
                if not event.data.exception.first_chance:
                    record.second_chance.add(code)
                if (event.data.exception.first_chance and code == 0x80000003
                        and not record.initial_breakpoint):
                    record.initial_breakpoint = True
                else:
                    self._continue_status = 0x80010001  # DBG_EXCEPTION_NOT_HANDLED
                    if (event.data.exception.first_chance and code == 0x80000003
                            and self._checkpoint_observer is not None):
                        # A deliberate helper checkpoint, AFTER the OS initial
                        # breakpoint. Failure stays pending until owner cleanup.
                        if not self._checkpoint_attempted:
                            self._checkpoint_attempted = True
                            self._checkpoint_observer(event)
                            self._checkpoint_accepted = True
                        if self._checkpoint_accepted:
                            self._continue_status = 0x00010002
            self._event_processed = True
        if not self.kernel.ContinueDebugEvent(event.pid, event.tid, self._continue_status):
            raise IsolationError("diagnostic event continuation pending")
        self._event = None
        self._releases.pop("image", None)  # Continue成功後だけ次のdebug eventへ。
        return True

    def single_process_snapshot(self, process):
        """Live facts at a creator-thread debug stop, not a future invariant."""
        if (threading.get_ident() != self._thread or self._event is None
                or self._event.pid != process.pid or self._event.tid != process.info.tid
                or not self.assigned or set(self.records) != {process.pid}):
            raise IsolationError('single diagnostic process identity unknown')
        record = self.records[process.pid]
        count = self.accounting()
        member = w.BOOL()
        if (count.total != 1 or count.active != 1 or not record.identity_known
                or record.exit_seen or not self.kernel.IsProcessInJob(
                    record.handle, self.handle, ctypes.byref(member)) or not member
                or self.kernel.WaitForSingleObject(process._handle, 0) != 258
                or self.kernel.WaitForSingleObject(record.handle, 0) != 258):
            raise IsolationError('single diagnostic process membership unknown')
        times = [w.FILETIME() for _ in range(4)]
        if not self.kernel.GetProcessTimes(process._handle, *(ctypes.byref(t) for t in times)):
            raise IsolationError('direct diagnostic identity unknown')
        created = (record.created.dwHighDateTime << 32) | record.created.dwLowDateTime
        if created <= 0 or created != (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime:
            raise IsolationError('direct diagnostic identity conflict')
        return dict(pid=process.pid, creation=created, tid=process.info.tid,
                    job_total=count.total, job_active=count.active, member=True,
                    direct_wait=258, duplicate_wait=258)

    def physical_return(self, process):
        """Job membership covers the tree; exact handles prove kernel return."""
        if threading.get_ident() != self._thread:
            raise IsolationError('diagnostic return requires creating thread')
        if self._event is not None:
            return False
        accounting = self.accounting()
        expected = len(self.records) if self.assigned else 0
        if accounting.active or accounting.total != expected:
            return False  # Missed/non-inherited debug child: fail closed, keep custody.
        if getattr(process, "_child_created", False):
            result = self.kernel.WaitForSingleObject(int(process._handle), 0)
            if result == 258:
                return False
            if result != 0:
                raise IsolationError("diagnostic direct handle wait unknown")
            if process.pid not in self.records:
                return False
        members = []
        for record in self.records.values():
            if not record.identity_known or not record.exit_seen:
                return False
            result = self.kernel.WaitForSingleObject(record.handle, 0)
            if result == 258:
                return False
            if result != 0:
                raise IsolationError("diagnostic descendant handle wait unknown")
            members.append(dict(pid=record.pid, creation=(record.created.dwHighDateTime << 32) |
                                record.created.dwLowDateTime, exit_event=record.exit_code, wait=result))
        # No active members can create new children; no external Job assignment is exposed.
        self.return_snapshot = dict(scope='debug-tree-exact-handles', job_total=accounting.total,
            job_active=accounting.active, direct_pid=process.pid if getattr(process, '_child_created', False) else None,
            direct_wait=0 if getattr(process, '_child_created', False) else None, members=members)
        self.verified = True
        return True

    def terminate(self):
        self.stop_operation.run(self.kernel.TerminateJobObject, self.handle)

    def exception_evidence(self):
        if not self.verified:
            raise IsolationError("diagnostic physical return unconfirmed")
        if self.captured_exceptions is not None:
            return self.captured_exceptions
        evidence = []
        for record in self.records.values():
            if record.exit_code in record.second_chance:
                code = w.DWORD()
                if not self.kernel.GetExitCodeProcess(record.handle, ctypes.byref(code)):
                    raise IsolationError("diagnostic native exception evidence pending")
                if code.value != record.exit_code:
                    raise IsolationError("diagnostic native exception evidence conflict")
                evidence.append((record.pid, (record.created.dwHighDateTime << 32) |
                                 record.created.dwLowDateTime, code.value))
        # None is acquisition pending; () is a successfully captured empty snapshot.
        self.captured_exceptions = tuple(evidence)
        return self.captured_exceptions

    def close(self):
        if not self.handle and not self.records:
            return
        if not self.verified:
            raise IsolationError("diagnostic physical return unconfirmed")
        if self.captured_exceptions is None:
            self.exception_evidence()
        # 一つのclose不明が他の取得済みresourceの回収を妨げない。
        operations = self.__dict__.setdefault("_releases", {})
        actions = [lambda r=r: release_slot(operations, ("record", r.pid), r.handle,
                   "value", self.kernel.CloseHandle) for r in self.records.values()]
        actions.append(lambda: release_slot(operations, "job", self, "handle", self.kernel.CloseHandle))
        release_many(actions)


@dataclass(frozen=True)
class _CleanupFailure:
    first: Exception
    last: Exception
    attempts: int
    first_outcome: str
    last_outcome: str
    last_winerror: int | None


class FakeLoadRun:
    """既存診断owner（歴史的名称）。Fake/real共に同じexact帰還契約。同期CLI専用。"""
    def __init__(self):
        self.process = None
        self.job = None
        self._lock = threading.Lock()
        self._shutdown = threading.Event()
        self.returned_processes = ()
        self.returned_exceptions = ()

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
        created = process is not None and getattr(process, "_child_created", False)
        if created:
            if job is not None and getattr(job, "handle", None) and not job.assigned:
                member = w.BOOL()
                if not job.kernel.IsProcessInJob(process._handle, job.handle, ctypes.byref(member)):
                    raise IsolationError("diagnostic direct membership unknown")
                job.assigned = bool(member)
            if process.poll() is None:
                # Includes the suspended, not-yet-assigned start-failure case.
                process.kill()
        if job is not None and getattr(job, "handle", None):
            if not job.verified:
                if job.active():
                    job.terminate()
                deadline = time.monotonic() + 10
                while not job.physical_return(process):
                    if time.monotonic() >= deadline:
                        raise IsolationError("diagnostic physical_return=false; cleanup pending")
                    job.pump(20)
                self.returned_processes = tuple((r.pid, (r.created.dwHighDateTime << 32) |
                    r.created.dwLowDateTime) for r in job.records.values())
                self.returned_exceptions = job.exception_evidence()
            job.close()
        if created:
            process.wait(timeout=0)
            process.close()
        elif process is not None:
            process.close_auxiliary()
        self.process = self.job = None

    def run(self, plan, *, scenario="success", timeout=30, _after_start=None):
        if scenario not in {"success", "failure", "hang", "abnormal", "exit2", "native_exception"} or not 0 < timeout <= 120:
            raise IsolationError("invalid fake diagnostic options")
        plan.validate_selection()
        if plan.backend == "real" and scenario != "success":
            raise IsolationError("synthetic fault options require fake backend")
        if not self._lock.acquire(blocking=False):
            raise IsolationError("diagnostic already active")
        try:
            if self._shutdown.is_set() or self.process is not None or self.job is not None:
                raise IsolationError("diagnostic shutdown or cleanup pending")
            self.returned_processes = ()
            self.returned_exceptions = ()
            paths = plan.validate()
            environment = plan.environment(paths)
            configuration = paths.inside(paths.root / ("stage-b-real-plan.json" if plan.backend == "real" else "stage-b-plan.json"))
            # A previous plan can be reused only with exact explicit inputs.
            if configuration.exists():
                from app.smoke.stage_b import LoadPlan
                if asdict(LoadPlan(**json.loads(configuration.read_text(encoding="utf-8")))) != asdict(plan):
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
                self.process = _DiagnosticProcess(self.job.kernel)
                self.process.start([plan.python, "-I", "-B", "-S",
                    str(Path(__file__).with_name("stage_b_child.py")), str(configuration), name, scenario],
                    paths.cwd, environment)
                self.job.assign_and_resume(self.process)
                outcome = "failed"
                # Stage A's fixed venv redirector creates the actual Python child.
                # Service creation events before the observation hook can wait on it.
                deadline = time.monotonic() + timeout
                while len(self.job.records) < 2 and self.process.poll() is None:
                    self.job.pump(20)
                    if self._shutdown.is_set() or time.monotonic() >= deadline:
                        break
                if _after_start is not None:
                    _after_start(self)
                while self.process.poll() is None:
                    if self._shutdown.is_set():
                        outcome = "shutdown"
                        break
                    if time.monotonic() >= deadline:
                        outcome = "timeout"
                        break
                    self.job.pump(20)
                else:
                    native_exit = self.process.wait()
                    outcome = "ok" if native_exit == 0 else "failed" if native_exit == 1 else "abnormal"
            except Exception:
                pass  # Body-free typed outcome only; no raw exception/stdout/stderr log.
            finally:
                process = self.process
                self._cleanup_owned()  # Failure retains exact slots; reentry stays closed.
                if process is not None and process.returncode is not None:
                    native_exit = process.returncode
            report = dict(status=outcome, native_exit=native_exit, physical_return=True,
                          watermark="disabled", real_model_load=False if plan.backend == "fake" else "UNKNOWN", synthetic=plan.synthetic,
                          silentcipher_checkpoint_loaded=False, child_report=False,
                          pid=getattr(process, "pid", None), job_active_after=0,
                          verified_processes=len(self.returned_processes),
                          windows_exit_hex=None if native_exit is None else f"0x{native_exit & 0xffffffff:08X}")
            report.update(backend=plan.backend, failure_kind="UNKNOWN", native_exceptions=[
                dict(pid=pid, creation_time=created, code=f"0x{code:08X}")
                for pid, created, code in self.returned_exceptions])
            child = None
            if result_file.exists():
                try:
                    child = json.loads(result_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass  # An absent/unreadable witness never proves a cause.
                expected = dict(status="ok", watermark="disabled", silentcipher_checkpoint_loaded=False,
                    real_model_load=plan.backend == "real", synthetic=plan.synthetic,
                    loaded=list(STAGES), closed=list(reversed(STAGES)), offline_files=6,
                    failure_kind=None, measurements_valid=True, python_exit=0, run_id=name[:-5],
                    attempted=list(STAGES), failure_stage=None, cleanup_required=list(reversed(STAGES)),
                    cleanup_attempted=list(reversed(STAGES)), cleanup_failed=[], cleanup_status="complete",
                    scope_cleanup_status="complete", failure_diagnostics=dict(version=DIAGNOSTICS_VERSION, primary=None, cleanup=[]),
                    report_status=dict(record="primary", operation_status="ok"))
                report["child_report"] = child == expected and valid_child_report(
                    child, backend=plan.backend, synthetic=plan.synthetic, run_id=name[:-5])
                if report["child_report"]:
                    report["real_model_load"] = child["real_model_load"]
            report["failure_kind"] = classify_failure(outcome, native_exit, child, self.returned_exceptions,
                backend=plan.backend, synthetic=plan.synthetic, run_id=name[:-5])
            # 未完了checkpointも原因とcleanupの補助事実としてのみ保持する。
            # python_exit=NoneをOS帰還/成功の証拠へ変換しない。
            valid = valid_child_report(child, backend=plan.backend, synthetic=plan.synthetic, run_id=name[:-5])
            report["load_diagnostics"] = child if valid else None
            if report["failure_kind"] == "native_crash":
                report["status"] = "abnormal"
            from app.smoke.stage_b_measurements import EVENTS, Measurements, NvmlReader, read_measurements
            journal = paths.inside(paths.logs / (name + ".metrics.jsonl"))
            records = read_measurements(journal)
            measurements_complete = ([r["event"] for r in records] == list(EVENTS[:17]) and
                all(r["mode"] == plan.backend and r["cuda_device"] == plan.device and r["dtype"] == plan.dtype for r in records))
            gpu = None
            try:
                if plan.backend == "real":
                    try:
                        gpu = NvmlReader(plan.nvml, int(plan.device.split(":")[1]))
                    except Exception:
                        pass
                final = Measurements(device=plan.device, mode=plan.backend, gpu=gpu, dtype=plan.dtype)
                final("physical_return")  # Only after all exact handles have returned.
                records.extend(final.records)
            finally:
                if gpu is not None:
                    gpu.close()
            report["measurements"] = records
            report["measurements_complete"] = measurements_complete
            if report["status"] == "ok" and (not report["child_report"] or not measurements_complete):
                report["status"] = "failed"
                if report["failure_kind"] is None:
                    report["failure_kind"] = "UNKNOWN"
            return report
        finally:
            self._lock.release()


def valid_child_report(child, *, backend, synthetic, run_id):
    """exact run、成功prefix、部分構築、独立cleanup証拠のstrict schema。"""
    if not isinstance(child, dict) or child.get("run_id") != run_id:
        return False
    if not isinstance(run_id, str) or len(run_id) != 32 or any(c not in "0123456789abcdef" for c in run_id):
        return False
    refusal = dict(status="refused", failure_kind="preflight_refused", watermark="disabled",
                   silentcipher_checkpoint_loaded=False, real_model_load=False, python_exit=2, run_id=run_id)
    reporting = child.get("report_status")
    if reporting is not None and (type(reporting) is not dict or set(reporting) != {"record", "operation_status"}
            or reporting["record"] not in ("primary", "fallback")
            or reporting["operation_status"] not in ("running", "ok", "failed", "refused")):
        return False
    if child.get("status") == "refused":
        # Historical body-free refusals remain classifiable; new reports carry
        # the same strict sanitized diagnostic schema as load failures.
        extra = set(child) - set(refusal)
        return (extra in (set(), {"failure_diagnostics"}, {"failure_diagnostics", "report_status"})
            and all(child.get(k) == v and type(child.get(k)) is type(v) for k, v in refusal.items())
            and (not extra or valid_diagnostics(child["failure_diagnostics"]))
            and ("report_status" not in extra or reporting is not None and reporting["operation_status"] == "refused"))
    keys = {"status", "failure_kind", "watermark", "silentcipher_checkpoint_loaded", "real_model_load",
            "python_exit", "synthetic", "loaded", "closed", "offline_files", "measurements_valid", "run_id",
            "attempted", "failure_stage", "cleanup_required", "cleanup_attempted", "cleanup_failed",
            "cleanup_status", "scope_cleanup_status", "failure_diagnostics", "report_status"}
    if set(child) != keys:
        return False
    if not valid_diagnostics(child["failure_diagnostics"]) or reporting is None:
        return False
    real_load = child["real_model_load"]
    real_load_valid = real_load is False or backend == "real" and (real_load is True or real_load == "UNKNOWN")
    if (child["watermark"] != "disabled" or child["silentcipher_checkpoint_loaded"] is not False
            or child["synthetic"] is not synthetic or type(child["offline_files"]) is not int or child["offline_files"] != 6
            or type(child["measurements_valid"]) is not bool
            or not real_load_valid):
        return False
    for key in ("attempted", "loaded", "cleanup_required", "cleanup_attempted", "closed", "cleanup_failed"):
        value = child[key]
        if not isinstance(value, list) or any(type(s) is not str or s not in STAGES for s in value) or len(set(value)) != len(value):
            return False
    attempted, loaded = child["attempted"], child["loaded"]
    prefixes = [list(STAGES[:i]) for i in range(4)]
    if attempted not in prefixes or loaded not in prefixes or loaded != attempted[:len(loaded)] or len(attempted) - len(loaded) not in (0, 1):
        return False
    stage, kind = child["failure_stage"], child["failure_kind"]
    if (stage is not None and (not attempted or stage != attempted[-1] or kind is None)
            or kind not in (None, "python_exit", "cuda_oom", "dependency", "load_exception", "measurement_failure", "cleanup_failure", "diagnostic_failure", "UNKNOWN")):
        return False
    status, code = child["status"], child["python_exit"]
    if (reporting["record"] == "primary" and reporting["operation_status"] != status
            or reporting["record"] == "fallback" and (status != "failed" or code == 0)
            or kind == "diagnostic_failure" and reporting["record"] != "fallback"):
        return False
    if (status not in ("running", "ok", "failed") or code is not None and type(code) is not int
            or status == "running" and (kind is not None or code is not None)
            or status == "failed" and kind is None or status == "ok" and kind is not None):
        return False
    required, closing = child["cleanup_required"], child["cleanup_attempted"]
    closed, failed = child["closed"], child["cleanup_failed"]
    cleanup = child["cleanup_status"]
    if cleanup == "not_started":
        if any((required, closing, closed, failed)):
            return False
    elif cleanup in ("pending", "complete", "failed"):
        if required not in (list(reversed(loaded)), list(reversed(attempted))) or closing != required[:len(closing)]:
            return False
        if (closed != [s for s in closing if s in closed] or failed != [s for s in closing if s in failed]
                or set(closed) & set(failed)):
            return False
        resolved = set(closed) | set(failed)
        # 進行中のclose一件だけは未確定。それ以前のcloseは結果が必須。
        if not set(closing[:-1]).issubset(resolved) or not resolved.issubset(closing):
            return False
        if cleanup != "pending" and (closing != required or resolved != set(required)
                or (cleanup == "complete") != (not failed)):
            return False
    else:
        return False
    if child["scope_cleanup_status"] not in ("not_started", "pending", "complete", "failed"):
        return False
    if code is not None:
        if (status == "running" or cleanup == "pending" or child["scope_cleanup_status"] not in ("complete", "failed")
                or len(attempted) != len(loaded) and stage is None):
            return False
        if status == "ok" and (loaded != list(STAGES) or stage is not None or cleanup != "complete"
                or child["scope_cleanup_status"] != "complete" or not child["measurements_valid"]):
            return False
    return True


def classify_failure(outcome, code, child, native_exceptions, *, backend, synthetic, run_id):
    """帰還の証明とは独立。exit codeの形からnative原因を推測しない。"""
    if outcome in {"timeout", "shutdown", "start_failed"}:
        return outcome
    if native_exceptions:
        return "native_crash"  # Collected only after exact tree physical return.
    if not valid_child_report(child, backend=backend, synthetic=synthetic, run_id=run_id) or type(code) is not int:
        return "UNKNOWN"
    if type(child["python_exit"]) is not int or child["python_exit"] != code:
        return "UNKNOWN"
    if code == 2 and child["status"] == "refused":
        return "preflight_refused"
    kind = child["failure_kind"]
    if child["status"] == "failed" and ((kind == "python_exit" and 0 < code < 256)
            or (kind in {"cuda_oom", "dependency", "load_exception", "measurement_failure", "cleanup_failure", "diagnostic_failure"} and code == 1)):
        return kind
    if (outcome == "ok" and code == 0 and child["status"] == "ok" and kind is None
            and child["loaded"] == list(STAGES) and child["measurements_valid"]):
        return None
    return "UNKNOWN"
