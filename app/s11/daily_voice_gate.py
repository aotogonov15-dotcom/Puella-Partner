"""S47 の承認済み通常 GUI 専用 Native 起動枠。"""
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from math import isfinite
from pathlib import Path
from threading import Lock, RLock
from types import MappingProxyType
from uuid import uuid4
import os
import sys

from app.normal.irodori_launch import LaunchSpec, canonical, opaque_id
from app.normal.reference_audio import DIRECTORY
from . import gate
from .daily_voice_ledger import DailyVoiceLedger
from .gui_gate import ApprovedGuiPlayback, _gui_trial_latch, _validate_gui_fields
from .managed_reference_gate import ManagedReferenceGuiPlan, ManagedReferenceSession
from .paid_voice_gate import jst_day
from .reference_gate import _hex


SCHEMA = "puella-s47-daily-voice-lane-v1"
DESCRIPTOR_SCHEMA = "puella-s47-daily-voice-descriptor-v1"
SCOPE_SHA256 = "717734d81eea90efe223cb6337b2d8a64ae04cd8cd401bf06615a95eda1dbbb7"
INVOCATION = "s47-daily-voice-pilot-20261124-once"
SCOPE_PATH = "outputs/s47-daily-voice-pilot-preparation/s47-fixed-plan-20261124-user-volume.json"
CLOSE_RESERVE_SECONDS = 120
LANES = MappingProxyType({"1-A": (1, "A", (1, 2)), "1-B": (1, "B", (3,)), "2-A": (2, "A", (4,))})
REQUIRED_PINS = ("s11/daily_voice_gate.py", "s11/daily_voice_ledger.py", "s11/daily_voice_operator.py",
                 "s11/session_verify.py", "s11/managed_sequence_verify.py", "normal/__main__.py")


def _repository():
    return Path(__file__).absolute().parents[2]


def _digest(value):
    return sha256(canonical(value)).hexdigest()


@dataclass(frozen=True, repr=False)
class DailyVoiceDescriptor(gate.TrialPlan):
    _lanes = LANES
    _descriptor_schema = DESCRIPTOR_SCHEMA

    def _valid_layout(self, root):
        return (root.name in self._lanes and root.parent.name == "workers"
                and Path(self.launch.output_root) == root.parent.parent / "chat" / "audio"
                and Path(self.launch.work_root) == root / "runtime")

    def record(self):
        return dict(super().record(), schema=self._descriptor_schema)


