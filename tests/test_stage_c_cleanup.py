"""P2: 未作成pipe、個別close障害、primary outcomeとexact帰還の分離。"""

import ctypes
from ctypes import wintypes as w
import errno
import os

import pytest

from app.smoke import stage_c
from app.smoke.stage_b_process import DiagnosticJob
from test_stage_c_worker import plan


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows pipe/Job contract")


def recover_baseline(owner):
    """旧版反例でもtest自身が所有したFD/processを残さない。"""
    if owner.pipes is not None:
        for fd in tuple(owner.pipes.fds.values()):
            try:
                os.close(fd)
            except OSError as error:
                assert error.errno == errno.EBADF
        owner.pipes.fds.clear()
        owner.pipes = None
    owner.cleanup()


@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_each_pipe_creation_failure_reclaims_only_created_endpoints(plan, monkeypatch, fail_at):
    original_pipe = os.pipe
    original = OSError("synthetic original pipe failure")
    created, calls = [], []
    def pipe():
        calls.append(True)
        if len(calls) == fail_at:
            raise original
        pair = original_pipe()
        created.extend(pair)
        return pair
    owner = stage_c.IsolatedWorkerRun()
    monkeypatch.setattr(os, "pipe", pipe)
    try:
        report = owner.run(plan)
        assert report["status"] == "start_failed"
        assert owner.primary_exception is original
        assert report["cleanup_status"] == "complete"
        assert report["pipe_created"] == dict(stdin=fail_at > 1, stdout=fail_at > 2, stderr=False)
        assert report["physical_return"] and report["output_cleaned"]
        assert owner.pipes is owner.output is owner.process is owner.job is None
        for fd in created:
            with pytest.raises(OSError) as caught:
                os.fstat(fd)
            assert caught.value.errno == errno.EBADF
        owner.cleanup()
        owner.cleanup()
        assert len(calls) == fail_at
    finally:
        monkeypatch.setattr(os, "pipe", original_pipe)
        recover_baseline(owner)


@pytest.mark.parametrize("endpoint", ["stdin_write", "stdin_read", "stdout_write", "stderr_write",
                                      "stdout_read", "stderr_read"])
def test_close_failure_preserves_timeout_and_still_returns_exact_tree(plan, monkeypatch, endpoint):
    owner = stage_c.IsolatedWorkerRun()
    original_close, native_job_close = os.close, DiagnosticJob.close
    fault = PermissionError("synthetic close failure")
    retained, attempts, successful = [], [], []
    kernel = None
    target = None
    def inspect(run):
        nonlocal target
        # Child endpoints normally close before resume; inject those at prepare instead.
        if endpoint in run.pipes.fds:
            target = run.pipes.fds[endpoint]
    prepare = stage_c._Pipes.prepare
    def prepare_pipes(pipes):
        nonlocal target
        result = prepare(pipes)
        target = pipes.fds[endpoint]
        return result
    def close(fd):
        if fd == target:
            attempts.append(fd)
            raise fault
        original_close(fd)
        successful.append(fd)
    def close_job(job):
        nonlocal kernel
        kernel = job.kernel
        for record in job.records.values():
            handle = w.HANDLE()
            current = kernel.GetCurrentProcess()
            assert kernel.DuplicateHandle(current, record.handle, current, ctypes.byref(handle), 0, False, 2)
            retained.append(handle)
        native_job_close(job)
    monkeypatch.setattr(stage_c._Pipes, "prepare", prepare_pipes)
    monkeypatch.setattr(os, "close", close)
    monkeypatch.setattr(DiagnosticJob, "close", close_job)
    try:
        with pytest.raises(Exception) as caught:
            owner.run(plan, scenario="hang", timeout=.5, _after_start=inspect)
        assert owner.physical_return, {"active": None if owner.job is None else owner.job.active()}
        assert owner.primary_status == ("start_failed" if endpoint.endswith("_write") and endpoint != "stdin_write"
                                       or endpoint == "stdin_read" else "timeout")
        assert isinstance(caught.value, stage_c.WorkerCleanupError)
        assert caught.value.primary_status == owner.primary_status
        primary = owner.primary_exception
        assert caught.value.primary_exception is primary
        assert "pipe." + endpoint in caught.value.pending_resources
        assert any(error is fault for error in owner.cleanup_errors.values())
        assert owner.process is owner.job is None
        assert owner.pipes is not None and target in owner.pipes.fds.values()
        assert len(attempts) == 1
        assert all(kernel.WaitForSingleObject(handle, 0) == 0 for handle in retained)
        if owner.primary_status == "timeout":
            assert len(retained) >= 2
        pending = set(owner.pipes.fds.values())
        with pytest.raises(stage_c.IsolationError, match="pending"):
            owner.run(plan)
        closed_before_retry = list(successful)
        with pytest.raises(stage_c.WorkerCleanupError) as retry:
            owner.cleanup()  # Persistent fault: only the same unresolved endpoint is attempted.
        assert retry.value.primary_exception is primary
        assert successful == closed_before_retry and len(attempts) == 2
        assert owner.process is owner.job is None
        monkeypatch.setattr(os, "close", original_close)
        owner.cleanup()
        assert owner.primary_exception is primary
        assert not owner.pending_resources
        assert owner.pipes is owner.output is None
        for fd in pending:
            with pytest.raises(OSError):
                os.fstat(fd)
        owner.cleanup()
        assert len(attempts) == 2
    finally:
        monkeypatch.setattr(os, "close", original_close)
        recover_baseline(owner)
        for handle in retained:
            assert kernel.CloseHandle(handle)


