"""One supervised S49 Native session on the saved MAIN conversation."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType

from . import gate, paid_voice_gate as paid
from .gui_gate import ApprovedGuiPlayback
from .output_recovery_gate import SCOPE_PATH as S48_SCOPE_PATH, SCOPE_SHA256 as S48_SCOPE_SHA256
from .reference_gate import _approved_reference_run, _check_reference_approval


SCHEMA = "puella-s49-free-input-voice-v2"
INVOCATION = "s49-free-input-voice-r2-once"
SCOPE_PATH = "docs/s49-free-input-voice-r2-plan.json"
SCOPE_SHA256 = "c4cf61eb56bf212a74f7401021d24c1c2a9705fe5eb12b60b78bcc37319995c2"
TURN_ROLES = ("MAIN", "MAIN", "MAIN")
CONVERSATIONS = MappingProxyType(dict(MAIN=paid.CONVERSATIONS["MAIN"]))
REQUIRED_PINS = (*paid.REQUIRED_PINS, "s11/free_input_voice_gate.py")
REQUIRED_REPOSITORY_PINS = (SCOPE_PATH, "scripts/s31_structured_sub_trial.py", "scripts/s46_paid_voice_trial.py",
                            "scripts/prepare_s38_reference_demo.py", "scripts/prepare_s49_free_input_voice.py",
                            "scripts/s49_free_input_voice_trial.py", "scripts/s49_free_input_voice_operator.py")


def invocation_root():
    return Path(__file__).absolute().parents[2] / "outputs" / INVOCATION


def reviewed_reference_scope(path):
    """Read only the fingerprinted S48 metadata for A and its output."""
    raw = gate.read_bounded(path)
    if sha256(raw).hexdigest() != S48_SCOPE_SHA256:
        gate.refused("s49_reference_a_unconfirmed")
    scope = gate.decode(raw)
    if scope["schema"] != "puella-s48-output-recovery-pilot-fixed-plan-v1":
        gate.refused("s49_reference_a_unconfirmed")
    return (gate.FilePin(str(path), len(raw), S48_SCOPE_SHA256),
            gate.FilePin(**scope["reference"]["source"]), scope["output"]["device_id_hex"])


@dataclass(frozen=True, repr=False)
class FreeInputVoicePlan(paid.PaidVoicePlan):
    schema = SCHEMA
    proof_schema = gate.FREE_INPUT_VOICE_PROOF_SCHEMA
    reference_scope = "s49_r2_local_a_single_main_conversation_paid_voice_once"
    scope_path = SCOPE_PATH
    scope_sha256 = SCOPE_SHA256
    required_repository_pins = REQUIRED_REPOSITORY_PINS
    turn_roles = TURN_ROLES
    conversations = CONVERSATIONS
    clips_per_turn = 3
    max_clips = clips_per_turn * len(TURN_ROLES)

    def _output_record(self, value):
        return dict(value, device_label="AW920H Bluetooth", listening_volume_control="participant")

    def record(self):
        value = super().record()
        value.update(input_mode="participant_free_input", turn_roles=list(self.turn_roles),
                     conversation_id=self.conversations["MAIN"], reference_alias="A")
        value["limits"].update(gui_launches=1, max_output_tokens=512)
        return value

    def verify_pins(self):
        source = str(Path(__file__).absolute())
        if source not in {pin.path for pin in self.pins}:
            gate.refused("s11_inventory_incomplete")
        super().verify_pins()

    def verify_reference_a(self):
        scope_suffix = Path(S48_SCOPE_PATH).parts
        candidates = [pin for pin in self.pins if Path(pin.path).parts[-len(scope_suffix):] == scope_suffix]
        if len(candidates) != 1 or candidates[0].sha256 != S48_SCOPE_SHA256:
            gate.refused("s49_reference_a_unconfirmed")
        pin, source_a, device_id = reviewed_reference_scope(candidates[0].path)
        if (pin != candidates[0] or self.reference_file.sha256 != source_a.sha256
                or self.reference_file.bytes != source_a.bytes):
            gate.refused("s49_reference_a_unconfirmed")
        if self.device_id_hex != device_id:
            gate.refused("s49_output_mismatch")


@dataclass(frozen=True)
class ApprovedFreeInputVoice(ApprovedGuiPlayback):
    scope_sha256: str = field(kw_only=True)
    reference_a_sha256: str = field(kw_only=True)
    reference_a_bytes: int = field(kw_only=True)
    device_id_hex: str = field(kw_only=True)
    supervised_free_input_approved: bool = field(kw_only=True)
    reference_permission_reviewed: bool = field(kw_only=True)
    retention_confirmed: bool = field(kw_only=True)
    paid_chat_approved: bool = field(kw_only=True)
    project_and_billing_confirmed: bool = field(kw_only=True)
    model_access_confirmed: bool = field(kw_only=True)
    same_day_standard_pricing_confirmed: bool = field(kw_only=True)


def check_free_input_voice_fields(plan, approval):
    if (type(plan) is not FreeInputVoicePlan or type(approval) is not ApprovedFreeInputVoice
            or approval.scope_sha256 != plan.scope_sha256
            or approval.reference_a_sha256 != plan.reference_file.sha256
            or type(approval.reference_a_bytes) is not int
            or approval.reference_a_bytes != plan.reference_file.bytes
            or approval.device_id_hex != plan.device_id_hex
            or any(value is not True for value in (
                approval.supervised_free_input_approved, approval.paid_chat_approved,
                approval.project_and_billing_confirmed, approval.model_access_confirmed,
                approval.same_day_standard_pricing_confirmed))):
        gate.refused("s49_free_input_voice_not_authorized")
    _check_reference_approval(plan, approval, invocation_root(), approval_type=ApprovedFreeInputVoice,
                              require_windows_volume=False)
    plan.verify_reference_a()


class FreeInputVoiceSession(paid.PaidVoiceSession):
    plan_type = FreeInputVoicePlan


@contextmanager
def approved_free_input_voice(plan, approval):
    """Enter only after explicit approval of the exact S49 runtime plan."""
    with _approved_reference_run(plan, approval, FreeInputVoiceSession) as session:
        session.check_admission()
        yield session
