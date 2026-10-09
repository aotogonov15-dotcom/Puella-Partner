from __future__ import annotations

import os

import pytest
from PySide6.QtWidgets import QApplication


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture(autouse=True)
def stop_receipt_polling_at_teardown(monkeypatch):
    # Fault tests retain BLOCKED synthetic owners intentionally. Their polling
    # belongs to this test; it must not execute with the next test's monkeypatches.
    from app.workers.chat_worker_runner import ChatWorkerRunner
    runners = []
    initialize = ChatWorkerRunner.__init__
    def tracked(runner, *args, **kwargs):
        initialize(runner, *args, **kwargs)
        runners.append(runner)
    monkeypatch.setattr(ChatWorkerRunner, "__init__", tracked)
    yield
    for runner in runners:
        try:
            runner._executor_timer.stop()
            runner._executor_progress.disconnect(runner._poll_executor)
        except RuntimeError:
            pass  # window fixture already destroyed its QObject children
