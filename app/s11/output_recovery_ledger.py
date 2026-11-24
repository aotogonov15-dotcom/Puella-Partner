"""S48パイロットの単一起動と、固定順序の試行予約・消費記録。"""
from dataclasses import dataclass
from hashlib import sha256
from math import isfinite
import os
import re
from threading import Lock
from time import monotonic

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from . import gate


OVERALL_SECONDS = 1200
_SCHEMA = "puella-s48-output-recovery-ledger-v1"
_FAULT = "fault.json"
_COUNTS = {"launch": "gui_launches", "post": "mock_posts", "native": "native_launches",
           "generate": "synth_attempts", "play": "playback_attempts"}
_FIELDS = {"native": {"lane_sha256": 64}, "native-admit": {"lane_sha256": 64},
           "generate": {"frame_sha256": 64}, "generate-admit": {"frame_sha256": 64},
           "play": {"playback_id": 32, "wav_sha256": 64}}
_IDENTITY = {"native": "lane_sha256", "generate": "frame_sha256", "play": "playback_id"}
_CHILD_KINDS = {"native-admit", "generate-admit"}


@dataclass(frozen=True)
class _Step:
    kind: str
    clip: int | None = None

    @property
    def name(self):
        return self.kind if self.clip is None else f"{self.kind}-{self.clip}"


_LAUNCH, _GUI, _FINISH = (_Step(kind) for kind in ("launch", "gui", "finish"))


def _voice_steps(clip):
    return tuple(_Step(kind, clip) for kind in (
        "native", "native-admit", "post", "generate", "generate-admit", "play"))


_STEPS = (_LAUNCH, _GUI, *_voice_steps(1), _Step("post", 2), *_voice_steps(3), _FINISH)


def _hex(value, length):
    return type(value) is str and re.fullmatch(f"[0-9a-f]{{{length}}}", value) is not None


def _timestamp(value):
    if type(value) in (int, float):
        try:
            stamp = float(value)
            if isfinite(stamp):
                return stamp
        except OverflowError:
            pass
    gate.refused("s48_ledger_deadline")


def _validate_witness(step, witness, records, *, fields_by_kind, identities, child_kinds):
    fields = fields_by_kind.get(step.kind, {})
    if (type(witness) is not dict or set(witness) != set(fields)
            or any(not _hex(witness[key], length) for key, length in fields.items())):
        gate.refused("s48_ledger_witness")
    if step.kind in child_kinds:
        if witness != records[-1]["witness"]:
            gate.refused("s48_ledger_witness")
    elif step.kind in identities:
        identity = identities[step.kind]
        if any(row["kind"] == step.kind and row["witness"][identity] == witness[identity]
               for row in records):
            gate.refused("s48_ledger_witness")


@dataclass(frozen=True)
class _Prefix:
    records: tuple[dict, ...]
    digests: tuple[str, ...]
    pending: bool = False

    @property
    def count(self):
        return len(self.records)

    @property
    def last(self):
        record = self.records[-1]
        return _Step(record["kind"], record["clip"])

    @property
    def deadline(self):
        return self.records[0]["deadline"]


