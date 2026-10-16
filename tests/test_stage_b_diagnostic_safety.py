"""Astra P1: 診断property/構築/publication失敗でcleanupを止めない。GPUなし。"""

from copy import deepcopy
import json
import os
from types import SimpleNamespace

import pytest

from app.smoke import stage_b_child as child
from app.smoke import stage_b_diagnostics as diagnostics
from app.smoke.stage_b_real import bind_real_loader
from test_stage_b_components import api
from test_stage_b_partial_diagnostics import (SECRET, RUN_ID, capture, partial_case, factory, valid, classify)


class PoisonProperty:
    reads = 0

    @property
    def errno(self):
        self.reads += 1
        raise RuntimeError(SECRET)

    def __str__(self):
        raise AssertionError("private exception string read")

    def __repr__(self):
        raise AssertionError("private exception repr read")


class PoisonImport(PoisonProperty, ImportError):
    pass


class PoisonClose(PoisonProperty, RuntimeError):
    pass


def assert_safe(records):
    assert records and all(valid(row) for row in records)
    assert SECRET not in json.dumps(records)
    assert "physical_return" not in records[-1]


def test_astra_a_binder_property_failure_keeps_original_and_closes_once(api, monkeypatch):
    selected, loader, measurements = partial_case(api, "base", "python")
    selected.ffmpeg = SECRET
    original = PoisonImport(SECRET, name="dill")
    closed, raised, before_close = [], [], []
    class Scope:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            before_close.append(deepcopy(records[-1]))
            closed.append("dll")
    monkeypatch.setattr(os, "add_dll_directory", lambda _: Scope())
    def importer(name):
        assert name == "torch"
        raise original
    monkeypatch.setattr("app.smoke.stage_b_real.import_module", importer)
    def bind(resources):
        try:
            bind_real_loader(selected, measurements)
        except BaseException as error:
            raised.append(error)
            raise
    records, publish = capture()
    assert child.diagnose_load(selected, None, measurements, bind, publish) == 1
    assert raised == [original] and closed == ["dll"] and original.reads == 1
    assert before_close[0]["failure_kind"] == "dependency"
    assert classify(records[-1]) == "dependency"
    assert records[-1]["failure_diagnostics"]["primary"]["exceptions"][0]["exception_type"] == "UNKNOWN"
    assert_safe(records)


@pytest.mark.parametrize("load_failure", [False, True])
def test_astra_b_codec_diagnostic_failure_attempts_all_remaining_closes(api, load_failure):
    selected, loader, measurements = partial_case(api, "codec", "python")
    if not load_failure:
        api.Codec.load = lambda **kwargs: SimpleNamespace(latent_dim=32)
    original_close, visited, errors = loader.close, [], []
    def close(slot):
        visited.append(slot.stage)
        if slot.stage in {"codec", "tokenizer"}:
            error = PoisonClose(SECRET)
            errors.append(error)
            raise error
        original_close(slot)
    loader.close = close
    records, publish = capture()
    assert child.diagnose_load(selected, None, measurements, factory(loader), publish) == 1
    final = records[-1]
    assert visited == final["cleanup_attempted"] == ["codec", "tokenizer", "base"]
    assert final["cleanup_failed"] == ["codec", "tokenizer"] and final["closed"] == ["base"]
    assert all(error.reads == 1 for error in errors)
    assert classify(final) == ("load_exception" if load_failure else "cleanup_failure")
    assert len(final["failure_diagnostics"]["cleanup"]) == 2
    assert_safe(records)


def test_astra_c_native_scope_diagnostic_failure_still_closes_gpu(api):
    selected, loader, measurements = partial_case(api, "base", "python")
    visited = []
    secondary = PoisonClose(SECRET)
    def native_close():
        visited.append("native")
        raise secondary
    def gpu_close():
        visited.append("gpu")
    def bind(resources):
        resources.native_scope = SimpleNamespace(close=native_close)
        resources.gpu = SimpleNamespace(close=gpu_close)
        raise ImportError(SECRET, name="dill")
    records, publish = capture()
    assert child.diagnose_load(selected, None, measurements, bind, publish) == 1
    assert visited == ["native", "gpu"] and secondary.reads == 1
    assert records[-1]["scope_cleanup_status"] == "failed" and classify(records[-1]) == "dependency"
    assert_safe(records)


