from __future__ import annotations

from dataclasses import FrozenInstanceError
from threading import Event, Thread
from types import SimpleNamespace
from typing import Callable

import pytest
from PySide6.QtCore import QEvent, QObject, Signal
from PySide6.QtWidgets import QApplication

from app.main_window import MainWindow
from app.models.character_activation import (
    ActivationCleanupStatus,
    ActivationError,
    CharacterActivationPlan,
)
from app.models.chat_submission import ChatSubmission
from app.models.chat_timing import ChatTimingMetrics
from app.services.activation_owned_chat import ActivationOwnedChatSubmission
from app.services.character_activation_coordinator import (
    ActivationAttempt,
    CharacterActivationCoordinator,
)
from app.services.openai_chat_service import OpenAIChatService
from app.workers.chat_worker import (
    ChatProviderEntryGate,
    ChatWorker,
    ChatWorkerControl,
    ChatWorkerTerminalKind,
)
from app.workers.chat_worker_runner import ChatWorkerRunner


class NeverRunChatService:
    def generate_reply(self, user_text: str, instructions: str | None = None) -> str:
        raise AssertionError(f"unexpected run: {user_text=}, {instructions=}")


class AdmissionTrackingChatService:
    def __init__(self) -> None:
        self.accepts_new_requests = True
        self.provider_entries: list[str] = []

    def close_admission(self) -> None:
        self.accepts_new_requests = False

    def generate_reply(self, user_text: str, instructions: str | None = None) -> str:
        self.provider_entries.append(user_text)
        return f"reply: {user_text}: {instructions}"


class ReentrantShutdownAdmissionService:
    def __init__(
        self,
        coordinator: CharacterActivationCoordinator,
        activation_a: ActivationAttempt,
        stale_activation_b: ActivationAttempt,
    ) -> None:
        self._coordinator = coordinator
        self._activation_a = activation_a
        self._stale_activation_b = stale_activation_b
        self.accepts_new_requests = True
        self.close_calls = 0
        self.events: list[str] = []
        self.notifications: list[object] = []
        self.publication_admission: list[bool] = []
        self.observations: dict[str, object] = {}
        self.reenter: Callable[[], object] | None = None

    def close_admission(self) -> None:
        self.close_calls += 1
        self.accepts_new_requests = False
        self.events.append("closer")
        self.observations = {
            "shutdown_started": self._coordinator.shutdown_started,
            "a_authority": self._coordinator.has_authority(self._activation_a),
            "accept": self._coordinator.accept(make_plan("b")),
            "commit": self._coordinator.commit(self._stale_activation_b),
            "retry": self._coordinator.retry(self._stale_activation_b),
            "reactivate": self._coordinator.reactivate(make_plan("b")),
            "notifications_during_closer": tuple(self.notifications),
        }
        if self.reenter is not None:
            self.reenter()

    def generate_reply(self, user_text: str, instructions: str | None = None) -> str:
        raise AssertionError(f"unexpected run: {user_text=}, {instructions=}")


class ReentrantStopAuthorizationService:
    def __init__(self) -> None:
        self.window: MainWindow | None = None
        self.authorization_checks = 0
        self.provider_entries: list[str] = []

    @property
    def accepts_new_requests(self) -> bool:
        self.authorization_checks += 1
        window = self.window
        assert window is not None
        assert window.request_chat_stop()
        return True

    def generate_reply(self, user_text: str, instructions: str | None = None) -> str:
        self.provider_entries.append(user_text)
        return f"reply: {user_text}: {instructions}"


class PausingProviderEntryGate(ChatProviderEntryGate):
    """Expose the instant immediately before the real gate lock is acquired."""

    def __init__(self, reached: Event, resume: Event) -> None:
        super().__init__()
        self._reached = reached
        self._resume = resume

    def commit(
        self,
        authorization: Callable[[], bool],
        commitment: Callable[[], None],
    ) -> bool:
        self._reached.set()
        if not self._resume.wait(2.0):
            raise AssertionError("provider-entry boundary was not resumed")
        return super().commit(authorization, commitment)


class BlockingProviderResponses:
    def __init__(self, entered: Event, resume: Event) -> None:
        self._entered = entered
        self._resume = resume
        self.stream_calls: list[dict[str, object]] = []

    def stream(self, **kwargs: object) -> object:
        self.stream_calls.append(kwargs)
        self._entered.set()
        if not self._resume.wait(2.0):
            raise AssertionError("fake provider was not resumed")
        stream = CompletedProviderStream()

        class StreamManager:
            def __enter__(self) -> CompletedProviderStream:
                return stream

            def __exit__(self, *_args: object) -> None:
                return None

        return StreamManager()


