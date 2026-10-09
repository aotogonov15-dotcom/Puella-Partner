from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication

from app.main_window import (
    MAX_RUNNING_CHAT_WORKERS,
    MAX_WAITING_CHAT_STARTS,
    MainWindow,
)
from app.models.character_activation import CharacterActivationPlan
from app.models.chat_timing import ChatTimingMetrics
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.assistant_speech_pipeline import SpeechFailure
from app.workers.chat_worker import ChatWorker


class NeverRunChatService:
    def generate_reply(self, user_text: str, instructions: str | None = None) -> str:
        raise AssertionError(f"unexpected run: {user_text=}, {instructions=}")


class ManualExecutionHandle:
    def __init__(self, worker: ChatWorker) -> None:
        self.identity = SimpleNamespace(
            interaction_id=worker.interaction_id,
            worker_identity=id(worker),
        )
        self._completed = False

    def is_completed(self) -> bool:
        return self._completed


class ManualExecutionRunner(QObject):
    execution_completed = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.workers: list[ChatWorker] = []
        self.handles: dict[int, ManualExecutionHandle] = {}

    def start(self, worker: ChatWorker) -> ManualExecutionHandle:
        handle = ManualExecutionHandle(worker)
        self.workers.append(worker)
        self.handles[id(worker)] = handle
        return handle

    def all_executions_completed(self) -> bool:
        return not self.handles

    def complete(self, worker: ChatWorker) -> None:
        handle = self.handles.pop(id(worker))
        handle._completed = True
        self.execution_completed.emit(handle)


def make_window(runner: ManualExecutionRunner) -> MainWindow:
    coordinator = CharacterActivationCoordinator()
    activation = coordinator.accept(
        CharacterActivationPlan(
            character_id="default",
            display_name="まどか",
            instructions="You are Madoka.",
            voice_profile=None,
            character_lora=None,
        )
    ).attempt
    assert activation is not None
    assert coordinator.commit(activation).outcome.value == "committed"
    return MainWindow(
        chat_service=NeverRunChatService(),  # type: ignore[arg-type]
        thread_pool=runner,
        activation_coordinator=coordinator,
        chat_activation=activation,
    )


def submit(window: MainWindow, text: str) -> ChatWorker:
    previous_ids = {
        id(record.worker)
        for record in window._chat_records.values()
        if record.worker is not None
    }
    window.message_input.setText(text)
    window.send_button.click()
    record = window._current_chat_record()
    assert record is not None
    assert record.worker is not None
    assert id(record.worker) not in previous_ids
    return record.worker


def collect_cancelled_and_finished(worker: ChatWorker) -> None:
    worker.signals.cancelled.emit(worker.interaction_id, ChatTimingMetrics())
    worker.signals.finished.emit(worker.interaction_id)


def test_executor_cleanup_remains_in_window_barrier_after_record_retirement(qapp):
    class CleanupAwareRunner(ManualExecutionRunner):
        executor_progress_changed = Signal()
        cleanup_pending = True

        def all_executions_completed(self):
            return super().all_executions_completed() and not self.cleanup_pending

    runner = CleanupAwareRunner()
    window = make_window(runner)
    changes = []
    window.chat_quiescence_changed.connect(lambda: changes.append(window.chat_quiescent))
    worker = submit(window, "cleanup barrier")
    collect_cancelled_and_finished(worker)
    runner.complete(worker)
    assert not window._chat_records and window.live_chat_worker_count == 0
    assert not window.chat_quiescent and not window.chat_worker_runs_completed
    runner.cleanup_pending = False
    runner.executor_progress_changed.emit()
    assert window.chat_quiescent and window.chat_worker_runs_completed
    assert changes[-1] is True
    window.deleteLater()


def test_app_shutdown_closes_admission_and_stops_all_live_and_waiting_chat(
    qapp: QApplication,
) -> None:
    runner = ManualExecutionRunner()
    window = make_window(runner)
    a = submit(window, "A")
    b = submit(window, "B")
    _superseded_waiter = submit(window, "C")
    newest_waiter = submit(window, "D")

    window.begin_shutdown()
    window.stop_all_chat_workers()

    assert window.is_closing
    assert not window.accepts_new_interactions
    assert not window.send_button.isEnabled()
    assert a.is_stop_requested()
    assert b.is_stop_requested()
    assert newest_waiter.is_stop_requested()
    assert newest_waiter not in runner.workers
    assert window.waiting_chat_start_count == 0
    assert not window.chat_quiescent

    collect_cancelled_and_finished(a)
    collect_cancelled_and_finished(b)
    runner.complete(a)
    runner.complete(b)

    assert window.chat_quiescent
    assert window.live_chat_worker_count == 0


