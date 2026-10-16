"""Astraの9反例とcleanupの独立性。実ComponentLoader＋合成APIのみ。"""

from copy import deepcopy
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

import pytest

from app.smoke.stage_b import STAGES
from app.smoke.stage_b_child import diagnose_load, write_report
from app.smoke.stage_b_components import ComponentLoader
from app.smoke.stage_b_measurements import Measurements
from app.smoke.stage_b_process import classify_failure, valid_child_report
from test_stage_b_components import api


RUN_ID = "b" * 32
SECRET = "synthetic-private-path-api-key-conversation-audio"


class FakeOOM(Exception):
    pass


def partial_case(api, stage, kind):
    error = {"python": RuntimeError(SECRET), "oom": FakeOOM(SECRET), "exit2": SystemExit(2)}[kind]
    def fail(*args, **kwargs):
        raise error
    if stage == "base":
        api.Model.to = fail
    elif stage == "tokenizer":
        api.Tokenizer.from_pretrained = fail
    else:
        api.Codec.load = fail
    loader = ComponentLoader(api, watermark="disabled")
    selected = SimpleNamespace(device="cuda:0", dtype="bf16", backend="real", synthetic=False,
        validate=lambda **kw: SimpleNamespace(_stage_b_assets={s: [Path("synthetic") / s / "asset"] for s in STAGES}))
    measurements = Measurements(device="cuda:0", mode="fake")
    measurements.torch = SimpleNamespace(cuda=SimpleNamespace(OutOfMemoryError=FakeOOM, is_initialized=lambda: False))
    return selected, loader, measurements


def capture():
    records = []
    def publish(report, code):
        records.append(deepcopy(dict(report, python_exit=code, run_id=RUN_ID)))
    return records, publish


def factory(loader, scope=None):
    def bind(resources):
        resources.loader, resources.native_scope = loader, scope
    return bind


def classify(child, code=None, outcome="failed", evidence=()):
    return classify_failure(outcome, child["python_exit"] if code is None else code, child, evidence,
                            backend="real", synthetic=False, run_id=RUN_ID)


def valid(child):
    return valid_child_report(child, backend="real", synthetic=False, run_id=RUN_ID)


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("kind,expected,code", [("python", "load_exception", 1), ("oom", "cuda_oom", 1),
                                               ("exit2", "python_exit", 2)])
def test_astra_nine_partial_failures(api, stage, kind, expected, code):
    selected, loader, measurements = partial_case(api, stage, kind)
    records, publish = capture()
    assert diagnose_load(selected, None, measurements, factory(loader), publish) == code
    child = records[-1]
    index = STAGES.index(stage)
    assert child["attempted"] == list(STAGES[:index + 1])
    assert child["loaded"] == loader.loaded == list(STAGES[:index])
    assert child["closed"] == loader.closed == list(reversed(STAGES[:index + 1]))
    assert child["failure_stage"] == stage and child["cleanup_status"] == "complete"
    assert child["failure_kind"] == classify(child) == expected
    assert all(valid(row) for row in records)
    assert child["status"] == "failed" and "physical_return" not in child
    assert SECRET not in json.dumps(records)
    assert "torch" not in sys.modules and "silentcipher" not in sys.modules
    print(json.dumps(dict(stage=stage, child_kind=expected, loaded=child["loaded"],
                          closed=child["closed"], parent_kind=classify(child))))


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("kind,expected", [("python", "load_exception"), ("oom", "cuda_oom"), ("exit2", "python_exit")])
@pytest.mark.parametrize("cleanup_fault", ["exception", "exit", "return_loss", "scope"])
def test_cleanup_failure_does_not_replace_stage_cause(api, stage, kind, expected, cleanup_fault):
    selected, loader, measurements = partial_case(api, stage, kind)
    original = loader.close
    visited = []
    def close(slot):
        visited.append(slot.stage)
        if slot.stage == stage:
            if cleanup_fault == "return_loss":
                original(slot)
            if cleanup_fault == "exit":
                raise SystemExit(3)
            if cleanup_fault != "scope":
                raise OSError(SECRET)
        original(slot)
    loader.close = close
    def close_scope():
        raise RuntimeError(SECRET)
    scope = SimpleNamespace(close=close_scope) if cleanup_fault == "scope" else None
    records, publish = capture()
    diagnose_load(selected, None, measurements, factory(loader, scope), publish)
    child = records[-1]
    assert visited == list(reversed(child["attempted"]))
    assert child["cleanup_status"] == ("complete" if cleanup_fault == "scope" else "failed")
    assert child["scope_cleanup_status"] == ("failed" if cleanup_fault == "scope" else "complete")
    assert classify(child) == expected and all(valid(row) for row in records)
    assert SECRET not in json.dumps(records)


