"""S50 専用の Native 起動枠と、GUI・保存・実行台帳の照合。"""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
import os
import sys

from . import gate
from .daily_voice_gate import (ApprovedDailyVoiceLane, DailyVoiceDescriptor, DailyVoiceLanePlan,
                               _digest, _read_gui_handoff, _repository, _require_previous_gui_return, jst_day)
from .gui_gate import _gui_trial_latch, _validate_gui_fields
from .output_recovery_gate import (SCOPE_PATH as S48_SCOPE_PATH, OutputRecoveryNativeAuthority,
                                   OutputRecoverySession, _projection)
from .reference_gate import _hex


SCOPE_SHA256 = "8624718066aee670ae073dcbbb1efe7a71786692e5aaa1e6febe7e135c1be723"
SCOPE_PATH = "outputs/s50-daily-voice-pilot-r3-preparation/fixed-plan.json"
INVOCATION = "s50-daily-voice-pilot-20261124-r3-once"
LANES = MappingProxyType({"2-A": (1, "A", (2,)), "3-A": (2, "A", (3,)), "5-A": (2, "A", (5,))})
REQUIRED_PINS = ("s11/daily_voice_gate.py", "s11/output_recovery_gate.py", "s11/output_recovery_ledger.py",
                 "s11/s50_daily_voice_gate.py", "s11/s50_daily_voice_ledger.py", "s11/s50_daily_voice_operator.py",
                 "s11/session_verify.py", "s11/managed_sequence_verify.py", "normal/__main__.py")
GUI_SCHEMA = "puella-s50-daily-voice-execution-v1"
GUI_CONDITIONS = ("reference_approved", "retention_confirmed", "local_runtime_accepted",
                  "mocked_recovery_passed", "independent_review_passed")
_AUDIO_ACTIONS = {
    2: "STOP_BY_AUDIO_BUTTON_WHILE_PLAYING",
    3: "DISCONNECT_AW920H_WHILE_PLAYING",
    5: "PLAY_NEW_REPLY_AFTER_MANUAL_REENABLE",
}


def reference_character(scope, anchor):
    from .free_input_voice_gate import reviewed_reference_scope

    source = scope["source"]
    scope_path = anchor / S48_SCOPE_PATH
    previous_pin, original, device = reviewed_reference_scope(scope_path)
    raw = gate.read_bounded(scope_path)
    if (source["alias"] != "A" or source["reviewed_scope"] != S48_SCOPE_PATH
            or source["reviewed_scope_sha256"] != previous_pin.sha256
            or len(raw) != previous_pin.bytes or sha256(raw).hexdigest() != previous_pin.sha256
            or source["sha256"] != original.sha256 or source["bytes"] != original.bytes
            or scope["output"]["device_id_hex"] != device):
        gate.refused("s50_scope_mismatch")
    return gate.decode(raw)["reference"]["character_id"]


@dataclass(frozen=True, repr=False)
class S50DailyVoiceDescriptor(DailyVoiceDescriptor):
    _lanes = LANES
    _descriptor_schema = "puella-s50-daily-voice-descriptor-v1"


@dataclass(frozen=True, repr=False)
class S50DailyVoiceLanePlan(DailyVoiceLanePlan):
    _tts_type = S50DailyVoiceDescriptor
    _lanes = LANES
    _schema = "puella-s50-daily-voice-lane-v1"
    proof_schema = gate.S50_DAILY_VOICE_PROOF_SCHEMA
    reference_scope = "local S50 only"

    @staticmethod
    def _scope_digest():
        return SCOPE_SHA256

    def _reference_input_paths(self):
        private = self.group_root.with_name(self.group_root.name + "-inputs")
        return private / "reference-a.wav", private / "reference-a.rights.json"

    def _required_pins(self):
        root = _repository()
        return {str(root / "app" / name) for name in REQUIRED_PINS} | {str(root / "scripts/s50_daily_voice_pilot.py")}

    def verify_scope(self):
        root = self.group_root
        anchor = root.parent.parent
        if (root.name != INVOCATION or root.parent.name != "outputs"
                or Path(self.scope_file.path) != anchor / SCOPE_PATH):
            gate.refused("s50_scope_mismatch")
        scope = self._read_scope("s50_scope_mismatch")
        paths = scope["paths"]
        source = scope["source"]
        clip, = self.clips
        phase = scope["phases"][clip - 1]
        projection = _projection(phase)
        if (scope["schema"] != "puella-s50-daily-voice-pilot-conditions-v1"
                or scope["execution_authority"] is not False
                or gate.safe_path(anchor / paths["run_root"]) != root
                or gate.safe_path(anchor / paths["data"]) != root / "chat"
                or gate.safe_path(anchor / paths["evidence"]) != root / "evidence"
                or scope["output"]["device_id_hex"] != self.device_id_hex
                or self.character_id != reference_character(scope, anchor)
                or source["sha256"] != self.reference_file.sha256 or source["bytes"] != self.reference_file.bytes
                or phase["index"] != clip or phase["launch"] != self.launch_number
                or phase["audio_action"] != _AUDIO_ACTIONS[clip]
                or len(projection.speech) != 1 or (_digest(projection.speech[0]),) != self.clip_hashes
                or len(projection.speech[0].encode("utf-8")) > scope["limits"]["clip_utf8_bytes"]):
            gate.refused("s50_scope_mismatch")
        return scope


