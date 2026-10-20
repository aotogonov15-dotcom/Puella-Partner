"""実 Qt editor と canonical Input receipt の接続。送信policyはInput ownerに残す。"""

from __future__ import annotations

from threading import get_ident

from PySide6.QtCore import QObject, QTimer
from shiboken6 import isValid

from app.models.chat_submission import ChatSubmission
from app.services.input_admission import InputDisposition


class PersistenceEditor(QObject):
    def __init__(self, window, admission, *, parent=None):
        super().__init__(parent)
        self.window, self.panel, self.admission = window, window.chat_panel, admission
        self._thread_id = get_ident()
        self._intent = None
        self._pending = []
        self._active = False
        self._acking = False
        self._closed = False
        self._detached = False
        self._text = self.panel.message_input.text()
        self._revision = self.panel.input_revision
        self._shutdown_text = None
        self._late_shutdown_values = []
        self._next_id = 1
        self._protection_target = None
        self._protection_targets = {}
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self.recover_acknowledgements)
        self.panel.message_input.textChanged.connect(self._edited)
        self.panel.install_persistence_editor(self.submit)

    def _thread(self):
        if get_ident() != self._thread_id:
            raise RuntimeError("product editor must run on its owner thread")

    def _notify(self):
        product = getattr(self.window, "persistence_product", None)
        emergency = getattr(product, "emergency", None)
        if emergency is not None:
            emergency.capture()
        if isValid(self.window):
            self.window._refresh_chat_panel_state()
            self.window.chat_quiescence_changed.emit()

    def _edited(self, _text):
        self._thread()
        # Nested textChanged can make its payload stale. Read the real widget.
        current = self.panel.message_input.text()
        draft = self.admission.draft
        if current and (not self._text or draft is not None):
            selection = draft.selection if draft is not None else self.admission.binding.selection
            self._protection_target = ((selection.store_id, selection.conversation.character_id,
                selection.conversation.conversation_id.value) if selection is not None else None)
        self._text = current
        self._revision = self.panel.input_revision
        if not self._closed:
            self._protection_targets.clear()
        if current:
            self._protection_targets[self._revision] = self._protection_target
        if self._closed and self._text:
            value = (self._revision, self._text)
            if not self._late_shutdown_values or self._late_shutdown_values[-1] != value:
                self._late_shutdown_values.append(value)
        self._intent = None
        draft = self.admission.draft
        if not self._closed and draft is not None:
            # Editing an existing draft stays pinned to its ORIGINAL target.
            # This never promotes it after predecessor storage completion.
            self._intent = self._capture(draft.activation, draft.selection)
            self.admission.submit(self._intent, draft_only=True)
        self._notify()

    def _capture(self, activation, selection):
        submission = ChatSubmission(self._next_id, self._text, self._revision)
        self._next_id += 1
        return self.admission.capture(submission, activation, selection)

    @property
    def settled(self):
        # Even invalid, oversize, UNBOUND or never-submitted text is owned here.
        return (self._closed and not self._text and not self._shutdown_text
                and not self._late_shutdown_values
                and not self._pending and not self._active and not self._acking)

    def retained_values(self):
        """Recovery-only reads. Closed revisions remain owned after native clear."""
        self._thread()
        values = [(self._revision, self._text)] if self._text else []
        if self._shutdown_text:
            values.append((None, self._shutdown_text))
        values.extend(self._late_shutdown_values)
        return tuple(dict.fromkeys(values))

    def protected_values(self):
        """Original inert target per revision; never retarget retained text."""
        return tuple((revision, text, self._protection_targets.get(revision))
                     for revision, text in self.retained_values())

    def abandon_recovered(self, core, record):
        self._thread()
        source = core.recovery_source(record)
        if source is None or source["kind"] not in ("editor", "input") or record["disposition"]["state"] != "ABANDONED":
            return False
        revision = source["request"]["revision"]
        target = self._protection_targets.get(revision)
        expected = tuple(source["target"][n] for n in ("store", "character", "conversation")) if source["target"] is not None else None
        # A newly typed value, nested clear callback, or another target survives.
        if (self._closed or self._active or self._acking or self._pending
                or self.panel.input_revision != revision or self._revision != revision
                or self._text != source["user"] or self.panel.message_input.text() != source["user"] or target != expected):
            return True  # this older source has no current native custody
        self.panel.message_input.clear()
        return True

    @property
    def current_revision(self):
        self._thread()
        return self._revision

    def latch_shutdown(self):
        self._thread()
        if not self._closed:
            self._closed = True
            self._shutdown_text = self._text
            self._protection_targets[None] = self._protection_target

    def submit(self):
        self._thread()
        if self._closed or getattr(getattr(self.window, "product_composition", None), "building", False):
            return
        product = getattr(self.window, "persistence_product", None)
        emergency = getattr(product, "emergency", None)
        if emergency is not None:
            emergency.advance()  # collect a returned scan without blocking GUI
            if not emergency.recovery_ready and self.admission.binding.selection is not None:
                self.window.statusBar().showMessage("退避データの検出・復旧確認が必要です。入力は保持しています。")
                return
        startup = getattr(self.window, "persistent_startup", None)
        if startup is not None and not startup.sending_ready:
            return  # loading/error gate retains raw editor and its revision
        view = startup.capture_send_view() if startup is not None else None
        if self._active:
            return  # outer action retains its exact intent; new text remains in editor
        self._active = True
        try:
            intent = self._intent
            if intent is None:
                intent = self._capture(self.window.chat_activation, self.admission.binding.selection)
            else:
                while intent.resubmission is not None:
                    intent = intent.resubmission
                if intent.receipt is not None and intent.receipt.disposition is InputDisposition.DRAFT:
                    if startup is not None and not startup.send_view_current(view):
                        return
                    self._intent = intent
                    if intent not in self._pending:
                        self._pending.append(intent)
                    # The owner reserves the retry before callbacks / return loss.
                    try:
                        self.admission.resubmit_draft(intent)
                    finally:
                        while intent.resubmission is not None:
                            intent = intent.resubmission
                    return
                if intent.receipt is not None and intent.receipt.disposition is InputDisposition.REJECTED:
                    if intent.selection is None and self.admission.draft is None:
                        # No accepted target exists for an unselected rejection.
                        # Only this explicit new send captures the now-live target.
                        intent = self._capture(self.window.chat_activation, self.admission.binding.selection)
                    else:
                        intent = self.admission.capture(intent.submission, intent.activation, intent.selection)
            if startup is not None and not startup.send_view_current(view):
                return
            self._intent = intent  # ownership precedes fallible submit/caller return
            if intent not in self._pending:
                self._pending.append(intent)
            self.admission.submit(intent)
        except Exception:
            # A fallible caller return is not rejection evidence. Qt signal
            # dispatch must not print raw exceptions; canonical intent survives.
            pass
        finally:
            # Recover only canonical acceptance/ack, never submit from progress.
            current = self._intent
            if current is not None:
                while current.resubmission is not None:
                    current = current.resubmission
                self._intent = current
                if current not in self._pending:
                    self._pending.append(current)
            self._active = False
            self.recover_acknowledgements()
            self._notify()

    def recover_acknowledgements(self):
        self._thread()
        if self._acking or self._active:
            return
        self._acking = True
        try:
            for captured in tuple(self._pending):
                intent = captured
                while intent.resubmission is not None:
                    intent = intent.resubmission
                receipt = intent.receipt
                if receipt is None or receipt.disposition is InputDisposition.IN_PROGRESS:
                    continue
                if receipt.disposition is not InputDisposition.ACCEPTED:
                    from app.models.model_capacity import CapacityReason
                    if receipt.reason is not None and receipt.reason.value in {r.value for r in CapacityReason}:
                        self.window.show_capacity_rejection(CapacityReason(receipt.reason.value))
                    self._pending.remove(captured)
                    continue
                try:
                    try:
                        self.admission.acknowledge(receipt)
                    except Exception:
                        pass  # retained exact custody, never exception type, decides
                    if not self.admission.acknowledged(receipt):
                        continue
                    # Ack is ownership transfer, not permission to clear a newer
                    # value or a value captured in another Conversation/activation.
                    if (not self._closed and self._intent is intent
                            and self.window.chat_activation is intent.activation
                            and self.admission.binding.selection is intent.selection
                            and self.panel.input_revision == intent.submission.input_revision
                            and self.panel.message_input.text() == intent.submission.user_text):
                        self.panel.message_input.clear()
                    self._pending.remove(captured)
                except Exception:
                    pass  # same receipt and native revision recover return loss
        finally:
            self._acking = False
            if self._pending:
                self._timer.start()
            else:
                self._timer.stop()
            self._notify()

    def detach(self):
        self._thread()
        if not self.settled:
            raise RuntimeError("editor ownership remains")
        if self._detached:
            return
        self._timer.stop()
        # Keep the read-only CLOSED editor monitor through QWidget.destroyed
        # callbacks. Native QObject destruction disconnects it automatically;
        # disconnecting earlier could lose a last reentrant programmatic value.
        self.panel._persistence_submit = None
        self._intent = None
        self._detached = True