@pytest.mark.parametrize("phase", ["process_evidence", "cleanup_summary", "base_evidence"])
def test_diagnostic_failure_keeps_primary_and_remaining_cleanup(plan, monkeypatch, phase):
    owner = stage_c.IsolatedWorkerRun()
    fault = RuntimeError("synthetic diagnostic failure")
    def fail(*args):
        raise fault
    target, name = ((owner, "_capture_return") if phase == "process_evidence" else
                    (owner, "_cleanup_summary") if phase == "cleanup_summary" else
                    (DiagnosticJob, "exception_evidence"))
    original = getattr(target, name)
    monkeypatch.setattr(target, name, fail)
    try:
        with pytest.raises(stage_c.WorkerCleanupError) as caught:
            owner.run(plan, scenario="hang", timeout=.5)
        assert owner.primary_status == caught.value.primary_status == "timeout"
        primary = owner.primary_exception
        assert primary.status == "timeout"
        assert any(error is fault for error in owner.cleanup_errors.values())
        assert owner.physical_return and all(owner.pipe_eof.values())
        assert owner.pipes is owner.output is None
        if phase == "base_evidence":
            assert owner.job.verified and owner.job.active() == 0
            assert owner.process.poll() is not None
        else:
            assert owner.process is owner.job is None
        with pytest.raises(stage_c.IsolationError, match="pending"):
            owner.run(plan)
    finally:
        monkeypatch.setattr(target, name, original)
        owner.cleanup()
    assert owner.primary_exception is primary
    assert owner.process is owner.job is owner.pipes is owner.output is owner._evidence_job is None
    assert owner._diagnostic_error is None and owner.cleanup_status == "complete"
    owner.cleanup()


def test_partial_pipe_failure_and_close_failure_keep_both_original_objects(plan, monkeypatch):
    owner = stage_c.IsolatedWorkerRun()
    pipe, close = os.pipe, os.close
    primary, cleanup = OSError("synthetic pipe failure"), PermissionError("synthetic close failure")
    count, target = [], []
    def create():
        count.append(True)
        if len(count) == 2:
            raise primary
        pair = pipe()
        target.append(pair[1])
        return pair
    def fail(fd):
        if fd in target:
            raise cleanup
        close(fd)
    monkeypatch.setattr(os, "pipe", create)
    monkeypatch.setattr(os, "close", fail)
    try:
        with pytest.raises(stage_c.WorkerCleanupError) as caught:
            owner.run(plan)
        assert caught.value.primary_exception is owner.primary_exception is primary
        assert caught.value.primary_status == "start_failed"
        assert owner.cleanup_errors["pipe_close.stdin_write"] is cleanup
        assert owner.physical_return and owner.pipes.fds == {"stdin_write": target[0]}
        assert owner.output is None
    finally:
        monkeypatch.setattr(os, "close", close)
        owner.cleanup()
    assert owner.primary_exception is primary
    assert owner.cleanup_status == "complete"


