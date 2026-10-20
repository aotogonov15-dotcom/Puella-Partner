"""実LLM試験の準備Launcher。現版はoffline専用、real解除経路なし。"""

import argparse
import os
import sys


def offline_guard():
    def audit(event, arguments):
        if event in {"socket.connect", "socket.connect_ex", "socket.getaddrinfo", "socket.sendto"}:
            raise RuntimeError("offline trial network prohibited")
        if event.startswith("winreg."):
            raise RuntimeError("trial registry access prohibited")
        if event == "import" and arguments[0].split(".")[0] in {"torch", "irodori_tts", "torchaudio", "silentcipher"}:
            raise RuntimeError("real TTS/GPU prohibited")
    sys.addaudithook(audit)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--trial-id", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--max-output-tokens", type=int, required=True)
    parser.add_argument("--persistent", action="store_true", required=True)
    parser.add_argument("--initialize", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    try:
        from app.smoke.trial import TrialPaths
        paths = TrialPaths(args.root, trial_id=args.trial_id, model=args.model,
                           max_output_tokens=args.max_output_tokens)
        if args.initialize:
            paths.initialize()
        else:
            paths.validate_trial(check_settings=False)
        # No .env loading, no credential reads. Drop every inherited environment
        # value except OS location and isolated cache/temp before Qt composition.
        environment = paths.environment()
        platform = os.environ.get("QT_QPA_PLATFORM", "windows")
        if platform not in {"windows", "offscreen"}:
            raise ValueError("unknown Qt platform")
        os.environ.clear()
        os.environ.update(environment, QT_QPA_PLATFORM=platform)
        import tempfile
        tempfile.tempdir = str(paths.temp)
        offline_guard()
        paths.reopen()
        if args.check:
            from app.smoke.budget import RequestBudget
            print("Offline trial validated; reserved=" + str(len(RequestBudget(paths).inspect_trial())))
            return 0
        from PySide6.QtWidgets import QApplication
        from app.smoke.trial import compose_trial
        app = QApplication([])
        window, *_ = compose_trial(app, paths)
        try:
            window.show()
            return app.exec()
        except BaseException:
            if not window.product_composition.qt_disposed:
                window.product_composition.abort_factory()
            raise
    except Exception:
        parser.exit(2, "Offline trial refused; identity/configuration/budget unavailable.\n")


if __name__ == "__main__":
    raise SystemExit(main())
