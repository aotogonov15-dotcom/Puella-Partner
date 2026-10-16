"""終了原因とexact OS帰還を別々に検証する。実モデル/GPUは使わない。"""

import json
from pathlib import Path
from types import SimpleNamespace
import threading
import ctypes
from ctypes import wintypes as w

import pytest

from app.smoke.stage_b_process import (DiagnosticJob, FakeLoadRun, _DebugEvent,
                                       _ProcessRecord, classify_failure)
from test_stage_b_preparation import cache, paths, plan

RUN_ID = "a" * 32


def test_python_preflight_refusal(plan):
    def invalidate(owner):
        target = Path(plan.root) / "stage-b-plan.json"
        value = json.loads(target.read_text(encoding="utf-8"))
        value["backend"] = "invalid-review-probe"
        target.write_text(json.dumps(value), encoding="utf-8")
    owner = FakeLoadRun()
    report = owner.run(plan, _after_start=invalidate)
    assert report["native_exit"] == 2 and report["physical_return"]
    assert owner.process is owner.job is None
    assert report["failure_kind"] == "preflight_refused"
    assert report["native_exceptions"] == [] and not report["child_report"]


@pytest.mark.parametrize("scenario,kind,code", [("exit2", "python_exit", 2),
    ("failure", "load_exception", 1), ("abnormal", "UNKNOWN", 93),
    ("native_exception", "native_crash", None)])
def test_fake_exit_evidence_and_physical_return(plan, scenario, kind, code):
    owner = FakeLoadRun()
    report = owner.run(plan, scenario=scenario)
    assert report["failure_kind"] == kind, report
    assert report["physical_return"] and owner.process is owner.job is None
    assert report["verified_processes"] == len(owner.returned_processes) >= 2
    if code is not None:
        assert report["native_exit"] == code and not report["native_exceptions"]
    else:
        assert len(report["native_exceptions"]) == 1
        assert report["native_exceptions"][0]["code"] == report["windows_exit_hex"]
    assert not report["silentcipher_checkpoint_loaded"] and not report["real_model_load"]


@pytest.mark.parametrize("code", [0, 1, 2, 93, 0xC0000005, 0xC0000409])
def test_exit_code_without_witness_is_unknown(code):
    assert classify_failure("abnormal", code, None, (), backend="fake", synthetic=True, run_id=RUN_ID) == "UNKNOWN"


def test_python_witness_must_match_exit_and_schema():
    child = dict(status="refused", failure_kind="preflight_refused", watermark="disabled",
                 silentcipher_checkpoint_loaded=False, real_model_load=False, python_exit=2, run_id=RUN_ID)
    classify = lambda code, value: classify_failure("abnormal", code, value, (), backend="fake", synthetic=True, run_id=RUN_ID)
    assert classify(2, child) == "preflight_refused"
    assert classify(93, child) == "UNKNOWN"
    assert classify(2, dict(child, python_exit=True)) == "UNKNOWN"
    assert classify(2, dict(child, unexpected=True)) == "UNKNOWN"
    assert classify_failure("timeout", 124, child, ((1, 2, 3),), backend="fake", synthetic=True, run_id=RUN_ID) == "timeout"


@pytest.mark.parametrize("first_chance,code", [(1, 0xC0000005), (0, 0xC0000005),
                                            (1, 0x80000003), (0, 0x80000003)])
def test_debugger_retains_only_second_chance(first_chance, code):
    job = DiagnosticJob.__new__(DiagnosticJob)
    job._thread = threading.get_ident()
    job.records = {7: _ProcessRecord(7)}
    job._event = _DebugEvent()
    job._event.code, job._event.pid, job._event.tid = 1, 7, 8
    job._event.data.exception.first_chance = first_chance
    job._event.data.exception.record.code = code
    job._event_processed = False
    statuses = []
    job.kernel = SimpleNamespace(ContinueDebugEvent=lambda pid, tid, status: statuses.append(status) or True)
    assert job.pump()
    assert job.records[7].second_chance == (set() if first_chance else {code})
    assert statuses == [0x10002 if first_chance and code == 0x80000003 else 0x80010001]


@pytest.mark.parametrize("second,exit_code,kernel_code,known,expected", [
    (set(), 0xC0000005, 0xC0000005, True, False),
    ({0xC0000005}, 93, 93, True, False),
    ({0xC0000005}, 0xC0000005, 93, True, False),
    ({0xC0000005}, 0xC0000005, 0xC0000005, False, False),
    ({0xC0000005}, 0xC0000005, 0xC0000005, True, True)])
def test_native_exception_requires_same_exact_record_and_kernel_exit(second, exit_code, kernel_code, known, expected):
    job = DiagnosticJob.__new__(DiagnosticJob)
    record = _ProcessRecord(7)
    record.second_chance, record.exit_code = second, exit_code
    record.created.dwLowDateTime = 123
    job.records, job.verified = {7: record}, True
    def read(handle, target):
        ctypes.cast(target, ctypes.POINTER(w.DWORD)).contents.value = kernel_code
        return known
    job.kernel = SimpleNamespace(GetExitCodeProcess=read)
    assert job.exception_evidence() == (((7, 123, exit_code),) if expected else ())