@dataclass(frozen=True, repr=False)
class DailyVoiceLanePlan(ManagedReferenceGuiPlan):
    scope_file: gate.FilePin = field(kw_only=True)
    scope_sha256: str = field(kw_only=True)
    lane: str = field(kw_only=True)
    character: str = field(kw_only=True)
    clip_hashes: tuple[str, ...] = field(kw_only=True)

    _tts_type = DailyVoiceDescriptor
    _lanes = LANES
    _schema = SCHEMA
    proof_schema = gate.DAILY_VOICE_PROOF_SCHEMA
    reference_scope = "pilot_private_copy_and_registered_WAVs"

    def __post_init__(self):
        if (type(self.tts) is not self._tts_type
                or type(self.lane) is not str or self.lane not in self._lanes
                or Path(self.root).name != self.lane
                or type(self.scope_file) is not gate.FilePin
                or self.scope_file.sha256 != self.scope_sha256 or self.scope_sha256 != self._scope_digest()
                or type(self.clip_hashes) is not tuple or len(self.clip_hashes) != len(self.clips)
                or any(not _hex(digest, 64) for digest in self.clip_hashes)
                or self.disable_debug_heap is not True):
            gate.refused("s47_lane_plan_refused")
        opaque_id(self.character)
        super().__post_init__()

    @staticmethod
    def _scope_digest():
        return SCOPE_SHA256

    @property
    def group_root(self):
        return Path(self.root).parent.parent

    @property
    def launch_number(self):
        return self._lanes[self.lane][0]

    @property
    def clips(self):
        return self._lanes[self.lane][2]

    @property
    def character_id(self):
        return self.character

    @property
    def registered_pin(self):
        path = self.group_root / "chat" / DIRECTORY / (self.character_id + ".wav")
        return replace(self.reference_file, path=str(path))

    def _reference_input_paths(self):
        private = self.group_root.with_name(self.group_root.name + "-inputs")
        return private / (self.character_id + ".wav"), private / (self.character_id + ".rights.json")

    def record(self):
        value = super().record()
        value.update(schema=self._schema, lane=self.lane, character_id=self.character_id,
                     scope=self.scope_file.record(), scope_sha256=self.scope_sha256,
                     launch_number=self.launch_number, clips=list(self.clips),
                     clip_sha256=list(self.clip_hashes), reference_scope=self.reference_scope)
        value["limits"].update(generate=len(self.clips), playback=len(self.clips),
                               real_playback=len(self.clips), external_api=0)
        return value

    @classmethod
    def from_record(cls, value):
        try:
            plan = cls(cls._tts_type.from_record(value["tts_only_descriptor"]),
                       value["output"]["device_id_hex"], value["output"]["gain"],
                       disable_debug_heap="child_debug_heap" in value,
                       reference_file=gate.FilePin(**value["reference"]), rights_record=gate.FilePin(**value["rights"]),
                       inventory=gate.FilePin(**value["inventory"]), parent_python=value["parent_python"],
                       scope_file=gate.FilePin(**value["scope"]), scope_sha256=value["scope_sha256"],
                       lane=value["lane"], character=value["character_id"], clip_hashes=tuple(value["clip_sha256"]))
            if canonical(plan.record()) != canonical(value):
                gate.refused("s47_lane_plan_refused")
            return plan
        except (KeyError, TypeError, ValueError):
            gate.refused("s47_lane_plan_refused")

    def _read_scope(self, error):
        raw = gate.read_bounded(self.scope_file.path)
        if len(raw) != self.scope_file.bytes or sha256(raw).hexdigest() != self.scope_sha256:
            gate.refused(error)
        return gate.decode(raw)

    def verify_scope(self):
        scope = self._read_scope("s47_scope_mismatch")
        root = gate.safe_path(scope["run_root"])
        if (root != self.group_root or root.name != INVOCATION or root.parent.name != "outputs"
                or Path(self.scope_file.path) != root.parent.parent / SCOPE_PATH):
            gate.refused("s47_scope_mismatch")
        _, alias, clips = LANES[self.lane]
        reference = scope["references"][alias]
        turns = [scope["mock_turns"][clip] for clip in clips]
        speeches = [[row["text"] for row in turn["segments"] if row["kind"] == "speech"] for turn in turns]
        if (scope["schema"] != "puella-s47-pilot-fixed-scope-v1"
                or Path(scope["chat_path"]) != self.group_root / "chat"
                or Path(scope["evidence_path"]) != self.group_root / "evidence"
                or scope["output"]["device_id_hex"] != self.device_id_hex
                or scope["output"]["gain"] != self.gain
                or scope["copies"]["scope"] != self.reference_scope
                or reference["character_id"] != self.character_id
                or reference["sha256"] != self.reference_file.sha256
                or reference["bytes"] != self.reference_file.bytes
                or any(turn["session"] != self.launch_number or turn["character"] != alias for turn in turns)
                or any(len(speech) != 1 for speech in speeches)
                or tuple(_digest(speech[0]) for speech in speeches) != self.clip_hashes):
            gate.refused("s47_scope_mismatch")
        return scope

    def _required_pins(self):
        root = _repository()
        return {str(root / "app" / name) for name in REQUIRED_PINS} | {str(root / "scripts/s47_daily_voice_trial.py")}

    def verify_pins(self):
        if not self._required_pins() <= {pin.path for pin in self.pins}:
            gate.refused("s11_inventory_incomplete")
        self.verify_scope()
        super().verify_pins()


@dataclass(frozen=True)
class ApprovedDailyVoiceLane(ApprovedGuiPlayback):
    scope_sha256: str = field(kw_only=True)
    daily_voice_approved: bool = field(kw_only=True)
    reference_permission_reviewed: bool = field(kw_only=True)
    retention_confirmed: bool = field(kw_only=True)