class OutputRecoveryLedger:
    """監督側、GUI、Native子がそれぞれ一度だけ所定の記録を書き込む。"""

    _schema = _SCHEMA
    _steps = _STEPS
    _counts = _COUNTS
    _fields = _FIELDS
    _identities = _IDENTITY
    _child_kinds = _CHILD_KINDS
    _reservations = ("post", "native", "generate", "play")
    _native_actions = ("native-admit", "post", "generate", "generate-admit")
    _cleanup_seconds = 0

    def __init__(self, root, scope_sha256, *, clock=monotonic):
        if not _hex(scope_sha256, 64):
            gate.refused("s48_ledger_scope")
        root = gate.safe_path(root)
        self._directory = root / "evidence" / "ledger"
        self._binding = dict(schema=self._schema, scope_sha256=scope_sha256,
            root_sha256=sha256(canonical(os.path.normcase(str(root)))).hexdigest())
        self._clock = clock
        self._lock = Lock()
        self._role = self._clip = self._anchor = self._deadline = None
        self._closed = self._failed = False

    @property
    def deadline(self):
        if self._deadline is None:
            gate.refused("s48_ledger_closed")
        return self._deadline

    def begin_launch(self, launch, *, deadline):
        """監督側でGUIプロセスを起動する前に枠を消費する。"""
        if type(launch) is not int or launch != 1:
            gate.refused("s48_ledger_launch")
        return self._begin_first_launch(_LAUNCH, deadline)

    def _begin_first_launch(self, step, deadline):
        with self._lock:
            if self._role is not None:
                gate.refused("s48_ledger_launch")
            stamp, deadline = _timestamp(self._clock()), _timestamp(deadline)
            if not self._cleanup_seconds < deadline - stamp <= OVERALL_SECONDS:
                gate.refused("s48_ledger_deadline")
            try:
                gate.safe_path(self._directory.parent, exists=True)
                self._directory.mkdir()
            except OSError:
                gate.refused("s48_ledger_launch")
            self._role = "supervisor"
            self._anchor = self._append(step, _Prefix((), ()), deadline, stamp, {})
            self._deadline = deadline
            return deadline

    def admit_gui(self, *, deadline):
        """GUI側で単一の起動予約を一度だけ消費する。"""
        with self._lock:
            self._admit("gui", _GUI, deadline, {})
            return self.deadline

    def observe(self, launch, *, deadline, next_clip, lane_sha256):
        """Native子で、自分の起動予約を一度だけ消費する。"""
        with self._lock:
            if type(launch) is not int or launch != 1 or type(next_clip) is not int:
                gate.refused("s48_ledger_launch")
            self._admit("native", _Step("native-admit", next_clip), deadline,
                dict(lane_sha256=lane_sha256))
            return self.deadline

    def _admit(self, role, step, deadline, witness):
        if self._role is not None or self._failed:
            gate.refused("s48_ledger_role")
        prefix = self._read()
        if _timestamp(deadline) != prefix.deadline:
            gate.refused("s48_ledger_deadline")
        self._anchor = self._append(step, prefix, prefix.deadline, self._stamp(prefix), witness)
        self._role, self._clip, self._deadline = role, step.clip, prefix.deadline

    def check(self):
        """今後のアクションのために、監督側またはGUIの記録を確認する。"""
        with self._lock:
            self._require_role("supervisor", "gui")
            try:
                prefix = self._active()
                if self._role == "supervisor" and (prefix.last.kind != "launch" or prefix.pending):
                    gate.refused("s48_ledger_launch")
                self._stamp(prefix)
            except TtsWorkerError:
                if self._role == "gui":
                    self._mark_failed()
                raise

    def check_live(self, *, deadline):
        """Native子で期限・自身の消費記録・対象フェーズを照合する。"""
        with self._lock:
            self._require_role("native")
            try:
                prefix = self._native_state(deadline)
                self._stamp(prefix)
            except TtsWorkerError:
                self._mark_failed()
                raise

    def reserve(self, kind, clip, **witness):
        """各HTTP、Native起動、生成、再生の直前に試行枠を書き切る。"""
        with self._lock:
            self._require_role("gui")
            try:
                if (type(kind) is not str or kind not in self._reservations
                        or type(clip) is not int):
                    gate.refused("s48_ledger_sequence")
                prefix = self._active()
                self._anchor = self._append(_Step(kind, clip), prefix, prefix.deadline,
                    self._stamp(prefix), witness)
            except TtsWorkerError:
                self._mark_failed()
                raise

    def verify_generation(self, clip, **witness):
        """Native子で生成フレームを予約と照合し、実行前に一度だけ消費する。"""
        self._verify_native_action("generate-admit", clip, witness)

    def _verify_native_action(self, kind, clip, witness):
        with self._lock:
            self._require_role("native")
            try:
                if type(clip) is not int or clip != self._clip:
                    gate.refused("s48_ledger_sequence")
                prefix = self._native_state(self.deadline)
                self._anchor = self._append(_Step(kind, clip), prefix,
                    prefix.deadline, self._stamp(prefix), witness)
            except TtsWorkerError:
                self._mark_failed()
                raise

    def finish_launch(self):
        """全アクションと正常帰還の確認後に、期限後も終了記録を書ける。"""
        self._finish_launch(_FINISH)

    def _finish_launch(self, step):
        with self._lock:
            self._require_role("gui")
            try:
                prefix = self._active()
                self._anchor = self._append(step, prefix, prefix.deadline,
                    self._stamp(prefix, cleanup=True), {})
                self._closed = True
            except TtsWorkerError:
                self._mark_failed()
                raise

    def verify_finished(self, launch):
        with self._lock:
            prefix = self._read(allow_pending=False)
            self._check_anchor(prefix)
            if type(launch) is not int or launch != 1 or prefix.last != _FINISH:
                gate.refused("s48_ledger_unfinished")

    def admissions(self):
        """正常終了・停止後も、連鎖を確認できた予約と照合情報を返す。"""
        with self._lock:
            prefix = self._read(allow_fault=True, allow_pending=False)
            self._check_anchor(prefix)
            return tuple((row["kind"], row["clip"], dict(row["witness"])) for row in prefix.records
                         if row["kind"] in self._counts)

    def counts(self):
        """停止・期限超過後も、検証済みの予約枠だけを数える。"""
        result = dict.fromkeys(self._counts.values(), 0)
        for kind, _, _ in self.admissions():
            result[self._counts[kind]] += 1
        return result

    def fail(self):
        with self._lock:
            if self._role is not None:
                self._mark_failed()

    def _mark_failed(self):
        if self._closed or self._failed:
            return
        self._failed = True
        try:
            gate.write_once(self._directory / _FAULT, self._binding)
        except (OSError, TtsWorkerError):
            # The writer still refuses new actions if recording the fault fails.
            pass

    def _require_role(self, *roles):
        if self._failed or self._closed:
            gate.refused("s48_ledger_closed")
        if self._role not in roles:
            gate.refused("s48_ledger_role")

    def _check_anchor(self, prefix):
        if self._anchor is not None:
            index, digest = self._anchor
            if prefix.count <= index or prefix.digests[index] != digest:
                gate.refused("s48_ledger_record")

    def _active(self):
        prefix = self._read()
        self._check_anchor(prefix)
        if prefix.last.kind == "finish":
            gate.refused("s48_ledger_closed")
        if self._role == "gui":
            # Only the exact pending Native acknowledgement can extend the GUI's record.
            index, _ = self._anchor
            following = self._steps[index + 1:prefix.count + prefix.pending]
            if len(following) > 1 or (following and following[0].kind not in self._child_kinds):
                gate.refused("s48_ledger_record")
        return prefix

    def _native_state(self, deadline):
        prefix = self._active()
        if _timestamp(deadline) != prefix.deadline:
            gate.refused("s48_ledger_deadline")
        if (prefix.last.clip != self._clip
                or prefix.last.kind not in self._native_actions):
            gate.refused("s48_ledger_sequence")
        return prefix

    def _stamp(self, prefix, *, cleanup=False):
        stamp = _timestamp(self._clock())
        if (stamp < prefix.records[-1]["observed_at"]
                or (not cleanup and stamp >= prefix.deadline - self._cleanup_seconds)):
            gate.refused("s48_ledger_deadline")
        return stamp

    def _record(self, step, prefix, deadline, stamp, witness):
        _validate_witness(step, witness, prefix.records, fields_by_kind=self._fields,
                          identities=self._identities, child_kinds=self._child_kinds)
        return dict(self._binding, kind=step.kind, clip=step.clip, deadline=deadline,
            observed_at=stamp, previous_sha256=prefix.digests[-1] if prefix.digests else None,
            witness=witness)

    def _append(self, step, prefix, deadline, stamp, witness):
        if prefix.pending or prefix.count >= len(self._steps) or step != self._steps[prefix.count]:
            gate.refused("s48_ledger_sequence")
        record = self._record(step, prefix, deadline, stamp, witness)
        try:
            slot = gate.safe_path(self._directory / step.name)
            # Exclusive claims remain spent even if the writer dies before publication.
            slot.mkdir()
        except OSError:
            gate.refused("s48_ledger_write")
        try:
            gate.write_once(slot / "pending.json", record)
            # Readers see the complete record or the uncommitted claim, never a torn write.
            (slot / "pending.json").rename(slot / "record.json")
            digest = sha256(canonical(record) + b"\n").hexdigest()
            stored = self._read()
            if stored.count <= prefix.count or stored.digests[prefix.count] != digest:
                gate.refused("s48_ledger_record")
            self._stamp(stored, cleanup=step.kind == "finish")
            return prefix.count, digest
        except (OSError, TtsWorkerError) as error:
            self._mark_failed()
            if isinstance(error, TtsWorkerError):
                raise
            gate.refused("s48_ledger_write")

    def _read(self, *, allow_fault=False, allow_pending=True):
        try:
            directory = gate.safe_path(self._directory, exists=True)
            names = {entry.name for entry in directory.iterdir()}
            seen_fault = _FAULT in names
            names.discard(_FAULT)
            self._check_fault(directory, allow_fault, known=seen_fault)
            records, digests = [], []
            pending = False
            for step in self._steps:
                if step.name not in names:
                    break
                names.remove(step.name)
                slot = gate.safe_path(directory / step.name, exists=True)
                if not slot.is_dir():
                    gate.refused("s48_ledger_record")
                source = slot / "record.json"
                if not source.exists():
                    pending = True
                    break
                if {entry.name for entry in slot.iterdir()} != {source.name}:
                    gate.refused("s48_ledger_record")
                raw = gate.read_bounded(source)
                value = gate.decode(raw)
                if type(value) is not dict:
                    gate.refused("s48_ledger_record")
                stamp = _timestamp(value.get("observed_at"))
                if not records:
                    deadline = _timestamp(value.get("deadline"))
                    if not self._cleanup_seconds < deadline - stamp <= OVERALL_SECONDS:
                        gate.refused("s48_ledger_deadline")
                elif (stamp < records[-1]["observed_at"]
                        or (step.kind != "finish" and stamp >= deadline - self._cleanup_seconds)):
                    gate.refused("s48_ledger_deadline")
                prefix = _Prefix(tuple(records), tuple(digests))
                record = self._record(step, prefix, deadline, stamp, value.get("witness"))
                if canonical(record) + b"\n" != raw:
                    gate.refused("s48_ledger_record")
                records.append(record)
                digests.append(sha256(raw).hexdigest())
            self._check_fault(directory, allow_fault)
            if names or not records or (pending and not allow_pending):
                gate.refused("s48_ledger_record")
            return _Prefix(tuple(records), tuple(digests), pending)
        except (OSError, RecursionError):
            gate.refused("s48_ledger_record")

    def _check_fault(self, directory, allow_fault, *, known=False):
        marker = directory / _FAULT
        if known or gate.safe_path(marker).exists():
            if not allow_fault:
                gate.refused("s48_ledger_stopped")
            if gate.read_bounded(marker) != canonical(self._binding) + b"\n":
                gate.refused("s48_ledger_record")
