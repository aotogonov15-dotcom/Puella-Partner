"""S51の通常起動と保存先に束縛されたNative試用。"""
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
import os
from pathlib import Path
import re
import sys
from types import MappingProxyType

from . import gate
from .daily_voice_gate import (ApprovedDailyVoiceLane, DailyVoiceDescriptor, DailyVoiceLanePlan,
                               _canonical_receipt, _digest, _read_gui_handoff, _repository,
                               _require_previous_gui_return, jst_day)
from .free_input_voice_gate import reviewed_reference_scope
from .gui_gate import _gui_trial_latch, _validate_gui_fields
from .output_recovery_gate import SCOPE_PATH as S48_SCOPE_PATH, _projection
from .reference_gate import _hex
from .s50_daily_voice_gate import S50DailyVoiceNativeAuthority, S50DailyVoiceSession
from .s51_daily_launch_ledger import S51DailyLaunchLedger


SCOPE_PATH = "docs/s51-daily-launch-plan.json"
SCOPE_SHA256 = "62aaa21dd012cc1056251426c2f6f7b26e131fb42cb026271762efe907fb2a66"
LANES = MappingProxyType({"2-A": (1, "A", (2,)), "3-A": (2, "A", (3,))})
REQUIRED_PINS = ("s11/daily_voice_gate.py", "s11/output_recovery_gate.py", "s11/output_recovery_ledger.py",
                 "s11/s50_daily_voice_gate.py", "s11/s50_daily_voice_ledger.py",
                 "s11/s51_daily_launch_gate.py", "s11/s51_daily_launch_ledger.py",
                 "s11/s51_daily_launch_operator.py", "s11/session_verify.py", "s11/managed_sequence_verify.py",
                 "normal/__main__.py", "normal/launch.py")
REQUIRED_REPO_PINS = (SCOPE_PATH, "scripts/s51_daily_launch_pilot.py")
GUI_SCHEMA = "puella-s51-daily-launch-execution-v1"
GUI_CONDITIONS = ("reference_approved", "retention_confirmed", "local_runtime_accepted",
                  "mocked_daily_launch_passed", "independent_review_passed")
_INVOCATION = re.compile(r"s51-daily-launch-voice-[0-9]{8}-([0-9a-f]{12})-once")


def invocation_name(approved_on, run_id):
    if type(approved_on) is not date:
        gate.refused("s51_approval_day_changed")
    if not _hex(run_id, 12):
        gate.refused("s51_run_id_invalid")
    return f"s51-daily-launch-voice-{approved_on:%Y%m%d}-{run_id}-once"


def invocation_id(root):
    match = _INVOCATION.fullmatch(root.name)
    if match is None:
        gate.refused("s51_scope_mismatch")
    return match[1]


def _reference_binding(scope, anchor):
    source = scope["source"]
    path = anchor / S48_SCOPE_PATH
    pin, original, device = reviewed_reference_scope(path)
    raw = gate.read_bounded(path)
    if (source != dict(alias="A", reviewed_scope=S48_SCOPE_PATH, reviewed_scope_sha256=pin.sha256,
                      keep_until="after_review")
            or len(raw) != pin.bytes or sha256(raw).hexdigest() != pin.sha256):
        gate.refused("s51_scope_mismatch")
    return gate.decode(raw)["reference"]["character_id"], original, device


def reference_character(scope, anchor):
    return _reference_binding(scope, anchor)[0]


@dataclass(frozen=True, repr=False)
class S51DailyLaunchDescriptor(DailyVoiceDescriptor):
    _lanes = LANES
    _descriptor_schema = "puella-s51-daily-launch-descriptor-v1"