def check_daily_voice_fields(plan, approval):
    if (type(plan) is not DailyVoiceLanePlan or type(approval) is not ApprovedDailyVoiceLane
            or os.name != "nt" or not _hex(approval.execution_sha, 40)
            or approval.scope_sha256 != plan.scope_sha256
            or any(value is not True for value in (
                approval.daily_voice_approved, approval.reference_permission_reviewed, approval.retention_confirmed))):
        gate.refused("s47_lane_not_authorized")
    plan.verify_scope()


_SESSION_SCHEMA = "puella-s47-native-lane-binding-v1"
_RETURN_SCHEMA = "puella-s47-native-lane-return-v1"
_GUI_SCHEMA = "puella-s47-execution-v1"
_GUI_CONDITIONS = ("reference_approved", "retention_confirmed", "local_runtime_accepted",
                   "mocked_restart_passed", "independent_review_passed")


def _canonical_receipt(path):
    raw = gate.read_bounded(path)
    receipt = gate.decode(raw)
    if type(receipt) is not dict or raw != canonical(receipt) + b"\n":
        gate.refused("s47_native_evidence_mismatch")
    return receipt, raw


def _read_gui_handoff(plan, approval, deadline, *, schema, conditions, pid=None):
    launch = plan.launch_number
    evidence = plan.group_root / "evidence"
    proof, _ = _canonical_receipt(evidence / f"gui-authority-{launch}.json")
    started, _ = _canonical_receipt(evidence / f"gui-started-{launch}.json")
    lanes = tuple(lane for lane, (number, _, _) in plan._lanes.items() if number == launch)
    fingerprints = proof.get("lane_fingerprints")
    if (set(proof) != {"schema", "execution_sha", "scope_sha256", "bundle_sha256", "launch", "deadline",
                       "slot", "approved_on", "lane_fingerprints", "conditions"}
            or proof["schema"] != schema or proof["execution_sha"] != approval["execution_sha"]
            or proof["approved_on"] != approval["approved_on"] or proof["scope_sha256"] != plan.scope_sha256
            or type(proof["launch"]) is not int or proof["launch"] != launch
            or type(proof["deadline"]) not in (int, float) or proof["deadline"] != deadline
            or not _hex(proof["bundle_sha256"], 64) or not _hex(proof["slot"], 32)
            or type(fingerprints) is not list or len(fingerprints) != len(lanes)
            or any(not _hex(value, 64) for value in fingerprints) or len(set(fingerprints)) != len(fingerprints)
            or fingerprints[lanes.index(plan.lane)] != plan.fingerprint
            or canonical(proof["conditions"]) != canonical(dict.fromkeys(conditions, True))
            or set(started) != {"slot", "deadline", "pid"}
            or started["slot"] != proof["slot"] or started["deadline"] != deadline
            or type(started["pid"]) is not int or started["pid"] <= 0
            or (pid is not None and started["pid"] != pid)):
        gate.refused("s47_native_gui_authority_mismatch")
    binding = dict(gui_slot=proof["slot"], bundle_sha256=proof["bundle_sha256"],
                   gui_authority_sha256=_digest(proof), gui_started_sha256=_digest(started))
    return binding, proof


def _gui_handoff(plan, approval, deadline, *, pid=None):
    binding, proof = _read_gui_handoff(plan, approval, deadline, schema=_GUI_SCHEMA,
                                     conditions=_GUI_CONDITIONS, pid=pid)
    _require_previous_gui_return(plan, proof, _GUI_SCHEMA)
    return binding, proof["lane_fingerprints"]


