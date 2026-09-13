"""Main desktop chat window for Irodori Partner."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from time import perf_counter
from typing import Callable, Protocol
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent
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
from app.services.quiescence import QuiescenceTracker, tracks_quiescence
from app.services.tts_service import TtsService
from app.widgets.character_panel import CharacterPanel, DEFAULT_PORTRAIT_PATH
from app.widgets.chat_panel import ChatPanel
from app.workers.chat_worker import ChatWorker, ChatWorkerTerminalKind
from app.workers.chat_worker_runner import ChatWorkerRunner


class ChatWorkerExecutor(Protocol):
    def start(self, worker: ChatWorker) -> object | None: ...


MAX_RUNNING_CHAT_WORKERS = 2
MAX_WAITING_CHAT_STARTS = 1


class _ChatStartState(Enum):
    WAITING = "waiting"
    RUNNING = "running"
    COMPLETE = "complete"


@dataclass
class _ChatInteractionRecord:
    interaction_id: str
    generation: int
    request_started_at: float
    assistant_message_id: int | None = None
    worker: ChatWorker | None = None
    signal_binding: _ChatWorkerSignalBinding | None = None
    execution_handle: object | None = None
    start_state: _ChatStartState = _ChatStartState.WAITING
    logical_terminal: ChatWorkerTerminalKind | None = None
    cancel_reason: str | None = None
    result_collected: bool = False
    finished_signal_received: bool = False
    runner_completed: bool = False
    first_ui_display_recorded: bool = False
    last_timing: ChatTimingMetrics | None = None
    speech_failure: SpeechFailure | None = None
    speech_completed: bool = False


class MainWindow(QMainWindow):
    chat_quiescence_changed = Signal()
    close_requested = Signal()

    def __init__(
        self,
        portrait_path: Path = DEFAULT_PORTRAIT_PATH,
        character_profile: CharacterProfile | None = None,
        chat_service: OpenAIChatService | None = None,
        tts_service: TtsService | None = None,
        audio_player: AudioPlayer | None = None,
        thread_pool: ChatWorkerExecutor | None = None,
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
        self._thread_pool = (
            thread_pool if thread_pool is not None else ChatWorkerRunner(parent=self)
        )
        execution_completed = getattr(self._thread_pool, "execution_completed", None)
        self._tracks_runner_completion = bool(
            execution_completed is not None
            or callable(getattr(self._thread_pool, "all_executions_completed", None))
        )
        if execution_completed is not None and hasattr(execution_completed, "connect"):
            execution_completed.connect(self._on_chat_execution_completed)
        self._chat_records: dict[str, _ChatInteractionRecord] = {}
        self._chat_worker: ChatWorker | None = None
        self._chat_starts_in_progress = 0
        self._waiting_start_scheduled = False
        self._quiescence = QuiescenceTracker(
            lambda: self.chat_quiescent,
            self.chat_quiescence_changed,
        )
        self._timer = timer
        self._chat_request_started_at: float | None = None
        self._chat_interaction_id: str | None = None
        self._chat_begin_generation = 0
        self._is_closing = False
        self._accepts_new_interactions = True
        self._shutdown_started = False
        self._final_close_authorized = False
        self._current_chat_was_cancelled = False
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
                timer=self._timer,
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

    @property
    def speech_pipeline(self) -> AssistantSpeechPipeline | None:
        """Return the window-owned speech owner for app composition."""

        return self._speech_pipeline

    @property
    def audio_playback_queue(self) -> AudioPlaybackQueue | None:
        """Return the window-owned playback queue for app composition."""

        return self._audio_playback_queue

    def close_admission(self) -> None:
        """Synchronously close chat/OpenAI admission without publishing callbacks."""

        self._is_closing = True
        self._accepts_new_interactions = False
        close_chat_admission = getattr(
            self._chat_service,
            "close_admission",
            None,
        )
        if callable(close_chat_admission):
            close_chat_admission()
        # A waiting/racing runner observes cooperative stop before the global
        # DRAINING state becomes externally visible.
        for record in tuple(self._chat_records.values()):
            if record.worker is not None:
                record.worker.request_stop()

    @tracks_quiescence
    def begin_shutdown(self) -> None:
        """Close chat admission before any shutdown callback can re-enter."""

        if self._shutdown_started:
            return
        self._shutdown_started = True
        self.close_admission()
        self._refresh_chat_panel_state()
        self.show_shutdown_status("draining", ())

    @tracks_quiescence
    def stop_all_chat_workers(self) -> None:
        """Cooperatively stop every live or waiting chat execution."""

        self.begin_shutdown()
        records = tuple(self._chat_records.values())
        for record in records:
            self._cancel_chat_record(record, reason="app_shutting_down")
        self._refresh_chat_panel_state()

    def authorize_final_close(self) -> None:
        """Allow the coordinator's final close without restarting shutdown."""

        self._final_close_authorized = True

    def show_shutdown_status(
        self,
        state: str,
        blocking_owners: tuple[str, ...],
    ) -> None:
        """Expose minimal, non-interactive shutdown progress in the status bar."""

        if state == "blocked" and blocking_owners:
            owners = ", ".join(blocking_owners)
            self.statusBar().showMessage(
                f"終了処理がまだ完了していません: {owners}"
            )
            return
        if state == "quiescent":
            self.statusBar().showMessage("終了準備が完了しました。")
            return
        self.statusBar().showMessage("終了処理中です…")

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        """Convert the first window close into asynchronous app shutdown."""

        if self._final_close_authorized:
            event.accept()
            return
        event.ignore()
        self.close_requested.emit()

    @tracks_quiescence
    def request_chat_stop(self) -> bool:
        """Request cooperative stop for the current logical chat, if any."""
        record = self._current_chat_record()
        if record is None or record.result_collected:
            return False
        accepted = self._cancel_chat_record(record, reason="user_cancelled")
        self._refresh_chat_panel_state()
        return accepted

    @property
    def is_closing(self) -> bool:
        return self._is_closing

    @property
    def accepts_new_interactions(self) -> bool:
        return self._accepts_new_interactions and not self._is_closing

    @property
    def live_chat_worker_count(self) -> int:
        return sum(
            record.start_state is _ChatStartState.RUNNING
            and not record.runner_completed
            for record in self._chat_records.values()
        )

    @property
    def waiting_chat_start_count(self) -> int:
        return sum(
            record.start_state is _ChatStartState.WAITING
            and not record.result_collected
            for record in self._chat_records.values()
        )

    @property
    def all_chat_worker_results_collected(self) -> bool:
        return all(record.result_collected for record in self._chat_records.values())

    @property
    def chat_quiescent(self) -> bool:
        return self._chat_starts_in_progress == 0 and not self._chat_records

    @property
    def chat_worker_runs_completed(self) -> bool:
        """Nonblocking owner surface for physical chat-runner completion."""
        if self._chat_starts_in_progress:
            return False
        return self.live_chat_worker_count == 0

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
            self._speech_pipeline.interaction_completed.connect(
                self._on_speech_completed
            )

    @tracks_quiescence
    def _on_message_submitted(self, message: str) -> None:
        if not self.accepts_new_interactions:
            return

        self._chat_begin_generation += 1
        begin_generation = self._chat_begin_generation
        interaction_id = uuid4().hex
        started_at = self._timer()
        previous = self._current_chat_record()
        record = _ChatInteractionRecord(
            interaction_id=interaction_id,
            generation=begin_generation,
            request_started_at=started_at,
        )
        self._chat_records[interaction_id] = record
        self._set_current_chat_record(record)
        self._current_chat_was_cancelled = False
        log_chat_timing(
            "user_submit",
            interaction_id=interaction_id,
            monotonic_at=started_at,
        )

        if previous is not None and previous is not record:
            self._cancel_chat_record(previous, reason="superseded")
        if not self._is_current_generation(record):
            self._cancel_chat_record(record, reason="superseded_during_begin")
            return

        speech_begin_accepted = self._begin_speech_interaction(interaction_id)
        if not speech_begin_accepted or not self._is_current_generation(record):
            self._cancel_chat_record(record, reason="superseded_during_begin")
            return

        record.assistant_message_id = self.chat_panel.begin_assistant_message(
            self._character_display_name
        )
        if not self._is_current_generation(record):
            self.chat_panel.cancel_assistant_message(record.assistant_message_id)
            self._cancel_chat_record(record, reason="superseded_during_ui_commit")
            return

        worker = ChatWorker(
            self._chat_service,
            message,
            instructions=self._character_instructions,
            interaction_id=interaction_id,
        )
        record.worker = worker
        self._chat_worker = worker
        self._assistant_message_id = record.assistant_message_id
        self._connect_chat_worker(record)
        self._admit_or_wait(record)
        self._refresh_chat_panel_state()

    def _connect_chat_worker(self, record: _ChatInteractionRecord) -> None:
        worker = record.worker
        if worker is None:
            raise RuntimeError("chat record has no worker")
        binding = _ChatWorkerSignalBinding(self, worker)
        record.signal_binding = binding
        worker.signals.raw_delta_ready.connect(binding.on_raw_delta_ready)
        worker.signals.partial_reply_ready.connect(binding.on_partial_reply_ready)
        worker.signals.reply_ready.connect(binding.on_reply_ready)
        worker.signals.error_occurred.connect(binding.on_reply_error)
        worker.signals.cancelled.connect(binding.on_reply_cancelled)
        worker.signals.finished.connect(binding.on_worker_finished)

    def _admit_or_wait(self, record: _ChatInteractionRecord) -> None:
        if (
            not self.accepts_new_interactions
            or not self._is_current_generation(record)
            or record.result_collected
        ):
            return
        if (
            self._chat_starts_in_progress
            or self.live_chat_worker_count >= MAX_RUNNING_CHAT_WORKERS
        ):
            record.start_state = _ChatStartState.WAITING
            self._enforce_waiting_chat_bound()
            if self._chat_starts_in_progress:
                self._schedule_waiting_chat_start()
            return
        self._start_chat_record(record)

    def _enforce_waiting_chat_bound(self) -> None:
        waiting = sorted(
            (
                record
                for record in self._chat_records.values()
                if record.start_state is _ChatStartState.WAITING
                and not record.result_collected
            ),
            key=lambda record: record.generation,
            reverse=True,
        )
        for stale in waiting[MAX_WAITING_CHAT_STARTS:]:
            self._cancel_chat_record(stale, reason="waiting_start_superseded")

    def _start_chat_record(self, record: _ChatInteractionRecord) -> None:
        worker = record.worker
        if (
            worker is None
            or record.result_collected
            or not self.accepts_new_interactions
            or not self._is_current_generation(record)
            or self.live_chat_worker_count >= MAX_RUNNING_CHAT_WORKERS
        ):
            return
        record.start_state = _ChatStartState.RUNNING
        self._chat_starts_in_progress += 1
        handle: object | None = None
        start_failed = False
        try:
            handle = self._thread_pool.start(worker)
        except Exception:
            start_failed = True
            if self._chat_records.get(record.interaction_id) is record:
                self._collect_reply_error(
                    record,
                    "予期しない問題が発生しました。時間をおいてもう一度お試しください。",
                    None,
                )
                record.finished_signal_received = True
                record.runner_completed = True
                record.start_state = _ChatStartState.COMPLETE
                self._try_reclaim_chat_record(record)
        finally:
            self._chat_starts_in_progress -= 1

        if start_failed:
            self._refresh_chat_panel_state()
            self._schedule_waiting_chat_start()
            return

        live = self._chat_records.get(record.interaction_id)
        if live is record and not record.runner_completed:
            record.execution_handle = handle
            if not self._tracks_runner_completion and record.finished_signal_received:
                record.runner_completed = True
                record.start_state = _ChatStartState.COMPLETE
                self._try_reclaim_chat_record(record)
            is_completed = getattr(handle, "is_completed", None)
            if callable(is_completed) and is_completed():
                record.runner_completed = True
                record.start_state = _ChatStartState.COMPLETE
                self._try_reclaim_chat_record(record)
                self._start_newest_waiting_chat()
        self._refresh_chat_panel_state()
        self._schedule_waiting_chat_start()

    def _on_raw_delta_ready(
        self,
        interaction_id: str,
        raw_delta: str,
        worker: ChatWorker | None = None,
    ) -> None:
        record = self._record_for_worker(interaction_id, worker)
        if (
            not self._owns_current_ui(record)
            or record.result_collected
            or record.logical_terminal is not None
        ):
            return
        if self._speech_pipeline is not None:
            self._speech_pipeline.feed_delta(interaction_id, raw_delta)

    def _on_partial_reply_ready(
        self,
        interaction_id: str,
        partial_reply: str,
        worker: ChatWorker | None = None,
    ) -> None:
        record = self._record_for_worker(interaction_id, worker)
        if (
            not self._owns_current_ui(record)
            or record.result_collected
            or record.logical_terminal is not None
            or record.assistant_message_id is None
        ):
            return

        self.chat_panel.update_assistant_message(
            record.assistant_message_id,
            partial_reply,
        )
        self._record_first_ui_display_timing(record, partial_reply)

    @tracks_quiescence
    def _on_reply_ready(
        self,
        interaction_id: str,
        reply: str,
        timing: ChatTimingMetrics | None = None,
        worker: ChatWorker | None = None,
    ) -> None:
        record = self._record_for_worker(interaction_id, worker)
        if record is None or record.result_collected:
            return
        owns_ui = self._owns_current_ui(record) and record.logical_terminal is None
        record.result_collected = True
        if record.logical_terminal is None:
            record.logical_terminal = ChatWorkerTerminalKind.SUCCESS
        if not owns_ui:
            self._try_reclaim_chat_record(record)
            return
        if record.assistant_message_id is None:
            self.chat_panel.add_message(self._character_display_name, reply)
        else:
            self.chat_panel.finish_assistant_message(record.assistant_message_id, reply)
            self._record_first_ui_display_timing(record, reply)
        assistant_reply_completed_at = self._record_ui_complete_timing(record, timing)
        self._record_assistant_reply_complete_timing(record, assistant_reply_completed_at)
        if self._speech_pipeline is not None:
            if self._speech_pipeline.interaction_status(interaction_id) is None:
                self._speech_pipeline.complete_text_only_interaction(
                    interaction_id,
                    reason="voice_disabled_or_unavailable",
                    user_submitted_at=record.request_started_at,
                )
            else:
                self._speech_pipeline.finish_interaction(interaction_id, reply)
        self._sync_current_record_aliases(record)
        self._refresh_chat_panel_state()
        self._try_reclaim_chat_record(record)

    @tracks_quiescence
    def _on_reply_error(
        self,
        interaction_id: str,
        message: str,
        timing: ChatTimingMetrics | None = None,
        worker: ChatWorker | None = None,
    ) -> None:
        record = self._record_for_worker(interaction_id, worker)
        if record is None or record.result_collected:
            return
        self._collect_reply_error(record, message, timing)

    def _collect_reply_error(
        self,
        record: _ChatInteractionRecord,
        message: str,
        timing: ChatTimingMetrics | None,
    ) -> None:
        owns_ui = self._owns_current_ui(record) and record.logical_terminal is None
        record.result_collected = True
        if record.logical_terminal is None:
            record.logical_terminal = ChatWorkerTerminalKind.ERROR
        if not owns_ui:
            self._try_reclaim_chat_record(record)
            return
        if record.assistant_message_id is None:
            self.chat_panel.add_message(self._character_display_name, message)
        else:
            self.chat_panel.fail_assistant_message(record.assistant_message_id, message)
            self._record_first_ui_display_timing(record, message)
        self._record_ui_complete_timing(record, timing)
        if self._speech_pipeline is not None:
            self._speech_pipeline.abort_interaction(record.interaction_id)
        self._sync_current_record_aliases(record)
        self._refresh_chat_panel_state()
        self._try_reclaim_chat_record(record)

    @tracks_quiescence
    def _on_reply_cancelled(
        self,
        interaction_id: str,
        _timing: ChatTimingMetrics | None = None,
        worker: ChatWorker | None = None,
    ) -> None:
        record = self._record_for_worker(interaction_id, worker)
        if record is None or record.result_collected:
            return
        owns_ui = self._owns_current_ui(record)
        record.result_collected = True
        if record.logical_terminal is None:
            record.logical_terminal = ChatWorkerTerminalKind.CANCELLED
        if owns_ui and record.assistant_message_id is not None:
            self.chat_panel.cancel_assistant_message(record.assistant_message_id)
        if self._speech_pipeline is not None:
            self._speech_pipeline.cancel_interaction(interaction_id)
        if owns_ui:
            self._sync_current_record_aliases(record)
            self._refresh_chat_panel_state()
        self._try_reclaim_chat_record(record)

    @tracks_quiescence
    def _on_worker_finished(
        self,
        interaction_id: str,
        worker: ChatWorker | None = None,
    ) -> None:
        record = self._record_for_worker(interaction_id, worker)
        if record is None or record.finished_signal_received:
            return
        record.finished_signal_received = True
        if not record.result_collected:
            record.result_collected = True
            record.logical_terminal = (
                record.logical_terminal
                or (record.worker.terminal_kind if record.worker is not None else None)
                or ChatWorkerTerminalKind.CANCELLED
            )
            if self._owns_current_ui(record) and record.assistant_message_id is not None:
                self.chat_panel.cancel_assistant_message(record.assistant_message_id)
        if not self._tracks_runner_completion and not self._chat_starts_in_progress:
            record.runner_completed = True
            record.start_state = _ChatStartState.COMPLETE
        if self._owns_current_ui(record):
            self._chat_worker = None
            self._assistant_message_id = None
            self._sync_current_record_aliases(record, include_worker=False)
            self._assistant_message_id = None
            self._refresh_chat_panel_state()
        self._try_reclaim_chat_record(record)
        if record.runner_completed:
            self._start_newest_waiting_chat()

    @tracks_quiescence
    def _on_chat_execution_completed(self, handle: object) -> None:
        record = self._record_for_execution_handle(handle)
        if record is None or record.runner_completed:
            return
        record.execution_handle = handle
        record.runner_completed = True
        record.start_state = _ChatStartState.COMPLETE
        self._try_reclaim_chat_record(record)
        self._start_newest_waiting_chat()
        self._refresh_chat_panel_state()

    def _start_newest_waiting_chat(self) -> None:
        if not self.accepts_new_interactions:
            return
        if self._chat_starts_in_progress:
            self._schedule_waiting_chat_start()
            return
        if self.live_chat_worker_count >= MAX_RUNNING_CHAT_WORKERS:
            return
        waiting = [
            record
            for record in self._chat_records.values()
            if record.start_state is _ChatStartState.WAITING
            and not record.result_collected
        ]
        if not waiting:
            return
        newest = max(waiting, key=lambda record: record.generation)
        if not self._is_current_generation(newest):
            self._cancel_chat_record(newest, reason="stale_waiting_start")
            return
        self._start_chat_record(newest)

    def _schedule_waiting_chat_start(self) -> None:
        if (
            not self.accepts_new_interactions
            or self._waiting_start_scheduled
            or self.waiting_chat_start_count == 0
        ):
            return
        self._waiting_start_scheduled = True
        QTimer.singleShot(0, self._run_scheduled_waiting_chat_start)

    @tracks_quiescence
    def _run_scheduled_waiting_chat_start(self) -> None:
        self._waiting_start_scheduled = False
        if not self.accepts_new_interactions:
            return
        self._start_newest_waiting_chat()

    def _cancel_chat_record(
        self,
        record: _ChatInteractionRecord,
        *,
        reason: str,
    ) -> bool:
        if self._chat_records.get(record.interaction_id) is not record:
            return False
        accepted = False
        if not record.result_collected:
            if record.logical_terminal is None:
                record.logical_terminal = ChatWorkerTerminalKind.CANCELLED
            record.cancel_reason = record.cancel_reason or reason
            if record.worker is not None:
                accepted = record.worker.request_stop()
            else:
                accepted = True
            if record.assistant_message_id is not None:
                self.chat_panel.cancel_assistant_message(record.assistant_message_id)
            if record.start_state is _ChatStartState.WAITING:
                record.result_collected = True
                record.finished_signal_received = True
                record.runner_completed = True
                record.start_state = _ChatStartState.COMPLETE
                if self._owns_current_ui(record):
                    self._chat_worker = None
                    self._assistant_message_id = None
            if self._owns_current_ui(record):
                self._current_chat_was_cancelled = True

        # All MainWindow gates above are closed before this synchronous boundary.
        if self._speech_pipeline is not None:
            self._speech_pipeline.cancel_interaction(record.interaction_id)
        self._try_reclaim_chat_record(record)
        return accepted

    def _try_reclaim_chat_record(self, record: _ChatInteractionRecord) -> None:
        if not (
            record.result_collected
            and record.finished_signal_received
            and record.runner_completed
        ):
            return
        if self._chat_records.get(record.interaction_id) is record:
            if record.signal_binding is not None:
                record.signal_binding.release()
                record.signal_binding = None
            del self._chat_records[record.interaction_id]

    def _record_for_worker(
        self,
        interaction_id: str,
        worker: ChatWorker | None,
    ) -> _ChatInteractionRecord | None:
        record = self._chat_records.get(interaction_id)
        if record is None:
            return None
        if worker is not None and record.worker is not worker:
            return None
        return record

    def _record_for_execution_handle(
        self, handle: object
    ) -> _ChatInteractionRecord | None:
        identity = getattr(handle, "identity", None)
        interaction_id = getattr(identity, "interaction_id", None)
        worker_identity = getattr(identity, "worker_identity", None)
        record = self._chat_records.get(interaction_id)
        if record is None or record.worker is None:
            return None
        if worker_identity is not None and worker_identity != id(record.worker):
            return None
        if (
            record.execution_handle is not None
            and record.execution_handle is not handle
            and worker_identity is None
        ):
            return None
        return record

    def _current_chat_record(self) -> _ChatInteractionRecord | None:
        if self._chat_interaction_id is None:
            return None
        return self._chat_records.get(self._chat_interaction_id)

    def _set_current_chat_record(self, record: _ChatInteractionRecord) -> None:
        self._chat_interaction_id = record.interaction_id
        self._sync_current_record_aliases(record)

    def _sync_current_record_aliases(
        self,
        record: _ChatInteractionRecord,
        *,
        include_worker: bool = True,
    ) -> None:
        if self._chat_interaction_id != record.interaction_id:
            return
        self._chat_request_started_at = record.request_started_at
        self._first_ui_display_recorded = record.first_ui_display_recorded
        self._last_chat_timing = record.last_timing
        self._assistant_message_id = record.assistant_message_id
        if include_worker:
            self._chat_worker = record.worker

    def _is_current_generation(self, record: _ChatInteractionRecord) -> bool:
        return (
            self._chat_records.get(record.interaction_id) is record
            and self._chat_interaction_id == record.interaction_id
            and self._chat_begin_generation == record.generation
            and self.accepts_new_interactions
            and not record.result_collected
            and record.logical_terminal is None
        )

    def _owns_current_ui(
        self, record: _ChatInteractionRecord | None
    ) -> bool:
        return (
            record is not None
            and self._chat_records.get(record.interaction_id) is record
            and self._chat_interaction_id == record.interaction_id
            and self._chat_begin_generation == record.generation
            and not self._is_closing
        )

    def _refresh_chat_panel_state(self) -> None:
        current = self._current_chat_record()
        response_active = (
            current is not None
            and not current.result_collected
            and current.logical_terminal is None
        )
        self.chat_panel.set_submitting(response_active)
        self.chat_panel.set_accepting_messages(self.accepts_new_interactions)

    def _begin_speech_interaction(self, interaction_id: str) -> bool:
        voice = self._character_profile.voice if self._character_profile is not None else None
        if self._speech_pipeline is None:
            return True
        if voice is None or not voice.enabled:
            previous_id = self._speech_pipeline.current_interaction_id
            if previous_id is not None:
                self._speech_pipeline.cancel_interaction(previous_id)
            return True

        try:
            reference_audio = voice.resolve_reference_audio(
                Path(__file__).resolve().parents[1]
            )
        except ValueError as exc:
            previous_id = self._speech_pipeline.current_interaction_id
            if previous_id is not None:
                self._speech_pipeline.cancel_interaction(previous_id)
            if (
                self._chat_interaction_id == interaction_id
                and not self._current_chat_was_cancelled
                and not self._is_closing
            ):
                self.statusBar().showMessage(
                    f"音声生成に失敗しました: {exc}", 5_000
                )
            return True
        return self._speech_pipeline.begin_interaction(
            interaction_id,
            reference_audio=reference_audio,
            settings=voice.settings,
            user_submitted_at=self._chat_records[interaction_id].request_started_at,
        )

    def _on_speech_failed(self, failure: SpeechFailure) -> None:
        record = self._chat_records.get(failure.interaction_id)
        if record is not None:
            record.speech_failure = failure
        if (
            failure.interaction_id != self._chat_interaction_id
            or self._current_chat_was_cancelled
            or self._is_closing
        ):
            return
        self.statusBar().showMessage(
            f"音声生成・再生に失敗しました: {failure.message}",
            5_000,
        )

    def _on_speech_completed(self, interaction_id: str) -> None:
        record = self._chat_records.get(interaction_id)
        if record is not None:
            record.speech_completed = True
        if (
            interaction_id != self._chat_interaction_id
            or self._current_chat_was_cancelled
            or self._is_closing
        ):
            return

    def _record_first_ui_display_timing(
        self,
        record: _ChatInteractionRecord,
        text: str,
    ) -> None:
        if record.first_ui_display_recorded or not text.strip():
            return

        if record.request_started_at is None:
            record.first_ui_display_recorded = True
            log_chat_timing("first_ui_display", elapsed=None)
            return

        elapsed = self._timer() - record.request_started_at
        timing = record.last_timing or ChatTimingMetrics()
        record.last_timing = timing.with_first_ui_display_elapsed_seconds(elapsed)
        record.first_ui_display_recorded = True
        self._sync_current_record_aliases(record)
        log_chat_timing("first_ui_display", elapsed=elapsed)

    def _record_ui_complete_timing(
        self,
        record: _ChatInteractionRecord,
        timing: ChatTimingMetrics | None,
    ) -> float:
        completed_at = self._timer()
        if record.request_started_at is None:
            record.last_timing = timing
            log_chat_timing("ui_complete", total_elapsed=None)
            return completed_at

        total_elapsed = completed_at - record.request_started_at
        timing = timing or ChatTimingMetrics()
        if record.last_timing is not None:
            timing = timing.with_first_ui_display_elapsed_seconds(
                record.last_timing.ui_first_display_elapsed_seconds
                or total_elapsed
            )
        record.last_timing = timing.with_ui_total_elapsed_seconds(total_elapsed)
        self._sync_current_record_aliases(record)
        log_chat_timing("ui_complete", total_elapsed=total_elapsed)
        return completed_at

    def _record_assistant_reply_complete_timing(
        self,
        record: _ChatInteractionRecord,
        completed_at: float,
    ) -> None:
        log_chat_timing(
            "assistant_reply_complete",
            interaction_id=record.interaction_id,
            chat_request_id=(
                record.last_timing.request_id
                if record.last_timing is not None
                else None
            ),
            monotonic_at=completed_at,
            user_submit_elapsed=self._elapsed_since(
                record.request_started_at,
                completed_at,
            ),
        )

    @staticmethod
    def _elapsed_since(started_at: float | None, completed_at: float) -> float | None:
        if started_at is None:
            return None
        return completed_at - started_at


