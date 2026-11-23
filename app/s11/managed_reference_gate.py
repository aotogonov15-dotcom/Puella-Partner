"""Single-use approval for the normal GUI with a registered reference."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
import os
from pathlib import Path

from app.normal.reference_audio import DIRECTORY, MAX_BYTES
from . import gate
from .reference_gate import (ReferenceGuiPlan, ReferenceSession, _approved_reference_run,
                             _check_reference_approval, reference_format)


SCHEMA = "puella-s44-managed-reference-gui-v1"
RESULT_PREFIX = "puella-s44-managed-reference-gui"
INVOCATION = "s44-managed-reference-once"
REQUIRED_PINS = ("s11/managed_reference_gate.py", "s11/managed_reference_operator.py", "normal/managed_voice.py",
                 "normal/reference_audio.py", "services/windows_read_lease.py")


def invocation_root():
    return Path(__file__).absolute().parents[2] / "outputs" / INVOCATION


@dataclass(frozen=True, repr=False)
class ManagedReferenceGuiPlan(ReferenceGuiPlan):
    proof_schema = gate.MANAGED_REFERENCE_GUI_PROOF_SCHEMA

    def __post_init__(self):
        super().__post_init__()
        if self.reference_file.bytes > MAX_BYTES:
            gate.refused("s44_reference_size_refused")

    @property
    def registered_pin(self):
        path = Path(self.root) / "chat" / DIRECTORY / (self.character_id + ".wav")
        return replace(self.reference_file, path=str(path))

    @property
    def reference(self):
        value = super().reference
        value["files"] = [self.registered_pin.path]
        return value

    def record(self):
        value = super().record()
        value.update(schema=SCHEMA, registered_reference=self.registered_pin.record())
        return value

    def verify_pins(self):
        super().verify_pins()
        app = Path(__file__).absolute().parents[1]
        if not {str(app / name) for name in REQUIRED_PINS} <= {pin.path for pin in self.pins}:
            gate.refused("s11_inventory_incomplete")

    def verify_registered(self):
        # The isolated child runs with -I -S -B before the Qt/runtime paths are available.
        pin = self.registered_pin
        path = gate.safe_path(pin.path)
        pending = path.with_name("." + path.stem + ".pending")
        if (not path.is_file() or os.path.lexists(pending)
                or path.resolve(strict=True).name != path.name
                or path.parent.resolve(strict=True).name != DIRECTORY):
            gate.refused("s44_registered_reference_mismatch")
        reference_format(path)
        pin.verify()

    def registered_evidence(self):
        return dict(plan=self.fingerprint, character_id=self.character_id,
                    reference_sha256=self.reference_file.sha256, reference_bytes=self.reference_file.bytes)


def check_managed_reference_fields(plan, approval):
    if type(plan) is not ManagedReferenceGuiPlan:
        gate.refused("s44_reference_not_authorized")
    _check_reference_approval(plan, approval, invocation_root())


@contextmanager
def approved_managed_reference_run(plan, approval):
    with _approved_reference_run(plan, approval, ManagedReferenceSession) as session:
        yield session


class ManagedReferenceSession(ReferenceSession):
    plan_type = ManagedReferenceGuiPlan

    def _validate_frame(self, frame, *, side="parent"):
        if frame["type"] in ("preload", "prepare_voice", "generate"):
            self.plan.verify_registered()
        if frame["type"] == "generate" and side == "parent":
            # S43 already sends handle-only. Use the admitted plan and prior
            # prepare receipt to validate the rest through S38's boundary.
            if "reference" in frame or "reference_revision" in frame or self._prepared is None:
                gate.refused("s11_request_refused")
            frame = dict(frame, reference=self.plan.reference, reference_revision=self._prepared[1])
        return super()._validate_frame(frame, side=side)
