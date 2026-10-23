"""実 Qt editor と canonical Input receipt の接続。送信policyはInput ownerに残す。"""

from __future__ import annotations

from threading import get_ident
from dataclasses import dataclass, field
from hashlib import sha256

from PySide6.QtCore import QObject, QTimer
from shiboken6 import isValid

from app.models.chat_submission import ChatSubmission
from app.services.input_admission import InputDisposition


@dataclass(eq=False)
class DraftSettlement:
    revision: int | None
    text: str = field(repr=False)
    action: str
    checkpoint: tuple = field(repr=False)
    draft: object = field(repr=False)
    editor_values: tuple = field(repr=False)
    applied: bool = False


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
        self._shutdown_revision = None
        self._settlement = None
        self.last_submit_status = ("idle", None)
        self._late_shutdown_values = []
        self._next_id = 1
        self._protection_target = None
        self._protection_targets = {}
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self.recover_acknowledgements)
        self.panel.message_input.textChanged.connect(self._edited)
        self.panel.install_persistence_editor(self.submit)
        self.panel.submission_refused.connect(self._ui_refused)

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
        if (self._settlement is not None and not self._settlement.applied
                and self._settlement.editor_values):
            token = self._settlement
            value = (token.revision, token.text)
            if current != token.text and value not in self._late_shutdown_values:
                self._late_shutdown_values.append(value)
        if not self._closed and self._settlement is None:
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
                and self._settlement is None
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
            self._shutdown_revision = self._revision
            self._protection_targets[None] = self._protection_target

    def _settlement_checkpoint(self):
        return (self.protected_values(), self.panel.input_revision, self.panel.message_input.text(),
                self._closed, self._shutdown_revision, self.window.chat_activation, self.admission.binding.selection,
                self.admission.draft, self._intent,
                self.admission._canonical_intent(self.admission.draft) if self.admission.draft is not None else None)

    def can_settle(self, revision, text, *, input_draft=None):
        self._thread()
        if (self._detached or self._settlement is not None or self._active or self._acking
                or self._pending or self.admission._operating or not text):
            return False
        if input_draft is not None:
            return (self.admission.can_withdraw_draft(input_draft)
                    and input_draft.submission.input_revision == revision
                    and input_draft.submission.user_text == text)
        if (revision, text) not in self.retained_values():
            return False
        actual = self._shutdown_revision if revision is None else revision
        intents = (*self.admission.protected_inputs(), self._intent)
        return not any(i is not None and i.submission.input_revision == actual
                       and (i.receipt is None or i.receipt.disposition in
                            (InputDisposition.ACCEPTED, InputDisposition.IN_PROGRESS)) for i in intents)

    def begin_settlement(self, revision, text, action, *, input_draft=None):
        """Reserve before native dialogs/callbacks; only a displayed UNSENT value."""
        if action not in ("save", "withdraw") or not self.can_settle(revision, text, input_draft=input_draft):
            return None
        actual = self._shutdown_revision if revision is None else revision
        target = self._protection_targets.get(revision)
        if input_draft is not None:
            selection = input_draft.selection
            target = ((selection.store_id, selection.conversation.character_id,
                       selection.conversation.conversation_id.value) if selection is not None else None)
        # Only exact aliases of the selected value share the user's disposition.
        # An unrelated Input draft or frozen editor value keeps its own custody.
        draft = self.admission.draft
        if draft is not None:
            selection = draft.selection
            draft_target = ((selection.store_id, selection.conversation.character_id,
                             selection.conversation.conversation_id.value) if selection is not None else None)
            if (draft.submission.input_revision != actual or draft.submission.user_text != text
                    or draft_target != target):
                draft = None
            elif not self.admission.can_withdraw_draft(draft):
                return None
        editor_values = tuple((r, t) for r, t, original in self.protected_values()
            if t == text and original == target
            and (r == actual or r is None and self._shutdown_revision == actual))
        token = DraftSettlement(revision, text, action, self._settlement_checkpoint(), draft, editor_values)
        self._settlement = token
        self._notify()
        return token

    def cancel_settlement(self, token):
        self._thread()
        if self._settlement is token:
            self._settlement = None
            self._notify()

    def complete_settlement(self, token, receipt=None):
        """Formal file custody or exact explicit withdrawal, never a backup/DB shortcut."""
        self._thread()
        if token is not self._settlement:
            return False  # duplicate/stale callback cannot affect a new operation
        if token.applied:
            return True
        if token.action == "save":
            from app.services.emergency_files import DraftExportReceipt
            raw = token.text.encode("utf-8")
            if (type(receipt) is not DraftExportReceipt or receipt.size != len(raw)
                    or receipt.digest != sha256(raw).hexdigest()):
                return False
        if (self._active or self._acking or self._pending or self.admission._operating
                or self._settlement_checkpoint() != token.checkpoint):
            return False
        if token.draft is not None and not self.admission.withdraw_draft(token.draft):
            return False
        # Commit exact consent/custody before callback-capable native clear.
        # New reentrant text is a separate obligation, including during AppClose.
        token.applied = True
        actual = self._shutdown_revision if token.revision is None else token.revision
        self._late_shutdown_values = [(r, t) for r, t in self._late_shutdown_values
                                     if (r, t) not in token.editor_values]
        native_custody = (actual, token.text) in token.editor_values
        try:
            if (native_custody and self._revision == actual and self._text == token.text
                    and self.panel.input_revision == actual and self.panel.message_input.text() == token.text):
                self.panel.message_input.clear()
        finally:
            if ((None, token.text) in token.editor_values
                    and self._shutdown_revision == actual and self._shutdown_text == token.text):
                self._shutdown_text = None
            self._settlement = None
            self._notify()
        return True

    def _submit_status(self, disposition, reason, message):
        self.last_submit_status = (disposition, reason)
        try:
            self.window.statusBar().showMessage(message)
        except Exception:
            pass  # presentation failure never changes input custody/admission

    def _ui_refused(self):
        self._thread()
        reason = "closed" if self._closed else "ui_not_ready"
        self._submit_status("rejected", reason, "現在の画面・起動・終了状態では送信を受け付けていません。入力は保持しています。")

    def submit(self):
        self._thread()
        if self._closed:
            self._submit_status("rejected", "closed", "終了処理中のため送信できません。入力は保持しています。")
            return
        if self._settlement is not None:
            self._submit_status("rejected", "draft_settlement", "下書きの保存・取下げ処理中です。入力は保持しています。")
            return
        if getattr(getattr(self.window, "product_composition", None), "building", False):
            self._submit_status("rejected", "building", "起動準備中のため送信できません。入力は保持しています。")
            return
        product = getattr(self.window, "persistence_product", None)
        emergency = getattr(product, "emergency", None)
        if emergency is not None:
            emergency.advance()  # collect a returned scan without blocking GUI
            if not emergency.recovery_ready and self.admission.binding.selection is not None:
                self._submit_status("rejected", "recovery", "退避データの検出・復旧確認が必要です。入力は保持しています。")
                return
        startup = getattr(self.window, "persistent_startup", None)
        if startup is not None and not startup.sending_ready:
            self._submit_status("rejected", "startup", "会話の準備が完了していません。入力は保持しています。")
            return  # loading/error gate retains raw editor and its revision
        view = startup.capture_send_view() if startup is not None else None
        if self._active or self._acking:
            return  # outer action retains its exact intent; new text remains in editor
        self._active = True
        self._submit_status("in_progress", None, "入力の受付を確認しています。")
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
                    if self._intent is intent and not self._closed:
                        self.last_submit_status = (receipt.disposition.value,
                            receipt.reason.value if receipt.reason is not None else None)
                    if receipt.reason is not None and receipt.reason.value in {r.value for r in CapacityReason}:
                        self.window.show_capacity_rejection(CapacityReason(receipt.reason.value))
                    else:
                        reason = receipt.reason.value if receipt.reason is not None else None
                        message = {"invalid": "空白だけの入力は送信できません。", "oversize": "入力が上限を超えています。",
                                   "closed": "送信受付は閉じています。", "stale": "入力時の会話が変わりました。",
                                   "not_ready": "会話・Provider・認可条件が送信可能な状態ではありません。"}.get(reason,
                                   "先行処理の保存完了を待っています。送信には明示操作が必要です。")
                        if self._intent is intent and not self._closed:
                            self._submit_status(receipt.disposition.value, reason, message + " 入力は保持しています。")
                    self._pending.remove(captured)
                    continue
                try:
                    if self._intent is intent and not self._closed:
                        self._submit_status("accepted", None, "入力を受け付けました。応答・保存の完了を待っています。")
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
