"""TtsService private process surface. Only the fixed guarded Fake can start.

NotRunning/finished mean tree + I/O + snapshot + exact owner thread return.
No Session, WAV, or independent cleanup coordinator lives here.
"""
from pathlib import Path
import os
import sys
import time
import threading

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal, QCoreApplication

from app.services.tts_native_resources import _NativeResources

REPO = Path(__file__).resolve().parents[2]


def native_fake_options():
    root = Path(os.environ["PUELLA_NATIVE_TEST_ROOT"])
    fixture = Path(os.environ["PUELLA_NATIVE_FIXTURE_ROOT"])
    if not root.is_absolute() or not fixture.is_absolute() or not root.is_dir() or not fixture.is_dir():
        raise ValueError("isolated native Fake root required")
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "HOME", "USERPROFILE", "LOCALAPPDATA",
           "APPDATA", "TEMP", "TMP", "TMPDIR", "PATH", "PUELLA_NATIVE_TEST_ROOT", "PUELLA_NATIVE_FIXTURE_ROOT") if k in os.environ}
    # PySide import mutates PATH; the stdlib Fake must not inherit DLL search
    # directories added by GUI/runtime imports.
    env["PATH"] = os.pathsep.join((str(Path(env["SystemRoot"])/"System32"),env["SystemRoot"]))
    args = ["-I", "-S", "-B", str(REPO / "scripts/native_test_bootstrap.py"), str(root), "exec",
            str(REPO / "tests/fixtures/fake_tts_worker.py")]
    return Path(sys.executable).resolve(), args, REPO, env


def _admitted(command, cwd, environment):
    try:
        exe, args, expected_cwd, env = native_fake_options()
        return tuple(command) == (str(exe), *args) and cwd == expected_cwd and environment == env
    except Exception:
        return False