def test_close_event_requires_coordinator_final_authorization(
    qapp: QApplication,
) -> None:
    window = make_window(ManualExecutionRunner())
    requests: list[bool] = []
    window.close_requested.connect(lambda: requests.append(True))

    initial_event = QCloseEvent()
    window.closeEvent(initial_event)

    assert not initial_event.isAccepted()
    assert requests == [True]
    assert not window.is_closing

    window.authorize_final_close()
    final_event = QCloseEvent()
    window.closeEvent(final_event)

    assert final_event.isAccepted()
    assert requests == [True]


def test_bounded_policy_is_two_running_and_one_newest_waiting(
    qapp: QApplication,
) -> None:
    runner = ManualExecutionRunner()
    window = make_window(runner)

    a = submit(window, "A")
    b = submit(window, "B")
    c = submit(window, "C")

    assert MAX_RUNNING_CHAT_WORKERS == 2
    assert MAX_WAITING_CHAT_STARTS == 1
    assert runner.workers == [a, b]
    assert window.live_chat_worker_count == 2
    assert window.waiting_chat_start_count == 1
    assert a.is_stop_requested()
    assert b.is_stop_requested()

    d = submit(window, "D")

    assert c.is_stop_requested()
    assert c not in runner.workers
    assert runner.workers == [a, b]
    assert window._chat_worker is d
    assert window.waiting_chat_start_count == 1
    assert len(window._chat_records) == 3
    assert window.send_button.isEnabled()


def test_physical_completion_reclaims_old_record_and_starts_newest_waiter(
    qapp: QApplication,
) -> None:
    runner = ManualExecutionRunner()
    window = make_window(runner)
    a = submit(window, "A")
    b = submit(window, "B")
    c = submit(window, "C")
    d = submit(window, "D")

    collect_cancelled_and_finished(a)

    assert a.interaction_id in window._chat_records
    assert runner.workers == [a, b]
    runner.complete(a)

    assert a.interaction_id not in window._chat_records
    assert c not in runner.workers
    assert runner.workers == [a, b, d]
    assert window._chat_worker is d
    assert window.live_chat_worker_count == 2
    assert window.waiting_chat_start_count == 0


def test_late_callback_matrix_collects_old_a_without_mutating_current_b(
    qapp: QApplication,
) -> None:
    runner = ManualExecutionRunner()
    window = make_window(runner)
    a = submit(window, "A")
    b = submit(window, "B")
    b.signals.partial_reply_ready.emit(b.interaction_id, "B partial")
    history_before = window.history_edit.toPlainText()
    window.statusBar().showMessage("B active")

    a.signals.raw_delta_ready.emit(a.interaction_id, "late raw")
    a.signals.partial_reply_ready.emit(a.interaction_id, "late partial")
    a.signals.reply_ready.emit(
        a.interaction_id,
        "late final",
        ChatTimingMetrics(),
    )
    a.signals.error_occurred.emit(
        a.interaction_id,
        "late error",
        ChatTimingMetrics(),
    )
    a.signals.cancelled.emit(a.interaction_id, ChatTimingMetrics())
    window._on_speech_failed(
        SpeechFailure(a.interaction_id, "late_speech", "late speech failure")
    )
    window._on_speech_completed(a.interaction_id)
    a.signals.finished.emit(a.interaction_id)

    assert window._chat_interaction_id == b.interaction_id
    assert window._chat_worker is b
    assert window.history_edit.toPlainText() == history_before
    assert window.statusBar().currentMessage() == "B active"
    assert a.interaction_id in window._chat_records
    old_record = window._chat_records[a.interaction_id]
    assert old_record.result_collected
    assert old_record.finished_signal_received
    assert old_record.speech_failure is not None
    assert old_record.speech_completed

    runner.complete(a)

    assert a.interaction_id not in window._chat_records
    assert window._chat_worker is b


@pytest.mark.parametrize("terminal", ["final", "error", "cancelled", "finished"])
def test_each_old_terminal_path_is_collected_without_mutating_current_b(
    qapp: QApplication,
    terminal: str,
) -> None:
    runner = ManualExecutionRunner()
    window = make_window(runner)
    a = submit(window, "A")
    b = submit(window, "B")
    b.signals.partial_reply_ready.emit(b.interaction_id, "B owns this message")
    history_before = window.history_edit.toPlainText()
    window.statusBar().showMessage("B owns this status")

    if terminal == "final":
        a.signals.reply_ready.emit(a.interaction_id, "late final", ChatTimingMetrics())
    elif terminal == "error":
        a.signals.error_occurred.emit(
            a.interaction_id, "late error", ChatTimingMetrics()
        )
    elif terminal == "cancelled":
        a.signals.cancelled.emit(a.interaction_id, ChatTimingMetrics())
    else:
        a.signals.finished.emit(a.interaction_id)

    assert window._chat_worker is b
    assert window.history_edit.toPlainText() == history_before
    assert window.statusBar().currentMessage() == "B owns this status"
    assert window._chat_records[a.interaction_id].result_collected