def _require_previous_gui_return(plan, proof, schema):
    if plan.launch_number == 2:
        evidence = plan.group_root / "evidence"
        previous, _ = _canonical_receipt(evidence / "gui-authority-1.json")
        returned, _ = _canonical_receipt(evidence / "gui-returned-1.json")
        closure, closure_raw = _canonical_receipt(evidence / "gui-closed-1.json")
        shared = ("schema", "execution_sha", "approved_on", "scope_sha256", "bundle_sha256", "deadline", "conditions")
        if (canonical({key: previous.get(key) for key in shared}) != canonical({key: proof[key] for key in shared})
                or previous.get("launch") != 1 or not _hex(previous.get("slot"), 32)
                or previous["slot"] == proof["slot"]
                or canonical(returned) != canonical(dict(slot=previous["slot"], returncode=0,
                                                        closure_sha256=sha256(closure_raw).hexdigest()))
                or closure.get("slot") != previous["slot"]
                or closure.get("bundle_sha256") != proof["bundle_sha256"]
                or closure.get("scope_sha256") != proof["scope_sha256"]
                or closure.get("schema") != schema or closure.get("launch") != 1
                or any(closure.get(key) is not True for key in
                       ("storage_closed", "audio_closed", "player_closed", "native_closed", "generated_wavs_absent"))):
            gate.refused("s47_first_launch_not_returned")


