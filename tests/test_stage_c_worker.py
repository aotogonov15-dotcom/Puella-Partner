"""Stage CのFake protocol・exact OS帰還・EOF・所有artifact回帰。"""

import ctypes
from ctypes import wintypes as w
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import time

import pytest

from app.smoke.paths import IsolationError
from app.smoke.stage_b_process import DiagnosticJob, _DiagnosticProcess
from app.smoke.stage_c import ENTRYPOINT, IsolatedWorkerRun, WorkerPlan, WorkerCleanupError, _Pipes


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows exact process/Job contract")


@pytest.fixture
def plan(tmp_path):
    return WorkerPlan(sys.executable, str(ENTRYPOINT), str(tmp_path / "stage-c"))


def returned(owner, report):
    assert report["physical_return"] and all(report["pipe_eof"].values())
    assert report["output_cleaned"] and report["verified_processes"] >= 1
    assert len(report["returned_processes"]) == report["verified_processes"]
    assert all(pid > 0 and created > 0 for pid, created in report["returned_processes"])
    assert owner.process is owner.job is owner.pipes is owner.output is None
    assert report["synthetic"] and not report["product_ready"] and not report["real_worker_enabled"]
    assert not report["silentcipher_checkpoint_loaded"]
    owner.cleanup()
    owner.cleanup()


