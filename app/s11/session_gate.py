"""S28 admission and independent parent/child phase limits."""
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import sys

from app.normal.irodori_launch import canonical
from . import gate
from .gui_gate import ApprovedGuiPlayback, GuiPlaybackPlan


TURNS = (
    ("最初の合成入力。", "最初の合成返答です。"),
    ("音声だけ停止する合成入力。", "少しゆっくりで大丈夫ですから机の上に置いた青いしおりを手に取って昨日読みかけた本の続きを一緒に開いてみましょう。"),
    ("停止の次の合成入力。", "停止後の合成返答です。"),
)
TERMINALS = ("completed", "cancelled", "completed")
HOST = "HERNEWWINGS"
INVOCATION = "s28-audio-session-live-once"
ARMED_INVOCATION = "s28-audio-session-live-once-r2"
STOP_DELAY_SECONDS = 1.0
PROOF_SCHEMA = gate.S28_PROOF_SCHEMA
PLAN_SCHEMA = "puella-s28-audio-session-v1"
INVENTORY_SCHEMA = "s28-frozen-runtime-v1"
MAX_INVENTORY_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True, repr=False)
class AudioSessionPlan(GuiPlaybackPlan):
    disable_debug_heap: bool = True
    inventory: gate.FilePin | None = field(default=None, kw_only=True)
    parent_python: str | None = field(default=None, kw_only=True)
    armed_stop: bool = field(default=False, kw_only=True)

    def __post_init__(self):
        if type(self.armed_stop) is not bool:
            gate.refused("s28_plan_refused")
        if ((self.inventory is None) != (self.parent_python is None)
                or (self.inventory is not None and type(self.inventory) is not gate.FilePin)):
            gate.refused("s28_inventory_refused")
        if self.parent_python is not None:
            object.__setattr__(self, "parent_python", gate.absolute_path(self.parent_python))
        super().__post_init__()

    @property
    def proof_schema(self):
        return PROOF_SCHEMA

    @property
    def turns(self):
        return tuple((user, "「" + speech + "」", speech) for user, speech in TURNS)

    @property
    def user(self):
        return self.turns[0][0]

    def record(self):
        record = dict(schema=PLAN_SCHEMA, tts_only_descriptor=self.tts.record(),
            output=dict(device_id_hex=self.device_id_hex, gain=self.gain, windows_volume_percent=10,
                require_same_default=True, automatic_fallback=False),
            limits=dict(main=1, send=3, worker=1, preload=1, claim_character=1, generate=3,
                playback=3, real_playback=3, intentional_stop=1, shutdown=1, reopen=1,
                overall_seconds=600, retries=0, external_api=0, wpr=0),
            turns=[dict(user=user, assistant=assistant, speech=speech, terminal=terminal)
                   for (user, assistant, speech), terminal in zip(self.turns, TERMINALS)],
            disable_debug_heap=self.disable_debug_heap,
            inventory=None if self.inventory is None else self.inventory.record(),
            parent_python=self.parent_python)
        if self.armed_stop:
            record["second_turn_stop"] = dict(arm="second_send", delay_ms=int(STOP_DELAY_SECONDS * 1000))
        return record

    @classmethod
    def from_record(cls, value):
        try:
            inventory = value["inventory"]
            plan = cls(gate.TrialPlan.from_record(value["tts_only_descriptor"]),
                value["output"]["device_id_hex"], value["output"]["gain"],
                disable_debug_heap=value["disable_debug_heap"],
                inventory=None if inventory is None else gate.FilePin(**inventory),
                parent_python=value["parent_python"], armed_stop="second_turn_stop" in value)
            if canonical(plan.record()) != canonical(value):
                gate.refused("s28_plan_refused")
            return plan
        except (KeyError, TypeError, ValueError):
            gate.refused("s28_plan_refused")

    def verify_pins(self):
        app = Path(__file__).absolute().parents[1]
        required = {str(app / "s11" / name) for name in
                    ("session_gate.py", "session_operator.py", "session_verify.py")}
        required.add(str(app.parent / "docs" / "s28-audio-session-acceptance.md"))
        if not required.issubset({pin.path for pin in self.pins}) or self.inventory is None:
            gate.refused("s11_inventory_incomplete")
        super().verify_pins()
        self.inventory.verify()

    def verify_inventory(self, execution_sha):
        return _verify_inventory(self, execution_sha)


@dataclass(frozen=True)
class ApprovedAudioSession(ApprovedGuiPlayback):
    audio_only_stop_approved: bool = field(kw_only=True)
    reopen_approved: bool = field(kw_only=True)
    windows_volume_confirmed: bool = field(kw_only=True)


