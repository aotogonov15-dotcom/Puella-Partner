"""B1/R3の製品表示。本文・保存・終了authorityは既存ownerに残す。"""

from dataclasses import dataclass, field
from functools import wraps

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import (QApplication, QDialog, QHBoxLayout, QLabel,
                              QPushButton, QTextEdit, QVBoxLayout, QWidget)
from shiboken6 import isValid

from app.services.conversation_store import StoragePhase


@dataclass(frozen=True)
class ProtectionSnapshot:
    bodies: tuple[str, ...] = field(repr=False)
    unknown: bool = False
    failed: bool = False
    retry_pending: bool = False
    unavailable: bool = False
    outstanding: bool = False

    @property
    def needs_attention(self):
        return bool(self.bodies or self.outstanding or self.unavailable)

    @property
    def message(self):
        if self.unavailable or self.unknown:
            return "保存結果を確認できません。本文を保持しています。"
        if self.retry_pending:
            return "まだ保存されていない内容があります。安全な保存再試行を待っています。"
        if self.failed:
            return "保存を完了できませんでした。本文を保持しています。"
        if self.needs_attention:
            return "まだ保存されていない内容があります。"
        return "未保存の内容はありません。"


def _action(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        prior_projection = self._last_projection
        self.callback_frames += 1
        try:
            return method(self, *args, **kwargs)
        finally:
            self.callback_frames -= 1
            if isValid(self.window) and (method.__name__ != "refresh"
                                         or self._last_projection != prior_projection):
                self.window.chat_quiescence_changed.emit()
    return run


class UnsavedDataUX(QObject):
    """Nonmodal preflight/recovery projection, never a second persistence owner.

    Cancel precedes shutdown latching. Once AppClose has latched, it cannot be
    reopened. Navigation with unresolved bodies is conservatively refused;
    lower-level Binding primitives keep their original exact-target contract.
    """

    def __init__(self, product):
        super().__init__(product)
        self.product, self.window = product, product.window
        self.close = None
        self.callback_frames = 0
        self.dialog = None
        self._dialog_mode = "inspect"
        self._refreshing = False
        self._detached = False
        self._storage_was_ready = product.store.phase is StoragePhase.READY
        self._incident_started = False
        self._last_projection = None
        self.strip = QWidget(self.window)
        row = QHBoxLayout(self.strip)
        row.setContentsMargins(0, 0, 0, 0)
        self.label = QLabel(self.strip)
        self.inspect_button = QPushButton("未保存の内容を確認・コピー", self.strip)
        self.retry_button = QPushButton("保存の再試行を続ける", self.strip)
        row.addWidget(self.label)
        row.addWidget(self.inspect_button)
        row.addWidget(self.retry_button)
        self.window.statusBar().addPermanentWidget(self.strip, 1)
        self.inspect_button.clicked.connect(self.inspect)
        self.retry_button.clicked.connect(self.retry)
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self.refresh()

    def bind_close(self, close):
        self.close = close

    def snapshot(self):
        p = self.product
        bodies = []
        unknown = failed = retry = outstanding = False
        try:
            for revision, text in p.editor.retained_values():
                # An accepted receipt may leave the same raw value in the
                # widget after clear return loss. Do not label it unaccepted.
                bodies.append(f"入力欄の本文（編集 {revision if revision is not None else '終了開始時'}）\n{text}")
            for intent in p.admission.protected_inputs():
                selection = intent.selection
                target = (f"{selection.conversation.character_id} / {selection.conversation.conversation_id.value}"
                          if selection is not None else "会話未選択")
                accepted = intent.receipt is not None and intent.receipt.accepted is not None
                kind = "受理済み・保存前の入力" if accepted else "未受理の下書き"
                bodies.append(f"{kind}（元の会話: {target}）\n{intent.submission.user_text}")
            for body in p.core.retained_bodies():
                target = f"{body.ticket.character_id} / {body.ticket.conversation_id.value}"
                value = f"保存待ちの会話（元の会話: {target}）\nあなた:\n{body.user_text}"
                if body.assistant_text is not None:
                    value += f"\n返信（表示と保存完了は別です）:\n{body.assistant_text}"
                bodies.append(value)
                unknown |= body.result_unknown
                failed |= body.save_failed
                retry |= body.retry_pending
            observation = p.core.observe()
            inputs = p.admission.observe()
            outstanding = bool(observation.unresolved_logical_tickets
                               or inputs.pending_preparations or inputs.pending_private_retention)
            # An expired deadline alone grants no retry. Storage must still
            # admit writes; the core revalidates typed evidence on every drive.
            retry &= p.store.observe().write_admission_open and not unknown
        except Exception:
            return ProtectionSnapshot(tuple(bodies), unavailable=True, outstanding=True)
        return ProtectionSnapshot(tuple(bodies), unknown, failed, retry, outstanding=outstanding)

    @_action
    def refresh(self):
        if self._detached or self._refreshing or not isValid(self.window):
            return
        self._refreshing = True
        try:
            snapshot = self.snapshot()
            phase = self.product.store.phase
            if phase is StoragePhase.READY:
                self._storage_was_ready = True
            elif (phase in (StoragePhase.FAILED, StoragePhase.INSPECTION)
                  and self._storage_was_ready and snapshot.needs_attention
                  and not self._incident_started and self.close is not None):
                # Storage incident settlement must not wait for a user choice.
                # Direct AppClose retains every logical/physical/body duty.
                self._request_cleanup()
                self._incident_started = self.close.is_closing
            closing = self.close is not None and self.close.is_closing
            # Read-only display polling is not persistence progress. Stable
            # BLOCKED must keep the existing owner's retry/backoff scheduling.
            self._last_projection = (len(snapshot.bodies), snapshot.unknown, snapshot.failed,
                                     snapshot.retry_pending, snapshot.unavailable, snapshot.outstanding, closing)
            message = snapshot.message
            if closing:
                message = ("終了処理中です。未保存の内容があるため、終了できません。"
                           if snapshot.needs_attention else "保存と処理の終了を待っています。")
                if snapshot.unknown or snapshot.unavailable:
                    message += " 保存結果を確認できません。"
            self.label.setText(message)
            self.retry_button.setVisible(snapshot.retry_pending)
            self.strip.setVisible(snapshot.needs_attention or closing)
            if self.dialog is not None and isValid(self.dialog) and self.dialog.isVisible():
                self._render_dialog(snapshot, closing)
        finally:
            self._refreshing = False

    @_action
    def request_close(self):
        if self.close is None:
            return
        if self.close.is_closing:
            self._request_cleanup()
            self._show_dialog("closing")
        elif self.snapshot().needs_attention:
            self._show_dialog("close")
        else:
            self._request_cleanup()

    def _request_cleanup(self):
        try:
            self.close.request_close()
        except Exception:
            pass  # canonical AppClose duties survive a lost caller return

    @_action
    def allow_navigation(self):
        if self.close is not None and self.close.is_closing:
            self._show_dialog("closing")
            return False
        if self.snapshot().needs_attention:
            self._show_dialog("navigation")
            return False
        return True

    @_action
    def inspect(self):
        self._show_dialog("inspect")

    def _show_dialog(self, mode):
        if self.dialog is None:
            self.dialog = QDialog(self.window)
            self.dialog.setWindowTitle("未保存の内容")
            self.dialog.resize(660, 460)
            layout = QVBoxLayout(self.dialog)
            self.detail = QLabel(self.dialog)
            self.detail.setWordWrap(True)
            self.body_view = QTextEdit(self.dialog)
            self.body_view.setReadOnly(True)
            layout.addWidget(self.detail)
            layout.addWidget(self.body_view)
            row = QHBoxLayout()
            close_row = QHBoxLayout()
            self.copy_button = QPushButton("表示中の本文をコピー", self.dialog)
            self.save_retry_button = QPushButton("保存の再試行を続ける", self.dialog)
            self.begin_close_button = QPushButton("保存・終了処理を進める", self.dialog)
            self.continue_button = QPushButton("このまま会話を続ける", self.dialog)
            for button in (self.copy_button, self.save_retry_button):
                button.setAutoDefault(False)
                row.addWidget(button)
            self.begin_close_button.setAutoDefault(False)
            self.continue_button.setDefault(True)
            close_row.addWidget(self.begin_close_button)
            close_row.addWidget(self.continue_button)
            layout.addLayout(row)
            layout.addLayout(close_row)
            self.copy_button.clicked.connect(self.copy_displayed)
            self.save_retry_button.clicked.connect(self.retry)
            self.begin_close_button.clicked.connect(self.begin_close)
            self.continue_button.clicked.connect(self.dialog.reject)
        # Duplicate close/navigation never creates a second dialog or queued
        # navigation. Closing the dialog never latches shutdown or discards data.
        self._dialog_mode = mode
        self._render_dialog(self.snapshot(), self.close is not None and self.close.is_closing)
        self.dialog.show()  # no exec(), wait, nested Qt loop or write on GUI
        self.dialog.raise_()

    def _render_dialog(self, snapshot, closing):
        detail = snapshot.message
        if closing:
            detail += "\n終了処理は開始済みです。会話の再開はできません。本文の確認・コピーは利用できます。"
        elif self._dialog_mode == "navigation":
            detail += "\n本文を保持して画面切替を止めました。保存完了後にもう一度選択してください。"
        elif self._dialog_mode == "close":
            detail += "\n会話を続けると入力と作業状態を保持します。終了処理を開始すると、会話の再開はできません。"
        if snapshot.needs_attention:
            detail += "\n未保存内容の問題が解消するまで終了できません。コピーしても保存・破棄の完了にはなりません。"
            detail += "\nこのアプリを強制終了した場合や再起動後の本文復旧は保証されません。"
        self.detail.setText(detail)
        text = "\n\n".join(snapshot.bodies)
        # Keep an explicit inspection copy stable while its canonical owner
        # completes/retire; this UI copy is never a persistence/exit obligation.
        if text and text != self.body_view.toPlainText():
            self.body_view.setPlainText(text)
        self.copy_button.setEnabled(bool(self.body_view.toPlainText()))
        self.save_retry_button.setVisible(snapshot.retry_pending)
        self.begin_close_button.setVisible(self._dialog_mode == "close" and not closing)
        self.continue_button.setText("確認を閉じる" if closing or self._dialog_mode == "inspect"
                                     else "このまま会話を続ける")

    @_action
    def copy_displayed(self):
        # User explicitly copies the visible private text; no logging/export.
        QApplication.clipboard().setText(self.body_view.toPlainText())

    @_action
    def retry(self):
        if not self.snapshot().retry_pending:
            self.refresh()
            return
        # Drive the sole existing owner, preserving 100/500ms, <=2 retries,
        # typed noncommit/physical predicates and UNKNOWN veto. No resubmit.
        try:
            if self.close is not None and self.close.is_closing:
                self._request_cleanup()
            else:
                self.product.bridge.advance()
        except Exception:
            pass
        self.refresh()

    @_action
    def begin_close(self):
        if self.close is not None:
            self._dialog_mode = "closing"
            self._request_cleanup()
            self.refresh()

    def detach(self):
        self._detached = True
        self._timer.stop()
