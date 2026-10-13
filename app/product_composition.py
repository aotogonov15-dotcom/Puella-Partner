"""Opt-in製品graphのQt寿命owner。全barrierの後だけnative resourceを回収する。"""

from threading import get_ident

from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtWidgets import QInputDialog
from shiboken6 import isValid

from app.models.conversation import ConversationId


class ProductComposition(QObject):
    def __init__(self, app, window, tts, player):
        super().__init__(app)
        self.app, self.window, self.tts, self.player = app, window, tts, player
        self.persistence = window.persistence_product
        self.close = self.sessions = self.orchestrator = None
        self._thread_id = get_ident()
        self._disposing = False
        self._detached = False
        self.qt_disposed = False
        self._targets = ()
        self._deletion_started = []
        self.callback_frames = 0
        self._selecting_conversation = False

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

    def _select_conversation(self):
        if self._selecting_conversation:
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
