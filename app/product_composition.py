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
        self.callback_frames = 0

    def bind(self, close, sessions, orchestrator):
        self.close, self.sessions, self.orchestrator = close, sessions, orchestrator
        # Strong references survive close(), cyclic GC and lost notifications.
        window = self.window
        self._targets = (window,)
        self._control_targets = (orchestrator, sessions, self.tts, self.player,
                                 window.activation_coordinator, close)
        self.app.aboutToQuit.connect(self._dispose_control_owners)
        action = window.menuBar().addAction("保存する会話を選択…")
        action.triggered.connect(self._select_conversation)
        self._selection_action = action

    def _select_conversation(self):
        self.callback_frames += 1
        try:
            self._select_conversation_in_frame()
        finally:
            self.callback_frames -= 1
            if isValid(self.window):
                self.window.chat_quiescence_changed.emit()

    def _select_conversation_in_frame(self):
        window = self.window
        activation = window.chat_activation
        if self.close.is_closing or activation is None:
            return
        value, accepted = QInputDialog.getText(window, "保存する会話", "Conversation ID")
        if not accepted:
            return
        # Modal callbacks may have changed Character authority while open.
        if window.chat_activation is not activation or self.close.is_closing:
            return
        try:
            window.open_conversation(ConversationId(value), character_id=activation.plan.character_id)
        except (TypeError, ValueError):
            window.statusBar().showMessage("会話を選択できません。入力は保持されています。")

    @staticmethod
    def _delete(native):
        if isValid(native):
            native.deleteLater()
            # Dispatch ONLY this object's DeferredDelete, after physical duties
            # settled. Do not pump unrelated callbacks or force worker teardown.
            QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)
        return not isValid(native)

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
            if not self._detached:
                self.persistence.detach()
                self._selection_action.triggered.disconnect(self._select_conversation)
                self._detached = True
            for store in self.persistence.core.storage_owners():
                if not still_ready() or not store.dispose_qt_resources():
                    return False
                if not still_ready():
                    return False
            for native in self._targets:
                if not still_ready():
                    return False
                if not self._delete(native):
                    return False
                # Pure Python owner observations survive native destruction;
                # destruction callbacks must not bypass the final barrier.
                if not still_ready():
                    return False
            self.qt_disposed = True
            return True
        finally:
            self._disposing = False

    def _dispose_control_owners(self):
        # aboutToQuit runs while the owner event loop still exists. Runtime
        # objects were already verified destroyed before quit was authorized.
        if not self.qt_disposed:
            return
        self.app.aboutToQuit.disconnect(self.close.on_about_to_quit)
        self.app.aboutToQuit.disconnect(self._dispose_control_owners)
        self.close._finalize_qt = None
        for native in self._control_targets:
            self._delete(native)
        self._delete(self)
