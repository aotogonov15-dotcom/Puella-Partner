from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from threading import get_ident
from typing import Callable

import pytest
from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QEventLoop,
    QObject,
    QProcess,
    QThread,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main_window import MainWindow
from app.models.character_activation import CharacterActivationPlan
from app.models.character_profile import CharacterProfile
from app.models.voice_profile import ResolvedNeutralVoiceProfile, ResolvedVoiceProfile
from app.models.character_session import (
    CharacterPreloadAttemptPhase,
    CharacterSessionState,
)
from app.services.app_close_coordinator import (
    AppCloseCoordinator,
    AppCloseState,
    AppShutdownState,
)
from app.services.activation_owned_chat import ActivationOwnedChatRequest
from app.services.audio_playback_queue import AudioPlaybackQueue
from app.services.audio_player import AudioPlayer
from app.services.character_activation_orchestrator import (
    CharacterActivationOrchestrator,
)
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.character_session_manager import CharacterSessionManager
from app.services.openai_chat_service import (
    OpenAIChatServiceCancelled,
    OpenAIChatServiceError,
)
from app.services.owned_wav_registry import DEFAULT_CLEANUP_RETRY_DELAYS_MS
from app.services.tts_service import (
    TtsAcceptedRequestIdentity,
    TtsCharacterVoice,
    TtsFailure,
    TtsPreparedVoiceBindingInvalidated,
    TtsRuntimeLost,
    TtsRuntimeRetired,
    TtsService,
    TtsFakeWorkerLaunch,
)
from app.services.voice_profile_loader import VoiceProfileLoader
from test_assistant_speech_pipeline import publish_test_readiness




def make_activated_window(**kwargs: object) -> MainWindow:
    """Supply an explicit committed activation to Chat-dependent C-C6 tests."""
    test_voice_authority = bool(kwargs.pop("test_voice_authority", False))
    coordinator = CharacterActivationCoordinator()
    voice = (
        ResolvedVoiceProfile(
            "test-voice", 1,
            ResolvedNeutralVoiceProfile(Path("voice.wav"), {}, {}),
        )
        if test_voice_authority else None
    )
    attempt = coordinator.accept(
        CharacterActivationPlan(
            character_id="default",
            display_name="まどか",
            instructions="You are Madoka.",
            voice_profile=voice,
            character_lora=None,
        )
    ).attempt
    assert attempt is not None
    assert coordinator.commit(attempt).outcome.value == "committed"
    if voice is not None:
        attempt.voice_authority.bind_readiness(lambda: True)
        publish_test_readiness(attempt)
    return MainWindow(
        **kwargs,
        activation_coordinator=coordinator,
        chat_activation=attempt,
    )


class ManualScheduler:
    def __init__(self) -> None:
        self.soon: deque[Callable[[], None]] = deque()
        self.later: deque[tuple[int, Callable[[], None]]] = deque()
        self.retry_events_scheduled = 0
        self.max_retry_pending = 0

    def schedule_soon(self, callback: Callable[[], None]) -> None:
        self.soon.append(callback)

    def schedule_later(
        self,
        delay_ms: int,
        callback: Callable[[], None],
    ) -> None:
        self.later.append((delay_ms, callback))
        if callback.__name__ == "_run_scheduled_retry":
            self.retry_events_scheduled += 1
            self.max_retry_pending = max(
                self.max_retry_pending,
                sum(
                    event.__name__ == "_run_scheduled_retry"
                    for _, event in self.later
                ),
            )

    def run_next(self) -> None:
        self.soon.popleft()()

    def run_all(self) -> None:
        count = 0
        while self.soon:
            count += 1
            assert count < 50, "zero-tick shutdown scheduling loop"
            self.run_next()

    def fire_diagnostic(self) -> int:
        delay_ms, callback = self.later.popleft()
        callback()
        return delay_ms

    def fire_retry(self) -> int:
        assert self.later, "shutdown retry was not scheduled"
        delay_ms, callback = self.later.pop()
        assert callback.__name__ == "_run_scheduled_retry"
        callback()
        return delay_ms


class RecordingApplication(QObject):
    def __init__(self) -> None:
        super().__init__()
        self.quit_calls = 0

    def quit(self) -> None:
        self.quit_calls += 1


class ActiveTtsCloseApplication(RecordingApplication):
    """Only the active-TTS fixture's Qt roots; AppClose still owns shutdown.

    A simulated quit leaves the real QApplication running. Its native parent
    therefore pins this Python graph across body failures and cyclic GC until
    the existing physical barrier permits GUI-thread disposal.
    """
    def __init__(self, gui):
        if QThread.currentThread() != gui.thread():
            raise RuntimeError('fixture construction requires GUI thread')
        super().__init__()
        self.setParent(gui)
        self.gui, self.gui_ident = gui, get_ident()
        self.roots = ()
        self.window = self.player = self.tts = self.coordinator = None
        self.qt_disposed = self.body_finished = self.disposal_queued = False
        self.disposal_error = None
        self._deletion_started = []

    def quit(self):
        self._require_gui()
        super().quit()
        self.schedule_disposal()

    def finish_body(self):
        self._require_gui()
        if self.qt_disposed:
            return
        self.body_finished = True
        self.coordinator.request_close()  # same owner, never bypass UNKNOWN
        self.schedule_disposal()

    def schedule_disposal(self, delay_ms=0):
        self._require_gui()
        if (self.qt_disposed or self.disposal_queued or not isValid(self.gui)
                or QCoreApplication.closingDown()):
            return
        self.disposal_queued = True
        def dispatch(owned=self):
            owned.disposal_queued = False
            try:
                complete = owned.dispose_roots()
            except Exception as error:
                owned.disposal_error = type(error).__name__
                complete = False
            if not complete and owned.body_finished and owned.quit_calls == 1:
                owned.schedule_disposal(50)  # exact Qt duty, never restart work
        QTimer.singleShot(delay_ms, self.gui, dispatch)

    def _require_gui(self):
        if get_ident() != self.gui_ident:
            raise RuntimeError('fixture Qt disposal requires GUI thread')

    def dispose_roots(self):
        self._require_gui()
        if self.qt_disposed:
            return True
        if (not self.body_finished or not isValid(self.gui)
                or QCoreApplication.closingDown()):
            return False
        close = self.coordinator
        if not self._deletion_started:
            if (self.quit_calls != 1 or close.state is not AppCloseState.QUIT_REQUESTED
                    or close._progress_in_flight or not close._final_ready()):
                return False
        # Once deletion begins, shutdown admission is closed and physical
        # return is settled. Preserve the exact targets through return loss.
        from app.product_composition import ProductComposition
        for root in self.roots:
            started = any(owned is root for owned in self._deletion_started)
            if not isValid(root) and not started:
                self.disposal_error = 'unobserved_native_loss'
                return False
            if not started:
                self._deletion_started.append(root)
            try:
                ProductComposition._delete(root)  # TTS also rechecks its barrier
            except Exception as error:
                self.disposal_error = type(error).__name__
            if isValid(root):
                return False  # delete requested is not physical disposal
        self.qt_disposed = True
        self.roots = ()
        self._deletion_started.clear()
        self.window = self.player = self.tts = self.coordinator = None
        return True


class DeferredDeleteMediaPlayer(QObject):
    errorOccurred = Signal(object, str)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    positionChanged = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self.release_error: Exception | None = None

    def setAudioOutput(self, _output: object) -> None:
        pass

    def setSource(self, source: QUrl) -> None:
        if source.isEmpty() and self.release_error is not None:
            raise self.release_error

    def play(self) -> None:
        self.playbackStateChanged.emit(
            QMediaPlayer.PlaybackState.PlayingState
        )

    def stop(self) -> None:
        pass

    def deleteLater(self) -> None:  # noqa: N802
        QObject.deleteLater(self)


def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_ms: int = 5_000,
) -> None:
    elapsed = 0
    while not predicate() and elapsed < timeout_ms:
        QTest.qWait(5)
        elapsed += 5
    assert predicate()


def wait_for_signal_condition(
    signal,
    predicate: Callable[[], bool],
    *,
    timeout_ms: int = 5_000,
) -> None:
    """Wait for a Qt-owned condition without correctness sleeps."""

    if predicate():
        return
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)

    def check_condition(*_args: object) -> None:
        if predicate():
            loop.quit()

    signal.connect(check_condition)
    timer.timeout.connect(loop.quit)
    timer.start(timeout_ms)
    QTimer.singleShot(0, check_condition)
    try:
        loop.exec()
    finally:
        timer.stop()
        signal.disconnect(check_condition)
    assert predicate(), "condition was not reached before signal timeout"


def make_character_manager(
    service: TtsService,
    tmp_path: Path,
) -> tuple[CharacterSessionManager, CharacterProfile]:
    profile_root = tmp_path / "manager-voices"
    asset_root = tmp_path / "manager-private"
    reference = asset_root / "a" / "reference.wav"
    reference.parent.mkdir(parents=True)
    reference.write_bytes(b"a")
    profile_root.mkdir()
    (profile_root / "voice-a.json").write_text(
        json.dumps(
            {
                "voice_profile_id": "voice-a",
                "revision": 1,
                "neutral": {
                    "reference_audio": "a/reference.wav",
                    "preprocessing": {},
                    "backend_options": {},
                },
            }
        ),
        encoding="utf-8",
    )
    profile = CharacterProfile(
        character_id="a",
        display_name="a",
        first_person="私",
        personality=[],
        speaking_style=[],
        relationship="partner",
        response_rules=[],
        voice_profile_id="voice-a",
    )
    manager = CharacterSessionManager(
        service,
        voice_profile_loader=VoiceProfileLoader(
            profile_root,
            asset_root=asset_root,
        ),
    )
    return manager, profile


class FakeWindow(QObject):
    close_requested = Signal()
    chat_quiescence_changed = Signal()

    def __init__(
        self,
        order: list[str],
        *,
        quiescent: bool = True,
        complete_on_stop: bool = True,
    ) -> None:
        super().__init__()
        self._order = order
        self._quiescent = quiescent
        self._complete_on_stop = complete_on_stop
        self.is_closing = False
        self.accepts_new_interactions = True
        self.authorize_calls = 0
        self.close_calls = 0
        self.statuses: list[tuple[str, tuple[str, ...]]] = []
        self.on_begin: Callable[[], None] | None = None
        self.on_stop: Callable[[], None] | None = None

    @property
    def chat_quiescent(self) -> bool:
        return self._quiescent

    def close_admission(self) -> None:
        self.is_closing = True
        self.accepts_new_interactions = False

    def begin_shutdown(self) -> None:
        self._order.append("chat_admission")
        self.close_admission()
        if self.on_begin is not None:
            self.on_begin()

    def stop_all_chat_workers(self) -> None:
        self._order.append("chat_stop")
        if self.on_stop is not None:
            self.on_stop()
        if self._complete_on_stop:
            self._quiescent = True
        self.chat_quiescence_changed.emit()

    def complete(self) -> None:
        self._quiescent = True
        self.chat_quiescence_changed.emit()

    def authorize_final_close(self) -> None:
        self.authorize_calls += 1

    def close(self) -> None:
        self.close_calls += 1

    def show_shutdown_status(
        self,
        state: str,
        owners: tuple[str, ...],
    ) -> None:
        self.statuses.append((state, owners))


class FakeOwner(QObject):
    quiescence_changed = Signal()

    def __init__(
        self,
        name: str,
        gate_name: str,
        order: list[str],
        *,
        quiescent: bool = True,
        complete_on_shutdown: bool = True,
    ) -> None:
        super().__init__()
        self.name = name
        self.gate_name = gate_name
        self._order = order
        self._quiescent = quiescent
        self.complete_on_shutdown = complete_on_shutdown
        self.shutdown_failures = 0
        self.on_shutdown: Callable[[], None] | None = None
        setattr(self, gate_name, True)

    def is_quiescent(self) -> bool:
        return self._quiescent

    def close_admission(self) -> None:
        setattr(self, self.gate_name, False)

    def shutdown(self) -> None:
        self._order.append(self.name)
        if self.shutdown_failures:
            self.shutdown_failures -= 1
            raise RuntimeError(f"{self.name} shutdown failed")
        self.close_admission()
        if self.on_shutdown is not None:
            self.on_shutdown()
        if self.complete_on_shutdown:
            self._quiescent = True
        self.quiescence_changed.emit()

    def set_busy(self) -> None:
        self._quiescent = False
        self.quiescence_changed.emit()

    def complete(self) -> None:
        self._quiescent = True
        self.quiescence_changed.emit()


class FakeTtsService(QObject):
    quiescence_changed = Signal()

    def __init__(
        self,
        order: list[str],
        *,
        quiescent: bool = True,
        complete_on_shutdown: bool = True,
        registry_exists: bool = False,
    ) -> None:
        super().__init__()
        self._order = order
        self._quiescent = quiescent
        self.complete_on_shutdown = complete_on_shutdown
        self.is_closing = False
        self.registry_exists = registry_exists
        self.registry_safe = not registry_exists
        self.registry_closed = not registry_exists
        self.registry_close_succeeds = True
        self.registry_close_exception: Exception | None = None
        self.close_calls = 0
        self.accepts_new_requests = True
        self.maintenance_pending = False
        self.maintenance_fault = False
        self.maintenance_retry_calls = 0

    def is_quiescent(self) -> bool:
        return self._quiescent

    def close_admission(self) -> None:
        self.accepts_new_requests = False

    def retry_shutdown_maintenance(self) -> None:
        self.maintenance_retry_calls += 1
        if self.maintenance_pending and not self.maintenance_fault:
            self.maintenance_pending = False
            self.registry_safe = True
        self.quiescence_changed.emit()

    @property
    def shutdown_maintenance_retry_needed(self) -> bool:
        return self.maintenance_pending

    @property
    def owned_wav_registry_closed(self) -> bool:
        return self.registry_closed

    def can_close_owned_wav_registry(self) -> bool:
        return self.registry_safe or self.registry_closed

    def close_owned_wav_registry(self) -> bool:
        self.close_calls += 1
        if self.registry_close_exception is not None:
            raise self.registry_close_exception
        if self.registry_close_succeeds:
            self.registry_closed = True
        self.quiescence_changed.emit()
        return self.registry_close_succeeds

    def shutdown(self) -> None:
        self._order.append("tts")
        self.close_admission()
        self.is_closing = True
        if self.complete_on_shutdown:
            self._quiescent = True
        self.quiescence_changed.emit()

    def complete(self) -> None:
        self._quiescent = True
        self.quiescence_changed.emit()


