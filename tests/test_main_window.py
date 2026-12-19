from __future__ import annotations

from app.models.chat_execution import ResponseCompleteness

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtMultimedia import QMediaPlayer

from app.main_window import MainWindow
from app.models.character_activation import (
    ActivationCleanupStatus,
    ActivationError,
    CharacterActivationPlan,
)
from app.models.character_profile import CharacterProfile, VoiceConfig
from app.models.voice_profile import ResolvedNeutralVoiceProfile, ResolvedVoiceProfile
from app.models.chat_timing import ChatTimingMetrics
from app.services.activation_owned_chat import ActivationOwnedChatRequest
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.audio_player import (
    AudioPlayer,
    PlaybackReleaseFailed,
    PlaybackReleased,
    PlaybackStarted,
    PlaybackTerminal,
)
from app.services.openai_chat_service import OpenAIChatResult, OpenAIChatServiceError
from app.services.openai_chat_service import DEFAULT_INSTRUCTIONS
from app.services.assistant_speech_pipeline import SpeechInteractionStatus
from app.workers.chat_worker import ChatWorker
from app.services.tts_service import (
    TtsFailure,
    TtsCancellation,
    TtsAcceptedRequestIdentity,
    CancelPendingResult,
    TtsGenerationResult,
    TtsPreloadFailure,
    TtsService,
    TtsSubmissionToken,
    TtsTimingMetrics,
)
from app.services.owned_wav_registry import (
    OwnedWavFact,
    OwnedWavLimitExceeded,
    OwnedWavState,
    OwnershipBoundaryError,
)
from test_assistant_speech_pipeline import publish_test_readiness


class SyncThreadPool:
    def start(self, worker: ChatWorker) -> None:
        worker.run()


class HoldingThreadPool:
    def __init__(self) -> None:
        self.workers: list[ChatWorker] = []

    def start(self, worker: ChatWorker) -> None:
        self.workers.append(worker)


class CompletionAwareThreadPool(HoldingThreadPool):
    def __init__(self) -> None:
        super().__init__()
        self.completed = True

    def start(self, worker: ChatWorker) -> None:
        self.completed = False
        super().start(worker)

    def all_executions_completed(self) -> bool:
        return self.completed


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


    def generate_reply_with_metrics(self, user_text, instructions=None):
        return OpenAIChatResult(self.generate_reply(user_text, instructions), ChatTimingMetrics(), ResponseCompleteness.COMPLETE)


class FakeStreamingChatService:
    def __init__(
        self,
        deltas: list[str] | None = None,
        reply: str = "こんにちは。",
        error: OpenAIChatServiceError | None = None,
    ) -> None:
        self.deltas = ["こん", "にちは", "。"] if deltas is None else deltas
        self.reply = reply
        self.error = error
        self.requests: list[str] = []
        self.instructions: list[str | None] = []

    def stream_reply_with_metrics(
        self,
        user_text: str,
        instructions: str | None = None,
        on_delta: object | None = None,
        is_cancelled: object | None = None,
    ) -> OpenAIChatResult:
        self.requests.append(user_text)
        self.instructions.append(instructions)
        for delta in self.deltas:
            if callable(on_delta):
                on_delta(delta)
        if self.error is not None:
            raise self.error
        return OpenAIChatResult(
            reply=self.reply,
            timing=ChatTimingMetrics(
                api_elapsed_seconds=1.2,
                api_first_delta_elapsed_seconds=0.2,
                input_tokens=3,
                output_tokens=4,
                request_id="req_main_stream",
            ),
            completeness=ResponseCompleteness.COMPLETE,
        )