@pytest.mark.parametrize("interrupt", [False, True])
def test_original_exception_is_retained_without_stringification(plan, monkeypatch, interrupt):
    class PrivateError(OSError):
        def __str__(self):
            raise AssertionError("must not stringify original exception")
    original = KeyboardInterrupt() if interrupt else PrivateError("synthetic private value")
    def fail():
        raise original
    monkeypatch.setattr(os, "pipe", fail)
    owner = stage_c.IsolatedWorkerRun()
    if interrupt:
        with pytest.raises(KeyboardInterrupt) as caught:
            owner.run(plan)
        assert caught.value is original and owner.primary_status == "interrupted"
    else:
        report = owner.run(plan)
        assert report["primary_status"] == "start_failed" and "synthetic private" not in str(report)
    assert owner.primary_exception is original
    assert owner.cleanup_status == "complete" and not owner.pending_resources
    owner.cleanup()


def test_multiple_parent_writer_close_failures_keep_both_pairs_until_retry(plan, monkeypatch):
    owner = stage_c.IsolatedWorkerRun()
    prepare, close = stage_c._Pipes.prepare, os.close
    faults = {"stdout_write": PermissionError("synthetic stdout close"),
              "stderr_write": PermissionError("synthetic stderr close")}
    targets = {}
    def prepared(pipes):
        result = prepare(pipes)
        targets.update((pipes.fds[name], error) for name, error in faults.items())
        return result
    def fail(fd):
        if fd in targets:
            raise targets[fd]
        close(fd)
    monkeypatch.setattr(stage_c._Pipes, "prepare", prepared)
    monkeypatch.setattr(os, "close", fail)
    try:
        with pytest.raises(stage_c.WorkerCleanupError) as caught:
            owner.run(plan)
        assert caught.value.primary_exception is faults["stdout_write"]
        assert owner.physical_return and owner.job is owner.process is None
        assert set(owner.pipes.fds) == {"stdout_read", "stdout_write", "stderr_read", "stderr_write"}
        assert owner.output.exists() and not any(owner.pipe_eof.values())
        for name, fault in faults.items():
            assert owner.cleanup_errors["pipe_close." + name] is fault
    finally:
        monkeypatch.setattr(os, "close", close)
        owner.cleanup()
    assert owner.pipes is owner.output is None and all(owner.pipe_eof.values())
    assert not owner.pending_resources


@pytest.mark.parametrize("scenario", ["hang", "success"])
@pytest.mark.parametrize("persistent", [False, True])
def test_exception_evidence_retry_retains_live_same_job_until_captured(plan, monkeypatch, scenario, persistent):
    owner = stage_c.IsolatedWorkerRun()
    acquire, close = DiagnosticJob.exception_evidence, DiagnosticJob.close
    fault = RuntimeError("synthetic evidence acquisition failure")
    attempts, acquired, closed = [], [], []
    failing = True
    proof = None
    def evidence(job):
        nonlocal proof
        assert job.verified and job.handle
        assert all(record.handle.value and job.kernel.WaitForSingleObject(record.handle, 0) == 0
                   for record in job.records.values())
        attempts.append((job, job.handle))
        if failing:
            raise fault
        acquire(job)  # Validate acquisition against the still-live native handles.
        proof = tuple((record.pid, (record.created.dwHighDateTime << 32) |
                       record.created.dwLowDateTime, record.exit_code) for record in job.records.values())
        acquired.append(job)
        return proof  # Synthetic nonempty evidence marker for retention, not a native exception claim.
    def release(job):
        assert job in acquired, "release_requires_captured_exception_evidence"
        closed.append(job)
        close(job)
    monkeypatch.setattr(DiagnosticJob, "exception_evidence", evidence)
    monkeypatch.setattr(DiagnosticJob, "close", release)
    try:
        with pytest.raises(stage_c.WorkerCleanupError):
            owner.run(plan, scenario=scenario, timeout=.5 if scenario == "hang" else 5)
        primary = owner.primary_exception
        assert owner.primary_status == ("timeout" if scenario == "hang" else "ok")
        assert owner.physical_return and owner.pipes is owner.output is None
        assert attempts, "verified_return_requires_exception_evidence_acquisition"
        job, handle = attempts[0]
        assert owner.job is job and job.verified and job.handle == handle
        assert owner.cleanup_status == "pending" and not closed
        assert "return_evidence" in owner.pending_resources
        assert any(error is fault for error in owner.cleanup_errors.values())
        assert len(attempts) == 1
        if persistent:
            for count in (2, 3):
                with pytest.raises(stage_c.WorkerCleanupError) as caught:
                    owner.cleanup()
                assert caught.value.primary_exception is primary
                assert len(attempts) == count and attempts[-1] == (job, handle)
                assert owner.job is job and job.handle == handle and not closed
                assert owner.cleanup_status == "pending" and "job" in owner.pending_resources
                assert "return_evidence" in owner.pending_resources
        failing = False
        owner.cleanup()
        assert len(attempts) == (4 if persistent else 2)
        assert all(item == (job, handle) for item in attempts)
        assert acquired == closed == [job]
        assert owner.returned_exceptions is proof and proof
        assert owner.primary_exception is primary
        assert any(error is fault for error in owner.cleanup_errors.values())
        assert owner.process is owner.job is owner._evidence_job is None
        assert owner.cleanup_status == "complete" and not owner.pending_resources
        owner.cleanup()
        assert acquired == closed == [job] and owner.returned_exceptions is proof
    finally:
        monkeypatch.setattr(DiagnosticJob, "exception_evidence", acquire)
        monkeypatch.setattr(DiagnosticJob, "close", close)
        recover_baseline(owner)


