"""固定 S48 試用の、同じ登録音声を使う 2 つの Native 起動枠。"""
from contextlib import contextmanager
from dataclasses import dataclass, replace
import os
from pathlib import Path
import sys
from types import MappingProxyType

from app.llm.structured_reply import project_reply
from . import gate
from .daily_voice_gate import (ApprovedDailyVoiceLane, DailyVoiceDescriptor, DailyVoiceLanePlan,
                               DailyVoiceNativeAuthority, DailyVoiceSession, _canonical_receipt,
                               _digest, _read_gui_handoff, _repository, jst_day)
from .gui_gate import _gui_trial_latch, _validate_gui_fields
from .reference_gate import _hex


SCOPE_SHA256 = "5bb23002ca31282fedb9a9f58e6d5fc5a222c7f02df3e24537cb1a7c0ab44d6b"
SCOPE_PATH = "outputs/s48-output-recovery-pilot-preparation/fixed-plan-r3.json"
INVOCATION = "s48-output-recovery-pilot-20261124-r3-once"
LANES = MappingProxyType({"1-A": (1, "A", (1,)), "3-A": (1, "A", (3,))})
REQUIRED_PINS = ("s11/daily_voice_gate.py", "s11/output_recovery_gate.py", "s11/output_recovery_ledger.py",
                 "s11/output_recovery_operator.py", "s11/session_verify.py", "s11/managed_sequence_verify.py",
                 "normal/__main__.py")
GUI_SCHEMA = "puella-s48-execution-v1"
GUI_CONDITIONS = ("reference_approved", "retention_confirmed", "local_runtime_accepted",
                  "mocked_recovery_passed", "independent_review_passed")


@dataclass(frozen=True, repr=False)
class OutputRecoveryDescriptor(DailyVoiceDescriptor):
    _lanes = LANES
    _descriptor_schema = "puella-s48-output-recovery-descriptor-v1"


@dataclass(frozen=True, repr=False)
class OutputRecoveryLanePlan(DailyVoiceLanePlan):
    _tts_type = OutputRecoveryDescriptor
    _lanes = LANES
    _schema = "puella-s48-output-recovery-lane-v1"
    proof_schema = gate.OUTPUT_RECOVERY_PROOF_SCHEMA
    reference_scope = "local S48 only"

    @staticmethod
    def _scope_digest():
        return SCOPE_SHA256

    def _reference_input_paths(self):
        private = self.group_root.with_name(self.group_root.name + "-inputs")
        return private / "reference-a.wav", private / "reference-a.rights.json"

    def _required_pins(self):
        root = _repository()
        return {str(root / "app" / name) for name in REQUIRED_PINS} | {str(root / "scripts/s48_output_recovery_pilot.py")}

    def verify_scope(self):
        root = self.group_root
        if (root.name != INVOCATION or root.parent.name != "outputs"
                or Path(self.scope_file.path) != root.parent.parent / SCOPE_PATH):
            gate.refused("s48_scope_mismatch")
        scope = self._read_scope("s48_scope_mismatch")
        paths = scope["paths"]
        reference = scope["reference"]
        clip, = self.clips
        phase = scope["phases"][clip - 1]
        projection = _projection(phase)
        if (scope["schema"] != "puella-s48-output-recovery-pilot-fixed-plan-v1"
                or scope["execution_authority"] is not False
                or gate.safe_path(paths["run_root"]) != self.group_root
                or gate.safe_path(paths["worker_root"]) != Path(self.root).parent
                or gate.safe_path(paths["normal_store"]) != self.group_root / "chat"
                or gate.safe_path(paths["evidence"]) != self.group_root / "evidence"
                or gate.safe_path(paths["private_reference_input"]) != Path(self.reference_file.path)
                or scope["output"]["device_id_hex"] != self.device_id_hex
                or scope["output"]["application_gain"] != self.gain
                or reference["scope"] != self.reference_scope
                or reference["character_id"] != self.character_id
                or reference["source"]["sha256"] != self.reference_file.sha256
                or reference["source"]["bytes"] != self.reference_file.bytes
                or phase["step"] != clip or phase["synth_attempts"] != 1 or phase["playback_attempts"] != 1
                or len(projection.speech) != 1 or (_digest(projection.speech[0]),) != self.clip_hashes):
            gate.refused("s48_scope_mismatch")
        return scope


@dataclass(frozen=True)
class ApprovedOutputRecoveryLane(ApprovedDailyVoiceLane):
    """Approval for the scoped S48 child proof."""


def check_output_recovery_fields(plan, approval):
    if (type(plan) is not OutputRecoveryLanePlan or type(approval) is not ApprovedOutputRecoveryLane
            or os.name != "nt" or not _hex(approval.execution_sha, 40)
            or approval.scope_sha256 != plan.scope_sha256
            or any(value is not True for value in (
                approval.daily_voice_approved, approval.reference_permission_reviewed, approval.retention_confirmed))):
        gate.refused("s48_lane_not_authorized")
    plan.verify_scope()


