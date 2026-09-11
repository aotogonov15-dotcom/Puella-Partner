"""Main desktop chat window for Irodori Partner."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from time import perf_counter
from typing import Callable
from typing import Protocol
from uuid import uuid4

from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QHBoxLayout, QMainWindow, QWidget

from app.models.character_profile import CharacterProfile
from app.models.chat_timing import ChatTimingMetrics, log_chat_timing
from app.services.audio_player import AudioPlayer, PlaybackReleased
from app.services.openai_chat_service import OpenAIChatService
from app.services.tts_service import (
    TtsFailure,
    TtsGenerationResult,
    TtsService,
    TtsTimingMetrics,
)
from app.widgets.character_panel import CharacterPanel, DEFAULT_PORTRAIT_PATH
from app.widgets.chat_panel import ChatPanel
from app.workers.chat_worker import ChatWorker


class ChatWorkerRunner(Protocol):
    def start(self, worker: ChatWorker) -> None: ...


@dataclass(frozen=True)
class _TtsPlaybackTimingContext:
    interaction_id: str
    chat_request_id: str | None
    tts_request_id: str
    user_submitted_at: float | None
    assistant_reply_completed_at: float
    tts_request_started_at: float
    request_sequence: int
    is_first_request: bool
    worker_startup_required: bool
    generation_result: TtsGenerationResult | None = None


class MainWindow(QMainWindow):
    def __init__(
        self,
        portrait_path: Path = DEFAULT_PORTRAIT_PATH,
        character_profile: CharacterProfile | None = None,
        chat_service: OpenAIChatService | None = None,
        tts_service: TtsService | None = None,
        audio_player: AudioPlayer | None = None,
        thread_pool: ChatWorkerRunner | None = None,
        timer: Callable[[], float] = perf_counter,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        self.setWindowTitle("Irodori Partner")
        self.resize(1100, 720)

        self.character_panel = CharacterPanel(portrait_path)
        self.chat_panel = ChatPanel()
        self._character_profile = character_profile
        self._character_display_name = (
            character_profile.display_name if character_profile is not None else "まどか"
        )
        self._character_instructions = (
            character_profile.build_instructions()
            if character_profile is not None
            else None
        )
        self._chat_service = chat_service or OpenAIChatService()
        self._tts_service = tts_service
        self._audio_player = audio_player
        self._thread_pool = thread_pool or QThreadPool.globalInstance()
        self._chat_worker: ChatWorker | None = None
        self._timer = timer
        self._chat_request_started_at: float | None = None
        self._chat_interaction_id: str | None = None
        self._assistant_message_id: int | None = None
        self._first_ui_display_recorded = False
        self._last_chat_timing: ChatTimingMetrics | None = None
        self._tts_request_sequence = 0
        self._tts_timing_by_request_id: dict[str, _TtsPlaybackTimingContext] = {}
        self._playback_timing_by_path: dict[Path, _TtsPlaybackTimingContext] = {}
        self._owned_playback_paths: dict[str, Path] = {}

        self.portrait_label = self.character_panel
        self.history_edit = self.chat_panel.history_edit
        self.message_input = self.chat_panel.message_input
        self.send_button = self.chat_panel.send_button

        self._build_ui()
        self._connect_signals()

    def send_current_message(self) -> None:
        self.chat_panel.submit_current_message()

    def _build_ui(self) -> None:
        central_widget = QWidget()
        root_layout = QHBoxLayout(central_widget)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        root_layout.addWidget(self.character_panel, 4)
        root_layout.addWidget(self.chat_panel, 6)

        self.setCentralWidget(central_widget)

    def _connect_signals(self) -> None:
        self.chat_panel.message_submitted.connect(self._on_message_submitted)
        if self._tts_service is not None:
            self._tts_service.generation_succeeded.connect(self._on_tts_succeeded)
            self._tts_service.generation_failed.connect(self._on_tts_failed)
        if self._audio_player is not None:
            self._audio_player.playback_failed.connect(self._on_audio_playback_failed)
            self._audio_player.playback_started.connect(self._on_audio_playback_started)
            self._audio_player.source_released.connect(self._on_audio_source_released)

    def _on_message_submitted(self, message: str) -> None:
        if self._chat_worker is not None:
            return

        self._chat_request_started_at = self._timer()
        self._chat_interaction_id = uuid4().hex
        log_chat_timing(
            "user_submit",
            interaction_id=self._chat_interaction_id,
            monotonic_at=self._chat_request_started_at,
        )
        self._first_ui_display_recorded = False
        self._last_chat_timing = None
        self.chat_panel.set_submitting(True)
        self._assistant_message_id = self.chat_panel.begin_assistant_message(
            self._character_display_name
        )
        worker = ChatWorker(
            self._chat_service,
            message,
            instructions=self._character_instructions,
        )
        self._chat_worker = worker
        worker.signals.partial_reply_ready.connect(self._on_partial_reply_ready)
        worker.signals.reply_ready.connect(self._on_reply_ready)
        worker.signals.error_occurred.connect(self._on_reply_error)
        worker.signals.finished.connect(self._on_worker_finished)
        self._thread_pool.start(worker)

    def _on_partial_reply_ready(self, partial_reply: str) -> None:
        if self._assistant_message_id is None:
            return

        self.chat_panel.update_assistant_message(
            self._assistant_message_id,
            partial_reply,
        )
        self._record_first_ui_display_timing(partial_reply)

    def _on_reply_ready(
        self,
        reply: str,
        timing: ChatTimingMetrics | None = None,
    ) -> None:
        if self._assistant_message_id is None:
            self.chat_panel.add_message(self._character_display_name, reply)
        else:
            self.chat_panel.finish_assistant_message(self._assistant_message_id, reply)
            self._record_first_ui_display_timing(reply)
        assistant_reply_completed_at = self._record_ui_complete_timing(timing)
        self._record_assistant_reply_complete_timing(assistant_reply_completed_at)
        self._start_tts(reply, assistant_reply_completed_at)

    def _on_reply_error(
        self,
        message: str,
        timing: ChatTimingMetrics | None = None,
    ) -> None:
        if self._assistant_message_id is None:
            self.chat_panel.add_message(self._character_display_name, message)
        else:
            self.chat_panel.fail_assistant_message(self._assistant_message_id, message)
            self._record_first_ui_display_timing(message)
        self._record_ui_complete_timing(timing)

    def _on_worker_finished(self) -> None:
        self._chat_worker = None
        self._assistant_message_id = None
        self.chat_panel.set_submitting(False)

    def _start_tts(self, reply: str, assistant_reply_completed_at: float) -> None:
        voice = self._character_profile.voice if self._character_profile is not None else None
        if self._tts_service is None or voice is None or not voice.enabled:
            return

        try:
            reference_audio = voice.resolve_reference_audio(
                Path(__file__).resolve().parents[1]
            )
        except ValueError as exc:
            self.statusBar().showMessage(f"音声生成に失敗しました: {exc}", 5_000)
            return

        tts_request_id = uuid4().hex
        tts_request_started_at = self._timer()
        self._tts_request_sequence += 1
        request_sequence = self._tts_request_sequence
        is_first_request = request_sequence == 1
        worker_startup_required = self._tts_service.worker_startup_required
        context = _TtsPlaybackTimingContext(
            interaction_id=self._chat_interaction_id or uuid4().hex,
            chat_request_id=(
                self._last_chat_timing.request_id
                if self._last_chat_timing is not None
                else None
            ),
            tts_request_id=tts_request_id,
            user_submitted_at=self._chat_request_started_at,
            assistant_reply_completed_at=assistant_reply_completed_at,
            tts_request_started_at=tts_request_started_at,
            request_sequence=request_sequence,
            is_first_request=is_first_request,
            worker_startup_required=worker_startup_required,
        )
        self._tts_timing_by_request_id[tts_request_id] = context
        log_chat_timing(
            "tts_request_start",
            interaction_id=context.interaction_id,
            chat_request_id=context.chat_request_id,
            tts_request_id=tts_request_id,
            monotonic_at=tts_request_started_at,
            user_submit_elapsed=self._elapsed_since(
                context.user_submitted_at,
                tts_request_started_at,
            ),
            assistant_reply_complete_elapsed=(
                tts_request_started_at - assistant_reply_completed_at
            ),
            **self._tts_request_classification_fields(context),
        )
        self._tts_service.generate(
            reply,
            reference_audio=reference_audio,
            settings=voice.settings,
            request_id=tts_request_id,
        )

    def _on_tts_succeeded(self, result: TtsGenerationResult) -> None:
        context = self._tts_timing_by_request_id.pop(result.request_id, None)
        if context is not None:
            context = replace(context, generation_result=result)
            timing = result.timing
            log_chat_timing(
                "tts_generation_complete",
                interaction_id=context.interaction_id,
                chat_request_id=context.chat_request_id,
                tts_request_id=result.request_id,
                monotonic_at=(
                    timing.generation_completed_at if timing is not None else None
                ),
                app_tts_elapsed=(
                    timing.app_tts_elapsed_seconds if timing is not None else None
                ),
                worker_generation_seconds=result.generation_seconds,
                **self._tts_request_classification_fields(context, timing),
            )

        output_path = result.output_path.expanduser().resolve(strict=False)
        if self._tts_service is None:
            return
        if self._tts_service.is_closing or self._audio_player is None:
            self._tts_service.discard_generated_output(
                result.request_id,
                reservation_key=result.reservation_key,
            )
            return
        if not self._tts_service.reference_generated_output(
            result.request_id,
            output_path,
        ):
            self.statusBar().showMessage(
                "音声再生に失敗しました: 音声出力の所有権を確認できませんでした。",
                5_000,
            )
            self._tts_service.discard_generated_output(
                result.request_id,
                reservation_key=result.reservation_key,
            )
            return
        if context is not None:
            self._playback_timing_by_path[output_path] = context
        playback_id = uuid4().hex
        self._owned_playback_paths[playback_id] = output_path
        if not self._audio_player.play(output_path, playback_id=playback_id):
            self._playback_timing_by_path.pop(output_path, None)

    def _on_tts_failed(self, failure: TtsFailure) -> None:
        context = self._tts_timing_by_request_id.pop(failure.request_id, None)
        if context is not None:
            timing = failure.timing
            log_chat_timing(
                "tts_generation_failed",
                interaction_id=context.interaction_id,
                chat_request_id=context.chat_request_id,
                tts_request_id=failure.request_id,
                code=failure.code,
                monotonic_at=(
                    timing.generation_completed_at if timing is not None else None
                ),
                app_tts_elapsed=(
                    timing.app_tts_elapsed_seconds if timing is not None else None
                ),
                **self._tts_request_classification_fields(context, timing),
            )
        self.statusBar().showMessage(f"音声生成に失敗しました: {failure.message}", 5_000)

    def _on_audio_playback_failed(
        self,
        output_path: Path | str | None,
        message: str,
    ) -> None:
        if output_path is not None:
            resolved_path = Path(output_path).expanduser().resolve(strict=False)
            self._playback_timing_by_path.pop(resolved_path, None)
        self.statusBar().showMessage(f"音声再生に失敗しました: {message}", 5_000)

    def _on_audio_playback_started(self, output_path: Path | str) -> None:
        resolved_path = Path(output_path).expanduser().resolve(strict=False)
        context = self._playback_timing_by_path.pop(resolved_path, None)
        if context is None:
            return

        playback_started_at = self._timer()
        result = context.generation_result
        timing = result.timing if result is not None else None
        log_chat_timing(
            "playback_start",
            interaction_id=context.interaction_id,
            chat_request_id=context.chat_request_id,
            tts_request_id=context.tts_request_id,
            monotonic_at=playback_started_at,
            user_submit_elapsed=self._elapsed_since(
                context.user_submitted_at,
                playback_started_at,
            ),
            assistant_reply_complete_elapsed=(
                playback_started_at - context.assistant_reply_completed_at
            ),
            app_tts_elapsed=(
                timing.app_tts_elapsed_seconds if timing is not None else None
            ),
            worker_generation_seconds=(
                result.generation_seconds if result is not None else None
            ),
            **self._tts_request_classification_fields(context, timing),
        )

    def _on_audio_source_released(self, event: PlaybackReleased) -> None:
        expected_path = self._owned_playback_paths.get(event.playback_id)
        released_path = event.path.expanduser().resolve(strict=False)
        if expected_path != released_path:
            return
        self._owned_playback_paths.pop(event.playback_id, None)
        if self._tts_service is not None:
            self._tts_service.release_generated_output(released_path)

    @staticmethod
    def _tts_request_classification_fields(
        context: _TtsPlaybackTimingContext,
        timing: TtsTimingMetrics | None = None,
    ) -> dict[str, object]:
        request_sequence = (
            timing.request_sequence if timing is not None else context.request_sequence
        )
        is_first_request = (
            timing.is_first_request if timing is not None else context.is_first_request
        )
        worker_startup_required = (
            timing.worker_startup_required
            if timing is not None
            else context.worker_startup_required
        )
        return {
            "request_sequence": request_sequence,
            "request_kind": "first" if is_first_request else "subsequent",
            "worker_startup_required": worker_startup_required,
        }

    def _record_first_ui_display_timing(self, text: str) -> None:
        if self._first_ui_display_recorded or not text.strip():
            return

        if self._chat_request_started_at is None:
            self._first_ui_display_recorded = True
            log_chat_timing("first_ui_display", elapsed=None)
            return

        elapsed = self._timer() - self._chat_request_started_at
        timing = self._last_chat_timing or ChatTimingMetrics()
        self._last_chat_timing = timing.with_first_ui_display_elapsed_seconds(elapsed)
        self._first_ui_display_recorded = True
        log_chat_timing("first_ui_display", elapsed=elapsed)

    def _record_ui_complete_timing(
        self,
        timing: ChatTimingMetrics | None,
    ) -> float:
        completed_at = self._timer()
        if self._chat_request_started_at is None:
            self._last_chat_timing = timing
            log_chat_timing("ui_complete", total_elapsed=None)
            return completed_at

        total_elapsed = completed_at - self._chat_request_started_at
        timing = timing or ChatTimingMetrics()
        if self._last_chat_timing is not None:
            timing = timing.with_first_ui_display_elapsed_seconds(
                self._last_chat_timing.ui_first_display_elapsed_seconds
                or total_elapsed
            )
        self._last_chat_timing = timing.with_ui_total_elapsed_seconds(total_elapsed)
        log_chat_timing("ui_complete", total_elapsed=total_elapsed)
        return completed_at

    def _record_assistant_reply_complete_timing(self, completed_at: float) -> None:
        log_chat_timing(
            "assistant_reply_complete",
            interaction_id=self._chat_interaction_id,
            chat_request_id=(
                self._last_chat_timing.request_id
                if self._last_chat_timing is not None
                else None
            ),
            monotonic_at=completed_at,
            user_submit_elapsed=self._elapsed_since(
                self._chat_request_started_at,
                completed_at,
            ),
        )

    @staticmethod
    def _elapsed_since(started_at: float | None, completed_at: float) -> float | None:
        if started_at is None:
            return None
        return completed_at - started_at
