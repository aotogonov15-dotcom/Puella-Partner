"""Fixed S28 turn-one tail diagnosis. Generation and playback need separate approvals."""
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
import os
from pathlib import Path
import re
import sys

from app.normal.irodori_launch import LaunchSpec, absolute_path, canonical

from .gate import (ApprovedTailDiagnostic, FilePin, QUALITY_TAIL_PROOF_SCHEMA,
                   TailDiagnosticPlan, refused)
from .session_gate import HOST, TURNS


ROOT_NAME = "s29-audio-tail-quality-live-once"
PLAN_SCHEMA = "puella-audio-tail-quality-v1"
RECOMPARISON_SCHEMA = "puella-audio-tail-quality-recomparison-v2"
RECOMPARISON_ROOT = "s29-audio-tail-quality-recomparison-r2"
PCM_COMPARISON_SCHEMA = "puella-audio-tail-quality-pcm-comparison-v3"
PCM_COMPARISON_ROOT = "s29-audio-tail-quality-recomparison-r3"
RETAINED_WAV = "watermarked-comparison.wav"
ROUTES = ("reference", "gui")
ROUTE_SECONDS = 30
GAIN = 0.05
SAMPLE_RATE = 48000
REFERENCE_IDLE_SECONDS = 0.5
CLEANUP_SECONDS = 10
HISTORICAL_WAV_SHA = "66dc5a09ab4ecc9ae8e97549bc0e36ad4c97b8ecf5398e916115365663d499b9"


@dataclass(frozen=True, repr=False)
class QualityTailPlan(TailDiagnosticPlan):
    proof_schema = QUALITY_TAIL_PROOF_SCHEMA
    device_id_hex: str = field(kw_only=True)
    inventory: FilePin = field(kw_only=True)
    parent_python: str = field(kw_only=True)

    def __post_init__(self):
        if (type(self.launch) is not LaunchSpec or type(self.device_id_hex) is not str
                or re.fullmatch("(?:[0-9a-f]{2}){1,256}", self.device_id_hex) is None
                or type(self.inventory) is not FilePin
                or self.launch.timeouts.shutdown != 10):
            refused("s29_plan_refused")
        object.__setattr__(self, "parent_python", absolute_path(self.parent_python))
        super().__post_init__()

    @property
    def user(self):
        return TURNS[0][0]

    @property
    def speech(self):
        return TURNS[0][1]

    @property
    def assistant(self):
        return "「" + self.speech + "」"

    @property
    def retained_wav(self):
        return Path(self.root) / RETAINED_WAV

    def record(self):
        return dict(super().record(), schema=PLAN_SCHEMA, parent_python=self.parent_python,
                    inventory=self.inventory.record(),
                    comparison=dict(source=RETAINED_WAV, source_turn="S28/1",
                        historical_wav_sha256=HISTORICAL_WAV_SHA,
                        routes=list(ROUTES), starts_per_route=1, retries=0,
                        device_id_hex=self.device_id_hex, device_label="AW920H BT",
                        require_same_default=True, automatic_fallback=False,
                        windows_volume_percent=10, gain=GAIN,
                        reference_backend=f"Qt QAudioSink PCM16 {SAMPLE_RATE} Hz mono",
                        reference_idle_seconds=REFERENCE_IDLE_SECONDS,
                        gui_backend="Puella AudioPlayer / Qt QMediaPlayer",
                        timeout_seconds=ROUTE_SECONDS, cleanup_watch_seconds=CLEANUP_SECONDS))

    @classmethod
    def from_record(cls, value):
        try:
            launch = LaunchSpec.from_bootstrap_frame(canonical(value["launch"]) + b"\n")
            plan = cls(launch, value["root"], tuple(FilePin(**row) for row in value["pins"]),
                       value["gpu"], device_id_hex=value["comparison"]["device_id_hex"],
                       inventory=FilePin(**value["inventory"]), parent_python=value["parent_python"])
            if canonical(plan.record()) != canonical(value):
                refused("s29_plan_refused")
            return plan
        except (KeyError, TypeError, ValueError):
            refused("s29_plan_refused")

    def verify_pins(self):
        module = Path(__file__).absolute()
        required = {str(module.with_name(name)) for name in (
            "quality_gate.py", "quality_compare.py", "quality_players.py", "session_gate.py")}
        required.add(str(module.parents[2] / "docs" / "s29-audio-tail-quality-plan.md"))
        if not required.issubset({pin.path for pin in self.pins}):
            refused("s11_inventory_incomplete")
        self.inventory.verify()
        super().verify_pins()