def check_approval_fields(plan, approval, *, today):
    if (type(plan) is not AudioSessionPlan or type(approval) is not ApprovedAudioSession
            or type(today) is not date or type(approval.approved_on) is not date
            or approval.approved_on != today or type(approval.execution_sha) is not str
            or re.fullmatch("[0-9a-f]{40}", approval.execution_sha) is None
            or type(approval.plan_sha256) is not str or approval.plan_sha256 != plan.fingerprint
            or plan.inventory is None or plan.parent_python is None
            or plan.disable_debug_heap is not True
            or plan.launch.timeouts.shutdown != 10
            or any(flag is not True for flag in (approval.sony_personal_risk_accepted,
                approval.gpu_metadata_confirmed, approval.runtime_inventory_reviewed,
                approval.local_runtime_network_trust_accepted, approval.independent_review_passed,
                approval.real_playback_approved, approval.output_device_confirmed,
                approval.debug_heap_diagnostics_risk_accepted, approval.audio_only_stop_approved,
                approval.reopen_approved, approval.windows_volume_confirmed))):
        gate.refused("s28_not_authorized")
    repo = Path(__file__).absolute().parents[2]
    invocation = ARMED_INVOCATION if plan.armed_stop else INVOCATION
    if (Path(plan.root) != repo / "outputs" / invocation
            or os.name != "nt"):
        gate.refused("s28_not_authorized")


def validate_audio_session_approval(plan, approval, *, state_reader=gate.repository_state, today=None):
    check_approval_fields(plan, approval, today=date.today() if today is None else today)
    if (os.environ.get("COMPUTERNAME") != HOST
            or Path(sys.executable) != Path(plan.parent_python)
            or not sys.flags.isolated or not sys.dont_write_bytecode or sys.flags.optimize
            or state_reader() != (approval.execution_sha, True)):
        gate.refused("s28_not_authorized")
    root = gate.safe_path(plan.root)
    if root.exists() or not root.parent.is_dir():
        gate.refused("s11_trial_consumed")
    return approval


def _file_identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink)


def _plain(info):
    return not (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400)


def _stream_sha256(stream):
    digest = sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _walk_error(error):
    raise error


def _read_inventory(plan):
    pin = plan.inventory
    if pin is None or pin.bytes > MAX_INVENTORY_BYTES:
        gate.refused("s28_inventory_refused")
    path = gate.safe_path(pin.path, exists=True)
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size != pin.bytes:
            gate.refused("s28_inventory_refused")
        raw = stream.read(pin.bytes + 1)
        if (len(raw) != pin.bytes or sha256(raw).hexdigest() != pin.sha256
                or _file_identity(os.fstat(stream.fileno())) != _file_identity(before)):
            gate.refused("s28_inventory_refused")
    if not _plain(path.lstat()) or _file_identity(path.lstat()) != _file_identity(before):
        gate.refused("s28_inventory_refused")

    return gate.decode(raw)


def _verify_inventory(plan, execution_sha):
    data = _read_inventory(plan)
    try:
        if data["schema"] != INVENTORY_SCHEMA or data["execution_sha"] != execution_sha:
            gate.refused("s28_inventory_refused")
        roots = tuple(gate.safe_path(root, exists=True) for root in data["roots"])
        hardlink_root = gate.safe_path(data["existing_hardlink_root"], exists=True)
        paths = data["files"]
        expected = {Path(row["path"]): row for row in paths}
    except (KeyError, TypeError, ValueError):
        gate.refused("s28_inventory_refused")
    app = Path(__file__).absolute().parents[1]
    launch = plan.launch
    parent_python = Path(plan.parent_python)
    parent_site = hardlink_root / "Lib" / "site-packages"
    base_executable = Path(gate.absolute_path(getattr(sys, "_base_executable", "")))
    if (len(set(roots)) != len(roots) or len(expected) != len(paths)
            or app not in roots or hardlink_root not in roots
            or parent_python.parent.parent != hardlink_root
            or not any(path.is_relative_to(parent_site) for path in expected)
            or _runtime_root_missing(launch, roots)
            or not {parent_python, base_executable, Path(launch.interpreter)}.issubset(expected)):
        gate.refused("s28_inventory_refused")

    observed = set()
    links = 0
    for root in roots:
        for directory, dirs, files in os.walk(root, followlinks=False, onerror=_walk_error):
            directory = Path(directory)
            for name in dirs:
                metadata = (directory / name).lstat()
                if not stat.S_ISDIR(metadata.st_mode) or not _plain(metadata):
                    gate.refused("s28_inventory_refused")
            for name in files:
                path = directory / name
                pin = expected.get(path)
                before = path.lstat()
                if (path in observed or pin is None or not stat.S_ISREG(before.st_mode) or not _plain(before)
                        or pin.get("bytes") != before.st_size or pin.get("links") != before.st_nlink
                        or (before.st_nlink != 1 and not path.is_relative_to(hardlink_root))):
                    gate.refused("s28_inventory_refused")
                with path.open("rb") as stream:
                    if (_file_identity(os.fstat(stream.fileno())) != _file_identity(before)
                            or _stream_sha256(stream) != pin.get("sha256")
                            or _file_identity(os.fstat(stream.fileno())) != _file_identity(before)):
                        gate.refused("s28_inventory_refused")
                if _file_identity(path.lstat()) != _file_identity(before):
                    gate.refused("s28_inventory_refused")
                links += before.st_nlink > 1
                observed.add(path)
    if observed != set(expected) or links != data.get("existing_hardlink_files"):
        gate.refused("s28_inventory_refused")
    return len(observed)


