"""S4 plan preview and synthetic HTTP rehearsal. Live execution remains CLOSED."""
import argparse
import json
import sys


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Never echo accidental plaintext credentials among invalid CLI args.
        self.exit(2, "引数または試験設定を確認できません。キーをCLIへ渡さないでください。\n")


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = _Parser(description="Puella Partner S4 / 限定試験準備（実通信CLOSED）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="固定計画・概算・未承認条件を表示（既定）")
    mode.add_argument("--offline", action="store_true", help="新規の合成sandboxで最大2件をリハーサル")
    mode.add_argument("--live", action="store_true", help="CLOSEDのため実行不可")
    parser.add_argument("--sandbox", help="--offline時の未作成の合成保存先")
    parser.add_argument("--gui", action="store_true", help="--offline時に保存/終了判断の画面を表示")
    args = parser.parse_args(argv)
    if args.live:
        from app.llm.responses import LLMFailure
        from .credentials import prepare_live_trial
        try:
            prepare_live_trial(None)
        except LLMFailure:
            parser.exit(2, "実API試験はCLOSEDです。資格情報取得・保存先作成・実通信は行いません。\n")
        parser.exit(2, "実API試験を確認できません。停止します。\n")
    if args.gui and not args.offline:
        parser.error("gui_requires_offline")
    from .plan import TrialPlan, TrialFailure
    plan = TrialPlan()
    try:
        plan.validate()
        if not args.offline:
            print(json.dumps(plan.preview(), ensure_ascii=False, indent=2))
            return 0
        if not args.sandbox:
            parser.error("sandbox_required")
        from app.s1.storage import Sandbox
        target = Sandbox.prepare(args.sandbox, create=True)
        from PySide6.QtCore import QCoreApplication
        from .runner import create_offline_trial
        if args.gui:
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance() or QApplication(sys.argv[:1])
            app.setQuitOnLastWindowClosed(False)
        else:
            app = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])
        trial = create_offline_trial(target, plan=plan)
        if args.gui:
            from .window import TrialWindow
            from app.s1.window import SleepFilter
            window = TrialWindow(trial)
            sleep_filter = SleepFilter(trial)
            app.installNativeEventFilter(sleep_filter)
            window.show()
    except (TrialFailure, ValueError, OSError):
        parser.exit(2, "試験計画または新規の合成保存先を確認できません。再送・上書きはしません。\n")
    outcome = {}
    def finished():
        outcome.update(trial.summary())
        try:
            print(json.dumps(outcome, ensure_ascii=False))
        finally:
            app.quit()
    def progress():
        status = trial.summary()
        if status.get("wait_state") is not None:
            print(json.dumps({"event": "trial_waiting", "mode": "offline",
                              "wait_state": status["wait_state"], "phase": status["phase"],
                              "normal_exit": False}, ensure_ascii=False), file=sys.stderr)
    trial.changed.connect(progress)
    trial.finished.connect(finished)
    try:
        result = app.exec()
    finally:
        if args.gui:
            app.removeNativeEventFilter(sleep_filter)
    return 0 if result == 0 and outcome.get("trial_passed") and outcome.get("normal_exit") else 2


if __name__ == "__main__":
    raise SystemExit(main())
