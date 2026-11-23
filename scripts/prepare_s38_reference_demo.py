"""Prepare a reviewed local-reference GUI plan. No audio runtime entry or playback."""
import argparse
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from app.normal.irodori_launch import canonical
from app.s11 import gate, managed_reference_gate, reference_gate
from app.s11.gui_gate import GuiPlaybackPlan
from app.s11.session_gate import HOST, INVENTORY_SCHEMA, _verify_inventory
from scripts.prepare_s29_pcm_comparison import pin, stamp


ANCHOR = Path(subprocess.check_output(("git", "-C", str(REPO), "rev-parse", "--path-format=absolute",
                                      "--git-common-dir"), text=True).strip()).parent
OLD = ANCHOR.parent / "worktrees/puella-s27-shutdown-return/Puella-Partner"
BASE = OLD / "outputs/s27-gui-acceptance-preparation-20261119"
PLAN_SHA = "58ceeab6253aec3a9671b86a7e2e635c5ded6766e7f64da954fef9d4740f7d1f"
INVENTORY_SHA = "5659f7b428677c4cafa476116b8f7cb6984f3f81c5bf35fb0873e625b13a9b05"
# The exact 336-file set was compared with regenerated cache bytes from
# S27-pinned source. No later additions or changes inherit that verification.
ADDED_CACHE_SET_SHA = "792404151d77416f02927c453dfdcb55ab5d809d4e9393d88285f86109cbb165"
ADDED_CACHES = dict(byte_identical_recompile=300, pytest_tagged=36)
# S45 has the exact prior set plus three byte-identical stdlib caches.
# getpass, encodings.ascii and encodings.utf_16_le were recompiled in memory
# from the S44-pinned source bytes with the fixed CPython 3.11 interpreter.
SEQUENCE_ADDED_CACHE_SET_SHA = "9bd990fdb3f06cbf3d297c58efbfea0cca25f57443c1aa0bb9180176d020c7e1"
SEQUENCE_ADDED_CACHES = dict(byte_identical_recompile=303, pytest_tagged=36)
# S46 adds pkgutil and unittest.mock, recompiled in memory from S45-pinned
# source. All 429 cache files in the S45 inventory matched before rebinding.
PAID_VOICE_ADDED_CACHE_SET_SHA = "193bd76c0c1d0730bfc39cab5d81a46d2f71b9622bb86b71ef245103a1867db1"
PAID_VOICE_ADDED_CACHES = dict(byte_identical_recompile=305, pytest_tagged=36)
INBOX = ANCHOR.parent / "Tools/PuellaTTS/incoming-reference"
ROOT = reference_gate.invocation_root()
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


def rebound_inventory(prior, execution, *, cache_fingerprint, cache_checks):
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
    files.extend(pin_added_cache_set(cache_roots, {Path(row["path"]) for row in files}, cache_fingerprint))
    return dict(prior, schema=INVENTORY_SCHEMA, execution_sha=execution,
                roots=[str(app) if root == str(old_app) else root for root in prior["roots"]],
                files=sorted(files, key=lambda row: row["path"]),
                added_cache_checks=cache_checks)


def pin_added_cache_set(roots, expected, fingerprint):
    rows = [dict(stamp(path), links=1) for root in roots for path in root.rglob("*.pyc") if path not in expected]
    if sha256(canonical(sorted(rows, key=lambda row: row["path"]))).hexdigest() != fingerprint:
        gate.refused("s38_cache_source_unconfirmed")
    return rows


def rebound_tts(baseline, *, root=ROOT, required_pins=(), required_repository_pins=()):
    pins = []
    for prior in baseline.pins:
        path = Path(prior.path)
        if path.is_relative_to(OLD / "app"):
            pins.append(pin(REPO / path.relative_to(OLD)))
        elif not path.is_relative_to(OLD):
            pins.append(prior)
    present = {Path(item.path) for item in pins}
    paths = [REPO / "app" / name for name in ("s11/reference_gate.py", *required_pins)]
    paths.extend(REPO / name for name in required_repository_pins)
    for path in paths:
        if path not in present:
            pins.append(pin(path))
            present.add(path)
    launch = replace(baseline.launch, work_root=str(root / "runtime"), output_root=str(root / "chat/audio"))
    return gate.TrialPlan(launch, str(root), tuple(pins), baseline.gpu_record)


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


