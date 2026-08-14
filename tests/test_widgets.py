from __future__ import annotations

from pathlib import Path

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
    panel.message_submitted.connect(submitted_messages.append)

    panel.message_input.setText("こんにちは")
    panel.send_button.click()

    assert submitted_messages == ["こんにちは"]


def test_chat_panel_adds_message_to_history(qapp: QApplication) -> None:
    panel = ChatPanel()

    panel.add_message("まどか", "こんにちは")

    assert "まどか: こんにちは" in panel.history_edit.toPlainText()


def test_chat_panel_updates_one_assistant_message(qapp: QApplication) -> None:
    panel = ChatPanel()

    message_id = panel.begin_assistant_message("まどか")
    panel.update_assistant_message(message_id, "こん")
    panel.update_assistant_message(message_id, "こんにちは")
    panel.finish_assistant_message(message_id, "こんにちは。")

    history = panel.history_edit.toPlainText()
    assert history.count("まどか:") == 1
    assert "まどか: こんにちは。" in history


def test_chat_panel_replaces_empty_assistant_message_on_failure(
    qapp: QApplication,
) -> None:
    panel = ChatPanel()

    message_id = panel.begin_assistant_message("まどか")
    panel.fail_assistant_message(message_id, "APIエラーです")

    assert panel.history_edit.toPlainText() == "まどか: APIエラーです"


def test_chat_panel_keeps_partial_text_on_failure(qapp: QApplication) -> None:
    panel = ChatPanel()

    message_id = panel.begin_assistant_message("まどか")
    panel.update_assistant_message(message_id, "今日は大変だったんだ")
    panel.fail_assistant_message(message_id, "APIエラーです")

    history = panel.history_edit.toPlainText()
    assert "まどか: 今日は大変だったんだ" in history
    assert "（通信エラーにより返信が途中で終了しました）" in history
    assert "APIエラーです" not in history


def test_chat_panel_ignores_blank_message(qapp: QApplication) -> None:
    panel = ChatPanel()
    submitted_messages: list[str] = []
    panel.message_submitted.connect(submitted_messages.append)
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