class _ChatWorkerSignalBinding(QObject):
    """Keep queued signal delivery tied to the UI thread and exact worker."""

    def __init__(self, owner: MainWindow, worker: ChatWorker) -> None:
        super().__init__()
        self._owner = owner
        self._worker = worker

    @Slot(str, str)
    def on_raw_delta_ready(self, interaction_id: str, delta: str) -> None:
        self._owner._on_raw_delta_ready(interaction_id, delta, self._worker)

    @Slot(str, str)
    def on_partial_reply_ready(self, interaction_id: str, reply: str) -> None:
        self._owner._on_partial_reply_ready(interaction_id, reply, self._worker)

    @Slot(str, str, object)
    def on_reply_ready(
        self,
        interaction_id: str,
        reply: str,
        timing: ChatTimingMetrics | None,
    ) -> None:
        self._owner._on_reply_ready(
            interaction_id, reply, timing, self._worker
        )

    @Slot(str, str, object)
    def on_reply_error(
        self,
        interaction_id: str,
        message: str,
        timing: ChatTimingMetrics | None,
    ) -> None:
        self._owner._on_reply_error(
            interaction_id, message, timing, self._worker
        )

    @Slot(str, object)
    def on_reply_cancelled(
        self,
        interaction_id: str,
        timing: ChatTimingMetrics | None,
    ) -> None:
        self._owner._on_reply_cancelled(
            interaction_id, timing, self._worker
        )

    @Slot(str)
    def on_worker_finished(self, interaction_id: str) -> None:
        self._owner._on_worker_finished(interaction_id, self._worker)

    def release(self) -> None:
        signals = self._worker.signals
        for signal, slot in (
            (signals.raw_delta_ready, self.on_raw_delta_ready),
            (signals.partial_reply_ready, self.on_partial_reply_ready),
            (signals.reply_ready, self.on_reply_ready),
            (signals.error_occurred, self.on_reply_error),
            (signals.cancelled, self.on_reply_cancelled),
            (signals.finished, self.on_worker_finished),
        ):
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self.deleteLater()
