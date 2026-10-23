"""B1/R3の製品表示。本文・保存・終了authorityは既存ownerに残す。"""

from dataclasses import dataclass, field, replace
from functools import wraps

from PySide6.QtCore import QObject, QSignalBlocker, QTimer
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel,
                              QPushButton, QTextEdit, QVBoxLayout, QWidget, QMessageBox)
from shiboken6 import isValid

from app.services.conversation_store import StoragePhase


@dataclass(frozen=True)
class BodySnapshot:
    identity: tuple = field(repr=False)
    label: str
    text: str = field(repr=False)


@dataclass(frozen=True)
class NavigationCheckpoint:
    serial: int
    editor_revision: int
    activation: object = field(repr=False)
    coordinator_activation: object = field(repr=False)
    selection: object = field(repr=False)
    binding_observation: object
    input_observation: object
    persistence_observation: object
    storage_phase: StoragePhase
    navigation: object = field(repr=False)
    binding_identity: object


@dataclass(frozen=True)
class ProtectionSnapshot:
    bodies: tuple[BodySnapshot, ...] = field(repr=False)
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
            if isValid(self.window) and not self._notifying and (method.__name__ != "refresh"
                                         or self._last_projection != prior_projection):
                self._notifying = True
                try:
                    self.window.chat_quiescence_changed.emit()
                finally:
                    self._notifying = False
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
        self._notifying = False
        self._navigation_serial = 0
        self._checking_navigation = False
        self._rendering_body = False
        self._dialog_bodies = ()
        self._displayed_body = None
        self._display_generation = 0
        self._copying = False
        self._external_bodies = ()
        self._exporting = False
        self._export_operation = None
        # Empty Qt-native MIME factory only: it never holds user text and is
        # unrelated to the visible body widget. Avoid PySide's Python-shell
        # QMimeData teardown crash while publishing all formats atomically.
        self._mime_factory = QTextEdit(self.window)
        self._mime_factory.hide()
        self.strip = QWidget(self.window)
        row = QHBoxLayout(self.strip)
        row.setContentsMargins(0, 0, 0, 0)
        self.label = QLabel(self.strip)
        self.inspect_button = QPushButton("未保存の内容を確認・コピー", self.strip)
        self.retry_button = QPushButton("保存の再試行を続ける", self.strip)
        self.recovery_button = QPushButton("退避データの復旧", self.strip)
        row.addWidget(self.label)
        row.addWidget(self.inspect_button)
        row.addWidget(self.retry_button)
        row.addWidget(self.recovery_button)
        self.recovery_button.clicked.connect(lambda: self.product.emergency.show_recovery())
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
            for revision, text, original in p.editor.protected_values():
                # An accepted receipt may leave the same raw value in the
                # widget after clear return loss. Do not label it unaccepted.
                target = f"{original[1]} / {original[2]}" if original is not None else "会話未選択"
                bodies.append(BodySnapshot(("editor", revision),
                    f"入力欄の本文（編集 {revision if revision is not None else '終了開始時'}・元の会話: {target}）", text))
            for intent in p.admission.protected_inputs():
                selection = intent.selection
                target = (f"{selection.conversation.character_id} / {selection.conversation.conversation_id.value}"
                          if selection is not None else "会話未選択")
                accepted = intent.receipt is not None and intent.receipt.accepted is not None
                kind = "受理済み・保存前の入力" if accepted else "未受理の下書き"
                bodies.append(BodySnapshot(("input", intent), f"{kind}（元の会話: {target}）",
                                           intent.submission.user_text))
            for body in p.core.retained_bodies():
                target = f"{body.ticket.character_id} / {body.ticket.conversation_id.value}"
                bodies.append(BodySnapshot(("user", body.ticket),
                    f"あなたの入力（保存待ち・元の会話: {target}）", body.user_text))
                if body.assistant_text is not None:
                    bodies.append(BodySnapshot(("assistant", body.ticket),
                        f"返信（保存待ち・元の会話: {target}）", body.assistant_text))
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
            emergency = getattr(self.product, "emergency", None)
            if emergency is not None:
                emergency.capture()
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
            if emergency is not None and snapshot.needs_attention:
                message += " " + emergency.message
            self.label.setText(message)
            self.retry_button.setVisible(snapshot.retry_pending)
            recovery = emergency is not None and bool(emergency.recovery or emergency.scan_issues)
            if recovery and not snapshot.needs_attention and not closing:
                self.label.setText("退避データの復旧確認が必要です。原文の確認・コピー・書出しを利用できます。")
            self.recovery_button.setVisible(recovery)
            self.strip.setVisible(snapshot.needs_attention or closing or recovery)
            if self.dialog is not None and isValid(self.dialog) and self.dialog.isVisible():
                self._render_dialog(snapshot, closing)
        finally:
            self._refreshing = False

    @_action
    def request_close(self):
        if self.close is None:
            return
        self.product.emergency.capture(urgent=True)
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

    def _navigation_state(self):
        p = self.product
        startup = getattr(self.window, "persistent_startup", None)
        return NavigationCheckpoint(self._navigation_serial, p.editor.current_revision,
                self.window.chat_activation, self.window.activation_coordinator.current,
                p.binding.selection, p.binding.observe(), p.admission.observe(), p.core.observe(),
                p.store.phase, getattr(startup, "_navigation", None), p.binding.navigation_identity)

    def navigation_checkpoint(self):
        """A read-only checkpoint, revalidated AFTER synchronous notification.

        Reentrant attempts invalidate the outer intent without recursively
        opening dialogs or queuing an eventual navigation.
        """
        self._navigation_serial += 1
        if self._checking_navigation:
            return None
        self._checking_navigation = True
        try:
            state = self._navigation_state()
            if self.allow_navigation() and self.navigation_current(state):
                return state
        except Exception:
            self._show_dialog("navigation")
        finally:
            self._checking_navigation = False
        return None

    def navigation_current(self, state, *, after_clear=False, activation=None):
        if state is None or self.close is not None and self.close.is_closing:
            return False
        snapshot = self.snapshot()
        try:
            current = self._navigation_state()
            # Binding/Input generations legitimately change during our clear.
            # Its callbacks still cannot change editor, activation or intent,
            # create new blockers, or install a different binding.
            if after_clear:
                expected_activation = ((current.activation is activation and current.coordinator_activation is activation)
                    if activation is not None else (current.activation is state.activation
                                                    and current.coordinator_activation is state.coordinator_activation))
                own_clear = state.binding_identity is not None and current.binding_identity == state.binding_identity
                unchanged = (current.serial == state.serial and current.editor_revision == state.editor_revision
                             and current.storage_phase is state.storage_phase
                             and expected_activation and current.selection is None and own_clear)
            else:
                unchanged = current == state
        except Exception:
            unchanged = False
        if snapshot.needs_attention:
            self._show_dialog("navigation")
            return False
        if not unchanged:
            self.window.statusBar().showMessage("操作中に入力または会話が変わりました。切替を中止しました。")
        return unchanged

    @_action
    def inspect(self):
        self._show_dialog("inspect")

    @_action
    def inspect_external(self, bodies):
        self._external_bodies = bodies
        self._show_dialog("recovery")

    def _show_dialog(self, mode):
        if self.dialog is None:
            self.dialog = QDialog(self.window)
            self.dialog.setWindowTitle("未保存の内容")
            self.dialog.resize(660, 460)
            layout = QVBoxLayout(self.dialog)
            self.detail = QLabel(self.dialog)
            self.detail.setWordWrap(True)
            self.body_choice = QComboBox(self.dialog)
            self.body_view = QTextEdit(self.dialog)
            self.body_view.setReadOnly(True)
            self.copy_status = QLabel(self.dialog)
            self.copy_status.setWordWrap(True)
            layout.addWidget(self.detail)
            layout.addWidget(self.body_choice)
            layout.addWidget(self.body_view)
            layout.addWidget(self.copy_status)
            row = QHBoxLayout()
            close_row = QHBoxLayout()
            self.copy_button = QPushButton("選択中の本文をそのままコピー", self.dialog)
            self.export_button = QPushButton("選択中の原文を別ファイルへ書出し", self.dialog)
            self.backup_retry_button = QPushButton("自動退避を再試行", self.dialog)
            self.save_retry_button = QPushButton("保存の再試行を続ける", self.dialog)
            self.begin_close_button = QPushButton("保存・終了処理を進める", self.dialog)
            self.continue_button = QPushButton("このまま会話を続ける", self.dialog)
            self.save_draft_button = QPushButton("選択中の下書きを保存して解決", self.dialog)
            self.withdraw_draft_button = QPushButton("選択中の下書きを取り下げる", self.dialog)
            for button in (self.copy_button, self.export_button, self.save_retry_button, self.backup_retry_button):
                button.setAutoDefault(False)
                row.addWidget(button)
            self.begin_close_button.setAutoDefault(False)
            self.continue_button.setDefault(True)
            close_row.addWidget(self.begin_close_button)
            close_row.addWidget(self.continue_button)
            layout.addLayout(row)
            draft_row = QHBoxLayout()
            for button in (self.save_draft_button, self.withdraw_draft_button):
                button.setAutoDefault(False)
                draft_row.addWidget(button)
            layout.addLayout(draft_row)
            layout.addLayout(close_row)
            self.save_draft_button.clicked.connect(lambda: self.settle_displayed_draft("save"))
            self.withdraw_draft_button.clicked.connect(lambda: self.settle_displayed_draft("withdraw"))
            self.copy_button.clicked.connect(self.copy_displayed)
            self.export_button.clicked.connect(self.export_displayed)
            self.backup_retry_button.clicked.connect(self.product.emergency.retry)
            self.body_choice.currentIndexChanged.connect(self._select_body)
            self.save_retry_button.clicked.connect(self.retry)
            self.begin_close_button.clicked.connect(self.begin_close)
            self.continue_button.clicked.connect(self.dialog.reject)
            self.dialog.finished.connect(self._invalidate_display)
        # Duplicate close/navigation never creates a second dialog or queued
        # navigation. Closing the dialog never latches shutdown or discards data.
        self._dialog_mode = mode
        self._invalidate_display()
        self._render_dialog(self.snapshot(), self.close is not None and self.close.is_closing)
        self.dialog.show()  # no exec(), wait, nested Qt loop or write on GUI
        self.dialog.raise_()

    def _render_dialog(self, snapshot, closing):
        detail = snapshot.message
        emergency = getattr(self.product, "emergency", None)
        if self._dialog_mode == "recovery":
            snapshot = replace(snapshot, bodies=self._external_bodies)
            detail = "退避した原文です。元の会話へ自動書戻し・再送はしません。DB照合は「退避データの復旧」から利用できます。"
        elif emergency is not None and snapshot.needs_attention:
            detail += "\n" + emergency.message
        if closing:
            detail += "\n終了処理は開始済みです。会話の再開はできません。本文の確認・コピーは利用できます。"
        elif self._dialog_mode == "navigation":
            detail += "\n本文を保持して画面切替を止めました。保存完了後にもう一度選択してください。"
        elif self._dialog_mode == "close":
            detail += "\n会話を続けると入力と作業状態を保持します。終了処理を開始すると、会話の再開はできません。"
        if snapshot.needs_attention:
            detail += "\n未保存内容の問題が解消するまで終了できません。コピーしても保存・破棄の完了にはなりません。"
            detail += "\nOS強制終了・停電・突然の停止では警告を表示できない場合があります。検証済み退避までの本文を復旧対象とし、100%の復元は保証されません。"
        self.detail.setText(detail)
        if not self._rendering_body and snapshot.bodies:
            previous = self._displayed_body
            index = next((i for i, body in enumerate(snapshot.bodies)
                          if previous is not None and body.identity == previous.identity), 0)
            if snapshot.bodies != self._dialog_bodies:
                with QSignalBlocker(self.body_choice):
                    self._dialog_bodies = snapshot.bodies
                    self.body_choice.clear()
                    self.body_choice.addItems([body.label for body in snapshot.bodies])
                    self.body_choice.setCurrentIndex(index)
            if self._displayed_body != snapshot.bodies[index]:
                self._select_body(index)
        # Empty owner projection preserves the explicit inspection snapshot,
        # never granting disposition/exit authority to this UI copy.
        self.body_choice.setVisible(len(self._dialog_bodies) > 1)
        self.copy_button.setEnabled(self._displayed_body is not None and not self._rendering_body)
        self.export_button.setEnabled(self._displayed_body is not None and not self._rendering_body and not self._exporting)
        self.backup_retry_button.setVisible(emergency is not None and emergency.status == "failed")
        self.save_retry_button.setVisible(snapshot.retry_pending)
        body = self._displayed_body
        selected = self._draft_selection(body)
        draft = (self._dialog_mode != "recovery" and selected is not None
                 and self.product.editor.can_settle(*selected[:2], input_draft=selected[2]))
        self.save_draft_button.setEnabled(draft and not self._rendering_body)
        self.withdraw_draft_button.setEnabled(draft and not self._rendering_body)
        self.begin_close_button.setVisible(self._dialog_mode == "close" and not closing)
        self.continue_button.setText("確認を閉じる" if closing or self._dialog_mode == "inspect"
                                     else "このまま会話を続ける")

    @_action
    def settle_displayed_draft(self, action):
        body = self._displayed_body
        selected = self._draft_selection(body)
        if (self._rendering_body or self._dialog_mode == "recovery" or body is None
                or selected is None or action not in ("save", "withdraw")):
            return False
        editor = self.product.editor
        generation = self._display_generation
        token = editor.begin_settlement(*selected[:2], action, input_draft=selected[2])
        if token is None:
            return False
        queued = False
        try:
            if action == "withdraw":
                answer = QMessageBox.question(self.dialog, "下書きの取下げ確認",
                    body.label + "\n表示中の未送信下書きだけを取り下げます。通常DBには保存しません。別の下書きと既存の退避記録は保持します。",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
                if (answer != QMessageBox.StandardButton.Yes or generation != self._display_generation
                        or self._displayed_body != body):
                    return False
                applied = editor.complete_settlement(token)
                self.copy_status.setText("表示中の下書きを取り下げました。" if applied else "入力または会話が変わりました。本文は保持しています。")
                return applied
            destination, _filter = QFileDialog.getSaveFileName(self.dialog,
                "下書きの正式保存: " + body.label + "（新規ファイル・通常DB保存とは別）", "", "Text (*.txt)")
            if (not destination or generation != self._display_generation or self._displayed_body != body):
                return False
            def complete(success, receipt):
                applied = False
                try:
                    if success:
                        applied = editor.complete_settlement(token, receipt)
                finally:
                    editor.cancel_settlement(token)
                if isValid(self.copy_status):
                    self.copy_status.setText("下書きのUTF-8保存・読戻しを確認し、選択したファイルへ保管責任を移しました。通常DB保存ではありません。"
                        if applied else "保存または対象の一致を確認できません。本文の保存責任は保持しています。")
            queued = self.product.emergency.export(destination, body, complete)
            return queued
        except Exception:
            self.copy_status.setText("操作を完了できません。残る本文の保存責任は保持しています。")
            return False
        finally:
            if not queued:
                editor.cancel_settlement(token)

    @staticmethod
    def _draft_selection(body):
        if body is not None and body.identity[0] == "editor":
            return body.identity[1], body.text, None
        if body is not None and body.identity[0] == "input":
            intent = body.identity[1]
            return intent.submission.input_revision, body.text, intent
        return None

    @_action
    def _select_body(self, index):
        if self._rendering_body or not 0 <= index < len(self._dialog_bodies):
            return
        body = self._dialog_bodies[index]
        if self._displayed_body == body:
            return  # Qt plain-text normalization is never our change detector
        self._rendering_body = True
        self._invalidate_display()
        self.copy_button.setEnabled(False)
        try:
            if self._displayed_body is None or self._displayed_body.text != body.text:
                self.body_view.setPlainText(body.text)
            self._displayed_body = body  # only after the rendering callback returns
            self.copy_status.clear()
        finally:
            self._rendering_body = False
            self.copy_button.setEnabled(self._displayed_body is not None)

    def _invalidate_display(self, *_args):
        self._display_generation += 1
        if self.dialog is not None and isValid(self.copy_status):
            self.copy_status.clear()

    @_action
    def copy_displayed(self):
        if self._rendering_body or self._copying or self._displayed_body is None:
            return
        # Freeze the exact displayed owner snapshot before clipboard callbacks.
        body = self._displayed_body
        self._copying = True
        try:
            exact = body.text.encode("utf-8")
            mime = self._mime_factory.createMimeDataFromSelection()
            mime.formats()  # materialize the factory's empty fragment, then remove it
            mime.clear()
            mime.setText(body.text)
            mime.setData("application/x-puella-body-utf8", exact)
            clipboard = QApplication.clipboard()
            clipboard.setMimeData(mime)
            received = clipboard.mimeData()
            if (received is None or bytes(received.data("application/x-puella-body-utf8")) != exact):
                self.copy_status.setText("原文のコピーを確認できません。もう一度操作してください。")
                return
            self.copy_status.setText(f"{body.label}をコピーしました。貼り付け先によって改行が変わる場合があります。")
        except Exception:
            # Raw editor text may be invalid UTF-8; never print its exception.
            self.copy_status.setText("本文をコピーできませんでした。本文は保持しています。")
        finally:
            self._copying = False

    @_action
    def export_displayed(self):
        if self._rendering_body or self._exporting or self._displayed_body is None:
            return
        body = self._displayed_body  # freeze before nested native file dialog
        generation = self._display_generation
        operation = object()
        self._export_operation = operation
        self._exporting = True
        def complete(success, _result):
            # A redelivered completion cannot release or label a newer operation.
            if self._export_operation is not operation:
                return
            current = self._displayed_body
            if (success is not None and not self._detached and not self._rendering_body
                    and generation == self._display_generation and current is not None
                    and (current.identity, current.text) == (body.identity, body.text)
                    and isValid(self.copy_status)):
                self.copy_status.setText("UTF-8原文の書出しと読戻しを確認しました。通常DBへの保存完了とは異なります。"
                    if success else "書出しを確認できません。本文は保持しています。別の保存先・新しいファイル名を選んでください。")
            if isValid(self.export_button):
                self.export_button.setEnabled(current is not None and not self._rendering_body)
            self._exporting = False
            self._export_operation = None
        try:
            destination, _filter = QFileDialog.getSaveFileName(self.dialog, "原文の書出し（新しいファイル名）", "", "Text (*.txt)")
            if not destination:
                complete(None, None)
                return
            if not self.product.emergency.export(destination, body, complete):
                complete(False, None)
        except Exception:
            complete(False, None)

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
            self.product.emergency.capture(urgent=True)
            self._dialog_mode = "closing"
            self._request_cleanup()
            self.refresh()

    def detach(self):
        self._detached = True
        self._timer.stop()