def _projection(phase):
    return project_reply(gate.canonical(dict(segments=phase["segments"])).decode("utf-8"))


def _gui_handoff(plan, approval, deadline, *, pid=None):
    binding, proof = _read_gui_handoff(plan, approval, deadline, schema=GUI_SCHEMA,
                                     conditions=GUI_CONDITIONS, pid=pid)
    return binding, proof["lane_fingerprints"]


class OutputRecoverySession(DailyVoiceSession):
    plan_type = OutputRecoveryLanePlan
    _binding_schema = "puella-s48-native-lane-binding-v1"
    _return_schema = "puella-s48-native-lane-return-v1"
    _gui_handoff = staticmethod(_gui_handoff)

    def _attach_observer(self):
        from .output_recovery_ledger import OutputRecoveryLedger

        observer = OutputRecoveryLedger(self.plan.group_root, self.plan.scope_sha256, clock=self.clock)
        observer.observe(self.plan.launch_number, deadline=self.group_deadline,
                         next_clip=self.plan.clips[0], lane_sha256=self.plan.fingerprint)
        self._observer = observer

    def _check_observer(self):
        self._observer.check_live(deadline=self.group_deadline)

    def _saved_turn(self, clip, speech):
        scope = self.plan.verify_scope()
        projection = _projection(scope["phases"][clip - 1])
        saved, _ = _canonical_receipt(self.plan.group_root / "evidence" / f"saved-{clip}.json")
        if (set(saved) != {"scope_sha256", "index", "character", "conversation_id", "turn_id",
                           "generation", "seq", "full_sha256", "speech_sha256"}
                or saved["scope_sha256"] != self.plan.scope_sha256 or saved["character"] != "A"
                or type(saved["index"]) is not int or saved["index"] != clip
                or type(saved["seq"]) is not int or saved["seq"] != clip
                or not all(_hex(saved[key], 32) for key in ("conversation_id", "turn_id", "generation"))
                or projection.speech != (speech,) or saved["speech_sha256"] != _digest(speech)
                or saved["full_sha256"] != _digest(projection.text)):
            gate.refused("s48_saved_turn_mismatch")
        return _digest(saved)


class OutputRecoveryNativeAuthority(DailyVoiceNativeAuthority):
    _session_type = OutputRecoverySession

    def _admit_native(self, plan):
        clip, = plan.clips
        self.ledger.reserve("native", clip, lane_sha256=plan.fingerprint)


@contextmanager
def approved_output_recovery_native(plans, approvals, ledger, *, authorize_generation, generation_returned=None):
    """明示承認・使い切りの S48 GUI だけが 2 つの Native 起動を所有する。"""
    from .output_recovery_ledger import OutputRecoveryLedger
    from .session_gate import HOST, _verify_inventory

    if (type(plans) is not tuple or type(approvals) is not tuple or len(plans) != len(LANES)
            or len(approvals) != len(LANES) or type(ledger) is not OutputRecoveryLedger
            or not callable(authorize_generation)
            or (generation_returned is not None and not callable(generation_returned))):
        gate.refused("s48_lane_not_authorized")
    for plan, approval, lane in zip(plans, approvals, LANES, strict=True):
        check_output_recovery_fields(plan, approval)
        if plan.lane != lane:
            gate.refused("s48_lane_not_authorized")
        _validate_gui_fields(plan, approval, today=jst_day())
    first, second = plans
    if (os.environ.get("COMPUTERNAME") != HOST or Path(sys.executable) != Path(first.parent_python)
            or not sys.flags.isolated or not sys.dont_write_bytecode or sys.flags.optimize
            or second.inventory != first.inventory or second.pins != first.pins or second.gpu_record != first.gpu_record
            or second.parent_python != first.parent_python or second.reference_file != first.reference_file
            or second.rights_record != first.rights_record
            or replace(second.launch, work_root=first.launch.work_root) != first.launch):
        gate.refused("s48_lane_not_authorized")
    _verify_inventory(first, approvals[0].execution_sha)
    for plan, approval in zip(plans, approvals, strict=True):
        _validate_gui_fields(plan, approval, today=jst_day())
    _, fingerprints = _gui_handoff(first, approvals[0].record(), ledger.deadline, pid=os.getpid())
    if fingerprints != [plan.fingerprint for plan in plans]:
        gate.refused("s48_native_gui_authority_mismatch")

    def create_authority():
        return OutputRecoveryNativeAuthority(plans, approvals, ledger, 1, authorize_generation, generation_returned)

    with _gui_trial_latch(create_authority) as authority:
        try:
            authority.check()
            yield authority
        except BaseException:
            authority.fail("s48_native_stopped")
            raise
        finally:
            if len(authority.lanes_returned) != len(plans):
                authority.fail("s48_native_lane_incomplete")
