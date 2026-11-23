"""Prepare a reviewed local-reference GUI plan. No audio runtime entry or playback."""
import argparse
import ast
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from importlib import _bootstrap_external, util
from io import BytesIO
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from app.normal.irodori_launch import canonical
from app.s11 import gate, reference_gate
from app.s11.gui_gate import GuiPlaybackPlan
from app.s11.session_gate import HOST, INVENTORY_SCHEMA, _file_identity, _verify_inventory
from scripts.prepare_s29_pcm_comparison import pin, stamp


ANCHOR = Path(subprocess.check_output(("git", "-C", str(REPO), "rev-parse", "--path-format=absolute",
                                      "--git-common-dir"), text=True).strip()).parent
OLD = ANCHOR.parent / "worktrees/puella-s27-shutdown-return/Puella-Partner"
BASE = OLD / "outputs/s27-gui-acceptance-preparation-20261119"
PLAN_SHA = "58ceeab6253aec3a9671b86a7e2e635c5ded6766e7f64da954fef9d4740f7d1f"
INVENTORY_SHA = "5659f7b428677c4cafa476116b8f7cb6984f3f81c5bf35fb0873e625b13a9b05"
INBOX = ANCHOR.parent / "Tools/PuellaTTS/incoming-reference"
ROOT = reference_gate.invocation_root()
PRIVATE = ROOT.with_name(ROOT.name + "-inputs")
PREPARATION = ROOT.with_name("s38-reference-demo-preparation")


def approved_baseline():
    prior_plan = gate.read_bounded(BASE / "trial-plan.json")
    manifest_path = gate.safe_path(BASE / "frozen-runtime.json", exists=True)
    with manifest_path.open("rb") as stream:
        prior_inventory = stream.read(64 * 1024 * 1024 + 1)
    if sha256(prior_plan).hexdigest() != PLAN_SHA or sha256(prior_inventory).hexdigest() != INVENTORY_SHA:
        gate.refused("s38_baseline_unconfirmed")
    return GuiPlaybackPlan.from_record(gate.decode(prior_plan)), gate.decode(prior_inventory)


def clean_execution(execution):
    if (gate.repository_state() != (execution, True) or os.environ.get("COMPUTERNAME") != HOST
            or not sys.flags.isolated or not sys.dont_write_bytecode or sys.flags.optimize
            or Path(sys.executable) != ANCHOR / ".venv/Scripts/python.exe"):
        gate.refused("s38_preparation_binding")


def rebound_inventory(prior, execution):
    app, old_app = REPO / "app", OLD / "app"
    paths = {REPO / name.decode("utf-8") for name in subprocess.check_output(
        ["git", "-C", str(REPO), "ls-files", "-z", "--", "app"], stderr=subprocess.DEVNULL).split(b"\0") if name}
    if (str(old_app) not in prior["roots"] or {path for path in app.rglob("*") if path.is_file()} != paths):
        gate.refused("s38_inventory_unconfirmed")
    files = [row for row in prior["files"] if not Path(row["path"]).is_relative_to(old_app)]
    files.extend(dict(stamp(path), links=1) for path in sorted(paths))
    cache_roots = (Path(sys._base_executable).parent, ANCHOR / ".venv")
    if not all(str(path) in prior["roots"] for path in cache_roots):
        gate.refused("s38_inventory_unconfirmed")
    expected = {Path(row["path"]): row for row in files}
    rewrite_path = ANCHOR / ".venv/Lib/site-packages/_pytest/assertion/rewrite.py"
    rewrite = expected.get(rewrite_path)
    if rewrite is None:
        gate.refused("s38_inventory_unconfirmed")
    pinned_source(rewrite_path, rewrite)
    caches, cache_checks = checked_added_caches(cache_roots, expected)
    files.extend(caches)
    return dict(prior, schema=INVENTORY_SCHEMA, execution_sha=execution,
                roots=[str(app) if root == str(old_app) else root for root in prior["roots"]],
                files=sorted(files, key=lambda row: row["path"]), added_cache_checks=cache_checks)


