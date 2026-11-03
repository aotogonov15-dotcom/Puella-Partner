"""Preparation CLI. The real trial can only be entered by an approved operator."""
import argparse
import json
import sys

def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    from app.s4.__main__ import _Parser
    parser = _Parser(description="Puella Partner S5 / 実通信承認前の準備")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--offline", action="store_true")
    mode.add_argument("--live", action="store_true", help="CLOSED: CLIからの解放不可")
    parser.add_argument("--sandbox")
    parser.add_argument("--gui", action="store_true")
    args = parser.parse_args(argv)
    if args.live:
        parser.exit(2, "実API試験はCLOSEDです。追加の明示承認が必要です。\n")
    if args.gui and not args.offline:
        parser.error("gui_requires_offline")
    from app.s4.plan import TrialPlan, TrialFailure
    from app.llm.responses import LLMFailure
    try:
        plan = TrialPlan()
        if not args.offline:
            preview = plan.preview()
            preview["s4_reference_credential_method"] = preview.pop("credential_method")
            preview["credential_method"] = "deferred exact HKCU REG_SZ read after separate operator approval; memory only"
            preview["plan_sha256_scope"] = "inherited S4 manifest reference; S5 credential method explicitly supersedes its historical masked-input method"
            preview["s5"] = {"stage": "pre_execution", "live_gate": "CLOSED",
                "credential_source": "HKCU/Environment/OPENAI_API_KEY (REG_SZ)",
                "credential_value_read": False, "credential_validity_verified": False,
                "project_access_verified": False, "approval_required": True}
            print(json.dumps(preview, ensure_ascii=False, indent=2))
            return 0
        if not args.sandbox:
            parser.error("sandbox_required")
        from PySide6.QtCore import QCoreApplication
        if args.gui:
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance() or QApplication(sys.argv[:1])
            app.setQuitOnLastWindowClosed(False)
        else:
            app = QCoreApplication.instance() or QCoreApplication(sys.argv[:1])
        from .execution import create_rehearsal
        trial = create_rehearsal(args.sandbox)
        if args.gui:
            from .window import TrialWindow
            from app.s1.window import SleepFilter
            window = TrialWindow(trial)
            sleep_filter = SleepFilter(trial)
            app.installNativeEventFilter(sleep_filter)
            window.show()
    except (TrialFailure, LLMFailure, ValueError, OSError):
        parser.exit(2, "試験条件または新規保存先を確認できません。再送・上書きはしません。\n")
    outcome = {}
    def finished():
        outcome.update(trial.summary())
        print(json.dumps(outcome, ensure_ascii=False))
        app.quit()
    def progress():
        status = trial.summary()
        if status.get("wait_state"):
            print(json.dumps({"event": "trial_waiting", "mode": status["mode"],
                "wait_state": status["wait_state"], "normal_exit": False,
                "native_construction_unconfirmed": status.get("native_construction_unconfirmed", False),
                "cleanup_retry_resolves_native_construction": False}), file=sys.stderr)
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