class NativeTtsProcess(QObject):
    started = Signal()
    readyReadStandardOutput = Signal()
    readyReadStandardError = Signal()
    finished = Signal(int, object)
    errorOccurred = Signal(object)
    resumeRequested = Signal()
    preparedRequested = Signal()

    def __init__(self, parent=None, *, real_launch=None, local_launch=None, prepared_startup=False):
        super().__init__(parent)
        self._program = ""
        self._arguments = []
        self._cwd = ""
        self._environment = QProcessEnvironment()
        self._state = QProcess.ProcessState.NotRunning
        self.resources = None
        self._real_launch = real_launch
        self._local_launch = local_launch
        self.prepared_startup = bool(prepared_startup)
        self.startup_ready_deadline = float('inf')
        self._start_invocation_consumed = False
        self.start_domain_lock = threading.RLock()
        self._poll_active = False
        self._delivered_sequence = 0
        self.poll_error = None
        self.return_unknown = False  # historical fact; later return cannot erase it
        self._stdout = bytearray()
        self._stderr = bytearray()
        self._resume_requested = self._failure_emitted = self._finished_emitted = False
        self._timer = QTimer(self)
        self._timer.setInterval(5)
        self._timer.timeout.connect(self._poll)

    def program(self): return self._program
    def arguments(self): return list(self._arguments)
    def workingDirectory(self): return self._cwd
    def processEnvironment(self): return self._environment
    def setProgram(self, value): self._program = value
    def setArguments(self, value): self._arguments = list(value)
    def setWorkingDirectory(self, value): self._cwd = value
    def setProcessEnvironment(self, value): self._environment = value
    def setProcessChannelMode(self, value):
        if value != QProcess.ProcessChannelMode.SeparateChannels:
            raise ValueError("separate native channels required")
    def state(self): return self._state
    def processId(self):
        run = self.resources
        return 0 if run is None or run.process is None else run.process.pid or 0
    def bytesAvailable(self): return len(self._stdout)
    def readAllStandardOutput(self):
        data = bytes(self._stdout); self._stdout.clear(); return data
    def readAllStandardError(self):
        data = bytes(self._stderr); self._stderr.clear(); return data
    def write(self, data):
        return -1 if self.resources is None else self.resources.write(bytes(data))

    def start(self):
        if self.prepared_startup:
            if self._start_invocation_consumed:
                self.errorOccurred.emit(QProcess.ProcessError.FailedToStart)
                return
            self._start_invocation_consumed = True
        env = {k: self._environment.value(k) for k in self._environment.keys()}
        command = (self._program, *self._arguments)
        if self.resources is not None or not self._admitted(command, Path(self._cwd), env):
            self.errorOccurred.emit(QProcess.ProcessError.FailedToStart)
            return
        from app.services.personal_local_trial import is_trial
        if is_trial(self._local_launch) and not self._local_launch.claim_native_start(self):
            self.errorOccurred.emit(QProcess.ProcessError.FailedToStart)
            return
        self._state = QProcess.ProcessState.Starting
        self.resources = _NativeResources(real_launch=self._real_launch, local_launch=self._local_launch,
                                          prepared_startup=self.prepared_startup)
        self.resources.start_domain_lock = self.start_domain_lock
        self.resources.startup_ready_deadline = self.startup_ready_deadline
        try:
            if is_trial(self._local_launch) and not self._local_launch.bind_native(self,self.resources):
                raise ValueError('exact native trial binding refused')
            remaining=3600 if self._real_launch is None else self._real_launch.remaining_seconds()
            if self._local_launch is not None:remaining=self._local_launch.config.worker_lifetime
            self.resources.start(command, Path(self._cwd), env, self._admitted,timeout=remaining)
        except Exception:
            if self.resources.conclusively_unsubmitted():
                self.resources.discard_unsubmitted()
                self.resources=None
                self._state=QProcess.ProcessState.NotRunning
                self.errorOccurred.emit(QProcess.ProcessError.FailedToStart)
                return
            # Thread.start return loss is NOT FailedToStart/no physical process.
            self.resources.stop()
        self._timer.start()

    def _admitted(self,command,cwd,environment):
        if self._local_launch is not None:
            from app.services.personal_local_trial import local_launch_types, is_trial
            return (self._real_launch is None and type(self._local_launch) in local_launch_types()
                    and self._local_launch.matches(command,cwd,environment)
                    and (not is_trial(self._local_launch) or self.resources is None
                         or self.resources.verification_current(self._local_launch)))
        if self._real_launch is None:return _admitted(command,cwd,environment)
        from app.smoke.tts_real_entry import RealTtsLaunch
        return (type(self._real_launch) is RealTtsLaunch and self._real_launch.matches(command,cwd,environment)
                and (self.resources is None or self.resources.verification_current(self._real_launch)))

    def resume(self, authorize):
        self.resources.resume(authorize)

    def commit_prepared_start(self, started_at, authorize):
        return self.resources is not None and self.resources.commit_prepared_start(started_at,authorize)

    def close_start_gate(self):
        if self.resources is not None:
            with self.resources._lock:
                if not self.resources._resumed:
                    self.resources.stop()

    def terminate(self):
        if self.resources is not None: self.resources.stop()
    def kill(self): self.terminate()

    def waitForFinished(self, timeout):
        deadline = time.monotonic() + timeout / 1000
        while self._state != QProcess.ProcessState.NotRunning and time.monotonic() < deadline:
            QCoreApplication.processEvents()
            self._poll()
            time.sleep(.001)
        return self._state == QProcess.ProcessState.NotRunning

    def _poll(self):
        if self._poll_active:
            return
        self._poll_active = True
        try:
            self._poll_once()
        except Exception as error:
            self.poll_error = error  # Private retention; no raw diagnostic logging.
            if self.resources is not None:
                self.resources.stop()
        finally:
            self._poll_active = False

    def _poll_once(self):
        run = self.resources
        if run is None or self._finished_emitted:
            return
        snapshot, events = run.observe()
        if run._resume_ready and not self._resume_requested:
            self._resume_requested = True
            self.resumeRequested.emit()
        for event in events:
            if event.sequence <= self._delivered_sequence:
                continue
            self._delivered_sequence = event.sequence
            if event.kind == "resumed":
                self._state = QProcess.ProcessState.Running
                self.started.emit()
            elif event.kind == 'prepared':
                self.preparedRequested.emit()
            elif event.kind == "stdout":
                self._stdout.extend(event.data)
                self.readyReadStandardOutput.emit()
            elif event.kind == "stderr":
                self._stderr.extend(event.data)
                self.readyReadStandardError.emit()
            elif event.kind.startswith("failure.") and not self._failure_emitted:
                self._failure_emitted = True
                self.errorOccurred.emit(QProcess.ProcessError.Crashed)
        # Ack only after consumers have retained/processed every captured event.
        run.acknowledge(snapshot.sequence)
        try:
            returned = run.poll_return()
        except Exception:
            self.return_unknown = True
            return  # Keep timer, witness, exact slot and all barriers alive.
        snapshot, _ = run.observe()
        if returned and snapshot.complete:
            self._finished_emitted = True
            self._state = QProcess.ProcessState.NotRunning
            self._timer.stop()
            direct = run.process
            code = 0 if direct is None or direct.returncode is None else direct.returncode
            self.finished.emit(code, QProcess.ExitStatus.CrashExit if self._failure_emitted else QProcess.ExitStatus.NormalExit)
