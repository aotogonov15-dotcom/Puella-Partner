"""Main desktop chat window for Irodori Partner."""

from __future__ import annotations

from pathlib import Path
from time import perf_counter
from typing import Callable
from typing import Protocol

from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QHBoxLayout, QMainWindow, QWidget

from app.models.character_profile import CharacterProfile
from app.models.chat_timing import ChatTimingMetrics, log_chat_timing
from app.services.audio_player import AudioPlayer
from app.services.openai_chat_service import OpenAIChatService
from app.services.tts_service import TtsFailure, TtsGenerationResult, TtsService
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
        self._assistant_message_id: int | None = None
        self._first_ui_display_recorded = False
        self._last_chat_timing: ChatTimingMetrics | None = None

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

    def _on_message_submitted(self, message: str) -> None:
        if self._chat_worker is not None:
            return

        self._chat_request_started_at = self._timer()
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
        self._record_ui_complete_timing(timing)
        self._start_tts(reply)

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

    def _start_tts(self, reply: str) -> None:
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
        self._tts_service.generate(
            reply,
            reference_audio=reference_audio,
            settings=voice.settings,
        )

    def _on_tts_succeeded(self, result: TtsGenerationResult) -> None:
        if self._audio_player is None:
            return
        self._audio_player.play(result.output_path)

    def _on_tts_failed(self, failure: TtsFailure) -> None:
        self.statusBar().showMessage(f"音声生成に失敗しました: {failure.message}", 5_000)

    def _on_audio_playback_failed(self, message: str) -> None:
        self.statusBar().showMessage(f"音声再生に失敗しました: {message}", 5_000)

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
    ) -> None:
        if self._chat_request_started_at is None:
            self._last_chat_timing = timing
            log_chat_timing("ui_complete", total_elapsed=None)
            return

        total_elapsed = self._timer() - self._chat_request_started_at
        timing = timing or ChatTimingMetrics()
        if self._last_chat_timing is not None:
            timing = timing.with_first_ui_display_elapsed_seconds(
                self._last_chat_timing.ui_first_display_elapsed_seconds
                or total_elapsed
            )
        self._last_chat_timing = timing.with_ui_total_elapsed_seconds(total_elapsed)
        log_chat_timing("ui_complete", total_elapsed=total_elapsed)
