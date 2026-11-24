"""S11 trusted-operator handoff, not a general authorization service.

No CLI, environment or settings file invokes approved_run. Only a human-approved
operator may call it after the final SHA/plan/rights decision is authorized.
Offline tests use a non-live session, which cannot allocate real primitives.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from threading import Lock
from time import monotonic
from types import MappingProxyType

from app.normal.irodori_launch import LaunchSpec, absolute_path, canonical
from app.normal.tts_worker import TtsWorkerError

MAX_PLAN = 65536
S28_PROOF_SCHEMA = "puella-s28-audio-session-proof-v1"
QUALITY_TAIL_PROOF_SCHEMA = "puella-audio-tail-quality-proof-v1"
REFERENCE_GUI_PROOF_SCHEMA = "puella-s38-reference-proof-v1"
MANAGED_REFERENCE_GUI_PROOF_SCHEMA = "puella-s44-managed-reference-proof-v1"
MANAGED_SEQUENCE_PROOF_SCHEMA = "puella-s45-managed-sequence-proof-v1"
PAID_VOICE_PROOF_SCHEMA = "puella-s46-paid-voice-proof-v1"
DAILY_VOICE_PROOF_SCHEMA = "puella-s47-daily-voice-lane-proof-v1"
OUTPUT_RECOVERY_PROOF_SCHEMA = "puella-s48-output-recovery-lane-proof-v1"
FREE_INPUT_VOICE_PROOF_SCHEMA = "puella-s49-free-input-voice-proof-v2"
S50_DAILY_VOICE_PROOF_SCHEMA = "puella-s50-daily-voice-lane-proof-v1"
S51_DAILY_LAUNCH_PROOF_SCHEMA = "puella-s51-daily-launch-lane-proof-v1"
CHARACTER = "s11-synthetic-akari"
USER = "音声の動作を確認してください。"
SPEECH = "これは音声の動作確認です。"
ASSISTANT = "「" + SPEECH + "」"
SETTINGS = dict(num_steps=16, t_schedule_mode="sway", sway_coeff=-1.0,
    cfg_guidance_mode="independent", cfg_scale_text=3.0, cfg_scale_speaker=7.0,
    duration_scale=1.0, seed=1234, num_candidates=1, decode_mode="sequential",
    ref_normalize_db=-16.0, ref_ensure_max=True, max_ref_seconds=30.0)
_lock = Lock()
_active = None
_spent = False


def refused(code="s11_not_authorized"):
    raise TtsWorkerError(code)


def safe_path(value, *, exists=False):
    path = Path(absolute_path(str(value)))
    for ancestor in (path, *path.parents):
        try:
            info = ancestor.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            refused("s11_path_refused")
    if exists and not path.exists():
        refused("s11_path_refused")
    return path


def read_bounded(path):
    path = safe_path(path, exists=True)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_PLAN:
        refused("s11_record_refused")
    with path.open("rb") as source:
        raw = source.read(MAX_PLAN + 1)
    if len(raw) > MAX_PLAN:
        refused("s11_record_refused")
    return raw


def decode(raw):
    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                refused("s11_record_refused")
            value[key] = item
        return value
    try:
        return json.loads(raw, object_pairs_hook=pairs,
            parse_constant=lambda _: refused("s11_record_refused"))
    except (TypeError, ValueError, UnicodeError):
        refused("s11_record_refused")


def write_once(path, value):
    raw = canonical(value) + b"\n"
    if len(raw) > MAX_PLAN:
        refused("s11_record_refused")
    path = safe_path(path)
    with path.open("xb") as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())


@dataclass(frozen=True)
class FilePin:
    path: str
    bytes: int
    sha256: str

    def __post_init__(self):
        object.__setattr__(self, "path", absolute_path(self.path))
        if (type(self.bytes) is not int or self.bytes <= 0
                or type(self.sha256) is not str
                or re.fullmatch("[0-9a-f]{64}", self.sha256) is None):
            refused("s11_pin_refused")

    def record(self):
        return dict(path=self.path, bytes=self.bytes, sha256=self.sha256)

    def verify(self):
        path = safe_path(self.path, exists=True)
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != self.bytes:
            refused("s11_pin_mismatch")
        digest = sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != self.sha256:
            refused("s11_pin_mismatch")


@dataclass(frozen=True, repr=False)
class TrialPlan:
    launch: LaunchSpec
    root: str
    pins: tuple[FilePin, ...]
    gpu: dict

    def __post_init__(self):
        if type(self.launch) is not LaunchSpec:
            refused()
        root = Path(absolute_path(self.root))
        object.__setattr__(self, "root", str(root))
        if (not self._valid_layout(root)
                or self.launch.model_device != "cuda" or self.launch.codec_device != "cuda"
                or self.launch.model_precision != "bf16" or self.launch.codec_precision != "bf16"
                or self.launch.caption_tokenizer is not None
                or type(self.pins) is not tuple or len(self.pins) > 256
                or any(type(pin) is not FilePin for pin in self.pins)
                or len({pin.path for pin in self.pins}) != len(self.pins)
                or type(self.gpu) is not dict
                or set(self.gpu) != {"name", "uuid", "pci_bus_id"}):
            refused()
        if any(type(v) is not str or not v or len(v) > 160 for v in self.gpu.values()):
            refused("s11_gpu_unconfirmed")
        # The canonical snapshot owns nested input; caller mutations cannot alter it.
        object.__setattr__(self, "gpu", MappingProxyType(dict(self.gpu)))
        if len(self.raw) > MAX_PLAN:
            refused("s11_record_refused")

    def _valid_layout(self, root):
        return (Path(self.launch.output_root) == root / "chat" / "audio"
                and Path(self.launch.work_root) == root / "runtime")

    @property
    def gpu_record(self):
        return dict(self.gpu)

    @property
    def environment(self):
        return self.launch.environment

    @property
    def character_id(self):
        return CHARACTER

    @property
    def user(self):
        return USER

    @property
    def assistant(self):
        return ASSISTANT

    @property
    def speech(self):
        return SPEECH

    @property
    def settings(self):
        return dict(SETTINGS)

    def record(self):
        return dict(schema="puella-s11-trial-v1", root=self.root,
            launch=self.launch.record(), pins=[pin.record() for pin in self.pins],
            gpu=self.gpu_record, character=self.character_id, user=self.user, assistant=self.assistant,
            speech=self.speech, settings=self.settings,
            limits=dict(worker=1, preload=1, claim_character=1, generate=1,
                shutdown=1, overall_seconds=600, real_playback=0,
                retries=0, model_fallback=0, reference=None, lora=None))

    @property
    def raw(self):
        return canonical(self.record())

    @property
    def fingerprint(self):
        return sha256(self.raw).hexdigest()

    @classmethod
    def from_record(cls, value):
        try:
            spec = LaunchSpec.from_bootstrap_frame(canonical(value["launch"]) + b"\n")
            plan = cls(spec, value["root"],
                tuple(FilePin(**row) for row in value["pins"]), value["gpu"])
            if canonical(plan.record()) != canonical(value):
                refused()
            return plan
        except (KeyError, TypeError, ValueError):
            refused("s11_record_refused")

    def verify_pins(self):
        # Exact local assets, runtime executable and trial/normal entry sources
        # must be in the reviewed inventory. No discovery, copying or repair.
        required = {self.launch.checkpoint, self.launch.codec, self.launch.interpreter,
            *(str(Path(self.launch.tokenizer) / n) for n in
                ("config.json", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json")),
            *(str(Path(self.launch.silentcipher_root) / n) for n in
                ("hparams.yaml", "enc_c.ckpt", "dec_c.ckpt", "dec_m_0.ckpt")),
            *(str(Path(__file__).with_name(name).absolute()) for name in
                ("gate.py", "entry.py", "transport.py", "operator.py", "finalization.py", "evidence.py")),
            *(str(Path(__file__).parents[1] / "normal" / name) for name in
                ("irodori_entry.py", "irodori_launch.py", "native_peer.py", "tts_worker.py"))}
        if not required.issubset({pin.path for pin in self.pins}):
            refused("s11_inventory_incomplete")
        for pin in self.pins:
            pin.verify()


@dataclass(frozen=True)
class ApprovedTrial:
    execution_sha: str
    plan_sha256: str
    approved_on: date
    sony_personal_risk_accepted: bool
    gpu_metadata_confirmed: bool
    runtime_inventory_reviewed: bool
    local_runtime_network_trust_accepted: bool
    independent_review_passed: bool

    def record(self):
        return {**self.__dict__, "approved_on": self.approved_on.isoformat()}


@dataclass(frozen=True, repr=False)
class TailDiagnosticPlan(TrialPlan):
    """Fixed S27 numeric-only, no-playback diagnostic, separate from S11 and GUI."""
    proof_schema = "puella-s27-audio-tail-proof-v1"
    disable_debug_heap = True

    @property
    def environment(self):
        return {**super().environment, "_NO_DEBUG_HEAP": "1"}

    def record(self):
        return dict(super().record(), schema="puella-s27-audio-tail-diagnostic-v1",
            audio_tail=dict(windows_ms=[50, 100, 200], quiet_threshold_dbfs=-60,
                stages=["decoded", "trimmed", "watermarked", "wav"],
                retain_unwatermarked_audio=False, child_debug_heap="disabled"))

    def verify_pins(self):
        upstream = Path(self.launch.source_root) / "irodori_tts"
        required = {str(Path(__file__).with_name(name).absolute()) for name in (
            "audio_tail.py", "audio_tail_metrics.py")}
        required.update(str(upstream / name) for name in (
            "inference_runtime.py", "voice_engine.py", "watermark.py", "local_worker.py", "codec.py"))
        if not required.issubset({pin.path for pin in self.pins}):
            refused("s11_inventory_incomplete")
        super().verify_pins()


@dataclass(frozen=True)
class ApprovedTailDiagnostic(ApprovedTrial):
    numeric_audio_tail_approved: bool
    debug_heap_diagnostics_risk_accepted: bool


def is_tail_plan(plan):
    if type(plan) is TailDiagnosticPlan:
        return True
    from .quality_gate import QualityTailPlan

    return type(plan) is QualityTailPlan


def repository_state():
    root = Path(__file__).absolute().parents[2]
    executable = shutil.which("git")
    if executable is None:
        refused()
    environment = dict(SystemRoot="C:/Windows", PATH="C:/Windows/System32",
                       GIT_OPTIONAL_LOCKS="0")
    def read(*args):
        result = subprocess.run([executable, "-C", str(root), *args],
            env=environment, capture_output=True, text=True, timeout=10)
        if result.returncode:
            refused()
        return result.stdout.strip()
    return read("rev-parse", "HEAD"), not bool(read("status", "--porcelain=v1", "--untracked-files=all"))


def validate_approval(plan, approval, *, state_reader=repository_state, today=None):
    current = date.today() if today is None else today
    if is_tail_plan(plan):
        if type(plan) is TailDiagnosticPlan:
            if type(approval) is not ApprovedTailDiagnostic:
                refused()
        else:
            from .quality_gate import check_generation_scope, check_host
            check_generation_scope(plan, approval)
            check_host(plan)
        if (approval.numeric_audio_tail_approved is not True
                or approval.debug_heap_diagnostics_risk_accepted is not True):
            refused()
    elif type(plan) is not TrialPlan or type(approval) is not ApprovedTrial:
        refused()
    if (type(current) is not date or type(approval.approved_on) is not date
            or approval.approved_on != current
            or type(approval.execution_sha) is not str
            or re.fullmatch("[0-9a-f]{40}", approval.execution_sha) is None
            or approval.plan_sha256 != plan.fingerprint
            or any(value is not True for value in (
                approval.sony_personal_risk_accepted, approval.gpu_metadata_confirmed,
                approval.runtime_inventory_reviewed, approval.local_runtime_network_trust_accepted,
                approval.independent_review_passed))):
        refused()
    if state_reader() != (approval.execution_sha, True):
        refused()
    root = safe_path(plan.root)
    if root.exists() or not root.parent.is_dir():
        refused("s11_trial_consumed")
    return approval


class TrialSession:
    _worker_phases = ("preload", "claim_character", "generate", "shutdown")

    def __init__(self, plan, *, live=False, clock=monotonic):
        self.plan, self.live, self.clock = plan, live, clock
        self.deadline = clock() + 600
        self.closed = False
        self.failure = None
        self.counts = dict(start=0, preload=0, claim_character=0, generate=0, shutdown=0)
        self._runtime = None
        self._lock = Lock()
        self.proof = None

    @property
    def expired(self):
        return self.clock() >= self.deadline

    @property
    def cancelled(self):
        return self.expired or self.failure is not None or self.closed

    def fail(self, code):
        with self._lock:
            self.failure = self.failure or code

    def check(self, *, cleanup=False):
        if self.closed or (not cleanup and (self.failure is not None or self.expired)):
            refused("s11_deadline" if self.expired else "s11_stopped")

    def check_admission(self, *, cleanup=False):
        """Additional admission bounds for a specialized trial."""

    def initialize(self, approval=None):
        root = safe_path(self.plan.root)
        with self._create_root(root):
            (root / "evidence").mkdir()
            # Durable nonrefundable start consumption precedes layout, DB, primitives.
            write_once(root / "evidence" / "start.json",
                dict(plan=self.plan.fingerprint, live=self.live, deadline=self.deadline))
            self.counts["start"] = 1
            if self.live:
                from uuid import uuid4
                self.proof = dict(schema=getattr(self.plan, "proof_schema", "puella-s11-proof-v1"), plan=self.plan.record(),
                    approval=approval.record(), deadline=self.deadline, nonce=uuid4().hex)
                write_once(root / "evidence" / "authority.json", self.proof)

    @contextmanager
    def _create_root(self, root):
        root.mkdir(exist_ok=False)
        yield

    def create_layout(self):
        self.check()
        for value in self.plan.launch.required_directories:
            path = safe_path(value)
            if not path.is_relative_to(Path(self.plan.root)):
                refused("s11_path_refused")
            path.mkdir(parents=True, exist_ok=True)

    def phase(self, frame, *, side="parent"):
        kind = frame.get("type") if type(frame) is dict else None
        with self._lock:
            try:
                self.check(cleanup=kind == "shutdown")
                if kind not in self._worker_phases or side not in ("parent", "child"):
                    refused("s11_request_refused")
                self.check_admission(cleanup=kind == "shutdown")
                if self.counts[kind] >= self._phase_limit(kind):
                    refused("s11_trial_consumed")
                if not self._phase_ready(kind):
                    refused("s11_sequence_refused")
                self._validate_frame(frame, side=side)
                index = self.counts[kind] + 1
                receipt, record = self._phase_receipt(frame, index, side)
                # Spend before I/O. Failures never restore this count or marker.
                self.counts[kind] = index
                write_once(Path(self.plan.root) / "evidence" / (side + "-" + receipt + ".json"), record)
                self.check(cleanup=kind == "shutdown")
                if kind == "claim_character":
                    self._runtime = frame["runtime_generation"]
                self.check_admission(cleanup=kind == "shutdown")
            except BaseException:
                # An unexpected request is terminal, even if rejected before
                # generation starts. It cannot be corrected and resubmitted.
                self.failure = self.failure or "s11_request_refused"
                raise

    def _phase_limit(self, kind):
        return 1

    def _phase_receipt(self, frame, index, side):
        kind = frame["type"]
        return kind, dict(plan=self.plan.fingerprint, kind=kind)

    def _phase_ready(self, kind):
        return not (kind == "claim_character" and not self.counts["preload"]
                    or kind == "generate" and not self.counts["claim_character"])

    def _generation_speech(self):
        return self.plan.speech

    def _matches_generation_speech(self, text):
        return text == self._generation_speech()

    def _validate_frame(self, f, *, side="parent"):
        kind = f["type"]
        if type(f.get("id")) is not str or not f["id"]:
            refused("s11_request_refused")
        common = {"id", "type"}
        if kind == "preload":
            if (set(f) != common | {"output_dir", "character_session_mode"}
                    or Path(f["output_dir"]) != Path(self.plan.launch.output_root)
                    or f["character_session_mode"] != "explicit"):
                refused("s11_request_refused")
        elif kind == "claim_character":
            if (set(f) != common | {"runtime_generation", "character_session_id", "character_voice"}
                    or type(f["runtime_generation"]) is not str or not f["runtime_generation"]
                    or f["character_session_id"] != self.plan.character_id or f["character_voice"] != {"kind": "base"}):
                refused("s11_request_refused")
        elif kind == "generate":
            if (set(f) != common | {"runtime_generation", "character_session_id", "text",
                    "output_path", "settings", "no_ref"}
                    or f["runtime_generation"] != self._runtime
                    or f["character_session_id"] != self.plan.character_id or not self._matches_generation_speech(f["text"])
                    or canonical(f["settings"]) != canonical(self.plan.settings)
                    or f["no_ref"] is not True):
                refused("s11_request_refused")
            path = safe_path(f["output_path"])
            if not path.is_relative_to(Path(self.plan.launch.output_root)) or path.suffix != ".wav":
                refused("s11_request_refused")
        elif set(f) != common:
            refused("s11_request_refused")

    def write_result(self, result):
        write_once(Path(self.plan.root) / "evidence" / "result.json", result)


@contextmanager
def approved_run(plan, approval):
    """Call only after explicit user authorization of this exact final plan.

    This preparation never invokes this live context. Normal GUI/default entry
    remain CLOSED; knowing this function/constructing JSON is not consent.
    """
    global _active, _spent
    validate_approval(plan, approval)
    if type(plan) is not TrialPlan and type(plan) is not TailDiagnosticPlan:
        from .session_gate import _verify_inventory
        _verify_inventory(plan, approval.execution_sha)
        validate_approval(plan, approval)
    with _lock:
        if _spent or _active is not None:
            refused("s11_trial_consumed")
        _spent = True
        session = TrialSession(plan, live=True)
        _active = session
    try:
        session.initialize(approval)
        plan.verify_pins()
        yield session
    finally:
        session.closed = True
        with _lock:
            _active = None


def require_live(session):
    with _lock:
        active = _active
    if session is not active:
        if active is None:
            refused()
        from .daily_voice_gate import DailyVoiceNativeAuthority, DailyVoiceSession
        from .output_recovery_gate import OutputRecoveryNativeAuthority, OutputRecoverySession
        from .s50_daily_voice_gate import S50DailyVoiceNativeAuthority, S50DailyVoiceSession
        from .s51_daily_launch_gate import S51DailyLaunchNativeAuthority, S51DailyLaunchSession
        if ((type(active), type(session)) not in ((DailyVoiceNativeAuthority, DailyVoiceSession),
                                                 (OutputRecoveryNativeAuthority, OutputRecoverySession),
                                                 (S50DailyVoiceNativeAuthority, S50DailyVoiceSession),
                                                 (S51DailyLaunchNativeAuthority, S51DailyLaunchSession))
                or not active.authorizes(session)):
            refused()
        session.check()
        return
    if type(session) is not TrialSession:
        from .session_gate import AudioSession

        if type(session) is not AudioSession:
            from .reference_gate import ReferenceSession

            if type(session) is not ReferenceSession:
                from .managed_reference_gate import ManagedReferenceSession
                if type(session) is not ManagedReferenceSession:
                    from .managed_sequence_gate import ManagedSequenceSession
                    if type(session) is not ManagedSequenceSession:
                        from .paid_voice_gate import PaidVoiceSession
                        if type(session) is not PaidVoiceSession:
                            from .free_input_voice_gate import FreeInputVoiceSession
                            if type(session) is not FreeInputVoiceSession:
                                refused()
    with _lock:
        if session is not _active or not session.live:
            refused()
    session.check()
