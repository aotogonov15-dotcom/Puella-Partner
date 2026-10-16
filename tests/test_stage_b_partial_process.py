"""実OS treeと実ComponentLoader＋合成APIで部分失敗を検証する。GPU/APIなし。"""

import ctypes
from ctypes import wintypes as w
import json
from pathlib import Path

import pytest

from app.smoke.paths import IsolationError
from app.smoke.stage_b import STAGES
from app.smoke.stage_b_process import DiagnosticJob, FakeLoadRun, _DiagnosticProcess
from test_stage_b_preparation import cache, paths, plan


def inject(monkeypatch, stage, kind, cleanup):
    original = _DiagnosticProcess.start
    names = []
    def start(process, command, *args):
        names.append(command[-2])
        return original(process, command[:4] + [str(Path(__file__).with_name("stage_b_partial_probe.py")),
            stage, kind, cleanup] + command[5:], *args)
    monkeypatch.setattr(_DiagnosticProcess, "start", start)
    return names


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("kind,expected,code", [("python", "load_exception", 1), ("oom", "cuda_oom", 1),
                                               ("exit2", "python_exit", 2)])
def test_partial_failure_exact_tree_return(plan, monkeypatch, stage, kind, expected, code):
    inject(monkeypatch, stage, kind, "complete")
    owner = FakeLoadRun()
    external = []
    kernel = None
    def retain(run):
        nonlocal kernel
        kernel = run.job.kernel
        original = run.job.close
        def close():
            for record in run.job.records.values():
                handle = w.HANDLE()
                current = kernel.GetCurrentProcess()
                assert kernel.DuplicateHandle(current, record.handle, current, ctypes.byref(handle), 0, False, 2)
                external.append(handle)
            original()
        run.job.close = close
    try:
        report = owner.run(plan, _after_start=retain)
        assert report["failure_kind"] == expected and report["native_exit"] == code
        child = report["load_diagnostics"]
        assert child["loaded"] == list(STAGES[:STAGES.index(stage)])
        assert child["failure_stage"] == stage and child["cleanup_status"] == "complete"
        assert report["physical_return"] and owner.process is owner.job is None
        assert len(external) == report["verified_processes"] >= 2
        assert all(kernel.WaitForSingleObject(handle, 0) == 0 for handle in external)
        assert report["native_exceptions"] == [] and not report["child_report"]
        assert "synthetic-secret" not in json.dumps(report)
    finally:
        owner.cleanup()
        for handle in external:
            assert kernel.CloseHandle(handle)


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("cleanup", ["failed", "hang"])
def test_partial_failure_cleanup_and_os_return_are_independent(plan, monkeypatch, stage, cleanup):
    inject(monkeypatch, stage, "oom", cleanup)
    owner = FakeLoadRun()
    report = owner.run(plan, timeout=3 if cleanup == "hang" else 30)
    child = report["load_diagnostics"]
    assert child["failure_kind"] == "cuda_oom" and child["failure_stage"] == stage
    assert child["cleanup_status"] == ("failed" if cleanup == "failed" else "pending")
    assert report["failure_kind"] == ("cuda_oom" if cleanup == "failed" else "timeout")
    assert child["python_exit"] == (1 if cleanup == "failed" else None)
    assert report["physical_return"] and owner.process is owner.job is None
    assert report["verified_processes"] >= 2 and not report["child_report"]


def test_repeated_run_rejects_previous_generation_witness(plan, monkeypatch):
    names = inject(monkeypatch, "tokenizer", "python", "complete")
    owner = FakeLoadRun()
    first = owner.run(plan)
    assert first["failure_kind"] == "load_exception"
    original = DiagnosticJob.close
    def replace_witness(job):
        original(job)
        target = Path(plan.root) / "diagnostics" / names[-1]
        target.write_text(json.dumps(first["load_diagnostics"]), encoding="utf-8")
    monkeypatch.setattr(DiagnosticJob, "close", replace_witness)
    second = owner.run(plan)
    assert names[0] != names[1]
    assert second["failure_kind"] == "UNKNOWN" and second["load_diagnostics"] is None
    assert second["physical_return"] and second["status"] != "ok"


def test_shutdown_reentry_while_partial_cleanup_pending(plan, monkeypatch):
    names = inject(monkeypatch, "base", "exit2", "hang")
    owner = FakeLoadRun()
    original = DiagnosticJob.pump
    shutdown = []
    def pump(job, timeout=0):
        result = original(job, timeout)
        marker = Path(plan.root) / "diagnostics" / (names[-1] + ".cleanup-entered")
        if not shutdown and marker.exists():
            with pytest.raises(IsolationError, match="active"):
                owner.run(plan)
            with pytest.raises(IsolationError, match="active"):
                owner.cleanup()
            owner.shutdown()
            owner.shutdown()
            shutdown.append(True)
        return result
    monkeypatch.setattr(DiagnosticJob, "pump", pump)
    report = owner.run(plan)
    assert shutdown and report["failure_kind"] == "shutdown" and report["physical_return"]
    assert report["load_diagnostics"]["failure_kind"] == "python_exit"
    assert report["load_diagnostics"]["cleanup_status"] == "pending"
    owner.shutdown()
    with pytest.raises(IsolationError, match="shutdown"):
        owner.run(plan)


@pytest.mark.parametrize("fault", ["diagnostic_failure", "report_failure", "publication_failure"])
def test_p1_diagnostic_failures_preserve_exact_tree_return_and_parent_refusal(plan, monkeypatch, fault):
    inject(monkeypatch, "codec", "oom", fault)
    owner = FakeLoadRun()
    report = owner.run(plan)
    assert report["physical_return"] and owner.process is owner.job is None
    assert report["verified_processes"] >= 2 and report["native_exceptions"] == []
    assert report["native_exit"] == 1 and report["status"] == "failed" and not report["child_report"]
    if fault == "publication_failure":
        assert report["failure_kind"] == "UNKNOWN" and report["load_diagnostics"] is None
    else:
        assert report["failure_kind"] == "cuda_oom"
        child = report["load_diagnostics"]
        assert child["cleanup_attempted"] == ["codec", "tokenizer", "base"]
        assert child["closed"] == (["tokenizer", "base"] if fault == "diagnostic_failure" else ["codec", "tokenizer", "base"])
        assert child["report_status"]["record"] == ("primary" if fault == "diagnostic_failure" else "fallback")
    assert "synthetic-secret" not in json.dumps(report)
