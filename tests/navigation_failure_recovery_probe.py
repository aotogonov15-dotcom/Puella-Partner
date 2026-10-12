"""実Qt/SQLiteでFAILEDの明示復帰と、jobのないWAITの排除を検証する。"""

import sys
from pathlib import Path
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

from PySide6.QtCore import QSettings

from navigation_state_consistency_probe import BODY, SECOND, run
from app.services.conversation_store import StoragePhase


class Failure:
    def __init__(self, mode):
        self.mode, self.closed, self.reactivated = mode, False, False
        self.entered, self.gate = Event(), Event()
        self.calls, self.retried, self.failed = 0, False, False

    def bind(self, window, store, out, release):
        self.window, self.store, self.out, self.release = window, store, out, release
        self.s, self.p = window.persistent_startup, window.persistence_product

    def install(self, original):
        self.expected = original
        s, mode = self.s, self.mode
        if mode == "remember_native_fail":
            bad = s.settings_worker.ini_path.parent / "directory-instead-of-ini"
            bad.mkdir()
            native = s.settings_worker._native
            def failing_native():
                if not self.failed:
                    self.failed = True
                    settings = QSettings(str(bad), QSettings.Format.IniFormat)
                    settings.sync()
                    assert settings.status() == QSettings.Status.AccessError
                    self.out["real_access_error"] = True
                    return settings
                return native()
            s.settings_worker._native = failing_native
        elif mode in ("remember_submit_fail", "remember_submit_return_loss", "remember_no_future"):
            submit = s.settings_worker.submit
            if mode == "remember_submit_return_loss":
                update = s.settings_worker._update
                def blocked_update(operation, args, authority):
                    if operation == "remember" and not self.entered.is_set():
                        self.entered.set()
                        assert self.gate.wait(12)
                    return update(operation, args, authority)
                s.settings_worker._update = blocked_update
            def failing_submit(operation, *args):
                if operation == "remember":
                    self.calls += 1
                if operation == "remember" and not self.failed:
                    self.failed = True
                    if mode == "remember_submit_return_loss":
                        self.lost_future = submit(operation, *args)
                        raise RuntimeError("synthetic accepted-settings caller return loss")
                    if mode == "remember_no_future":
                        return None
                    raise RuntimeError("synthetic settings pre-admission failure")
                return submit(operation, *args)
            s.settings_worker.submit = failing_submit
        elif mode == "remember_no_job":
            settings_job = s._settings_job
            def missing(kind, *args):
                if kind == "remember" and not self.failed:
                    self.failed = True
                    return SimpleNamespace(future=None)
                return settings_job(kind, *args)
            s._settings_job = missing
        elif mode.startswith("remember_"):
            update = s.settings_worker._update
            def failing_update(operation, args, authority):
                if operation == "remember":
                    self.calls += 1
                    if not self.failed:
                        self.failed = True
                        if mode == "remember_stale_failure":
                            self.entered.set()
                            assert self.gate.wait(12)
                        if mode == "remember_return_loss":
                            update(operation, args, authority)
                            self.out["native_publication_completed"] = True
                        raise RuntimeError("synthetic transient settings failure")
                return update(operation, args, authority)
            s.settings_worker._update = failing_update
        elif mode == "history_preparation_fail":
            prepare = self.store.prepare_product_read
            def failing_prepare(*args, **kwargs):
                if not self.failed:
                    self.failed = True
                    raise RuntimeError("synthetic display read preparation failure")
                return prepare(*args, **kwargs)
            self.store.prepare_product_read = failing_prepare
        elif mode == "history_no_job":
            read_job = s._read_job
            def missing(kind, *args):
                if kind == "history" and not self.failed:
                    self.failed = True
                    return
                return read_job(kind, *args)
            s._read_job = missing
        else:
            import app.services.conversation_store as storage
            product_read = storage._product_read
            def invalid(*args, **kwargs):
                result = product_read(*args, **kwargs)
                self.calls += 1
                if not self.failed:
                    self.failed = True
                    if mode == "history_stale_failure":
                        self.entered.set()
                        assert self.gate.wait(12)
                    if mode == "history_invalid_type":
                        return None
                    fields = {"read_id": "0" * 32}
                    if mode == "history_invalid_store":
                        fields = {"store_id": "0" * 32}
                    elif mode == "history_invalid_session":
                        fields = {"owner_session_id": "0" * 32}
                    elif mode == "history_invalid_revision":
                        fields = {"revision": None}
                    elif mode == "history_invalid_target":
                        fields = {"conversation_id": SECOND}
                    return replace(result, metadata=replace(result.metadata, **fields))
                return result
            storage._product_read = invalid

    def advance(self):
        s, mode = self.s, self.mode
        if mode.endswith("stale_failure"):
            if self.entered.is_set() and not self.out.get("stale_rebound"):
                self.out["stale_rebound"] = True
                self.expected = SECOND
                self.window.open_conversation(SECOND, character_id="test")
                self.gate.set()
            if s.sending_ready and not s._jobs:
                assert self.out.get("stale_rebound") and s._navigation.recovery is None
                self.out["stale_recovery_correct"] = True
                return True
            return False
        nav = s._navigation
        # This assertion identifies the old history bug immediately; elapsed
        # time/watchdog is only process isolation, never the success condition.
        if self.failed and not s._jobs and nav.stage in ("history", "history_older", "remembering"):
            assert False, "WAIT has no tracked job after its failure/collection"
        if not self.retried:
            if not self.failed or s._jobs:
                return False
            assert not s.sending_ready
            assert nav.stage in ("read_failed", "settings_failed")
            assert nav.recovery is not None, "failure lost its exact continuation"
            assert self.window.message_input.text() == BODY
            assert self.window.message_input.isVisible()
            assert s._resume_action.isVisible() and s._resume_action.isEnabled(), "recovery action inaccessible"
            assert self.store.phase is StoragePhase.READY
            assert self.p.binding.selection is nav.selection
            self.selection_before_retry = nav.selection
            self.out["failed_stage"], self.out["visible_recovery"] = nav.stage, True
            if mode == "remember_submit_return_loss":
                if not self.entered.is_set():
                    return False
                assert not self.lost_future.done(), "accepted Settings gate was missed"
                self.out["accepted_settings_tracked_by_worker"] = True
                self.gate.set()
            revision = self.p.editor.current_revision
            if mode.endswith("retry_rebind") or mode.endswith("retry_close") or mode.endswith("retry_recursive"):
                def reenter():
                    if s._resume_action.isEnabled() or self.out.get("retry_callback"):
                        return
                    self.out["retry_callback"] = True
                    assert not s.sending_ready
                    if mode.endswith("retry_rebind"):
                        self.expected = SECOND
                        self.window.open_conversation(SECOND, character_id="test")
                    elif mode.endswith("retry_close"):
                        self.window.product_composition.close.request_close()
                        self.closed = True
                    else:
                        s.resume_conversation()
                s._resume_action.changed.connect(reenter)
            if mode == "remember_revoke":
                self.window.activation_coordinator.reactivate(
                    s.sessions.resolve_activation(s.profiles["test"]))
                self.reactivated = True
            self.retried = True  # before callback-capable explicit action
            s._resume_action.trigger()
            s.resume_conversation()  # double retry joins the reserved operation
            assert self.p.editor.current_revision == revision and self.window.message_input.text() == BODY
            self.out["explicit_retry"] = True
            if self.closed:
                assert self.calls == 1, "close reentry admitted another operation"
                return True
        return s.sending_ready and not s._jobs

    def verify_saved(self):
        assert self.failed
        if not self.mode.endswith("stale_failure"):
            assert self.out.get("explicit_retry") and self.out.get("visible_recovery")
            if not self.mode.endswith("retry_rebind") and not self.reactivated:
                assert self.p.binding.selection is self.selection_before_retry, "valid Binding was needlessly replaced"
        if self.mode not in ("remember_native_fail", "remember_submit_fail", "remember_no_job",
                            "history_preparation_fail", "history_no_job"):
            assert self.calls == 2, "duplicate retry or missing result recovery"
        if self.mode == "remember_submit_return_loss":
            assert self.lost_future.done() and self.lost_future.exception() is None
        self.out["failure_recovery_verified"] = True


if __name__ == "__main__":
    mode = sys.argv[1]
    sys.exit(run("failure_" + mode, Path(sys.argv[2]), failure=Failure(mode)))
