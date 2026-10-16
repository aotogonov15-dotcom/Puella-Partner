"""GPUなしのNUL/依存境界と、cleanupから独立した秘匿診断。"""

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

from app.smoke.stage_b_child import diagnose_load
from app.smoke.stage_b_diagnostics import (FailureDiagnostics, GuardRefusal, exception_diagnostic,
                                         valid_diagnostics)
from app.smoke.stage_b_process import DiagnosticJob, FakeLoadRun, _DiagnosticProcess, valid_child_report
from app.smoke.stage_b_measurements import Measurements
from app.smoke.stage_b_real import bind_real_loader
from test_stage_b_preparation import CUDA
from test_stage_b_partial_diagnostics import capture, partial_case, factory, SECRET, RUN_ID, valid, classify
from test_stage_b_components import api


@pytest.mark.parametrize("backend", ["fake", "real"])
def test_cold_dill_import_and_exact_devnull_guard(tmp_path, backend):
    if os.name != "nt" or not CUDA.is_file():
        pytest.skip("Windows dill installation unavailable")
    root = tmp_path / "guard"
    root.mkdir()
    owner = FakeLoadRun()
    code = None
    try:
        owner.job = DiagnosticJob.__new__(DiagnosticJob)
        owner.job.__init__()
        owner.process = _DiagnosticProcess(owner.job.kernel)
        environment = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        owner.process.start([str(CUDA), "-I", "-B", "-S", str(Path(__file__).with_name("stage_b_dependency_probe.py")),
            str(Path(__file__).resolve().parents[1]), str(root), str(CUDA.parent.parent / "Lib" / "site-packages"), backend], root, environment)
        owner.job.assign_and_resume(owner.process)
        deadline = time.monotonic() + 30
        while owner.process.poll() is None:
            assert time.monotonic() < deadline, "dill-only probe timeout"
            owner.job.pump(20)
        code = owner.process.wait()
    finally:
        owner.cleanup()
    assert owner.process is owner.job is None and len(owner.returned_processes) >= 2
    assert code == 0
    result = json.loads((root / "result.json").read_text())
    assert len(result["allowed"]) == 9 and len(result["blocked"]) >= 36
    child = result["report"]
    assert valid_child_report(child, backend="fake", synthetic=True, run_id="d" * 32)
    assert child["status"] == "ok" and child["loaded"] == ["base", "tokenizer", "codec"]
    assert child["failure_diagnostics"] == dict(version=2, primary=None, cleanup=[])
    assert not result["model_imports"] and result["actual_gpu_load_attempts"] == 0
    assert "torch" not in sys.modules


def test_binding_original_saved_before_failing_binder_cleanup(monkeypatch):
    measurements = Measurements(device="cuda:0", mode="fake")
    original = ModuleNotFoundError(SECRET, name="dill")
    secondary = OSError(5, SECRET, SECRET)
    snapshots = []
    class Scope:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            snapshots.append(deepcopy(records[-1]))
            raise secondary
    monkeypatch.setattr(os, "add_dll_directory", lambda _: Scope())
    def importer(name):
        assert name == "torch"
        raise original
    monkeypatch.setattr("app.smoke.stage_b_real.import_module", importer)
    plan = SimpleNamespace(backend="real", synthetic=False, ffmpeg=SECRET)
    records, publish = capture()
    def bind(resources):
        bind_real_loader(plan, measurements)
    assert diagnose_load(plan, None, measurements, bind, publish) == 1
    child = records[-1]
    diagnostic = child["failure_diagnostics"]
    assert diagnostic["primary"]["boundary"] == "dependency_import"
    assert diagnostic["primary"]["dependency"] == "torch"
    assert diagnostic["primary"]["exceptions"][0]["module"] == "dill"
    assert snapshots[0]["failure_kind"] == "dependency" and snapshots[0]["failure_diagnostics"]["cleanup"] == []
    assert snapshots[0]["failure_diagnostics"]["primary"] == diagnostic["primary"]
    assert diagnostic["cleanup"][0]["boundary"] == "binder_cleanup"
    assert diagnostic["cleanup"][0]["exceptions"][0]["errno"] == 5
    assert child["scope_cleanup_status"] == "failed"
    assert classify(child) == "dependency" and all(valid(row) for row in records)
    assert SECRET not in json.dumps(records)


