"""Freeze or verify the playback-only S29 r3 candidate. Never start Qt audio."""

import argparse
from dataclasses import replace
from datetime import date
from hashlib import file_digest
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from app.normal.irodori_launch import canonical
from app.s11.audio_tail import verify_retained_wav
from app.s11.gate import FilePin, decode, read_bounded, repository_state, safe_path, write_once
from app.s11.quality_compare import _recomparison_source, _verify_baseline
from app.s11.quality_gate import (
    PCM_COMPARISON_ROOT, QualityPcmComparisonPlan, QualityRecomparisonPlan, check_host,
)
from app.s11.session_gate import _file_identity, _read_inventory, _verify_inventory


BASELINE_FILE = REPO / "outputs/s29-audio-tail-quality-preparation-r2/trial-plan.json"
BASELINE_SHA = "a15b7b314a7707a6bf096d4a650ce9829d60970a"
BASELINE_PLAN = "a3f841f49151a4f28c25cbff60f4cd3f26c4c073aaf5406db8e5c8ce7a642a0e"
BASELINE_REFERENCE = "8898bc35025f447f9c1fa1f41e2e1bf8092ad9db37533a0f7a9e45bbacd0b862"
BASELINE_GUI = "cd6212f583de97f606b62f799e41a1eba1f58785c35d52d45f49d6c1761aa347"
PREPARATION = REPO / "outputs/s29-audio-tail-quality-preparation-r3"
EVIDENCE_ROOT = REPO / "outputs" / PCM_COMPARISON_ROOT


def stamp(path):
    path = safe_path(path, exists=True)
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        digest = file_digest(stream, "sha256").hexdigest()
        if info.st_nlink != 1 or _file_identity(info) != _file_identity(os.fstat(stream.fileno())):
            raise RuntimeError("File changed during fingerprinting")
    if _file_identity(info) != _file_identity(path.lstat()):
        raise RuntimeError("File changed during fingerprinting")
    return dict(path=str(path), bytes=info.st_size, sha256=digest)


def pin(path):
    return FilePin(**stamp(path))


def repository_ready(execution):
    if repository_state() != (execution, True) or safe_path(EVIDENCE_ROOT).exists():
        raise RuntimeError("S29 r3 requires a clean exact commit and an unused evidence root")


def source_check(plan):
    check_host(plan)
    tail, generation_sha = _recomparison_source(plan)
    _verify_baseline(plan, tail, generation_sha)
    verify_retained_wav(plan, tail)


def binding(plan, execution, count):
    return dict(execution_sha=execution, plan_sha256=plan.fingerprint, playback_approved=False,
                additional_generation=0, inventory_files=count, source_plan_sha256=plan.source.fingerprint,
                r2_plan_sha256=BASELINE_PLAN, evidence_root=str(EVIDENCE_ROOT / "comparison"))


def freeze(execution):
    repository_ready(execution)
    baseline_pin = pin(BASELINE_FILE)
    baseline = QualityRecomparisonPlan.from_record(decode(read_bounded(BASELINE_FILE)))
    baseline_pin.verify()
    check_host(baseline)
    if baseline.fingerprint != BASELINE_PLAN:
        raise RuntimeError("S29 r2 plan mismatch")
    old = _read_inventory(baseline)
    if old["execution_sha"] != BASELINE_SHA:
        raise RuntimeError("S29 r2 inventory mismatch")
    app = REPO / "app"
    tracked = {REPO / name.decode("utf-8") for name in subprocess.check_output(
        ["git", "-C", str(REPO), "ls-files", "-z", "--", "app"]).split(b"\0") if name}
    if {path for path in app.rglob("*") if path.is_file()} != tracked:
        raise RuntimeError("Application file set differs from Git")
    files = [row for row in old["files"] if not Path(row["path"]).is_relative_to(app)]
    files.extend(dict(stamp(path), links=1) for path in sorted(tracked))
    inventory = dict(old, execution_sha=execution, files=sorted(files, key=lambda row: row["path"]),
                     source_runtime_manifest=baseline.inventory.record())

    target = safe_path(PREPARATION)
    if target.exists():
        raise RuntimeError("S29 r3 preparation already exists")
    with TemporaryDirectory(dir=target.parent, prefix=".s29-r3-") as scratch:
        stage = Path(scratch) / "candidate"
        stage.mkdir()
        inventory_path = stage / "frozen-runtime.json"
        with inventory_path.open("xb") as stream:
            stream.write(canonical(inventory) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        plan = QualityPcmComparisonPlan(
            str(EVIDENCE_ROOT), baseline.source, baseline.source_execution_sha, pin(inventory_path),
            baseline.generation_result_sha256, baseline.first_reference_start_sha256,
            baseline.first_reference_result_sha256, baseline_pin, BASELINE_SHA,
            BASELINE_PLAN, BASELINE_REFERENCE, BASELINE_GUI)
        source_check(plan)
        count = _verify_inventory(plan, execution)
        repository_ready(execution)
        final_pin = replace(plan.inventory, path=str(target / inventory_path.name))
        plan = replace(plan, inventory=final_pin)
        result = binding(plan, execution, count)
        unapproved = dict(execution_sha=execution, plan_sha256=plan.fingerprint,
                          approved_on=date.today().isoformat(), both_routes_approved=False,
                          endpoint_and_low_volume_confirmed=False)
        for name, record in (("trial-plan", plan.record()), ("trial-binding", result),
                             ("playback-unapproved", unapproved)):
            write_once(stage / (name + ".json"), record)
        os.rename(stage, target)
    return result


def verify(execution):
    repository_ready(execution)
    plan = QualityPcmComparisonPlan.from_record(decode(read_bounded(PREPARATION / "trial-plan.json")))
    if Path(plan.root) != EVIDENCE_ROOT:
        raise RuntimeError("S29 r3 evidence root mismatch")
    source_check(plan)
    result = binding(plan, execution, _verify_inventory(plan, execution))
    if decode(read_bounded(PREPARATION / "trial-binding.json")) != result:
        raise RuntimeError("S29 r3 binding mismatch")
    repository_ready(execution)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("freeze", "verify"))
    parser.add_argument("execution_sha")
    args = parser.parse_args()
    operation = freeze if args.action == "freeze" else verify
    print(canonical(operation(args.execution_sha)).decode())
