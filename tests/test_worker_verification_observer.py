"""観測の秘密非出力・Win32 last-error・元例外の非干渉。"""

import ctypes
import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from worker_verification_observer import Observer


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows observation contract")


def test_node_observation_hashes_parameters_and_never_persists_private_values(tmp_path):
    observer = Observer(tmp_path)
    node = "tests/test_example.py::test_private[synthetic-secret-C:/private/user.wav]"
    observer.pytest_runtest_logstart(node, None)
    observer.pytest_runtest_logfinish(node, None)
    observer.finish()
    data = (tmp_path / "test-events.jsonl").read_text(encoding="utf-8")
    assert "synthetic-secret" not in data and "C:/private" not in data
    records = [json.loads(line) for line in data.splitlines()]
    assert records[0]["function"] == "test_private" and len(records[0]["node"]) == 64
    assert records[0]["operation"] == "test_start" and records[1]["operation"] == "test_end"
    assert not observer.errors


def test_native_observation_preserves_raw_result_and_last_error(tmp_path):
    observer = Observer(tmp_path)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.WaitForSingleObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD]
    kernel.WaitForSingleObject.restype = ctypes.wintypes.DWORD
    # Other signatures are never called by this unit probe.
    ctypes.set_last_error(0)
    raw = kernel.WaitForSingleObject(None, 0)
    expected_error = ctypes.get_last_error()
    observer._instrument_kernel(kernel, 1)
    ctypes.set_last_error(0)
    assert kernel.WaitForSingleObject(None, 0) == raw == 0xffffffff
    assert ctypes.get_last_error() == expected_error
    observer.finish()
    assert not observer.errors


def test_observation_io_failure_never_replaces_original_public_wait_error(tmp_path, monkeypatch):
    observer = Observer(tmp_path)
    original = RuntimeError("synthetic original failure")
    def fail(*args, **kwargs):
        assert ctypes.get_last_error() == 321
        raise original
    monkeypatch.setattr(subprocess.Popen, "wait", fail)
    observer.pytest_sessionstart(None)
    real_file = observer.file
    class BrokenFile:
        def write(self, value):
            raise OSError("synthetic observer failure")
    observer.file = BrokenFile()
    class FakeProcess:
        _handle = -1  # Current-process pseudo handle; observe only, never terminate.
        returncode = None
    try:
        ctypes.set_last_error(321)
        with pytest.raises(RuntimeError) as caught:
            subprocess.Popen.wait(FakeProcess())
        assert caught.value is original and observer.errors >= 2
        assert ctypes.get_last_error() == 321
    finally:
        observer.file = real_file
        observer.finish()


def test_minimal_observer_does_not_wrap_native_or_public_process_methods(tmp_path):
    from app.smoke.stage_b_process import DiagnosticJob
    original = (DiagnosticJob.__init__, subprocess.Popen.wait, subprocess.Popen.communicate)
    observer = Observer(tmp_path, native=False)
    observer.pytest_sessionstart(None)
    assert original == (DiagnosticJob.__init__, subprocess.Popen.wait, subprocess.Popen.communicate)
    observer.finish()
    assert not observer.errors


def test_identity_accepts_exact_ctypes_handle_without_pid_reopen(tmp_path):
    observer = Observer(tmp_path, native=False)
    handle = ctypes.wintypes.HANDLE(-1)  # Current-process pseudo handle; no new handle ownership.
    identity = observer.identity(handle)
    assert identity["pid"] == os.getpid() and identity["creation"] > 0
    assert observer.identity(handle.value) == identity
    observer.finish()
    assert not observer.errors


@pytest.mark.parametrize("assertion", [False, True])
def test_failure_observation_keeps_type_boolean_and_source_without_private_data(tmp_path, assertion):
    class PrivateError(RuntimeError):
        def __str__(self):
            raise AssertionError("must not stringify exception")
    observer = Observer(tmp_path, native=False, redact_failures=True)
    body = ('out = dict(safe_quit=True, owner_thread_cleanup=False, empty_checkpoint=True, private="synthetic-secret")\n'
            + ('assert out["owner_thread_cleanup"], "ER_NORMAL_OWNER_THREAD_CLEANUP"' if assertion else
               'raise PrivateError("synthetic-secret")'))
    try:
        exec(compile(body, "C:/private/synthetic/test_emergency_recovery.py", "exec"), {"PrivateError": PrivateError})
    except BaseException:
        excinfo = pytest.ExceptionInfo.from_current()
    report = SimpleNamespace(failed=True, longrepr="synthetic-secret", sections=[("stdout", "synthetic-secret")])
    hook = observer.pytest_runtest_makereport(None, SimpleNamespace(excinfo=excinfo))
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(SimpleNamespace(get_result=lambda: report))
    assert excinfo.value.args == (("ER_NORMAL_OWNER_THREAD_CLEANUP",) if assertion else ("synthetic-secret",))
    assert report.failed and not report.sections and "synthetic-secret" not in report.longrepr
    observer.finish()
    text = (tmp_path / "test-events.jsonl").read_text(encoding="utf-8")
    assert "synthetic-secret" not in text and "C:/private" not in text
    event = json.loads(text.splitlines()[0])
    assert event["exception_type"] == ("AssertionError" if assertion else "PrivateError")
    assert event["source"] == "test_emergency_recovery.py" and event["line"] == 2
    assert event["safe_quit"] and not event["owner_thread_cleanup"] and event["empty_checkpoint"]
    if assertion:
        assert event["assertion"] == "ER_NORMAL_OWNER_THREAD_CLEANUP"
        assert event["expected"] and event["actual"] is False
    else:
        assert event["assertion"] == "UNKNOWN"
    assert not observer.errors
