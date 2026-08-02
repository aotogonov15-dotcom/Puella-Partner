from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from app.main_window import MainWindow


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_main_window_can_be_created(qapp: QApplication) -> None:
    window = MainWindow()

    assert window.windowTitle() == "Irodori Partner"
    assert window.size().width() == 1100
    assert window.size().height() == 720


def test_submit_message_appends_history(qapp: QApplication) -> None:
    window = MainWindow()
    window.message_input.setText("こんにちは")

    window.send_button.click()

    assert "あなた: こんにちは" in window.history_edit.toPlainText()
    assert window.message_input.text() == ""


def test_return_key_submits_message(qapp: QApplication) -> None:
    window = MainWindow()
    window.message_input.setText("Enterから送信")

    window.message_input.returnPressed.emit()

    assert "あなた: Enterから送信" in window.history_edit.toPlainText()
    assert window.message_input.text() == ""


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
