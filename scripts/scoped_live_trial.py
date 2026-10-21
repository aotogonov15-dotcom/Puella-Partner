"""Source-pinned real trial entry, sealed and unavailable in this preparation."""

import argparse
import os


def selected_credential_source():
    # Concrete acquisition source and independent identity enrollment have not
    # been approved. Do not infer env/file/key-store sources or inspect keys.
    from app.smoke.scoped_activation import _deny
    _deny()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("initialize", "issue", "resume"))
    args = parser.parse_args(argv)
    try:
        from app.smoke.live_execution import _require_real_entry, _require_real_issuance
        (_require_real_entry if args.operation == "resume" else _require_real_issuance)()
        from app.smoke.scoped_activation import (
            scoped_paths, initialize_scoped_trial, issue_scoped_trial, compose_scoped_trial,
        )
        if args.operation == "initialize":
            from scripts.bounded_real_llm_trial import offline_guard
            offline_guard()
            initialize_scoped_trial()
            return 0
        paths = scoped_paths().reopen()
        # Configure before constructing Qt owners; preserve only approved isolated
        # environment values. No .env or production settings access.
        environment = paths.environment()
        os.environ.clear()
        os.environ.update(environment, QT_QPA_PLATFORM="offscreen")
        import tempfile
        tempfile.tempdir = str(paths.temp)
        if args.operation != "resume":
            from scripts.bounded_real_llm_trial import offline_guard
            offline_guard()
            issue_scoped_trial()
            return 0
        source = selected_credential_source()
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        window, *_ = compose_scoped_trial(app, source)
        try:
            window.show()
            return app.exec()
        except BaseException:
            if not window.product_composition.qt_disposed:
                window.product_composition.abort_factory()
            raise
    except Exception:
        parser.exit(2, "Scoped trial refused; Real API Not Authorized.\n")


if __name__ == "__main__":
    raise SystemExit(main())
