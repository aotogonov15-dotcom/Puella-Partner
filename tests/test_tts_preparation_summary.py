import json

import pytest

from app.smoke.stage_b_diagnostics import copy_manifest_summary, gpu_inventory_summary
from scripts import summarize_tts_preparation as reader

PRIVATE = "SYNTHETIC_PRIVATE_METADATA_DO_NOT_PRINT"


class Poison:
    def __str__(self):
        raise AssertionError(PRIVATE)

    __repr__ = __str__


def test_known_failure_is_not_success_from_observed_label():
    result = gpu_inventory_summary(dict(result="OBSERVED", returned=True, exit_code=255,
        stdout="Failed to initialize NVML: Unknown Error\n", stderr=PRIVATE,
        path=Poison(), sha256=Poison(), uuid=Poison()))
    assert result == dict(status="FAILED", exit_code=255, returned=True, error="NVML_UNKNOWN_ERROR")
    assert PRIVATE not in json.dumps(result)


@pytest.mark.parametrize("record", [None, [], {"exit_code": True, "returned": True},
    {"exit_code": 255, "returned": "yes"}, {"exit_code": 0, "returned": False}])
def test_unknown_return_never_becomes_completed(record):
    assert gpu_inventory_summary(record)["status"] == "UNKNOWN"


def test_zero_exit_is_observation_only_and_contradictory_failure_stays_unknown():
    assert gpu_inventory_summary(dict(returned=True, exit_code=0, stdout=PRIVATE))["status"] == "EXIT_ZERO"
    assert gpu_inventory_summary(dict(returned=True, exit_code=0,
        stdout="Failed to initialize NVML: Unknown Error"))["status"] == "UNKNOWN"
    result = gpu_inventory_summary(dict(returned=True, exit_code=255, stdout=PRIVATE))
    assert result["error"] == "UNKNOWN" and PRIVATE not in json.dumps(result)


def test_copy_summary_does_not_inspect_paths_or_claim_integrity():
    result = copy_manifest_summary(dict(files=[dict(size=12, path=Poison(),
        sha256=Poison(), observed_identity=Poison())]))
    assert result == dict(recorded_files=1, recorded_bytes=12)


@pytest.mark.parametrize("files", [[dict(size=True)], [dict(size=-1)], [dict(size=2**40+1)],
    [dict(size=1)]*26, [Poison()], None])
def test_bad_copy_metadata_is_unknown(files):
    assert copy_manifest_summary(dict(files=files))["recorded_files"] == "UNKNOWN"


def test_cli_only_reads_fixed_evidence_names_and_does_not_follow_record_references(tmp_path, capsys):
    (tmp_path/"gpu-inventory.private.json").write_text(json.dumps(dict(returned=True,
        exit_code=255, stdout="Failed to initialize NVML: Unknown Error", uuid=PRIVATE)), encoding="utf-8")
    (tmp_path/"copied-inputs.private.json").write_text(json.dumps(dict(files=[dict(size=12,
        path=str(tmp_path/PRIVATE), sha256=PRIVATE, observed_identity=PRIVATE)])), encoding="utf-8")
    before = {p.name:p.read_bytes() for p in tmp_path.iterdir()}
    assert reader.main([str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert PRIVATE not in output and str(tmp_path) not in output
    assert json.loads(output)["gpu"]["status"] == "FAILED"
    assert {p.name:p.read_bytes() for p in tmp_path.iterdir()} == before


def test_read_failures_never_print_exception_or_contents(tmp_path, monkeypatch, capsys):
    for name in ("gpu-inventory.private.json", "copied-inputs.private.json"):
        (tmp_path/name).write_text("{}", encoding="utf-8")
    calls = []
    def failed(*args, **kwargs):
        calls.append(True)
        raise OSError(PRIVATE)
    monkeypatch.setattr(type(tmp_path), "open", failed)
    assert reader.main([str(tmp_path)]) == 1
    assert len(calls) == 2
    assert PRIVATE not in capsys.readouterr().out


def test_malformed_and_oversized_records_are_bounded(tmp_path):
    path = tmp_path/"gpu-inventory.private.json"
    path.write_text(PRIVATE, encoding="utf-8")
    assert reader.summarize(tmp_path)["gpu"]["status"] == "UNKNOWN"
    path.write_bytes(b" " * (reader.MAX_RECORD_BYTES+1))
    assert not reader.summarize(tmp_path)["records_read"]


def test_reparse_record_is_refused_before_open(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(type(tmp_path), "lstat", lambda *_: SimpleNamespace(st_mode=0, st_file_attributes=0x400))
    monkeypatch.setattr(type(tmp_path), "open", lambda *_: pytest.fail("aliased record opened"))
    assert reader._record(tmp_path, "gpu-inventory.private.json") is None