class DailyVoiceSession(ManagedReferenceSession):
    plan_type = DailyVoiceLanePlan
    _binding_schema = _SESSION_SCHEMA
    _return_schema = _RETURN_SCHEMA
    _gui_handoff = staticmethod(_gui_handoff)

    def __init__(self, plan, *, live=False, clock=gate.monotonic, authority=None):
        super().__init__(plan, live=live, clock=clock)
        self.authority = authority
        self.group_deadline = None
        self._observer = None
        self._requests = set()
        self._paths = set()
        self._returned = set()
        self._inputs = []

    @property
    def cancelled(self):
        return super().cancelled or (self.authority is not None and self.authority.failure is not None)

    def fail(self, code):
        super().fail(code)
        if self.authority is not None:
            self.authority.fail(code)

    def _read(self, name):
        record, _ = _canonical_receipt(Path(self.plan.root) / "evidence" / (name + ".json"))
        if name == "cuda":
            if set(record) != {"cuda_ordinal", "uuid", "name", "major", "minor", "bf16"}:
                gate.refused("s47_native_evidence_mismatch")
        elif record.get("plan") != self.plan.fingerprint:
            gate.refused("s47_native_evidence_mismatch")
        return record

    def _binding(self, deadline, gui_binding):
        return dict(schema=self._binding_schema, plan=self.plan.fingerprint, nonce=self.proof["nonce"],
                    scope_sha256=self.plan.scope_sha256, lane=self.plan.lane, launch=self.plan.launch_number,
                    group_deadline=deadline, deadline=self.deadline, **gui_binding)

    def attach_parent(self, approval, deadline):
        gui_binding, _ = self._gui_handoff(self.plan, approval.record(), deadline, pid=os.getpid())
        self.group_deadline = deadline
        self.deadline = min(self.deadline, deadline)
        self.initialize(approval)
        gate.write_once(Path(self.plan.root) / "evidence" / "lane-binding.json", self._binding(deadline, gui_binding))

    def attach_child(self, proof):
        self.proof = proof
        binding = self._read("lane-binding")
        deadline = binding.get("group_deadline")
        if type(deadline) not in (int, float) or not isfinite(deadline) or self.deadline > deadline:
            gate.refused("s47_native_evidence_mismatch")
        gui_binding, _ = self._gui_handoff(self.plan, proof["approval"], deadline)
        if canonical(binding) != canonical(self._binding(deadline, gui_binding)):
            gate.refused("s47_native_evidence_mismatch")
        self.group_deadline = deadline
        self._attach_observer()
        self.check_admission()

    def _attach_observer(self):
        self._observer = DailyVoiceLedger(self.plan.group_root, self.plan.scope_sha256, clock=self.clock)
        self._observer.observe(self.plan.launch_number, deadline=self.group_deadline, next_clip=self.plan.clips[0])

    def _check_observer(self):
        self._observer.observe(self.plan.launch_number, deadline=self.group_deadline)

    def check_admission(self, *, cleanup=False):
        if cleanup:
            return
        self.check()
        if self.authority is not None:
            self.authority.check()
        elif self._observer is not None:
            self._check_observer()
        if (self.live and (self.proof is None or self.group_deadline is None
                or self.proof["approval"]["approved_on"] != jst_day().isoformat())):
            gate.refused("s47_approval_day_changed")
        if self.group_deadline is not None and self.clock() >= self.group_deadline - CLOSE_RESERVE_SECONDS:
            gate.refused("s47_close_start_deadline")

    def create_layout(self):
        self.check_admission()
        output = gate.safe_path(self.plan.launch.output_root, exists=True)
        if not output.is_dir():
            gate.refused("s11_path_refused")
        runtime = Path(self.plan.root) / "runtime"
        for value in self.plan.launch.required_directories:
            path = gate.safe_path(value)
            if path == output:
                continue
            if not path.is_relative_to(runtime):
                gate.refused("s11_path_refused")
            path.mkdir(parents=True, exist_ok=True)

    def hold_inputs(self):
        from app.services.windows_read_lease import WindowsReadLease
        for pin in (self.plan.reference_file, self.plan.rights_record):
            path = gate.safe_path(pin.path, exists=True)
            lease = WindowsReadLease()
            self._inputs.append(lease)
            lease.acquire(path)
        self.release_inputs = self._release_inputs

    def _release_inputs(self):
        while self._inputs:
            self._inputs[-1].close()
            self._inputs.pop()

    def _phase_limit(self, kind):
        return len(self.plan.clips) if kind == "generate" else super()._phase_limit(kind)

    def _validate_frame(self, frame, *, side="parent"):
        super()._validate_frame(frame, side=side)
        if frame["type"] == "preload" and side == "parent" and self.authority is not None:
            self.hold_inputs()

    def _matches_generation_speech(self, text):
        return (type(text) is str and bool(text.strip())
                and _digest(text) == self.plan.clip_hashes[self.counts["generate"]])

    def _prepared_witness(self):
        prepared = self._read("reference-prepare_voice")
        admitted = self._read("parent-prepare_voice")
        handle = prepared.get("prepared_voice_id")
        revision = prepared.get("reference_revision")
        expected = dict(plan=self.plan.fingerprint, reference_sha256=self.plan.reference_file.sha256,
                        reference_revision=revision, id=admitted["id"],
                        runtime_generation=self._runtime, prepared_voice_id=handle)
        if (not _hex(handle, 32) or not _hex(revision, 64)
                or canonical(prepared) != canonical(expected)
                or (self._prepared is not None and self._prepared != (handle, revision))):
            gate.refused("s47_prepared_mismatch")
        self._prepared = handle, revision

    def _saved_turn(self, clip, speech):
        scope = self.plan.verify_scope()
        _, alias, _ = LANES[self.plan.lane]
        turns = scope["mock_turns"]
        path = self.plan.group_root / "evidence" / f"saved-{clip}.json"
        saved, _ = _canonical_receipt(path)
        if (set(saved) != {"scope_sha256", "index", "character", "conversation_id", "turn_id",
                                  "generation", "seq", "full_sha256", "speech_sha256"}
                or saved["scope_sha256"] != self.plan.scope_sha256 or type(saved["index"]) is not int
                or saved["index"] != clip or saved["character"] != alias or type(saved["seq"]) is not int
                or saved["seq"] != sum(turn["character"] == alias for turn in turns[:clip + 1])
                or not _hex(saved["conversation_id"], 32) or not _hex(saved["turn_id"], 32)
                or not _hex(saved["generation"], 32)
                or saved["full_sha256"] != _digest(turns[clip]["full"])
                or saved["speech_sha256"] != _digest(speech)):
            gate.refused("s47_saved_turn_mismatch")
        return _digest(saved)

    def _phase_receipt(self, frame, index, side):
        name, receipt = super()._phase_receipt(frame, index, side)
        if name == "shutdown":
            return name, receipt
        if not _hex(frame["id"], 32) or frame["id"] in self._requests:
            gate.refused("s11_request_refused")
        self._requests.add(frame["id"])
        receipt.update(id=frame["id"], frame_sha256=_digest(self.wire_frame(frame)))
        if name == "generate":
            self._prepared_witness()
            clip = self.plan.clips[index - 1]
            path = gate.safe_path(frame["output_path"])
            output = Path(self.plan.launch.output_root)
            if (path.parent.parent != output or not _hex(path.parent.name, 32) or not _hex(path.stem, 32)
                    or path in self._paths or frame["prepared_voice_id"] != self._prepared[0]):
                gate.refused("s47_clip_mismatch")
            self._paths.add(path)
            name = f"generate-{clip}"
            receipt.update(clip=clip, output_path_sha256=_digest(str(path)),
                           prepared_voice_id=self._prepared[0], runtime_generation=self._runtime,
                           saved_sha256=self._saved_turn(clip, frame["text"]))
        if side == "child":
            if canonical(receipt) != canonical(self._read("parent-" + name)):
                gate.refused("s47_parent_request_mismatch")
            if frame["type"] == "generate":
                self._observer.verify_generation(clip, frame_sha256=receipt["frame_sha256"])
        elif frame["type"] == "generate" and self.authority is not None:
            self.authority.reserve_generation(clip, frame, receipt)
        return name, receipt

    def observe_reply(self, frame, reply):
        kind = frame["type"]
        receipt_name = kind
        if kind == "generate":
            receipt_name = f"generate-{self.plan.clips[self.counts['generate'] - 1]}"
        parent = self._read("parent-" + receipt_name)
        if (reply.get("id") != frame["id"] or parent["frame_sha256"] != _digest(self.wire_frame(frame))
                or (self.live and canonical(parent) != canonical(self._read("child-" + receipt_name)))):
            gate.refused("s47_native_evidence_mismatch")
        if kind == "generate":
            seconds = reply.get("generation_seconds")
            if (set(reply) != {"id", "ok", "output_path", "used_seed", "generation_seconds",
                               "prepared_voice_id", "runtime_generation", "reference_revision", "cached", "cache_hit"}
                    or type(seconds) not in (int, float) or not isfinite(seconds) or seconds < 0):
                gate.refused("s47_native_evidence_mismatch")
        super().observe_reply(frame, reply)
        if kind == "generate":
            clip = self.plan.clips[self.counts["generate"] - 1]
            if self.authority is not None:
                self.authority.record_generation(clip, self._read(f"reference-generate-{clip}"))
            self._returned.add(clip)

    def _reference_reply_receipt(self, frame, reply):
        name, record = super()._reference_reply_receipt(frame, reply)
        record.update(id=frame["id"], prepared_voice_id=reply["prepared_voice_id"], runtime_generation=self._runtime)
        if frame["type"] != "generate":
            return name, record
        clip = self.plan.clips[self.counts["generate"] - 1]
        path = gate.safe_path(frame["output_path"], exists=True)
        if reply.get("output_path") != str(path) or type(reply.get("used_seed")) is not int:
            gate.refused("s47_native_evidence_mismatch")
        if reply["used_seed"] != self.plan.settings["seed"]:
            gate.refused("s47_native_evidence_mismatch")
        from app.normal.audio import _inspect
        identity, wav_sha256 = _inspect(path)
        name = f"reference-generate-{clip}"
        record.update(clip=clip, frame_sha256=_digest(self.wire_frame(frame)), output_path_sha256=_digest(str(path)),
                      file_bytes=identity[2], wav_sha256=wav_sha256, cache_hit=True, cached=True)
        return name, record

    def observe_peer_close(self, peer, *, normal, finalized):
        if self.authority is None or self.closed:
            return
        # On failed handle return, preserve the owning worker's reference and
        # propagate the error so its normal retry path still owns that lease.
        try:
            self._release_inputs()
        except BaseException:
            self.fail("s47_native_input_return_unconfirmed")
            raise
        self.authority.record_close(self, peer, normal=normal, finalized=finalized)

    def return_evidence(self):
        from .finalization import verify_finalization
        from .managed_sequence_verify import _native

        if self._returned != set(self.plan.clips):
            gate.refused("s47_native_lane_incomplete")
        if canonical(self._read("parent-shutdown")) != canonical(self._read("child-shutdown")):
            gate.refused("s47_native_evidence_mismatch")
        verify_finalization(self)
        _, returned = _native(self._read, self.plan, self.live, self.deadline - 600, self.deadline)
        return dict(schema=self._return_schema, plan=self.plan.fingerprint, scope_sha256=self.plan.scope_sha256,
                    lane=self.plan.lane, clips=list(self.plan.clips), returned_at=returned,
                    generation_sha256=[_digest(self._read(f"reference-generate-{clip}")) for clip in self.plan.clips])