def test_astra_d_checkpoint_construction_failure_uses_fallback_and_keeps_cleanup(api, monkeypatch):
    selected, loader, measurements = partial_case(api, "base", "python")
    visited = []
    def bind(resources):
        resources.native_scope = SimpleNamespace(close=lambda: visited.append("native"))
        resources.gpu = SimpleNamespace(close=lambda: visited.append("gpu"))
        raise ImportError(SECRET, name="dill")
    def broken(*args):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(child, "asdict", broken)
    records, publish = capture()
    assert child.diagnose_load(selected, None, measurements, bind, publish) == 1
    assert visited == ["native", "gpu"] and classify(records[-1]) == "dependency"
    assert all(row["report_status"]["record"] == "fallback" for row in records)
    assert_safe(records)


@pytest.mark.parametrize("fault_at", ["construction", "publication"])
def test_successful_operation_with_failed_report_is_never_reported_as_success(api, monkeypatch, fault_at):
    selected, loader, measurements = partial_case(api, "codec", "python")
    api.Codec.load = lambda **kwargs: SimpleNamespace(latent_dim=32)
    if fault_at == "construction":
        monkeypatch.setattr(child, "asdict", lambda *_: (_ for _ in ()).throw(RuntimeError(SECRET)))
    records, capture_report = capture()
    def publish(report, code):
        if fault_at == "publication" and code is not None and report["report_status"]["record"] == "primary":
            raise OSError(SECRET)
        capture_report(report, code)
    assert child.diagnose_load(selected, None, measurements, factory(loader), publish) == 1
    final = records[-1]
    assert final["report_status"] == dict(record="fallback", operation_status="ok")
    assert final["status"] == "failed" and classify(final) == "diagnostic_failure"
    assert final["loaded"] == ["base", "tokenizer", "codec"] and final["closed"] == ["codec", "tokenizer", "base"]
    assert_safe(records)


@pytest.mark.parametrize("exit_failure", [False, True])
def test_both_publications_fail_but_all_cleanup_and_original_exit_survive(api, exit_failure):
    selected, loader, measurements = partial_case(api, "codec", "exit2" if exit_failure else "python")
    if not exit_failure:
        api.Codec.load = lambda **kwargs: SimpleNamespace(latent_dim=32)
    def unavailable(*args):
        raise PoisonClose(SECRET)
    assert child.diagnose_load(selected, None, measurements, factory(loader), unavailable) == (2 if exit_failure else 1)
    assert loader.closed == ["codec", "tokenizer", "base"]


def test_diagnostic_builder_failure_is_bounded_and_does_not_reread_error(monkeypatch):
    original = PoisonImport(SECRET)
    def broken(*args):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(diagnostics, "exception_diagnostic", broken)
    owner = diagnostics.FailureDiagnostics()
    owner.remember(original)
    owner.remember(original)
    owner.cleanup_failure("codec_cleanup", original)
    value = owner.report()
    assert original.reads == 0 and diagnostics.valid_diagnostics(value)
    assert value["primary"]["exceptions"][0]["exception_type"] == "UNKNOWN"
    assert len(value["cleanup"]) == 1 and SECRET not in json.dumps(value)


@pytest.mark.parametrize("kind,expected,code", [("dependency", "dependency", 1), ("oom", "cuda_oom", 1),
                                               ("exit", "python_exit", 2)])
def test_poisoned_details_do_not_control_original_classification(api, kind, expected, code):
    class PoisonOOM(PoisonProperty, Exception):
        pass
    class PoisonExit(PoisonProperty, SystemExit):
        pass
    selected, loader, measurements = partial_case(api, "base", "python")
    measurements.torch = SimpleNamespace(cuda=SimpleNamespace(OutOfMemoryError=PoisonOOM, is_initialized=lambda: False))
    original = {"dependency": PoisonImport(SECRET), "oom": PoisonOOM(SECRET), "exit": PoisonExit(2)}[kind]
    def bind(resources):
        raise original
    records, publish = capture()
    assert child.diagnose_load(selected, None, measurements, bind, publish) == code
    assert original.reads == 1 and classify(records[-1]) == expected
    assert_safe(records)


