"""固定 S50 試用の2起動を連結する使い切り台帳。"""
from time import monotonic

from app.normal.tts_worker import TtsWorkerError
from . import gate
from .output_recovery_ledger import OutputRecoveryLedger, _Step, _timestamp


_CLIPS_BY_LAUNCH = {1: (2,), 2: (3, 5)}


def _voice_steps(clip):
    return tuple(_Step(kind, clip) for kind in (
        "native", "native-admit", "prepare", "prepare-admit", "post", "generate", "generate-admit", "play"))


class S50DailyVoiceLedger(OutputRecoveryLedger):
    """親だけが同じ期限・保存先で2回の GUI 起動枠を予約できる。"""

    _schema = "puella-s50-daily-voice-ledger-v1"
    _steps = (
        _Step("launch", 1), _Step("gui", 1), _Step("post", 1), *_voice_steps(2), _Step("finish", 1),
        _Step("launch", 2), _Step("gui", 2), *_voice_steps(3), _Step("post", 4),
        *_voice_steps(5), _Step("finish", 2),
    )
    _counts = dict(OutputRecoveryLedger._counts, prepare="reference_preparations")
    _fields = {
        **OutputRecoveryLedger._fields, "prepare": {"frame_sha256": 64},
        "prepare-admit": {"frame_sha256": 64},
    }
    _identities = dict(OutputRecoveryLedger._identities, prepare="frame_sha256")
    _child_kinds = OutputRecoveryLedger._child_kinds | {"prepare-admit"}
    _reservations = (*OutputRecoveryLedger._reservations, "prepare")
    _native_actions = (*OutputRecoveryLedger._native_actions, "prepare", "prepare-admit")
    _cleanup_seconds = 120

    def __init__(self, root, scope_sha256, *, clock=monotonic):
        super().__init__(root, scope_sha256, clock=clock)
        self._launch = None
        self._verified_launch = 0

    def begin_launch(self, launch, *, deadline):
        if type(launch) is not int or launch not in _CLIPS_BY_LAUNCH:
            gate.refused("s48_ledger_launch")
        if launch == 1:
            return self._begin_first_launch(_Step("launch", 1), deadline)
        with self._lock:
            self._require_role("supervisor")
            try:
                prefix = self._read(allow_pending=False)
                self._check_anchor(prefix)
                if self._verified_launch != 1 or prefix.last != _Step("finish", 1):
                    gate.refused("s48_ledger_launch")
                if _timestamp(deadline) != self.deadline:
                    gate.refused("s48_ledger_deadline")
                self._anchor = self._append(_Step("launch", 2), prefix, self.deadline, self._stamp(prefix), {})
                return self.deadline
            except TtsWorkerError:
                self._mark_failed()
                raise

    def admit_gui(self, *, launch, deadline):
        with self._lock:
            if type(launch) is not int or launch not in _CLIPS_BY_LAUNCH:
                gate.refused("s48_ledger_launch")
            self._admit("gui", _Step("gui", launch), deadline, {})
            self._launch = launch
            return self.deadline

    def observe(self, launch, *, deadline, next_clip, lane_sha256):
        with self._lock:
            if (type(launch) is not int or launch not in _CLIPS_BY_LAUNCH
                    or type(next_clip) is not int or next_clip not in _CLIPS_BY_LAUNCH[launch]):
                gate.refused("s48_ledger_launch")
            self._admit("native", _Step("native-admit", next_clip), deadline, dict(lane_sha256=lane_sha256))
            return self.deadline

    def verify_preparation(self, clip, **witness):
        """親が消費した準備フレームを照合し、Native 子で一度だけ受理する。"""
        self._verify_native_action("prepare-admit", clip, witness)

    def finish_launch(self):
        self._finish_launch(_Step("finish", self._launch))

    def check_cleanup(self):
        """Validate only the existing GUI's prefix during owner return."""
        with self._lock:
            self._require_role("gui")
            try:
                self._stamp(self._active(), cleanup=True)
            except TtsWorkerError:
                self._mark_failed()
                raise

    def verify_finished(self, launch):
        """GUI 帰還と保存を別途検証した親が、その終了記録をピン留めする。"""
        with self._lock:
            self._require_role("supervisor")
            prefix = self._read(allow_pending=False)
            self._check_anchor(prefix)
            if (type(launch) is not int or launch not in _CLIPS_BY_LAUNCH
                    or launch not in (self._verified_launch, self._verified_launch + 1)
                    or prefix.last != _Step("finish", launch)):
                gate.refused("s48_ledger_unfinished")
            self._verified_launch = launch
            self._anchor = prefix.count - 1, prefix.digests[-1]