def test_old_raw_delta_is_not_forwarded_to_current_speech_pipeline(
    qapp: QApplication,
) -> None:
    runner = ManualExecutionRunner()
    window = make_window(runner)
    a = submit(window, "A")
    b = submit(window, "B")
    forwarded: list[tuple[str, str]] = []
    window._speech_pipeline = SimpleNamespace(
        feed_delta=lambda interaction_id, delta: forwarded.append(
            (interaction_id, delta)
        )
    )

    a.signals.raw_delta_ready.emit(a.interaction_id, "late A")
    b.signals.raw_delta_ready.emit(b.interaction_id, "current B")

    assert forwarded == [(b.interaction_id, "current B")]


def test_user_cancellation_is_not_presented_as_an_error(
    qapp: QApplication,
) -> None:
    runner = ManualExecutionRunner()
    window = make_window(runner)
    worker = submit(window, "cancel me")
    window.statusBar().showMessage("ready")

    assert window.request_chat_stop()
    worker.signals.partial_reply_ready.emit(worker.interaction_id, "late partial")
    worker.signals.cancelled.emit(worker.interaction_id, ChatTimingMetrics())

    assert window.statusBar().currentMessage() == "ready"
    history = window.history_edit.toPlainText()
    assert "late partial" not in history
    assert "cancel me" in history
    assert "まどか:" not in history
    assert window.send_button.text() == "送信"
    assert window.send_button.isEnabled()


def test_same_interaction_callback_from_wrong_worker_is_rejected(
    qapp: QApplication,
) -> None:
    runner = ManualExecutionRunner()
    window = make_window(runner)
    current = submit(window, "current")
    impostor = ChatWorker(
        NeverRunChatService(),  # type: ignore[arg-type]
        "impostor",
        interaction_id=current.interaction_id,
    )
    history_before = window.history_edit.toPlainText()

    window._on_partial_reply_ready(current.interaction_id, "wrong", impostor)
    window._on_reply_ready(
        current.interaction_id,
        "wrong final",
        ChatTimingMetrics(),
        impostor,
    )
    window._on_worker_finished(current.interaction_id, impostor)

    record = window._chat_records[current.interaction_id]
    assert not record.result_collected
    assert not record.finished_signal_received
    assert window.history_edit.toPlainText() == history_before


def test_wrong_physical_completion_identity_cannot_release_capacity(
    qapp: QApplication,
) -> None:
    runner = ManualExecutionRunner()
    window = make_window(runner)
    a = submit(window, "A")
    submit(window, "B")
    c = submit(window, "C")
    collect_cancelled_and_finished(a)

    window._on_chat_execution_completed(
        SimpleNamespace(
            identity=SimpleNamespace(
                interaction_id=a.interaction_id,
                worker_identity=id(a) + 1,
            )
        )
    )

    assert a.interaction_id in window._chat_records
    assert c not in runner.workers
    assert window.waiting_chat_start_count == 1


def test_new_submit_inside_completion_callback_keeps_newest_current(
    qapp: QApplication,
) -> None:
    runner = ManualExecutionRunner()
    window = make_window(runner)
    a = submit(window, "A")
    b = submit(window, "B")
    c = submit(window, "C")
    submitted: list[ChatWorker] = []

    def submit_d(handle: object) -> None:
        identity = getattr(handle, "identity")
        if identity.worker_identity == id(a):
            submitted.append(submit(window, "D"))

    runner.execution_completed.connect(submit_d)
    collect_cancelled_and_finished(a)
    runner.complete(a)

    d = submitted[0]
    assert runner.workers == [a, b, c]
    assert c.is_stop_requested()
    assert window._chat_worker is d
    assert window._chat_interaction_id == d.interaction_id
    assert window.waiting_chat_start_count == 1

    collect_cancelled_and_finished(b)
    runner.complete(b)

    assert runner.workers == [a, b, c, d]
    assert window._chat_worker is d
    assert window.waiting_chat_start_count == 0


def test_chat_quiescence_requires_result_finished_and_physical_completion(
    qapp: QApplication,
) -> None:
    runner = ManualExecutionRunner()
    window = make_window(runner)
    worker = submit(window, "A")

    assert not window.chat_quiescent
    worker.signals.reply_ready.emit(
        worker.interaction_id,
        "done",
        ChatTimingMetrics(),
    )
    assert window.all_chat_worker_results_collected
    assert not window.chat_quiescent
    worker.signals.finished.emit(worker.interaction_id)
    assert not window.chat_quiescent

    runner.complete(worker)

    assert window.chat_quiescent
    assert window.chat_worker_runs_completed


def test_chat_quiescence_notification_exposes_committed_current_predicate(
    qapp: QApplication,
) -> None:
    runner = ManualExecutionRunner()
    window = make_window(runner)
    observations: list[bool] = []
    window.chat_quiescence_changed.connect(
        lambda: observations.append(window.chat_quiescent)
    )

    worker = submit(window, "hello")
    collect_cancelled_and_finished(worker)
    runner.complete(worker)

    assert observations[0] is False
    assert observations[-1] is True
    assert window.chat_quiescent
