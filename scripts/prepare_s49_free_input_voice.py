"""Prepare the private S49 runtime plan after explicit copy permission."""

from hashlib import sha256
import os
from pathlib import Path
import sys
from types import SimpleNamespace

from app.normal.irodori_launch import canonical
from app.services.emergency_files import WindowsPrivacy
from app.s11 import gate, managed_reference_gate
from app.s11.free_input_voice_gate import (FreeInputVoicePlan, REQUIRED_PINS, REQUIRED_REPOSITORY_PINS,
                                           S48_SCOPE_PATH, SCOPE_SHA256, invocation_root,
                                           reviewed_reference_scope)
from app.s11.reference_gate import _hex, check_retention
from app.s11.session_gate import _verify_inventory
from scripts.prepare_s29_pcm_comparison import pin


SCHEMA = "puella-s49-preparation-v2"
CACHE_SET_SHA256 = "1f692a5e58366cfee3c23c04196e3da137b6dbedf4e63b42ee6337d79346897b"
CACHE_CHECKS = dict(byte_identical_recompile=336, pytest_tagged=36)


def _preparation_paths():
    root = invocation_root()
    return root, root.with_name(root.name + "-inputs"), root.with_name(root.name + "-preparation")


def prepare_execution(execution_sha, source_a, *, device_id_hex, keep_until, reference_copy_approved):
    """Freeze code, runtime inventory and a copy of the explicitly approved A pin."""
    if (reference_copy_approved is not True or type(source_a) is not gate.FilePin
            or source_a.bytes > managed_reference_gate.MAX_BYTES or not _hex(execution_sha, 40)):
        gate.refused("s49_preparation_not_authorized")
    check_retention(keep_until)
    from scripts import prepare_s38_reference_demo as previous

    previous.clean_execution(execution_sha)
    root, private, preparation = _preparation_paths()
    if any(gate.safe_path(path).exists() for path in (root, private, preparation)):
        gate.refused("s11_trial_consumed")
    prior_scope_pin, reviewed_source, reviewed_device = reviewed_reference_scope(previous.ANCHOR / S48_SCOPE_PATH)
    if source_a != reviewed_source:
        gate.refused("s49_reference_a_unconfirmed")
    baseline, prior = previous.approved_baseline()
    if device_id_hex != reviewed_device or device_id_hex != baseline.device_id_hex:
        gate.refused("s49_output_mismatch")
    tts = previous.rebound_tts(baseline, root=root,
        required_pins=(*managed_reference_gate.REQUIRED_PINS, *REQUIRED_PINS),
        required_repository_pins=REQUIRED_REPOSITORY_PINS)
    tts = gate.TrialPlan(tts.launch, tts.root, (*tts.pins, prior_scope_pin), tts.gpu_record)
    manifest_record = previous.rebound_inventory(
        prior, execution_sha, cache_fingerprint=CACHE_SET_SHA256, cache_checks=CACHE_CHECKS)
    parent_python = str(Path(sys.executable))
    privacy = WindowsPrivacy(strict_release=True)
    with privacy.fresh_directory(preparation), privacy.fresh_directory(private):
        manifest = preparation / "frozen-runtime.json"
        with manifest.open("xb") as output:
            output.write(canonical(manifest_record) + b"\n")
            output.flush()
            os.fsync(output.fileno())
        inventory = pin(manifest)
        count = _verify_inventory(SimpleNamespace(inventory=inventory, launch=tts.launch,
                                                   parent_python=parent_python), execution_sha)
        reference, _ = previous.copy_reference(source_a, private / "reference.wav")
        rights = private / "rights.json"
        gate.write_once(rights, dict(reference_sha256=reference.sha256, permission_confirmed=True,
                                     scope=FreeInputVoicePlan.reference_scope, keep_until=keep_until))
        privacy.check(reference.path, directory=False)
        privacy.check(rights, directory=False)
        plan = FreeInputVoicePlan(tts, device_id_hex, disable_debug_heap=baseline.disable_debug_heap,
            reference_file=reference, rights_record=pin(rights), inventory=inventory, parent_python=parent_python)
        plan.verify_pins()
        previous.clean_execution(execution_sha)
        plan_path = preparation / "trial-plan.json"
        gate.write_once(plan_path, plan.record())
        binding = preparation / "binding.json"
        gate.write_once(binding, dict(schema=SCHEMA, execution_sha=execution_sha, scope_sha256=SCOPE_SHA256,
                                      plan_sha256=plan.fingerprint, plan_file=pin(plan_path).record(),
                                      inventory_files=count, user_approval_recorded=False))
        return pin(binding)


def load_prepared_plan(binding_sha256):
    """Load an exact private binding for subsequent user approval."""
    root, _, preparation = _preparation_paths()
    raw = gate.read_bounded(preparation / "binding.json")
    binding = gate.decode(raw)
    if (sha256(raw).hexdigest() != binding_sha256 or raw != canonical(binding) + b"\n"
            or type(binding) is not dict or set(binding) != {"schema", "execution_sha", "scope_sha256",
                "plan_sha256", "plan_file", "inventory_files", "user_approval_recorded"}
            or binding["schema"] != SCHEMA or binding["scope_sha256"] != SCOPE_SHA256
            or binding["user_approval_recorded"] is not False or not _hex(binding["execution_sha"], 40)
            or type(binding["inventory_files"]) is not int or binding["inventory_files"] <= 0):
        gate.refused("s49_preparation_binding")
    try:
        plan_pin = gate.FilePin(**binding["plan_file"])
    except (KeyError, TypeError, ValueError):
        gate.refused("s49_preparation_binding")
    if Path(plan_pin.path) != preparation / "trial-plan.json":
        gate.refused("s49_preparation_binding")
    raw = gate.read_bounded(plan_pin.path)
    if len(raw) != plan_pin.bytes or sha256(raw).hexdigest() != plan_pin.sha256:
        gate.refused("s49_preparation_binding")
    plan = FreeInputVoicePlan.from_record(gate.decode(raw))
    if (raw != plan.raw + b"\n" or Path(plan.root) != root
            or plan.fingerprint != binding["plan_sha256"]):
        gate.refused("s49_preparation_binding")
    plan.verify_reference_a()
    return plan, binding["execution_sha"]