class FakeTtsService(QObject):
    generation_succeeded = Signal(object)
    generation_failed = Signal(object)
    generation_cancelled = Signal(object)
    generation_request_accepted = Signal(object)
    request_physically_completed = Signal(object)
    preload_failed = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[dict[str, object]] = []
        self.is_running = False
        self.is_closing = False
        self.referenced: list[tuple[str, Path]] = []
        self.released: list[Path] = []
        self.discarded: list[tuple[str, str]] = []
        self.identities: dict[str, TtsAcceptedRequestIdentity] = {}
        self.reference_result = True

    @property
    def worker_startup_required(self) -> bool:
        return not self.is_running

    def generate(
        self,
        text: str,
        reference_audio: Path,
        settings: dict[str, object],
        *,
        request_id: str | None = None,
        activation_context: object | None = None,
        character_session_id: str | None = None,
        worker_generation: int | None = None,
        runtime_generation: str | None = None,
    ) -> str:
        request_id = request_id or "tts-request"
        self.requests.append(
            {
                "text": text,
                "reference_audio": reference_audio,
                "settings": settings,
                "request_id": request_id,
            }
        )
        self.is_running = True
        identity = TtsAcceptedRequestIdentity(
            request_id,
            f"fake-reservation-{request_id}",
        )
        self.identities[request_id] = identity
        self.generation_request_accepted.emit(identity)
        return request_id

    def reference_generated_output(self, request_id: str, output_path: Path) -> bool:
        self.referenced.append((request_id, output_path))
        return self.reference_result

    def release_generated_output(self, output_path: Path) -> bool:
        self.released.append(output_path)
        return True

    def discard_generated_output(
        self,
        request_id: str,
        *,
        reservation_key: str,
    ) -> bool:
        self.discarded.append((request_id, reservation_key))
        return True

    def cancel_pending(self, request_ids: tuple[str, ...]) -> CancelPendingResult:
        requested = set(request_ids)
        removed = tuple(
            str(request["request_id"])
            for request in self.requests
            if str(request["request_id"]) in requested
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
        return CancelPendingResult(removed, (), ())


class FakeAudioPlayer(QObject):
    playback_failed = Signal(object, str)
    playback_started = Signal(object)
    source_released = Signal(object)
    playback_attempt_started = Signal(object)
    playback_terminal = Signal(object)
    source_release_failed = Signal(object)

    def __init__(
        self,
        *,
        auto_start: bool = True,
        auto_release: bool = False,
    ) -> None:
        super().__init__()
        self.paths: list[Path] = []
        self.playback_ids: list[str] = []
        self.auto_start = auto_start
        self.auto_release = auto_release
        self.current: tuple[str, Path] | None = None

    def play(
        self,
        path: Path,
        *,
        playback_id: str | None = None,
        start_authorized: object | None = None,
    ) -> bool:
        if callable(start_authorized) and not start_authorized():
            return False
        self.paths.append(path)
        resolved_id = playback_id or "fake"
        self.playback_ids.append(resolved_id)
        self.current = (resolved_id, path.resolve(strict=False))
        if self.auto_start:
            self.playback_started.emit(path)
            self.playback_attempt_started.emit(
                PlaybackStarted(resolved_id, path.resolve(strict=False))
            )
        if self.auto_release:
            self.playback_terminal.emit(
                PlaybackTerminal(resolved_id, path.resolve(strict=False), "completed")
            )
            self.source_released.emit(
                PlaybackReleased(resolved_id, path.resolve(strict=False))
            )
            self.current = None
        return True

    def stop(self, *, playback_id: str | None = None) -> None:
        if self.current is None:
            return
        current_playback_id, path = self.current
        if playback_id is not None and playback_id != current_playback_id:
            return
        self.playback_terminal.emit(
            PlaybackTerminal(current_playback_id, path, "cancelled", "stopped")
        )
        self.source_released.emit(PlaybackReleased(current_playback_id, path))
        self.current = None


class SyncFailingMediaPlayer(QObject):
    errorOccurred = Signal(object, str)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    positionChanged = Signal(int)
    releaseCompleted = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.fail_source_clear = True

    def setAudioOutput(self, _output: object) -> None:
        pass

    def setSource(self, source: QUrl) -> None:
        if source.isEmpty() and self.fail_source_clear:
            raise RuntimeError("source still held")

    def play(self) -> None:
        self.errorOccurred.emit(QMediaPlayer.Error.ResourceError, "sync play failure")

    def stop(self) -> None:
        pass

    def deleteLater(self) -> None:
        self.releaseCompleted.emit()


def make_profile(
    display_name: str = "彩音",
    voice: VoiceConfig | None = None,
) -> CharacterProfile:
    return CharacterProfile(
        character_id="test",
        display_name=display_name,
        first_person="わたし",
        personality=["優しい"],
        speaking_style=["短く自然に話す"],
        relationship="ユーザーのパートナー",
        response_rules=["必要以上に長くしない"],
        voice=voice,
    )


def make_voice_config(enabled: bool = True) -> VoiceConfig:
    return VoiceConfig(
        enabled=enabled,
        reference_audio="assets/private/test/reference.wav",
        settings={"seed": 4321},
    )


def make_activated_window(**kwargs: object) -> MainWindow:
    """Provide exact Chat binding and test-only ready voice for legacy UI tests."""
    test_voice_authority = bool(kwargs.pop("test_voice_authority", False))
    profile = kwargs.get("character_profile")
    assert profile is None or isinstance(profile, CharacterProfile)
    coordinator = CharacterActivationCoordinator()
    configured_voice = profile.voice if profile else None
    resolved_voice = (
        ResolvedVoiceProfile(
            voice_profile_id=f"test-{profile.character_id}",
            revision=1,
            neutral=ResolvedNeutralVoiceProfile(
                reference_audio=Path(configured_voice.reference_audio),
                preprocessing={},
                backend_options=configured_voice.settings,
            ),
        )
        if configured_voice is not None and configured_voice.enabled
        else None
    )
    if resolved_voice is None and test_voice_authority:
        resolved_voice = ResolvedVoiceProfile(
            "test-voice", 1,
            ResolvedNeutralVoiceProfile(Path("voice.wav"), {}, {}),
        )
    plan = CharacterActivationPlan(
        character_id=profile.character_id if profile else "default",
        display_name=profile.display_name if profile else "あかり",
        instructions=profile.build_instructions() if profile else DEFAULT_INSTRUCTIONS,
        voice_profile=resolved_voice,
        character_lora=None,
    )
    activation = coordinator.accept(plan).attempt
    assert activation is not None
    assert coordinator.commit(activation).outcome.value == "committed"
    if resolved_voice is not None:
        activation.voice_authority.bind_readiness(lambda: True)
        publish_test_readiness(activation)
    return MainWindow(
        **kwargs,
        activation_coordinator=coordinator,
        chat_activation=activation,
    )


def test_main_window_can_be_created(qapp: QApplication) -> None:
    window = MainWindow()

    assert window.windowTitle() == "Puella Partner"
    assert window.size().width() == 1100
    assert window.size().height() == 720


def test_submit_message_appends_history(qapp: QApplication) -> None:
    window = make_activated_window(chat_service=FakeChatService(), thread_pool=SyncThreadPool())
    window.message_input.setText("こんにちは")

    window.send_button.click()

    assert "あなた: こんにちは" in window.history_edit.toPlainText()
    assert window.message_input.text() == ""


def test_return_key_submits_message(qapp: QApplication) -> None:
    window = make_activated_window(chat_service=FakeChatService(), thread_pool=SyncThreadPool())
    window.message_input.setText("Enterから送信")

    window.message_input.returnPressed.emit()

    assert "あなた: Enterから送信" in window.history_edit.toPlainText()
    assert window.message_input.text() == ""


def test_reply_is_added_to_history(qapp: QApplication) -> None:
    window = make_activated_window(
        chat_service=FakeChatService(replies=["こんにちは、あかりです"]),
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("こんにちは")

    window.send_button.click()

    history = window.history_edit.toPlainText()
    assert "あなた: こんにちは" in history
    assert "あかり: こんにちは、あかりです" in history


def test_ui_display_timing_is_recorded_without_logging_user_text(
    qapp: QApplication,
    capsys: pytest.CaptureFixture[str],
) -> None:
    window = make_activated_window(
        chat_service=FakeChatService(replies=["返答です"]),
        thread_pool=SyncThreadPool(),
        timer=SequenceTimer([100.0, 104.5, 105.0]),
    )
    window.message_input.setText("SECRET_USER_MESSAGE")

    window.send_button.click()

    assert window._last_chat_timing is not None
    assert window._last_chat_timing.ui_first_display_elapsed_seconds == pytest.approx(4.5)
    assert window._last_chat_timing.ui_total_elapsed_seconds == pytest.approx(5.0)
    output = capsys.readouterr().out
    assert "[ChatTiming] first_ui_display elapsed=4.500s" in output
    assert "[ChatTiming] ui_complete total_elapsed=5.000s" in output
    assert "SECRET_USER_MESSAGE" not in output


def test_character_profile_instructions_are_passed_to_worker(
    qapp: QApplication,
) -> None:
    profile = make_profile()
    service = FakeChatService(replies=["任せてください"])
    window = make_activated_window(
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
    window = make_activated_window(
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
    window = make_activated_window(
        character_profile=make_profile(display_name="彩音"),
        chat_service=service,
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("失敗する送信")

    window.send_button.click()

    assert "彩音: APIエラーです" in window.history_edit.toPlainText()


def test_active_response_allows_interrupting_submit(qapp: QApplication) -> None:
    service = FakeChatService()
    thread_pool = HoldingThreadPool()
    window = make_activated_window(chat_service=service, thread_pool=thread_pool)
    window.message_input.setText("最初の送信")

    window.send_button.click()
    window.message_input.setText("二重送信")
    window.send_current_message()

    assert service.requests == []
    assert len(thread_pool.workers) == 2
    assert thread_pool.workers[0].is_stop_requested()
    assert window._chat_worker is thread_pool.workers[1]
    assert window.history_edit.toPlainText().count("あなた:") == 2
    assert window.send_button.isEnabled()


def test_owner_waits_for_physical_runner_completion_after_finished_signal(
    qapp: QApplication,
) -> None:
    runner = CompletionAwareThreadPool()
    window = make_activated_window(chat_service=FakeChatService(), thread_pool=runner)
    window.message_input.setText("A")
    window.send_button.click()
    first = runner.workers[0]

    first.signals.finished.emit(first.interaction_id)

    assert window._chat_worker is None
    assert not window.chat_worker_runs_completed
    assert window.send_button.isEnabled()
    assert first.interaction_id in window._chat_records
    window.message_input.setText("B")
    window.send_button.click()
    assert len(runner.workers) == 2

    runner.completed = True
    window._on_chat_execution_completed(
        SimpleNamespace(
            identity=SimpleNamespace(interaction_id=first.interaction_id)
        )
    )
    assert first.interaction_id not in window._chat_records
    assert not window.chat_worker_runs_completed
    assert window.send_button.isEnabled()


def test_main_window_exposes_idempotent_current_chat_stop(
    qapp: QApplication,
) -> None:
    runner = HoldingThreadPool()
    window = make_activated_window(chat_service=FakeChatService(), thread_pool=runner)
    window.message_input.setText("stop")
    window.send_button.click()

    assert window.request_chat_stop()
    assert window.request_chat_stop()
    assert runner.workers[0].is_stop_requested()


def test_streaming_reply_updates_one_assistant_message(qapp: QApplication) -> None:
    service = FakeStreamingChatService()
    window = make_activated_window(chat_service=service, thread_pool=SyncThreadPool())
    window.message_input.setText("こんにちは")

    window.send_button.click()

    history = window.history_edit.toPlainText()
    assert history.count("あなた:") == 1
    assert history.count("あかり:") == 1
    assert "あかり: こんにちは。" in history
    assert service.requests == ["こんにちは"]
    assert window.send_button.isEnabled()


def test_streaming_character_profile_instructions_are_preserved(
    qapp: QApplication,
) -> None:
    profile = make_profile()
    service = FakeStreamingChatService()
    window = make_activated_window(
        character_profile=profile,
        chat_service=service,
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("お願い")

    window.send_button.click()

    assert service.instructions == [profile.build_instructions()]
    assert "彩音: こんにちは。" in window.history_edit.toPlainText()


def test_streaming_error_before_first_delta_replaces_assistant_message(
    qapp: QApplication,
) -> None:
    service = FakeStreamingChatService(
        deltas=[],
        error=OpenAIChatServiceError("APIエラーです"),
    )
    window = make_activated_window(chat_service=service, thread_pool=SyncThreadPool())
    window.message_input.setText("失敗する送信")

    window.send_button.click()

    history = window.history_edit.toPlainText()
    assert "あかり: APIエラーです" in history
    assert history.count("あかり:") == 1
    assert window.send_button.isEnabled()


def test_streaming_midstream_error_keeps_partial_text_and_restores_busy(
    qapp: QApplication,
) -> None:
    service = FakeStreamingChatService(
        deltas=["今日は", "大変だったんだ"],
        error=OpenAIChatServiceError("APIエラーです"),
    )
    window = make_activated_window(chat_service=service, thread_pool=SyncThreadPool())
    window.message_input.setText("途中で失敗")

    window.send_button.click()

    history = window.history_edit.toPlainText()
    assert "あかり: 今日は大変だったんだ" in history
    assert "（通信エラーにより返信が途中で終了しました）" in history
    assert "APIエラーです" not in history
    assert history.count("あかり:") == 1
    assert window.send_button.isEnabled()


def test_error_allows_resubmission(qapp: QApplication) -> None:
    service = FakeChatService(
        replies=["次は成功です"],
        errors=[OpenAIChatServiceError("APIキーが設定されていません")],
    )
    window = make_activated_window(chat_service=service, thread_pool=SyncThreadPool())

    window.message_input.setText("失敗する送信")
    window.send_button.click()
    window.message_input.setText("再送信")
    window.send_button.click()

    history = window.history_edit.toPlainText()
    assert "あかり: APIキーが設定されていません" in history
    assert "あかり: 次は成功です" in history
    assert service.requests == ["失敗する送信", "再送信"]
    assert window.send_button.isEnabled()


def test_blank_message_is_not_appended(qapp: QApplication) -> None:
    window = make_activated_window()
    window.message_input.setText("   ")

    window.send_current_message()

    assert window.history_edit.toPlainText() == ""
    assert window.message_input.text() == "   "


def test_missing_portrait_does_not_prevent_startup(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    missing_path = tmp_path / "missing.png"

    window = make_activated_window(portrait_path=missing_path)

    assert window.portrait_label.text() == "立ち絵が見つかりません"
    assert window.windowTitle() == "Puella Partner"


def test_partial_reply_does_not_start_tts_but_final_reply_does(
    qapp: QApplication,
) -> None:
    thread_pool = HoldingThreadPool()
    tts_service = FakeTtsService()
    audio_player = FakeAudioPlayer()
    window = make_activated_window(
        character_profile=make_profile(voice=make_voice_config()),
        chat_service=FakeStreamingChatService(),
        tts_service=tts_service,
        audio_player=audio_player,
        thread_pool=thread_pool,
    )
    window.message_input.setText("こんにちは")
    window.send_button.click()
    worker = thread_pool.workers[0]

    interaction_id = worker.interaction_id
    worker.signals.partial_reply_ready.emit(interaction_id, "途中の返答")
    assert tts_service.requests == []

    worker.signals.raw_delta_ready.emit(interaction_id, "完成した返答")
    assert tts_service.requests == []
    worker.signals.reply_ready.emit(
        interaction_id, "完成した返答", ChatTimingMetrics()
    )
    assert len(tts_service.requests) == 1
    assert tts_service.requests[0]["text"] == "完成した返答"
    assert tts_service.requests[0]["settings"] == {"seed": 4321}


def test_tts_generation_does_not_delay_chat_ui_recovery(qapp: QApplication) -> None:
    tts_service = FakeTtsService()
    audio_player = FakeAudioPlayer()
    window = make_activated_window(
        character_profile=make_profile(voice=make_voice_config()),
        chat_service=FakeChatService(replies=["音声生成待ちです"]),
        tts_service=tts_service,
        audio_player=audio_player,
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("話して")

    window.send_button.click()

    assert len(tts_service.requests) == 1
    assert window.send_button.isEnabled()
    assert "彩音: 音声生成待ちです" in window.history_edit.toPlainText()


def test_disabled_voice_keeps_text_only_flow(qapp: QApplication) -> None:
    tts_service = FakeTtsService()
    audio_player = FakeAudioPlayer()
    window = make_activated_window(
        character_profile=make_profile(voice=make_voice_config(enabled=False)),
        chat_service=FakeChatService(replies=["テキストだけです"]),
        tts_service=tts_service,
        audio_player=audio_player,
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("話して")

    window.send_button.click()

    assert tts_service.requests == []
    assert "彩音: テキストだけです" in window.history_edit.toPlainText()
    assert window.speech_pipeline is not None
    metrics = window.speech_pipeline.interaction_metrics(window._chat_interaction_id)
    assert metrics.status is SpeechInteractionStatus.TEXT_ONLY
    assert metrics.first_playback_started_at is None
    assert metrics.final_playback_completed_at is None


def test_tts_failure_keeps_completed_assistant_reply(qapp: QApplication) -> None:
    tts_service = FakeTtsService()
    audio_player = FakeAudioPlayer()
    window = make_activated_window(
        character_profile=make_profile(voice=make_voice_config()),
        chat_service=FakeChatService(replies=["返答は残ります"]),
        tts_service=tts_service,
        audio_player=audio_player,
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("失敗して")
    window.send_button.click()
    history_before = window.history_edit.toPlainText()

    request_id = str(tts_service.requests[0]["request_id"])
    tts_service.generation_failed.emit(
        TtsFailure(
            request_id,
            "generation_failed",
            "fake failure",
            accepted_request=tts_service.identities[request_id],
        )
    )

    assert window.history_edit.toPlainText() == history_before
    assert "返答は残ります" in history_before
    assert "fake failure" in window.statusBar().currentMessage()


def test_preload_failure_does_not_block_text_reply(qapp: QApplication) -> None:
    tts_service = FakeTtsService()
    audio_player = FakeAudioPlayer()
    window = make_activated_window(
        character_profile=make_profile(voice=make_voice_config()),
        chat_service=FakeChatService(replies=["テキスト応答は利用できます"]),
        tts_service=tts_service,
        audio_player=audio_player,
        thread_pool=SyncThreadPool(),
    )
    tts_service.preload_failed.emit(
        TtsPreloadFailure("preload-1", "model_load_failed", "fake preload failure")
    )

    window.message_input.setText("話して")
    window.send_button.click()

    assert "彩音: テキスト応答は利用できます" in window.history_edit.toPlainText()
    assert len(tts_service.requests) == 1


def test_tts_success_triggers_audio_player(qapp: QApplication, tmp_path: Path) -> None:
    tts_service = FakeTtsService()
    audio_player = FakeAudioPlayer()
    window = make_activated_window(
        character_profile=make_profile(voice=make_voice_config()),
        chat_service=FakeChatService(replies=["音声として再生する返答です"]),
        tts_service=tts_service,
        audio_player=audio_player,
        thread_pool=SyncThreadPool(),
    )
    output_path = tmp_path / "reply.wav"
    window.message_input.setText("話して")
    window.send_button.click()
    request_id = str(tts_service.requests[0]["request_id"])

    tts_service.generation_succeeded.emit(
        TtsGenerationResult(
            request_id,
            output_path,
            1234,
            0.5,
            tts_service.identities[request_id].reservation_key,
        )
    )
    qapp.processEvents()

    assert audio_player.paths == [output_path]
    assert tts_service.referenced == [(request_id, output_path.resolve())]


def test_tts_cleanup_requires_matching_playback_id(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    tts_service = FakeTtsService()
    audio_player = FakeAudioPlayer(auto_release=False)
    window = make_activated_window(
        character_profile=make_profile(voice=make_voice_config()),
        chat_service=FakeChatService(replies=["解放相関を確認する返答です"]),
        tts_service=tts_service,
        audio_player=audio_player,
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("話して")
    window.send_button.click()
    request_id = str(tts_service.requests[0]["request_id"])
    output_path = (tmp_path / "reply.wav").resolve()
    tts_service.generation_succeeded.emit(
        TtsGenerationResult(
            request_id,
            output_path,
            1,
            0.1,
            tts_service.identities[request_id].reservation_key,
        )
    )
    qapp.processEvents()
    playback_id = audio_player.playback_ids[0]

    audio_player.source_released.emit(PlaybackReleased("stale", output_path))
    assert tts_service.released == []

    audio_player.playback_terminal.emit(
        PlaybackTerminal(playback_id, output_path, "completed")
    )
    audio_player.source_released.emit(PlaybackReleased(playback_id, output_path))
    assert tts_service.released == [output_path]


def test_media_release_boundary_failure_retains_service_obligation(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = TtsService(output_dir=tmp_path / "outputs")
    registry = service.owned_wavs
    registry.max_files = 1
    audio_player = FakeAudioPlayer(auto_release=False)
    accepted_ids: list[str] = []
    submission_tokens: list[TtsSubmissionToken] = []

    def accept_without_worker(
        _text: str,
        reference_audio: Path,
        settings: object,
        *,
        request_id: str,
        submission_token: TtsSubmissionToken,
        **_provenance: object,
    ) -> str:
        accepted_ids.append(request_id)
        submission_tokens.append(submission_token)
        return request_id

    monkeypatch.setattr(service, "generate", accept_without_worker)
    window = make_activated_window(
        tts_service=service, audio_player=audio_player, test_voice_authority=True
    )
    assert window._speech_pipeline is not None
    window._speech_pipeline.begin_interaction(
        "release-interaction",
        chat_request=window._chat_request_registry.accept(
            window.chat_activation, request_id="release-interaction"
        ),
        reference_audio="voice.wav",
    )
    window._speech_pipeline.feed_delta(
        "release-interaction", "release boundaryを確認する十分に長い文章です。"
    )
    window._speech_pipeline.finish_interaction(
        "release-interaction", "release boundaryを確認する十分に長い文章です。"
    )
    request_id = accepted_ids[0]
    output_path = registry.reserve(request_id)
    registry.mark_writing(request_id)
    output_path.write_bytes(b"wav")
    registry.mark_ready(request_id, output_path)
    reservation_key = registry.get(request_id).reservation_key
    boundary_available = True
    original_assert_owned_path = registry._assert_owned_path

    def fail_release_boundary(path: Path) -> None:
        if not boundary_available and path.resolve(strict=False) == output_path:
            raise OwnershipBoundaryError("temporary media release boundary failure")
        original_assert_owned_path(path)

    monkeypatch.setattr(registry, "_assert_owned_path", fail_release_boundary)

    try:
        service.generation_succeeded.emit(
            TtsGenerationResult(
                request_id,
                output_path,
                1,
                0.1,
                reservation_key,
                submission_token=submission_tokens[0],
            )
        )
        qapp.processEvents()
        playback_id = audio_player.playback_ids[0]

        boundary_available = False
        audio_player.playback_terminal.emit(
            PlaybackTerminal(playback_id, output_path, "completed")
        )
        audio_player.source_released.emit(
            PlaybackReleased(playback_id, output_path)
        )

        record = registry.get(request_id)
        assert record is not None
        assert record.referenced
        assert not record.released
        assert not record.cleanup_requested
        obligation = service._output_obligations[reservation_key]
        assert obligation.pending_facts == frozenset(
            {
                OwnedWavFact.MEDIA_RELEASED,
                OwnedWavFact.CLEANUP_REQUESTED,
            }
        )
        with pytest.raises(OwnedWavLimitExceeded):
            registry.reserve("blocked")

        boundary_available = True
        service.retry_cleanup_handoffs()

        assert registry.get(request_id).state is OwnedWavState.DELETED
        assert service._output_obligations == {}
        registry.reserve("replacement")
    finally:
        service.owned_wavs.close()


def test_tts_success_during_closing_is_discarded_without_playback(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    tts_service = FakeTtsService()
    tts_service.is_closing = True
    audio_player = FakeAudioPlayer()
    window = make_activated_window(tts_service=tts_service, audio_player=audio_player)
    output_path = tmp_path / "closing.wav"

    tts_service.generation_succeeded.emit(
        TtsGenerationResult(
            "closing-request",
            output_path,
            1,
            0.1,
            "closing-reservation",
        )
    )

    assert audio_player.paths == []
    assert tts_service.discarded == [
        ("closing-request", "closing-reservation")
    ]


def test_reference_failure_discards_exact_result_reservation(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    tts_service = FakeTtsService()
    tts_service.reference_result = False
    audio_player = FakeAudioPlayer()
    window = make_activated_window(
        character_profile=make_profile(voice=make_voice_config()),
        chat_service=FakeChatService(replies=["参照失敗を確認する返答です"]),
        tts_service=tts_service,
        audio_player=audio_player,
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("話して")
    window.send_button.click()
    request_id = str(tts_service.requests[0]["request_id"])
    output_path = (tmp_path / "reference-failure.wav").resolve()

    tts_service.generation_succeeded.emit(
        TtsGenerationResult(
            request_id,
            output_path,
            1,
            0.1,
            tts_service.identities[request_id].reservation_key,
        )
    )

    assert tts_service.referenced == [(request_id, output_path)]
    assert tts_service.discarded == [
        (request_id, tts_service.identities[request_id].reservation_key)
    ]
    assert audio_player.paths == []


def test_full_response_playback_releases_more_than_registry_limit(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = TtsService(output_dir=tmp_path / "outputs")
    audio_player = FakeAudioPlayer(auto_release=True)
    window = make_activated_window(
        tts_service=service, audio_player=audio_player, test_voice_authority=True
    )
    accepted_ids: list[str] = []
    submission_tokens: list[TtsSubmissionToken] = []

    def accept_without_worker(
        _text: str,
        reference_audio: Path,
        settings: object,
        *,
        request_id: str,
        submission_token: TtsSubmissionToken,
        **_provenance: object,
    ) -> str:
        accepted_ids.append(request_id)
        submission_tokens.append(submission_token)
        return request_id

    monkeypatch.setattr(service, "generate", accept_without_worker)
    assert window._speech_pipeline is not None

    try:
        for index in range(65):
            interaction_id = f"interaction-{index}"
            window._speech_pipeline.begin_interaction(
                interaction_id,
                chat_request=window._chat_request_registry.accept(
                    window.chat_activation, request_id=interaction_id
                ),
                reference_audio="voice.wav",
            )
            window._speech_pipeline.feed_delta(interaction_id, "短い返答です。")
            window._speech_pipeline.finish_interaction(
                interaction_id, "短い返答です。"
            )
            request_id = accepted_ids[-1]
            output_path = service.owned_wavs.reserve(request_id)
            service.owned_wavs.mark_writing(request_id)
            output_path.write_bytes(b"wav")
            service.owned_wavs.mark_ready(request_id, output_path)
            reservation_key = service.owned_wavs.get(request_id).reservation_key
            service.generation_succeeded.emit(
                TtsGenerationResult(
                    request_id,
                    output_path,
                    index,
                    0.1,
                    reservation_key,
                    submission_token=submission_tokens[-1],
                )
            )
            qapp.processEvents()
            assert service.owned_wavs.get(request_id).state is OwnedWavState.DELETED
    finally:
        service.owned_wavs.close()

    assert len(audio_player.paths) == 65


def test_sync_play_failure_does_not_cleanup_before_failed_source_release(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = TtsService(output_dir=tmp_path / "outputs")
    backend = SyncFailingMediaPlayer()
    audio_player = AudioPlayer(
        media_player=backend,
        audio_output=QObject(),
        backend_destroyed_connector=(
            lambda owned, callback: owned.releaseCompleted.connect(callback)
        ),
    )
    releases = []
    audio_player.source_released.connect(releases.append)
    window = make_activated_window(
        tts_service=service, audio_player=audio_player, test_voice_authority=True
    )
    accepted_ids: list[str] = []
    submission_tokens: list[TtsSubmissionToken] = []

    def accept_without_worker(
        _text: str,
        reference_audio: Path,
        settings: object,
        *,
        request_id: str,
        submission_token: TtsSubmissionToken,
        **_provenance: object,
    ) -> str:
        accepted_ids.append(request_id)
        submission_tokens.append(submission_token)
        return request_id

    monkeypatch.setattr(service, "generate", accept_without_worker)
    assert window._speech_pipeline is not None
    window._speech_pipeline.begin_interaction(
        "sync-interaction",
        chat_request=window._chat_request_registry.accept(
            window.chat_activation, request_id="sync-interaction"
        ),
        reference_audio="voice.wav",
    )
    window._speech_pipeline.feed_delta("sync-interaction", "同期失敗を確認します。")
    window._speech_pipeline.finish_interaction(
        "sync-interaction", "同期失敗を確認します。"
    )
    request_id = accepted_ids[0]
    output_path = service.owned_wavs.reserve(request_id)
    service.owned_wavs.mark_writing(request_id)
    output_path.write_bytes(b"wav")
    service.owned_wavs.mark_ready(request_id, output_path)
    reservation_key = service.owned_wavs.get(request_id).reservation_key

    try:
        service.generation_succeeded.emit(
            TtsGenerationResult(
                request_id,
                output_path,
                1,
                0.1,
                reservation_key,
                submission_token=submission_tokens[0],
            )
        )
        qapp.processEvents()

        assert releases == []
        assert output_path.exists()
        assert (
            service.owned_wavs.get(request_id).state
            is OwnedWavState.REFERENCED
        )

        backend.fail_source_clear = False
        playback_id = next(iter(audio_player._release_pending))
        assert audio_player.retry_release(playback_id)
        assert service.owned_wavs.get(request_id).state is OwnedWavState.DELETED
    finally:
        service.owned_wavs.close()


def test_tts_timeline_logs_deterministic_correlated_metrics(
    qapp: QApplication,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    thread_pool = HoldingThreadPool()
    tts_service = FakeTtsService()
    audio_player = FakeAudioPlayer(auto_start=False)
    window = make_activated_window(
        character_profile=make_profile(voice=make_voice_config()),
        chat_service=FakeStreamingChatService(),
        tts_service=tts_service,
        audio_player=audio_player,
        thread_pool=thread_pool,
        timer=SequenceTimer([100.0, 104.0, 105.0, 109.0]),
    )
    window.message_input.setText("SECRET_USER_MESSAGE")
    window.send_button.click()
    worker = thread_pool.workers[0]

    worker.signals.raw_delta_ready.emit(worker.interaction_id, "最終assistant text")
    worker.signals.reply_ready.emit(
        worker.interaction_id,
        "最終assistant text",
        ChatTimingMetrics(request_id="chat-1"),
    )
    tts_request_id = str(tts_service.requests[0]["request_id"])
    output_path = tmp_path / "reply.wav"
    tts_service.generation_succeeded.emit(
        TtsGenerationResult(
            tts_request_id,
            output_path,
            1234,
            0.5,
            tts_service.identities[tts_request_id].reservation_key,
            timing=TtsTimingMetrics(
                request_started_at=105.2,
                generation_completed_at=109.5,
                app_tts_elapsed_seconds=4.3,
                request_sequence=1,
                is_first_request=True,
                worker_startup_required=True,
            ),
        )
    )
    qapp.processEvents()
    playback_id = audio_player.playback_ids[0]
    audio_player.playback_attempt_started.emit(
        PlaybackStarted("stale", (tmp_path / "different.wav").resolve())
    )
    audio_player.playback_attempt_started.emit(
        PlaybackStarted(playback_id, output_path.resolve())
    )

    output = capsys.readouterr().out
    lines = output.splitlines()
    user_submit_line = next(line for line in lines if "[ChatTiming] user_submit" in line)
    interaction_field = next(
        field for field in user_submit_line.split() if field.startswith("interaction_id=")
    )
    correlated_events = (
        "assistant_reply_complete",
        "speech_chunk_request",
        "speech_chunk_ready",
        "speech_playback_start",
    )
    for event in correlated_events:
        event_line = next(line for line in lines if f"[ChatTiming] {event}" in line)
        assert interaction_field in event_line
        if event.startswith("speech_chunk") or event == "speech_playback_start":
            assert f"tts_request_id={tts_request_id}" in event_line

    assert "最終assistant text" in window.history_edit.toPlainText()
    assert "[ChatTiming] speech_chunk_request" in output
    assert "[ChatTiming] speech_chunk_ready" in output
    assert "app_tts_elapsed=4.300s" in output
    assert "worker_generation_seconds=0.500s" in output
    assert "[ChatTiming] speech_playback_start" in output
    assert output.count("[ChatTiming] speech_playback_start") == 1
    assert "[ChatTiming] user_submit_to_first_playback" in output
    assert "elapsed_ms=9000.000" in output
    assert "SECRET_USER_MESSAGE" not in output
    assert "最終assistant text" not in output


def test_playback_error_cleans_only_matching_timing_and_next_playback_logs(
    qapp: QApplication,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    thread_pool = HoldingThreadPool()
    tts_service = FakeTtsService()
    audio_player = FakeAudioPlayer(auto_start=False)
    window = make_activated_window(
        character_profile=make_profile(voice=make_voice_config()),
        chat_service=FakeStreamingChatService(),
        tts_service=tts_service,
        audio_player=audio_player,
        thread_pool=thread_pool,
    )

    window.message_input.setText("一件目")
    window.send_button.click()
    first_worker = thread_pool.workers[0]
    first_worker.signals.finished.emit(first_worker.interaction_id)

    window.message_input.setText("二件目")
    window.send_button.click()
    second_worker = thread_pool.workers[1]
    history_before_stale = window.history_edit.toPlainText()

    first_worker.signals.partial_reply_ready.emit(
        first_worker.interaction_id,
        "遅着した一件目のpartial",
    )
    first_worker.signals.reply_ready.emit(
        first_worker.interaction_id,
        "一件目の返答",
        ChatTimingMetrics(request_id="chat-1"),
    )
    first_worker.signals.error_occurred.emit(
        first_worker.interaction_id,
        "遅着した一件目のerror",
        ChatTimingMetrics(),
    )
    assert window.history_edit.toPlainText() == history_before_stale

    second_worker.signals.raw_delta_ready.emit(
        second_worker.interaction_id, "二件目の返答"
    )
    second_worker.signals.reply_ready.emit(
        second_worker.interaction_id,
        "二件目の返答",
        ChatTimingMetrics(request_id="chat-2"),
    )
    second_worker.signals.finished.emit(second_worker.interaction_id)

    second_request_id = str(tts_service.requests[0]["request_id"])
    second_path = (tmp_path / "second.wav").resolve()
    tts_service.generation_succeeded.emit(
        TtsGenerationResult(
            second_request_id,
            second_path,
            2,
            0.1,
            tts_service.identities[second_request_id].reservation_key,
        )
    )
    qapp.processEvents()
    playback_id = audio_player.playback_ids[0]
    audio_player.playback_attempt_started.emit(
        PlaybackStarted(playback_id, second_path)
    )

    output = capsys.readouterr().out
    assert "遅着した一件目" not in window.history_edit.toPlainText()
    assert "二件目の返答" in window.history_edit.toPlainText()
    assert output.count("[ChatTiming] speech_playback_start") == 1
    assert f"tts_request_id={second_request_id}" in output


def test_playback_failure_keeps_completed_assistant_reply(qapp: QApplication) -> None:
    tts_service = FakeTtsService()
    audio_player = FakeAudioPlayer()
    window = make_activated_window(
        character_profile=make_profile(voice=make_voice_config()),
        chat_service=FakeChatService(replies=["再生できなくても残ります"]),
        tts_service=tts_service,
        audio_player=audio_player,
        thread_pool=SyncThreadPool(),
    )
    window.message_input.setText("再生して")
    window.send_button.click()
    history_before = window.history_edit.toPlainText()

    request_id = str(tts_service.requests[0]["request_id"])
    output_path = Path("failed-playback.wav").resolve()
    tts_service.generation_succeeded.emit(
        TtsGenerationResult(
            request_id,
            output_path,
            1,
            0.1,
            tts_service.identities[request_id].reservation_key,
        )
    )
    qapp.processEvents()
    playback_id = audio_player.playback_ids[0]
    audio_player.playback_terminal.emit(
        PlaybackTerminal(
            playback_id,
            output_path,
            "failed",
            "fake playback failure",
        )
    )
    audio_player.source_released.emit(PlaybackReleased(playback_id, output_path))

    assert window.history_edit.toPlainText() == history_before
    assert "fake playback failure" in window.statusBar().currentMessage()


def _e3_plan(name: str, *, voice: bool) -> CharacterActivationPlan:
    resolved = (
        ResolvedVoiceProfile(
            f"voice-{name}",
            1,
            ResolvedNeutralVoiceProfile(Path("assets/private/test/reference.wav"), {}, {"seed": 4321}),
        )
        if voice
        else None
    )
    return CharacterActivationPlan(name, name, name, resolved, None)


def test_e3_ui_text_only_with_static_voice_keeps_chat_and_skips_speech(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    tts = FakeTtsService()
    window = MainWindow(
        character_profile=make_profile(voice=make_voice_config()),
        activation_coordinator=coordinator,
        chat_service=FakeChatService(replies=["text-only reply"]),
        tts_service=tts,
        audio_player=FakeAudioPlayer(),
        thread_pool=SyncThreadPool(),
    )
    assert window.chat_activation is None
    assert not window.accepts_new_interactions
    assert not window.speech_available
    assert not window.send_button.isEnabled()

    attempt = coordinator.accept(_e3_plan("test", voice=False)).attempt
    assert attempt is not None
    assert coordinator.commit(attempt).outcome.value == "committed"
    assert window.bind_chat_activation(attempt)
    assert window.accepts_new_interactions and window.send_button.isEnabled()
    assert not window.speech_available

    window.message_input.setText("text only")
    window.send_current_message()
    assert "text-only reply" in window.history_edit.toPlainText()
    assert tts.requests == []
    assert window.speech_pipeline is not None
    assert window.speech_pipeline.interaction_metrics(
        window._chat_interaction_id
    ).status is SpeechInteractionStatus.TEXT_ONLY
    assert not window.speech_pipeline.begin_interaction(
        "wrong-chat",
        chat_request=ActivationOwnedChatRequest("wrong-chat", attempt),
        reference_audio=Path("voice.wav"),
    )
    assert tts.requests == []


def test_e3_ui_voice_readiness_uses_exact_registered_chat_request(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = CharacterActivationCoordinator()
    tts = FakeTtsService()
    window = MainWindow(
        character_profile=make_profile(voice=make_voice_config()),
        activation_coordinator=coordinator,
        chat_service=FakeChatService(replies=["pending reply", "ready reply"]),
        tts_service=tts,
        audio_player=FakeAudioPlayer(),
        thread_pool=SyncThreadPool(),
    )
    attempt = coordinator.accept(_e3_plan("test", voice=True)).attempt
    assert attempt is not None
    ready = [False]
    attempt.voice_authority.bind_readiness(lambda: ready[0])
    assert coordinator.commit(attempt).outcome.value == "committed"
    assert window.bind_chat_activation(attempt)
    assert window.accepts_new_interactions and not window.speech_available

    window.message_input.setText("pending")
    window.send_current_message()
    assert "pending reply" in window.history_edit.toPlainText()
    assert tts.requests == []

    ready[0] = True
    publish_test_readiness(attempt)
    assert window.speech_available
    pipeline = window.speech_pipeline
    assert pipeline is not None
    passed: list[ActivationOwnedChatRequest] = []
    product_begin = pipeline.begin_interaction

    def record_product_begin(*args: object, **kwargs: object) -> bool:
        passed.append(kwargs["chat_request"])
        return product_begin(*args, **kwargs)

    monkeypatch.setattr(pipeline, "begin_interaction", record_product_begin)
    monkeypatch.setattr(
        pipeline,
        "_begin_legacy_interaction",
        lambda *args, **kwargs: pytest.fail("product UI called legacy Speech"),
    )
    window.message_input.setText("ready")
    window.send_current_message()
    assert "ready reply" in window.history_edit.toPlainText()
    assert len(tts.requests) == 1
    assert passed == [window._chat_interaction_ownership]
    assert passed[0].activation is attempt
    assert passed[0].activation_id == attempt.activation_id


def test_e3_ui_same_character_transitions_failure_and_shutdown(
    qapp: QApplication,
) -> None:
    coordinator = CharacterActivationCoordinator()
    tts = FakeTtsService()
    window = MainWindow(
        character_profile=make_profile(voice=make_voice_config()),
        activation_coordinator=coordinator,
        tts_service=tts,
        audio_player=FakeAudioPlayer(),
    )

    text = coordinator.accept(_e3_plan("test", voice=False)).attempt
    assert text is not None
    assert coordinator.commit(text).outcome.value == "committed"
    assert window.bind_chat_activation(text)
    assert not window.speech_available

    voice = coordinator.reactivate(_e3_plan("test", voice=True)).attempt
    assert voice is not None and voice.activation_id != text.activation_id
    voice.voice_authority.bind_readiness(lambda: True)
    publish_test_readiness(voice)
    assert coordinator.commit(voice).outcome.value == "committed"
    assert window.bind_chat_activation(voice)
    assert window.speech_available
    window._on_activation_state_changed(None)  # stale notification re-queries current
    assert window.chat_activation is voice and window.speech_available

    text_again = coordinator.reactivate(_e3_plan("test", voice=False)).attempt
    assert text_again is not None and text_again.activation_id != voice.activation_id
    assert not window.speech_available
    assert coordinator.commit(text_again).outcome.value == "committed"
    assert window.bind_chat_activation(text_again)
    assert window.accepts_new_interactions and not window.speech_available
    window._on_activation_state_changed(None)
    assert window.chat_activation is text_again and not window.speech_available
    assert not window.speech_pipeline.begin_interaction(
        "stale-voice",
        chat_request=ActivationOwnedChatRequest("stale-voice", voice),
        reference_audio=Path("voice.wav"),
    )

    failing = coordinator.reactivate(_e3_plan("other", voice=True)).attempt
    assert failing is not None
    assert coordinator.report_failure(
        failing,
        ActivationError("test_failure", "test"),
        cleanup_status=ActivationCleanupStatus.COMPLETE,
    )
    assert window.chat_activation is None
    assert not window.accepts_new_interactions and not window.speech_available
    retry = coordinator.retry(failing).attempt
    assert retry is not None and retry.activation_id != failing.activation_id
    assert coordinator.commit(retry).outcome.value == "committed"
    assert window.bind_chat_activation(retry)
    assert not window.speech_available

    window.begin_shutdown()
    window._on_activation_state_changed(None)
    window._on_reply_ready("stale-voice", "late")
    assert not window.accepts_new_interactions
    assert not window.speech_available
    assert not window.send_button.isEnabled()
    assert tts.requests == []


def test_e3_1000_ui_authority_lifecycles(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = CharacterActivationCoordinator()
    tts = FakeTtsService()
    window = MainWindow(
        character_profile=make_profile(voice=make_voice_config()),
        activation_coordinator=coordinator,
        chat_service=FakeChatService(replies=["stress reply"] * 100),
        tts_service=tts,
        audio_player=FakeAudioPlayer(),
        thread_pool=SyncThreadPool(),
    )
    assert not window.speech_available
    observed = {"text": 0, "pending": 0, "ready": 0, "failed": 0}
    stale_enables = 0
    product_speech_attempts = 0
    text_chats = 0
    voice_chats = 0
    legacy_calls = 0
    pipeline = window.speech_pipeline
    assert pipeline is not None
    product_begin = pipeline.begin_interaction

    def count_product_begin(*args: object, **kwargs: object) -> bool:
        nonlocal product_speech_attempts
        product_speech_attempts += 1
        return product_begin(*args, **kwargs)

    def count_legacy_begin(*args: object, **kwargs: object) -> bool:
        nonlocal legacy_calls
        legacy_calls += 1
        return False

    monkeypatch.setattr(pipeline, "begin_interaction", count_product_begin)
    monkeypatch.setattr(pipeline, "_begin_legacy_interaction", count_legacy_begin)
    prior_attempt = None
    prior_chat_id = None
    for index in range(1000):
        mode = index % 4
        voice = mode in (1, 2, 3)
        if index % 20 == 2:
            a = coordinator.reactivate(_e3_plan("rapid-a", voice=False)).attempt
            b = coordinator.reactivate(_e3_plan("rapid-b", voice=True)).attempt
            assert a is not None and b is not None
            assert not coordinator.can_start_speech(b)
        attempt = coordinator.reactivate(_e3_plan(f"test-{index % 3}", voice=voice)).attempt
        assert attempt is not None
        if voice:
            attempt.voice_authority.bind_readiness(lambda mode=mode: mode == 2)
            if mode == 2:
                publish_test_readiness(attempt)
        if mode == 3:
            assert coordinator.report_failure(
                attempt,
                ActivationError("stress_failure", "stress"),
                cleanup_status=ActivationCleanupStatus.COMPLETE,
            )
            observed["failed"] += 1
            assert window.chat_activation is None
            assert not window.accepts_new_interactions
        else:
            assert coordinator.commit(attempt).outcome.value == "committed"
            assert window.bind_chat_activation(attempt)
            observed[("text", "pending", "ready")[mode]] += 1
            assert window.accepts_new_interactions
        expected_speech = mode == 2
        assert window.speech_available == expected_speech
        if prior_chat_id is not None:
            history = window.history_edit.toPlainText()
            window._on_reply_ready(prior_chat_id, "stale reply")
            assert window.history_edit.toPlainText() == history
        if prior_attempt is not None and mode == 2:
            wrong_id = f"wrong-{index}"
            assert not pipeline.begin_interaction(
                wrong_id,
                chat_request=ActivationOwnedChatRequest(wrong_id, prior_attempt),
                reference_audio=Path("voice.wav"),
            )
        stale_snapshot = coordinator.snapshot
        window._on_activation_state_changed(stale_snapshot)
        if window.speech_available != expected_speech:
            stale_enables += 1
        assert window.speech_available == expected_speech
        if mode != 3:
            same = coordinator.accept(attempt.plan)
            assert same.outcome.value == "no_op"
            assert same.attempt is attempt
            assert window.chat_activation is attempt
        if mode in (0, 2) and index % 40 in (0, 2):
            before_tts = len(tts.requests)
            window.message_input.setText(f"stress {index}")
            window.send_current_message()
            assert "stress reply" in window.history_edit.toPlainText()
            prior_chat_id = window._chat_interaction_id
            if mode == 0:
                text_chats += 1
                assert len(tts.requests) == before_tts
            else:
                voice_chats += 1
                assert len(tts.requests) == before_tts + 1
        prior_attempt = attempt
    assert observed == {"text": 250, "pending": 250, "ready": 250, "failed": 250}
    assert stale_enables == 0
    assert text_chats == voice_chats == 25
    assert product_speech_attempts == voice_chats + 250
    assert len(tts.requests) == voice_chats
    assert legacy_calls == 0
    window.begin_shutdown()
    window._on_activation_state_changed(None)
    if prior_chat_id is not None:
        window._on_reply_ready(prior_chat_id, "post-shutdown")
    pipeline.interaction_completed.emit(prior_chat_id or "stale")
    assert not window.speech_available and not window.accepts_new_interactions
    assert len(tts.requests) == voice_chats
