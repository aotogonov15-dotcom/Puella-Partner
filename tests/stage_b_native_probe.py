"""Stage B ownerの隔離OS probe。モデル/Qt/APIを使用しない。"""
import ctypes
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.smoke.paths import IsolationError
from app.smoke.stage_b_process import DiagnosticJob, FakeLoadRun, _DiagnosticProcess
from app.smoke.stage_b_process import _DebugEvent


def probe(mode):
    owner = FakeLoadRun()
    owner.job = DiagnosticJob.__new__(DiagnosticJob)
    owner.job.__init__()
    job = owner.job
    external = {}
    observations = []
    script = "pass"
    if mode == "delayed":
        script = "import time; time.sleep(.25)"
    elif mode == "grandchild":
        script = "import subprocess,sys; subprocess.Popen([sys.executable,'-I','-B','-S','-c','import time; time.sleep(60)'])"
    elif mode == "short_descendants":
        script = "import subprocess,sys; [subprocess.run([sys.executable,'-I','-B','-S','-c','pass']) for _ in range(4)]"
    elif mode in {"timeout", "native_return_loss", "registration_loss", "start_exception", "double_close", "wait_unknown"}:
        script = "import time; time.sleep(60)"

    def observe():
        for pid, record in job.records.items():
            if record.handle.value and pid not in external:
                external[pid] = w.HANDLE()
                current = job.kernel.GetCurrentProcess()
                assert job.kernel.DuplicateHandle(current, record.handle, current,
                    ctypes.byref(external[pid]), 0, False, 2)

    native_close = job.close
    def observed_close():
        observe()  # Duplicate before owner closes; independently wait after cleanup returns.
        native_close()
    job.close = observed_close

    owner.process = _DiagnosticProcess(job.kernel)
    try:
        native_create = job.kernel.CreateProcessW
        if mode == 'native_return_loss':
            def lose_return(*args):
                assert native_create(*args)
                raise RuntimeError('synthetic creation return loss')
            job.kernel.CreateProcessW = lose_return
        try:
            environment = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
            owner.process.start([sys.executable, "-I", "-B", "-S", "-c", script], Path.cwd(), environment)
        except RuntimeError:
            assert mode == 'native_return_loss' and owner.process._child_created
        finally:
            job.kernel.CreateProcessW = native_create
        if mode not in {"start_exception", "native_return_loss"}:
            job.assign_and_resume(owner.process)
        if mode == 'registration_loss':
            native_duplicate = job.kernel.DuplicateHandle
            def lose_registration(*args):
                assert native_duplicate(*args)
                job.kernel.DuplicateHandle = native_duplicate
                raise RuntimeError('synthetic registration return loss')
            job.kernel.DuplicateHandle = lose_registration
        deadline = time.monotonic() + 20
        if mode in {"start_exception", "native_return_loss"}:
            # Failure after OS CreateProcess, before Job assignment/resume.
            owner.process.kill()
        else:
            while owner.process.poll() is None:
                assert time.monotonic() < deadline
                # Logical exit is held in an uncontinued native EXIT event.
                # This is a real nonsignaled OS process, never a fake process.
                if mode == "logical_exit" and job._event is None:
                    event = job._event = _DebugEvent()
                    if job.kernel.WaitForDebugEvent(ctypes.byref(event), 10):
                        job._event_processed = False
                        if event.code == 5:
                            pid = event.pid
                            assert pid in external
                            result = job.kernel.WaitForSingleObject(external[pid], 0)
                            observations.append(dict(logical_exit_pid=pid, wait=result, physical=job.physical_return(owner.process)))
                            assert result == 258 and not observations[-1]['physical']
                            break
                    else:
                        assert ctypes.get_last_error() == 121
                        job._event = None
                        continue
                try:
                    job.pump(10)
                except RuntimeError:
                    assert mode == 'registration_loss' and job._event is not None
                    assert any(record.handle.value for record in job.records.values())
                    break
                observe()
                if mode in {"timeout", "double_close", "wait_unknown"} and len(job.records) >= 2:
                    break
        observe()
        if mode in {"timeout", "wait_unknown"}:
            # A real blocked process must stay owned when the cleanup budget expires.
            original = job.physical_return
            real_wait = job.kernel.WaitForSingleObject
            clock = time.monotonic
            origin = clock()
            from app.smoke import stage_b_process as module
            try:
                if mode == "wait_unknown":
                    job.kernel.WaitForSingleObject = lambda *_: 0xffffffff
                else:
                    # Keep real native state, only expire the cleanup deadline.
                    job.terminate = lambda: None
                    owner.process.kill = lambda: None
                module.time.monotonic = lambda: origin + 11 * (clock() - origin > .05)
                try:
                    owner.cleanup()
                except IsolationError as error:
                    observations.append(dict(refused=True, error=str(error)))
                else:
                    raise AssertionError("premature physical return")
                assert owner.process is not None and owner.job is job and not job.verified
                assert all(handle.value for handle in external.values())
            finally:
                module.time.monotonic = clock
                job.physical_return = original
                job.kernel.WaitForSingleObject = real_wait
                if mode == "timeout":
                    del job.terminate
                    del owner.process.kill
        owner.cleanup()
        assert owner.process is owner.job is None
        immediate = [(pid, job.kernel.WaitForSingleObject(handle, 0)) for pid, handle in external.items()]
        assert immediate and all(result == 0 for _, result in immediate), immediate
        assert all(not record.handle.value for record in job.records.values())
        assert job.verified and job.handle is None
        if mode in {"grandchild", "short_descendants"}:
            assert len(owner.returned_processes) >= 3
            assert len(external) == len(owner.returned_processes)
        if mode == "logical_exit":
            assert observations and observations[0]['wait'] == 258
        owner.cleanup()
        owner.shutdown()
        owner.shutdown()
        return dict(mode=mode, immediate=immediate, tracked=len(owner.returned_processes),
                    observations=observations, remaining=0)
    finally:
        owner.cleanup()
        for handle in external.values():
            assert job.kernel.CloseHandle(handle)


if __name__ == '__main__':
    print(json.dumps(probe(sys.argv[1])), flush=True)
