from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QApplication

from app.widgets.character_panel import CharacterPanel, DEFAULT_MISSING_MESSAGE
from app.widgets.chat_panel import ChatPanel


def test_character_panel_can_be_created(qapp: QApplication) -> None:
    panel = CharacterPanel()

    assert panel.minimumWidth() == 360


def test_character_panel_handles_missing_portrait(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    panel = CharacterPanel(image_path=tmp_path / "missing.png")

    assert panel.text() == DEFAULT_MISSING_MESSAGE


def test_chat_panel_notifies_submitted_message(qapp: QApplication) -> None:
    panel = ChatPanel()
    submitted_messages: list[str] = []
    panel.message_submitted.connect(
        lambda submission, _owner: submitted_messages.append(submission.user_text)
    )

    panel.message_input.setText("こんにちは")
    panel.send_button.click()

    assert submitted_messages == ["こんにちは"]


def test_chat_panel_adds_message_to_history(qapp: QApplication) -> None:
    panel = ChatPanel()

    panel.add_message("あかり", "こんにちは")

    assert "あかり: こんにちは" in panel.history_edit.toPlainText()


def test_chat_panel_updates_one_assistant_message(qapp: QApplication) -> None:
    panel = ChatPanel()

    message_id = panel.begin_assistant_message("あかり")
    panel.update_assistant_message(message_id, "こん")
    panel.update_assistant_message(message_id, "こんにちは")
    panel.finish_assistant_message(message_id, "こんにちは。")

    history = panel.history_edit.toPlainText()
    assert history.count("あかり:") == 1
    assert "あかり: こんにちは。" in history


def test_chat_panel_replaces_empty_assistant_message_on_failure(
    qapp: QApplication,
) -> None:
    panel = ChatPanel()

    message_id = panel.begin_assistant_message("あかり")
    panel.fail_assistant_message(message_id, "APIエラーです")

    assert panel.history_edit.toPlainText() == "あかり: APIエラーです"


def test_chat_panel_keeps_partial_text_on_failure(qapp: QApplication) -> None:
    panel = ChatPanel()

    message_id = panel.begin_assistant_message("あかり")
    panel.update_assistant_message(message_id, "今日は大変だったんだ")
    panel.fail_assistant_message(message_id, "APIエラーです")

    history = panel.history_edit.toPlainText()
    assert "あかり: 今日は大変だったんだ" in history
    assert "（通信エラーにより返信が途中で終了しました）" in history
    assert "APIエラーです" not in history


def test_chat_panel_ignores_blank_message(qapp: QApplication) -> None:
    panel = ChatPanel()
    submitted_messages: list[str] = []
    panel.message_submitted.connect(
        lambda submission, _owner: submitted_messages.append(submission.user_text)
    )
    panel.message_input.setText("   ")

    panel.send_button.click()

    assert submitted_messages == []
    assert panel.history_edit.toPlainText() == ""
    assert panel.message_input.text() == "   "


def test_chat_panel_clears_input_after_submit(qapp: QApplication) -> None:
    panel = ChatPanel()
    panel.message_input.setText("送信後に消える")

    panel.send_button.click()

    assert panel.message_input.text() == ""


def test_chat_panel_allows_submit_while_response_is_active(
    qapp: QApplication,
) -> None:
    panel = ChatPanel()
    submitted_messages: list[str] = []
    panel.message_submitted.connect(
        lambda submission, _owner: submitted_messages.append(submission.user_text)
    )
    panel.set_submitting(True)
    panel.message_input.setText("割り込み")

    panel.send_button.click()

    assert submitted_messages == ["割り込み"]
    assert panel.send_button.isEnabled()


def test_chat_panel_preserves_input_while_new_messages_are_disabled(
    qapp: QApplication,
) -> None:
    panel = ChatPanel()
    submitted_messages: list[str] = []
    panel.message_submitted.connect(
        lambda submission, _owner: submitted_messages.append(submission.user_text)
    )
    panel.set_accepting_messages(False)
    panel.message_input.setText("終了中の入力")

    panel.submit_current_message()

    assert submitted_messages == []
    assert panel.message_input.text() == "終了中の入力"
    assert not panel.send_button.isEnabled()


def test_f4_enabled_change_reentry_applies_latest_accepting_state(
    qapp: QApplication,
) -> None:
    panel = ChatPanel()

    class EnableLatestStateOnDisable(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.reentered = False

        def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
            if (
                event.type() is QEvent.Type.EnabledChange
                and watched is panel.message_input
                and not panel.message_input.isEnabled()
                and not self.reentered
            ):
                self.reentered = True
                panel.set_accepting_messages(True)
            return False

    reentry = EnableLatestStateOnDisable()
    panel.message_input.installEventFilter(reentry)

    panel.set_accepting_messages(False)

    assert reentry.reentered
    assert panel._accepts_messages
    assert panel.message_input.isEnabled()
    assert panel.send_button.isEnabled()