@dataclass(frozen=True, repr=False)
class QualityRecomparisonPlan:
    """Playback-only plan using a historical generation, with a fresh ledger."""
    root: str
    source: QualityTailPlan
    source_execution_sha: str
    inventory: FilePin
    generation_result_sha256: str
    first_reference_start_sha256: str
    first_reference_result_sha256: str

    def __post_init__(self):
        if (type(self.source) is not QualityTailPlan or type(self.inventory) is not FilePin
                or not _hex(self.source_execution_sha, 40)
                or any(not _hex(digest, 64) for digest in (
                    self.generation_result_sha256, self.first_reference_start_sha256,
                    self.first_reference_result_sha256))):
            refused("s29_plan_refused")
        object.__setattr__(self, "root", absolute_path(self.root))

    @property
    def parent_python(self):
        return self.source.parent_python

    @property
    def launch(self):
        return self.source.launch

    @property
    def device_id_hex(self):
        return self.source.device_id_hex

    @property
    def retained_wav(self):
        return self.source.retained_wav

    def record(self):
        return dict(schema=RECOMPARISON_SCHEMA, root=self.root, source=self.source.record(),
            source_execution_sha=self.source_execution_sha, inventory=self.inventory.record(),
            generation_result_sha256=self.generation_result_sha256,
            first_reference_start_sha256=self.first_reference_start_sha256,
            first_reference_result_sha256=self.first_reference_result_sha256,
            wav_sha256=HISTORICAL_WAV_SHA, generate=0,
            comparison=dict(self.source.record()["comparison"], reference_observation="owner_thread_poll"))

    @property
    def fingerprint(self):
        return sha256(canonical(self.record())).hexdigest()

    @classmethod
    def from_record(cls, value):
        try:
            plan = cls(value["root"], QualityTailPlan.from_record(value["source"]),
                       value["source_execution_sha"], FilePin(**value["inventory"]),
                       value["generation_result_sha256"], value["first_reference_start_sha256"],
                       value["first_reference_result_sha256"])
            if canonical(plan.record()) != canonical(value):
                refused("s29_plan_refused")
            return plan
        except (KeyError, TypeError, ValueError):
            refused("s29_plan_refused")


@dataclass(frozen=True, repr=False)
class QualityPcmComparisonPlan(QualityRecomparisonPlan):
    baseline_plan: FilePin
    baseline_execution_sha: str
    baseline_plan_sha256: str
    baseline_reference_result_sha256: str
    baseline_gui_result_sha256: str

    def __post_init__(self):
        super().__post_init__()
        if (type(self.baseline_plan) is not FilePin or not _hex(self.baseline_execution_sha, 40)
                or any(not _hex(digest, 64) for digest in (
                    self.baseline_plan_sha256, self.baseline_reference_result_sha256,
                    self.baseline_gui_result_sha256))):
            refused("s29_plan_refused")

    def record(self):
        from app.services.pcm_playback import PCM_SETTLE_SECONDS

        record = super().record()
        return dict(record, schema=PCM_COMPARISON_SCHEMA, baseline=dict(
            plan=self.baseline_plan.record(), plan_sha256=self.baseline_plan_sha256,
            execution_sha=self.baseline_execution_sha,
            reference_result_sha256=self.baseline_reference_result_sha256,
            gui_result_sha256=self.baseline_gui_result_sha256),
            comparison=dict(record["comparison"], gui_backend="Puella AudioPlayer / Qt QAudioSink PCM16",
                            gui_idle_seconds=PCM_SETTLE_SECONDS, reference_release="synchronous_reset"))

    @classmethod
    def from_record(cls, value):
        try:
            baseline = value["baseline"]
            plan = cls(value["root"], QualityTailPlan.from_record(value["source"]),
                       value["source_execution_sha"], FilePin(**value["inventory"]),
                       value["generation_result_sha256"], value["first_reference_start_sha256"],
                       value["first_reference_result_sha256"], FilePin(**baseline["plan"]),
                       baseline["execution_sha"], baseline["plan_sha256"],
                       baseline["reference_result_sha256"], baseline["gui_result_sha256"])
            if canonical(plan.record()) != canonical(value):
                refused("s29_plan_refused")
            return plan
        except (KeyError, TypeError, ValueError):
            refused("s29_plan_refused")


def _hex(value, size):
    return type(value) is str and re.fullmatch(f"[0-9a-f]{{{size}}}", value) is not None


@dataclass(frozen=True)
class QualityGenerationApproval(ApprovedTailDiagnostic):
    retain_watermarked_wav_approved: bool


@dataclass(frozen=True)
class QualityPlaybackApproval:
    execution_sha: str
    plan_sha256: str
    approved_on: date
    both_routes_approved: bool
    endpoint_and_low_volume_confirmed: bool


def check_host(plan):
    if (os.name != "nt" or os.environ.get("COMPUTERNAME") != HOST
            or Path(sys.executable) != Path(plan.parent_python)
            or not sys.flags.isolated or not sys.dont_write_bytecode or sys.flags.optimize):
        refused("s29_not_authorized")


def check_root(plan):
    if (type(plan) is not QualityTailPlan or os.name != "nt"
            or Path(plan.root) != Path(__file__).absolute().parents[2] / "outputs" / ROOT_NAME):
        refused("s29_not_authorized")


def check_generation_scope(plan, approval):
    check_root(plan)
    if (type(approval) is not QualityGenerationApproval
            or approval.retain_watermarked_wav_approved is not True
            or type(approval.execution_sha) is not str
            or re.fullmatch("[0-9a-f]{40}", approval.execution_sha) is None):
        refused("s29_not_authorized")
