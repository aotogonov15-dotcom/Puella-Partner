"""Reviewed operator entry. Calling it activates a gate and needs separate consent."""
import json

from .gate import approved_run


def run_approved_trial(record):
    # Must not be invoked by preparation, a CLI switch, environment or a file.
    with approved_run(record):
        from PySide6.QtWidgets import QApplication
        from .execution import create_approved_trial
        from .window import TrialWindow
        from app.s1.window import SleepFilter
        app = QApplication.instance() or QApplication([])
        app.setQuitOnLastWindowClosed(False)
        trial = create_approved_trial()
        window = TrialWindow(trial)
        sleep_filter = SleepFilter(trial)
        app.installNativeEventFilter(sleep_filter)
        result = {}
        def finished():
            result.update(trial.summary())
            print(json.dumps(result, ensure_ascii=False))
            app.quit()
        trial.finished.connect(finished)
        window.show()
        try:
            status = app.exec()
        finally:
            app.removeNativeEventFilter(sleep_filter)
            if trial.controller.state != "closed":
                trial.stop()
        return 0 if status == 0 and result.get("normal_exit") and result.get("trial_passed") else 2
