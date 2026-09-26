from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QUrl, Signal
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication

from app.main_window import MainWindow
from app.models.character_activation import CharacterActivationPlan
from app.models.character_profile import CharacterProfile, VoiceConfig
from app.models.voice_profile import ResolvedNeutralVoiceProfile, ResolvedVoiceProfile
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.assistant_speech_pipeline import (
    AssistantSpeechPipeline,
    SpeechChunkStatus,
    SpeechFailure,
    SpeechInteractionStatus,
)
from app.services.audio_playback_queue import (
    AudioPlaybackQueue,
    PlaybackQueueItem,
    PlaybackQueueReleased,
    PlaybackQueueStarted,
    PlaybackQueueTerminal,
)
from app.services.audio_player import (
    AudioPlayer,
    PlaybackReleased,
    PlaybackTerminal,
)
from app.services.tts_service import (
    CancelPendingResult,
    TtsAcceptedRequestIdentity,
    TtsCancellation,
    TtsFailure,
    TtsGenerationResult,
)
from app.workers.chat_worker import ChatWorker
from test_assistant_speech_pipeline import publish_test_readiness


pytestmark = pytest.mark.phase3_red


SENTENCES = (
    "これは一番目に読み上げる十分に長い文章です。",
    "これは二番目に読み上げる十分に長い文章です。",
    "これは三番目に読み上げる十分に長い文章です。",
)


class DeterministicTtsService(QObject):
    generation_succeeded = Signal(object)
    generation_failed = Signal(object)
    generation_cancelled = Signal(object)
    generation_request_accepted = Signal(object)
    request_physically_completed = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[dict[str, object]] = []
        self.pending: list[str] = []
        self.identities: dict[str, TtsAcceptedRequestIdentity] = {}
        self.active_id: str | None = None
        self.referenced: list[tuple[str, Path]] = []
        self.released: list[Path] = []
        self.discarded: list[tuple[str, str]] = []
        self._closing = False

    @property
    def is_closing(self) -> bool:
        return self._closing

    def generate(
        self,
        text: str,
        reference_audio: Path,
        settings: object,
        *,
        request_id: str,
        activation_context: object | None = None,
        character_session_id: str | None = None,
        worker_generation: int | None = None,
        runtime_generation: str | None = None,
    ) -> str:
        self.requests.append(
            {
                "text": text,
                "reference_audio": reference_audio,
                "settings": dict(settings),  # type: ignore[arg-type]
                "request_id": request_id,
            }
        )
        identity = TtsAcceptedRequestIdentity(
            request_id,
            f"reservation-{request_id}",
        )
        self.identities[request_id] = identity
        self.pending.append(request_id)
        self.generation_request_accepted.emit(identity)
        return request_id

    def activate(self, request_id: str) -> None:
        self.pending = [candidate for candidate in self.pending if candidate != request_id]
        self.active_id = request_id

    def cancel_pending(self, request_ids: tuple[str, ...]) -> CancelPendingResult:
        requested = tuple(dict.fromkeys(request_ids))
        removed = tuple(request_id for request_id in requested if request_id in self.pending)
        self.pending = [request_id for request_id in self.pending if request_id not in removed]
        active = tuple(
            request_id for request_id in requested if request_id == self.active_id
        )
        result = CancelPendingResult(
            removed,
            active,
            tuple(
                request_id
                for request_id in requested
                if request_id not in removed and request_id not in active
            ),
        )
        for request_id in removed:
            identity = self.identities[request_id]
            self.generation_cancelled.emit(
                TtsCancellation(
                    request_id,
                    "pending_cancelled",
                    accepted_request=identity,
                )
            )
            self.request_physically_completed.emit(identity)
        return result

    def succeed(
        self,
        request_id: str,
        path: Path | None = None,
    ) -> TtsGenerationResult:
        self.pending = [candidate for candidate in self.pending if candidate != request_id]
        if self.active_id == request_id:
            self.active_id = None
        result = TtsGenerationResult(
            request_id,
            path or Path(f"{request_id}.wav"),
            1,
            0.1,
            self.identities[request_id].reservation_key,
        )
        self.generation_succeeded.emit(result)
        self.request_physically_completed.emit(self.identities[request_id])
        return result

    def fail(self, request_id: str) -> None:
        self.pending = [candidate for candidate in self.pending if candidate != request_id]
        if self.active_id == request_id:
            self.active_id = None
        self.generation_failed.emit(
            TtsFailure(
                request_id,
                "generation_failed",
                "fake failure",
                accepted_request=self.identities[request_id],
            )
        )
        self.request_physically_completed.emit(self.identities[request_id])

    def reference_generated_output(self, request_id: str, path: Path) -> bool:
        self.referenced.append((request_id, path))
        return True

    def release_generated_output(self, path: Path) -> bool:
        self.released.append(path)
        return True

    def discard_generated_output(
        self,
        request_id: str,
        *,
        reservation_key: str,
    ) -> bool:
        self.discarded.append((request_id, reservation_key))
        return True