class CompletedProviderStream:
    def __init__(self) -> None:
        self._response = SimpleNamespace(headers={})

    def __iter__(self) -> object:
        return iter(())

    def get_final_response(self) -> object:
        return SimpleNamespace(output_text="provider reply", usage=None, model="fake")


class BlockingProviderClient:
    def __init__(self, responses: BlockingProviderResponses) -> None:
        self.responses = responses

    def with_options(self, **_kwargs: object) -> BlockingProviderClient:
        return self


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


def make_plan(character_id: str) -> CharacterActivationPlan:
    return CharacterActivationPlan(
        character_id=character_id,
        display_name=character_id.upper(),
        instructions=f"You are character {character_id}.",
        voice_profile=None,
        character_lora=None,
    )


def make_active(
    coordinator: CharacterActivationCoordinator,
    character_id: str,
) -> ActivationAttempt:
    attempt = coordinator.accept(make_plan(character_id)).attempt
    assert attempt is not None
    assert coordinator.commit(attempt).outcome.value == "committed"
    return attempt


def make_window(
    coordinator: CharacterActivationCoordinator,
    activation: ActivationAttempt,
    runner: ManualExecutionRunner,
) -> MainWindow:
    return MainWindow(
        chat_service=NeverRunChatService(),  # type: ignore[arg-type]
        thread_pool=runner,
        activation_coordinator=coordinator,
        chat_activation=activation,
    )


def submit(window: MainWindow, text: str) -> ChatWorker:
    window.message_input.setText(text)
    window.send_button.click()
    record = window._current_chat_record()
    assert record is not None
    assert record.worker is not None
    return record.worker


def switch_to(
    window: MainWindow,
    coordinator: CharacterActivationCoordinator,
    character_id: str,
) -> ActivationAttempt:
    activation = coordinator.accept(make_plan(character_id)).attempt
    assert activation is not None
    assert coordinator.commit(activation).outcome.value == "committed"
    assert window.bind_chat_activation(activation)
    return activation


def rendered_message_model(window: MainWindow) -> str:
    return "\n".join(
        f"{message.speaker}: {message.text}"
        for message in window.chat_panel._messages
    )


def test_c3_request_captures_immutable_activation_and_separate_request_identity(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)

    worker = submit(window, "hello A")
    record = window._chat_records[worker.interaction_id]
    ownership = record.ownership

    assert ownership.activation is activation_a
    assert ownership.activation_id == activation_a.activation_id
    assert ownership.character_id == "a"
    assert ownership.request_id == worker.interaction_id
    assert ownership.request_id != ownership.activation_id.value
    with pytest.raises(FrozenInstanceError):
        ownership.activation_id = activation_a.activation_id