@dataclass
class Harness:
    app: RecordingApplication
    scheduler: ManualScheduler
    window: FakeWindow
    pipeline: FakeOwner
    queue: FakeOwner
    player: FakeOwner
    tts: FakeTtsService
    coordinator: AppCloseCoordinator
    order: list[str]


def make_harness(
    qapp: QApplication,
    *,
    blocked_owner: str | None = None,
    registry_exists: bool = False,
    persistence=None,
) -> Harness:
    order: list[str] = []
    scheduler = ManualScheduler()
    app = RecordingApplication()
    window = FakeWindow(
        order,
        quiescent=blocked_owner != "chat",
        complete_on_stop=blocked_owner != "chat",
    )
    pipeline = FakeOwner(
        "pipeline",
        "accepts_new_interactions",
        order,
        quiescent=blocked_owner != "pipeline",
        complete_on_shutdown=blocked_owner != "pipeline",
    )
    queue = FakeOwner(
        "queue",
        "accepts_new_items",
        order,
        quiescent=blocked_owner != "queue",
        complete_on_shutdown=blocked_owner != "queue",
    )
    player = FakeOwner(
        "player",
        "accepts_new_playback",
        order,
        quiescent=blocked_owner != "player",
        complete_on_shutdown=blocked_owner != "player",
    )
    tts = FakeTtsService(
        order,
        quiescent=blocked_owner != "tts",
        complete_on_shutdown=blocked_owner != "tts",
        registry_exists=registry_exists,
    )
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,  # type: ignore[arg-type]
        persistence=persistence,
        blocked_diagnostic_ms=1234,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    return Harness(
        app,
        scheduler,
        window,
        pipeline,
        queue,
        player,
        tts,
        coordinator,
        order,
    )


