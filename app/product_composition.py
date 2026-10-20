"""Opt-in製品graphのQt寿命owner。全barrierの後だけnative resourceを回収する。"""

from threading import get_ident

from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QObject, QTimer
from PySide6.QtWidgets import QInputDialog
from shiboken6 import isValid

from app.models.conversation import ConversationId


class ProductComposition(QObject):
    def __init__(self, app, window=None, tts=None, player=None, *, store=None, startup_required=False):
        super().__init__(app)
        self.app, self.window, self.tts, self.player = app, window, tts, player
        self.persistence = window.persistence_product if window is not None else None
        self.store = store
        self.building = window is None
        self.startup_required = startup_required
        self.startup = None
        self.window_ready = self.startup_ready = self.bound_ready = False
        self._construction_objects = []
        self._runtime_ready = set()
        self._factory_failed = False
        self._abort_loop = None
        self.close = self.sessions = self.orchestrator = None
        self._thread_id = get_ident()
        self._disposing = False
        self._detached = False
        self.qt_disposed = False
        self._targets = ()
        self._deletion_started = []
        self.callback_frames = int(self.building)
        self._selecting_conversation = False

    def retain_native(self, native):
        if not any(owned is native for owned in self._construction_objects):
            self._construction_objects.append(native)

    def request_schema_upgrade(self, request):
        if self.building or self._disposing or self._detached:
            raise RuntimeError("product is not available for maintenance")
        return self.persistence.request_schema_upgrade(request)

    def construct(self, factory, *args, role=None, **kwargs):
        """Retain QObject before __init__, including constructor return loss."""
        if isinstance(factory, type) and issubclass(factory, QObject):
            native = factory.__new__(factory)
            self.retain_native(native)
            if role is not None:
                setattr(self, role, native)
            factory.__init__(native, *args, **kwargs)
        else:
            native = factory(*args, **kwargs)
            self.retain_native(native)
            if role is not None:
                setattr(self, role, native)
        if role in ("tts", "player"):
            self._runtime_ready.add(role)
        return native

    def retain_runtime(self, role, native):
        setattr(self, role, native)
        self.retain_native(native)
        self._runtime_ready.add(role)

    def finish_factory(self):
        if self._factory_failed:
            raise RuntimeError("failed product construction cannot be handed off")
        self.persistence.emergency.start()
        self.building = False
        try:
            self.window._refresh_chat_panel_state()
        finally:
            self.callback_frames = 0

    def abort_factory(self):
        """Finish physical cleanup on GUI, then let the caller re-raise its error.

        The nested loop dispatches Qt progress; it never joins Storage on GUI.
        An unresolved duty keeps custody and the loop open, without a timeout.
        """
        if self._factory_failed:
            return
        self._factory_failed = True
        loop = self._abort_loop = QEventLoop(self.app)
        if self.bound_ready and self.window_ready and (not self.startup_required or self.startup_ready):
            self.close._factory_failure_complete = loop.quit
            self.callback_frames = 0  # all failed constructor frames have unwound
            self.close.request_close()
            timer = QTimer(self.app)
            timer.setInterval(25)
            def progress():
                if self.persistence is not None:
                    self.persistence.close_settings_workers()
                    self.persistence.emergency.advance()
            timer.timeout.connect(progress)
            timer.start()
            if not self.qt_disposed:
                loop.exec()
            timer.stop()
            self._delete(timer)
        else:
            self._abort_partial(loop)
        self._delete(loop)

    def _abort_partial(self, loop):
        from app.services.persistence_shutdown import (_CloseJob, PersistenceShutdownParticipant,
            launch_store_close, retry_store_close)
        from PySide6.QtCore import QProcess

        # No user/provider admission or initial file scan starts before handoff.
        # Stop partial GUI timers before dispatching the cleanup-only event loop.
        for native in self._construction_objects:
            if isValid(native):
                for timer in native.findChildren(QTimer):
                    timer.stop()
        product = self.persistence
        if product is not None:
            product.close_settings_workers()
            participant = getattr(product, "shutdown", None)
            if participant is not None:
                participant.latch_shutdown()
        jobs = {}
        store = self.store
        if store is not None:
            participant = getattr(product, "shutdown", None)
            jobs = participant._jobs if participant is not None else jobs
            job = jobs.setdefault(store, _CloseJob(store))
        timer = QTimer(self.app)
        timer.setInterval(25)
        driving = False

        def custody_ready():
            if product is not None:
                if not product.settings_physically_closed:
                    return False
                emergency = getattr(product, "emergency", None)
                if emergency is not None and not emergency.settled:
                    return False
                editor = getattr(product, "editor", None)
                if editor is not None and not editor.settled:
                    return False
                core = getattr(product, "core", None)
                if core is not None:
                    observation = core.observe()
                    if (observation.unresolved_logical_tickets or observation.pending_physical_work
                            or observation.pending_handoffs or observation.pending_private_retention):
                        return False
            for role, owner in (("tts", self.tts), ("player", self.player)):
                if owner is not None and isValid(owner):
                    ready = role in self._runtime_ready or getattr(owner, "_factory_initialized", False)
                    if ready and not owner.is_quiescent():
                        return False
                    if any(p.state() != QProcess.ProcessState.NotRunning for p in owner.findChildren(QProcess)):
                        return False
            return store is None or (job.physically_returned and job.call.succeeded and store.observe().physically_closed)

        def progress():
            nonlocal driving
            if driving:
                return
            driving = True
            try:
                if product is not None:
                    product.close_settings_workers()
                    if not product.settings_physically_closed:
                        return
                    editor = getattr(product, "editor", None)
                    if editor is not None:
                        editor.latch_shutdown()
                        if not editor.settled:
                            return  # protected bodies are never a rollback permission
                    emergency = getattr(product, "emergency", None)
                    if emergency is not None:
                        emergency.advance()
                        if not emergency.settled:
                            return
                for role, owner in (("tts", self.tts), ("player", self.player)):
                    if owner is None or not isValid(owner):
                        continue
                    ready = role in self._runtime_ready or getattr(owner, "_factory_initialized", False)
                    if ready:
                        owner.shutdown()
                        if not owner.is_quiescent():
                            return
                    elif any(p.state() != QProcess.ProcessState.NotRunning for p in owner.findChildren(QProcess)):
                        return
                if store is not None:
                    def launch(job):
                        launch_store_close(job, PersistenceShutdownParticipant._run_close)
                    if job.thread is None:
                        launch(job)
                    if job.physically_returned and not job.call.succeeded:
                        job.published = True
                        retry_store_close(job, launch)
                    if not job.physically_returned or not job.call.succeeded or not store.observe().physically_closed:
                        return
                    if not store.dispose_qt_resources():
                        return
                # Constructor-held native references survive GC until all workers
                # returned. Delete only on their GUI owner, checking actual validity.
                for native in reversed(self._construction_objects):
                    if not custody_ready():
                        return
                    if isValid(native):
                        if native.thread() != self.app.thread():
                            raise RuntimeError("construction native owner thread changed")
                        partial_runtime = any(native is owner and role not in self._runtime_ready
                            and not getattr(owner, "_factory_initialized", False)
                            for role, owner in (("tts", self.tts), ("player", self.player)))
                        if partial_runtime:
                            native.deleteLater()
                            QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)
                        else:
                            self._delete(native)
                    if isValid(native):
                        return
                    if not custody_ready():
                        return
                self.qt_disposed = True
                self.callback_frames = 0
                self._delete(self)
                loop.quit()
            except Exception:
                pass  # retain exact duties; retry cleanup, never replace caller error
            finally:
                driving = False
        timer.timeout.connect(progress)
        timer.start()
        progress()
        if not self.qt_disposed:
            loop.exec()
        timer.stop()
        self._delete(timer)

    def bind(self, close, sessions, orchestrator):
        self.close, self.sessions, self.orchestrator = close, sessions, orchestrator
        self.persistence.ux.bind_close(close)
        # Strong references survive close(), cyclic GC and lost notifications.
        window = self.window
        self._targets = (window,)
        self._control_targets = (orchestrator, sessions, self.tts, self.player,
                                 window.activation_coordinator, close)
        action = window.menuBar().addAction("保存する会話を選択…")
        action.triggered.connect(self._select_conversation)
        self._selection_action = action
        self.bound_ready = True

    def _select_conversation(self):
        if self.building or self._selecting_conversation:
            return
        self._selecting_conversation = True
        self.callback_frames += 1
        try:
            self._select_conversation_in_frame()
        finally:
            try:
                if isValid(self.window):
                    self.window.chat_quiescence_changed.emit()
                    startup = getattr(self.window, "persistent_startup", None)
                    if startup is not None:
                        startup.reconcile_navigation()  # includes modal rejection and final callbacks
            finally:
                self.callback_frames -= 1
                self._selecting_conversation = False

    def _select_conversation_in_frame(self):
        window = self.window
        activation = window.chat_activation
        if self.close.is_closing or activation is None:
            return
        checkpoint = self.persistence.ux.navigation_checkpoint()
        if checkpoint is None:
            return
        value, accepted = QInputDialog.getText(window, "保存する会話", "Conversation ID")
        if not accepted:
            return
        # Modal callbacks may have changed Character authority while open.
        if window.chat_activation is not activation or self.close.is_closing:
            return
        if not self.persistence.ux.navigation_current(checkpoint):
            return
        try:
            startup = getattr(window, "persistent_startup", None)
            if startup is not None:
                from app.services.user_settings import ConversationRef
                startup.open_saved(ConversationRef(startup.store.store_id,
                    activation.plan.character_id, ConversationId(value)))
            else:
                window.open_conversation(ConversationId(value), character_id=activation.plan.character_id)
        except (TypeError, ValueError):
            window.statusBar().showMessage("会話を選択できません。入力は保持されています。")

    @staticmethod
    def _delete(native):
        dispose = getattr(native, "dispose_qt_resources", None)
        if callable(dispose):
            return dispose()
        if isValid(native):
            native.deleteLater()
            # Dispatch ONLY this object's DeferredDelete, after physical duties
            # settled. Do not pump unrelated callbacks or force worker teardown.
            QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)
        return not isValid(native)

    def _dispose_native(self, native, still_ready):
        started = any(owned is native for owned in self._deletion_started)
        if not isValid(native):
            if not started:
                raise RuntimeError("Qt lifetime evidence unavailable")
            return still_ready()
        if not still_ready():
            return False
        if not started:
            self._deletion_started.append(native)  # exact duty before fallible call/return
        try:
            self._delete(native)
        except Exception:
            pass  # exact native validity, never caller outcome, proves disposal
        if isValid(native):
            raise RuntimeError("Qt owner disposal remains")
        return still_ready()

    def finalize_qt(self, still_ready):
        if get_ident() != self._thread_id:
            raise RuntimeError("product cleanup requires the Qt owner thread")
        if self._disposing:
            return False
        if self.qt_disposed:
            return still_ready()
        self._disposing = True
        try:
            if not still_ready():
                return False
            for store in self.persistence.core.storage_owners():
                if not still_ready() or not store.dispose_qt_resources():
                    return False
                if not still_ready():
                    return False
            # Storage's native destroyed callbacks can introduce late protected
            # bodies. Keep the same file/UX owner alive through that boundary;
            # a revoked close never restarts the physically closed Storage.
            if not self._detached:
                startup = getattr(self.window, "persistent_startup", None)
                if startup is not None:
                    startup.detach()
                if not still_ready():
                    return False
                self.persistence.detach()
                self._selection_action.triggered.disconnect(self._select_conversation)
                self._detached = True
            if not still_ready():
                return False
            for native in self._targets:
                if not self._dispose_native(native, still_ready):
                    return False
            # aboutToQuit cannot revoke Qt's event-loop exit. All control duties
            # therefore belong to this retryable pre-quit frame, including the
            # native driver/root. Their retained Python records survive return loss.
            for native in (*self._control_targets, self):
                if not self._dispose_native(native, still_ready):
                    return False
            self.qt_disposed = True
            return True
        finally:
            self._disposing = False
