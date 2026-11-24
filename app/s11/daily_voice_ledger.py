"""S47の2起動で共有する、使い切りの生成・再生予約。"""
from dataclasses import dataclass
from hashlib import sha256
import math
from os.path import normcase
import re
from threading import Lock
from time import monotonic

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from . import gate


OVERALL_SECONDS = 1200
_SCHEMA = "puella-s47-voice-ledger-v1"
_FAULT = "fault.json"


@dataclass(frozen=True)
class _Step:
    launch: int
    kind: str
    clip: int | None = None

    @property
    def filename(self):
        suffix = "" if self.clip is None else f"-{self.clip}"
        return f"launch-{self.launch}-{self.kind}{suffix}.json"


_STEPS = (
    _Step(1, "begin"),
    _Step(1, "generate", 1), _Step(1, "play", 1),
    _Step(1, "generate", 2), _Step(1, "play", 2),
    _Step(1, "generate", 3), _Step(1, "play", 3),
    _Step(1, "finish"),
    _Step(2, "begin"),
    _Step(2, "generate", 4), _Step(2, "play", 4),
    _Step(2, "finish"),
)


def _timestamp(value):
    if type(value) not in (int, float):
        gate.refused("s47_ledger_deadline")
    try:
        seconds = float(value)
    except OverflowError:
        gate.refused("s47_ledger_deadline")
    if not math.isfinite(seconds):
        gate.refused("s47_ledger_deadline")
    return seconds


def _hex(value, length):
    return type(value) is str and re.fullmatch(f"[0-9a-f]{{{length}}}", value) is not None


def _check_witness(step, witness):
    if type(witness) is not dict:
        gate.refused("s47_ledger_witness")
    if step.kind == "generate":
        fields = {"frame_sha256": 64}
    elif step.kind == "play":
        fields = {"playback_id": 32, "wav_sha256": 64}
    else:
        fields = {}
    if set(witness) != set(fields) or any(
            not _hex(witness[key], length) for key, length in fields.items()):
        gate.refused("s47_ledger_witness")
    return witness.get("frame_sha256") or witness.get("playback_id")


@dataclass(frozen=True)
class _Prefix:
    count: int
    deadline: float
    observed_at: float
    digest: str
    witness: dict
    used_ids: frozenset[str]

    @property
    def last(self):
        return _STEPS[self.count - 1]