def pinned_source(path, row):
    path = gate.safe_path(path, exists=True)
    with path.open("rb") as source:
        before = os.fstat(source.fileno())
        raw = source.read(row["bytes"] + 1)
        if (_file_identity(before) != _file_identity(os.fstat(source.fileno()))
                or before.st_nlink != row.get("links", 1)):
            gate.refused("s38_cache_source_unconfirmed")
    if (_file_identity(before) != _file_identity(path.lstat()) or len(raw) != row["bytes"]
            or sha256(raw).hexdigest() != row["sha256"]):
        gate.refused("s38_cache_source_unconfirmed")
    return raw


def pytest_code(source, raw):
    from _pytest.assertion.rewrite import rewrite_asserts

    filename = str(source)
    tree = ast.parse(raw, filename=filename)
    rewrite_asserts(tree, raw, filename)
    return compile(tree, filename, "exec", dont_inherit=True, optimize=0)


def checked_added_caches(roots, expected):
    """Re-pin only byte-identical CPython caches and separately tagged pytest caches."""
    files = []
    counts = dict(byte_identical_recompile=0, pytest_tagged=0)

    def is_test_cache(path):
        return "-pytest-" in path.name

    paths = [path for root in roots for path in root.rglob("*.pyc") if path not in expected]
    for path in sorted(paths, key=is_test_cache):
        match = re.fullmatch(r"(.+)\.cpython-311-pytest-9\.1\.1\.pyc", path.name)
        if match and path.parent.name == "__pycache__":
            category = "pytest_tagged"
            source = path.parent.parent / (match[1] + ".py")
        else:
            category = "byte_identical_recompile"
            source = Path(util.source_from_cache(str(path)))
            if path != Path(util.cache_from_source(str(source), optimization="")):
                gate.refused("s38_cache_source_unconfirmed")
        row = expected.get(source)
        if row is None:
            gate.refused("s38_cache_source_unconfirmed")
        raw = pinned_source(source, row)
        record = stamp(path)
        data = path.read_bytes()
        if (len(data) != record["bytes"] or sha256(data).hexdigest() != record["sha256"]
                or len(data) < 16 or data[:4] != util.MAGIC_NUMBER):
            gate.refused("s38_cache_source_unconfirmed")
        if category == "pytest_tagged":
            from _pytest.assertion.rewrite import _write_pyc_fp

            buffer = BytesIO()
            _write_pyc_fp(buffer, source.stat(), pytest_code(source, raw))
            rebuilt = buffer.getvalue()
        else:
            code = compile(raw, str(source), "exec", dont_inherit=True, optimize=0)
            flags = int.from_bytes(data[4:8], "little")
            if flags == 0:
                rebuilt = _bootstrap_external._code_to_timestamp_pyc(code, int(source.stat().st_mtime), len(raw))
            elif flags in (1, 3):
                rebuilt = _bootstrap_external._code_to_hash_pyc(code, util.source_hash(raw), checked=flags == 3)
            else:
                gate.refused("s38_cache_source_unconfirmed")
        if rebuilt != data:
            gate.refused("s38_cache_source_unconfirmed")
        counts[category] += 1
        files.append(dict(record, links=1))
    return files, counts


def rebound_tts(baseline):
    pins = []
    for prior in baseline.pins:
        path = Path(prior.path)
        if path.is_relative_to(OLD / "app"):
            pins.append(pin(REPO / path.relative_to(OLD)))
        elif not path.is_relative_to(OLD):
            pins.append(prior)
    pins.append(pin(REPO / "app/s11/reference_gate.py"))
    launch = replace(baseline.launch, work_root=str(ROOT / "runtime"), output_root=str(ROOT / "chat/audio"))
    return gate.TrialPlan(launch, str(ROOT), tuple(pins), baseline.gpu_record)