@pytest.mark.parametrize("nonempty", [False, True])
def test_captured_exception_evidence_survives_handle_close_retry_exactly_once(plan, monkeypatch, nonempty):
    owner = stage_c.IsolatedWorkerRun()
    acquire = DiagnosticJob.exception_evidence
    calls, native_closes = [], []
    failing = True
    proof = None
    def evidence(job):
        nonlocal proof
        acquire(job)
        calls.append(job)
        proof = (tuple((r.pid, (r.created.dwHighDateTime << 32) | r.created.dwLowDateTime, r.exit_code)
                       for r in job.records.values()) if nonempty else ())
        return proof
    def inject(run):
        job = run.job
        close = job.kernel.CloseHandle
        def native_close(handle):
            value = getattr(handle, "value", handle)
            owned = value == job.handle or any(value == r.handle.value for r in job.records.values())
            if value == job.handle and failing:
                native_closes.append((value, False))
                return False
            result = close(handle)
            if owned:
                native_closes.append((value, bool(result)))
            return result
        monkeypatch.setattr(job.kernel, "CloseHandle", native_close)
    monkeypatch.setattr(DiagnosticJob, "exception_evidence", evidence)
    try:
        with pytest.raises(stage_c.WorkerCleanupError):
            owner.run(plan, scenario="hang", timeout=.5, _after_start=inject)
        primary, captured = owner.primary_exception, owner.returned_exceptions
        assert calls == [owner.job] and captured is proof and bool(proof) == nonempty
        assert owner.physical_return and owner.cleanup_status == "pending"
        with pytest.raises(stage_c.WorkerCleanupError):
            owner.cleanup()
        assert len(calls) == 1 and owner.returned_exceptions is captured
        failing = False
        owner.cleanup()
        assert owner.returned_exceptions is captured and owner.primary_exception is primary
        assert owner.cleanup_status == "complete" and not owner.pending_resources
        successful = [value for value, result in native_closes if result]
        assert len(successful) == len(set(successful)) == len(owner.returned_processes) + 1
        owner.cleanup()
        assert len(calls) == 1
    finally:
        failing = False
        monkeypatch.setattr(DiagnosticJob, "exception_evidence", acquire)
        recover_baseline(owner)


def test_job_construction_failure_without_native_custody_has_no_evidence_duty(plan, monkeypatch):
    original = OSError("synthetic Job creation failure")
    def fail(job):
        job.handle, job.records, job.verified = None, {}, False
        raise original
    monkeypatch.setattr(DiagnosticJob, "__init__", fail)
    owner = stage_c.IsolatedWorkerRun()
    report = owner.run(plan)
    assert report["status"] == "start_failed" and owner.primary_exception is original
    assert report["cleanup_status"] == "complete" and not owner.pending_resources
    assert owner.returned_exceptions == ()
    assert owner.process is owner.job is owner.pipes is owner.output is owner._evidence_job is None
    owner.cleanup()
