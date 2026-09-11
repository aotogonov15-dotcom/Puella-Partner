"""Main desktop chat window for Irodori Partner."""

from __future__ import annotations

from pathlib import Path
from time import perf_counter
from typing import Callable
from typing import Protocol
from uuid import uuid4

from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QHBoxLayout, QMainWindow, QWidget

from app.models.character_profile import CharacterProfile
from app.models.chat_timing import ChatTimingMetrics, log_chat_timing
from app.services.assistant_speech_pipeline import (
    AssistantSpeechPipeline,
    SpeechFailure,
)
from app.services.audio_playback_queue import AudioPlaybackQueue
from app.services.audio_player import AudioPlayer
from app.services.openai_chat_service import OpenAIChatService
from app.services.tts_service import TtsService
from app.widgets.character_panel import CharacterPanel, DEFAULT_PORTRAIT_PATH
from app.widgets.chat_panel import ChatPanel
from app.workers.chat_worker import ChatWorker


class ChatWorkerRunner(Protocol):
    def start(self, worker: ChatWorker) -> None: ...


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
        self._audio_playback_queue: AudioPlaybackQueue | None = None
        self._speech_pipeline: AssistantSpeechPipeline | None = None
        if tts_service is not None and audio_player is not None:
            self._audio_playback_queue = AudioPlaybackQueue(audio_player, parent=self)
            self._speech_pipeline = AssistantSpeechPipeline(
                tts_service,
                self._audio_playback_queue,
                parent=self,
            )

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
        if self._speech_pipeline is not None:
            self._speech_pipeline.speech_failed.connect(self._on_speech_failed)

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
        self._begin_speech_interaction(self._chat_interaction_id)
        self.chat_panel.set_submitting(True)
        self._assistant_message_id = self.chat_panel.begin_assistant_message(
            self._character_display_name
        )
        worker = ChatWorker(
            self._chat_service,
            message,
            instructions=self._character_instructions,
            interaction_id=self._chat_interaction_id,
        )
        self._chat_worker = worker
        worker.signals.raw_delta_ready.connect(self._on_raw_delta_ready)
        worker.signals.partial_reply_ready.connect(self._on_partial_reply_ready)
        worker.signals.reply_ready.connect(self._on_reply_ready)
        worker.signals.error_occurred.connect(self._on_reply_error)
        worker.signals.finished.connect(self._on_worker_finished)
        self._thread_pool.start(worker)

    def _on_raw_delta_ready(self, interaction_id: str, raw_delta: str) -> None:
        if self._speech_pipeline is not None:
            self._speech_pipeline.feed_delta(interaction_id, raw_delta)

    def _on_partial_reply_ready(
        self, interaction_id: str, partial_reply: str
    ) -> None:
        if (
            interaction_id != self._chat_interaction_id
            or self._assistant_message_id is None
        ):
            return

        self.chat_panel.update_assistant_message(
            self._assistant_message_id,
            partial_reply,
        )
        self._record_first_ui_display_timing(partial_reply)

    def _on_reply_ready(
        self,
        interaction_id: str,
        reply: str,
        timing: ChatTimingMetrics | None = None,
    ) -> None:
        if interaction_id != self._chat_interaction_id:
            return
        if self._assistant_message_id is None:
            self.chat_panel.add_message(self._character_display_name, reply)
        else:
            self.chat_panel.finish_assistant_message(self._assistant_message_id, reply)
            self._record_first_ui_display_timing(reply)
        assistant_reply_completed_at = self._record_ui_complete_timing(timing)
        self._record_assistant_reply_complete_timing(assistant_reply_completed_at)
        if self._speech_pipeline is not None:
            self._speech_pipeline.finish_interaction(interaction_id, reply)

    def _on_reply_error(
        self,
        interaction_id: str,
        message: str,
        timing: ChatTimingMetrics | None = None,
    ) -> None:
        if interaction_id != self._chat_interaction_id:
            return
        if self._assistant_message_id is None:
            self.chat_panel.add_message(self._character_display_name, message)
        else:
            self.chat_panel.fail_assistant_message(self._assistant_message_id, message)
            self._record_first_ui_display_timing(message)
        self._record_ui_complete_timing(timing)
        if self._speech_pipeline is not None:
            self._speech_pipeline.abort_interaction(interaction_id)

    def _on_worker_finished(self, interaction_id: str) -> None:
        if interaction_id != self._chat_interaction_id:
            return
        self._chat_worker = None
        self._assistant_message_id = None
        self.chat_panel.set_submitting(False)

    def _begin_speech_interaction(self, interaction_id: str) -> None:
        voice = self._character_profile.voice if self._character_profile is not None else None
        if self._speech_pipeline is None:
            return
        if voice is None or not voice.enabled:
            previous_id = self._speech_pipeline.current_interaction_id
            if previous_id is not None:
                self._speech_pipeline.cancel_interaction(previous_id)
            return

        try:
            reference_audio = voice.resolve_reference_audio(
                Path(__file__).resolve().parents[1]
            )
        except ValueError as exc:
            previous_id = self._speech_pipeline.current_interaction_id
            if previous_id is not None:
                self._speech_pipeline.cancel_interaction(previous_id)
            self.statusBar().showMessage(f"音声生成に失敗しました: {exc}", 5_000)
            return
        self._speech_pipeline.begin_interaction(
            interaction_id,
            reference_audio=reference_audio,
            settings=voice.settings,
        )

    def _on_speech_failed(self, failure: SpeechFailure) -> None:
        self.statusBar().showMessage(
            f"音声生成・再生に失敗しました: {failure.message}",
            5_000,
        )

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