@pytest.mark.parametrize("stage", STAGES)
def test_pending_cleanup_keeps_unfinished_failure_witness(api, stage):
    selected, loader, measurements = partial_case(api, stage, "oom")
    entered, release = threading.Event(), threading.Event()
    original = loader.close
    def close(slot):
        if slot.stage == stage:
            entered.set()
            assert release.wait(10)
        original(slot)
    loader.close = close
    records, publish = capture()
    thread = threading.Thread(target=diagnose_load, args=(selected, None, measurements,
        factory(loader), publish))
    thread.start()
    try:
        assert entered.wait(10)
        pending = deepcopy(records[-1])
        assert valid(pending) and pending["failure_kind"] == "cuda_oom" and pending["failure_stage"] == stage
        assert pending["cleanup_status"] == "pending" and pending["python_exit"] is None
        assert pending["closed"] == [] and pending["cleanup_attempted"] == [stage]
        assert classify(pending, code=124, outcome="timeout") == "timeout"
        assert classify(pending, code=1) == "UNKNOWN"
        assert "physical_return" not in pending
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive() and records[-1]["cleanup_status"] == "complete"
    assert classify(records[-1]) == "cuda_oom" and all(valid(row) for row in records)


@pytest.fixture
def failed_child(api):
    selected, loader, measurements = partial_case(api, "tokenizer", "python")
    records, publish = capture()
    diagnose_load(selected, None, measurements, factory(loader), publish)
    return records[-1]


@pytest.mark.parametrize("damage", [
    {"run_id": "c" * 32}, {"attempted": ["base", "codec"]}, {"loaded": ["base", "tokenizer", "codec"]},
    {"loaded": ["tokenizer"]}, {"failure_stage": "codec"}, {"cleanup_required": ["codec", "tokenizer", "base"]},
    {"closed": ["base", "tokenizer"]}, {"closed": ["tokenizer", "tokenizer"]}, {"closed": ["tokenizer"]},
    {"cleanup_attempted": ["base", "tokenizer"]}, {"cleanup_failed": ["base"]}, {"cleanup_status": "guess"},
    {"status": "ok"}, {"python_exit": True}, {"python_exit": 0}, {"real_model_load": 1},
    {"unexpected": SECRET}, {"loaded": None}, {"failure_kind": []}, {"scope_cleanup_status": None}])
def test_invalid_stage_identity_and_cleanup_witnesses_are_unknown(failed_child, damage):
    child = dict(failed_child, **damage)
    assert classify(child, code=1) == "UNKNOWN"


@pytest.mark.parametrize("code", [0, 2, 93, 0xC0000005])
def test_exit_disagreement_does_not_erase_observed_stage_fact(failed_child, code):
    assert valid(failed_child) and classify(failed_child, code=code) == "UNKNOWN"
    assert failed_child["failure_kind"] == "load_exception"


def test_native_evidence_and_timeout_remain_independent(failed_child):
    assert classify(failed_child, code=0xC0000005) == "UNKNOWN"
    assert classify(failed_child, code=0xC0000005, evidence=((7, 123, 0xC0000005),)) == "native_crash"
    assert classify(failed_child, code=124, outcome="timeout", evidence=((7, 123, 0xC0000005),)) == "timeout"
    assert failed_child["failure_kind"] == "load_exception" and failed_child["cleanup_status"] == "complete"


def test_atomic_checkpoint_and_final_record_share_exact_run(tmp_path, failed_child):
    paths = SimpleNamespace(logs=tmp_path, inside=lambda p: p)
    name = RUN_ID + ".json"
    pending = dict(failed_child, cleanup_status="pending", cleanup_attempted=[], closed=[])
    write_report(paths, name, pending, None)
    assert json.loads((tmp_path / name).read_text()) == pending and valid(pending)
    write_report(paths, name, failed_child, 1)
    assert json.loads((tmp_path / name).read_text()) == failed_child and valid(failed_child)
    assert not (tmp_path / (name + ".pending")).exists()