class DeterministicPlaybackQueue(QObject):
    item_started = Signal(object)
    item_released = Signal(object)
    item_terminal = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.enqueued: list[PlaybackQueueItem] = []
        self.clear_calls = 0

    def enqueue(
        self,
        path: Path,
        *,
        item_id: str,
        artifact_ownership: object | None = None,
        start_authorized: object | None = None,
    ) -> str:
        self.enqueued.append(
            PlaybackQueueItem(
                item_id,
                path.resolve(strict=False),
                artifact_ownership,  # type: ignore[arg-type]
                start_authorized,  # type: ignore[arg-type]
            )
        )
        return item_id

    def clear_and_stop(self) -> None:
        self.clear_calls += 1
        removed = tuple(self.enqueued)
        self.enqueued.clear()
        for item in removed:
            self.item_terminal.emit(
                PlaybackQueueTerminal(item, None, "cancelled", "queue_cleared")
            )

    def cancel_items(self, item_ids: tuple[str, ...]) -> tuple[PlaybackQueueItem, ...]:
        requested = frozenset(dict.fromkeys(item_ids))
        removed = tuple(
            item for item in self.enqueued if item.item_id in requested
        )
        self.enqueued = [
            item for item in self.enqueued if item.item_id not in requested
        ]
        for item in removed:
            self.item_terminal.emit(
                PlaybackQueueTerminal(item, None, "cancelled", "item_cancelled")
            )
        return removed


class ControlledMediaPlayer(QObject):
    errorOccurred = Signal(object, str)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    positionChanged = Signal(int)
    releaseCompleted = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.release_error: Exception | None = None
        self.calls: list[object] = []

    def setAudioOutput(self, output: object) -> None:
        self.calls.append(("audio_output", output))

    def setSource(self, source: QUrl) -> None:
        self.calls.append(("source", source))
        if source.isEmpty() and self.release_error is not None:
            raise self.release_error

    def play(self) -> None:
        self.calls.append("play")
        self.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PlayingState)

    def stop(self) -> None:
        self.calls.append("stop")
        self.playbackStateChanged.emit(QMediaPlayer.PlaybackState.StoppedState)

    def deleteLater(self) -> None:
        self.calls.append("delete")
        self.releaseCompleted.emit()


class HoldingThreadPool:
    def __init__(self) -> None:
        self.workers: list[ChatWorker] = []

    def start(self, worker: ChatWorker) -> None:
        self.workers.append(worker)


class NeverRunChatService:
    def generate_reply(self, _user_text: str, instructions: str | None = None) -> str:
        raise AssertionError(f"worker unexpectedly ran with {instructions=}")


def begin(pipeline: AssistantSpeechPipeline, interaction_id: str) -> None:
    pipeline._begin_legacy_interaction(
        interaction_id,
        reference_audio=Path(f"voice-{interaction_id}.wav"),
        settings={"seed": 1},
    )


def make_pipeline(
    **limits: int,
) -> tuple[
    AssistantSpeechPipeline,
    DeterministicTtsService,
    DeterministicPlaybackQueue,
]:
    tts = DeterministicTtsService()
    queue = DeterministicPlaybackQueue()
    pipeline = AssistantSpeechPipeline(  # type: ignore[arg-type]
        tts,
        queue,
        **limits,
    )
    return pipeline, tts, queue


