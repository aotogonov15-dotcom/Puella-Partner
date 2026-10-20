from __future__ import annotations

from app.models.chat_execution import ResponseCompleteness

from threading import Event

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from app.models.chat_timing import ChatTimingMetrics
from app.services.openai_chat_service import OpenAIChatResult
from app.workers.chat_worker import ChatWorker
from app.workers.chat_worker_runner import ChatWorkerExecutionHandle, ChatWorkerRunner


class BlockingChatService:
    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()

    def generate_reply_with_metrics(
        self,
        user_text: str,
        instructions: str | None = None,
    ) -> OpenAIChatResult:
        self.started.set()
        if not self.release.wait(2.0):
            raise RuntimeError(f"test did not release {user_text}: {instructions}")
        return OpenAIChatResult("done", ChatTimingMetrics(), completeness=ResponseCompleteness.COMPLETE)


def wait_for_runner(runner: ChatWorkerRunner) -> None:
    from receipt_executor_helpers import drain_runner
    assert drain_runner(runner, 2_000)


def test_finished_signal_precedes_runner_physical_completion(
    qapp: QApplication,
) -> None:
    service = BlockingChatService()
    worker = ChatWorker(service, "A")  # type: ignore[arg-type]
    runner = ChatWorkerRunner()
    completion_seen_from_finished: list[bool] = []
    handle: ChatWorkerExecutionHandle

    def observe_finished(_interaction_id: str) -> None:
        completion_seen_from_finished.append(handle.is_completed())

    worker.signals.finished.connect(
        observe_finished, Qt.ConnectionType.DirectConnection
    )
    handle = runner.start(worker)
    assert service.started.wait(2.0)

    assert not handle.is_completed()
    assert not runner.all_executions_completed()
    service.release.set()
    assert handle._completed.wait(2.0)
    wait_for_runner(runner)

    assert completion_seen_from_finished == [False]
    assert handle.is_completed()
    assert runner.all_executions_completed()
    assert runner.live_execution_count == 0


def test_execution_identity_keeps_same_interaction_workers_independent(
    qapp: QApplication,
) -> None:
    first_service = BlockingChatService()
    second_service = BlockingChatService()
    first = ChatWorker(
        first_service, "first", interaction_id="reused"
    )  # type: ignore[arg-type]
    second = ChatWorker(
        second_service, "second", interaction_id="reused"
    )  # type: ignore[arg-type]
    runner = ChatWorkerRunner()

    first_handle = runner.start(first)
    second_handle = runner.start(second)
    assert first_service.started.wait(2.0)
    assert second_service.started.wait(2.0)
    assert runner.live_execution_count == 2

    first_service.release.set()
    assert first_handle._completed.wait(2.0)
    runner._execution_returned(first_handle)

    assert first_handle.is_completed()
    assert not second_handle.is_completed()
    assert runner.live_execution_count == 1
    assert not runner.all_executions_completed()

    second_service.release.set()
    assert second_handle._completed.wait(2.0)
    wait_for_runner(runner)
    assert runner.all_executions_completed()


def test_finished_callback_can_start_new_worker_without_mixing_completion(
    qapp: QApplication,
) -> None:
    first_service = BlockingChatService()
    second_service = BlockingChatService()
    first = ChatWorker(first_service, "A")  # type: ignore[arg-type]
    second = ChatWorker(second_service, "B")  # type: ignore[arg-type]
    runner = ChatWorkerRunner()
    second_handles: list[ChatWorkerExecutionHandle] = []

    first.signals.finished.connect(
        lambda _interaction_id: second_handles.append(runner.start(second)),
        Qt.ConnectionType.DirectConnection,
    )
    first_handle = runner.start(first)
    assert first_service.started.wait(2.0)
    first_service.release.set()
    assert first_handle._completed.wait(2.0)
    assert second_service.started.wait(2.0)

    assert first_handle.is_completed()
    assert len(second_handles) == 1
    assert not second_handles[0].is_completed()
    assert runner.live_execution_count == 1
    assert not runner.all_executions_completed()

    second_service.release.set()
    assert second_handles[0]._completed.wait(2.0)
    wait_for_runner(runner)
    assert runner.all_executions_completed()