def test_temporary_publication_loss_keeps_old_record_and_allows_next_checkpoint(tmp_path, failed_child, monkeypatch):
    from app.smoke import stage_b_child
    paths = SimpleNamespace(logs=tmp_path, inside=lambda p: p)
    name = RUN_ID + ".json"
    write_report(paths, name, failed_child, 1)
    old = (tmp_path / name).read_bytes()
    def fail(*args):
        raise PermissionError(SECRET)
    with monkeypatch.context() as patch:
        patch.setattr(stage_b_child.os, "replace", fail)
        with pytest.raises(PermissionError):
            write_report(paths, name, failed_child, None)
    assert (tmp_path / name).read_bytes() == old
    assert not (tmp_path / (name + ".pending")).exists()
    write_report(paths, name, failed_child, 1)
    assert valid(json.loads((tmp_path / name).read_text()))


def test_checkpoint_io_failure_cannot_mask_original_or_skip_cleanup(api):
    selected, loader, measurements = partial_case(api, "codec", "exit2")
    final = []
    def publish(report, code):
        if code is None:
            raise PermissionError(SECRET)
        final.append(deepcopy(dict(report, python_exit=code, run_id=RUN_ID)))
    assert diagnose_load(selected, None, measurements, factory(loader), publish) == 2
    assert loader.closed == list(reversed(STAGES))
    assert classify(final[-1]) == "python_exit" and SECRET not in json.dumps(final)


@pytest.mark.parametrize("scope_failure", [False, True])
def test_cleanup_failure_without_load_failure_is_never_success(api, scope_failure):
    selected, loader, measurements = partial_case(api, "codec", "python")
    api.Codec.load = lambda **kwargs: SimpleNamespace(latent_dim=32)
    def fail(*args):
        raise OSError(SECRET)
    if not scope_failure:
        loader.close = fail
    records, publish = capture()
    scope = SimpleNamespace(close=fail) if scope_failure else None
    assert diagnose_load(selected, None, measurements, factory(loader, scope), publish) == 1
    child = records[-1]
    assert child["loaded"] == list(STAGES) and child["failure_stage"] is None
    assert child["failure_kind"] == classify(child) == "cleanup_failure"
    assert child["status"] == "failed" and all(valid(row) for row in records)


@pytest.mark.parametrize("kind,expected", [("python", "load_exception"), ("oom", "cuda_oom"), ("exit2", "python_exit")])
def test_measurement_failure_does_not_replace_load_failure(api, kind, expected):
    selected, loader, measurements = partial_case(api, "base", kind)
    measurements.valid = False
    records, publish = capture()
    diagnose_load(selected, None, measurements, factory(loader), publish)
    assert records[-1]["measurements_valid"] is False and classify(records[-1]) == expected


def test_binding_failure_before_first_stage_does_not_invent_stages(api):
    selected, loader, measurements = partial_case(api, "base", "python")
    def bind(resources):
        raise ImportError(SECRET)
    records, publish = capture()
    assert diagnose_load(selected, None, measurements, bind, publish) == 1
    child = records[-1]
    assert child["attempted"] == child["loaded"] == child["closed"] == []
    assert child["failure_stage"] is None and child["cleanup_status"] == "not_started"
    assert classify(child) == "dependency" and all(valid(row) for row in records)


def test_binding_failure_with_scope_close_failure_keeps_original_cause(api):
    selected, loader, measurements = partial_case(api, "base", "python")
    closed = []
    def close():
        closed.append(True)
        raise RuntimeError(SECRET)
    def bind(resources):
        resources.gpu = SimpleNamespace(close=close)
        raise ImportError(SECRET)
    records, publish = capture()
    assert diagnose_load(selected, None, measurements, bind, publish) == 1
    child = records[-1]
    assert closed == [True] and child["scope_cleanup_status"] == "failed"
    assert classify(child) == "dependency" and child["attempted"] == [] and all(valid(row) for row in records)