def test_c3_a_success_after_b_supersession_cannot_mutate_b_state_or_history(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    worker_a = submit(window, "ask A")

    activation_b = switch_to(window, coordinator, "b")
    worker_b = submit(window, "ask B")
    worker_b.signals.partial_reply_ready.emit(worker_b.interaction_id, "B partial")
    history_before = window.history_edit.toPlainText()

    worker_a.signals.reply_ready.emit(
        worker_a.interaction_id,
        "late A success",
        ChatTimingMetrics(),
    )

    current = window._current_chat_record()
    assert current is not None
    assert current.worker is worker_b
    assert current.ownership.activation is activation_b
    assert window.send_button.text() == "割り込み送信"
    assert window.history_edit.toPlainText() == history_before
    assert "late A success" not in history_before


def test_c3_a_failure_after_b_supersession_cannot_set_b_error_or_clear_loading(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    worker_a = submit(window, "ask A")
    switch_to(window, coordinator, "b")
    worker_b = submit(window, "ask B")
    worker_b.signals.partial_reply_ready.emit(worker_b.interaction_id, "B owns UI")
    history_before = window.history_edit.toPlainText()

    worker_a.signals.error_occurred.emit(
        worker_a.interaction_id,
        "late A failure",
        ChatTimingMetrics(),
    )

    assert window._chat_worker is worker_b
    assert window.send_button.text() == "割り込み送信"
    assert window.history_edit.toPlainText() == history_before
    assert "late A failure" not in history_before


def test_c3_a_cancellation_completion_after_supersession_is_request_local(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    worker_a = submit(window, "ask A")
    switch_to(window, coordinator, "b")
    worker_b = submit(window, "ask B")
    worker_b.signals.partial_reply_ready.emit(worker_b.interaction_id, "B pending")
    history_before = window.history_edit.toPlainText()
    request_local_cancellations: list[str] = []
    window._speech_pipeline = SimpleNamespace(
        cancel_interaction=request_local_cancellations.append,
    )

    worker_a.signals.cancelled.emit(worker_a.interaction_id, ChatTimingMetrics())

    assert request_local_cancellations == [worker_a.interaction_id]
    assert worker_b.interaction_id not in request_local_cancellations
    assert window._chat_worker is worker_b
    assert window.send_button.text() == "割り込み送信"
    assert window.history_edit.toPlainText() == history_before


def test_c3_logical_cancellation_wins_race_with_late_provider_success(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    worker_a = submit(window, "cancel A")
    record = window._chat_records[worker_a.interaction_id]

    assert window.request_chat_stop()
    worker_a.signals.reply_ready.emit(
        worker_a.interaction_id,
        "provider ignored cancellation",
        ChatTimingMetrics(),
    )
    worker_a.signals.error_occurred.emit(
        worker_a.interaction_id,
        "second terminal",
        ChatTimingMetrics(),
    )

    assert record.logical_terminal is ChatWorkerTerminalKind.CANCELLED
    assert record.result_collected
    history = window.history_edit.toPlainText()
    assert "provider ignored cancellation" not in history
    assert "second terminal" not in history


@pytest.mark.parametrize("terminal", ["success", "failure"])
def test_c3_reentrant_supersession_stops_resumed_a_handler(
    qapp: QApplication,
    terminal: str,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    worker_a = submit(window, "ask A")
    worker_b: list[ChatWorker] = []

    if terminal == "success":
        original = window.chat_panel.finish_assistant_message

        def supersede_during_ui(message_id: int, text: str) -> None:
            original(message_id, text)
            switch_to(window, coordinator, "b")
            worker_b.append(submit(window, "ask B reentrantly"))

        window.chat_panel.finish_assistant_message = supersede_during_ui
        worker_a.signals.reply_ready.emit(
            worker_a.interaction_id,
            "valid A final before supersession",
            ChatTimingMetrics(),
        )
    else:
        original_failure = window.chat_panel.fail_assistant_message

        def supersede_during_error(message_id: int, text: str) -> None:
            original_failure(message_id, text)
            switch_to(window, coordinator, "b")
            worker_b.append(submit(window, "ask B reentrantly"))

        window.chat_panel.fail_assistant_message = supersede_during_error
        worker_a.signals.error_occurred.emit(
            worker_a.interaction_id,
            "valid A error before supersession",
            ChatTimingMetrics(),
        )

    assert len(worker_b) == 1
    assert window._chat_worker is worker_b[0]
    assert window.send_button.text() == "割り込み送信"
    assert window._last_chat_timing is None


def test_c3_late_stream_chunks_and_final_do_not_reach_b_history_or_speech(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    worker_a = submit(window, "stream A")
    switch_to(window, coordinator, "b")
    worker_b = submit(window, "stream B")
    worker_b.signals.partial_reply_ready.emit(worker_b.interaction_id, "B chunk")
    forwarded: list[tuple[str, str]] = []
    window._speech_pipeline = SimpleNamespace(
        feed_delta=lambda interaction_id, delta: forwarded.append(
            (interaction_id, delta)
        ),
        cancel_interaction=lambda _interaction_id: None,
    )
    history_before = window.history_edit.toPlainText()

    worker_a.signals.raw_delta_ready.emit(worker_a.interaction_id, "late A raw")
    worker_a.signals.partial_reply_ready.emit(worker_a.interaction_id, "late A chunk")
    worker_a.signals.reply_ready.emit(
        worker_a.interaction_id,
        "late A final",
        ChatTimingMetrics(),
    )

    assert forwarded == []
    assert window.history_edit.toPlainText() == history_before
    assert window._chat_worker is worker_b


def test_c3_shutdown_invalidates_activation_and_late_completion_is_cleanup_only(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    worker_a = submit(window, "shutdown A")

    window.begin_shutdown()
    history_before = window.history_edit.toPlainText()
    worker_a.signals.partial_reply_ready.emit(worker_a.interaction_id, "late chunk")
    worker_a.signals.reply_ready.emit(
        worker_a.interaction_id,
        "late final",
        ChatTimingMetrics(),
    )

    assert coordinator.shutdown_started
    assert not activation_a.has_authority
    assert not window.accepts_new_interactions
    assert not window.send_button.isEnabled()
    assert window.history_edit.toPlainText() == history_before


def test_c3_old_failure_has_no_implicit_retry_or_activation_transfer(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    worker_a = submit(window, "ask A")
    activation_b = switch_to(window, coordinator, "b")
    worker_b = submit(window, "ask B")
    starts_before = tuple(runner.workers)

    worker_a.signals.error_occurred.emit(
        worker_a.interaction_id,
        "retry me",
        ChatTimingMetrics(),
    )

    assert tuple(runner.workers) == starts_before
    assert window.chat_activation is activation_b
    assert window._chat_worker is worker_b
    assert window._chat_records[worker_a.interaction_id].ownership.activation is (
        activation_a
    )


def test_c3_new_work_is_rejected_until_new_authority_is_explicitly_bound(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    worker_a = submit(window, "ask A")

    activation_b = coordinator.accept(make_plan("b")).attempt
    assert activation_b is not None
    assert not window.accepts_new_interactions
    window.message_input.setText("must not inherit B")
    window.send_current_message()

    assert runner.workers == [worker_a]
    assert window.chat_activation is None
    assert window._chat_records[worker_a.interaction_id].ownership.activation is (
        activation_a
    )
    assert coordinator.commit(activation_b).outcome.value == "committed"
    assert window.bind_chat_activation(activation_b)
    worker_b = submit(window, "explicit B")
    assert window._chat_records[worker_b.interaction_id].ownership.activation is (
        activation_b
    )


@pytest.mark.parametrize(
    "callback_path",
    ["partial", "success", "failure", "cancellation", "worker_finished"],
)
def test_f1_contents_change_nested_b_render_supersedes_outer_a_projection(
    qapp: QApplication,
    callback_path: str,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    worker_a = submit(window, "ask A")
    reentered: list[ChatWorker] = []
    speech_calls: list[tuple[str, str]] = []
    window._speech_pipeline = SimpleNamespace(
        current_interaction_id=None,
        cancel_interaction=lambda interaction_id: speech_calls.append(
            ("cancel", interaction_id)
        ),
        interaction_status=lambda interaction_id: speech_calls.append(
            ("status", interaction_id)
        ),
        finish_interaction=lambda interaction_id, _reply: speech_calls.append(
            ("finish", interaction_id)
        ),
        abort_interaction=lambda interaction_id: speech_calls.append(
            ("abort", interaction_id)
        ),
    )

    def activate_and_render_b(*_args: object) -> None:
        if reentered:
            return
        switch_to(window, coordinator, "b")
        worker_b = submit(window, "ask B")
        reentered.append(worker_b)
        worker_b.signals.partial_reply_ready.emit(
            worker_b.interaction_id,
            "B owns the visible document",
        )

    window.history_edit.document().contentsChange.connect(activate_and_render_b)

    if callback_path == "partial":
        worker_a.signals.partial_reply_ready.emit(
            worker_a.interaction_id,
            "A partial before supersession",
        )
    elif callback_path == "success":
        worker_a.signals.reply_ready.emit(
            worker_a.interaction_id,
            "A final before supersession",
            ChatTimingMetrics(),
        )
    elif callback_path == "failure":
        worker_a.signals.error_occurred.emit(
            worker_a.interaction_id,
            "A error before supersession",
            ChatTimingMetrics(),
        )
    elif callback_path == "cancellation":
        worker_a.signals.cancelled.emit(
            worker_a.interaction_id,
            ChatTimingMetrics(),
        )
    else:
        worker_a.signals.finished.emit(worker_a.interaction_id)

    assert len(reentered) == 1
    worker_b = reentered[0]
    assert window._chat_worker is worker_b
    assert window.chat_panel._is_submitting
    assert window.send_button.text() == "割り込み送信"
    assert window.history_edit.toPlainText() == rendered_message_model(window)
    assert window.history_edit.toPlainText().count("あなた: ask A") == 1
    assert "B: B owns the visible document" in window.history_edit.toPlainText()
    assert ("finish", worker_a.interaction_id) not in speech_calls
    assert ("abort", worker_a.interaction_id) not in speech_calls


def test_f1_normal_shutdown_closes_provider_before_activation_notification(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    service = AdmissionTrackingChatService()
    window = MainWindow(
        chat_service=service,  # type: ignore[arg-type]
        thread_pool=runner,
        activation_coordinator=coordinator,
        chat_activation=activation_a,
    )
    worker_a = submit(window, "queued A")
    observations: list[tuple[bool, bool]] = []
    coordinator.state_changed.connect(
        lambda _snapshot: observations.append(
            (service.accepts_new_requests, worker_a.is_stop_requested())
        )
    )

    window.close_admission()
    worker_count = len(runner.workers)
    window.message_input.setText("rejected after shutdown")
    window.send_current_message()
    worker_a.run()
    worker_a.signals.reply_ready.emit(
        worker_a.interaction_id,
        "late provider completion",
        ChatTimingMetrics(),
    )

    assert observations == [(False, True)]
    assert not service.accepts_new_requests
    assert service.provider_entries == []
    assert len(runner.workers) == worker_count
    assert "late provider completion" not in window.history_edit.toPlainText()


@pytest.mark.parametrize(
    "entry_point",
    ["window.begin_shutdown", "window.close_admission", "coordinator.begin_shutdown"],
)
def test_f5_shutdown_entries_commit_authority_before_reentrant_provider_closer(
    qapp: QApplication,
    entry_point: str,
) -> None:
    coordinator = CharacterActivationCoordinator()
    stale_activation_b = coordinator.accept(make_plan("b")).attempt
    assert stale_activation_b is not None
    activation_a = coordinator.accept(make_plan("a")).attempt
    assert activation_a is not None
    assert coordinator.commit(activation_a).outcome.value == "committed"
    service = ReentrantShutdownAdmissionService(
        coordinator,
        activation_a,
        stale_activation_b,
    )
    window = MainWindow(
        chat_service=service,  # type: ignore[arg-type]
        thread_pool=ManualExecutionRunner(),
        activation_coordinator=coordinator,
        chat_activation=activation_a,
    )

    def record_publication(snapshot: object) -> None:
        service.events.append("published")
        service.notifications.append(snapshot)
        service.publication_admission.append(service.accepts_new_requests)

    coordinator.state_changed.connect(record_publication)
    if entry_point == "window.begin_shutdown":
        service.reenter = window.begin_shutdown
        window.begin_shutdown()
    elif entry_point == "window.close_admission":
        service.reenter = window.close_admission
        window.close_admission()
    else:
        service.reenter = coordinator.begin_shutdown
        assert coordinator.begin_shutdown()

    observations = service.observations
    assert observations["shutdown_started"] is True
    assert observations["a_authority"] is False
    assert observations["accept"].reason.value == "shutdown_started"  # type: ignore[union-attr]
    assert observations["commit"].reason.value == "shutdown_started"  # type: ignore[union-attr]
    assert observations["retry"].reason.value == "shutdown_started"  # type: ignore[union-attr]
    assert observations["reactivate"].reason.value == "shutdown_started"  # type: ignore[union-attr]
    assert observations["notifications_during_closer"] == ()
    assert [snapshot.state.value for snapshot in service.notifications] == [
        "shutting_down"
    ]
    assert service.publication_admission == [False]
    assert service.events == ["closer", "published"]
    assert service.close_calls == 1

    window.begin_shutdown()
    window.close_admission()
    assert not coordinator.begin_shutdown()
    assert service.close_calls == 1
    assert not coordinator.has_authority(activation_a)


def test_f1_external_shutdown_rejects_queued_start_before_window_listener(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    service = AdmissionTrackingChatService()
    queued: list[ChatWorker] = []
    observations: list[tuple[bool, bool, int]] = []

    def adversarial_first_listener(_snapshot: object) -> None:
        if not coordinator.shutdown_started or not queued:
            return
        queued[0].run()
        observations.append(
            (
                service.accepts_new_requests,
                activation_a.has_authority,
                len(service.provider_entries),
            )
        )

    coordinator.state_changed.connect(adversarial_first_listener)
    window = MainWindow(
        chat_service=service,  # type: ignore[arg-type]
        thread_pool=runner,
        activation_coordinator=coordinator,
        chat_activation=activation_a,
    )
    queued.append(submit(window, "queued before external shutdown"))

    assert coordinator.begin_shutdown()

    assert observations == [(False, False, 0)]
    assert not service.accepts_new_requests
    assert service.provider_entries == []
    assert queued[0].is_stop_requested()
    assert not window.accepts_new_interactions


def test_f2_a_to_d_submission_owner_is_captured_before_contents_change_reentry(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    captures: dict[str, ActivationOwnedChatSubmission | None] = {}
    capture_order: list[str] = []
    public_emits: list[tuple[str, int]] = []
    speech_calls: list[tuple[str, str]] = []
    original_capture = window._capture_chat_submission

    def capture(
        submission: ChatSubmission,
    ) -> ActivationOwnedChatSubmission | None:
        owner = original_capture(submission)
        captures[submission.user_text] = owner
        capture_order.append(submission.user_text)
        return owner

    window.chat_panel.set_submission_owner_capture(capture)
    window.chat_panel.message_submitted.connect(
        lambda submission, _owner: public_emits.append(
            (submission.user_text, len(runner.workers))
        )
    )
    window._speech_pipeline = SimpleNamespace(
        current_interaction_id=None,
        cancel_interaction=lambda interaction_id: speech_calls.append(
            ("cancel", interaction_id)
        ),
        feed_delta=lambda interaction_id, delta: speech_calls.append(
            (interaction_id, delta)
        ),
    )
    reentered: list[tuple[ActivationAttempt, ChatWorker]] = []

    def activate_and_submit_b(*_args: object) -> None:
        if reentered:
            return
        owner_a = captures.get("A intended message")
        assert owner_a is not None
        assert owner_a.activation is activation_a
        activation_b = switch_to(window, coordinator, "b")
        window.message_input.setText("B intended message")
        window.send_current_message()
        worker_b = runner.workers[-1]
        reentered.append((activation_b, worker_b))
        worker_b.signals.partial_reply_ready.emit(
            worker_b.interaction_id,
            "B partial response",
        )
        window.message_input.setText("B draft survives")

    window.history_edit.document().contentsChange.connect(activate_and_submit_b)
    window.message_input.setText("A intended message")
    window.send_current_message()

    assert capture_order == ["A intended message", "B intended message"]
    assert public_emits == [
        ("B intended message", 1),
        ("A intended message", 1),
    ]
    assert len(reentered) == 1
    activation_b, worker_b = reentered[0]
    assert runner.workers == [worker_b]
    assert worker_b.user_text == "B intended message"
    record_b = window._chat_records[worker_b.interaction_id]
    assert record_b.ownership.activation is activation_b
    assert record_b.ownership.character_id == "b"
    assert not worker_b.is_stop_requested()
    assert window._chat_worker is worker_b
    assert window.chat_panel._is_submitting
    assert window.message_input.text() == "B draft survives"
    assert window.history_edit.toPlainText() == rendered_message_model(window)
    assert "あなた: A intended message" in window.history_edit.toPlainText()
    assert "B: B partial response" in window.history_edit.toPlainText()
    assert speech_calls == []


def test_f3_a_to_d_same_activation_newer_submission_survives_outer_reentry(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    captures: dict[str, ActivationOwnedChatSubmission] = {}
    capture_order: list[str] = []
    public_emits: list[tuple[str, int]] = []
    speech_calls: list[tuple[str, str]] = []
    original_capture = window._capture_chat_submission

    def capture(
        submission: ChatSubmission,
    ) -> ActivationOwnedChatSubmission | None:
        owner = original_capture(submission)
        if owner is not None:
            captures[submission.user_text] = owner
            capture_order.append(submission.user_text)
        return owner

    window.chat_panel.set_submission_owner_capture(capture)
    window.chat_panel.message_submitted.connect(
        lambda submission, _owner: public_emits.append(
            (submission.user_text, len(runner.workers))
        )
    )
    window._speech_pipeline = SimpleNamespace(
        current_interaction_id="previous speech",
        cancel_interaction=lambda interaction_id: speech_calls.append(
            ("cancel", interaction_id)
        ),
    )
    reentered: list[ChatWorker] = []

    def submit_newer_during_outer_render(*_args: object) -> None:
        if reentered:
            return
        older = captures.get("OLDER submission")
        assert older is not None
        assert older.activation is activation_a
        assert runner.workers == []
        window.message_input.setText("NEWER submission")
        window.send_current_message()
        worker = runner.workers[-1]
        reentered.append(worker)
        worker.signals.partial_reply_ready.emit(
            worker.interaction_id,
            "NEWER partial reply",
        )
        window.message_input.setText("NEWER draft survives")

    window.history_edit.document().contentsChange.connect(
        submit_newer_during_outer_render
    )
    window.message_input.setText("OLDER submission")
    window.send_current_message()

    assert capture_order == ["OLDER submission", "NEWER submission"]
    older = captures["OLDER submission"]
    newer = captures["NEWER submission"]
    assert older.submission_id < newer.submission_id
    assert older.input_revision < newer.input_revision
    assert older.activation is newer.activation is activation_a
    assert public_emits == [
        ("NEWER submission", 1),
        ("OLDER submission", 1),
    ]
    assert len(reentered) == 1
    worker_newer = reentered[0]
    assert runner.workers == [worker_newer]
    assert worker_newer.user_text == "NEWER submission"
    assert not worker_newer.is_stop_requested()
    assert window._chat_worker is worker_newer
    assert window._current_chat_record() is not None
    assert window._current_chat_record().worker is worker_newer
    assert window._chat_begin_generation == newer.submission_id
    assert window.chat_panel._is_submitting
    assert window.message_input.text() == "NEWER draft survives"
    assert window.history_edit.toPlainText() == rendered_message_model(window)
    assert "あなた: OLDER submission" in window.history_edit.toPlainText()
    assert "あなた: NEWER submission" in window.history_edit.toPlainText()
    assert "A: NEWER partial reply" in window.history_edit.toPlainText()
    assert speech_calls == [("cancel", "previous speech")]


def test_f4_timer_reentry_keeps_newer_same_activation_submission_current(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    timer_reentered = False
    newer_workers: list[ChatWorker] = []
    window: MainWindow

    def reentrant_timer() -> float:
        nonlocal timer_reentered
        if not timer_reentered:
            timer_reentered = True
            newer_workers.append(submit(window, "NEWER submission from timer"))
        return 10.0

    window = MainWindow(
        chat_service=NeverRunChatService(),  # type: ignore[arg-type]
        thread_pool=runner,
        timer=reentrant_timer,
        activation_coordinator=coordinator,
        chat_activation=activation_a,
    )

    window.message_input.setText("OLDER submission around timer")
    window.send_current_message()

    assert len(newer_workers) == 1
    newer_worker = newer_workers[0]
    assert runner.workers == [newer_worker]
    assert not newer_worker.is_stop_requested()
    assert window._chat_worker is newer_worker
    current = window._current_chat_record()
    assert current is not None
    assert current.worker is newer_worker
    assert window.chat_panel._is_submitting
    assert window.send_button.text() == "割り込み送信"
    assert tuple(
        window._chat_request_registry.requests_for_activation(
            activation_a.activation_id
        )
    ) == (current.ownership,)


def test_f4_enabled_change_reentry_converges_to_new_activation_ui_and_worker(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation_a, runner)
    workers_b: list[ChatWorker] = []

    class BindAndSubmitBOnDisable(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.reentered = False

        def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
            if (
                event.type() is QEvent.Type.EnabledChange
                and watched is window.message_input
                and not window.message_input.isEnabled()
                and not self.reentered
            ):
                self.reentered = True
                activation_b = coordinator.desired
                assert activation_b is not None
                assert (
                    coordinator.commit(activation_b).outcome.value == "committed"
                )
                assert window.bind_chat_activation(activation_b)
                workers_b.append(submit(window, "B submitted during EnabledChange"))
            return False

    reentry = BindAndSubmitBOnDisable()
    window.message_input.installEventFilter(reentry)

    activation_b = coordinator.accept(make_plan("b")).attempt

    assert activation_b is not None
    assert reentry.reentered
    assert window.chat_activation is activation_b
    assert window.chat_panel._accepts_messages
    assert window.message_input.isEnabled()
    assert window.send_button.isEnabled()
    assert len(workers_b) == 1
    worker_b = workers_b[0]
    assert not worker_b.is_stop_requested()
    assert window._chat_worker is worker_b
    assert window._current_chat_record() is not None
    assert window._current_chat_record().worker is worker_b


def test_f3_f_main_window_reentrant_stop_during_authorization_denies_entry(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    runner = ManualExecutionRunner()
    service = ReentrantStopAuthorizationService()
    window = MainWindow(
        chat_service=service,  # type: ignore[arg-type]
        thread_pool=runner,
        activation_coordinator=coordinator,
        chat_activation=activation_a,
    )
    service.window = window
    worker = submit(window, "stop during authorization")

    worker.run()

    assert service.authorization_checks == 1
    assert service.provider_entries == []
    assert worker.is_stop_requested()
    assert worker.terminal_kind is ChatWorkerTerminalKind.CANCELLED
    assert not worker.control.provider_entry_committed


def test_f2_e_g_shutdown_wins_provider_entry_before_adversarial_listener(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    boundary_reached = Event()
    resume_boundary = Event()
    gate = PausingProviderEntryGate(boundary_reached, resume_boundary)
    provider_entered = Event()
    resume_provider = Event()
    responses = BlockingProviderResponses(provider_entered, resume_provider)
    service = OpenAIChatService(
        client=BlockingProviderClient(responses),
        model_name="fake",
    )
    adversarial_observations: list[tuple[bool, bool, int]] = []

    def adversarial_first_listener(_snapshot: object) -> None:
        if not coordinator.shutdown_started:
            return
        adversarial_observations.append(
            (gate.closed, service.accepts_new_requests, len(responses.stream_calls))
        )
        resume_boundary.set()

    coordinator.state_changed.connect(adversarial_first_listener)
    runner = ChatWorkerRunner()
    window = MainWindow(
        chat_service=service,
        thread_pool=runner,
        activation_coordinator=coordinator,
        chat_activation=activation_a,
    )
    window._provider_entry_gate = gate
    worker = submit(window, "shutdown wins")
    record = window._chat_records[worker.interaction_id]
    handle = record.execution_handle
    assert handle is not None
    assert boundary_reached.wait(2.0)

    assert coordinator.begin_shutdown()
    assert handle._completed.wait(2.0)  # type: ignore[attr-defined]
    qapp.processEvents()

    from receipt_executor_helpers import drain_runner
    assert drain_runner(runner)

    assert adversarial_observations == [(True, False, 0)]
    assert responses.stream_calls == []
    assert not provider_entered.is_set()
    assert not worker.control.provider_entry_committed
    assert worker.terminal_kind is ChatWorkerTerminalKind.CANCELLED
    assert runner.all_executions_completed()


def test_f2_f_provider_entry_wins_then_shutdown_stops_active_work_safely(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = make_active(coordinator, "a")
    provider_entered = Event()
    resume_provider = Event()
    responses = BlockingProviderResponses(provider_entered, resume_provider)
    service = OpenAIChatService(
        client=BlockingProviderClient(responses),
        model_name="fake",
    )
    runner = ChatWorkerRunner()
    window = MainWindow(
        chat_service=service,
        thread_pool=runner,
        activation_coordinator=coordinator,
        chat_activation=activation_a,
    )
    worker = submit(window, "provider wins")
    record = window._chat_records[worker.interaction_id]
    handle = record.execution_handle
    assert handle is not None
    assert provider_entered.wait(2.0)
    assert worker.control.provider_entry_committed
    assert len(responses.stream_calls) == 1

    assert coordinator.begin_shutdown()
    assert worker.is_stop_requested()
    resume_provider.set()
    assert handle._completed.wait(2.0)  # type: ignore[attr-defined]
    qapp.processEvents()

    from receipt_executor_helpers import drain_runner
    assert drain_runner(runner)

    assert len(responses.stream_calls) == 1
    assert worker.terminal_kind is ChatWorkerTerminalKind.CANCELLED
    assert runner.all_executions_completed()


@pytest.mark.parametrize(
    "revocation_source",
    ["failure", "supersession", "same_character_reactivate"],
)
def test_a2_exact_revocation_after_authorization_observation_denies_provider_entry(
    revocation_source: str,
) -> None:
    coordinator = CharacterActivationCoordinator()
    attempt = make_active(coordinator, "a")
    observed = Event()
    resume = Event()
    results: list[bool] = []
    control = ChatWorkerControl(
        provider_entry_admission=attempt.admission,
        activation_id=attempt.activation_id,
        provider_operation_id=f"race-{revocation_source}",
    )

    def authorization() -> bool:
        observed.set()
        assert resume.wait(2.0)
        return True

    thread = Thread(
        target=lambda: results.append(control.begin_provider_entry(authorization))
    )
    thread.start()
    assert observed.wait(2.0)

    if revocation_source == "failure":
        assert coordinator.report_failure(
            attempt,
            ActivationError(code="race", stage="provider_entry"),
            cleanup_status=ActivationCleanupStatus.COMPLETE,
        )
    else:
        replacement = coordinator.reactivate(
            make_plan("a" if revocation_source == "same_character_reactivate" else "b")
        ).attempt
        assert replacement is not None
        assert replacement.activation_id != attempt.activation_id
        assert replacement.admission is not attempt.admission
        assert replacement.admits_new_work

    assert not attempt.admits_new_work
    resume.set()
    thread.join(2.0)

    assert not thread.is_alive()
    assert results == [False]
    assert not control.provider_entry_committed


def test_a2_provider_entry_commit_wins_before_exact_failure_revocation() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt = make_active(coordinator, "a")
    control = ChatWorkerControl(
        provider_entry_admission=attempt.admission,
        activation_id=attempt.activation_id,
        provider_operation_id="provider-wins",
    )

    assert control.begin_provider_entry(lambda: True)
    assert control.provider_entry_committed
    assert coordinator.report_failure(
        attempt,
        ActivationError(code="after_start", stage="provider_entry"),
        cleanup_status=ActivationCleanupStatus.PENDING,
    )
    assert not attempt.admits_new_work
    assert control.request_stop()
    assert control.request_stop()

    assert control.provider_entry_committed
    assert control.terminal_kind is ChatWorkerTerminalKind.CANCELLED
    assert (
        control.claim_terminal(ChatWorkerTerminalKind.SUCCESS)
        is ChatWorkerTerminalKind.CANCELLED
    )


@pytest.mark.parametrize("_iteration", range(32))
def test_a2_stop_global_close_and_exact_close_have_one_deadlock_free_order(
    _iteration: int,
) -> None:
    coordinator = CharacterActivationCoordinator()
    attempt = make_active(coordinator, "a")
    gate = ChatProviderEntryGate()
    observed = Event()
    resume = Event()
    entry_results: list[bool] = []
    control = ChatWorkerControl(
        gate,
        provider_entry_admission=attempt.admission,
        activation_id=attempt.activation_id,
        provider_operation_id=f"deadlock-{_iteration}",
    )

    def authorization() -> bool:
        observed.set()
        assert resume.wait(2.0)
        return True

    entry = Thread(
        target=lambda: entry_results.append(
            control.begin_provider_entry(authorization)
        )
    )
    entry.start()
    assert observed.wait(2.0)

    stops: list[bool] = []
    closes: list[bool] = []
    stop = Thread(target=lambda: stops.append(control.request_stop()))
    close_global = Thread(target=lambda: closes.append(gate.close()))
    stop.start()
    close_global.start()
    assert attempt.admission.close(attempt.activation_id)
    resume.set()

    for thread in (entry, stop, close_global):
        thread.join(2.0)
        assert not thread.is_alive()

    assert entry_results == [False]
    assert stops == [True]
    assert closes == [True]
    assert not control.provider_entry_committed
    assert control.terminal_kind is ChatWorkerTerminalKind.CANCELLED
