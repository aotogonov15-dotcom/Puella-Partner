"""明示opt-inの製品接続。authority、保存、retry、semantic policyは既存ownerが持つ。"""

from pathlib import Path

from PySide6.QtCore import QObject

from app.services.assistant_speech_pipeline import VoiceSnapshot
from app.services.input_admission import InputAdmissionOwner
from app.services.persistence_chat_bridge import PersistenceChatBridge
from app.services.persistence_chat_execution import PersistenceChatExecutionAdapter
from app.services.persistence_editor import PersistenceEditor
from app.services.persistence_shutdown import PersistenceShutdownParticipant, PersistenceShutdownRegistration
from app.services.turn_persistence import TurnPersistenceOwner


class ProductPersistence(QObject):
    def __init__(self, window):
        super().__init__(window)
        self._settings_workers = {}
        self.window = window
        self.binding = window.conversation_binding
        self.store = self.binding.store
        self.core = TurnPersistenceOwner(self.store)
        self.adapter = PersistenceChatExecutionAdapter(
            self.core, self.binding.registry, window._chat_service, window._thread_pool,
            provider_entry_gate=window._provider_entry_gate,
        )
        self.admission = InputAdmissionOwner(self.binding, self.adapter)
        self.editor = PersistenceEditor(window, self.admission, parent=self)
        self.bridge = PersistenceChatBridge(
            self.admission, window.chat_panel, speech=window.speech_pipeline,
            voice_for_request=self.voice_for_request, parent=self,
        )
        self.bridge.progressed.connect(window._refresh_chat_panel_state)
        self.shutdown = PersistenceShutdownParticipant([
            PersistenceShutdownRegistration(self.core, self.adapter, self.admission, self.bridge)
        ], parent=self)
        self._detached = False
        self._store_handoff = None
        self._maintenance = None
        self._maintenance_admitting = False
        from app.services.unsaved_data_ux import UnsavedDataUX
        self.ux = UnsavedDataUX(self)
        from app.services.emergency_backup import EmergencyBackup
        composition = getattr(window, "product_composition", None)
        self.emergency = EmergencyBackup(self, automatic_start=composition is None or not composition.building)

    def prepare_settings_worker(self, store, ini_path):
        """Publish exact custody before constructor, guard registration or launch."""
        from app.services.user_settings import SettingsWorker
        entry = self._settings_workers.get(store)
        if entry is None:
            worker = SettingsWorker.__new__(SettingsWorker)
            entry = dict(worker=worker, initialized=False, failed=False)
            entry["guard"] = lambda: worker.physically_closed
            self._settings_workers[store] = entry
            try:
                SettingsWorker.__init__(worker, ini_path=ini_path, store=store, autostart=False)
                entry["initialized"] = True
            except BaseException:
                entry["failed"] = True
                worker.close()
                raise
        if entry["failed"]:
            raise RuntimeError("settings construction failed; exact custody retained")
        guard = entry["guard"]
        existing = self.shutdown._storage_close_guards.get(store)
        if existing is not guard:
            if existing is not None:
                raise RuntimeError("settings close guard changed")
            try:
                self.shutdown.register_storage_close_guard(store, guard)
            except BaseException:
                entry["worker"].close()
                raise
        return entry["worker"]

    def close_settings_workers(self):
        for entry in tuple(getattr(self, "_settings_workers", {}).values()):
            entry["worker"].close()

    def request_schema_upgrade(self, request):
        """Explicit isolated maintenance, using existing close and Store owners."""
        if self._maintenance_admitting:
            raise RuntimeError("maintenance admission reentered")
        self._maintenance_admitting = True
        try:
            return self._request_schema_upgrade(request)
        finally:
            self._maintenance_admitting = False

    def _check_maintenance_duties(self, *, settled=False):
        from app.services.emergency_backup import collect_entries
        observation = self.core.observe()
        if (observation.unresolved_logical_tickets or observation.pending_physical_work
                or observation.pending_handoffs or observation.pending_private_retention
                or observation.retry_or_reconciliation_pending or self.adapter.observe_shutdown().progress_pending
                or self.admission.protected_inputs() or collect_entries(self)
                or not self.emergency.recovery_ready or self.emergency._observation_failed
                or not self.emergency.maintenance_quiescent
                or settled and not self.emergency.settled):
            raise RuntimeError("live/held/recovery/file duties remain")
        if self.binding.registry._requests:
            raise RuntimeError("live exact request remains")
        startup = getattr(self.window, "persistent_startup", None)
        if startup is not None and startup._jobs:
            raise RuntimeError("Startup jobs remain")

    def _request_schema_upgrade(self, request):
        from app.services.conversation_store import StoragePhase
        from app.services.persistence_shutdown import _CloseJob
        request.validate()
        if self._maintenance is not None or self.shutdown.observe().shutdown_started:
            raise RuntimeError("maintenance/shutdown already pending")
        if self.store.phase not in (StoragePhase.UPGRADE_REQUIRED, StoragePhase.FAILED):
            raise RuntimeError("source is not waiting for maintenance")
        self._check_maintenance_duties(settled=True)
        if (str(self.store.storage_location) != request.database
                or self.store.store_id is not None and self.store.store_id != request.store_id):
            raise ValueError("maintenance source mismatch")
        self.binding.clear(expected=self.binding.navigation_identity)
        self._check_maintenance_duties(settled=True)
        job = self.shutdown._jobs.setdefault(self.store, _CloseJob(self.store))
        self._maintenance = dict(request=request, source=self.store, close=job, replacement=None, done=False)
        self.close_settings_workers()
        self.shutdown._launch_close(job)
        return self._maintenance

    def advance_schema_maintenance(self):
        from app.services.conversation_store import ConversationStore
        pending = self._maintenance
        if pending is None or pending["done"]:
            return
        closing = self.shutdown.observe().shutdown_started
        replacement = pending["replacement"]
        if replacement is None:
            job = pending["close"]
            self.shutdown._settle_close(job)
            self.shutdown._retry_failed_close(job)
            if not job.physically_returned or not pending["source"].observe().physically_closed or not self.settings_physically_closed:
                return
            if closing:
                pending["done"] = True
                return
            try:
                self._check_maintenance_duties()
            except (RuntimeError, ValueError):
                pending["blocked"] = pending["done"] = True
                return
            source = pending["source"]
            replacement = ConversationStore(app_root=source._app_root, unrelated_app_data=source._unrelated,
                                            _test_hook=source._hook)
            pending["replacement"] = replacement
            self.core._stores.add(replacement)  # custody before launch/return loss
            replacement.prepare_qt_resources()
            pending["future"] = replacement.start_maintenance(pending["request"],
                file_session=self.emergency.maintenance_file_session)
        future = pending.get("future", replacement._start_future)
        if not future.done():
            return
        if closing or not future.result().ready:
            pending["done"] = True
            return
        self.replace_closed_store(replacement)
        pending["done"] = True

    @property
    def settings_physically_closed(self):
        return all(entry["worker"].physically_closed for entry in getattr(self, "_settings_workers", {}).values())

    @staticmethod
    def voice_for_request(request):
        voice = request.activation.plan.voice_profile
        if voice is None:
            return None
        reference = voice.neutral.reference_audio
        if not reference.is_absolute():
            reference = Path(__file__).resolve().parents[2] / reference
        return VoiceSnapshot.create(reference, voice.neutral.effective_settings())

    def latch_shutdown(self):
        for store in self.core.storage_owners():
            store.defer_maintenance()
        self.editor.latch_shutdown()
        self.bridge.latch_shutdown()

    def replace_closed_store(self, replacement):
        """GUI-only session handoff; old duties remain in core's store set."""
        from app.services.conversation_store import StoragePhase
        pending = self._store_handoff
        if pending is not None and pending["replacement"] is replacement and pending["done"]:
            return
        if pending is not None and pending["replacement"] is not replacement and not pending["done"]:
            raise RuntimeError("another Store handoff remains")
        original = self.store if pending is None or pending["replacement"] is not replacement else pending["original"]
        if self.shutdown.observe().shutdown_started or not original.observe().physically_closed:
            raise RuntimeError("old Store ownership has not returned")
        startup = getattr(self.window, "persistent_startup", None)
        settings = (startup.settings_worker if pending is None or pending["replacement"] is not replacement else pending["old_settings"]) if startup is not None else None
        if startup is not None and (not settings.physically_closed or startup._jobs):
            raise RuntimeError("old Settings duties remain")
        if pending is None or pending["replacement"] is not replacement:
            pending = dict(original=original, replacement=replacement, old_settings=settings,
                new_settings=None, done=False)
            self._store_handoff = pending
        # Keep the same pending record across constructor/guard return loss.
        with self.core._lock:
            self.core._stores.add(replacement)
        if startup is not None and pending["new_settings"] is None:
            pending["new_settings"] = self.prepare_settings_worker(replacement, settings.ini_path)
        expected = self.binding.navigation_identity
        self.binding.clear(expected=expected)
        with self.binding._lock, self.core._lock:
            if self.binding._shutdown or self.core._shutdown:
                raise RuntimeError("session replacement after shutdown")
            self.core._stores.add(replacement)
            self.core._store = replacement
            self.binding._store = replacement
            self.store = replacement
        if startup is not None:
            startup.store = replacement
            startup.settings_worker = pending["new_settings"]
            worker = startup.settings_worker
            startup._start = replacement._start_future
            startup._start_result = None
            startup._ready = False
            startup._view_confirmation = None
            maintenance_resume = self._maintenance is not None and self._maintenance["replacement"] is replacement
            startup._routed = not maintenance_resume
            startup._generation += 1
            startup._navigation = None
            if maintenance_resume:
                # The v1 failure never passed the initial title/admission gate.
                # Resume through the ordinary Startup route with fresh Settings;
                # selecting a page here would leave _entry_pending latched.
                startup._entry_pending = True
                startup._title_pending = False
                startup.settings = None
            else:
                startup.character_selection()
            if not worker._start_attempted:
                try:
                    worker.start()
                except Exception:
                    startup._fail("アプリ設定の実行を開始できません。既存workerを保持して安全な終了を待ちます。")
            if maintenance_resume and not any(job.kind == "load" for job in startup._jobs):
                startup._settings_job("load")
        pending["done"] = True

    def detach(self):
        if self._detached:
            return
        if not self.shutdown.observe().settled or not self.editor.settled or not self.emergency.settled:
            raise RuntimeError("product ownership remains")
        self.editor.detach()
        self.emergency.detach()
        self.ux.detach()
        self.window.chat_panel.set_submission_owner_capture(None)
        try:
            self.window.chat_panel.message_submitted.disconnect(self.window._on_owned_message_submitted)
        except (RuntimeError, TypeError):
            pass  # native deletion also disconnects this closed legacy delegate
        self.window._conversation_load_timer.stop()
        self.bridge.use_shutdown_progress()
        self.bridge._voice = None
        self.adapter._on_terminal = None
        self._detached = True