def test_idle_close_commits_gates_then_quits_exactly_once(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    states: list[AppCloseState] = []
    harness.coordinator.state_changed.connect(states.append)

    harness.window.close_requested.emit()

    assert harness.coordinator.state is AppCloseState.DRAINING
    assert harness.coordinator.is_closing
    assert harness.app.quit_calls == 0
    assert harness.order == [
        "chat_admission",
        "pipeline",
        "chat_stop",
        "queue",
        "player",
        "tts",
    ]
    assert not harness.window.accepts_new_interactions
    assert not harness.pipeline.accepts_new_interactions
    assert not harness.queue.accepts_new_items
    assert not harness.player.accepts_new_playback
    assert harness.tts.is_closing

    harness.scheduler.run_all()

    assert states == [
        AppCloseState.DRAINING,
        AppCloseState.QUIESCENT,
        AppCloseState.QUIT_REQUESTED,
    ]
    assert harness.app.quit_calls == 1
    assert harness.window.authorize_calls == 1
    assert harness.window.close_calls == 1


@pytest.mark.parametrize("owner_name", ["chat", "pipeline", "queue", "player", "tts"])
def test_completion_barrier_waits_for_each_owner_then_recovers(
    qapp: QApplication,
    owner_name: str,
) -> None:
    harness = make_harness(qapp, blocked_owner=owner_name)
    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert harness.coordinator.state is AppCloseState.DRAINING
    assert harness.coordinator.blocking_owners == (owner_name,)
    assert harness.app.quit_calls == 0

    owner = harness.window if owner_name == "chat" else getattr(harness, owner_name)
    owner.complete()
    harness.scheduler.run_all()

    assert harness.coordinator.state is AppCloseState.QUIT_REQUESTED
    assert harness.app.quit_calls == 1


def test_synchronous_completion_cannot_quit_during_shutdown_initialization(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    observations: list[tuple[AppCloseState, int, tuple[str, ...]]] = []
    for owner in (harness.pipeline, harness.queue, harness.player, harness.tts):
        owner.quiescence_changed.connect(
            lambda: observations.append(
                (
                    harness.coordinator.state,
                    harness.app.quit_calls,
                    tuple(harness.order),
                )
            )
        )

    harness.coordinator.request_close()

    assert observations
    assert all(state is AppCloseState.DRAINING for state, _quit, _order in observations)
    assert all(quit_calls == 0 for _state, quit_calls, _order in observations)
    assert harness.order[-1] == "tts"
    assert harness.app.quit_calls == 0
    harness.scheduler.run_all()
    assert harness.app.quit_calls == 1


def test_nested_completion_during_owner_callback_is_coalesced(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    harness.pipeline.on_shutdown = harness.player.complete
    harness.window.on_stop = harness.queue.complete

    harness.coordinator.request_close()

    assert len(harness.scheduler.soon) == 1
    assert harness.app.quit_calls == 0
    harness.scheduler.run_all()
    assert harness.app.quit_calls == 1


def test_global_closing_state_and_owner_gates_precede_shutdown_callbacks(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    observations: list[tuple[AppCloseState, bool, bool]] = []
    harness.pipeline.on_shutdown = lambda: observations.append(
        (
            harness.coordinator.state,
            harness.window.is_closing,
            harness.pipeline.accepts_new_interactions,
        )
    )
    harness.window.on_stop = lambda: observations.append(
        (
            harness.coordinator.state,
            harness.window.is_closing,
            harness.pipeline.accepts_new_interactions,
        )
    )

    harness.coordinator.request_close()

    assert observations == [
        (AppCloseState.DRAINING, True, False),
        (AppCloseState.DRAINING, True, False),
    ]


@pytest.mark.parametrize("_iteration", range(10))
def test_first_state_callback_observes_every_normal_admission_gate_closed(
    qapp: QApplication,
    _iteration: int,
) -> None:
    harness = make_harness(qapp)
    observations: list[tuple[bool, bool, bool, bool, bool]] = []

    def attack_from_first_callback(_state: AppCloseState) -> None:
        if observations:
            return
        observations.append(
            (
                harness.window.accepts_new_interactions,
                harness.pipeline.accepts_new_interactions,
                harness.queue.accepts_new_items,
                harness.player.accepts_new_playback,
                harness.tts.accepts_new_requests,
            )
        )

    harness.coordinator.state_changed.connect(attack_from_first_callback)
    harness.coordinator.request_close()

    assert observations == [(False, False, False, False, False)]
    harness.scheduler.run_all()
    assert harness.app.quit_calls == 1


def test_reentrant_close_during_first_owner_callback_does_not_restart_shutdown(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    harness.window.on_begin = harness.coordinator.request_close

    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert harness.order == [
        "chat_admission",
        "pipeline",
        "chat_stop",
        "queue",
        "player",
        "tts",
    ]
    assert harness.app.quit_calls == 1


def test_double_close_and_duplicate_notifications_still_quit_once(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)

    harness.coordinator.request_close()
    harness.coordinator.request_close()
    harness.pipeline.quiescence_changed.emit()
    harness.pipeline.quiescence_changed.emit()
    harness.scheduler.run_all()
    harness.coordinator.request_close()
    harness.tts.quiescence_changed.emit()
    harness.scheduler.run_all()

    assert harness.order.count("pipeline") == 1
    assert harness.app.quit_calls == 1
    assert harness.window.close_calls == 1


def test_duplicate_completion_after_quit_is_queued_does_not_duplicate_quit(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    harness.coordinator.request_close()
    harness.scheduler.run_next()
    assert harness.coordinator.state is AppCloseState.QUIESCENT

    harness.pipeline.quiescence_changed.emit()
    harness.tts.quiescence_changed.emit()
    harness.scheduler.run_all()

    assert harness.coordinator.state is AppCloseState.QUIT_REQUESTED
    assert harness.app.quit_calls == 1


def test_already_quiescent_before_subscription_is_found_by_predicate_recheck(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)

    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert harness.coordinator.state is AppCloseState.QUIT_REQUESTED
    assert harness.app.quit_calls == 1


def test_queued_quit_rechecks_predicates_and_defers_if_drain_work_appears(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    harness.coordinator.request_close()
    harness.scheduler.run_next()

    assert harness.coordinator.state is AppCloseState.QUIESCENT
    assert harness.app.quit_calls == 0

    harness.player.set_busy()
    harness.scheduler.run_next()

    assert harness.coordinator.state is AppCloseState.DRAINING
    assert harness.app.quit_calls == 0
    harness.scheduler.run_all()
    assert harness.app.quit_calls == 0

    harness.player.complete()
    harness.scheduler.run_all()
    assert harness.app.quit_calls == 1


@pytest.mark.parametrize("owner_name", ["chat", "player", "tts"])
def test_stalled_physical_owner_becomes_blocked_without_forced_exit_and_recovers(
    qapp: QApplication,
    owner_name: str,
) -> None:
    harness = make_harness(qapp, blocked_owner=owner_name)
    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert harness.scheduler.fire_diagnostic() == 1234
    harness.scheduler.run_all()

    assert harness.coordinator.state is AppCloseState.BLOCKED
    assert harness.coordinator.blocking_owners == (owner_name,)
    assert harness.app.quit_calls == 0

    owner = harness.window if owner_name == "chat" else getattr(harness, owner_name)
    owner.complete()
    harness.scheduler.run_all()

    assert harness.coordinator.state is AppCloseState.QUIT_REQUESTED
    assert harness.app.quit_calls == 1


def test_registry_pending_persistence_blocks_close_until_late_completion(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp, registry_exists=True)
    harness.tts.registry_safe = False

    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert harness.tts.close_calls == 0
    assert harness.coordinator.blocking_owners == ("registry",)
    assert harness.app.quit_calls == 0
    harness.scheduler.fire_diagnostic()
    harness.scheduler.run_all()
    assert harness.coordinator.state is AppCloseState.BLOCKED

    harness.tts.registry_safe = True
    harness.tts.quiescence_changed.emit()
    harness.scheduler.run_all()

    assert harness.tts.close_calls == 1
    assert harness.tts.registry_closed
    assert harness.app.quit_calls == 1


@pytest.mark.parametrize("_iteration", range(10))
def test_explicit_close_re_drives_exhausted_registry_maintenance_and_quits_once(
    qapp: QApplication,
    _iteration: int,
) -> None:
    harness = make_harness(qapp, registry_exists=True)
    harness.tts.registry_safe = False
    harness.tts.maintenance_pending = True
    harness.tts.maintenance_fault = True

    harness.coordinator.request_close()
    harness.scheduler.run_all()
    harness.scheduler.fire_diagnostic()
    harness.scheduler.run_all()

    assert harness.coordinator.state is AppCloseState.BLOCKED
    assert harness.coordinator.blocking_owners == ("registry",)
    assert harness.app.quit_calls == 0

    harness.tts.maintenance_fault = False
    harness.coordinator.request_close()
    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert harness.tts.maintenance_retry_calls >= 1
    assert not harness.tts.maintenance_pending
    assert harness.tts.registry_closed
    assert harness.coordinator.state is AppCloseState.QUIT_REQUESTED
    assert harness.app.quit_calls == 1

    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert harness.app.quit_calls == 1


@pytest.mark.parametrize("_iteration", range(10))
def test_real_registry_retry_exhaustion_recovers_through_tts_owner_api(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _iteration: int,
) -> None:
    order: list[str] = []
    scheduler = ManualScheduler()
    app = RecordingApplication()
    window = FakeWindow(order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", order)
    queue = FakeOwner("queue", "accepts_new_items", order)
    player = FakeOwner("player", "accepts_new_playback", order)
    tts = TtsService(output_dir=tmp_path / f"registry-recovery-{_iteration}")
    registry = tts.owned_wavs
    maintenance: deque[tuple[int, Callable[[], None]]] = deque()
    registry._cleanup_retry_scheduler = (
        lambda delay_ms, callback: maintenance.append((delay_ms, callback))
    )
    registry.reserve("owned")
    original_persist = registry._persist
    storage_available = False

    def fail_cleanup_persistence() -> None:
        record = registry.get("owned")
        if (
            record is not None
            and record.cleanup_requested
            and not storage_available
        ):
            raise OSError("manifest unavailable")
        original_persist()

    monkeypatch.setattr(registry, "_persist", fail_cleanup_persistence)
    assert not registry.request_cleanup("owned")
    retry_delays: list[int] = []
    while maintenance:
        delay_ms, callback = maintenance.popleft()
        retry_delays.append(delay_ms)
        callback()

    assert retry_delays == list(DEFAULT_CLEANUP_RETRY_DELAYS_MS)
    assert registry.pending_responsibility_keys

    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        blocked_diagnostic_ms=1234,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    coordinator.request_close()
    scheduler.run_all()
    scheduler.fire_diagnostic()
    scheduler.run_all()

    assert coordinator.state is AppCloseState.BLOCKED
    assert coordinator.blocking_owners == ("registry",)
    assert app.quit_calls == 0

    storage_available = True
    coordinator.request_close()
    coordinator.request_close()
    scheduler.run_all()

    assert not registry.pending_responsibility_keys
    assert registry.is_closed
    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert app.quit_calls == 1


@pytest.mark.parametrize("_iteration", range(10))
def test_real_producers_reject_work_in_first_global_state_callback(
    qapp: QApplication,
    tmp_path: Path,
    _iteration: int,
) -> None:
    reference = tmp_path / f"admission-reference-{_iteration}.wav"
    reference.write_bytes(b"reference")
    tts = TtsService(output_dir=tmp_path / f"admission-tts-{_iteration}")
    player = AudioPlayer(audio_output=QObject())  # type: ignore[arg-type]
    window = MainWindow(tts_service=tts, audio_player=player)
    pipeline = window.speech_pipeline
    queue = window.audio_playback_queue
    assert pipeline is not None
    assert queue is not None
    app = RecordingApplication()
    scheduler = ManualScheduler()
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,
        pipeline=pipeline,
        playback_queue=queue,
        audio_player=player,
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    observations: list[tuple[bool, ...]] = []

    def attack_from_first_callback(_state: AppCloseState) -> None:
        if observations:
            return
        chat_count = len(window._chat_records)
        window.message_input.setText("late submit")
        window.send_current_message()
        pipeline_begin_rejected = not pipeline.begin_interaction(
            "late-pipeline",
            chat_request=None,
            reference_audio=reference,
        )
        try:
            queue.enqueue(reference, item_id="late-queue")
        except RuntimeError:
            queue_rejected = True
        else:
            queue_rejected = False
        player_rejected = not player.play(reference, playback_id="late-player")
        accepted_before = len(tts._accepted_requests)
        tts.generate("late generate", reference, request_id="late-generate")
        tts.preload(reference, request_id="late-preload")
        tts_rejected = len(tts._accepted_requests) == accepted_before
        openai_rejected = False
        try:
            window._chat_service.generate_reply("late OpenAI request")
        except OpenAIChatServiceCancelled:
            openai_rejected = True
        maintenance_allowed = True
        try:
            tts.retry_shutdown_maintenance()
        except Exception:
            maintenance_allowed = False
        observations.append(
            (
                not window.accepts_new_interactions,
                len(window._chat_records) == chat_count,
                pipeline_begin_rejected,
                queue_rejected,
                player_rejected,
                tts_rejected,
                openai_rejected,
                maintenance_allowed,
            )
        )

    coordinator.state_changed.connect(attack_from_first_callback)
    coordinator.request_close()

    assert observations == [(True, True, True, True, True, True, True, True)]
    assert not pipeline.accepts_new_interactions
    assert not queue.accepts_new_items
    assert not player.accepts_new_playback
    assert not tts.accepts_new_requests
    scheduler.run_all()
    assert app.quit_calls == 1


def test_c6f4_initial_chat_shutdown_callback_cannot_start_tts(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider closer reenters before shutdown's later owner steps."""

    class ReentrantChatService:
        def __init__(self) -> None:
            self.on_close: Callable[[], None] | None = None

        def close_admission(self) -> None:
            assert self.on_close is not None
            self.on_close()

    chat = ReentrantChatService()
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "c6f4-output",
    )
    process_starts: list[str] = []
    monkeypatch.setattr(tts._process, "start", lambda: process_starts.append("start"))
    player = AudioPlayer(audio_output=QObject())  # type: ignore[arg-type]
    window = make_activated_window(
        chat_service=chat,  # type: ignore[arg-type]
        tts_service=tts,
        audio_player=player,
    )
    pipeline = window.speech_pipeline
    queue = window.audio_playback_queue
    assert pipeline is not None and queue is not None
    app = RecordingApplication()
    scheduler = ManualScheduler()
    close = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,
        pipeline=pipeline,
        playback_queue=queue,
        audio_player=player,
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    accepted: list[TtsAcceptedRequestIdentity] = []
    tts.generation_request_accepted.connect(accepted.append)
    reference = tmp_path / "c6f4-reference.wav"
    reference.write_bytes(b"reference")
    observations: list[tuple[AppShutdownState, bool, int, int, int, int]] = []
    initial_activation = window.chat_activation
    assert initial_activation is not None

    def reenter_from_chat_shutdown() -> None:
        # The scheduled TTS continuation may run in a nested Qt event loop
        # before the provider callback returns to the close coordinator.
        tts.generate("late speech", request_id="c6f4-late", no_ref=True)
        tts._run_dispatch()
        speech_accepted = pipeline.begin_interaction(
            "c6f4-speech", chat_request=None, reference_audio=reference
        )
        tts.preload(reference, request_id="c6f4-preload")
        tts.claim_character(
            "c6f4-session", "c6f4-runtime", TtsCharacterVoice.base(),
            worker_generation=1, request_id="c6f4-claim",
        )
        tts.prepare_voice(reference, request_id="c6f4-prepare")
        for index in range(20):
            tts.generate(
                "late storm", request_id=f"c6f4-storm-{index}", no_ref=True
            )
        tts._run_dispatch()
        activation_result = window.activation_coordinator.accept(
            initial_activation.plan
        )
        window.message_input.setText("late chat")
        window.send_current_message()
        observations.append(
            (
                close.shutdown_state,
                tts.accepts_new_requests,
                len(accepted),
                len(process_starts),
                int(speech_accepted),
                int(activation_result.attempt is not None),
            )
        )
        assert len(window._chat_records) == 0
        assert pipeline.current_interaction_id is None

    chat.on_close = reenter_from_chat_shutdown
    close.request_close()

    assert observations == [(AppShutdownState.SHUTTING_DOWN, False, 0, 0, 0, 0)]
    assert tts._accepted_requests == {}
    assert not tts._queue
    assert tts.worker_generation == 0
    assert not tts.has_owned_wav_registry
    scheduler.run_all()
    assert app.quit_calls == 1
    reenter_from_chat_shutdown()  # Stale callback after owner finalization.
    assert len(accepted) == 0
    assert len(process_starts) == 0
    assert app.quit_calls == 1


def test_c6f4_request_committed_before_latch_keeps_cleanup_ownership(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "c6f4-existing-output",
    )
    accepted: list[TtsAcceptedRequestIdentity] = []
    tts.generation_request_accepted.connect(accepted.append)
    tts.generate("existing work", request_id="c6f4-existing", no_ref=True)
    assert len(accepted) == 1
    assert len(tts._accepted_requests) == 1
    assert len(tts._output_obligations) == 1

    order: list[str] = []
    scheduler = ManualScheduler()
    app = RecordingApplication()
    window = FakeWindow(order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", order)
    queue = FakeOwner("queue", "accepts_new_items", order)
    player = FakeOwner("player", "accepts_new_playback", order)
    close = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    close.request_close()
    QCoreApplication.processEvents()  # Drain the pre-latch scheduled dispatch.
    scheduler.run_all()

    assert close.shutdown_state is AppShutdownState.SAFE_TO_EXIT, (
        close.blocking_owners,
        tts._accepted_requests,
        tts._output_obligations,
    )
    assert len(accepted) == 1  # The earlier commit remains an exact old request.
    assert tts._accepted_requests == {}
    assert tts._output_obligations == {}
    assert tts.worker_generation == 0
    assert app.quit_calls == 1


def test_late_handoff_success_automatically_recovers_blocked_coordinator(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reference = tmp_path / "late-handoff-reference.wav"
    reference.write_bytes(b"reference")
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "late-handoff-tts",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=1_000,
    )
    results: list[object] = []
    tts.generation_succeeded.connect(results.append)
    tts.generate("late handoff", reference, request_id="late-handoff")
    wait_until(lambda: len(results) == 1)
    result = results[0]
    assert tts.reference_generated_output(result.request_id, result.output_path)

    order: list[str] = []
    app = RecordingApplication()
    scheduler = ManualScheduler()
    window = FakeWindow(order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", order)
    queue = FakeOwner("queue", "accepts_new_items", order)
    player = FakeOwner("player", "accepts_new_playback", order)
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        blocked_diagnostic_ms=1234,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    coordinator.request_close()
    wait_until(tts.is_quiescent)
    scheduler.run_all()
    scheduler.fire_diagnostic()
    scheduler.run_all()
    assert coordinator.state is AppCloseState.BLOCKED
    assert coordinator.blocking_owners == ("registry",)

    registry = tts.owned_wavs
    original_handoff = registry.acknowledge_media_released
    attempts = 0

    def fail_first_handoff(reservation_key: str):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("temporary handoff failure")
        return original_handoff(reservation_key)

    monkeypatch.setattr(
        registry,
        "acknowledge_media_released",
        fail_first_handoff,
    )
    assert not tts.release_generated_output(result.output_path)
    wait_until(
        lambda: (
            attempts >= 2
            and tts.is_quiescent()
            and tts.can_close_owned_wav_registry()
        )
    )
    scheduler.run_all()

    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert tts.owned_wav_registry_closed
    assert app.quit_calls == 1


def test_registry_is_not_closed_before_other_owners_are_quiescent(
    qapp: QApplication,
) -> None:
    harness = make_harness(
        qapp,
        blocked_owner="player",
        registry_exists=True,
    )
    harness.tts.registry_safe = True

    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert harness.tts.close_calls == 0
    harness.player.complete()
    harness.scheduler.run_all()
    assert harness.tts.close_calls == 1
    assert harness.app.quit_calls == 1


def test_never_created_registry_is_observed_without_close_or_creation(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp, registry_exists=False)

    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert not harness.tts.registry_exists
    assert harness.tts.close_calls == 0
    assert harness.app.quit_calls == 1


@pytest.mark.parametrize("raises", [False, True])
def test_registry_close_failure_blocks_quit_and_a_later_request_retries(
    qapp: QApplication,
    raises: bool,
) -> None:
    harness = make_harness(qapp, registry_exists=True)
    harness.tts.registry_safe = True
    if raises:
        harness.tts.registry_close_exception = RuntimeError("lock release failed")
    else:
        harness.tts.registry_close_succeeds = False

    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert harness.coordinator.state is AppCloseState.BLOCKED
    assert harness.coordinator.blocking_owners == ("registry",)
    assert harness.app.quit_calls == 0
    assert harness.tts.close_calls == 1

    harness.tts.registry_close_exception = None
    harness.tts.registry_close_succeeds = True
    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert harness.tts.close_calls == 2
    assert harness.app.quit_calls == 1


def test_shutdown_step_failure_is_isolated_and_retryable_on_double_close(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    harness.queue.shutdown_failures = 1

    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert harness.order[-2:] == ["player", "tts"]
    assert harness.coordinator.state is AppCloseState.BLOCKED
    assert harness.coordinator.blocking_owners == ("queue",)
    assert harness.app.quit_calls == 0

    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert harness.order.count("queue") == 2
    assert harness.app.quit_calls == 1


def test_about_to_quit_never_starts_normal_shutdown(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)

    harness.coordinator.on_about_to_quit()

    assert harness.coordinator.about_to_quit_observed
    assert harness.coordinator.unexpected_about_to_quit
    assert harness.coordinator.state is AppCloseState.RUNNING
    assert harness.order == []
    assert harness.app.quit_calls == 0


def test_real_player_release_and_qobject_destruction_delay_global_quit(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    wav_path = tmp_path / "active.wav"
    wav_path.write_bytes(b"RIFF-fake-wave")
    backend = DeferredDeleteMediaPlayer()
    player = AudioPlayer(
        media_player=backend,  # type: ignore[arg-type]
        audio_output=QObject(),  # type: ignore[arg-type]
    )
    tts = TtsService(output_dir=tmp_path / "tts-output")
    window = MainWindow(tts_service=tts, audio_player=player)
    queue = window.audio_playback_queue
    pipeline = window.speech_pipeline
    assert queue is not None
    assert pipeline is not None
    app = RecordingApplication()
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,
        pipeline=pipeline,
        playback_queue=queue,
        audio_player=player,
        tts_service=tts,
        parent=app,
    )

    queue.enqueue(wav_path, item_id="active")
    wait_until(lambda: queue.current is not None)
    coordinator.request_close()

    original_retry_release = coordinator._retry_player_pending_releases

    def reclose_during_release_progress() -> None:
        coordinator.request_close()
        original_retry_release()

    coordinator._retry_player_pending_releases = (  # type: ignore[method-assign]
        reclose_during_release_progress
    )

    assert app.quit_calls == 0
    assert coordinator.state is AppCloseState.DRAINING
    assert player.has_pending_release()
    assert not player.is_quiescent()

    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    wait_until(lambda: app.quit_calls == 1)

    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert queue.is_quiescent()
    assert player.is_quiescent()
    assert tts.is_quiescent()
    assert tts.owned_wav_registry_closed
    assert not coordinator._progress_in_flight


def make_active_tts_close_graph(qapp, tmp_path):
    app = ActiveTtsCloseApplication(qapp)
    reference = tmp_path / "reference.wav"
    reference.write_bytes(b"fake reference")
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "tts-output",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=1_000,
        parent=app,
    )
    output = QObject(app)
    player = AudioPlayer(audio_output=output, parent=app)  # type: ignore[arg-type]
    output.setParent(player)
    window = MainWindow(tts_service=tts, audio_player=player,
                        portrait_path=tmp_path/'synthetic-missing.png')
    queue = window.audio_playback_queue
    pipeline = window.speech_pipeline
    assert queue is not None
    assert pipeline is not None
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,
        pipeline=pipeline,
        playback_queue=queue,
        audio_player=player,
        tts_service=tts,
        parent=app,
    )
    app.window, app.player, app.tts, app.coordinator = window, player, tts, coordinator
    app.roots = (window, player, tts, app)
    return app


def test_real_qprocess_active_tts_shutdown_reaches_global_barrier(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    app = make_active_tts_close_graph(qapp, tmp_path)
    tts, coordinator = app.tts, app.coordinator
    stderr: list[str] = []
    tts.stderr_received.connect(stderr.append)
    try:
        tts.generate("__slow__", tmp_path/'reference.wav', request_id="active-close")
        wait_until(lambda: '"id": "active-close"' in "".join(stderr))
        coordinator.request_close()
        assert app.quit_calls == 0
        wait_until(lambda: app.quit_calls == 1)
        assert coordinator.state is AppCloseState.QUIT_REQUESTED
        assert tts.is_quiescent()
        assert tts.owned_wav_registry_closed
        coordinator.on_about_to_quit()
        assert not coordinator.unexpected_about_to_quit
    finally:
        app.finish_body()
        wait_until(lambda: app.qt_disposed)


def test_draining_observes_character_session_admission_gate_closed(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "manager-tts-output",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=1_000,
    )
    manager, profile = make_character_manager(tts, tmp_path)
    session = manager.start_session(profile)
    wait_until(lambda: session.state is CharacterSessionState.ACTIVE)
    assert manager.can_accept_speech

    order: list[str] = []
    scheduler = ManualScheduler()
    app = RecordingApplication()
    window = FakeWindow(order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", order)
    queue = FakeOwner("queue", "accepts_new_items", order)
    player = FakeOwner("player", "accepts_new_playback", order)
    tts.shutdown_started.connect(lambda: order.append("tts"))
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    draining_snapshots: list[
        tuple[bool, bool, bool, bool, CharacterSessionState, bool]
    ] = []
    reentrant_states: list[AppCloseState] = []

    def observe_state(state: AppCloseState) -> None:
        if state is AppCloseState.DRAINING:
            draining_snapshots.append(
                (
                    coordinator.is_closing,
                    window.is_closing,
                    tts.accepts_new_requests,
                    manager.can_accept_speech,
                    session.state,
                    tts.is_closing,
                )
            )

    def retry_close_from_admission(event) -> None:
        if event.stage == "service_shutting_down":
            reentrant_states.append(coordinator.state)
            coordinator.request_close()

    coordinator.state_changed.connect(observe_state)
    manager.session_event.connect(retry_close_from_admission)
    coordinator.request_close()

    assert reentrant_states == [AppCloseState.DRAINING]
    assert draining_snapshots == [
        (
            True,
            True,
            False,
            False,
            CharacterSessionState.CLOSING,
            False,
        )
    ]
    assert order == [
        "chat_admission",
        "pipeline",
        "chat_stop",
        "queue",
        "player",
        "tts",
    ]

    wait_until(
        lambda: (
            session.state is CharacterSessionState.FAILED
            and tts.is_quiescent()
        )
    )
    scheduler.run_all()

    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert app.quit_calls == 1
    assert not manager.can_accept_speech
    assert not tts.is_running


def test_app_close_converges_after_reentrant_nonphysical_runtime_loss_exit(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "fix-9-runtime-loss-output",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=200,
    )
    events: list[str] = []
    runtime_losses: list[TtsRuntimeLost] = []
    nested_snapshots: list[tuple[bool, bool, int, bool]] = []
    coordinator_holder: list[AppCloseCoordinator] = []

    def observe_runtime_loss(event: TtsRuntimeLost) -> None:
        runtime_losses.append(event)
        if event.physical_retirement_complete:
            events.append("runtime_lost_physical")
            return

        events.append("runtime_lost_nonphysical_begin")
        transition = tts._generation_transition
        assert transition is not None
        assert transition.initiator_depth == 1
        process = transition.process
        nested = QEventLoop()
        timeout = QTimer()
        timeout.setSingleShot(True)
        timed_out: list[bool] = []

        def process_finished(*_args: object) -> None:
            nested.quit()

        def nested_timeout() -> None:
            timed_out.append(True)
            nested.quit()

        process.finished.connect(process_finished)
        timeout.timeout.connect(nested_timeout)
        coordinator_holder[0].request_close()
        events.append("nested_shutdown")
        if process.state() != QProcess.ProcessState.NotRunning:
            timeout.start(5_000)
            nested.exec()
        timeout.stop()
        process.finished.disconnect(process_finished)

        assert not timed_out
        assert process.state() == QProcess.ProcessState.NotRunning
        events.append("physical_process_exit")
        nested_snapshots.append(
            (
                tts._generation_transition is transition,
                transition.process_finalized,
                transition.initiator_depth,
                tts._forced_stopping,
            )
        )
        events.append("runtime_lost_nonphysical_return")

    # This adversarial observer must precede CharacterSessionManager.
    tts.runtime_lost.connect(observe_runtime_loss)
    manager, profile = make_character_manager(tts, tmp_path)
    session = manager.start_session(profile)
    wait_for_signal_condition(
        manager.session_event,
        lambda: session.state is CharacterSessionState.ACTIVE,
    )
    manager.session_event.connect(
        lambda event: events.append("session_terminal")
        if event.stage in {"session_closed", "session_failed"}
        else None
    )

    scheduler = ManualScheduler()
    app = RecordingApplication()
    shutdown_order: list[str] = []
    window = FakeWindow(shutdown_order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", shutdown_order)
    queue = FakeOwner("queue", "accepts_new_items", shutdown_order)
    player = FakeOwner("player", "accepts_new_playback", shutdown_order)

    def observe_quiescence() -> None:
        if tts.is_quiescent() and "tts_quiescent" not in events:
            events.append("tts_quiescent")

    tts.quiescence_changed.connect(observe_quiescence)
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    coordinator_holder.append(coordinator)
    coordinator.state_changed.connect(
        lambda state: events.append("quit_requested")
        if state is AppCloseState.QUIT_REQUESTED
        else None
    )

    tts._protocol_failure("forced FIX-9 coordinator regression")
    scheduler.run_all()

    assert [event.physical_retirement_complete for event in runtime_losses] == [
        False,
        True,
    ]
    assert nested_snapshots == [(True, True, 1, False)]
    assert events == [
        "runtime_lost_nonphysical_begin",
        "nested_shutdown",
        "physical_process_exit",
        "runtime_lost_nonphysical_return",
        "runtime_lost_physical",
        "session_terminal",
        "tts_quiescent",
        "quit_requested",
    ]
    assert tts._process.state() == QProcess.ProcessState.NotRunning
    assert tts._generation_transition is None
    assert not tts._forced_stopping
    assert tts._accepted_requests == {}
    assert tts._output_obligations == {}
    assert tts._lifecycle_notification_depth == 0
    assert tts._protocol_processing_depth == 0
    assert tts.is_quiescent()
    assert session.state is CharacterSessionState.FAILED
    assert session.worker_generation is None
    assert session.runtime_generation is None
    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert app.quit_calls == 1


def test_app_close_converges_after_binding_invalidation_nested_exit(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "fix-10-binding-invalidation-output",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=200,
    )
    events: list[str] = []
    runtime_losses: list[TtsRuntimeLost] = []
    nested_snapshots: list[
        tuple[bool, bool, int, int, int, bool, CharacterSessionState]
    ] = []
    coordinator_holder: list[AppCloseCoordinator] = []

    def observe_invalidation(_event: TtsPreparedVoiceBindingInvalidated) -> None:
        events.append("binding_invalidated_begin")
        transition = tts._generation_transition
        assert transition is not None
        process = transition.process
        nested = QEventLoop()
        timeout = QTimer()
        timeout.setSingleShot(True)
        timed_out: list[bool] = []

        def process_finished(*_args: object) -> None:
            events.append("worker_exited")
            nested.quit()

        def nested_timeout() -> None:
            timed_out.append(True)
            nested.quit()

        process.finished.connect(process_finished)
        timeout.timeout.connect(nested_timeout)
        coordinator_holder[0].request_close()
        events.append("nested_shutdown")
        if process.state() != QProcess.ProcessState.NotRunning:
            timeout.start(5_000)
            nested.exec()
        timeout.stop()
        process.finished.disconnect(process_finished)

        assert not timed_out
        assert process.state() == QProcess.ProcessState.NotRunning
        nested_snapshots.append(
            (
                tts._generation_transition is None,
                transition.process_finalized,
                transition.initiator_depth,
                tts._lifecycle_notification_depth,
                tts._protocol_processing_depth,
                tts._forced_stopping,
                session.state,
            )
        )
        events.append("binding_invalidated_return")

    # This adversarial observer must precede CharacterSessionManager.
    tts.prepared_voice_binding_invalidated.connect(observe_invalidation)
    tts.runtime_lost.connect(
        lambda event: (
            runtime_losses.append(event),
            events.append("runtime_lost_physical"),
        )
        if event.physical_retirement_complete
        else None
    )
    manager, profile = make_character_manager(tts, tmp_path)
    session = manager.start_session(profile)
    wait_for_signal_condition(
        manager.session_event,
        lambda: session.state is CharacterSessionState.ACTIVE,
    )
    manager.session_event.connect(
        lambda event: events.append("session_terminal")
        if event.stage in {"session_closed", "session_failed"}
        else None
    )

    scheduler = ManualScheduler()
    app = RecordingApplication()
    shutdown_order: list[str] = []
    window = FakeWindow(shutdown_order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", shutdown_order)
    queue = FakeOwner("queue", "accepts_new_items", shutdown_order)
    player = FakeOwner("player", "accepts_new_playback", shutdown_order)

    def observe_quiescence() -> None:
        if tts.is_quiescent() and "tts_quiescent" not in events:
            events.append("tts_quiescent")

    tts.quiescence_changed.connect(observe_quiescence)
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    coordinator_holder.append(coordinator)
    coordinator.state_changed.connect(
        lambda state: events.append("quit_requested")
        if state is AppCloseState.QUIT_REQUESTED
        else None
    )

    tts._protocol_failure("forced FIX-10 coordinator regression")
    scheduler.run_all()

    assert [event.physical_retirement_complete for event in runtime_losses] == [True]
    assert len(nested_snapshots) == 1
    (
        transition_cleared,
        process_finalized,
        initiator_depth,
        lifecycle_depth,
        protocol_depth,
        forced,
        nested_state,
    ) = nested_snapshots[0]
    assert not transition_cleared
    assert process_finalized
    assert initiator_depth > 0
    assert lifecycle_depth == 0
    assert protocol_depth == 0
    assert not forced
    assert nested_state is CharacterSessionState.CLOSING
    assert events[:2] == ["binding_invalidated_begin", "nested_shutdown"]
    assert set(events[2:]) == {
        "worker_exited",
        "binding_invalidated_return",
        "runtime_lost_physical",
        "session_terminal",
        "tts_quiescent",
        "quit_requested",
    }
    assert events.index("worker_exited") < events.index("binding_invalidated_return")
    assert events.index("binding_invalidated_return") < events.index(
        "runtime_lost_physical"
    )
    assert events.index("runtime_lost_physical") < events.index("session_terminal")
    assert events.index("session_terminal") < events.index("tts_quiescent")
    assert events.index("tts_quiescent") < events.index("quit_requested")
    assert tts._process.state() == QProcess.ProcessState.NotRunning
    assert tts._generation_transition is None
    assert not tts._forced_stopping
    assert tts._accepted_requests == {}
    assert tts._output_obligations == {}
    assert tts._lifecycle_notification_depth == 0
    assert tts._protocol_processing_depth == 0
    assert tts.is_quiescent()
    assert session.state is CharacterSessionState.FAILED
    assert session.worker_generation is None
    assert session.runtime_generation is None
    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert app.quit_calls == 1


@pytest.mark.parametrize("generation_mode", ["no_ref", "reference"])
def test_generate_revalidates_after_binding_callback_app_close_nested_exit(
    qapp: QApplication,
    tmp_path: Path,
    generation_mode: str,
) -> None:
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / f"fix-11-{generation_mode}-output",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=200,
    )
    events: list[str] = []
    nested_snapshots: list[
        tuple[bool, bool, bool, CharacterSessionState, bool]
    ] = []
    coordinator_holder: list[AppCloseCoordinator] = []

    def observe_invalidation(_event: TtsPreparedVoiceBindingInvalidated) -> None:
        events.append("binding_invalidated_begin")
        process = tts._process
        nested = QEventLoop()
        timeout = QTimer()
        timeout.setSingleShot(True)
        timed_out: list[bool] = []

        def process_finished(*_args: object) -> None:
            events.append("worker_exited")
            nested.quit()

        def nested_timeout() -> None:
            timed_out.append(True)
            nested.quit()

        process.finished.connect(process_finished)
        timeout.timeout.connect(nested_timeout)
        coordinator_holder[0].request_close()
        events.append("nested_shutdown")
        if process.state() != QProcess.ProcessState.NotRunning:
            timeout.start(5_000)
            nested.exec()
        timeout.stop()
        process.finished.disconnect(process_finished)

        assert not timed_out
        nested_snapshots.append(
            (
                process.state() == QProcess.ProcessState.NotRunning,
                tts._generation_transition is None,
                not tts._forced_stopping,
                session.state,
                manager.can_accept_speech,
            )
        )
        events.append("binding_invalidated_return")

    # This adversarial observer must run before CharacterSessionManager.
    tts.prepared_voice_binding_invalidated.connect(observe_invalidation)
    manager, profile = make_character_manager(tts, tmp_path)
    session = manager.start_session(profile)
    wait_for_signal_condition(
        manager.session_event,
        lambda: session.state is CharacterSessionState.ACTIVE,
    )
    assert session.worker_generation is not None
    assert session.runtime_generation is not None
    assert session.neutral_binding is not None

    scheduler = ManualScheduler()
    app = RecordingApplication()
    shutdown_order: list[str] = []
    window = FakeWindow(shutdown_order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", shutdown_order)
    queue = FakeOwner("queue", "accepts_new_items", shutdown_order)
    player = FakeOwner("player", "accepts_new_playback", shutdown_order)
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    coordinator_holder.append(coordinator)

    accepted: list[TtsAcceptedRequestIdentity] = []
    failures: list[TtsFailure] = []
    cancellations: list[object] = []
    physical_completions: list[TtsAcceptedRequestIdentity] = []
    stderr: list[str] = []
    tts.generation_request_accepted.connect(accepted.append)
    tts.generation_failed.connect(failures.append)
    tts.generation_cancelled.connect(cancellations.append)
    tts.request_physically_completed.connect(physical_completions.append)
    tts.stderr_received.connect(stderr.append)

    request_id = f"fix-11-{generation_mode}"
    changed_reference = tmp_path / "changed-reference.wav"
    changed_reference.write_bytes(b"changed")
    tts.generate(
        "must reject after nested shutdown",
        changed_reference if generation_mode == "reference" else None,
        request_id=request_id,
        no_ref=generation_mode == "no_ref",
        character_session_id=session.character_session_id,
        runtime_generation=session.runtime_generation,
        worker_generation=session.worker_generation,
    )

    assert nested_snapshots == [
        (True, False, True, CharacterSessionState.CLOSING, False)
    ]
    assert [failure.code for failure in failures] == ["service_shutting_down"]
    assert failures[0].accepted_request is None
    assert accepted == []
    assert cancellations == []
    assert physical_completions == []
    assert f'"id": "{request_id}"' not in "".join(stderr)
    assert tts._accepted_requests == {}
    assert tts._output_obligations == {}
    assert tts._queue == deque()
    assert tts._active is None
    assert not tts.has_owned_wav_registry
    assert tts._process.state() == QProcess.ProcessState.NotRunning
    assert tts._generation_transition is None
    assert not tts._forced_stopping
    assert tts._lifecycle_notification_depth == 0
    assert tts._protocol_processing_depth == 0
    assert tts.is_quiescent()

    scheduler.run_all()

    assert events == [
        "binding_invalidated_begin",
        "nested_shutdown",
        "worker_exited",
        "binding_invalidated_return",
    ]
    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert coordinator.blocking_owners == ()
    assert app.quit_calls == 1


@pytest.mark.parametrize(
    "reentry_mode",
    ["none", "shutdown", "shutdown_process_events"],
)
def test_app_close_runtime_loss_delivery_precedes_readiness_and_quit(
    qapp: QApplication,
    tmp_path: Path,
    reentry_mode: str,
) -> None:
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / f"runtime-loss-{reentry_mode}-output",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=1_000,
    )
    events: list[str] = []
    runtime_losses: list[TtsRuntimeLost] = []
    delivery_snapshots: list[
        tuple[bool, CharacterSessionState, int | None, str | None]
    ] = []
    scheduler = ManualScheduler()
    app = RecordingApplication()
    shutdown_order: list[str] = []
    window = FakeWindow(shutdown_order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", shutdown_order)
    queue = FakeOwner("queue", "accepts_new_items", shutdown_order)
    player = FakeOwner("player", "accepts_new_playback", shutdown_order)
    session_holder = []

    def observe_runtime_loss(event: TtsRuntimeLost) -> None:
        assert tts._process.state() == QProcess.ProcessState.NotRunning
        events.extend(("worker_exited", "runtime_lost"))
        runtime_losses.append(event)
        if reentry_mode != "none":
            tts.shutdown()
        if reentry_mode == "shutdown_process_events":
            QCoreApplication.processEvents()
            scheduler.run_all()
        session = session_holder[0]
        delivery_snapshots.append(
            (
                tts.is_quiescent(),
                session.state,
                session.worker_generation,
                session.runtime_generation,
            )
        )

    # This adversarial observer must run before CharacterSessionManager.
    tts.runtime_lost.connect(observe_runtime_loss)
    manager, profile = make_character_manager(tts, tmp_path)
    session = manager.start_session(profile)
    session_holder.append(session)
    wait_until(lambda: session.state is CharacterSessionState.ACTIVE)

    manager.session_event.connect(
        lambda event: events.append("session_terminal")
        if event.stage in {"session_closed", "session_failed"}
        else None
    )
    readiness_snapshots: list[
        tuple[CharacterSessionState, int | None, str | None, object | None]
    ] = []

    def observe_quiescence() -> None:
        if not tts.is_quiescent() or "tts_quiescent" in events:
            return
        events.append("tts_quiescent")
        readiness_snapshots.append(
            (
                session.state,
                session.worker_generation,
                session.runtime_generation,
                session.preload_attempt_phase,
            )
        )

    tts.quiescence_changed.connect(observe_quiescence)
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    quit_snapshots: list[
        tuple[CharacterSessionState, int | None, str | None, object | None, bool]
    ] = []

    def observe_coordinator(state: AppCloseState) -> None:
        if state is not AppCloseState.QUIT_REQUESTED:
            return
        events.append("quit_requested")
        quit_snapshots.append(
            (
                session.state,
                session.worker_generation,
                session.runtime_generation,
                session.preload_attempt_phase,
                tts.is_quiescent(),
            )
        )

    coordinator.state_changed.connect(observe_coordinator)

    # Exercise normal app close: Manager is not closed pre-emptively.
    coordinator.request_close()

    assert coordinator.state is AppCloseState.DRAINING
    assert session.state is CharacterSessionState.CLOSING
    assert app.quit_calls == 0
    wait_until(
        lambda: session.state is CharacterSessionState.FAILED
        and tts.is_quiescent()
    )
    scheduler.run_all()

    assert len(runtime_losses) == 1
    assert delivery_snapshots == [
        (
            False,
            CharacterSessionState.CLOSING,
            runtime_losses[0].worker_generation,
            runtime_losses[0].runtime_generation,
        )
    ]
    assert readiness_snapshots == [
        (CharacterSessionState.FAILED, None, None, None)
    ]
    assert quit_snapshots == [
        (CharacterSessionState.FAILED, None, None, None, True)
    ]
    assert events == [
        "worker_exited",
        "runtime_lost",
        "session_terminal",
        "tts_quiescent",
        "quit_requested",
    ]
    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert app.quit_calls == 1


def test_app_close_during_active_retirement_notifies_session_before_readiness(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "active-retirement-output",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=1_000,
    )
    events: list[str] = []
    retired = []

    def observe_retirement(event) -> None:
        assert tts._process.state() == QProcess.ProcessState.NotRunning
        events.extend(("worker_exited", "runtime_retired"))
        retired.append(event)

    tts.runtime_retired.connect(observe_retirement)
    manager, profile = make_character_manager(tts, tmp_path)
    session = manager.start_session(profile)
    wait_until(lambda: session.state is CharacterSessionState.ACTIVE)

    def observe_session(event) -> None:
        if event.stage in {"session_closed", "session_failed"}:
            events.append("session_terminal")

    readiness_snapshots: list[
        tuple[CharacterSessionState, int | None, object | None, bool]
    ] = []

    def observe_quiescence() -> None:
        if not tts.is_quiescent() or "tts_quiescent" in events:
            return
        events.append("tts_quiescent")
        QCoreApplication.processEvents()
        readiness_snapshots.append(
            (
                session.state,
                session.worker_generation,
                session.preload_attempt_phase,
                tts.is_running,
            )
        )

    manager.session_event.connect(observe_session)
    tts.quiescence_changed.connect(observe_quiescence)
    shutdown_order: list[str] = []
    scheduler = ManualScheduler()
    app = RecordingApplication()
    window = FakeWindow(shutdown_order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", shutdown_order)
    queue = FakeOwner("queue", "accepts_new_items", shutdown_order)
    player = FakeOwner("player", "accepts_new_playback", shutdown_order)
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    quit_snapshots: list[
        tuple[CharacterSessionState, int | None, object | None, bool]
    ] = []

    def observe_coordinator(state: AppCloseState) -> None:
        if state is not AppCloseState.QUIT_REQUESTED:
            return
        events.append("quit_requested")
        quit_snapshots.append(
            (
                session.state,
                session.worker_generation,
                session.preload_attempt_phase,
                tts.is_quiescent(),
            )
        )

    coordinator.state_changed.connect(observe_coordinator)

    assert manager.close_current()
    assert manager.close_current()
    assert session.state is CharacterSessionState.CLOSING
    coordinator.request_close()
    coordinator.request_close()

    assert coordinator.state is AppCloseState.DRAINING
    assert app.quit_calls == 0
    wait_until(tts.is_quiescent)
    assert app.quit_calls == 0
    scheduler.run_all()

    assert len(retired) == 1
    assert readiness_snapshots == [
        (CharacterSessionState.CLOSED, None, None, False)
    ]
    assert quit_snapshots == [
        (CharacterSessionState.CLOSED, None, None, True)
    ]
    assert events == [
        "worker_exited",
        "runtime_retired",
        "session_terminal",
        "tts_quiescent",
        "quit_requested",
    ]
    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert app.quit_calls == 1


def test_close_current_survives_session_closing_nested_app_shutdown(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "fix-12-close-reentry-output",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=1_000,
    )
    manager, profile = make_character_manager(tts, tmp_path)
    session = manager.start_session(profile)
    wait_for_signal_condition(
        manager.session_event,
        lambda: session.state is CharacterSessionState.ACTIVE,
    )

    scheduler = ManualScheduler()
    app = RecordingApplication()
    shutdown_order: list[str] = []
    window = FakeWindow(shutdown_order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", shutdown_order)
    queue = FakeOwner("queue", "accepts_new_items", shutdown_order)
    player = FakeOwner("player", "accepts_new_playback", shutdown_order)
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    stages: list[str] = []
    runtime_losses: list[TtsRuntimeLost] = []
    retirements: list[TtsRuntimeRetired] = []
    nested_snapshots: list[
        tuple[QProcess.ProcessState, CharacterSessionState, bool]
    ] = []
    tts.runtime_lost.connect(runtime_losses.append)
    tts.runtime_retired.connect(retirements.append)

    def close_app_during_session_closing(event) -> None:
        stages.append(event.stage)
        if event.stage != "session_closing":
            return

        process = tts._process
        nested = QEventLoop()
        timeout = QTimer()
        timeout.setSingleShot(True)
        timed_out: list[bool] = []

        def process_finished(*_args: object) -> None:
            nested.quit()

        def nested_timeout() -> None:
            timed_out.append(True)
            nested.quit()

        process.finished.connect(process_finished)
        timeout.timeout.connect(nested_timeout)
        coordinator.request_close()
        if process.state() != QProcess.ProcessState.NotRunning:
            timeout.start(5_000)
            nested.exec()
        timeout.stop()
        process.finished.disconnect(process_finished)

        assert not timed_out
        nested_snapshots.append(
            (
                process.state(),
                session.state,
                tts.is_quiescent(),
            )
        )

    manager.session_event.connect(close_app_during_session_closing)

    assert manager.close_current()
    scheduler.run_all()

    assert nested_snapshots == [
        (
            QProcess.ProcessState.NotRunning,
            CharacterSessionState.CLOSED,
            True,
        )
    ]
    assert manager.current_session is session
    assert session.state is CharacterSessionState.CLOSED
    assert session.worker_generation is None
    assert session.runtime_generation is None
    assert not manager.can_accept_speech
    assert len(runtime_losses) + len(retirements) == 1
    assert stages.count("session_closing") == 1
    assert stages.count("session_closed") == 1
    assert stages.count("session_failed") == 0
    assert tts._accepted_requests == {}
    assert tts._output_obligations == {}
    assert tts._queue == deque()
    assert tts.is_quiescent()
    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert app.quit_calls == 1


def test_admission_close_survives_session_closing_nested_app_shutdown(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "fix-13-admission-close-reentry-output",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=1_000,
    )
    manager, profile = make_character_manager(tts, tmp_path)
    session = manager.start_session(profile)
    wait_for_signal_condition(
        manager.session_event,
        lambda: session.state is CharacterSessionState.ACTIVE,
    )

    scheduler = ManualScheduler()
    app = RecordingApplication()
    shutdown_order: list[str] = []
    window = FakeWindow(shutdown_order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", shutdown_order)
    queue = FakeOwner("queue", "accepts_new_items", shutdown_order)
    player = FakeOwner("player", "accepts_new_playback", shutdown_order)
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    stages: list[str] = []
    runtime_losses: list[TtsRuntimeLost] = []
    retirements: list[TtsRuntimeRetired] = []
    uncaught: list[BaseException] = []
    timed_out: list[bool] = []
    nested_snapshots: list[
        tuple[QProcess.ProcessState, CharacterSessionState, bool]
    ] = []
    monkeypatch.setattr(
        sys,
        "excepthook",
        lambda _kind, error, _traceback: uncaught.append(error),
    )
    tts.runtime_lost.connect(runtime_losses.append)
    tts.runtime_retired.connect(retirements.append)

    def close_app_during_session_closing(event) -> None:
        stages.append(event.stage)
        if event.stage != "session_closing":
            return

        process = tts._process
        nested = QEventLoop()
        timeout = QTimer()
        timeout.setSingleShot(True)

        def process_finished(*_args: object) -> None:
            nested.quit()

        def nested_timeout() -> None:
            timed_out.append(True)
            nested.quit()

        process.finished.connect(process_finished)
        timeout.timeout.connect(nested_timeout)
        coordinator.request_close()
        if process.state() != QProcess.ProcessState.NotRunning:
            timeout.start(5_000)
            nested.exec()
        timeout.stop()
        process.finished.disconnect(process_finished)
        nested_snapshots.append(
            (
                process.state(),
                session.state,
                tts.is_quiescent(),
            )
        )

    manager.session_event.connect(close_app_during_session_closing)

    tts.close_admission()
    scheduler.run_all()

    assert timed_out == []
    assert uncaught == []
    assert nested_snapshots == [
        (
            QProcess.ProcessState.NotRunning,
            CharacterSessionState.FAILED,
            True,
        )
    ]
    assert manager.current_session is session
    assert session.state is CharacterSessionState.FAILED
    assert session.worker_generation is None
    assert session.runtime_generation is None
    assert not manager.can_accept_speech
    assert len(runtime_losses) + len(retirements) == 1
    assert stages.count("session_closing") == 1
    assert stages.count("session_failed") == 1
    assert stages.count("session_closed") == 0
    assert tts._accepted_requests == {}
    assert tts._output_obligations == {}
    assert tts._queue == deque()
    assert tts.is_quiescent()
    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert app.quit_calls == 1


def test_app_close_from_reserved_preload_completes_without_submitting_tts_work(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "reserved-close-output",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=1_000,
    )
    manager, profile = make_character_manager(tts, tmp_path)
    order: list[str] = []
    scheduler = ManualScheduler()
    app = RecordingApplication()
    window = FakeWindow(order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", order)
    queue = FakeOwner("queue", "accepts_new_items", order)
    player = FakeOwner("player", "accepts_new_playback", order)
    tts.shutdown_started.connect(lambda: order.append("tts"))
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    submissions: list[dict[str, str]] = []
    original_preload = tts.preload_character_session

    def record_preload(**kwargs: str):
        submissions.append(dict(kwargs))
        return original_preload(**kwargs)

    monkeypatch.setattr(tts, "preload_character_session", record_preload)

    def request_close_from_reservation(event) -> None:
        if event.stage != "base_preload_started":
            return
        current = manager.current_session
        assert current is not None
        assert (
            current.preload_attempt_phase
            is CharacterPreloadAttemptPhase.RESERVED
        )
        coordinator.request_close()

    manager.session_event.connect(request_close_from_reservation)
    session = manager.start_session(profile)

    assert submissions == []
    assert session.state is CharacterSessionState.FAILED
    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None
    assert session.pending_preload_request_id is None
    assert session.worker_generation is None
    assert not manager.can_accept_speech
    assert tts.worker_generation == 0
    assert tts._current_worker is None
    assert tts._queue == deque()
    assert tts._accepted_requests == {}
    assert not tts.is_running
    assert tts.is_quiescent()

    scheduler.run_all()

    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert coordinator.blocking_owners == ()
    assert app.quit_calls == 1
    assert order == [
        "chat_admission",
        "pipeline",
        "chat_stop",
        "queue",
        "player",
        "tts",
    ]


def test_app_close_waits_for_late_materialized_character_worker(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.character_session_manager.uuid4",
        lambda: type("RequestToken", (), {"hex": "coordinator-late"})(),
    )
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "__preload_slow__.wav",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=200,
    )
    manager, profile = make_character_manager(tts, tmp_path)
    order: list[str] = []
    scheduler = ManualScheduler()
    app = RecordingApplication()
    window = FakeWindow(order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", order)
    queue = FakeOwner("queue", "accepts_new_items", order)
    player = FakeOwner("player", "accepts_new_playback", order)
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    stderr: list[str] = []
    submitted: list[tuple[CharacterPreloadAttemptPhase | None, int | None]] = []
    sessions = []
    preload_states: list[CharacterSessionState] = []
    physical_exits = []
    tts.stderr_received.connect(stderr.append)
    tts.runtime_lost.connect(physical_exits.append)
    original_pump = tts._pump_queue

    def start_session_before_outer_pump() -> None:
        if not sessions:
            session = manager.start_session(profile)
            sessions.append(session)
            submitted.append(
                (session.preload_attempt_phase, session.worker_generation)
            )
        original_pump()

    monkeypatch.setattr(tts, "_pump_queue", start_session_before_outer_pump)
    tts._run_dispatch()
    session = sessions[0]
    request_id = "preload-coordinator-late"
    tts.preload_succeeded.connect(
        lambda _result: preload_states.append(session.state)
    )

    assert submitted == [(CharacterPreloadAttemptPhase.SUBMITTED, None)]
    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert session.worker_generation == tts.worker_generation == 1
    assert tts._active is None
    wait_until(lambda: f'"id": "{request_id}"' in "".join(stderr))

    coordinator.request_close()

    assert coordinator.state is AppCloseState.DRAINING
    assert app.quit_calls == 0
    assert session.state is CharacterSessionState.CLOSING
    assert session.worker_generation == 1
    wait_until(
        lambda: session.state is CharacterSessionState.FAILED
        and tts.is_quiescent()
    )
    assert app.quit_calls == 0
    scheduler.run_all()

    assert preload_states == [CharacterSessionState.CLOSING]
    assert len(physical_exits) == 1
    assert physical_exits[0].worker_generation == 1
    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert app.quit_calls == 1
    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None
    assert session.worker_generation is None
    assert session.state is CharacterSessionState.FAILED
    assert not manager.can_accept_speech
    assert tts._accepted_requests == {}
    assert tts._queue == deque()
    assert tts._active is None
    assert tts._process.state() == QProcess.ProcessState.NotRunning
    assert tts.is_quiescent()


def test_app_close_during_late_materialized_retirement_orders_owner_completion(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.character_session_manager.uuid4",
        lambda: type("RequestToken", (), {"hex": "retirement-late"})(),
    )
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "__preload_slow__.wav",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=200,
    )
    events: list[str] = []
    retired = []

    def observe_retirement(event) -> None:
        assert tts._process.state() == QProcess.ProcessState.NotRunning
        events.extend(("worker_exited", "runtime_retired"))
        retired.append(event)

    tts.runtime_retired.connect(observe_retirement)
    manager, profile = make_character_manager(tts, tmp_path)
    manager.session_event.connect(
        lambda event: events.append("session_terminal")
        if event.stage in {"session_closed", "session_failed"}
        else None
    )
    shutdown_order: list[str] = []
    scheduler = ManualScheduler()
    app = RecordingApplication()
    window = FakeWindow(shutdown_order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", shutdown_order)
    queue = FakeOwner("queue", "accepts_new_items", shutdown_order)
    player = FakeOwner("player", "accepts_new_playback", shutdown_order)
    sessions = []
    submitted: list[tuple[CharacterPreloadAttemptPhase | None, int | None]] = []
    stderr: list[str] = []
    tts.stderr_received.connect(stderr.append)
    original_pump = tts._pump_queue

    def start_session_before_outer_pump() -> None:
        if not sessions:
            session = manager.start_session(profile)
            sessions.append(session)
            submitted.append(
                (session.preload_attempt_phase, session.worker_generation)
            )
        original_pump()

    monkeypatch.setattr(tts, "_pump_queue", start_session_before_outer_pump)
    tts._run_dispatch()
    session = sessions[0]
    request_id = "preload-retirement-late"

    assert submitted == [(CharacterPreloadAttemptPhase.SUBMITTED, None)]
    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert session.worker_generation == tts.worker_generation == 1
    wait_until(lambda: f'"id": "{request_id}"' in "".join(stderr))

    readiness_snapshots: list[
        tuple[CharacterSessionState, int | None, object | None]
    ] = []

    def observe_quiescence() -> None:
        if not tts.is_quiescent() or "tts_quiescent" in events:
            return
        events.append("tts_quiescent")
        QCoreApplication.processEvents()
        readiness_snapshots.append(
            (
                session.state,
                session.worker_generation,
                session.preload_attempt_phase,
            )
        )

    tts.quiescence_changed.connect(observe_quiescence)
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    quit_snapshots: list[
        tuple[CharacterSessionState, int | None, object | None, bool]
    ] = []

    def observe_coordinator(state: AppCloseState) -> None:
        if state is not AppCloseState.QUIT_REQUESTED:
            return
        events.append("quit_requested")
        quit_snapshots.append(
            (
                session.state,
                session.worker_generation,
                session.preload_attempt_phase,
                tts.is_quiescent(),
            )
        )

    coordinator.state_changed.connect(observe_coordinator)

    assert manager.close_current()
    assert session.state is CharacterSessionState.CLOSING
    assert session.worker_generation == 1
    coordinator.request_close()

    assert coordinator.state is AppCloseState.DRAINING
    assert app.quit_calls == 0
    wait_until(tts.is_quiescent)
    assert app.quit_calls == 0
    scheduler.run_all()

    assert len(retired) == 1
    assert readiness_snapshots == [
        (CharacterSessionState.CLOSED, None, None)
    ]
    assert quit_snapshots == [
        (CharacterSessionState.CLOSED, None, None, True)
    ]
    assert events == [
        "worker_exited",
        "runtime_retired",
        "session_terminal",
        "tts_quiescent",
        "quit_requested",
    ]
    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert app.quit_calls == 1
    assert tts.worker_generation == 1
    assert tts._accepted_requests == {}
    assert tts._queue == deque()
    assert tts._active is None


@pytest.mark.parametrize("_iteration", range(10))
def test_reentrant_accept_cancel_never_leaves_coordinator_blocked_on_pipeline(
    qapp: QApplication,
    tmp_path: Path,
    _iteration: int,
) -> None:
    reference = tmp_path / f"reference-{_iteration}.wav"
    reference.write_bytes(b"fake reference")
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / f"tts-output-{_iteration}",
        generation_timeout_ms=5_000,
        start_timeout_ms=5_000,
        shutdown_timeout_ms=1_000,
    )

    def cancel_before_pipeline(identity: TtsAcceptedRequestIdentity) -> None:
        outcome = tts.cancel_pending((identity.request_id,))
        assert outcome.removed_pending_ids == (identity.request_id,)

    tts.generation_request_accepted.connect(cancel_before_pipeline)
    player = AudioPlayer(audio_output=QObject())  # type: ignore[arg-type]
    window = make_activated_window(
        tts_service=tts, audio_player=player, test_voice_authority=True
    )
    queue = window.audio_playback_queue
    pipeline = window.speech_pipeline
    assert queue is not None
    assert pipeline is not None

    interaction_id = f"reentrant-close-{_iteration}"
    assert pipeline.begin_interaction(
        interaction_id,
        chat_request=window._chat_request_registry.accept(
            window.chat_activation, request_id=interaction_id
        ),
        reference_audio=reference,
    )
    text = "同期cancel後の終了barrierを確認する十分に長い文章です。"
    pipeline.feed_delta(interaction_id, text)
    pipeline.finish_interaction(interaction_id, text)
    assert pipeline._physical_tts_requests == set()

    app = RecordingApplication()
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,
        pipeline=pipeline,
        playback_queue=queue,
        audio_player=player,
        tts_service=tts,
        blocked_diagnostic_ms=25,
        parent=app,
    )
    states: list[AppCloseState] = []
    coordinator.state_changed.connect(states.append)

    coordinator.request_close()
    wait_until(lambda: app.quit_calls == 1)

    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert AppCloseState.BLOCKED not in states
    assert "pipeline" not in coordinator.blocking_owners
    assert pipeline.is_quiescent()
    assert tts.is_quiescent()


def test_real_source_release_failure_enters_blocked_and_retry_recovers(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    wav_path = tmp_path / "release-retry.wav"
    wav_path.write_bytes(b"RIFF-fake-wave")
    backend = DeferredDeleteMediaPlayer()
    player = AudioPlayer(
        media_player=backend,  # type: ignore[arg-type]
        audio_output=QObject(),  # type: ignore[arg-type]
    )
    tts = TtsService(output_dir=tmp_path / "tts-output")
    window = MainWindow(tts_service=tts, audio_player=player)
    queue = window.audio_playback_queue
    pipeline = window.speech_pipeline
    assert queue is not None
    assert pipeline is not None
    app = RecordingApplication()
    scheduler = ManualScheduler()
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,
        pipeline=pipeline,
        playback_queue=queue,
        audio_player=player,
        tts_service=tts,
        blocked_diagnostic_ms=1234,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )

    queue.enqueue(wav_path, item_id="release-retry")
    wait_until(lambda: queue.current is not None)
    backend.release_error = RuntimeError("source still busy")
    coordinator.request_close()
    scheduler.run_all()

    assert player.has_pending_release()
    assert coordinator.state is AppCloseState.DRAINING
    assert "player" in coordinator.blocking_owners
    assert app.quit_calls == 0

    scheduler.fire_diagnostic()
    scheduler.run_all()
    assert coordinator.state is AppCloseState.BLOCKED
    assert app.quit_calls == 0

    backend.release_error = None
    coordinator.request_close()
    scheduler.run_all()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    wait_until(player.is_quiescent)
    scheduler.run_all()

    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert player.is_quiescent()
    assert queue.is_quiescent()
    assert app.quit_calls == 1


def test_c4f2_real_coordinator_clears_authorizing_queue_item_and_quits(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    wav_path = tmp_path / "authorizing-close.wav"
    wav_path.write_bytes(b"RIFF-fake-wave")
    backends: list[DeferredDeleteMediaPlayer] = []

    def factory() -> DeferredDeleteMediaPlayer:
        backend = DeferredDeleteMediaPlayer()
        backends.append(backend)
        return backend

    player = AudioPlayer(
        media_player_factory=factory,  # type: ignore[arg-type]
        audio_output=QObject(),  # type: ignore[arg-type]
    )
    queue = AudioPlaybackQueue(player)
    order: list[str] = []
    window = FakeWindow(order)
    tts = FakeTtsService(order)
    app = RecordingApplication()
    scheduler = ManualScheduler()
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        playback_queue=queue,
        audio_player=player,
        tts_service=tts,  # type: ignore[arg-type]
        blocked_diagnostic_ms=1234,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )

    queue.enqueue(
        wav_path,
        item_id="authorizing-close",
        start_authorized=lambda: (coordinator.request_close() or True),
    )
    qapp.processEvents()
    scheduler.run_all()

    assert backends == []
    assert queue._authorizing is None
    assert queue.current is None
    assert queue.is_quiescent()
    assert player.is_quiescent()
    assert "queue" not in coordinator.blocking_owners
    assert coordinator.state is AppCloseState.QUIT_REQUESTED
    assert app.quit_calls == 1


class FakeActivationShutdown(QObject):
    stage_changed = Signal(object)

    def __init__(self, *, failures: int = 0, delayed: bool = False) -> None:
        super().__init__()
        self.failures = failures
        self.delayed = delayed
        self.drive_calls = 0
        self.shutdown_cleanup_complete = False

    def drive_shutdown_cleanup(self) -> bool:
        self.drive_calls += 1
        if self.failures:
            self.failures -= 1
            return False
        if not self.delayed:
            self.shutdown_cleanup_complete = True
        return self.shutdown_cleanup_complete

    @property
    def shutdown_cleanup_retry_needed(self) -> bool:
        return not self.delayed and not self.shutdown_cleanup_complete

    def complete(self) -> None:
        self.delayed = False
        self.shutdown_cleanup_complete = True
        self.stage_changed.emit(None)


def test_c6_exact_cleanup_barrier_and_retry_progress(qapp: QApplication) -> None:
    harness = make_harness(qapp)
    activation = FakeActivationShutdown(failures=1, delayed=True)
    harness.coordinator.bind_activation_orchestrator(activation)  # type: ignore[arg-type]

    assert harness.coordinator.shutdown_state is AppShutdownState.RUNNING
    harness.coordinator.request_close()
    assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN
    harness.scheduler.run_all()

    assert activation.drive_calls == 1
    assert harness.coordinator.blocking_owners == ("activation",)
    assert harness.app.quit_calls == 0

    harness.pipeline.quiescence_changed.emit()
    harness.scheduler.run_all()
    assert activation.drive_calls == 2
    assert harness.app.quit_calls == 0

    activation.complete()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.app.quit_calls == 1
    assert harness.window.close_calls == 1

    activation.stage_changed.emit(None)
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert harness.app.quit_calls == 1
    assert harness.window.close_calls == 1


def test_c6f2_failed_cleanup_retries_without_another_notification(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    activation = FakeActivationShutdown(failures=2)
    harness.coordinator.bind_activation_orchestrator(activation)  # type: ignore[arg-type]

    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert activation.drive_calls == 1
    assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN
    assert harness.app.quit_calls == 0

    harness.scheduler.fire_retry()
    harness.scheduler.run_all()
    assert activation.drive_calls == 2
    assert harness.app.quit_calls == 0

    harness.scheduler.fire_retry()
    harness.scheduler.run_all()
    assert activation.drive_calls == 3
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.app.quit_calls == 1


def test_c6f2_shutdown_step_retries_without_second_close(qapp: QApplication) -> None:
    harness = make_harness(qapp)
    harness.queue.shutdown_failures = 1

    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN
    assert harness.order.count("queue") == 1
    assert harness.app.quit_calls == 0

    harness.scheduler.fire_retry()
    harness.scheduler.run_all()
    assert harness.order.count("queue") == 2
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.app.quit_calls == 1


def test_c6f2_repeated_and_permanent_step_failures_are_bounded(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    harness.queue.shutdown_failures = 25
    harness.coordinator.request_close()
    harness.scheduler.run_all()

    delays = []
    for _ in range(20):
        assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN
        assert harness.coordinator.state is AppCloseState.BLOCKED
        assert harness.app.quit_calls == 0
        assert harness.scheduler.max_retry_pending == 1
        delays.append(harness.scheduler.fire_retry())
        harness.scheduler.run_all()
    assert delays[0] == 50
    assert delays[-1] == 1_000
    assert harness.order.count("queue") == 21
    assert harness.scheduler.retry_events_scheduled == 21
    assert harness.coordinator._retry_delay_ms == 1_000

    for _ in range(5):
        harness.scheduler.fire_retry()
        harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.app.quit_calls == 1
    assert not harness.coordinator._retry_scheduled
    assert harness.coordinator._retry_delay_ms == 50


def test_c6f2_event_driven_wait_has_no_cleanup_retry(qapp: QApplication) -> None:
    harness = make_harness(qapp, blocked_owner="player")
    activation = FakeActivationShutdown(delayed=True)
    harness.coordinator.bind_activation_orchestrator(activation)  # type: ignore[arg-type]
    harness.coordinator.request_close()
    harness.scheduler.run_all()

    assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN
    assert harness.scheduler.retry_events_scheduled == 0
    assert activation.drive_calls == 1
    activation.complete()
    harness.player.complete()
    harness.scheduler.run_all()
    assert activation.drive_calls == 2
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.app.quit_calls == 1


def test_c6f2_completion_before_queued_retry_makes_retry_stale(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    activation = FakeActivationShutdown(failures=1)
    harness.coordinator.bind_activation_orchestrator(activation)  # type: ignore[arg-type]
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert harness.coordinator._retry_scheduled

    activation.complete()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    drives = activation.drive_calls
    assert harness.app.quit_calls == 1
    harness.scheduler.fire_retry()
    harness.scheduler.run_all()
    assert activation.drive_calls == drives
    assert harness.app.quit_calls == 1
    assert not harness.coordinator._retry_scheduled
    assert harness.scheduler.max_retry_pending == 1


def test_c6f2_completion_at_retry_registration_cannot_lose_wakeup(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    activation = FakeActivationShutdown(failures=1)
    harness.coordinator.bind_activation_orchestrator(activation)  # type: ignore[arg-type]
    schedule_later = harness.scheduler.schedule_later

    def complete_during_registration(
        delay_ms: int, callback: Callable[[], None]
    ) -> None:
        schedule_later(delay_ms, callback)
        if callback.__name__ == "_run_scheduled_retry":
            activation.complete()

    harness.coordinator._schedule_later_callback = complete_during_registration
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.app.quit_calls == 1
    assert harness.scheduler.max_retry_pending == 1
    harness.scheduler.fire_retry()
    assert harness.app.quit_calls == 1


def test_c6f2_repeated_close_does_not_enqueue_another_retry(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    harness.queue.shutdown_failures = 4
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert harness.scheduler.retry_events_scheduled == 1

    harness.coordinator.request_close()
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert harness.scheduler.retry_events_scheduled == 1
    assert harness.scheduler.max_retry_pending == 1
    assert harness.order.count("queue") == 3
    assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN

    harness.scheduler.fire_retry()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN
    harness.scheduler.fire_retry()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.app.quit_calls == 1


def test_c6f2_registry_maintenance_retries_without_close(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp, registry_exists=True)
    harness.tts.registry_safe = False
    harness.tts.maintenance_pending = True
    harness.tts.maintenance_fault = True
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN
    assert harness.tts.maintenance_retry_calls == 0

    harness.tts.maintenance_fault = False
    harness.scheduler.fire_retry()
    harness.scheduler.run_all()
    assert harness.tts.maintenance_retry_calls == 1
    assert harness.tts.registry_closed
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.app.quit_calls == 1


def test_c6_session_completion_notification_cannot_be_missed(
    qapp: QApplication,
) -> None:
    class SessionProgress(QObject):
        session_event = Signal(object)
        current_session_changed = Signal(object)

    harness = make_harness(qapp)
    activation = FakeActivationShutdown(delayed=True)
    sessions = SessionProgress()
    harness.coordinator.bind_activation_orchestrator(  # type: ignore[arg-type]
        activation, session_manager=sessions  # type: ignore[arg-type]
    )
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert harness.coordinator.blocking_owners == ("activation",)
    assert harness.app.quit_calls == 0

    activation.shutdown_cleanup_complete = True
    sessions.session_event.emit(None)
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.app.quit_calls == 1


@pytest.mark.parametrize("failed_owner", ["chat", "speech"])
def test_c6f2_real_c5_cleanup_retries_after_immediate_attempts(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_owner: str,
) -> None:
    tts = TtsService(output_dir=tmp_path / "tts-output")
    player = AudioPlayer(
        media_player=DeferredDeleteMediaPlayer(),  # type: ignore[arg-type]
        audio_output=QObject(),  # type: ignore[arg-type]
    )
    window = make_activated_window(tts_service=tts, audio_player=player)
    pipeline = window.speech_pipeline
    queue = window.audio_playback_queue
    assert pipeline is not None and queue is not None
    app = RecordingApplication()
    scheduler = ManualScheduler()
    close = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,
        pipeline=pipeline,
        playback_queue=queue,
        audio_player=player,
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    manager = CharacterSessionManager(tts)
    orchestrator = CharacterActivationOrchestrator(
        window.activation_coordinator,
        manager,
        chat_owner=window,
        speech_owner=pipeline,
        playback_queue=queue,
    )
    close.bind_activation_orchestrator(orchestrator, session_manager=manager)

    observations: list[tuple[AppShutdownState, bool, bool, bool, bool]] = []
    initial_activation = window.chat_activation
    assert initial_activation is not None
    speech_stop_calls = 0
    if failed_owner == "chat":
        owner = window
        name = "cancel_chat_requests_for_activation"
    else:
        owner = pipeline
        name = "invalidate_activation"
        request = ActivationOwnedChatRequest("partial-speech", window.chat_activation)
        assert not pipeline.begin_interaction(
            "partial-speech",
            chat_request=request,
            reference_audio=tmp_path / "unused-reference.wav",
        )
        original_stop = pipeline._stop_interaction

        def count_speech_stop(*args: object, **kwargs: object) -> object:
            nonlocal speech_stop_calls
            speech_stop_calls += 1
            return original_stop(*args, **kwargs)

        monkeypatch.setattr(pipeline, "_stop_interaction", count_speech_stop)
    original = getattr(owner, name)

    def fail_once(*args: object, **kwargs: object) -> object:
        close.request_close()
        observations.append(
            (
                close.shutdown_state,
                window.activation_coordinator.shutdown_started,
                not pipeline.accepts_new_interactions,
                not queue.accepts_new_items,
                not tts.accepts_new_requests,
            )
        )
        rejected = window.activation_coordinator.accept(initial_activation.plan)
        assert rejected.outcome.value != "accepted"
        with pytest.raises(RuntimeError, match="shutting down"):
            queue.enqueue(tmp_path / "after-shutdown.wav")
        assert not player.play(tmp_path / "after-shutdown.wav")
        result = original(*args, **kwargs) if failed_owner == "speech" else None
        if len(observations) <= 2:
            raise RuntimeError("transient exact cleanup failure")
        return result if failed_owner == "speech" else original(*args, **kwargs)

    monkeypatch.setattr(owner, name, fail_once)
    close.request_close()
    assert observations == [
        (AppShutdownState.SHUTTING_DOWN, True, True, True, True)
    ]
    assert not orchestrator.shutdown_cleanup_complete
    assert app.quit_calls == 0

    scheduler.run_all()
    assert len(observations) == 2
    assert not orchestrator.shutdown_cleanup_complete
    assert orchestrator.cleanup_obligation_count == 1
    obligation = next(iter(orchestrator._cleanup_obligations.values()))
    assert obligation.chat_pending if failed_owner == "chat" else obligation.speech_pending
    assert close.shutdown_state is AppShutdownState.SHUTTING_DOWN
    assert app.quit_calls == 0

    scheduler.fire_retry()
    scheduler.run_all()
    assert len(observations) == 3
    if failed_owner == "speech":
        assert speech_stop_calls == 0
    assert orchestrator.shutdown_cleanup_complete
    assert orchestrator.cleanup_obligation_count == 0
    assert close.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert app.quit_calls == 1


def test_c6_1000_coordinated_shutdown_lifecycles(qapp: QApplication) -> None:
    for cycle in range(1000):
        owner_name = ("chat", "pipeline", "queue", "player", "tts", None)[
            cycle % 6
        ]
        harness = make_harness(qapp, blocked_owner=owner_name)
        activation = FakeActivationShutdown(
            failures=cycle % 3,
            delayed=cycle % 7 == 0,
        )
        harness.coordinator.bind_activation_orchestrator(activation)  # type: ignore[arg-type]

        harness.coordinator.request_close()
        harness.coordinator.request_close()
        harness.scheduler.run_all()
        for _ in range(3):
            if activation.shutdown_cleanup_complete:
                break
            harness.queue.quiescence_changed.emit()
            harness.scheduler.run_all()
        if activation.delayed:
            activation.complete()
        if owner_name is not None:
            owner = (
                harness.window
                if owner_name == "chat"
                else getattr(harness, owner_name)
            )
            owner.complete()
        harness.scheduler.run_all()

        assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
        assert harness.coordinator.blocking_owners == ()
        assert activation.shutdown_cleanup_complete
        assert harness.app.quit_calls == 1
        assert harness.window.close_calls == 1
        assert harness.window.authorize_calls == 1
        assert not harness.coordinator._reevaluation_scheduled
        assert not harness.coordinator._diagnostic_scheduled
        assert not harness.window.accepts_new_interactions
        assert not harness.pipeline.accepts_new_interactions
        assert not harness.queue.accepts_new_items
        assert not harness.player.accepts_new_playback
        assert not harness.tts.accepts_new_requests


def test_c6f2_1000_mixed_retry_shutdown_lifecycles(qapp: QApplication) -> None:
    scheduled = 0
    attempts = 0
    maximum_pending = 0
    for cycle in range(1000):
        mode = cycle % 10
        harness = make_harness(
            qapp,
            blocked_owner="player" if mode in {3, 9} else None,
            registry_exists=mode in {6, 8},
        )
        activation = FakeActivationShutdown(
            failures=2 if mode in {0, 9} else (1 if mode == 4 else 0),
            delayed=mode in {2, 7},
        )
        harness.coordinator.bind_activation_orchestrator(activation)  # type: ignore[arg-type]
        if mode == 1:
            harness.queue.shutdown_failures = 2
        if mode == 5:
            harness.queue.shutdown_failures = 3
        if mode == 6:
            harness.tts.registry_safe = False
            harness.tts.maintenance_pending = True
            harness.tts.maintenance_fault = True
        if mode == 8:
            harness.tts.registry_safe = True
            harness.tts.registry_close_exception = RuntimeError("transient close")

        harness.coordinator.request_close()
        harness.scheduler.run_all()
        if mode in {2, 7}:
            activation.complete()  # Exact Session/Runtime completion callback.
        if mode == 4:
            activation.complete()  # Callback wins over the queued retry.
        if mode in {3, 9}:
            harness.player.complete()  # Physical release stays independent.
        if mode == 5:
            harness.coordinator.request_close()
            harness.coordinator.request_close()
        if mode == 6:
            harness.tts.maintenance_fault = False
        if mode == 8:
            harness.tts.registry_close_exception = None
        harness.scheduler.run_all()

        for _ in range(6):
            if harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT:
                break
            assert harness.coordinator._retry_scheduled, (
                cycle,
                mode,
                harness.coordinator.blocking_owners,
            )
            harness.scheduler.fire_retry()
            attempts += 1
            harness.scheduler.run_all()
        assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
        assert activation.shutdown_cleanup_complete
        assert harness.coordinator.blocking_owners == ()
        assert harness.app.quit_calls == 1
        assert harness.window.close_calls == 1
        assert not harness.coordinator._retry_scheduled
        assert not harness.coordinator._shutdown_errors
        if mode in {3, 9}:
            assert harness.player.is_quiescent()
        if mode in {6, 8}:
            assert harness.tts.registry_closed
        maximum_pending = max(maximum_pending, harness.scheduler.max_retry_pending)
        scheduled += harness.scheduler.retry_events_scheduled

        # A callback can finish shutdown while its delayed retry still exists.
        if any(
            callback.__name__ == "_run_scheduled_retry"
            for _, callback in harness.scheduler.later
        ):
            harness.scheduler.fire_retry()
            harness.scheduler.run_all()
            assert harness.app.quit_calls == 1
            assert not harness.coordinator._retry_scheduled

    assert maximum_pending == 1
    assert scheduled > 500
    assert attempts > 300


@pytest.mark.parametrize("from_delayed_retry", [False, True])
def test_c6f3_maintenance_reclose_is_coalesced(
    qapp: QApplication,
    from_delayed_retry: bool,
) -> None:
    harness = make_harness(
        qapp,
        blocked_owner="player",
        registry_exists=from_delayed_retry,
    )
    if from_delayed_retry:
        harness.tts.registry_safe = False
        harness.tts.maintenance_pending = True
        harness.tts.maintenance_fault = True
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN

    depth = maximum_depth = calls = 0
    original = harness.tts.retry_shutdown_maintenance

    def reentering_maintenance() -> None:
        nonlocal depth, maximum_depth, calls
        depth += 1
        maximum_depth = max(maximum_depth, depth)
        calls += 1
        try:
            if calls <= 25:
                harness.coordinator.request_close()
            original()
        finally:
            depth -= 1

    harness.tts.retry_shutdown_maintenance = (  # type: ignore[method-assign]
        reentering_maintenance
    )
    if from_delayed_retry:
        harness.tts.maintenance_fault = False
        harness.scheduler.fire_retry()
    else:
        harness.coordinator.request_close()

    assert maximum_depth == 1
    assert calls == 1
    assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN
    assert harness.app.quit_calls == 0
    harness.scheduler.run_all()
    harness.player.complete()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.window.close_calls == 1
    assert harness.scheduler.max_retry_pending <= 1
    if from_delayed_retry:
        assert harness.scheduler.retry_events_scheduled == 1


def test_c6f3_many_reentrant_close_requests_do_not_repeat_maintenance(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp, blocked_owner="player")
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    calls = 0
    original = harness.tts.retry_shutdown_maintenance

    def storm() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            for _ in range(120):
                harness.coordinator.request_close()
        original()

    harness.tts.retry_shutdown_maintenance = storm  # type: ignore[method-assign]
    harness.coordinator.request_close()
    assert calls == 1
    assert len(harness.scheduler.soon) <= 1
    harness.scheduler.run_all()
    harness.player.complete()
    harness.scheduler.run_all()
    assert harness.window.close_calls == 1
    assert harness.app.quit_calls == 1


def test_c6f3_reentry_during_progress_does_not_claim_inflight_complete(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    activation = FakeActivationShutdown(delayed=True)
    harness.coordinator.bind_activation_orchestrator(activation)  # type: ignore[arg-type]
    harness.coordinator.request_close()
    observations: list[tuple[AppShutdownState, int]] = []
    original = activation.drive_shutdown_cleanup

    def notify_and_reclose() -> bool:
        activation.stage_changed.emit(None)
        harness.coordinator.request_close()
        observations.append(
            (harness.coordinator.shutdown_state, harness.tts.maintenance_retry_calls)
        )
        return original()

    activation.drive_shutdown_cleanup = notify_and_reclose  # type: ignore[method-assign]
    harness.scheduler.run_next()
    assert observations == [(AppShutdownState.SHUTTING_DOWN, 0)]
    assert activation.drive_calls == 1
    assert len(harness.scheduler.soon) <= 1
    activation.complete()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.window.close_calls == 1


def test_c6f3_notification_storm_during_maintenance_has_one_future_pass(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp, blocked_owner="player")
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    original = harness.tts.retry_shutdown_maintenance

    def notify_and_release() -> None:
        for _ in range(120):
            harness.player.quiescence_changed.emit()
            harness.tts.quiescence_changed.emit()
        harness.player.complete()
        original()

    harness.tts.retry_shutdown_maintenance = notify_and_release  # type: ignore[method-assign]
    harness.coordinator.request_close()
    assert len(harness.scheduler.soon) == 1
    assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.window.close_calls == 1
    assert harness.app.quit_calls == 1


def test_c6f3_reentry_with_failed_cleanup_keeps_delayed_retry(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp)
    activation = FakeActivationShutdown(failures=1)
    harness.coordinator.bind_activation_orchestrator(activation)  # type: ignore[arg-type]
    original = activation.drive_shutdown_cleanup
    observations: list[tuple[AppShutdownState, bool]] = []

    def fail_once_after_reclose() -> bool:
        if not observations:
            harness.coordinator.request_close()
            observations.append(
                (harness.coordinator.shutdown_state, activation.shutdown_cleanup_complete)
            )
        return original()

    activation.drive_shutdown_cleanup = (  # type: ignore[method-assign]
        fail_once_after_reclose
    )
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert observations == [(AppShutdownState.SHUTTING_DOWN, False)]
    assert activation.drive_calls == 1
    assert harness.coordinator._retry_scheduled
    assert harness.scheduler.max_retry_pending == 1
    assert harness.app.quit_calls == 0

    harness.scheduler.fire_retry()
    harness.scheduler.run_all()
    assert activation.drive_calls == 2
    assert activation.shutdown_cleanup_complete
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.window.close_calls == 1


def test_c6f3_final_transition_reentry_and_stale_notifications(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp, blocked_owner="player")
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN

    def reclose_at_final_barrier(state: AppCloseState) -> None:
        if state is AppCloseState.QUIESCENT:
            harness.window.close_requested.emit()
            harness.tts.quiescence_changed.emit()

    harness.coordinator.state_changed.connect(reclose_at_final_barrier)
    harness.player.complete()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.app.quit_calls == 1
    assert harness.window.close_calls == 1
    assert harness.window.authorize_calls == 1

    harness.window.close_requested.emit()
    harness.player.quiescence_changed.emit()
    harness.tts.quiescence_changed.emit()
    harness.coordinator.schedule_reevaluation()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.app.quit_calls == 1
    assert harness.window.close_calls == 1
    assert not harness.coordinator._retry_scheduled
    assert not harness.coordinator._progress_in_flight


def test_c6f3_progress_guard_clears_after_exception(
    qapp: QApplication,
) -> None:
    harness = make_harness(qapp, blocked_owner="player")
    harness.coordinator.request_close()
    original = harness.coordinator._reevaluate

    def fail_progress() -> None:
        harness.coordinator.schedule_reevaluation()
        raise RuntimeError("injected progress exception")

    harness.coordinator._reevaluate = fail_progress  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="injected progress exception"):
        harness.scheduler.run_next()
    assert not harness.coordinator._progress_in_flight
    assert len(harness.scheduler.soon) == 1

    harness.coordinator._reevaluate = original  # type: ignore[method-assign]
    harness.scheduler.run_all()
    harness.player.complete()
    harness.scheduler.run_all()
    assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert harness.window.close_calls == 1


def test_c6f3_1000_mixed_reentrant_shutdown_lifecycles(
    qapp: QApplication,
) -> None:
    maximum_depth = 0
    maximum_pending_retry = 0
    admission_attempts_after_shutdown = 0
    accepted_admission_after_shutdown = 0
    for cycle in range(1000):
        mode = cycle % 10
        harness = make_harness(
            qapp,
            blocked_owner="player" if mode in {3, 8} else None,
            registry_exists=mode in {1, 7},
        )
        activation = FakeActivationShutdown(
            failures=2 if mode == 5 else (1 if mode == 4 else 0),
            delayed=mode == 6,
        )
        harness.coordinator.bind_activation_orchestrator(  # type: ignore[arg-type]
            activation
        )

        def attempt_during_callback() -> None:
            nonlocal admission_attempts_after_shutdown
            nonlocal accepted_admission_after_shutdown

            assert harness.coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN
            for _ in range(20 if mode == 2 else 1):
                admission_attempts_after_shutdown += 1
                accepted_admission_after_shutdown += int(
                    any(
                        (
                            harness.window.accepts_new_interactions,
                            harness.pipeline.accepts_new_interactions,
                            harness.queue.accepts_new_items,
                            harness.player.accepts_new_playback,
                            harness.tts.accepts_new_requests,
                        )
                    )
                )

        harness.window.on_begin = attempt_during_callback
        if mode == 9:
            harness.window.on_stop = attempt_during_callback
        if mode in {4, 5, 6}:
            original_drive = activation.drive_shutdown_cleanup

            def reclose_during_cleanup() -> bool:
                if activation.drive_calls == 0:
                    activation.stage_changed.emit(None)
                    harness.coordinator.request_close()
                return original_drive()

            activation.drive_shutdown_cleanup = (  # type: ignore[method-assign]
                reclose_during_cleanup
            )
        if mode == 8:
            harness.coordinator.state_changed.connect(
                lambda state: harness.window.close_requested.emit()
                if state is AppCloseState.QUIESCENT
                else None
            )
        if mode == 1:
            harness.tts.registry_safe = False
            harness.tts.maintenance_pending = True
            harness.tts.maintenance_fault = True
        if mode == 7:
            harness.tts.registry_safe = True
            harness.tts.registry_close_exception = RuntimeError("transient close")

        depth = maintenance_calls = 0
        original_maintenance = harness.tts.retry_shutdown_maintenance
        original_reevaluate = harness.coordinator._reevaluate

        def counted_reevaluation() -> None:
            nonlocal depth, maximum_depth
            depth += 1
            maximum_depth = max(maximum_depth, depth)
            try:
                original_reevaluate()
            finally:
                depth -= 1

        harness.coordinator._reevaluate = counted_reevaluation  # type: ignore[method-assign]

        def reentering_maintenance() -> None:
            nonlocal depth, maximum_depth, maintenance_calls
            depth += 1
            maximum_depth = max(maximum_depth, depth)
            maintenance_calls += 1
            try:
                if maintenance_calls == 1:
                    attempt_during_callback()
                    for _ in range(120 if mode == 2 else 1):
                        harness.window.close_requested.emit()
                original_maintenance()
            finally:
                depth -= 1

        harness.tts.retry_shutdown_maintenance = (  # type: ignore[method-assign]
            reentering_maintenance
        )
        harness.coordinator.request_close()
        harness.scheduler.run_all()
        if mode == 1:
            harness.tts.maintenance_fault = False
        elif mode == 6:
            activation.complete()
        elif mode == 7:
            harness.tts.registry_close_exception = None
        elif mode in {3, 8}:
            harness.coordinator.request_close()
            harness.player.complete()
        else:
            harness.coordinator.request_close()
        harness.scheduler.run_all()

        for _ in range(8):
            if harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT:
                break
            assert harness.coordinator._retry_scheduled, (cycle, mode)
            harness.scheduler.fire_retry()
            harness.scheduler.run_all()
        assert harness.coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT, (
            cycle,
            mode,
        )
        assert activation.shutdown_cleanup_complete
        assert harness.coordinator.blocking_owners == ()
        assert not harness.coordinator._progress_in_flight
        assert not harness.coordinator._reevaluation_deferred
        assert not harness.coordinator._retry_scheduled
        assert harness.window.close_calls == 1
        assert harness.app.quit_calls == 1
        if mode == 9:
            harness.window.close_requested.emit()
            harness.tts.quiescence_changed.emit()
            harness.scheduler.run_all()
            assert harness.window.close_calls == 1
        assert not harness.window.accepts_new_interactions
        assert not harness.pipeline.accepts_new_interactions
        assert not harness.queue.accepts_new_items
        assert not harness.player.accepts_new_playback
        assert not harness.tts.accepts_new_requests
        maximum_pending_retry = max(
            maximum_pending_retry, harness.scheduler.max_retry_pending
        )
        if any(
            callback.__name__ == "_run_scheduled_retry"
            for _, callback in harness.scheduler.later
        ):
            harness.scheduler.fire_retry()
            harness.scheduler.run_all()
            assert harness.window.close_calls == 1

    assert maximum_depth == 1
    assert maximum_pending_retry <= 1
    assert admission_attempts_after_shutdown >= 3_000
    assert accepted_admission_after_shutdown == 0


@pytest.mark.parametrize("playback_delayed", [False, True])
def test_c6f1_failed_start_during_real_coordinated_shutdown_completes_session(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    playback_delayed: bool,
) -> None:
    tts = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "c6f1-output",
    )
    manager, profile = make_character_manager(tts, tmp_path)
    process = tts._process
    process_state = [QProcess.ProcessState.NotRunning]
    monkeypatch.setattr(
        process,
        "start",
        lambda: process_state.__setitem__(0, QProcess.ProcessState.Starting),
    )
    monkeypatch.setattr(process, "state", lambda: process_state[0])
    session = manager.start_session(profile)
    tts._run_dispatch()
    worker = tts._current_worker
    assert worker is not None
    assert session.worker_generation == worker.generation

    class ExactSessionActivation(FakeActivationShutdown):
        def drive_shutdown_cleanup(self) -> bool:
            self.drive_calls += 1
            if self.drive_calls == 1:
                coordinator.request_close()
            manager.close_current()
            self.shutdown_cleanup_complete = (
                manager.is_session_terminal(session)
                and manager.runtime_retirement_complete(session)
            )
            return self.shutdown_cleanup_complete

    order: list[str] = []
    scheduler = ManualScheduler()
    app = RecordingApplication()
    window = FakeWindow(order)
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", order)
    queue = FakeOwner("queue", "accepts_new_items", order)
    player = FakeOwner(
        "player",
        "accepts_new_playback",
        order,
        quiescent=not playback_delayed,
        complete_on_shutdown=not playback_delayed,
    )
    coordinator = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    activation = ExactSessionActivation()
    coordinator.bind_activation_orchestrator(  # type: ignore[arg-type]
        activation, session_manager=manager
    )
    completions: list[TtsRuntimeLost | TtsRuntimeRetired] = []
    tts.runtime_lost.connect(completions.append)
    tts.runtime_retired.connect(completions.append)
    try:
        coordinator.request_close()
        scheduler.run_all()
        assert coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN
        assert not manager.runtime_retirement_complete(session)
        assert app.quit_calls == 0

        process_state[0] = QProcess.ProcessState.NotRunning
        tts._on_process_error(worker, QProcess.ProcessError.FailedToStart)
        scheduler.run_all()
        assert len(completions) == 1
        assert completions[0].character_session_id == session.character_session_id
        assert manager.runtime_retirement_complete(session)
        if playback_delayed:
            assert coordinator.shutdown_state is AppShutdownState.SHUTTING_DOWN
            assert "player" in coordinator.blocking_owners
            assert app.quit_calls == 0
            player.complete()
            scheduler.run_all()
        assert coordinator.shutdown_state is AppShutdownState.SAFE_TO_EXIT
        assert app.quit_calls == 1
    finally:
        delattr(process, "start")
        delattr(process, "state")


@pytest.mark.parametrize("close_during_failure", [False, True])
def test_c6_close_event_after_provider_failure(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    close_during_failure: bool,
) -> None:
    class FailingChatService:
        def generate_reply(self, _text: str, instructions: str | None = None) -> str:
            raise OpenAIChatServiceError("deterministic provider failure")

        def close_admission(self) -> None:
            pass

    class InlineExecutor:
        synchronous_delivery = True
        def start(self, worker: object) -> None:
            worker.run()  # type: ignore[attr-defined]

    tts = TtsService(output_dir=tmp_path / "tts-output")
    player = AudioPlayer(
        media_player=DeferredDeleteMediaPlayer(),  # type: ignore[arg-type]
        audio_output=QObject(),  # type: ignore[arg-type]
    )
    window = make_activated_window(
        chat_service=FailingChatService(),  # type: ignore[arg-type]
        thread_pool=InlineExecutor(),  # type: ignore[arg-type]
        tts_service=tts,
        audio_player=player,
    )
    pipeline = window.speech_pipeline
    queue = window.audio_playback_queue
    assert pipeline is not None and queue is not None
    app = RecordingApplication()
    scheduler = ManualScheduler()
    close = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,
        pipeline=pipeline,
        playback_queue=queue,
        audio_player=player,
        tts_service=tts,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    manager = CharacterSessionManager(tts)
    orchestrator = CharacterActivationOrchestrator(
        window.activation_coordinator,
        manager,
        chat_owner=window,
        speech_owner=pipeline,
        playback_queue=queue,
    )
    close.bind_activation_orchestrator(orchestrator, session_manager=manager)

    failure_reentry: list[tuple[AppShutdownState, int, int]] = []
    if close_during_failure:
        original = window.chat_panel.fail_assistant_message

        def close_in_failure(*args: object, **kwargs: object) -> object:
            window.close()
            assert close.shutdown_state is AppShutdownState.SHUTTING_DOWN
            tts.generate(
                "failure callback late work",
                request_id="c6f4-failure-late",
                no_ref=True,
            )
            tts._run_dispatch()
            failure_reentry.append(
                (
                    close.shutdown_state,
                    len(tts._accepted_requests),
                    tts.worker_generation,
                )
            )
            return original(*args, **kwargs)

        monkeypatch.setattr(
            window.chat_panel, "fail_assistant_message", close_in_failure
        )

    window.message_input.setText("provider will fail")
    window.send_button.click()
    if not close_during_failure:
        window.close()
    assert close.shutdown_state is AppShutdownState.SHUTTING_DOWN
    assert app.quit_calls == 0
    if close_during_failure:
        assert failure_reentry == [(AppShutdownState.SHUTTING_DOWN, 0, 0)]

    scheduler.run_all()
    assert close.shutdown_state is AppShutdownState.SAFE_TO_EXIT
    assert orchestrator.shutdown_cleanup_complete
    assert window.chat_quiescent
    assert app.quit_calls == 1