def copy_reference(fingerprint, target):
    from app.s11.quality_players import _WindowsWavLease
    source = gate.safe_path(fingerprint.path, exists=True)
    with closing(_WindowsWavLease(source)):
        fmt = reference_gate.reference_format(source)
        fingerprint.verify()
        with target.open("xb") as destination, source.open("rb") as stream:
            data = stream.read(fingerprint.bytes + 1)
            if (len(data) != fingerprint.bytes or sha256(data).hexdigest() != fingerprint.sha256
                    or destination.write(data) != fingerprint.bytes):
                gate.refused("s38_reference_copy_unconfirmed")
            destination.flush()
            os.fsync(destination.fileno())
        local = replace(fingerprint, path=str(target))
        local.verify()
        return local, fmt


def freeze(execution, source_name, source_sha256, source_bytes, keep_until):
    from app.services.emergency_files import WindowsPrivacy
    clean_execution(execution)
    reference_gate.check_retention(keep_until)
    source = INBOX / source_name
    if source_name not in ("reference.wav", "reference.wav.wav") or any(gate.safe_path(p).exists() for p in
                (ROOT, PRIVATE, PREPARATION)):
        gate.refused("s38_preparation_occupied")
    selected = gate.FilePin(str(source), source_bytes, source_sha256)
    reference_gate.reference_format(source)
    selected.verify()
    baseline, prior = approved_baseline()
    tts = rebound_tts(baseline)
    inventory = rebound_inventory(prior, execution)
    privacy = WindowsPrivacy(strict_release=True)
    with privacy.fresh_directory(PREPARATION) as preparation:
        manifest = preparation / "frozen-runtime.json"
        with manifest.open("xb") as stream:
            stream.write(canonical(inventory) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        inventory_pin = pin(manifest)
        parent_python = str(Path(sys.executable))
        files = _verify_inventory(SimpleNamespace(inventory=inventory_pin, launch=tts.launch,
                                                   parent_python=parent_python), execution)
        with privacy.fresh_directory(PRIVATE) as private:
            voice, fmt = copy_reference(selected, private / "reference.wav")
            rights = private / "rights.json"
            gate.write_once(rights, dict(reference_sha256=voice.sha256, permission_confirmed=True,
                scope="local_one_line_generate_and_play_once", keep_until=keep_until))
            privacy.check(voice.path, directory=False)
            privacy.check(rights, directory=False)
            plan = reference_gate.ReferenceGuiPlan(tts, baseline.device_id_hex,
                disable_debug_heap=baseline.disable_debug_heap, reference_file=voice, rights_record=pin(rights),
                inventory=inventory_pin, parent_python=parent_python)
            plan.verify_pins()
            clean_execution(execution)
            gate.write_once(preparation / "trial-plan.json", plan.record())
            binding = dict(execution_sha=execution, plan_sha256=plan.fingerprint,
                reference_format=fmt, retention=keep_until, inventory_files=files,
                added_cache_checks=inventory["added_cache_checks"], user_approval_recorded=False)
            gate.write_once(preparation / "binding.json", binding)
    return binding


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-base")
    prepare = commands.add_parser("freeze")
    prepare.add_argument("--execution-sha", required=True)
    prepare.add_argument("--source-name", choices=("reference.wav", "reference.wav.wav"), required=True)
    prepare.add_argument("--source-sha256", required=True)
    prepare.add_argument("--source-bytes", type=int, required=True)
    prepare.add_argument("--keep-until", required=True)
    prepare.add_argument("--permission-confirmed", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "check-base":
            approved_baseline()
            print("Baseline binding PASS")
        else:
            result = freeze(args.execution_sha, args.source_name, args.source_sha256, args.source_bytes, args.keep_until)
            print("Preparation PASS; plan SHA-256 " + result["plan_sha256"])
        return 0
    except (OSError, RuntimeError, SyntaxError, ValueError, subprocess.SubprocessError):
        # Local evidence and the exact exception can contain private paths.
        print("Reference trial preparation stopped; preserve any partial outputs.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
