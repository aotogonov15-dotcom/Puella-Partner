from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from app.main_window import MainWindow
from app.models.character_profile import CharacterProfile
from app.services.openai_chat_service import OpenAIChatServiceError
from app.workers.chat_worker import ChatWorker


class SyncThreadPool:
    def start(self, worker: ChatWorker) -> None:
        worker.run()


class HoldingThreadPool:
    def __init__(self) -> None:
        self.workers: list[ChatWorker] = []

    def start(self, worker: ChatWorker) -> None:
        self.workers.append(worker)


class SequenceTimer:
    def __init__(self, values: list[float]) -> None:
        self._values: Iterator[float] = iter(values)

    def __call__(self) -> float:
        return next(self._values)


class FakeChatService:
    def __init__(
        self,
        replies: list[str] | None = None,
        errors: list[OpenAIChatServiceError] | None = None,
    ) -> None:
        self.replies = replies or ["了解しました"]
        self.errors = errors or []
        self.requests: list[str] = []
        self.instructions: list[str | None] = []

    def generate_reply(self, user_text: str, instructions: str | None = None) -> str:
        self.requests.append(user_text)
        self.instructions.append(instructions)
        if self.errors:
            raise self.errors.pop(0)
        return self.replies.pop(0)


def make_profile(display_name: str = "彩音") -> CharacterProfile:
    return CharacterProfile(
        character_id="test",
        display_name=display_name,
        first_person="わたし",
        personality=["優しい"],
        speaking_style=["短く自然に話す"],
        relationship="ユーザーのパートナー",
        response_rules=["必要以上に長くしない"],
    )


def test_main_window_can_be_created(qapp: QApplication) -> None:
    window = MainWindow()

    assert window.windowTitle() == "Irodori Partner"
    assert window.size().width() == 1100
    assert window.size().height() == 720


def test_submit_message_appends_history(qapp: QApplication) -> None:
    window = MainWindow(chat_service=FakeChatService(), thread_pool=SyncThreadPool())
    window.message_input.setText("こんにちは")

    window.send_button.click()

    assert "あなた: こんにちは" in window.history_edit.toPlainText()
    assert window.message_input.text() == ""


def test_return_key_submits_message(qapp: QApplication) -> None:
    window = MainWindow(chat_service=FakeChatService(), thread_pool=SyncThreadPool())
    window.message_input.setText("Enterから送信")

    window.message_input.returnPressed.emit()

    assert "あなた: Enterから送信" in window.history_edit.toPlainText()
    assert window.message_input.text() == ""


def test_reply_is_added_to_history(qapp: QApplication) -> None:
    window = MainWindow(
        chat_service=FakeChatService(replies=["こんにちは、まどかです"]),
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("こんにちは")

    window.send_button.click()

    history = window.history_edit.toPlainText()
    assert "あなた: こんにちは" in history
    assert "まどか: こんにちは、まどかです" in history


def test_ui_display_timing_is_recorded_without_logging_user_text(
    qapp: QApplication,
    capsys: pytest.CaptureFixture[str],
) -> None:
    window = MainWindow(
        chat_service=FakeChatService(replies=["返答です"]),
        thread_pool=SyncThreadPool(),
        timer=SequenceTimer([100.0, 104.5]),
    )
    window.message_input.setText("SECRET_USER_MESSAGE")

    window.send_button.click()

    assert window._last_chat_timing is not None
    assert window._last_chat_timing.ui_total_elapsed_seconds == pytest.approx(4.5)
    output = capsys.readouterr().out
    assert "[ChatTiming] ui_display total_elapsed=4.500s" in output
    assert "SECRET_USER_MESSAGE" not in output


def test_character_profile_instructions_are_passed_to_worker(
    qapp: QApplication,
) -> None:
    profile = make_profile()
    service = FakeChatService(replies=["任せてください"])
    window = MainWindow(
        character_profile=profile,
        chat_service=service,
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("お願い")

    window.send_button.click()

    assert service.instructions == [profile.build_instructions()]


def test_character_profile_display_name_is_used_for_reply(
    qapp: QApplication,
) -> None:
    service = FakeChatService(replies=["こんにちは"])
    window = MainWindow(
        character_profile=make_profile(display_name="彩音"),
        chat_service=service,
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("こんにちは")

    window.send_button.click()

    assert "彩音: こんにちは" in window.history_edit.toPlainText()


def test_character_profile_display_name_is_used_for_api_error(
    qapp: QApplication,
) -> None:
    service = FakeChatService(errors=[OpenAIChatServiceError("APIエラーです")])
    window = MainWindow(
        character_profile=make_profile(display_name="彩音"),
        chat_service=service,
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("失敗する送信")

    window.send_button.click()

    assert "彩音: APIエラーです" in window.history_edit.toPlainText()


def test_submitting_prevents_duplicate_send(qapp: QApplication) -> None:
    service = FakeChatService()
    thread_pool = HoldingThreadPool()
    window = MainWindow(chat_service=service, thread_pool=thread_pool)
    window.message_input.setText("最初の送信")

    window.send_button.click()
    window.message_input.setText("二重送信")
    window.send_current_message()

    assert service.requests == []
    assert len(thread_pool.workers) == 1
    assert window.history_edit.toPlainText().count("あなた:") == 1
    assert not window.send_button.isEnabled()


def test_error_allows_resubmission(qapp: QApplication) -> None:
    service = FakeChatService(
        replies=["次は成功です"],
        errors=[OpenAIChatServiceError("APIキーが設定されていません")],
    )
    window = MainWindow(chat_service=service, thread_pool=SyncThreadPool())

    window.message_input.setText("失敗する送信")
    window.send_button.click()
    window.message_input.setText("再送信")
    window.send_button.click()

    history = window.history_edit.toPlainText()
    assert "まどか: APIキーが設定されていません" in history
    assert "まどか: 次は成功です" in history
    assert service.requests == ["失敗する送信", "再送信"]
    assert window.send_button.isEnabled()


def test_blank_message_is_not_appended(qapp: QApplication) -> None:
    window = MainWindow()
    window.message_input.setText("   ")

    window.send_current_message()

    assert window.history_edit.toPlainText() == ""
    assert window.message_input.text() == "   "


def test_missing_portrait_does_not_prevent_startup(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    missing_path = tmp_path / "missing.png"

    window = MainWindow(portrait_path=missing_path)

    assert window.portrait_label.text() == "立ち絵が見つかりません"
    assert window.windowTitle() == "Irodori Partner"
