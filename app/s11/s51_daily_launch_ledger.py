"""S51の通常GUI二起動で共有する使い切り台帳。"""
from . import gate
from .output_recovery_ledger import _Step
from .s50_daily_voice_ledger import S50DailyVoiceLedger, _voice_steps


class S51DailyLaunchLedger(S50DailyVoiceLedger):
    """初回は音声OFFの送信から始まり、各起動の音声は1件だけ許可する。"""

    _schema = "puella-s51-daily-launch-ledger-v1"
    _steps = (
        _Step("launch", 1), _Step("gui", 1), _Step("post", 1), *_voice_steps(2), _Step("finish", 1),
        _Step("launch", 2), _Step("gui", 2), *_voice_steps(3), _Step("finish", 2),
    )

    def check_gui_binding(self, root, scope_sha256, launch):
        if (self._role != "gui" or self._launch != launch or self._binding["scope_sha256"] != scope_sha256
                or str(self._directory) != str(root / "evidence/ledger")):
            gate.refused("s51_ledger_gui_mismatch")
        self.check()

    def observe(self, launch, *, deadline, next_clip, lane_sha256):
        if (type(launch) is not int or launch not in (1, 2)
                or type(next_clip) is not int or next_clip != launch + 1):
            gate.refused("s51_ledger_launch")
        return super().observe(launch, deadline=deadline, next_clip=next_clip, lane_sha256=lane_sha256)