class DailyVoiceNativeAuthority:
    """One GUI process owns the approved lanes successively on its audio worker."""
    live = True
    _session_type = DailyVoiceSession

    def __init__(self, plans, approvals, ledger, launch, authorize_generation, generation_returned, *, clock=gate.monotonic):
        self.plan = plans[0]
        self.deadline = ledger.deadline
        self.ledger = ledger
        self.launch = launch
        self.closed = False
        self.failure = None
        self._plans = plans
        self._approvals = approvals
        self._authorize_generation = authorize_generation
        self._generation_returned = generation_returned
        self._clock = clock
        self._sessions = []
        self._current = None
        self._returned = {}
        self._paths = set()
        self._lock = RLock()
        self._failure_lock = Lock()

    def check(self, *, cleanup=False):
        with gate._lock:
            active = gate._active is self
        if not active or self.closed or self.failure is not None:
            gate.refused("s47_native_stopped")
        if self._approvals[0].approved_on != jst_day():
            self.fail("s47_approval_day_changed")
            gate.refused("s47_approval_day_changed")
        self._check_ledger(cleanup=cleanup)
        if self.failure is not None:
            gate.refused("s47_native_stopped")
        if not cleanup and self._clock() >= self.deadline - CLOSE_RESERVE_SECONDS:
            gate.refused("s47_close_start_deadline")

    def _check_ledger(self, *, cleanup):
        self.ledger.check()

    def fail(self, code):
        # Device and GUI faults can arrive while the audio owner hashes its
        # pinned inventory. Publish the stop before waiting for journal I/O.
        with self._failure_lock:
            if self.failure is not None:
                return
            self.failure = code
        self.ledger.fail()

    def authorizes(self, session):
        with self._lock:
            return session is self._current and session.live and not self.closed and self.failure is None

    @property
    def lanes_returned(self):
        with self._lock:
            return tuple(session.plan.lane for session in self._sessions if session.closed)

    def peer_factory(self, launch_spec):
        from app.services.emergency_files import WindowsPrivacy
        from .transport import trial_peer_factory

        with self._lock:
            try:
                self.check()
                index = len(self._sessions)
                if (type(launch_spec) is not LaunchSpec or launch_spec.record() != self.plan.launch.record()
                        or self._current is not None or index == len(self._plans)):
                    gate.refused("s47_native_lane_refused")
                plan, approval = self._plans[index], self._approvals[index]
                self._check_previous_return()
                self._admit_native(plan)
                session = self._session_type(plan, live=True, authority=self)
                self._sessions.append(session)
                self._current = session
                session.attach_parent(approval, self.deadline)
                private = Path(plan.reference_file.path).parent
                privacy = WindowsPrivacy(strict_release=True)
                privacy.check(private, directory=True)
                for pin in (plan.reference_file, plan.rights_record):
                    privacy.check(pin.path, directory=False)
                plan.verify_pins()
                plan.verify_registered()
                session.create_layout()
                return trial_peer_factory(session, plan.launch)
            except BaseException:
                self.fail("s47_native_lane_failed")
                raise

    def _admit_native(self, plan):
        DailyVoiceLedger(plan.group_root, plan.scope_sha256).observe(
            self.launch, deadline=self.deadline, next_clip=plan.clips[0])

    def reserve_generation(self, clip, frame, receipt):
        self.check()
        path_digest = receipt["output_path_sha256"]
        saved = self._authorize_generation(clip, frame)
        if path_digest in self._paths or not _hex(saved, 64) or saved != receipt["saved_sha256"]:
            gate.refused("s47_clip_not_authorized")
        self.ledger.reserve("generate", clip, frame_sha256=receipt["frame_sha256"])
        self._paths.add(path_digest)

    def record_generation(self, clip, record):
        with self._lock:
            self.check()
            if clip in self._returned:
                gate.refused("s47_clip_mismatch")
            self._returned[clip] = record
        if self._generation_returned is not None:
            self._generation_returned(clip, dict(record))

    def generation_result(self, clip):
        with self._lock:
            self.check()
            record = self._returned.get(clip)
            if type(clip) is not int or record is None:
                gate.refused("s47_clip_mismatch")
            session = next(session for session in self._sessions if clip in session.plan.clips)
            if canonical(record) != canonical(session._read(f"reference-generate-{clip}")):
                gate.refused("s47_native_evidence_mismatch")
            return dict(record)

    def record_close(self, session, peer, *, normal, finalized):
        with self._lock:
            if self.failure is not None:
                return
            try:
                if (self._current is not session or not normal or not finalized or not peer.returned
                        or peer.historical_close_failure or session.failure is not None or session.expired):
                    gate.refused("s47_native_lane_return_unconfirmed")
                returned = session.return_evidence()
                gate.write_once(Path(session.plan.root) / "evidence" / "lane-returned.json", returned)
                session.closed = True
                self._current = None
            except Exception:
                self.fail("s47_native_lane_return_unconfirmed")

    def _check_previous_return(self):
        for session in self._sessions:
            if (not session.closed
                    or canonical(session.return_evidence()) != canonical(session._read("lane-returned"))):
                gate.refused("s47_native_lane_return_unconfirmed")

    def verify_completed(self):
        with self._lock:
            self.check(cleanup=True)
            if self._current is not None or len(self._sessions) != len(self._plans):
                gate.refused("s47_native_lane_incomplete")
            self._check_previous_return()
            return self.lanes_returned