@dataclass(frozen=True, repr=False)
class S51DailyLaunchLanePlan(DailyVoiceLanePlan):
    store_id: str = field(kw_only=True)

    _tts_type = S51DailyLaunchDescriptor
    _lanes = LANES
    _schema = "puella-s51-daily-launch-lane-v1"
    proof_schema = gate.S51_DAILY_LAUNCH_PROOF_SCHEMA
    reference_scope = "local S51 only"

    def __post_init__(self):
        if not _hex(self.store_id, 32):
            gate.refused("s51_store_mismatch")
        super().__post_init__()

    def record(self):
        return dict(super().record(), store_id=self.store_id)

    @classmethod
    def from_record(cls, value):
        try:
            plan = cls(cls._tts_type.from_record(value["tts_only_descriptor"]),
                       value["output"]["device_id_hex"], value["output"]["gain"],
                       disable_debug_heap="child_debug_heap" in value,
                       reference_file=gate.FilePin(**value["reference"]), rights_record=gate.FilePin(**value["rights"]),
                       inventory=gate.FilePin(**value["inventory"]), parent_python=value["parent_python"],
                       scope_file=gate.FilePin(**value["scope"]), scope_sha256=value["scope_sha256"],
                       lane=value["lane"], character=value["character_id"], clip_hashes=tuple(value["clip_sha256"]),
                       store_id=value["store_id"])
            if gate.canonical(plan.record()) != gate.canonical(value):
                gate.refused("s51_lane_plan_refused")
            return plan
        except (KeyError, TypeError, ValueError):
            gate.refused("s51_lane_plan_refused")

    @staticmethod
    def _scope_digest():
        return SCOPE_SHA256

    def _reference_input_paths(self):
        private = self.group_root.with_name(self.group_root.name + "-inputs")
        return private / "reference-a.wav", private / "reference-a.rights.json"

    def _required_pins(self):
        root = _repository()
        return {str(root / "app" / name) for name in REQUIRED_PINS} | {str(root / name) for name in REQUIRED_REPO_PINS}

    def verify_store(self):
        root = self.group_root / "chat"
        marker = gate.decode(gate.read_bounded(root / "normal-chat.json"))
        expected = dict(type="puella-normal-chat", version=1, store_id=self.store_id)
        database = gate.safe_path(root / "conversations/conversations.sqlite3", exists=True)
        if (gate.canonical(marker) != gate.canonical(expected)
                or not database.is_file() or database.stat().st_nlink != 1):
            gate.refused("s51_store_mismatch")

    def verify_scope(self):
        root = self.group_root
        anchor = root.parent.parent
        invocation_id(root)
        if (root.parent.name != "outputs"
                or self.scope_file.path != str(_repository() / SCOPE_PATH)
                or self.parent_python != str(anchor / ".venv/Scripts/python.exe")):
            gate.refused("s51_scope_mismatch")
        scope = self._read_scope("s51_scope_mismatch")
        character, original, output = _reference_binding(scope, anchor)
        clip, = self.clips
        phase = scope["phases"][clip - 1]
        projection = _projection(phase)
        if (scope["schema"] != "puella-s51-daily-launch-plan-v1" or scope["execution_authority"] is not False
                or scope["output"] != dict(label="AW920H Bluetooth", gain=self.gain)
                or self.device_id_hex != output or self.character_id != character
                or self.reference_file.sha256 != original.sha256 or self.reference_file.bytes != original.bytes
                or phase["index"] != clip or phase["launch"] != self.launch_number or phase["audio"] is not True
                or phase["audio_action"] != "PLAY_NEW_REPLY_AFTER_SQLITE_COMMIT"
                or len(projection.speech) != 1 or (_digest(projection.speech[0]),) != self.clip_hashes
                or not 0 < len(projection.speech[0].encode("utf-8")) <= scope["limits"]["clip_utf8_bytes"]):
            gate.refused("s51_scope_mismatch")
        self.verify_store()
        return scope

    def verify_rights(self):
        super().verify_rights()
        raw = gate.read_bounded(self.rights_record.path)
        if sha256(raw).hexdigest() != self.rights_record.sha256 or gate.decode(raw)["keep_until"] != "after_review":
            gate.refused("s51_scope_mismatch")


@dataclass(frozen=True)
class ApprovedS51DailyLaunchLane(ApprovedDailyVoiceLane):
    """当日の保存先とNative枠を含む、S51専用の承認。"""


def check_s51_daily_launch_fields(plan, approval):
    if (type(plan) is not S51DailyLaunchLanePlan or type(approval) is not ApprovedS51DailyLaunchLane
            or os.name != "nt" or not _hex(approval.execution_sha, 40)
            or approval.scope_sha256 != plan.scope_sha256
            or any(value is not True for value in (
                approval.daily_voice_approved, approval.reference_permission_reviewed, approval.retention_confirmed))):
        gate.refused("s51_lane_not_authorized")
    if plan.group_root.name != invocation_name(approval.approved_on, invocation_id(plan.group_root)):
        gate.refused("s51_approval_day_changed")
    plan.verify_scope()