class DailyVoiceLedger:
    """GUIごとに一度だけ開き、Native子からは同じ予約を読み取り確認する。"""

    def __init__(self, root, scope_sha256, *, clock=monotonic):
        if not _hex(scope_sha256, 64):
            gate.refused("s47_ledger_scope")
        root = gate.safe_path(root)
        self._directory = root / "evidence" / "ledger"
        self._root_sha256 = sha256(canonical(normcase(str(root)))).hexdigest()
        self._scope = scope_sha256
        self._clock = clock
        self._lock = Lock()
        self._launch = None
        self._prefix = None
        self._closed = False
        self._failed = False

    @property
    def deadline(self):
        if self._prefix is None:
            gate.refused("s47_ledger_closed")
        return self._prefix.deadline

    def begin_launch(self, launch, *, deadline=None):
        with self._lock:
            if self._launch is not None or type(launch) is not int or launch not in (1, 2):
                gate.refused("s47_ledger_launch")
            if launch == 1:
                stamp = _timestamp(self._clock())
                deadline = _timestamp(deadline)
                if not 0 < deadline - stamp <= OVERALL_SECONDS:
                    gate.refused("s47_ledger_deadline")
                try:
                    gate.safe_path(self._directory.parent, exists=True)
                    # An abandoned or partly written first admission stays consumed.
                    gate.safe_path(self._directory).mkdir(exist_ok=False)
                except OSError:
                    gate.refused("s47_ledger_launch")
                previous = None
            else:
                previous = self._finished(1)
                if deadline is not None and _timestamp(deadline) != previous.deadline:
                    gate.refused("s47_ledger_deadline")
                deadline = previous.deadline
                stamp = self._current_time(previous)
            self._prefix = self._append(_Step(launch, "begin"), previous, deadline, stamp, {})
            self._launch = launch
            self._check_active()
            return deadline

    def check(self):
        """GUI側で、現在の起動と安全期限がまだ有効か確認する。"""
        with self._lock:
            self._check_active()

    def observe(self, launch, *, deadline=None, next_clip=None):
        """Native子で、その起動の有効な共通期限を読み取り確認する。"""
        with self._lock:
            prefix = self._read_for_observer()
            if (type(launch) is not int or prefix.last.launch != launch
                    or prefix.last.kind == "finish"):
                gate.refused("s47_ledger_launch")
            if deadline is not None and _timestamp(deadline) != prefix.deadline:
                gate.refused("s47_ledger_deadline")
            if next_clip is not None and (type(next_clip) is not int
                    or _STEPS[prefix.count] != _Step(launch, "generate", next_clip)):
                gate.refused("s47_ledger_sequence")
            return prefix.deadline

    def reserve(self, kind, clip, **witness):
        """生成要求または再生開始の前に、対応する1枠を書き切る。"""
        with self._lock:
            try:
                prefix = self._active()
                if (type(kind) is not str or kind not in ("generate", "play")
                        or type(clip) is not int):
                    gate.refused("s47_ledger_sequence")
                step = _Step(self._launch, kind, clip)
                if step != _STEPS[prefix.count]:
                    gate.refused("s47_ledger_sequence")
                self._prefix = self._append(
                    step, prefix, prefix.deadline, self._current_time(prefix), witness)
                self._active()
            except TtsWorkerError:
                self._mark_failed()
                raise

    def verify_generation(self, clip, **witness):
        """Native生成前に、最新のGUI予約が要求内容と一致することを確認する。"""
        with self._lock:
            prefix = self._read_for_observer()
            if (type(clip) is not int or prefix.last.kind != "generate"
                    or prefix.last.clip != clip):
                gate.refused("s47_ledger_sequence")
            _check_witness(prefix.last, witness)
            if witness != prefix.witness:
                gate.refused("s47_ledger_witness")

    def finish_launch(self):
        """呼び出し側で全資源の帰還を確認してから、その起動の終了を書き切る。"""
        with self._lock:
            try:
                prefix = self._active()
                step = _Step(self._launch, "finish")
                if step != _STEPS[prefix.count]:
                    gate.refused("s47_ledger_sequence")
                self._prefix = self._append(
                    step, prefix, prefix.deadline, self._current_time(prefix), {})
                self._active()
                self._closed = True
            except TtsWorkerError:
                self._mark_failed()
                raise

    def verify_finished(self, launch):
        """呼び出し側でプロセスの終了を確認した後に、最終の帰還記録を検査する。"""
        with self._lock:
            self._finished(launch)

    def fail(self):
        """有効な起動で失敗を検出したとき、以降の試行を閉じる。"""
        with self._lock:
            self._mark_failed()

    def _mark_failed(self):
        if self._launch is None or self._closed or self._failed:
            return
        self._failed = True
        try:
            gate.write_once(self._directory / _FAULT,
                dict(schema=_SCHEMA, scope_sha256=self._scope, root_sha256=self._root_sha256))
        except (TtsWorkerError, OSError):
            # A failed write cannot enable effects. The owner stays stopped.
            pass

    def _read_for_observer(self):
        if self._launch is not None:
            gate.refused("s47_ledger_launch")
        prefix = self._read()
        self._current_time(prefix)
        return prefix

    def _finished(self, launch):
        prefix = self._read()
        if type(launch) is not int or prefix.last != _Step(launch, "finish"):
            gate.refused("s47_ledger_unfinished")
        self._current_time(prefix)
        return prefix

    def _active(self):
        if self._launch is None or self._closed or self._failed:
            gate.refused("s47_ledger_closed")
        stored = self._read()
        if stored != self._prefix:
            gate.refused("s47_ledger_record")
        self._current_time(stored)
        return stored

    def _check_active(self):
        try:
            self._active()
        except TtsWorkerError:
            self._mark_failed()
            raise

    def _current_time(self, prefix):
        stamp = _timestamp(self._clock())
        if not prefix.observed_at <= stamp < prefix.deadline:
            gate.refused("s47_ledger_deadline")
        return stamp

    def _append(self, step, previous, deadline, stamp, witness):
        record, prefix = self._extend(step, previous, deadline, stamp, witness)
        try:
            gate.write_once(self._directory / step.filename, record)
        except OSError:
            gate.refused("s47_ledger_write")
        return prefix

    def _extend(self, step, previous, deadline, stamp, witness, *, stored=None):
        identity = _check_witness(step, witness)
        used_ids = frozenset() if previous is None else previous.used_ids
        if identity is not None:
            if identity in used_ids:
                gate.refused("s47_ledger_witness")
            used_ids = used_ids | {identity}
        count, previous_digest = (1, None) if previous is None else (previous.count + 1, previous.digest)
        record = dict(schema=_SCHEMA, scope_sha256=self._scope, root_sha256=self._root_sha256,
            launch=step.launch, kind=step.kind, clip=step.clip, previous_sha256=previous_digest,
            deadline=deadline, observed_at=stamp, witness=witness)
        raw = canonical(record) + b"\n"
        if stored is not None and raw != stored:
            gate.refused("s47_ledger_record")
        return record, _Prefix(count, deadline, stamp, sha256(raw).hexdigest(), witness, used_ids)

    def _read(self):
        try:
            directory = gate.safe_path(self._directory, exists=True)
            names = {entry.name for entry in directory.iterdir()}
            if _FAULT in names:
                gate.refused("s47_ledger_stopped")
            previous = None
            for step in _STEPS:
                if step.filename not in names:
                    break
                names.remove(step.filename)
                raw = gate.read_bounded(directory / step.filename)
                record = gate.decode(raw)
                if type(record) is not dict:
                    gate.refused("s47_ledger_record")
                witness = record.get("witness")
                stamp = _timestamp(record.get("observed_at"))
                if previous is None:
                    deadline = _timestamp(record.get("deadline"))
                    if not 0 < deadline - stamp <= OVERALL_SECONDS:
                        gate.refused("s47_ledger_deadline")
                elif not previous.observed_at <= stamp < deadline:
                    gate.refused("s47_ledger_deadline")
                _, previous = self._extend(step, previous, deadline, stamp, witness, stored=raw)
            if names or previous is None:
                gate.refused("s47_ledger_record")
            return previous
        except (OSError, RecursionError):
            gate.refused("s47_ledger_record")