@dataclass(frozen=True)
class ApprovedS50DailyVoiceLane(ApprovedDailyVoiceLane):
    """S50 専用の GUI ハンドオフから構成した承認。"""


def check_s50_daily_voice_fields(plan, approval):
    if (type(plan) is not S50DailyVoiceLanePlan or type(approval) is not ApprovedS50DailyVoiceLane
            or os.name != "nt" or not _hex(approval.execution_sha, 40)
            or type(approval.approved_on) is not date
            or approval.scope_sha256 != plan.scope_sha256
            or any(value is not True for value in (
                approval.daily_voice_approved, approval.reference_permission_reviewed, approval.retention_confirmed))):
        gate.refused("s50_lane_not_authorized")
    if approval.approved_on.isoformat() != plan.verify_scope()["prepared_on_jst"]:
        gate.refused("s50_approval_day_changed")


def _gui_handoff(plan, approval, deadline, *, pid=None):
    binding, proof = _read_gui_handoff(plan, approval, deadline, schema=GUI_SCHEMA, conditions=GUI_CONDITIONS, pid=pid)
    _require_previous_gui_return(plan, proof, GUI_SCHEMA)
    return binding, proof["lane_fingerprints"]


class S50DailyVoiceSession(OutputRecoverySession):
    plan_type = S50DailyVoiceLanePlan
    _binding_schema = "puella-s50-native-lane-binding-v1"
    _return_schema = "puella-s50-native-lane-return-v1"
    _gui_handoff = staticmethod(_gui_handoff)

    def _attach_observer(self):
        from .s50_daily_voice_ledger import S50DailyVoiceLedger

        self._observer = S50DailyVoiceLedger(self.plan.group_root, self.plan.scope_sha256, clock=self.clock)
        self._observer.observe(self.plan.launch_number, deadline=self.group_deadline,
                               next_clip=self.plan.clips[0], lane_sha256=self.plan.fingerprint)

    def _phase_receipt(self, frame, index, side):
        name, receipt = super()._phase_receipt(frame, index, side)
        if frame["type"] == "prepare_voice":
            clip, = self.plan.clips
            witness = dict(frame_sha256=receipt["frame_sha256"])
            if side == "child":
                self._observer.verify_preparation(clip, **witness)
            else:
                if self.authority is None:
                    gate.refused("s50_lane_not_authorized")
                self.authority.check()
                self.authority.ledger.reserve("prepare", clip, **witness)
        return name, receipt


class S50DailyVoiceNativeAuthority(OutputRecoveryNativeAuthority):
    _session_type = S50DailyVoiceSession

    def _check_ledger(self, *, cleanup):
        if cleanup:
            self.ledger.check_cleanup()
        else:
            self.ledger.check()


@contextmanager
def approved_s50_daily_voice_native(plans, approvals, ledger, launch, *, authorize_generation, generation_returned=None):
    """承認された GUI プロセスに、この起動で使う枠だけを渡す。"""
    from .s50_daily_voice_ledger import S50DailyVoiceLedger
    from .session_gate import HOST, _verify_inventory

    expected = tuple(lane for lane, (number, _, _) in LANES.items() if number == launch)
    if (type(launch) is not int or not expected or type(plans) is not tuple or type(approvals) is not tuple
            or len(plans) != len(expected) or len(approvals) != len(expected)
            or type(ledger) is not S50DailyVoiceLedger or not callable(authorize_generation)
            or (generation_returned is not None and not callable(generation_returned))):
        gate.refused("s50_lane_not_authorized")
    for plan, approval, lane in zip(plans, approvals, expected, strict=True):
        check_s50_daily_voice_fields(plan, approval)
        if plan.lane != lane:
            gate.refused("s50_lane_not_authorized")
        _validate_gui_fields(plan, approval, today=jst_day())
    first = plans[0]
    if (os.environ.get("COMPUTERNAME") != HOST or Path(sys.executable) != Path(first.parent_python)
            or not sys.flags.isolated or not sys.dont_write_bytecode or sys.flags.optimize
            or any(plan.inventory != first.inventory or plan.parent_python != first.parent_python
                   or plan.pins != first.pins or plan.gpu_record != first.gpu_record
                   or plan.reference_file != first.reference_file or plan.rights_record != first.rights_record
                   or replace(plan.launch, work_root=first.launch.work_root) != first.launch for plan in plans[1:])):
        gate.refused("s50_lane_not_authorized")
    _verify_inventory(first, approvals[0].execution_sha)
    for plan, approval in zip(plans, approvals, strict=True):
        _validate_gui_fields(plan, approval, today=jst_day())
    _, fingerprints = _gui_handoff(first, approvals[0].record(), ledger.deadline, pid=os.getpid())
    if fingerprints != [plan.fingerprint for plan in plans]:
        gate.refused("s50_native_gui_authority_mismatch")

    def create_authority():
        return S50DailyVoiceNativeAuthority(plans, approvals, ledger, launch, authorize_generation, generation_returned)

    with _gui_trial_latch(create_authority) as authority:
        try:
            authority.check()
            yield authority
        except BaseException:
            authority.fail("s50_native_stopped")
            raise
        finally:
            if len(authority.lanes_returned) != len(plans):
                authority.fail("s50_native_lane_incomplete")
