"""S27限定GUIの明示plan。データ読取は実行承認を発行しない。"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from pathlib import Path
import re
from typing import ClassVar

from app.normal.irodori_launch import canonical
from . import gate


GUI_PROOF_SCHEMAS = ("puella-s27-gui-proof-v1", "puella-s27-gui-proof-v2")


@dataclass(frozen=True, repr=False)
class GuiPlaybackPlan:
    # This is a delegated TTS-only descriptor, never the GUI execution plan.
    # Its v1 real_playback=0 remains valid for the old SafeSink operator only.
    tts: gate.TrialPlan
    device_id_hex: str
    gain: float = 0.05
    disable_debug_heap: bool = False
    _tts_type: ClassVar = gate.TrialPlan

    def __post_init__(self):
        if (type(self.tts) is not self._tts_type
                or type(self.device_id_hex) is not str
                or re.fullmatch(r"(?:[0-9a-f]{2}){1,1024}", self.device_id_hex) is None
                or type(self.gain) is not float or self.gain != 0.05
                or type(self.disable_debug_heap) is not bool):
            gate.refused("s27_gui_plan_refused")
        if len(self.raw) > gate.MAX_PLAN:
            gate.refused("s11_record_refused")

    def __getattr__(self, name):
        if name in {"launch", "root", "pins", "gpu_record", "character_id", "user",
                    "assistant", "speech", "settings"}:
            return getattr(self.tts, name)
        raise AttributeError(name)

    @property
    def proof_schema(self):
        return GUI_PROOF_SCHEMAS[1] if self.disable_debug_heap else GUI_PROOF_SCHEMAS[0]

    @property
    def environment(self):
        if not self.disable_debug_heap:
            return self.tts.environment
        return {**self.tts.environment, "_NO_DEBUG_HEAP": "1"}

    def record(self):
        record = dict(schema="puella-s27-gui-playback-v1",
            tts_only_descriptor=self.tts.record(),
            output=dict(device_id_hex=self.device_id_hex, gain=self.gain,
                        require_same_default=True, automatic_fallback=False),
            limits=dict(main=1, send=1, worker=1, preload=1, claim_character=1,
                generate=1, playback=1, real_playback=1, shutdown=1,
                overall_seconds=600, retries=0))
        if self.disable_debug_heap:
            record.update(schema="puella-s27-gui-playback-v2", child_debug_heap="disabled")
        return record

    @property
    def raw(self):
        return canonical(self.record())

    @property
    def fingerprint(self):
        return sha256(self.raw).hexdigest()

    @classmethod
    def from_record(cls, value):
        try:
            plan = cls(gate.TrialPlan.from_record(value["tts_only_descriptor"]),
                       value["output"]["device_id_hex"], value["output"]["gain"],
                       disable_debug_heap=value["schema"] == "puella-s27-gui-playback-v2")
            if canonical(plan.record()) != canonical(value):
                gate.refused("s27_gui_plan_refused")
            return plan
        except (KeyError, TypeError, ValueError):
            gate.refused("s27_gui_plan_refused")

    def verify_pins(self):
        self.tts.verify_pins()
        app = Path(__file__).absolute().parents[1]
        required = {str(app / "s11" / name) for name in ("gui_gate.py", "gui_operator.py")}
        required |= {str(app / "normal" / name) for name in
                     ("window.py", "audio.py", "controller.py")}
        required.add(str(app / "services" / "audio_player.py"))
        if not required.issubset({pin.path for pin in self.pins}):
            gate.refused("s11_inventory_incomplete")


@dataclass(frozen=True)
class ApprovedGuiPlayback(gate.ApprovedTrial):
    real_playback_approved: bool
    output_device_confirmed: bool
    debug_heap_diagnostics_risk_accepted: bool = False

    def record(self):
        record = super().record()
        if self.debug_heap_diagnostics_risk_accepted is False:
            del record["debug_heap_diagnostics_risk_accepted"]
        return record


def validate_gui_approval(plan, approval, *, state_reader=gate.repository_state, today=None):
    if type(plan) is not GuiPlaybackPlan or type(approval) is not ApprovedGuiPlayback:
        gate.refused("s27_gui_not_authorized")
    return _validate_gui_fields(plan, approval, state_reader=state_reader, today=today)


def _validate_gui_fields(plan, approval, *, state_reader=gate.repository_state, today=None):
    current = date.today() if today is None else today
    if (type(current) is not date or type(approval.approved_on) is not date
            or approval.approved_on != current
            or type(approval.execution_sha) is not str
            or re.fullmatch("[0-9a-f]{40}", approval.execution_sha) is None
            or approval.plan_sha256 != plan.fingerprint
            or approval.debug_heap_diagnostics_risk_accepted is not plan.disable_debug_heap
            or any(v is not True for v in (
                approval.sony_personal_risk_accepted, approval.gpu_metadata_confirmed,
                approval.runtime_inventory_reviewed, approval.local_runtime_network_trust_accepted,
                approval.independent_review_passed, approval.real_playback_approved,
                approval.output_device_confirmed))):
        gate.refused("s27_gui_not_authorized")
    if state_reader() != (approval.execution_sha, True):
        gate.refused("s27_gui_not_authorized")
    root = gate.safe_path(plan.root)
    if root.exists() or not root.parent.is_dir():
        gate.refused("s11_trial_consumed")
    return approval


@contextmanager
def approved_gui_run(plan, approval):
    """Trusted operator only: exact final plan/SHA/device requires new consent.

    No CLI/JSON/environment/settings entry reaches this context. It shares S11's
    existing single-use active session, Native creator and child handoff.
    """
    validate_gui_approval(plan, approval)
    with _gui_session(plan, approval, gate.TrialSession) as session:
        yield session


@contextmanager
def _gui_trial_latch(create_owner):
    with gate._lock:
        if gate._spent or gate._active is not None:
            gate.refused("s11_trial_consumed")
        gate._spent = True
        owner = create_owner()
        gate._active = owner
    try:
        yield owner
    finally:
        owner.closed = True
        with gate._lock:
            gate._active = None


@contextmanager
def _gui_session(plan, approval, session_type):
    with _gui_trial_latch(lambda: session_type(plan, live=True)) as session:
        session.initialize(approval)
        plan.verify_pins()
        yield session
