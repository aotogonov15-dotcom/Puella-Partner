"""Chat history and message input panel for the desktop UI."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from PySide6.QtCore import Signal, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLineEdit,
    QLabel,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from app.models.chat_submission import ChatSubmission
from app.models.chat_presentation import ChatPresentation


@dataclass
class _ChatMessage:
    message_id: int
    speaker: str
    text: str
    provisional: bool = False
    outcome: str | None = None


class ChatPanel(QWidget):
    """A reusable chat panel that emits submitted user messages."""

    message_submitted = Signal(object, object)
    submission_refused = Signal()
    stop_requested = Signal(object)
    older_history_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.history_edit = QTextEdit()
        self.conversation_title = QLabel(self)
        self.conversation_title.setTextFormat(Qt.TextFormat.PlainText)
        self.conversation_title.setWordWrap(True)
        self.conversation_title.hide()
        self.message_input = QLineEdit()
        self.send_button = QPushButton("送信")
        self.stop_button = QPushButton("停止")
        self.stop_button.setEnabled(False)
        self._stop_dispatch_active = False
        self._stop_available = False
        self._stop_target_capture: Callable[[], object | None] | None = None
        self._is_submitting = False
        self._accepts_messages = True
        self._accepting_messages_apply_active = False
        self._accepting_messages_apply_pending = False
        self._input_revision = 0
        self._submission_owner_capture: (
            Callable[[ChatSubmission], object | None] | None
        ) = None
        self._messages: list[_ChatMessage] = []
        self._next_message_id = 1
        self._history_render_active = False
        self._history_render_pending = False
        self._bridge_selection = None
        self._bridge_messages = {}
        self._saved_pages = set()
        self.older_history_button = QPushButton("以前の履歴を読み込む", self)
        self.older_history_button.hide()
        self.older_history_button.clicked.connect(self.older_history_requested)
        self._persistence_submit: Callable[[], None] | None = None

        self._build_ui()
        self._connect_signals()

    def add_message(self, speaker: str, text: str) -> None:
        self._messages.append(
            _ChatMessage(
                message_id=self._allocate_message_id(),
                speaker=speaker,
                text=text,
            )
        )
        self._render_history()

    @property
    def bridge_render_pending(self) -> bool:
        """Model acceptance and successful native rendering are separate facts."""
        return self._history_render_pending or self._history_render_active

    def select_bridge_view(self, selection) -> bool:
        """Explicit opt-in view token; publish before callback-capable rendering."""
        if self._bridge_selection is selection:
            if self._history_render_pending:
                self._render_history()
        else:
            self._bridge_selection = selection
            self.conversation_title.clear()
            self.conversation_title.hide()
            self._bridge_messages.clear()
            self._saved_pages.clear()
            self.older_history_button.hide()
            self._messages.clear()
            self._render_history()
        return self._bridge_selection is selection and not self.bridge_render_pending

    def apply_saved_history(self, selection, page, display_name) -> bool:
        """Idempotent display projection. No request, provider or Speech event."""
        if self._bridge_selection is not selection:
            self.select_bridge_view(selection)
        if self._bridge_selection is not selection:
            return False
        key = (selection, page.metadata.read_id)
        if key not in self._saved_pages:
            messages = []
            for persisted in page.turns:
                messages.append(_ChatMessage(self._allocate_message_id(), "あなた", persisted.user_text))
                if persisted.assistant_text is not None:
                    messages.append(_ChatMessage(self._allocate_message_id(), display_name, persisted.assistant_text))
                else:
                    messages.append(_ChatMessage(self._allocate_message_id(), "状態", persisted.turn.state.value))
            self._messages[:0] = messages
            self._saved_pages.add(key)  # model acceptance precedes native render
        self.older_history_button.setVisible(page.has_older)
        self.set_conversation_title(selection, page.metadata.title)
        self._render_history()
        return self._bridge_selection is selection and not self.bridge_render_pending

    def saved_history_current(self, selection, page) -> bool:
        """Observation only: accepted model plus completed native projection."""
        return (page is not None and self._bridge_selection is selection
                and (selection, page.metadata.read_id) in self._saved_pages
                and not self.bridge_render_pending)

    def set_conversation_title(self, selection, title):
        if selection is self._bridge_selection:
            self.conversation_title.setText(title or "")
            if selection is self._bridge_selection:
                self.conversation_title.setVisible(bool(title))

    def apply_bridge_presentation(self, projection: ChatPresentation) -> bool:
        """Exact request-keyed replacement survives render/caller return loss."""
        if (type(projection) is not ChatPresentation or projection.selection is not self._bridge_selection
                or projection.request._conversation_selection is not projection.selection):
            return False
        prior = self._bridge_messages.get(projection.request)
        if prior is not None:
            previous, message = prior
            if previous.decision is not None:
                if projection.decision is not previous.decision:
                    return False  # late stream cannot overwrite terminal UI
            elif projection.decision is None and projection.preview_version < previous.preview_version:
                return False
            if previous == projection:
                if self._history_render_pending:
                    self._render_history()
                return self._bridge_selection is projection.selection and not self.bridge_render_pending
        else:
            user = _ChatMessage(self._allocate_message_id(), "あなた", projection.user_text)
            message = _ChatMessage(self._allocate_message_id(), projection.request.display_name, "")
            self._messages.extend((user, message))
        message.text = projection.text
        message.provisional = projection.decision is None
        message.outcome = (projection.decision.state.value if projection.decision is not None else None)
        self._bridge_messages[projection.request] = projection, message
        self._render_history()
        return self._bridge_selection is projection.selection and not self.bridge_render_pending

    def begin_assistant_message(self, speaker: str) -> int:
        message_id = self._allocate_message_id()
        self._messages.append(_ChatMessage(message_id=message_id, speaker=speaker, text=""))
        self._render_history()
        return message_id

    def update_assistant_message(self, message_id: int, text: str) -> None:
        message = self._find_message(message_id)
        if message is None:
            return

        message.text = text
        self._render_history()

    def finish_assistant_message(self, message_id: int, text: str) -> None:
        self.update_assistant_message(message_id, text)

    def fail_assistant_message(self, message_id: int, error_text: str) -> None:
        message = self._find_message(message_id)
        if message is None:
            return

        if message.text.strip():
            message.text = (
                f"{message.text.rstrip()}\n"
                "（通信エラーにより返信が途中で終了しました）"
            )
        else:
            message.text = error_text
        self._render_history()

    def cancel_assistant_message(self, message_id: int) -> None:
        """Remove an empty placeholder while preserving any partial reply."""
        message = self._find_message(message_id)
        if message is None or message.text.strip():
            return
        self._messages.remove(message)
        self._render_history()

    def submit_current_message(self) -> None:
        if not self._accepts_messages:
            self.submission_refused.emit()
            return

        if self._persistence_submit is not None:
            self._persistence_submit()
            return

        input_text = self.message_input.text()
        input_revision = self._input_revision
        message = input_text
        if not message.strip():
            return

        message_id = self._allocate_message_id()
        submission = ChatSubmission(
            submission_id=message_id,
            user_text=message,
            input_revision=input_revision,
        )
        owner = (
            self._submission_owner_capture(submission)
            if self._submission_owner_capture is not None
            else submission
        )
        if owner is None:
            return

        self._messages.append(
            _ChatMessage(message_id=message_id, speaker="あなた", text=message)
        )
        self._render_history()
        self.message_submitted.emit(submission, owner)
        if self._input_revision == input_revision and getattr(owner, "accepted", True):
            self.message_input.clear()

    def set_submission_owner_capture(
        self,
        capture: Callable[[ChatSubmission], object | None] | None,
    ) -> None:
        """Set the synchronous pre-render submission ownership capture."""

        self._submission_owner_capture = capture

    @property
    def input_revision(self) -> int:
        return self._input_revision

    def install_persistence_editor(self, submit: Callable[[], None]) -> None:
        """Choose one explicit composition for this panel's entire lifetime."""
        if self._persistence_submit is not None:
            raise ValueError("persistence editor is already installed")
        self._persistence_submit = submit

    def set_submitting(self, is_submitting: bool) -> None:
        """Present response activity without using it as a submit gate."""
        self._is_submitting = is_submitting
        self.send_button.setText("割り込み送信" if is_submitting else "送信")

    def set_stop_state(self, *, available: bool, stopping: bool = False) -> None:
        """Display owner observations; this widget never owns cancellation."""
        self._stop_available = available
        self.stop_button.setText("停止処理中…" if stopping else "停止")
        self.stop_button.setToolTip(
            "停止要求済みです。処理や音声の回収は各担当が継続します。" if stopping else
            "現在の応答・音声を停止します。" if available else "停止できる応答はありません。"
        )
        self.stop_button.setEnabled(available and not self._stop_dispatch_active)

    def set_stop_target_capture(self, capture: Callable[[], object | None]) -> None:
        """Read the owner's exact accepted identity before native UI callbacks."""
        self._stop_target_capture = capture

    def _request_stop(self) -> None:
        if self._stop_dispatch_active or not self.stop_button.isEnabled():
            return
        # Frame guard only. Canonical stop facts remain with Chat/Input/Speech.
        self._stop_dispatch_active = True
        try:
            target = self._stop_target_capture() if self._stop_target_capture is not None else None
            if target is None:
                return
            self.stop_button.setEnabled(False)
            self.stop_requested.emit(target)
        finally:
            self._stop_dispatch_active = False
            self.stop_button.setEnabled(self._stop_available)

    def set_accepting_messages(self, accepts_messages: bool) -> None:
        """Enable or disable new input independently of response activity."""
        self._accepts_messages = bool(accepts_messages)
        if self._accepting_messages_apply_active:
            self._accepting_messages_apply_pending = True
            return

        self._accepting_messages_apply_active = True
        try:
            while True:
                self._accepting_messages_apply_pending = False
                desired = self._accepts_messages
                self.message_input.setEnabled(desired)
                if (
                    self._accepting_messages_apply_pending
                    or self._accepts_messages != desired
                ):
                    continue
                self.send_button.setEnabled(desired)
                self.send_button.setToolTip("入力を送信します。" if desired else
                    "現在は送信できません。会話の準備・下書き処理・終了状態を確認してください。入力は保持しています。")
                if (
                    not self._accepting_messages_apply_pending
                    and self._accepts_messages == desired
                ):
                    break
        finally:
            self._accepting_messages_apply_pending = False
            self._accepting_messages_apply_active = False

    def _build_ui(self) -> None:
        chat_layout = QVBoxLayout(self)
        chat_layout.setContentsMargins(24, 24, 24, 24)
        chat_layout.setSpacing(16)
        chat_layout.addWidget(self.conversation_title)

        self.history_edit.setReadOnly(True)
        self.history_edit.setPlaceholderText("会話履歴")
        self.history_edit.setStyleSheet(
            """
            QTextEdit {
                background: #ffffff;
                border: 1px solid #ddd7cf;
                border-radius: 6px;
                color: #2f2d2a;
                font-size: 15px;
                padding: 12px;
            }
            """
        )

        input_row = QWidget()
        input_layout = QHBoxLayout(input_row)
        input_layout.setContentsMargins(0, 0, 0, 0)
        input_layout.setSpacing(12)

        self.message_input.setPlaceholderText("メッセージを入力")
        self.message_input.setMinimumHeight(40)
        self.message_input.setStyleSheet(
            """
            QLineEdit {
                background: #ffffff;
                border: 1px solid #cfc8bf;
                border-radius: 6px;
                color: #2f2d2a;
                font-size: 15px;
                padding: 8px 10px;
            }
            QLineEdit:focus {
                border-color: #8a7562;
            }
            """
        )

        self.send_button.setMinimumHeight(40)
        self.send_button.setMinimumWidth(88)
        self.send_button.setStyleSheet(
            """
            QPushButton {
                background: #5f6f52;
                border: none;
                border-radius: 6px;
                color: #ffffff;
                font-size: 15px;
                padding: 8px 16px;
            }
            QPushButton:hover {
                background: #526247;
            }
            QPushButton:pressed {
                background: #46533d;
            }
            """
        )

        input_layout.addWidget(self.message_input)
        input_layout.addWidget(self.send_button)
        self.stop_button.setMinimumHeight(40)
        self.stop_button.setMinimumWidth(112)
        input_layout.addWidget(self.stop_button)

        chat_layout.addWidget(self.older_history_button)
        chat_layout.addWidget(self.history_edit)
        chat_layout.addWidget(input_row)

    def _connect_signals(self) -> None:
        self.send_button.clicked.connect(self.submit_current_message)
        self.stop_button.clicked.connect(self._request_stop)
        self.message_input.returnPressed.connect(self.submit_current_message)
        self.message_input.textChanged.connect(self._on_input_text_changed)

    def _on_input_text_changed(self, _text: str) -> None:
        self._input_revision += 1

    def _allocate_message_id(self) -> int:
        message_id = self._next_message_id
        self._next_message_id += 1
        return message_id

    def _find_message(self, message_id: int) -> _ChatMessage | None:
        return next(
            (message for message in self._messages if message.message_id == message_id),
            None,
        )

    def _render_history(self) -> None:
        """Project the latest message model without nesting document writes."""

        self._history_render_pending = True
        if self._history_render_active:
            return

        self._history_render_active = True
        try:
            while self._history_render_pending:
                self._history_render_pending = False
                projection = "\n".join(
                    f"{message.speaker}: {message.text}"
                    + ("（受信中・暫定）" if message.provisional else
                       "（中断された暫定応答）" if message.outcome is not None and message.outcome != "SUCCEEDED" else "")
                    for message in self._messages
                )
                self.history_edit.setPlainText(projection)
                self.history_edit.moveCursor(QTextCursor.MoveOperation.End)
        except Exception:
            # The latest model remains accepted even if the native update or
            # cursor callback failed. Same projection/selection must retry it.
            self._history_render_pending = True
            raise
        finally:
            self._history_render_active = False