def test_binder_cleanup_failure_fact_does_not_depend_on_detail_report(api, monkeypatch):
    selected, loader, measurements = partial_case(api, "base", "python")
    selected.ffmpeg = SECRET
    closes = []
    class Scope:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            closes.append("dll")
            raise PoisonClose(SECRET)
    monkeypatch.setattr(os, "add_dll_directory", lambda _: Scope())
    monkeypatch.setattr("app.smoke.stage_b_real.import_module", lambda _: (_ for _ in ()).throw(ImportError(SECRET)))
    monkeypatch.setattr(diagnostics.FailureDiagnostics, "report", lambda _: (_ for _ in ()).throw(RuntimeError(SECRET)))
    def bind(resources):
        bind_real_loader(selected, measurements)
    records, publish = capture()
    assert child.diagnose_load(selected, None, measurements, bind, publish) == 1
    assert closes == ["dll"] and records[-1]["scope_cleanup_status"] == "failed"
    assert classify(records[-1]) == "dependency"
    assert_safe(records)


def test_failed_serialization_removes_only_own_pending_and_allows_fallback(tmp_path, api):
    selected, loader, measurements = partial_case(api, "base", "python")
    records, publish = capture()
    child.diagnose_load(selected, None, measurements, factory(loader), publish)
    paths = SimpleNamespace(logs=tmp_path, inside=lambda p: p)
    name = RUN_ID + ".json"
    child.write_report(paths, name, records[-1], 1)
    before = (tmp_path / name).read_bytes()
    with pytest.raises(TypeError):
        child.write_report(paths, name, dict(records[-1], unsupported=object()), 1)
    assert (tmp_path / name).read_bytes() == before
    assert not (tmp_path / (name + ".pending")).exists()
    child.write_report(paths, name, records[-1], 1)
    assert valid(json.loads((tmp_path / name).read_text()))


@pytest.mark.parametrize("damage", [None, {}, {"record": "fallback", "operation_status": "ok"},
    {"record": "primary", "operation_status": "failed", "secret": SECRET}])
def test_parent_rejects_invalid_or_contradictory_publication_metadata(api, damage):
    selected, loader, measurements = partial_case(api, "codec", "python")
    api.Codec.load = lambda **kwargs: SimpleNamespace(latent_dim=32)
    records, publish = capture()
    child.diagnose_load(selected, None, measurements, factory(loader), publish)
    final = dict(records[-1], report_status=damage)
    assert not valid(final) and classify(final) == "UNKNOWN"


def test_classification_uses_actual_type_without_exception_class_property(api):
    class PoisonClass(PoisonImport):
        def __getattribute__(self, name):
            if name == "__class__":
                raise RuntimeError(SECRET)
            return super().__getattribute__(name)
    selected, loader, measurements = partial_case(api, "base", "python")
    def bind(resources):
        raise PoisonClass(SECRET)
    records, publish = capture()
    assert child.diagnose_load(selected, None, measurements, bind, publish) == 1
    assert classify(records[-1]) == "dependency"
    assert_safe(records)


@pytest.mark.parametrize("original_failure", [False, True])
def test_final_report_observation_failure_is_protected(api, monkeypatch, original_failure):
    selected, loader, measurements = partial_case(api, "codec", "python")
    if not original_failure:
        api.Codec.load = lambda **kwargs: SimpleNamespace(latent_dim=32)
    def inaccessible(_):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(type(measurements), "valid", property(inaccessible), raising=False)
    records, publish = capture()
    assert child.diagnose_load(selected, None, measurements, factory(loader), publish) == 1
    assert loader.closed == ["codec", "tokenizer", "base"]
    assert classify(records[-1]) == ("load_exception" if original_failure else "diagnostic_failure")
    assert records[-1]["report_status"]["operation_status"] == ("failed" if original_failure else "ok")
    assert_safe(records)