def test_actual_guard_refusal_chain_is_safe_and_survives_scope_cleanup(api):
    selected, loader, measurements = partial_case(api, "base", "python")
    def close():
        raise PermissionError(SECRET)
    def bind(resources):
        resources.native_scope = SimpleNamespace(close=close)
        resources.diagnostics.enter("dependency_import", "torch")
        try:
            raise GuardRefusal("open", "file_boundary", "file")
        except PermissionError as cause:
            raise ImportError(SECRET, name="dill") from cause
    records, publish = capture()
    assert diagnose_load(selected, None, measurements, bind, publish) == 1
    diagnostic = records[-1]["failure_diagnostics"]
    primary = diagnostic["primary"]
    assert primary["boundary"] == "dependency_import" and primary["dependency"] == "torch"
    assert primary["exceptions"][1]["audit_guard"] == dict(event="open", reason="file_boundary", target="file",
        denylist_id="UNKNOWN", match="UNKNOWN", source="UNKNOWN")
    assert primary["exceptions"][1]["relation"] == "cause" and primary["exceptions"][1]["parent"] == 0
    assert diagnostic["cleanup"][0]["boundary"] == "native_scope_cleanup"
    assert all(valid(row) for row in records) and SECRET not in json.dumps(records)


@pytest.mark.parametrize("stage", ["base", "tokenizer", "codec"])
def test_partial_stage_diagnostic_precedes_cleanup_and_preserves_secondary(api, stage):
    selected, loader, measurements = partial_case(api, stage, "python")
    snapshots = []
    def close(slot):
        snapshots.append(deepcopy(records[-1]))
        raise OSError(28, SECRET, SECRET)
    loader.close = close
    records, publish = capture()
    diagnose_load(selected, None, measurements, factory(loader), publish)
    diagnostic = records[-1]["failure_diagnostics"]
    assert diagnostic["primary"]["boundary"] == stage + "_load"
    assert snapshots[0]["failure_diagnostics"]["primary"] == diagnostic["primary"]
    assert diagnostic["cleanup"][0]["boundary"] == stage + "_cleanup"
    assert diagnostic["cleanup"][0]["exceptions"][0]["errno"] == 28
    assert all(valid(row) for row in records) and SECRET not in json.dumps(records)


def test_context_codes_cycles_and_unknown_identifiers_are_bounded_and_redacted():
    # Do not call custom str/repr, or trust arbitrary identifier-looking secrets.
    class PrivateException(Exception):
        def __str__(self):
            raise AssertionError("exception string exposed")
    PrivateException.__name__ = SECRET
    original = PrivateException(SECRET)
    nested = ModuleNotFoundError(SECRET, name=SECRET)
    original.__context__, nested.__cause__ = nested, original
    diagnostic = FailureDiagnostics()
    diagnostic.remember(original)
    result = diagnostic.report()
    assert valid_diagnostics(result) and result["primary"]["chain_truncated"]
    nodes = result["primary"]["exceptions"]
    assert nodes[0]["exception_type"] == "OTHER" and nodes[1]["module"] is None
    assert nodes[1]["relation"] == "context" and SECRET not in json.dumps(result)
    error = OSError(5, SECRET, SECRET)
    error.winerror = 123
    node = exception_diagnostic(error, "make_loader")["exceptions"][0]
    assert node["errno"] == 5 and node["winerror"] == 123
    guard = exception_diagnostic(GuardRefusal(SECRET, SECRET, SECRET), "make_loader")
    assert guard["exceptions"][0]["audit_guard"] == dict(event="UNKNOWN", reason="UNKNOWN", target="UNKNOWN",
        denylist_id="UNKNOWN", match="UNKNOWN", source="UNKNOWN")
    assert SECRET not in json.dumps(guard)


@pytest.mark.parametrize("fault", [RuntimeError(SECRET), SystemExit(7), KeyboardInterrupt()])
def test_publication_failure_cannot_erase_original_or_interrupt_cleanup(api, fault):
    selected, loader, measurements = partial_case(api, "codec", "exit2")
    records = []
    def publish(report, code):
        if code is None:
            raise fault
        records.append(deepcopy(dict(report, python_exit=code, run_id=RUN_ID)))
    assert diagnose_load(selected, None, measurements, factory(loader), publish) == 2
    assert loader.closed == ["codec", "tokenizer", "base"]
    assert records[-1]["failure_diagnostics"]["primary"]["exceptions"][0]["exception_type"] == "SystemExit"
    assert classify(records[-1]) == "python_exit" and SECRET not in json.dumps(records)


@pytest.mark.parametrize("damage", [
    {"version": True}, {"unexpected": SECRET}, {"primary": {"boundary": SECRET}},
    {"cleanup": [SECRET]}, {"cleanup": {}}, {"primary": []}])
def test_parent_rejects_invalid_diagnostic_schema(api, damage):
    selected, loader, measurements = partial_case(api, "base", "python")
    records, publish = capture()
    diagnose_load(selected, None, measurements, factory(loader), publish)
    child = records[-1]
    child["failure_diagnostics"].update(damage)
    assert not valid(child) and classify(child) == "UNKNOWN"
