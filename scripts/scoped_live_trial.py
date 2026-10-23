"""Source-pinned real trial entry, sealed and unavailable in this preparation."""

import argparse
import os
import time


def _await_registration_cleanup(caller):
    """Keep this same caller/frame alive until its existing custody is settled.

    UNKNOWN is never retried, released again, or reported as a normal exit.
    The standalone initializer has no Qt graph yet. No additional resource owner
    or persistent recovery state is created by this observation-only barrier.
    """
    while True:
        try:
            caller.close_admission()
            if caller.observe_client_cleanup()[0] == 0:
                return
        except (KeyboardInterrupt, Exception):
            pass  # Failed/interrupted observation cannot retire this caller.
        try:
            time.sleep(0.05)
        except KeyboardInterrupt:
            continue  # Cancellation is not physical-return evidence.


def selected_credential_source():
    from app.smoke.windows_user_credential import windows_user_credential_source
    return windows_user_credential_source()  # Sealed; selecting never reads a key.


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("initialize", "issue", "resume"))
    parser.add_argument("--windows-gui", action="store_true",
                        help="Show the normal Windows GUI for an already source-authorized resume.")
    args = parser.parse_args(argv)
    if args.windows_gui and args.operation != "resume":
        parser.error("--windows-gui requires resume")
    try:
        from app.smoke.live_execution import _require_real_entry, _require_real_issuance
        (_require_real_entry if args.operation == "resume" else _require_real_issuance)(args.operation)
        from app.smoke.scoped_activation import (
            registered_scoped_paths, initialize_scoped_trial, issue_scoped_trial, compose_scoped_trial,
            scoped_runtime_guard,
        )
        scoped_runtime_guard(args.operation)  # Independently source-scoped, including resume.
        if args.operation == "initialize":
            from app.smoke.scoped_activation import scoped_registration_inputs
            from app.smoke.windows_user_credential import _read_windows_user_identity
            caller, pin, record = scoped_registration_inputs()
            try:
                initialize_scoped_trial(caller=caller, pin=pin, record=record,
                    approved_windows_user=record["windows_user_identity"],
                    observed_windows_user=_read_windows_user_identity("initialize"))
            finally:
                _await_registration_cleanup(caller)
            return 0
        paths = registered_scoped_paths(operation=args.operation).reopen()
        from app.smoke.windows_user_credential import _read_windows_user_identity
        if _read_windows_user_identity(args.operation) != paths.scope.windows_user_identity:
            from app.smoke.scoped_activation import _deny
            _deny()
        # Configure before constructing Qt owners; preserve only approved isolated
        # environment values. No .env or production settings access.
        environment = paths.environment()
        os.environ.clear()
        os.environ.update(environment, QT_QPA_PLATFORM="windows" if args.windows_gui else "offscreen")
        import tempfile
        tempfile.tempdir = str(paths.temp)
        if args.operation != "resume":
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