def request_ids(tts: DeterministicTtsService) -> list[str]:
    return [str(request["request_id"]) for request in tts.requests]


def connect_fake_destroyed(
    backend: ControlledMediaPlayer,
    callback: Callable[..., None],
) -> None:
    backend.releaseCompleted.connect(callback)


def make_real_queue() -> tuple[
    AudioPlaybackQueue,
    AudioPlayer,
    list[ControlledMediaPlayer],
]:
    backends: list[ControlledMediaPlayer] = []

    def factory() -> ControlledMediaPlayer:
        backend = ControlledMediaPlayer()
        backends.append(backend)
        return backend

    player = AudioPlayer(
        media_player_factory=factory,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    return AudioPlaybackQueue(player), player, backends


def process_events(qapp: QApplication) -> None:
    qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def make_profile() -> CharacterProfile:
    return CharacterProfile(
        character_id="phase3",
        display_name="彩音",
        first_person="わたし",
        personality=["優しい"],
        speaking_style=["短く自然に話す"],
        relationship="ユーザーのパートナー",
        response_rules=["必要以上に長くしない"],
        voice=VoiceConfig(
            enabled=True,
            reference_audio="assets/private/test/reference.wav",
            settings={"seed": 4321},
        ),
    )


def make_window(
    tts: DeterministicTtsService,
    runner: HoldingThreadPool,
) -> MainWindow:
    player = AudioPlayer(audio_output=QObject())
    profile = make_profile()
    coordinator = CharacterActivationCoordinator()
    activation = coordinator.accept(
        CharacterActivationPlan(
            character_id=profile.character_id,
            display_name=profile.display_name,
            instructions=profile.build_instructions(),
            voice_profile=ResolvedVoiceProfile(
                "test-voice", 1,
                ResolvedNeutralVoiceProfile(
                    Path(profile.voice.reference_audio), {}, {}
                ),
            ),
            character_lora=None,
        )
    ).attempt
    assert activation is not None
    assert coordinator.commit(activation).outcome.value == "committed"
    activation.voice_authority.bind_readiness(lambda: True)
    publish_test_readiness(activation)
    return MainWindow(
        character_profile=profile,
        chat_service=NeverRunChatService(),  # type: ignore[arg-type]
        tts_service=tts,  # type: ignore[arg-type]
        audio_player=player,
        thread_pool=runner,
        activation_coordinator=coordinator,
        chat_activation=activation,
    )


def submit(window: MainWindow, text: str) -> None:
    window.message_input.setText(text)
    window.send_button.click()


def test_h01_cancel_cohort_is_frozen_before_callback_and_new_b_survives(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline()
    begin(pipeline, "A")
    pipeline.feed_delta("A", SENTENCES[0] + "次の")
    a_request = request_ids(tts)[0]
    callback_count = 0

    def begin_b(_cancellation: TtsCancellation) -> None:
        nonlocal callback_count
        callback_count += 1
        begin(pipeline, "B")
        pipeline.feed_delta("B", SENTENCES[1] + "次の")
        tts.succeed(request_ids(tts)[-1])

    tts.generation_cancelled.connect(begin_b)

    pipeline.cancel_interaction("A")

    assert callback_count == 1
    assert a_request not in tts.pending
    assert pipeline.current_interaction_id == "B"
    assert pipeline.interaction_status("B") is SpeechInteractionStatus.ACTIVE
    assert [item.item_id for item in queue.enqueued] == [
        pipeline.chunks_for_interaction("B")[0].playback_item_id
    ]


def test_h02_nested_begin_c_supersedes_outer_b_before_worker_and_ui_commit(
    qapp: QApplication,
) -> None:
    tts = DeterministicTtsService()
    runner = HoldingThreadPool()
    window = make_window(tts, runner)

    submit(window, "A")
    a_worker = runner.workers[0]
    a_worker.signals.raw_delta_ready.emit(
        a_worker.interaction_id,
        SENTENCES[0] + "次の",
    )
    a_worker.signals.finished.emit(a_worker.interaction_id)

    nested: dict[str, str] = {}

    def begin_c(_cancellation: TtsCancellation) -> None:
        if nested:
            return
        nested["B"] = window._chat_interaction_id or ""
        submit(window, "C")
        nested["C"] = runner.workers[-1].interaction_id

    tts.generation_cancelled.connect(begin_c)
    submit(window, "B")

    pipeline = window._speech_pipeline
    assert pipeline is not None
    b_id = nested["B"]
    c_id = nested["C"]
    pipeline.feed_delta(b_id, SENTENCES[1] + "次の")
    pipeline.feed_delta(c_id, SENTENCES[2] + "次の")
    started_worker_ids = [worker.interaction_id for worker in runner.workers]
    b_chunks = pipeline.chunks_for_interaction(b_id)
    c_chunks = pipeline.chunks_for_interaction(c_id)
    observed = {
        "pipeline_current": pipeline.current_interaction_id,
        "window_current": window._chat_interaction_id,
        "window_worker": (
            window._chat_worker.interaction_id
            if window._chat_worker is not None
            else None
        ),
        "b_active": (
            pipeline.interaction_status(b_id) is SpeechInteractionStatus.ACTIVE
        ),
        "c_active": (
            pipeline.interaction_status(c_id) is SpeechInteractionStatus.ACTIVE
        ),
        "b_worker_started": b_id in started_worker_ids,
        "c_worker_started": c_id in started_worker_ids,
        "b_chunk_statuses": tuple(chunk.status for chunk in b_chunks),
        "c_chunk_statuses": tuple(chunk.status for chunk in c_chunks),
    }

    assert observed == {
        "pipeline_current": c_id,
        "window_current": c_id,
        "window_worker": c_id,
        "b_active": False,
        "c_active": True,
        "b_worker_started": False,
        "c_worker_started": True,
        "b_chunk_statuses": (),
        "c_chunk_statuses": (SpeechChunkStatus.GENERATING,),
    }


def test_reentrancy_c_terminal_callback_enqueues_b_and_release_starts_it(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    paths = {name: tmp_path / f"{name}.wav" for name in "AB"}
    for path in paths.values():
        path.write_bytes(b"wav")
    queue, player, _backends = make_real_queue()
    started: list[str] = []
    a_playback_id: list[str] = []

    def enqueue_b(event: PlaybackTerminal) -> None:
        if a_playback_id and event.playback_id == a_playback_id[0]:
            queue.enqueue(paths["B"], item_id="B")

    player.playback_terminal.connect(enqueue_b)
    queue.item_started.connect(lambda event: started.append(event.item.item_id))
    queue.enqueue(paths["A"], item_id="A")
    process_events(qapp)

    current_playback_id = player.current_playback_id
    assert current_playback_id is not None
    a_playback_id.append(current_playback_id)
    player.stop()
    process_events(qapp)

    assert started == ["A", "B"]
    assert queue.current is not None
    assert queue.current.item_id == "B"


def test_h03_pending_b_before_a_release_failure_survives_and_later_starts(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    paths = {name: tmp_path / f"{name}.wav" for name in "AB"}
    for path in paths.values():
        path.write_bytes(b"wav")
    queue, player, backends = make_real_queue()
    started: list[str] = []
    terminals: list[PlaybackQueueTerminal] = []
    queue.item_started.connect(lambda event: started.append(event.item.item_id))
    queue.item_terminal.connect(terminals.append)
    queue.enqueue(paths["A"], item_id="A")
    queue.enqueue(paths["B"], item_id="B")
    process_events(qapp)
    a_playback_id = player.current_playback_id
    assert a_playback_id is not None
    backends[0].release_error = RuntimeError("A source is still held")

    backends[0].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)

    assert {
        "b_terminals": [
            (event.outcome, event.message)
            for event in terminals
            if event.item.item_id == "B"
        ],
        "pending": [item.item_id for item in queue.pending],
        "started": started,
    } == {
        "b_terminals": [],
        "pending": ["B"],
        "started": ["A"],
    }

    backends[0].release_error = None
    assert player.retry_release(a_playback_id)
    process_events(qapp)

    assert started == ["A", "B"]
    assert queue.current is not None
    assert queue.current.item_id == "B"


def test_h03_b_enqueued_after_a_release_failure_notification_survives(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    paths = {name: tmp_path / f"{name}.wav" for name in "AB"}
    for path in paths.values():
        path.write_bytes(b"wav")
    queue, player, backends = make_real_queue()
    started: list[str] = []
    terminals: list[PlaybackQueueTerminal] = []
    queue.item_started.connect(lambda event: started.append(event.item.item_id))
    queue.item_terminal.connect(terminals.append)
    player.source_release_failed.connect(
        lambda _event: queue.enqueue(paths["B"], item_id="B")
    )
    queue.enqueue(paths["A"], item_id="A")
    process_events(qapp)
    a_playback_id = player.current_playback_id
    assert a_playback_id is not None
    backends[0].release_error = RuntimeError("A source is still held")

    backends[0].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)

    assert all(event.item.item_id != "B" for event in terminals)
    assert [item.item_id for item in queue.pending] == ["B"]

    backends[0].release_error = None
    assert player.retry_release(a_playback_id)
    process_events(qapp)

    assert started == ["A", "B"]
    assert queue.current is not None
    assert queue.current.item_id == "B"


def test_m01_cancelled_active_tts_holds_one_global_ahead_slot_until_terminal(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline(ahead_chunks=2)
    begin(pipeline, "A")
    pipeline.feed_delta("A", SENTENCES[0] + "次の")
    a_request_id = request_ids(tts)[0]
    tts.activate(a_request_id)

    begin(pipeline, "B")
    pipeline.feed_delta("B", "".join(SENTENCES) + "次の")
    b_before_terminal = tuple(
        chunk.request_id
        for chunk in pipeline.chunks_for_interaction("B")
        if chunk.request_id is not None
    )

    late_result = tts.succeed(a_request_id)
    b_after_terminal = tuple(
        chunk.request_id
        for chunk in pipeline.chunks_for_interaction("B")
        if chunk.request_id is not None
    )
    tts.generation_succeeded.emit(late_result)
    b_after_duplicate_terminal = tuple(
        chunk.request_id
        for chunk in pipeline.chunks_for_interaction("B")
        if chunk.request_id is not None
    )

    assert len(b_before_terminal) == 1
    assert len(b_after_terminal) == 2
    assert b_after_duplicate_terminal == b_after_terminal
    assert tts.discarded == [(a_request_id, late_result.reservation_key)]


def test_reentrancy_e_late_cancelled_a_success_is_cleaned_without_touching_b(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=2)
    begin(pipeline, "A")
    pipeline.feed_delta("A", SENTENCES[0] + "次の")
    a_request_id = request_ids(tts)[0]
    tts.activate(a_request_id)
    begin(pipeline, "B")
    pipeline.feed_delta("B", SENTENCES[1] + "次の")

    result = tts.succeed(a_request_id)

    a_chunk = pipeline.chunks_for_interaction("A")[0]
    assert a_chunk.status is SpeechChunkStatus.DISCARDED
    assert tts.discarded == [(a_request_id, result.reservation_key)]
    assert pipeline.current_interaction_id == "B"
    assert pipeline.interaction_status("B") is SpeechInteractionStatus.ACTIVE
    assert queue.enqueued == []


def test_reentrancy_f_late_a_failure_does_not_touch_b(qapp: QApplication) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=2)
    begin(pipeline, "A")
    pipeline.feed_delta("A", SENTENCES[0] + "次の")
    a_request_id = request_ids(tts)[0]
    tts.activate(a_request_id)
    begin(pipeline, "B")
    pipeline.feed_delta("B", SENTENCES[1] + "次の")

    tts.fail(a_request_id)

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.CANCELLED
    assert pipeline.current_interaction_id == "B"
    assert pipeline.interaction_status("B") is SpeechInteractionStatus.ACTIVE
    assert pipeline.chunks_for_interaction("B")[0].status is SpeechChunkStatus.GENERATING
    assert queue.enqueued == []


def test_m02_old_speech_failure_cannot_overwrite_current_b_ui_status(
    qapp: QApplication,
) -> None:
    tts = DeterministicTtsService()
    runner = HoldingThreadPool()
    window = make_window(tts, runner)
    submit(window, "A")
    a_worker = runner.workers[0]
    a_worker.signals.finished.emit(a_worker.interaction_id)
    submit(window, "B")
    b_worker = runner.workers[1]
    window.statusBar().showMessage("B is active")
    pipeline = window._speech_pipeline
    assert pipeline is not None

    pipeline.speech_failed.emit(
        SpeechFailure(a_worker.interaction_id, "old_failure", "old A failed")
    )

    assert pipeline.current_interaction_id == b_worker.interaction_id
    assert window.statusBar().currentMessage() == "B is active"


def test_worker_finished_signal_is_not_runner_return_and_defers_b_start(
    qapp: QApplication,
) -> None:
    class FinishedBeforeReturnRunner(HoldingThreadPool):
        window: MainWindow | None = None

        def start(self, worker: ChatWorker) -> None:
            self.workers.append(worker)
            if len(self.workers) != 1:
                return

            def submit_b(_interaction_id: str) -> None:
                assert self.window is not None
                submit(self.window, "B")

            worker.signals.finished.connect(submit_b)
            worker.signals.finished.emit(worker.interaction_id)
            # start() has deliberately not returned while B tries to enter.
            assert self.window is not None
            assert worker.interaction_id in self.window._chat_records

    runner = FinishedBeforeReturnRunner()
    coordinator = CharacterActivationCoordinator()
    activation = coordinator.accept(
        CharacterActivationPlan("default", "まどか", "You are Madoka.", None, None)
    ).attempt
    assert activation is not None
    assert coordinator.commit(activation).outcome.value == "committed"
    window = MainWindow(
        chat_service=NeverRunChatService(),  # type: ignore[arg-type]
        thread_pool=runner,
        activation_coordinator=coordinator,
        chat_activation=activation,
    )
    runner.window = window

    submit(window, "A")

    assert len(runner.workers) == 1
    assert runner.workers[0].interaction_id != window._chat_interaction_id
    assert window.waiting_chat_start_count == 1


def test_identity_contract_rejects_duplicate_live_queue_item_id(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    queue, _player, _backends = make_real_queue()

    queue.enqueue(first, item_id="duplicate")
    with pytest.raises(ValueError, match="item_id"):
        queue.enqueue(second, item_id="duplicate")


def test_unknown_and_stale_playback_attempts_cannot_advance_current_item(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    paths = {name: tmp_path / f"{name}.wav" for name in "AB"}
    for path in paths.values():
        path.write_bytes(b"wav")
    queue, player, backends = make_real_queue()
    started: list[PlaybackQueueStarted] = []
    terminals: list[PlaybackQueueTerminal] = []
    queue.item_started.connect(started.append)
    queue.item_terminal.connect(terminals.append)
    queue.enqueue(paths["A"], item_id="A")
    queue.enqueue(paths["B"], item_id="B")
    process_events(qapp)
    a_playback_id = started[0].playback_id

    player.playback_terminal.emit(
        PlaybackTerminal("unknown", paths["A"].resolve(), "failed", "unknown")
    )
    player.source_released.emit(PlaybackReleased("unknown", paths["A"].resolve()))
    assert queue.current is not None
    assert queue.current.item_id == "A"
    assert terminals == []

    backends[0].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    process_events(qapp)
    assert queue.current is not None
    assert queue.current.item_id == "B"

    player.playback_terminal.emit(
        PlaybackTerminal(a_playback_id, paths["A"].resolve(), "failed", "stale")
    )
    player.source_released.emit(
        PlaybackReleased(a_playback_id, paths["A"].resolve())
    )

    assert queue.current is not None
    assert queue.current.item_id == "B"
    assert [(event.item.item_id, event.outcome) for event in terminals] == [
        ("A", "completed")
    ]
