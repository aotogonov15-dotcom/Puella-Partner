"""Isolated, single-reference GUI trial. Ordinary admission stays unchanged."""
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import sys

from app.normal.irodori_launch import canonical
from app.services.trial_wav import inspect_wave
from . import gate
from .gui_gate import ApprovedGuiPlayback, GuiPlaybackPlan, _gui_session, _validate_gui_fields


SCHEMA = "puella-s38-reference-gui-v1"
INVOCATION = "s38-reference-demo-once"
MAX_SECONDS = 30


def invocation_root():
    return Path(__file__).absolute().parents[2] / "outputs" / INVOCATION


def reference_format(path):
    path = gate.safe_path(path, exists=True)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or path.suffix.lower() != ".wav":
        gate.refused("s38_reference_refused")
    with path.open("rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            gate.refused("s38_reference_refused")

        def read_at(offset, count):
            stream.seek(offset)
            data = stream.read(count)
            if len(data) != count:
                gate.refused("s38_reference_refused")
            return data

        try:
            fmt = inspect_wave(read_at, before.st_size)
        except ValueError:
            gate.refused("s38_reference_refused")
        if (fmt["encoding"] != "PCM" or fmt["bits"] != 16 or fmt["frames"] > fmt["sample_rate"] * MAX_SECONDS
                or os.fstat(stream.fileno()).st_mtime_ns != before.st_mtime_ns):
            gate.refused("s38_reference_refused")
    current = path.lstat()
    if (not os.path.samestat(before, current) or before.st_size != current.st_size
            or before.st_mtime_ns != current.st_mtime_ns or current.st_nlink != 1):
        gate.refused("s38_reference_refused")
    return fmt


@dataclass(frozen=True, repr=False)
class ReferenceGuiPlan(GuiPlaybackPlan):
    reference_file: gate.FilePin = field(kw_only=True)
    rights_record: gate.FilePin = field(kw_only=True)
    inventory: gate.FilePin = field(kw_only=True)
    parent_python: str = field(kw_only=True)

    proof_schema = gate.REFERENCE_GUI_PROOF_SCHEMA
    reference_scope = "local_one_line_generate_and_play_once"

    def __post_init__(self):
        reference, rights = self._reference_input_paths()
        if (any(type(pin) is not gate.FilePin for pin in (self.reference_file, self.rights_record, self.inventory))
                or Path(self.reference_file.path) != reference
                or Path(self.rights_record.path) != rights
                or self.launch.timeouts.shutdown != 10):
            gate.refused("s38_reference_plan_refused")
        object.__setattr__(self, "parent_python", gate.absolute_path(self.parent_python))
        super().__post_init__()

    def _reference_input_paths(self):
        private = Path(self.root).with_name(Path(self.root).name + "-inputs")
        return private / "reference.wav", private / "rights.json"

    @property
    def reference(self):
        return dict(files=[self.reference_file.path], preprocessing={key: self.settings[key] for key in
                    ("ref_normalize_db", "ref_ensure_max", "max_ref_seconds")})

    def record(self):
        value = super().record()
        value.update(schema=SCHEMA, reference=self.reference_file.record(), rights=self.rights_record.record(),
                     inventory=self.inventory.record(), parent_python=self.parent_python)
        value["limits"].update(prepare_voice=1, external_api=0, training=0)
        return value

    @classmethod
    def from_record(cls, value):
        try:
            plan = cls(gate.TrialPlan.from_record(value["tts_only_descriptor"]),
                       value["output"]["device_id_hex"], value["output"]["gain"],
                       disable_debug_heap="child_debug_heap" in value,
                       reference_file=gate.FilePin(**value["reference"]), rights_record=gate.FilePin(**value["rights"]),
                       inventory=gate.FilePin(**value["inventory"]), parent_python=value["parent_python"])
            if canonical(plan.record()) != canonical(value):
                gate.refused("s38_reference_plan_refused")
            return plan
        except (KeyError, TypeError, ValueError):
            gate.refused("s38_reference_plan_refused")

    def verify_pins(self):
        super().verify_pins()
        if str(Path(__file__).absolute()) not in {pin.path for pin in self.pins}:
            gate.refused("s11_inventory_incomplete")
        self.verify_reference()
        self.verify_rights()
        self.inventory.verify()

    def verify_rights(self):
        raw = gate.read_bounded(self.rights_record.path)
        if len(raw) != self.rights_record.bytes or sha256(raw).hexdigest() != self.rights_record.sha256:
            gate.refused("s38_reference_rights_unconfirmed")
        data = gate.decode(raw)
        if (type(data) is not dict or set(data) != {"reference_sha256", "permission_confirmed", "scope", "keep_until"}
                or data["reference_sha256"] != self.reference_file.sha256 or data["permission_confirmed"] is not True
                or data["scope"] != self.reference_scope or type(data["keep_until"]) is not str):
            gate.refused("s38_reference_rights_unconfirmed")
        check_retention(data["keep_until"])

    def verify_reference(self):
        reference_format(self.reference_file.path)
        self.reference_file.verify()


@dataclass(frozen=True)
class ApprovedReferenceGui(ApprovedGuiPlayback):
    reference_permission_reviewed: bool = field(kw_only=True)
    retention_confirmed: bool = field(kw_only=True)
    windows_volume_confirmed: bool = field(kw_only=True)


def check_reference_fields(plan, approval):
    if type(plan) is not ReferenceGuiPlan:
        gate.refused("s38_reference_not_authorized")
    _check_reference_approval(plan, approval, invocation_root())


def _check_reference_approval(plan, approval, root, *, approval_type=ApprovedReferenceGui,
                              require_windows_volume=True):
    if (type(approval) is not approval_type
            or not plan.disable_debug_heap or os.name != "nt"
            or Path(plan.root) != root
            or not _hex(approval.execution_sha, 40)
            or approval.reference_permission_reviewed is not True
            or approval.retention_confirmed is not True
            or (require_windows_volume and approval.windows_volume_confirmed is not True)):
        gate.refused("s38_reference_not_authorized")


@contextmanager
def approved_reference_run(plan, approval):
    with _approved_reference_run(plan, approval, ReferenceSession) as session:
        yield session


@contextmanager
def _approved_reference_run(plan, approval, session_type):
    approval_day = None
    if session_type is ReferenceSession:
        check_reference_fields(plan, approval)
    else:
        from .managed_reference_gate import ManagedReferenceSession, check_managed_reference_fields
        if session_type is ManagedReferenceSession:
            check_managed_reference_fields(plan, approval)
        else:
            from .managed_sequence_gate import ManagedSequenceSession, check_managed_sequence_fields
            if session_type is ManagedSequenceSession:
                check_managed_sequence_fields(plan, approval)
            else:
                from .paid_voice_gate import PaidVoiceSession, check_paid_voice_fields, jst_day
                if session_type is PaidVoiceSession:
                    check_paid_voice_fields(plan, approval)
                else:
                    from .free_input_voice_gate import FreeInputVoiceSession, check_free_input_voice_fields
                    if session_type is not FreeInputVoiceSession:
                        gate.refused("s38_reference_not_authorized")
                    check_free_input_voice_fields(plan, approval)
                approval_day = jst_day
    from app.services.emergency_files import WindowsPrivacy
    from .quality_players import _WindowsWavLease
    from .session_gate import HOST, _verify_inventory
    if (os.environ.get("COMPUTERNAME") != HOST or Path(sys.executable) != Path(plan.parent_python)
            or not sys.flags.isolated or not sys.dont_write_bytecode or sys.flags.optimize):
        gate.refused("s38_reference_not_authorized")
    _validate_gui_fields(plan, approval, today=None if approval_day is None else approval_day())
    _verify_inventory(plan, approval.execution_sha)
    with ExitStack() as inputs:
        for pin in (plan.reference_file, plan.rights_record):
            path = gate.safe_path(pin.path, exists=True)
            inputs.enter_context(closing(_WindowsWavLease(path)))
        privacy = WindowsPrivacy(strict_release=True)
        privacy.check(Path(plan.reference_file.path).parent, directory=True)
        for pin in (plan.reference_file, plan.rights_record):
            privacy.check(pin.path, directory=False)
        _validate_gui_fields(plan, approval, today=None if approval_day is None else approval_day())
        with _gui_session(plan, approval, session_type) as session:
            session.release_inputs = inputs.close
            yield session


class ReferenceSession(gate.TrialSession):
    _worker_phases = (*gate.TrialSession._worker_phases, "prepare_voice")
    plan_type = ReferenceGuiPlan

    def __init__(self, plan, *, live=False, clock=gate.monotonic):
        if type(plan) is not self.plan_type:
            gate.refused("s38_reference_plan_refused")
        super().__init__(plan, live=live, clock=clock)
        self.counts["prepare_voice"] = 0
        self._prepared = None
        self.release_inputs = None

    def _create_root(self, root):
        if self.live:
            from app.services.emergency_files import WindowsPrivacy
            return WindowsPrivacy(strict_release=True).fresh_directory(root)
        return super()._create_root(root)

    def _phase_ready(self, kind):
        if self.counts["shutdown"]:
            return False
        if kind == "prepare_voice":
            return bool(self.counts["claim_character"])
        if kind == "generate":
            return bool(self.counts["prepare_voice"])
        return super()._phase_ready(kind)

    def _validate_frame(self, frame, *, side="parent"):
        kind = frame["type"]
        if kind not in ("prepare_voice", "generate"):
            return super()._validate_frame(frame, side=side)
        if kind == "prepare_voice":
            if (set(frame) != {"id", "type", "runtime_generation", "character_session_id", "reference"}
                    or type(frame["id"]) is not str or not frame["id"] or frame["runtime_generation"] != self._runtime
                    or frame["character_session_id"] != self.plan.character_id
                    or canonical(frame["reference"]) != canonical(self.plan.reference)):
                gate.refused("s11_request_refused")
            self.plan.verify_reference()
            self.plan.verify_rights()
            self.check()
            return
        base = {key: value for key, value in frame.items()
                if key not in ("prepared_voice_id", "reference", "reference_revision")}
        if ("no_ref" in base or not _hex(frame.get("prepared_voice_id"), 32)
                or (side == "parent" and (self._prepared != (frame["prepared_voice_id"], frame.get("reference_revision"))
                    or canonical(frame.get("reference")) != canonical(self.plan.reference)))
                or (side == "child" and ("reference" in frame or "reference_revision" in frame))):
            gate.refused("s11_request_refused")
        super()._validate_frame(dict(base, no_ref=True), side=side)
        if gate.safe_path(frame["output_path"]).exists():
            gate.refused("s11_request_refused")

    def wire_frame(self, frame):
        if frame["type"] != "generate":
            return frame
        # A stale handle must fail. Upstream can otherwise re-prepare the
        # reference in generate, bypassing the one-prepare limit.
        return {key: value for key, value in frame.items() if key not in ("reference", "reference_revision")}

    def observe_reply(self, frame, reply):
        if frame["type"] not in ("prepare_voice", "generate"):
            return
        handle, revision = reply.get("prepared_voice_id"), reply.get("reference_revision")
        if reply.get("runtime_generation") != self._runtime or not _hex(handle, 32) or not _hex(revision, 64):
            gate.refused("s38_reference_unconfirmed")
        if frame["type"] == "prepare_voice":
            if reply.get("cache_hit") is not False:
                gate.refused("s38_reference_unconfirmed")
            if self.live:
                if self.release_inputs is None:
                    gate.refused("s38_reference_unconfirmed")
                self.release_inputs()
            self._prepared = handle, revision
        elif (self._prepared != (handle, revision) or reply.get("cache_hit") is not True
                or reply.get("cached") is not True):
            gate.refused("s38_reference_unconfirmed")
        name, record = self._reference_reply_receipt(frame, reply)
        gate.write_once(Path(self.plan.root) / "evidence" / (name + ".json"), record)

    def _reference_reply_receipt(self, frame, reply):
        return "reference-" + frame["type"], dict(plan=self.plan.fingerprint,
            reference_sha256=self.plan.reference_file.sha256, reference_revision=reply["reference_revision"])


def _hex(value, size):
    return type(value) is str and re.fullmatch(rf"[0-9a-f]{{{size}}}", value) is not None


def check_retention(value):
    if value == "after_review":
        return
    try:
        keep_until = date.fromisoformat(value)
    except (TypeError, ValueError):
        gate.refused("s38_reference_rights_unconfirmed")
    if keep_until < date.today() or keep_until.isoformat() != value:
        gate.refused("s38_reference_rights_unconfirmed")