@pytest.mark.parametrize("scenario", ["success", "delayed", "guard_probe", "stderr_flood"])
def test_fake_protocol_and_isolation(plan, scenario, monkeypatch):
    for key in ("OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "HTTP_PROXY", "PYTHONPATH", "IRODORI_TTS_PYTHON"):
        monkeypatch.setenv(key, "synthetic-secret")
    owner = IsolatedWorkerRun()
    report = owner.run(plan, scenario=scenario)
    assert report["status"] == "ok", report
    assert report["completed"] == ["preload", "claim_character", "prepare_voice", "generate", "shutdown"]
    assert "synthetic-secret" not in json.dumps(report)
    if scenario == "stderr_flood":
        assert report["stderr_bytes"] >= 131072
    returned(owner, report)
    assert not list((Path(plan.root) / "wav").iterdir())


@pytest.mark.parametrize("scenario", ["start_failure", "abnormal", "hang", "wrong_id", "wrong_generation",
    "duplicate", "malformed", "oversize", "truncated", "eof_alive", "shutdown_hang",
    "late_shutdown", "wrong_claim", "wrong_handle", "wrong_artifact", "error_response"])
def test_failure_does_not_lose_tree_or_pipe_custody(plan, scenario):
    owner = IsolatedWorkerRun()
    report = owner.run(plan, scenario=scenario, timeout=1)
    assert report["status"] != "ok", report
    if scenario in {"hang", "shutdown_hang"}:
        assert report["status"] == "timeout"
    if scenario == "abnormal":
        # The outer venv redirector can still be alive at inner EOF and require kill.
        assert any(code == 7 for _, _, code in report["process_exits"])
    returned(owner, report)


@pytest.mark.parametrize("field,value", [("backend", "real"), ("backend", "REAL"),
    ("python", "relative"), ("python", "C:\\missing\\python.exe"),
    ("entrypoint", "C:\\missing\\worker.py")])
def test_no_real_or_environment_fallback(plan, field, value, monkeypatch):
    monkeypatch.setenv("IRODORI_TTS_PYTHON", sys.executable)
    monkeypatch.setenv("IRODORI_TTS_ROOT", str(Path(__file__).parents[2] / "Irodori-TTS"))
    monkeypatch.setattr(_DiagnosticProcess, "start", lambda *a, **k: pytest.fail("must not start"))
    with pytest.raises(IsolationError):
        IsolatedWorkerRun().run(replace(plan, **{field: value}))
    assert not Path(plan.root).exists()


@pytest.mark.parametrize("point", ["before_create", "created_suspended", "assigned_return_loss", "pipe_partial"])
def test_partial_start_cleanup(plan, monkeypatch, point):
    if point == "pipe_partial":
        original = _Pipes.prepare
        def prepare(pipes):
            original(pipes)
            raise RuntimeError("synthetic-secret")
        monkeypatch.setattr(_Pipes, "prepare", prepare)
    elif point == "assigned_return_loss":
        original = DiagnosticJob.assign_and_resume
        def assign(job, process):
            original(job, process)
            raise RuntimeError("synthetic-secret")
        monkeypatch.setattr(DiagnosticJob, "assign_and_resume", assign)
    else:
        original = _DiagnosticProcess.start
        def start(process, *args, **kwargs):
            if point == "created_suspended":
                original(process, *args, **kwargs)
            raise RuntimeError("synthetic-secret")
        monkeypatch.setattr(_DiagnosticProcess, "start", start)
    owner = IsolatedWorkerRun()
    report = owner.run(plan)
    assert report["status"] == "start_failed" and report["physical_return"]
    assert all(report["pipe_eof"].values()) and report["output_cleaned"]
    assert report["verified_processes"] >= (point in {"created_suspended", "assigned_return_loss"})
    assert owner.process is owner.job is owner.pipes is owner.output is None
    assert "synthetic-secret" not in json.dumps(report)


def test_cancel_reentry_and_delayed_response(plan, monkeypatch):
    owner = IsolatedWorkerRun()
    original = DiagnosticJob.pump
    cancellations = []
    def pump(job, timeout=0):
        result = original(job, timeout)
        if not cancellations and len(job.records) >= 2:
            with pytest.raises(IsolationError, match="active"):
                owner.run(plan)
            with pytest.raises(IsolationError, match="active"):
                owner.cleanup()
            owner.shutdown()
            owner.shutdown()
            cancellations.append(True)
        return result
    monkeypatch.setattr(DiagnosticJob, "pump", pump)
    report = owner.run(plan, scenario="delayed")
    assert cancellations and report["status"] == "cancelled"
    returned(owner, report)
    with pytest.raises(IsolationError, match="shutdown"):
        owner.run(plan)


def test_unknown_return_retains_custody_for_cleanup_retry(plan, monkeypatch):
    owner = IsolatedWorkerRun()
    original = DiagnosticJob.physical_return
    def unknown(*args):
        raise IsolationError("synthetic unknown return")
    monkeypatch.setattr(DiagnosticJob, "physical_return", unknown)
    try:
        with pytest.raises(IsolationError, match="unknown"):
            owner.run(plan, scenario="hang", timeout=.3)
        assert owner.process is not None and owner.job is not None
        assert owner.pipes is not None and owner.output is not None
        assert not owner.physical_return
        with pytest.raises(IsolationError, match="pending"):
            owner.run(plan)
    finally:
        monkeypatch.setattr(DiagnosticJob, "physical_return", original)
        owner.cleanup()
    assert owner.physical_return and all(owner.pipe_eof.values())
    assert owner.process is owner.job is owner.pipes is owner.output is None


def test_cancel_after_artifact_write_rejects_late_success(plan, monkeypatch):
    owner = IsolatedWorkerRun()
    original_pump = DiagnosticJob.pump
    original_close = DiagnosticJob.close
    cancelled, owned_at_return = [], []
    def pump(job, timeout=0):
        result = original_pump(job, timeout)
        if not cancelled and owner.output is not None and owner.output.stat().st_size > 44:
            # Artifact already exists; its writer is still physically owned.
            assert owner.process.poll() is None
            owner.shutdown()
            cancelled.append(True)
        return result
    def close(job):
        assert job.verified
        owned_at_return.append(owner.output.exists())
        original_close(job)
    monkeypatch.setattr(DiagnosticJob, "pump", pump)
    monkeypatch.setattr(DiagnosticJob, "close", close)
    report = owner.run(plan, scenario="delayed_generate")
    assert cancelled and owned_at_return == [True]
    assert report["status"] == "cancelled" and "generate" not in report["completed"]
    returned(owner, report)


def test_failed_artifact_cleanup_retains_only_exact_output(plan, monkeypatch):
    owner = IsolatedWorkerRun()
    unlink = Path.unlink
    def fail(path, *args, **kwargs):
        if path == owner.output:
            raise PermissionError("synthetic cleanup pending")
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", fail)
    try:
        with pytest.raises(WorkerCleanupError) as caught:
            owner.run(plan)
        assert caught.value.primary_status == "ok"
        assert isinstance(owner.cleanup_errors["artifact_unlink"], PermissionError)
        assert owner.physical_return and all(owner.pipe_eof.values())
        assert owner.process is owner.job is owner.pipes is None
        assert owner.output is not None and owner.output.exists()
        with pytest.raises(IsolationError, match="pending"):
            owner.run(plan)
    finally:
        monkeypatch.setattr(Path, "unlink", unlink)
        owner.cleanup()
    assert owner.output is None


@pytest.mark.parametrize("mode", ["short_descendants", "pipe_holder", "outer_exit"])
def test_exact_outer_and_descendant_return_with_independent_handles(plan, monkeypatch, mode):
    original_start, original_close = _DiagnosticProcess.start, DiagnosticJob.close
    retained, kernel = [], None
    def start(process, command, *args, **kwargs):
        command = command[:4] + [str(Path(__file__).with_name("stage_c_tree_worker.py")), mode,
                                 plan.entrypoint, plan.root]
        return original_start(process, command, *args, **kwargs)
    def close(job):
        nonlocal kernel
        kernel = job.kernel
        for record in job.records.values():
            handle = w.HANDLE()
            current = kernel.GetCurrentProcess()
            assert kernel.DuplicateHandle(current, record.handle, current, ctypes.byref(handle), 0, False, 2)
            retained.append(handle)
        original_close(job)
    monkeypatch.setattr(_DiagnosticProcess, "start", start)
    monkeypatch.setattr(DiagnosticJob, "close", close)
    owner = IsolatedWorkerRun()
    try:
        report = owner.run(plan, timeout=2)
        assert report["status"] == ("ok" if mode == "short_descendants" else
                                     "timeout" if mode == "pipe_holder" else "worker_exit"), report
        returned(owner, report)
        assert len(retained) == report["verified_processes"] >= 4
        assert all(kernel.WaitForSingleObject(handle, 0) == 0 for handle in retained)
    finally:
        owner.cleanup()
        for handle in retained:
            assert kernel.CloseHandle(handle)


def test_eof_is_not_process_return(plan):
    owner = IsolatedWorkerRun()
    observed = []
    def inspect(run):
        # Use base interpreter directly: no outer venv redirector retaining stdout.
        run.pipes.send(dict(id="probe", type="preload", output_dir=str(Path(plan.root) / "wav"),
                            character_session_mode="explicit"))
        deadline = time.monotonic() + 3
        while not run.pipes.eof["stdout"]:
            assert time.monotonic() < deadline
            run.job.pump(10)
            run._read()
        observed.append((run.process.poll(), run.job.physical_return(run.process)))
        run.shutdown()
    report = owner.run(replace(plan, python=str(Path(sys._base_executable).resolve())),
                       scenario="eof_alive", _after_start=inspect)
    assert observed == [(None, False)]
    returned(owner, report)


def test_existing_artifacts_and_product_modules_untouched(plan):
    paths = plan.validate()
    sentinel = paths.wav / "existing-owned.wav"
    sentinel.write_bytes(b"existing synthetic owner")
    before = {name for name in sys.modules if name.startswith(("openai", "torch", "irodori_tts"))}
    owner = IsolatedWorkerRun()
    report = owner.run(plan)
    assert report["status"] == "ok"
    assert sentinel.read_bytes() == b"existing synthetic owner"
    assert before == {name for name in sys.modules if name.startswith(("openai", "torch", "irodori_tts"))}
    returned(owner, report)
