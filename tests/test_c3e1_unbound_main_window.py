"""C-C3 E1: a window starts without character or Chat authority."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication

from app.main_window import MainWindow
from app.models.character_activation import (
    ActivationCleanupStatus,
    ActivationError,
    ActivationId,
    CharacterActivationPlan,
    NoCharacterSnapshot,
    TextOnlySnapshot,
)
from app.models.chat_submission import ChatSubmission
from app.models.chat_timing import ChatTimingMetrics
from app.models.voice_profile import ResolvedNeutralVoiceProfile, ResolvedVoiceProfile
from app.services.activation_owned_chat import (
    ActivationOwnedChatRequest,
    ActivationOwnedChatSubmission,
)
from app.services.app_close_coordinator import AppCloseCoordinator, AppCloseState
from app.services.audio_player import AudioPlayer
from app.services.character_activation_orchestrator import CharacterActivationOrchestrator
from app.services.character_activation_coordinator import (
    ActivationAttempt,
    CharacterActivationCoordinator,
)
from app.services.character_session_manager import CharacterSessionManager
from app.services.tts_service import TtsService
from app.workers.chat_worker import ChatWorker


class RecordingChatService:
    def __init__(self) -> None:
        self.requests: list[str] = []

    def generate_reply(self, text: str, instructions: str | None = None) -> str:
        self.requests.append(text)
        return "reply"


class InlineRunner:
    def start(self, worker: ChatWorker) -> None:
        worker.run()


class HoldingRunner:
    def __init__(self) -> None:
        self.workers: list[ChatWorker] = []

    def start(self, worker: ChatWorker) -> None:
        self.workers.append(worker)


def plan(name: str, *, voice: bool = False) -> CharacterActivationPlan:
    voice_profile = (
        ResolvedVoiceProfile(
            voice_profile_id=f"voice-{name}",
            revision=1,
            neutral=ResolvedNeutralVoiceProfile(
                reference_audio=Path(f"C:/private/{name}.wav"),
                preprocessing={},
                backend_options={},
            ),
        )
        if voice
        else None
    )
    return CharacterActivationPlan(
        name, name.upper(), f"Character {name}", voice_profile, None
    )


def commit(
    coordinator: CharacterActivationCoordinator, name: str, *, voice: bool = False
) -> ActivationAttempt:
    attempt = coordinator.accept(plan(name, voice=voice)).attempt
    assert attempt is not None
    assert coordinator.commit(attempt).outcome.value == "committed"
    return attempt


def submit(window: MainWindow, text: str) -> None:
    window.message_input.setText(text)
    window.send_current_message()


def test_e1_01_clean_coordinator_constructs_unbound(qapp: QApplication) -> None:
    coordinator = CharacterActivationCoordinator()
    window = MainWindow(activation_coordinator=coordinator)
    assert isinstance(coordinator.snapshot, NoCharacterSnapshot)
    assert window.chat_activation is None
    assert coordinator.current is None and coordinator.desired is None
    assert not window.accepts_new_interactions
    assert not window.send_button.isEnabled()
    assert not window.message_input.isEnabled()


def test_e1_02_construction_creates_no_activation_id(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[ActivationId] = []
    original = ActivationId.create

    def record(cls: type[ActivationId]) -> ActivationId:
        value = original()
        created.append(value)
        return value

    monkeypatch.setattr(ActivationId, "create", classmethod(record))
    window = MainWindow()
    window._refresh_chat_panel_state()
    assert window.chat_activation is None
    assert created == []


def test_e1_03_unbound_submission_rejected(qapp: QApplication) -> None:
    service = RecordingChatService()
    runner = HoldingRunner()
    window = MainWindow(chat_service=service, thread_pool=runner)
    submit(window, "unbound")
    assert service.requests == [] and runner.workers == []
    assert window._chat_records == {}
    assert window._latest_chat_submission is None
    assert window._capture_chat_submission(ChatSubmission(1, "direct", 0)) is None


def test_e1_04_commit_then_bind_exact_activation(qapp: QApplication) -> None:
    coordinator = CharacterActivationCoordinator()
    window = MainWindow(activation_coordinator=coordinator)
    attempt = coordinator.accept(plan("a")).attempt
    assert attempt is not None
    assert not window.bind_chat_activation(attempt)
    assert window.chat_activation is None
    assert coordinator.commit(attempt).outcome.value == "committed"
    assert window.chat_activation is None
    late_window = MainWindow(activation_coordinator=coordinator)
    assert late_window.chat_activation is None
    assert window.bind_chat_activation(attempt)
    assert window.chat_activation is attempt
    assert window.chat_activation.activation_id == attempt.activation_id


def test_e1_04_orchestrator_commits_and_binds_unbound_window(
    qapp: QApplication, tmp_path: Path
) -> None:
    window = MainWindow()
    tts = TtsService(output_dir=tmp_path / "tts")
    manager = CharacterSessionManager(tts)
    orchestrator = CharacterActivationOrchestrator(
        window.activation_coordinator,
        manager,
        chat_owner=window,
    )
    result = orchestrator.activate(plan("text"))
    assert result.attempt is not None
    assert window.activation_coordinator.current is result.attempt
    assert window.chat_activation is result.attempt
    assert window.accepts_new_interactions


def test_e1_05_failure_stays_unbound_and_retry_works(qapp: QApplication) -> None:
    coordinator = CharacterActivationCoordinator()
    window = MainWindow(activation_coordinator=coordinator)
    failed = coordinator.accept(plan("a")).attempt
    assert failed is not None
    assert coordinator.report_failure(
        failed,
        ActivationError("failed", "prepare"),
        cleanup_status=ActivationCleanupStatus.NOT_REQUIRED,
    )
    assert window.chat_activation is None
    assert not window.accepts_new_interactions
    retry = coordinator.retry(failed).attempt
    assert retry is not None and retry.activation_id != failed.activation_id
    assert coordinator.commit(retry).outcome.value == "committed"
    assert window.bind_chat_activation(retry)


def test_e1_06_real_text_only_binding_allows_chat_without_runtime(qapp: QApplication) -> None:
    coordinator = CharacterActivationCoordinator()
    service = RecordingChatService()
    window = MainWindow(
        activation_coordinator=coordinator,
        chat_service=service,
        thread_pool=InlineRunner(),
    )
    attempt = commit(coordinator, "text")
    assert isinstance(coordinator.snapshot, TextOnlySnapshot)
    assert attempt.plan.is_text_only
    assert window.bind_chat_activation(attempt)
    submit(window, "hello")
    assert service.requests == ["hello"]
    assert "TEXT: reply" in window.history_edit.toPlainText()
    assert window.speech_pipeline is None


def test_e1_07_stale_a_callbacks_cannot_change_b(qapp: QApplication) -> None:
    coordinator = CharacterActivationCoordinator()
    runner = HoldingRunner()
    window = MainWindow(activation_coordinator=coordinator, thread_pool=runner)
    a = commit(coordinator, "a")
    assert window.bind_chat_activation(a)
    submit(window, "ask A")
    worker = runner.workers[0]
    b = commit(coordinator, "b")
    assert window.bind_chat_activation(b)
    before = window.history_edit.toPlainText()
    worker.signals.raw_delta_ready.emit(worker.interaction_id, "late raw")
    worker.signals.partial_reply_ready.emit(worker.interaction_id, "late delta")
    worker.signals.reply_ready.emit(worker.interaction_id, "late result", ChatTimingMetrics())
    worker.signals.error_occurred.emit(worker.interaction_id, "late failure", ChatTimingMetrics())
    worker.signals.cancelled.emit(worker.interaction_id, ChatTimingMetrics())
    window._on_activation_state_changed(object())
    assert window.chat_activation is b
    assert window.history_edit.toPlainText() == before


def test_e1_08_same_character_reactivation_has_new_identity(qapp: QApplication) -> None:
    coordinator = CharacterActivationCoordinator()
    runner = HoldingRunner()
    window = MainWindow(activation_coordinator=coordinator, thread_pool=runner)
    b1 = commit(coordinator, "b")
    assert window.bind_chat_activation(b1)
    submit(window, "B1")
    worker = runner.workers[0]
    b2 = coordinator.reactivate(plan("b")).attempt
    assert b2 is not None and b2.activation_id != b1.activation_id
    assert coordinator.commit(b2).outcome.value == "committed"
    assert window.bind_chat_activation(b2)
    before = window.history_edit.toPlainText()
    worker.signals.partial_reply_ready.emit(worker.interaction_id, "stale B1")
    worker.signals.reply_ready.emit(worker.interaction_id, "stale B1", ChatTimingMetrics())
    assert window.chat_activation is b2
    assert window.history_edit.toPlainText() == before


def test_e1_09_shutdown_unbound_has_no_phantom_cleanup(
    qapp: QApplication, tmp_path: Path
) -> None:
    tts = TtsService(output_dir=tmp_path / "tts")
    player = AudioPlayer(audio_output=QObject())  # type: ignore[arg-type]
    window = MainWindow(tts_service=tts, audio_player=player)
    assert window.activation_coordinator.current is None

    class App(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.quit_calls = 0

        def quit(self) -> None:
            self.quit_calls += 1

    app = App()
    callbacks: list[Callable[[], None]] = []
    close = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,
        pipeline=window.speech_pipeline,
        playback_queue=window.audio_playback_queue,
        audio_player=player,
        tts_service=tts,
        schedule_soon=callbacks.append,
        schedule_later=lambda _delay, callback: None,
        parent=app,
    )
    close.request_close()
    for _ in range(30):
        if not callbacks:
            break
        callbacks.pop(0)()
    assert close.state is AppCloseState.QUIT_REQUESTED
    assert app.quit_calls == 1
    assert window.chat_activation is None
    assert window.activation_coordinator.current is None


def test_e1_10_shutdown_during_bind_fences_chat(qapp: QApplication) -> None:
    coordinator = CharacterActivationCoordinator()
    window = MainWindow(activation_coordinator=coordinator)
    attempt = commit(coordinator, "a")
    original = window.chat_panel.set_accepting_messages

    def reenter(value: bool) -> None:
        if value:
            window.begin_shutdown()
        original(value)

    window.chat_panel.set_accepting_messages = reenter  # type: ignore[method-assign]
    assert not window.bind_chat_activation(attempt)
    assert window.chat_activation is None
    assert not window.accepts_new_interactions


def test_e1_11_no_op_creates_no_duplicate_binding(qapp: QApplication) -> None:
    coordinator = CharacterActivationCoordinator()
    window = MainWindow(activation_coordinator=coordinator)
    attempt = coordinator.accept(plan("a")).attempt
    assert attempt is not None
    assert coordinator.accept(plan("a")).outcome.value == "no_op"
    assert window.chat_activation is None
    assert coordinator.commit(attempt).outcome.value == "committed"
    assert window.bind_chat_activation(attempt)
    refreshes = 0
    original = window._refresh_chat_panel_state

    def count_refresh() -> None:
        nonlocal refreshes
        refreshes += 1
        original()

    window._refresh_chat_panel_state = count_refresh  # type: ignore[method-assign]
    assert coordinator.accept(plan("a")).outcome.value == "no_op"
    assert window.bind_chat_activation(attempt)
    assert refreshes == 0
    assert window.chat_activation is attempt


def test_e1_12_direct_backend_submission_before_bind_fails_closed(
    qapp: QApplication, tmp_path: Path
) -> None:
    coordinator = CharacterActivationCoordinator()
    runner = HoldingRunner()
    tts = TtsService(output_dir=tmp_path / "tts")
    player = AudioPlayer(audio_output=QObject())  # type: ignore[arg-type]
    window = MainWindow(
        activation_coordinator=coordinator,
        thread_pool=runner,
        tts_service=tts,
        audio_player=player,
    )
    attempt = coordinator.accept(plan("a")).attempt
    assert attempt is not None
    submission = ChatSubmission(1, "direct", 0)
    owner = ActivationOwnedChatSubmission(1, "direct", 0, attempt)
    window._on_owned_message_submitted(submission, owner)
    assert window._chat_records == {} and runner.workers == []
    request = ActivationOwnedChatRequest("forged", attempt)
    assert not window._chat_provider_start_authorized(request)
    pipeline = window.speech_pipeline
    assert pipeline is not None
    assert not pipeline.begin_interaction(
        "forged", chat_request=request, reference_audio=tmp_path / "unused.wav"
    )


def test_e1_1000_plus_deterministic_bind_unbind_stress(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_create = ActivationId.create
    created = 0
    accepted = 0
    binds = 0
    stale_mutations = 0
    unbound_provider_starts = 0
    duplicate_bind_events = 0
    shutdown_new_work = 0

    def count_create(cls: type[ActivationId]) -> ActivationId:
        nonlocal created
        created += 1
        return original_create()

    monkeypatch.setattr(ActivationId, "create", classmethod(count_create))
    for index in range(200):
        coordinator = CharacterActivationCoordinator()
        service = RecordingChatService()
        runner = HoldingRunner()
        before_construction = created
        window = MainWindow(
            activation_coordinator=coordinator,
            chat_service=service,
            thread_pool=runner,
        )
        assert created == before_construction
        submit(window, "unbound")
        unbound_provider_starts += len(service.requests)

        failed = coordinator.accept(plan("failed")).attempt
        accepted += 1
        assert failed is not None
        assert coordinator.report_failure(
            failed,
            ActivationError("failed", "prepare"),
            cleanup_status=ActivationCleanupStatus.NOT_REQUIRED,
        )
        assert window.chat_activation is None
        retry = coordinator.retry(failed).attempt
        accepted += 1
        assert retry is not None
        assert coordinator.commit(retry).outcome.value == "committed"
        assert window.bind_chat_activation(retry)
        binds += 1
        submit(window, "owned by retry")
        stale_worker = runner.workers[0]

        for name, voice in (("a", True), ("b", False), ("c", True)):
            attempt = coordinator.accept(plan(name, voice=voice)).attempt
            accepted += 1
            assert attempt is not None
            assert window.chat_activation is None
            submit(window, "between bindings")
            unbound_provider_starts += len(service.requests)
            assert coordinator.commit(attempt).outcome.value == "committed"
            assert window.chat_activation is None
            assert window.bind_chat_activation(attempt)
            assert window.chat_activation is coordinator.current is attempt
            binds += 1
            before = window.history_edit.toPlainText()
            stale_worker.signals.partial_reply_ready.emit(
                stale_worker.interaction_id, "stale"
            )
            stale_worker.signals.reply_ready.emit(
                stale_worker.interaction_id, "stale", ChatTimingMetrics()
            )
            stale_mutations += int(window.history_edit.toPlainText() != before)

        b1 = coordinator.accept(plan("b", voice=True)).attempt
        accepted += 1
        assert b1 is not None
        assert coordinator.commit(b1).outcome.value == "committed"
        assert window.bind_chat_activation(b1)
        binds += 1
        b2 = coordinator.reactivate(plan("b", voice=True)).attempt
        accepted += 1
        assert b2 is not None and b2.activation_id != b1.activation_id
        assert coordinator.commit(b2).outcome.value == "committed"
        assert window.bind_chat_activation(b2)
        binds += 1
        c = coordinator.accept(plan("c")).attempt
        accepted += 1
        assert c is not None
        assert coordinator.commit(c).outcome.value == "committed"
        assert window.bind_chat_activation(c)
        binds += 1
        assert coordinator.accept(plan("c")).outcome.value == "no_op"
        before_bind = window.chat_activation
        assert window.bind_chat_activation(c)
        duplicate_bind_events += int(window.chat_activation is not before_bind)

        if index % 2 == 0:
            pending = coordinator.accept(plan("pending")).attempt
            accepted += 1
            assert pending is not None and window.chat_activation is None
            window.begin_shutdown()
        else:
            target = coordinator.accept(plan("during-bind")).attempt
            accepted += 1
            assert target is not None
            assert coordinator.commit(target).outcome.value == "committed"
            original_refresh = window._refresh_chat_panel_state

            def shutdown_during_refresh() -> None:
                if window.chat_activation is target and not coordinator.shutdown_started:
                    window.begin_shutdown()
                original_refresh()

            window._refresh_chat_panel_state = shutdown_during_refresh  # type: ignore[method-assign]
            assert not window.bind_chat_activation(target)
        records_before = len(window._chat_records)
        submit(window, "after shutdown")
        shutdown_new_work += int(len(window._chat_records) != records_before)
        assert window.chat_activation is None

    assert binds >= 1000
    assert created == accepted
    assert unbound_provider_starts == 0
    assert stale_mutations == 0
    assert duplicate_bind_events == 0
    assert shutdown_new_work == 0