def _gui_handoff(plan, approval, deadline, *, pid=None):
    # Windowsのvenvランチャーを経由する子は、GUI開始記録のハッシュを照合する。
    binding, proof = _read_gui_handoff(plan, approval, deadline, schema=GUI_SCHEMA, conditions=GUI_CONDITIONS, pid=pid)
    _require_previous_gui_return(plan, proof, GUI_SCHEMA)
    if plan.launch_number == 2:
        closure, _ = _canonical_receipt(plan.group_root / "evidence/gui-closed-1.json")
        if closure.get("store_id") != plan.store_id:
            gate.refused("s51_store_mismatch")
    return binding, proof["lane_fingerprints"]


def _saved_receipts(plan, through):
    scope = plan.verify_scope()
    records = []
    for clip in range(1, through + 1):
        projection = _projection(scope["phases"][clip - 1])
        speech, = projection.speech
        saved, _ = _canonical_receipt(plan.group_root / "evidence" / f"saved-{clip}.json")
        ids = {name: saved.get(name) for name in ("conversation_id", "turn_id", "generation")}
        expected = dict(scope_sha256=plan.scope_sha256, store_id=plan.store_id, index=clip, seq=clip,
                        character="A", full_sha256=_digest(projection.text), speech_sha256=_digest(speech), **ids)
        if (not all(_hex(value, 32) for value in ids.values())
                or gate.canonical(saved) != gate.canonical(expected)
                or (records and saved["conversation_id"] != records[0]["conversation_id"])
                or any(old["turn_id"] == saved["turn_id"] or old["generation"] == saved["generation"] for old in records)):
            gate.refused("s51_saved_turn_mismatch")
        records.append(saved)
    return records


class S51DailyLaunchSession(S50DailyVoiceSession):
    plan_type = S51DailyLaunchLanePlan
    _binding_schema = "puella-s51-native-lane-binding-v1"
    _return_schema = "puella-s51-native-lane-return-v1"
    _gui_handoff = staticmethod(_gui_handoff)

    def _attach_observer(self):
        clip, = self.plan.clips
        _saved_receipts(self.plan, clip - 1)
        self._observer = S51DailyLaunchLedger(self.plan.group_root, self.plan.scope_sha256, clock=self.clock)
        self._observer.observe(self.plan.launch_number, deadline=self.group_deadline,
                               next_clip=clip, lane_sha256=self.plan.fingerprint)

    def _saved_turn(self, clip, speech):
        receipt = _saved_receipts(self.plan, clip)[-1]
        if receipt["speech_sha256"] != _digest(speech):
            gate.refused("s51_saved_turn_mismatch")
        return _digest(receipt)


class S51DailyLaunchNativeAuthority(S50DailyVoiceNativeAuthority):
    _session_type = S51DailyLaunchSession

    def _admit_native(self, plan):
        clip, = plan.clips
        _saved_receipts(plan, clip - 1)
        super()._admit_native(plan)


@contextmanager
def approved_s51_daily_launch_native(plans, approvals, ledger, launch, *,
                                     authorize_generation, generation_returned=None):
    """承認されたGUIプロセスに、該当する起動のNative枠を一度だけ渡す。"""
    from .session_gate import HOST, _verify_inventory

    if (type(launch) is not int or launch not in (1, 2)
            or type(plans) is not tuple or len(plans) != 1 or type(approvals) is not tuple or len(approvals) != 1
            or type(ledger) is not S51DailyLaunchLedger or not callable(authorize_generation)
            or (generation_returned is not None and not callable(generation_returned))):
        gate.refused("s51_lane_not_authorized")
    plan, = plans
    approval, = approvals
    check_s51_daily_launch_fields(plan, approval)
    if (plan.launch_number != launch or os.environ.get("COMPUTERNAME") != HOST
            or sys.executable != plan.parent_python or not sys.flags.isolated
            or not sys.dont_write_bytecode or sys.flags.optimize):
        gate.refused("s51_lane_not_authorized")
    _validate_gui_fields(plan, approval, today=jst_day())
    _verify_inventory(plan, approval.execution_sha)
    _validate_gui_fields(plan, approval, today=jst_day())
    ledger.check_gui_binding(plan.group_root, plan.scope_sha256, launch)
    _gui_handoff(plan, approval.record(), ledger.deadline, pid=os.getpid())

    def create_authority():
        return S51DailyLaunchNativeAuthority(plans, approvals, ledger, launch, authorize_generation, generation_returned)

    with _gui_trial_latch(create_authority) as authority:
        try:
            authority.check()
            yield authority
        except BaseException:
            authority.fail("s51_native_stopped")
            raise
        finally:
            if len(authority.lanes_returned) != 1:
                authority.fail("s51_native_lane_incomplete")