def freeze(execution, source_name, source_sha256, source_bytes, keep_until, *,
           managed=False, sequence=False, paid_voice=False):
    from app.services.emergency_files import WindowsPrivacy
    if sum((managed, sequence, paid_voice)) > 1:
        gate.refused("s38_preparation_mode_refused")
    clean_execution(execution)
    reference_gate.check_retention(keep_until)
    root, preparation_root = ROOT, PREPARATION
    plan_type = reference_gate.ReferenceGuiPlan
    required_pins = ()
    required_repository_pins = ()
    cache_fingerprint, cache_checks = ADDED_CACHE_SET_SHA, ADDED_CACHES
    if paid_voice:
        from app.s11 import paid_voice_gate
        root = paid_voice_gate.invocation_root()
        preparation_root = root.with_name("s46-llm-registered-voice-preparation")
        plan_type = paid_voice_gate.PaidVoicePlan
        required_pins = (*managed_reference_gate.REQUIRED_PINS, *paid_voice_gate.REQUIRED_PINS)
        required_repository_pins = paid_voice_gate.REQUIRED_REPOSITORY_PINS
        cache_fingerprint, cache_checks = PAID_VOICE_ADDED_CACHE_SET_SHA, PAID_VOICE_ADDED_CACHES
        if type(source_bytes) is not int or source_bytes > managed_reference_gate.MAX_BYTES:
            gate.refused("s46_reference_size_refused")
    elif sequence:
        from app.s11 import managed_sequence_gate
        root = managed_sequence_gate.invocation_root()
        preparation_root = root.with_name("s45-managed-voice-sequence-preparation")
        plan_type = managed_sequence_gate.ManagedSequencePlan
        required_pins = (*managed_reference_gate.REQUIRED_PINS, *managed_sequence_gate.REQUIRED_PINS)
        cache_fingerprint, cache_checks = SEQUENCE_ADDED_CACHE_SET_SHA, SEQUENCE_ADDED_CACHES
        if type(source_bytes) is not int or source_bytes > managed_sequence_gate.MAX_BYTES:
            gate.refused("s45_reference_size_refused")
    elif managed:
        root = managed_reference_gate.invocation_root()
        preparation_root = root.with_name("s44-managed-reference-preparation")
        plan_type = managed_reference_gate.ManagedReferenceGuiPlan
        required_pins = managed_reference_gate.REQUIRED_PINS
        if type(source_bytes) is not int or source_bytes > managed_reference_gate.MAX_BYTES:
            gate.refused("s44_reference_size_refused")
    private_root = root.with_name(root.name + "-inputs")
    source = INBOX / source_name
    if source_name not in ("reference.wav", "reference.wav.wav") or any(gate.safe_path(p).exists() for p in
                (root, private_root, preparation_root)):
        gate.refused("s38_preparation_occupied")
    selected = gate.FilePin(str(source), source_bytes, source_sha256)
    if not paid_voice:
        reference_gate.reference_format(source)
        selected.verify()
    baseline, prior = approved_baseline()
    tts = rebound_tts(baseline, root=root, required_pins=required_pins,
                      required_repository_pins=required_repository_pins)
    inventory = rebound_inventory(prior, execution, cache_fingerprint=cache_fingerprint, cache_checks=cache_checks)
    privacy = WindowsPrivacy(strict_release=True)
    with privacy.fresh_directory(preparation_root) as preparation:
        manifest = preparation / "frozen-runtime.json"
        with manifest.open("xb") as stream:
            stream.write(canonical(inventory) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        inventory_pin = pin(manifest)
        parent_python = str(Path(sys.executable))
        files = _verify_inventory(SimpleNamespace(inventory=inventory_pin, launch=tts.launch,
                                                   parent_python=parent_python), execution)
        with privacy.fresh_directory(private_root) as private:
            voice, fmt = copy_reference(selected, private / "reference.wav")
            rights = private / "rights.json"
            gate.write_once(rights, dict(reference_sha256=voice.sha256, permission_confirmed=True,
                scope=plan_type.reference_scope, keep_until=keep_until))
            privacy.check(voice.path, directory=False)
            privacy.check(rights, directory=False)
            plan = plan_type(tts, baseline.device_id_hex,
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
    mode = prepare.add_mutually_exclusive_group()
    mode.add_argument("--managed", action="store_true", help="Prepare the S44 registered-reference plan.")
    mode.add_argument("--sequence", action="store_true", help="Prepare the S45 registered-reference sequence plan.")
    mode.add_argument("--paid-voice", action="store_true", help="Prepare the S46 paid chat and registered-reference plan.")
    args = parser.parse_args(argv)
    try:
        if args.command == "check-base":
            approved_baseline()
            print("Baseline binding PASS")
        else:
            result = freeze(args.execution_sha, args.source_name, args.source_sha256, args.source_bytes,
                            args.keep_until, managed=args.managed, sequence=args.sequence, paid_voice=args.paid_voice)
            print("Preparation PASS; plan SHA-256 " + result["plan_sha256"])
        return 0
    except (OSError, RuntimeError, SyntaxError, ValueError, subprocess.SubprocessError):
        # Local evidence and the exact exception can contain private paths.
        print("Reference trial preparation stopped; preserve any partial outputs.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