@contextmanager
def approved_daily_voice_native(plans, approvals, ledger, launch, *, authorize_generation, generation_returned=None):
    """明示承認された固定 S47 のみ。標準の GUI と CLI は起動権限を発行しない。"""
    from .session_gate import HOST, _verify_inventory

    expected_lanes = tuple(lane for lane, (number, _, _) in LANES.items() if number == launch)
    if (type(launch) is not int or not expected_lanes or type(plans) is not tuple
            or type(approvals) is not tuple or len(plans) != len(expected_lanes)
            or len(approvals) != len(expected_lanes)
            or not callable(authorize_generation)
            or (generation_returned is not None and not callable(generation_returned))
            or type(ledger) is not DailyVoiceLedger):
        gate.refused("s47_lane_not_authorized")
    for plan, approval, lane in zip(plans, approvals, expected_lanes):
        check_daily_voice_fields(plan, approval)
        if plan.lane != lane:
            gate.refused("s47_lane_not_authorized")
        _validate_gui_fields(plan, approval, today=jst_day())
    first = plans[0]
    if (os.environ.get("COMPUTERNAME") != HOST or Path(sys.executable) != Path(first.parent_python)
            or not sys.flags.isolated or not sys.dont_write_bytecode or sys.flags.optimize
            or any(plan.inventory != first.inventory or plan.parent_python != first.parent_python
                   or plan.pins != first.pins or plan.gpu_record != first.gpu_record
                   or replace(plan.launch, work_root=first.launch.work_root) != first.launch for plan in plans)):
        gate.refused("s47_lane_not_authorized")
    _verify_inventory(first, approvals[0].execution_sha)
    for plan, approval in zip(plans, approvals):
        _validate_gui_fields(plan, approval, today=jst_day())
    _, lane_fingerprints = _gui_handoff(first, approvals[0].record(), ledger.deadline, pid=os.getpid())
    if lane_fingerprints != [plan.fingerprint for plan in plans]:
        gate.refused("s47_native_gui_authority_mismatch")
    DailyVoiceLedger(first.group_root, first.scope_sha256).observe(
        launch, deadline=ledger.deadline, next_clip=first.clips[0])
    def create_authority():
        return DailyVoiceNativeAuthority(plans, approvals, ledger, launch, authorize_generation, generation_returned)

    with _gui_trial_latch(create_authority) as authority:
        try:
            authority.check()
            yield authority
        except BaseException:
            authority.fail("s47_native_stopped")
            raise
        finally:
            if len(authority.lanes_returned) != len(plans):
                authority.fail("s47_native_lane_incomplete")