def _runtime_root_missing(launch, roots):
    return any(not any(path.is_relative_to(root) for root in roots)
               for path in map(Path, (launch.interpreter, launch.site_packages, launch.source_root,
                                      *launch.dll_directories)))


class AudioSession(gate.TrialSession):
    def __init__(self, plan, *, live=False, clock=gate.monotonic):
        if type(plan) is not AudioSessionPlan:
            gate.refused("s28_plan_refused")
        super().__init__(plan, live=live, clock=clock)
        self.sent = self.released = 0
        self._generation_paths = set()
        self._request_ids = set()

    def phase(self, frame, *, side="parent"):
        kind = frame.get("type") if type(frame) is dict else None
        with self._lock:
            try:
                self.check(cleanup=kind == "shutdown")
                if kind not in ("preload", "claim_character", "generate", "shutdown") or side not in ("parent", "child"):
                    gate.refused("s11_request_refused")
                limit = 3 if kind == "generate" else 1
                if self.counts[kind] >= limit or self.counts["shutdown"]:
                    gate.refused("s11_trial_consumed")
                if (kind == "claim_character" and not self.counts["preload"]
                        or kind == "generate" and not self.counts["claim_character"]):
                    gate.refused("s11_sequence_refused")
                index = self.counts[kind] + 1
                record = dict(plan=self.plan.fingerprint, kind=kind)
                filename = kind
                if kind == "generate":
                    if side == "parent" and (self.sent != index or self.released != index - 1):
                        gate.refused("s11_sequence_refused")
                    if frame.get("text") != self.plan.turns[index - 1][2]:
                        gate.refused("s11_request_refused")
                    self._validate_frame(dict(frame, text=gate.SPEECH))
                    path = gate.safe_path(frame["output_path"])
                    if path.exists() or path in self._generation_paths:
                        gate.refused("s11_request_refused")
                    self._generation_paths.add(path)
                    filename = f"generate-{index}"
                    record.update(index=index, id=frame["id"], frame_sha256=sha256(canonical(frame)).hexdigest(),
                        runtime_generation=frame["runtime_generation"], character_session_id=frame["character_session_id"],
                        output_path_sha256=sha256(canonical(str(path))).hexdigest())
                else:
                    self._validate_frame(frame)
                    if kind == "claim_character":
                        self._runtime = frame["runtime_generation"]
                        record.update(id=frame["id"], runtime_generation=self._runtime,
                                      character_session_id=frame["character_session_id"])
                if frame["id"] in self._request_ids:
                    gate.refused("s11_request_refused")
                self._request_ids.add(frame["id"])
                evidence = Path(self.plan.root) / "evidence"
                # The native parent spends each request before passing it to the child.
                # The child also checks its own sequence and fixed text independently.
                if side == "child" and kind in ("claim_character", "generate"):
                    if gate.read_bounded(evidence / f"parent-{filename}.json") != canonical(record) + b"\n":
                        gate.refused("s28_parent_request_mismatch")
                self.counts[kind] = index
                gate.write_once(evidence / (side + "-" + filename + ".json"), record)
            except BaseException:
                self.failure = self.failure or "s11_request_refused"
                raise


@contextmanager
def approved_audio_session(plan, approval):
    """Enter only after explicit approval of the exact S28 plan and execution SHA."""
    validate_audio_session_approval(plan, approval)
    plan.verify_pins()
    plan.verify_inventory(approval.execution_sha)
    # Recheck the clean execution SHA and unused root after inventory I/O.
    validate_audio_session_approval(plan, approval)
    with gate._lock:
        if gate._spent or gate._active is not None:
            gate.refused("s11_trial_consumed")
        gate._spent = True
        session = AudioSession(plan, live=True)
        gate._active = session
    try:
        session.initialize(approval)
        yield session
    finally:
        session.closed = True
        with gate._lock:
            gate._active = None
