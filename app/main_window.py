"""Main desktop chat window for Puella Partner."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from time import perf_counter
from typing import Callable, Protocol
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QHBoxLayout, QMainWindow, QWidget, QPushButton
from shiboken6 import isValid

from app.models.character_activation import ActivationId, FailedSnapshot
from app.models.chat_timing import ChatTimingMetrics, log_chat_timing
from app.models.character_profile import CharacterProfile
from app.models.chat_submission import ChatSubmission
from app.models.conversation import ConversationId
from app.models.persistence import StopCause
from app.services.conversation_binding import (
    ConversationBindingOwner, ConversationLoad, ConversationRequestBinding, ConversationSelection,
)
from app.services.conversation_store import ConversationStore
from app.services.activation_owned_chat import (
    ActivationOwnedChatSubmission,
    ActivationOwnedChatRequest,
    ActivationOwnedChatRequestRegistry,
)
from app.services.assistant_speech_pipeline import (
    AssistantSpeechPipeline,
    SpeechInteractionStatus,
    SpeechCleanupPending,
    SpeechFailure,
)
from app.services.audio_playback_queue import AudioPlaybackQueue
from app.services.audio_player import AudioPlayer
from app.services.character_activation_coordinator import (
    ActivationAttempt,
    CharacterActivationCoordinator,
)
from app.services.openai_chat_service import OpenAIChatService, OpenAIChatServiceError
from app.services.quiescence import QuiescenceTracker, tracks_quiescence
from app.services.tts_service import TtsService, WORKER_ADMISSION_CODE, WORKER_ADMISSION_MESSAGE
from app.widgets.character_panel import CharacterPanel, DEFAULT_PORTRAIT_PATH
from app.widgets.chat_panel import ChatPanel
from app.workers.chat_worker import (
    ChatProviderEntryGate,
    ChatWorker,
    ChatWorkerTerminalKind,
)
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
    ownership: ActivationOwnedChatRequest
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

    @property
    def interaction_id(self) -> str:
        return self.ownership.request_id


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
        activation_coordinator: CharacterActivationCoordinator | None = None,
        chat_activation: ActivationAttempt | None = None,
        parent: QWidget | None = None,
        *,
        conversation_store: ConversationStore | None = None,
        persistence_sending: bool = False,
        construction_owner=None,
    ) -> None:
        validate_provider = getattr(chat_service, "validate_product_configuration", None)
        if validate_provider is not None:
            validate_provider()
        if persistence_sending and conversation_store is None:
            raise ValueError("opt-in persistence requires an explicitly supplied store")
        super().__init__(parent)
        self.persistence_product = None
        if construction_owner is not None:
            self.product_composition = construction_owner
            construction_owner.window = self
            construction_owner.retain_native(self)

        self.resize(1100, 720)

        self.character_panel = CharacterPanel(portrait_path)
        self.chat_panel = ChatPanel()
        (
            self._activation_coordinator,
            self._chat_activation,
        ) = self._resolve_initial_chat_activation(
            character_profile,
            activation_coordinator,
            chat_activation,
        )
        self._chat_request_registry = ActivationOwnedChatRequestRegistry(
            self._activation_coordinator
        )
        self._conversation_binding = (
            ConversationBindingOwner(conversation_store, self._chat_request_registry)
            if conversation_store is not None else None
        )
        self._chat_service = chat_service or OpenAIChatService()
        self.set_chat_window_title("Puella Partner")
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
        executor_progress = getattr(self._thread_pool, "executor_progress_changed", None)
        if executor_progress is not None:
            executor_progress.connect(self._on_chat_executor_progress)
        self._timer = timer
        self._chat_request_started_at: float | None = None
        self._chat_interaction_id: str | None = None
        self._chat_interaction_ownership: ActivationOwnedChatRequest | None = None
        self._latest_chat_submission: ActivationOwnedChatSubmission | None = None
        self._chat_begin_generation = 0
        self._is_closing = False
        self._accepts_new_interactions = True
        self._provider_admission_closed = False
        self._provider_entry_gate = ChatProviderEntryGate()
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
                activation_authorized=self._speech_activation_authorized,
                parent=self,
            )

        self.portrait_label = self.character_panel
        self.history_edit = self.chat_panel.history_edit
        self.message_input = self.chat_panel.message_input
        self.send_button = self.chat_panel.send_button

        self._build_ui()
        self._capacity_recheck = QPushButton("容量情報を再確認", self)
        self._capacity_recheck.clicked.connect(self.reconfirm_model_capacity)
        self.statusBar().addPermanentWidget(self._capacity_recheck)
        self._capacity_recheck.hide()
        self._connect_signals()
        if persistence_sending:
            from app.services.product_persistence import ProductPersistence
            self.persistence_product = (construction_owner.construct(ProductPersistence, self, role="persistence")
                if construction_owner is not None else ProductPersistence(self))
            self._activation_coordinator.register_shutdown_admission_closer(
                self.persistence_product.latch_shutdown
            )
        self._conversation_load_timer = QTimer(self)
        self._conversation_load_timer.setInterval(50)
        self._conversation_load_timer.timeout.connect(self._advance_conversation_binding)
        if self._conversation_binding is not None:
            self._activation_coordinator.register_shutdown_admission_closer(
                self._conversation_binding.begin_shutdown
            )
        # The product coordinator latches shutdown before running closers.
        # Close TTS first: the Chat provider closer can synchronously reenter
        # legacy TTS submission, whose requests have no activation context.
        close_tts_admission = getattr(self._tts_service, "close_admission", None)
        if callable(close_tts_admission):
            self._activation_coordinator.register_shutdown_admission_closer(
                close_tts_admission
            )
        self._activation_coordinator.register_shutdown_admission_closer(
            self._close_chat_provider_admission
        )
        self._activation_coordinator.state_changed.connect(
            self._on_activation_state_changed
        )
        self._refresh_chat_panel_state()
        if construction_owner is not None:
            construction_owner.window_ready = True

    def set_chat_window_title(self, title: str) -> None:
        """Decorate a base UI title with the currently composed provider only."""
        label = getattr(self._chat_service, "provider_label", None)
        self.setWindowTitle(f"{title} [{label}]" if label else title)

    def send_current_message(self) -> None:
        self.chat_panel.submit_current_message()

    @property
    def conversation_binding(self) -> ConversationBindingOwner | None:
        return self._conversation_binding

    @tracks_quiescence
    def clear_conversation(self):
        """Leave a product view without discarding editor or accepted custody."""
        if self._conversation_binding is None:
            return
        # Revoke the exact old binding before callback-capable Input/Speech
        # cleanup. A reentrant newer navigation must not be cleared afterward.
        expected = self._conversation_binding.navigation_identity
        if self.persistence_product is not None:
            cleared = self.persistence_product.bridge.selection_changed(expected=expected)
        else:
            cleared = self._conversation_binding.clear(expected=expected)
        self._refresh_chat_panel_state()
        return cleared

    @tracks_quiescence
    def open_conversation(self, conversation_id: ConversationId, *, character_id: str,
                          expected=None) -> ConversationLoad:
        """Explicit product primitive; selection never creates runtime authority."""
        owner = self._conversation_binding
        if owner is None:
            raise ValueError("Conversation store was not explicitly supplied")
        expected = expected or owner.navigation_identity
        records = tuple(self._chat_records.values())
        if self.persistence_product is not None:
            expected = self.persistence_product.bridge.selection_changed(expected=expected)
        speech = self._speech_pipeline
        if speech is not None and self.persistence_product is None:
            # Pure Speech fence precedes the callback-capable metadata read.
            # Its owner retains old exact cleanup even after Chat retirement.
            speech.fence_interactions(reason="conversation_switched")
        try:
            load = owner.open(conversation_id, character_id=character_id, expected=expected)
        finally:
            # The binding fence precedes callback-capable physical cleanup.
            # Reentrant new Chat/Speech is outside the captured old targets.
            try:
                for record in records:
                    self._cancel_chat_record(
                        record, reason="conversation_switched", cancel_speech=False,
                    )
            finally:
                if speech is not None:
                    speech.drive_cancellations()
                if owner.observe().pending_loads or (
                    speech is not None and speech.has_pending_cancellations
                ):
                    self._conversation_load_timer.start()
        return load

    def accept_conversation_request(self, selection: ConversationSelection, *,
                                    request_id: str) -> ConversationRequestBinding:
        """Accept and bind only; does not dispatch, save or hand off final text."""
        owner, activation = self._conversation_binding, self._chat_activation
        if owner is None or not self.accepts_new_interactions or activation is None:
            raise ValueError("product Chat admission is closed")
        request = self._chat_request_registry.accept(
            activation, request_id=request_id, conversation_selection=selection)
        if request is None:
            raise ValueError("activation is no longer authoritative")
        try:
            binding = owner.bind(request, selection)
            self._conversation_load_timer.start()
            return binding
        except Exception:
            self._chat_request_registry.release(request)
            raise

    @Slot()
    @tracks_quiescence
    def _advance_conversation_binding(self) -> None:
        owner = self._conversation_binding
        if owner is not None:
            owner.advance()
            speech = self._speech_pipeline
            speech_pending = speech is not None and not speech.drive_cancellations()
            observation = owner.observe()
            if (
                not observation.pending_loads
                and not observation.live_bindings
                and not speech_pending
            ):
                self._conversation_load_timer.stop()
        self._refresh_chat_panel_state()

    @staticmethod
    def _resolve_initial_chat_activation(
        character_profile: CharacterProfile | None,
        coordinator: CharacterActivationCoordinator | None,
        activation: ActivationAttempt | None,
    ) -> tuple[CharacterActivationCoordinator, ActivationAttempt | None]:
        if coordinator is None:
            if activation is not None:
                raise ValueError(
                    "chat_activation requires its CharacterActivationCoordinator"
                )
            coordinator = CharacterActivationCoordinator()

        if activation is not None and (
            coordinator.current is not activation
            or not coordinator.can_start_work(activation)
        ):
            raise ValueError("chat activation must be product-current")
        if (
            activation is not None
            and character_profile is not None
            and activation.plan.character_id != character_profile.character_id
        ):
            raise ValueError("chat activation does not match the character profile")
        return coordinator, activation

    @property
    def activation_coordinator(self) -> CharacterActivationCoordinator:
        """Return the C-C1 product authority consumed by chat requests."""

        return self._activation_coordinator

    @property
    def chat_activation(self) -> ActivationAttempt | None:
        """Return the activation to which newly accepted chat work is bound."""

        return self._chat_activation

    @tracks_quiescence
    def bind_chat_activation(self, activation: ActivationAttempt) -> bool:
        """Bind future chat work to one already-authoritative activation.

        This is a chat-side primitive for later orchestration. It neither accepts
        nor commits a product activation and therefore does not implement a
        character switch.
        """

        if (
            self._is_closing
            or self._shutdown_started
            or self._activation_coordinator.current is not activation
            or not self._chat_request_registry.can_accept(activation)
        ):
            return False
        if self._chat_activation is activation:
            return True
        if self.persistence_product is not None:
            from app.models.persistence import StopCause
            self.persistence_product.bridge.selection_changed(StopCause.CHARACTER_SWITCHED)
        self._chat_activation = activation
        if self._conversation_binding is not None:
            self._conversation_binding.clear()
        self._cancel_unauthorized_chat_requests()
        self._refresh_chat_panel_state()
        return (
            self._chat_activation is activation
            and self._activation_coordinator.current is activation
            and self._chat_request_registry.can_accept(activation)
            and not self._is_closing
        )

    @tracks_quiescence
    def cancel_chat_requests_for_activation(
        self,
        activation_id: ActivationId,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        """Logically cancel exact requests owned by one activation."""

        cancelled: list[str] = []
        for ownership in self._chat_request_registry.requests_for_activation(
            activation_id
        ):
            record = self._chat_records.get(ownership.request_id)
            if record is None or record.ownership is not ownership:
                continue
            if self._cancel_chat_record(record, reason=reason):
                cancelled.append(record.interaction_id)
        self._refresh_chat_panel_state()
        return tuple(cancelled)

    @property
    def speech_pipeline(self) -> AssistantSpeechPipeline | None:
        """Return the window-owned speech owner for app composition."""

        return self._speech_pipeline

    @property
    def audio_playback_queue(self) -> AudioPlaybackQueue | None:
        """Return the window-owned playback queue for app composition."""

        return self._audio_playback_queue

    def close_admission(self) -> None:
        """Commit product shutdown before closing callback-capable admission."""

        if self.persistence_product is not None:
            self.persistence_product.latch_shutdown()
        self._activation_coordinator.begin_shutdown()
        self._provider_entry_gate.close()
        for record in tuple(self._chat_records.values()):
            if record.worker is not None:
                record.worker.request_stop()
        self._is_closing = True
        self._accepts_new_interactions = False
        self._close_chat_provider_admission()

    def _close_chat_provider_admission(self) -> None:
        self._provider_entry_gate.close()
        if self._provider_admission_closed:
            return
        self._provider_admission_closed = True
        close_chat_admission = getattr(
            self._chat_service,
            "close_admission",
            None,
        )
        if callable(close_chat_admission):
            close_chat_admission()

    @tracks_quiescence
    def begin_shutdown(self) -> None:
        """Converge window shutdown on the coordinator-first admission barrier."""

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
        if not isValid(self):
            return  # finalizer recovery still observes the retained Python owners

        if state == "blocked" and blocking_owners:
            if self.persistence_product is not None:
                self.statusBar().showMessage("保存または処理の終了を待っています。未保存の内容を確認できます。")
                return
            owners = ", ".join(blocking_owners)
            self.statusBar().showMessage(
                f"終了処理がまだ完了していません: {owners}"
            )
            return
        if state == "quiescent":
            self.statusBar().showMessage("終了準備が完了しました。")
            return
        self.statusBar().showMessage("終了処理中です…")

    def show_tts_startup_status(self, status) -> None:
        if status is None or not isValid(self) or not self.accepts_new_interactions:return
        labels={'awaiting_asset_preparation':'安全確認の開始待ち','asset_preparing':'安全確認中','prepared_starting':'起動中',
                'base_preload_started':'モデル読み込み中','base_preload_completed':'モデル読み込み完了',
                'character_claim_started':'声の設定中','character_claim_locked':'声の設定完了',
                'neutral_prepare_started':'声の準備中','neutral_prepare_completed':'声の準備完了',
                'session_active':'使用できます','session_ready_timeout':'準備が制限時間を超えました'}
        label=labels.get(status['stage'],'音声の準備中')
        if status['state']=='closing':label='停止処理中（回収を確認しています）'
        elif status['state']=='failed':label='音声の準備に失敗しました'
        elapsed=int(status['elapsed'])
        remaining=status['remaining']
        budget='未確認' if remaining is None else f'{int(remaining)//60:02}:{int(remaining)%60:02}'
        self.statusBar().showMessage(f"{label} — 準備開始から{elapsed//60:02}:{elapsed%60:02} / 残り上限{budget}")

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        """Convert the first window close into asynchronous app shutdown."""

        if self._final_close_authorized:
            event.accept()
            return
        event.ignore()
        self.request_safe_close()

    def request_safe_close(self):
        """User close preflight; direct coordinator calls retain their authority."""
        editing = getattr(self, "character_editing", None)
        if editing is not None and not editing.request_close():
            return
        if self.persistence_product is not None and self.persistence_product.ux.close is not None:
            self.persistence_product.ux.request_close()
        else:
            self.close_requested.emit()

    @tracks_quiescence
    def request_chat_stop(self) -> bool:
        """Request cooperative stop for the current logical chat, if any."""
        return self._request_exact_chat_stop(self._capture_chat_stop_target())

    def _capture_chat_stop_target(self) -> object | None:
        """Observation only; capture before any callback-capable UI mutation."""
        if not self._chat_stop_admitted:
            return None
        if self.persistence_product is not None:
            return self.persistence_product.admission.current_accepted(self._chat_activation)
        return self._chat_interaction_ownership

    @tracks_quiescence
    def _request_exact_chat_stop(self, target: object | None) -> bool:
        """Revalidate the captured identity; never retarget a stale UI action."""
        if target is None or not self._chat_stop_admitted:
            return False
        product = self.persistence_product
        if product is not None:
            accepted = product.admission.current_accepted(self._chat_activation)
            if (accepted is not target or accepted.stop_cause is not None or accepted.interrupted
                    or not product.binding.is_current(accepted.binding)):
                return False
            try:
                product.bridge.cancel(accepted)
            finally:
                self._refresh_chat_panel_state()
            return True
        if target is not self._chat_interaction_ownership:
            return False
        record = self._current_chat_record()
        if record is None or record.result_collected:
            request = target
            speech = self._speech_pipeline
            if not self._current_speech_stoppable(request):
                return False
            try:
                speech.cancel_interaction(request.request_id)
            finally:
                self._refresh_chat_panel_state()
            return True
        if record.ownership is not target or not self._owns_current_ui(record):
            return False
        if record.logical_terminal is not None:
            return record.cancel_reason == "user_cancelled"
        accepted = self._cancel_chat_record(record, reason="user_cancelled")
        if self._owns_current_ui(record):
            self._refresh_chat_panel_state()
        return accepted

    @property
    def is_closing(self) -> bool:
        return self._is_closing

    @property
    def _chat_stop_admitted(self) -> bool:
        # New-input readiness may close while an accepted exact request still
        # belongs to A (e.g. B fails resolution). Stop retains the existing
        # activation/shutdown checks; request identity is revalidated below.
        return (self._accepts_new_interactions and not self._is_closing
                and not self._shutdown_started
                and not self._activation_coordinator.shutdown_started
                and self._chat_request_registry.can_accept(self._chat_activation))

    @property
    def accepts_new_interactions(self) -> bool:
        return (
            self._accepts_new_interactions
            and not getattr(getattr(self, "character_editing", None), "active", False)
            and (getattr(self, "application_startup", None) is None
                 or self.application_startup.sending_ready)
            and not getattr(getattr(self, "product_composition", None), "building", False)
            and not self._is_closing
            and self._chat_request_registry.can_accept(self._chat_activation)
        )

    @property
    def speech_available(self) -> bool:
        """Project exact current Product Speech readiness without caching it."""

        activation = self._chat_activation
        return bool(
            self._speech_pipeline is not None
            and activation is not None
            and not self._is_closing
            and not self._shutdown_started
            and self._activation_coordinator.current is activation
            and self._activation_coordinator.can_start_speech(activation)
        )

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
        composition = getattr(self, "product_composition", None)
        startup = getattr(self, "persistent_startup", None)
        entry = getattr(self, "application_startup", None)
        editing = getattr(self, "character_editing", None)
        return (self._chat_starts_in_progress == 0 and not self._chat_records
                and (editing is None or not self._is_closing or editing.settled)
                and (entry is None or not self._is_closing or entry.settled)
                and (startup is None or not self._is_closing or startup.settled)
                and (composition is None or composition.callback_frames == 0)
                and (self.persistence_product is None or not self._is_closing
                     or (self.persistence_product.editor.settled
                         and self.persistence_product.emergency.settled
                         and not self.persistence_product.ux.callback_frames))
                and (self._conversation_binding is None
                     or not self._conversation_binding.observe().pending_loads)
                and self._chat_executor_settled())

    @property
    def chat_worker_runs_completed(self) -> bool:
        """Nonblocking owner surface for physical chat-runner completion."""
        if self._chat_starts_in_progress:
            return False
        return self.live_chat_worker_count == 0 and self._chat_executor_settled()

    def _chat_executor_settled(self) -> bool:
        observe = getattr(self._thread_pool, "all_executions_completed", None)
        return not callable(observe) or observe()

    @Slot()
    def _on_chat_executor_progress(self) -> None:
        self._quiescence.notify()

    def _build_ui(self) -> None:
        central_widget = QWidget()
        root_layout = QHBoxLayout(central_widget)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        root_layout.addWidget(self.character_panel, 4)
        root_layout.addWidget(self.chat_panel, 6)

        self.setCentralWidget(central_widget)

    def _connect_signals(self) -> None:
        self.chat_panel.set_stop_target_capture(self._capture_chat_stop_target)
        self.chat_panel.stop_requested.connect(self._on_chat_stop_requested)
        if self._speech_pipeline is not None:
            self._speech_pipeline.quiescence_changed.connect(self._refresh_chat_panel_state)
        self.chat_panel.set_submission_owner_capture(self._capture_chat_submission)
        self.chat_panel.message_submitted.connect(self._on_owned_message_submitted)
        if self._speech_pipeline is not None:
            self._speech_pipeline.speech_failed.connect(self._on_speech_failed)
            self._speech_pipeline.interaction_completed.connect(
                self._on_speech_completed
            )

    @Slot(object)
    def _on_chat_stop_requested(self, target: object) -> None:
        try:
            self._request_exact_chat_stop(target)
        except Exception:
            # Existing owners retain mechanical stop/cleanup duties. Do not
            # retry a UI action or print a provider exception from a Qt slot.
            self.statusBar().showMessage("停止処理の完了を待っています。")
        finally:
            self._refresh_chat_panel_state()

    @tracks_quiescence
    def _on_activation_state_changed(self, _snapshot: object) -> None:
        """Retire requests immediately when their C-C1 authority is lost."""

        if self._activation_coordinator.current is not self._chat_activation:
            if self.persistence_product is not None and not self._activation_coordinator.shutdown_started:
                from app.models.persistence import StopCause
                self.persistence_product.bridge.selection_changed(StopCause.CHARACTER_SWITCHED)
            self._chat_activation = None
            if self._conversation_binding is not None:
                self._conversation_binding.clear()
        if self._speech_pipeline is not None:
            try:
                self._speech_pipeline.invalidate_unauthorized_speech()
            except SpeechCleanupPending:
                # The exact owner retains this cleanup until physical progress.
                pass
        # Speech cancellation can synchronously publish a newer activation.
        if self._activation_coordinator.current is not self._chat_activation:
            self._chat_activation = None
        if self._activation_coordinator.shutdown_started:
            self._is_closing = True
            self._accepts_new_interactions = False
            self._close_chat_provider_admission()
            for record in tuple(self._chat_records.values()):
                if record.worker is not None:
                    record.worker.request_stop()
        self._cancel_unauthorized_chat_requests()
        self._refresh_chat_panel_state()

        # Cleanup/Speech notifications above can synchronously select another
        # character. Project only the coordinator's fresh exact failure.
        snapshot = self._activation_coordinator.snapshot
        previous = getattr(self, "_tts_admission_status_message", None)
        if isinstance(snapshot, FailedSnapshot) and snapshot.failure.error.code == WORKER_ADMISSION_CODE:
            message = f"{snapshot.failure.target.display_name}: {WORKER_ADMISSION_MESSAGE}"
            self._tts_admission_status_message = message
            self.statusBar().showMessage(message)
        elif previous is not None:
            self._tts_admission_status_message = None
            if self.statusBar().currentMessage() == previous:
                self.statusBar().clearMessage()

    def _cancel_unauthorized_chat_requests(self) -> None:
        for record in tuple(self._chat_records.values()):
            if not self._chat_request_registry.is_authoritative(record.ownership):
                self._cancel_chat_record(
                    record,
                    reason="activation_superseded",
                )

    def _capture_chat_submission(
        self,
        submission: ChatSubmission,
    ) -> ActivationOwnedChatSubmission | None:
        """Capture exact submission authority before the first history render."""

        activation = self._chat_activation
        if (
            not self.accepts_new_interactions
            or not self._chat_request_registry.can_accept(activation)
        ):
            return None
        from app.models.model_capacity import CapacityRejected, admit_content
        try:
            admission = getattr(self._chat_service, "admit_content", None)
            if admission is not None:
                admission(activation.plan.instructions, submission.user_text)
            else:
                admit_content(activation.plan.instructions, submission.user_text,
                              model=getattr(self._chat_service, "model_name", "gpt-5-mini"))
        except (CapacityRejected, ValueError) as exc:
            self.show_capacity_rejection(getattr(exc, "reason", None))
            return None
        except OpenAIChatServiceError as exc:
            self.statusBar().showMessage(str(exc))
            return None
        latest = self._latest_chat_submission
        # ChatPanel allocates this immutable order before its first document
        # write. It orders submissions within the activation; it is not a
        # second product-activation epoch.
        if (
            latest is not None
            and latest.activation is activation
            and submission.submission_id <= latest.submission_id
        ):
            return None
        owner = ActivationOwnedChatSubmission(
            submission_id=submission.submission_id,
            user_text=submission.user_text,
            input_revision=submission.input_revision,
            activation=activation,
        )
        self._latest_chat_submission = owner
        return owner

    @tracks_quiescence
    def _on_owned_message_submitted(
        self,
        submission: ChatSubmission,
        submission_owner: ActivationOwnedChatSubmission,
    ) -> None:
        if (
            not isinstance(submission_owner, ActivationOwnedChatSubmission)
            or self._latest_chat_submission is not submission_owner
            or submission_owner.submission_id != submission.submission_id
            or submission_owner.user_text != submission.user_text
            or submission_owner.input_revision != submission.input_revision
            or self._chat_activation is not submission_owner.activation
            or not self.accepts_new_interactions
            or not self._chat_request_registry.can_accept(
                submission_owner.activation
            )
            or submission_owner.submission_id <= self._chat_begin_generation
        ):
            return

        from app.models.model_capacity import CapacityRejected
        try:
            if hasattr(self._chat_service, "validate_capacity"):
                self._chat_service.validate_capacity(submission_owner.capacity)
        except CapacityRejected as exc:
            self.show_capacity_rejection(exc.reason)
            return

        begin_generation = submission_owner.submission_id
        interaction_id = uuid4().hex
        ownership = self._chat_request_registry.accept(
            submission_owner.activation,
            request_id=interaction_id,
        )
        if ownership is None:
            self._refresh_chat_panel_state()
            return
        previous_begin_generation = self._chat_begin_generation
        self._chat_begin_generation = begin_generation
        previous = self._current_chat_record()
        started_at = self._timer()
        try:
            if hasattr(self._chat_service, "validate_capacity"):
                self._chat_service.validate_capacity(ownership.capacity)
        except CapacityRejected as exc:
            self._chat_request_registry.release(ownership)
            if self._chat_begin_generation == begin_generation and self._current_chat_record() is previous:
                self._chat_begin_generation = previous_begin_generation
            self.show_capacity_rejection(exc.reason)
            return
        if (
            self._latest_chat_submission is not submission_owner
            or submission_owner.submission_id != submission.submission_id
            or submission_owner.user_text != submission.user_text
            or submission_owner.input_revision != submission.input_revision
            or self._chat_activation is not submission_owner.activation
            or ownership.activation is not submission_owner.activation
            or not self.accepts_new_interactions
            or not self._chat_request_registry.is_authoritative(ownership)
            or self._chat_begin_generation != begin_generation
            or self._current_chat_record() is not previous
        ):
            self._chat_request_registry.release(ownership)
            return
        record = _ChatInteractionRecord(
            ownership=ownership,
            generation=begin_generation,
            request_started_at=started_at,
        )
        self._chat_records[interaction_id] = record
        object.__setattr__(submission_owner, "_accepted", True)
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

        speech_begin_accepted = self._begin_speech_interaction(record)
        if not speech_begin_accepted or not self._is_current_generation(record):
            self._cancel_chat_record(record, reason="superseded_during_begin")
            return

        record.assistant_message_id = self.chat_panel.begin_assistant_message(
            record.ownership.display_name
        )
        if not self._is_current_generation(record):
            self.chat_panel.cancel_assistant_message(record.assistant_message_id)
            self._cancel_chat_record(record, reason="superseded_during_ui_commit")
            return

        worker = ChatWorker(
            self._chat_service,
            submission_owner.user_text,
            instructions=record.ownership.instructions,
            interaction_id=interaction_id,
            provider_entry_gate=self._provider_entry_gate,
            provider_entry_admission=record.ownership.admission,
            activation_id=record.ownership.activation_id,
            provider_start_authorized=lambda owned=record.ownership: (
                self._chat_provider_start_authorized(owned)
            ),
            model_capacity=record.ownership.capacity,
        )
        record.worker = worker
        self._chat_worker = worker
        self._assistant_message_id = record.assistant_message_id
        self._connect_chat_worker(record)
        self._admit_or_wait(record)
        self._refresh_chat_panel_state()

    def show_capacity_rejection(self, reason):
        from app.models.model_capacity import CAPACITY, CapacityReason
        self.last_capacity_rejection = reason
        if reason is CapacityReason.EXPIRED:
            message = ("モデル容量情報の確認期限が切れたため、新規送信を停止しています。"
                       "管理されたアプリ更新を適用してください。保存・履歴閲覧・復旧・停止・終了は利用できます。")
        elif reason is CapacityReason.CLOCK:
            message = "OSの時刻を確認・補正し、容量情報を再確認してください。入力は保持しています。"
        else:
            message = f"新規送信を受け付けられません（{getattr(reason, 'value', 'invalid_content')}）。入力は保持しています。"
        self.statusBar().showMessage(f"{message} 確認日 {CAPACITY.checked_at}／期限 {CAPACITY.expires_at}／{CAPACITY.revision}（アプリ 0.1.0）")
        self._capacity_recheck.show()

    def reconfirm_model_capacity(self):
        from app.models.model_capacity import CAPACITY, CAPACITY_CLOCK, CapacityRejected
        try:
            clock = getattr(self._chat_service, "capacity_clock", CAPACITY_CLOCK)
            clock.reconfirm(CAPACITY, model=getattr(self._chat_service, "model_name", CAPACITY.model))
            if hasattr(self._chat_service, "validate_capacity"):
                self._chat_service.validate_capacity(CAPACITY)
        except CapacityRejected as exc:
            self.show_capacity_rejection(exc.reason)
            return
        self._capacity_recheck.hide()
        self.statusBar().showMessage("容量情報と時刻を再確認しました。明示的な送信で再開してください。")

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
            if self._owns_current_ui(record):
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
        if self._owns_current_ui(record):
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
        # Provisional deltas are display-only. Speech receives canonical final.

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
        if not self._owns_current_ui(record):
            return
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
            self.chat_panel.add_message(record.ownership.display_name, reply)
        else:
            self.chat_panel.finish_assistant_message(record.assistant_message_id, reply)
            if not self._owns_current_ui(record):
                self._try_reclaim_chat_record(record)
                return
            self._record_first_ui_display_timing(record, reply)
        if not self._owns_current_ui(record):
            self._try_reclaim_chat_record(record)
            return
        assistant_reply_completed_at = self._record_ui_complete_timing(record, timing)
        self._record_assistant_reply_complete_timing(record, assistant_reply_completed_at)
        if not self._owns_current_ui(record):
            self._try_reclaim_chat_record(record)
            return
        if self._speech_pipeline is not None:
            interaction_status = self._speech_pipeline.interaction_status(interaction_id)
            if not self._owns_current_ui(record):
                self._try_reclaim_chat_record(record)
                return
            if interaction_status is None or not self._speech_request_authorized(record):
                if interaction_status is not None:
                    self._speech_pipeline.invalidate_unauthorized_speech()
                self._speech_pipeline.complete_text_only_interaction(
                    interaction_id,
                    reason="voice_disabled_or_unavailable",
                    user_submitted_at=record.request_started_at,
                )
            else:
                self._speech_pipeline.feed_delta(interaction_id, reply)
                if not self._owns_current_ui(record) or not self._speech_request_authorized(record):
                    self._try_reclaim_chat_record(record)
                    return
                self._speech_pipeline.finish_interaction(interaction_id, reply)
        if not self._owns_current_ui(record):
            self._try_reclaim_chat_record(record)
            return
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
            self.chat_panel.add_message(record.ownership.display_name, message)
        else:
            self.chat_panel.fail_assistant_message(record.assistant_message_id, message)
            if not self._owns_current_ui(record):
                self._try_reclaim_chat_record(record)
                return
            self._record_first_ui_display_timing(record, message)
        if not self._owns_current_ui(record):
            self._try_reclaim_chat_record(record)
            return
        self._record_ui_complete_timing(record, timing)
        if self._speech_pipeline is not None:
            self._speech_pipeline.abort_interaction(record.interaction_id)
        if not self._owns_current_ui(record):
            self._try_reclaim_chat_record(record)
            return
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
            owns_ui = self._owns_current_ui(record)
        if self._speech_pipeline is not None:
            self._speech_pipeline.cancel_interaction(interaction_id)
            owns_ui = owns_ui and self._owns_current_ui(record)
        if owns_ui and self._owns_current_ui(record):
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
        owned_current = self._owns_current_ui(record)
        record.execution_handle = handle
        record.runner_completed = True
        record.start_state = _ChatStartState.COMPLETE
        self._try_reclaim_chat_record(record)
        self._start_newest_waiting_chat()
        if owned_current:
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
        cancel_speech: bool = True,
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
        if cancel_speech and self._speech_pipeline is not None:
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
            self._chat_request_registry.release(record.ownership)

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
        self._chat_interaction_ownership = record.ownership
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
            self._owns_current_ui(record)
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
            and self._chat_activation is record.ownership.activation
            and self._chat_request_registry.is_authoritative(record.ownership)
            and not self._is_closing
        )

    def _chat_provider_start_authorized(
        self,
        ownership: ActivationOwnedChatRequest,
    ) -> bool:
        """Revalidate exact request authority immediately before provider entry."""

        if self._activation_coordinator.shutdown_started:
            self._close_chat_provider_admission()
            return False
        service_accepts = getattr(self._chat_service, "accepts_new_requests", True)
        return (
            not self._provider_admission_closed
            and self._accepts_new_interactions
            and not self._is_closing
            and service_accepts is not False
            and self._chat_activation is ownership.activation
            and self._chat_request_registry.is_authoritative(ownership)
        )

    def _speech_activation_authorized(self, activation: ActivationAttempt) -> bool:
        """Keep window-owned speech behind the same committed Chat binding."""

        return (
            self._chat_activation is activation
            and self._activation_coordinator.current is activation
            and self._activation_coordinator.can_start_speech(activation)
            and not self._is_closing
        )

    def _speech_request_authorized(self, record: _ChatInteractionRecord) -> bool:
        """Require the registered reply owner and exact live voice authority."""

        return bool(
            self._owns_current_ui(record)
            and self._chat_request_registry.is_authoritative(record.ownership)
            and self.speech_available
        )

    def _refresh_chat_panel_state(self) -> None:
        current = self._current_chat_record()
        response_active = (
            self._owns_current_ui(current)
            and current is not None
            and not current.result_collected
            and current.logical_terminal is None
        )
        self.chat_panel.set_submitting(response_active)
        startup = getattr(self, "persistent_startup", None)
        self.chat_panel.set_accepting_messages(self.accepts_new_interactions
                                               and (self.persistence_product is None
                                                    or self.persistence_product.editor._settlement is None)
                                               and (startup is None or startup.sending_ready))
        available = stopping = False
        if self._chat_stop_admitted:
            if self.persistence_product is not None:
                accepted = self.persistence_product.admission.current_accepted(self._chat_activation)
                if accepted is not None:
                    stopping = accepted.stop_cause is StopCause.USER_CANCELLED
                    available = (accepted.stop_cause is None and not accepted.interrupted
                                 and self.persistence_product.binding.is_current(accepted.binding))
            else:
                available = response_active or self._current_speech_stoppable(self._chat_interaction_ownership)
                stopping = bool(self._owns_current_ui(current) and current.cancel_reason == "user_cancelled"
                                and not current.runner_completed)
                request, speech = self._chat_interaction_ownership, self._speech_pipeline
                if request is not None and speech is not None and request.activation is self._chat_activation:
                    stopping = stopping or speech.cancellation_pending_for(request)
        self.chat_panel.set_stop_state(available=available and not stopping, stopping=stopping)

    def _current_speech_stoppable(self, request) -> bool:
        speech = self._speech_pipeline
        return bool(request is not None and speech is not None
                    and request.activation is self._chat_activation
                    and speech.owns_interaction(request.request_id, request)
                    and speech.interaction_status(request.request_id) is SpeechInteractionStatus.ACTIVE)

    def _begin_speech_interaction(self, record: _ChatInteractionRecord) -> bool:
        interaction_id = record.interaction_id
        if not self._owns_current_ui(record):
            return False
        if not self._speech_request_authorized(record):
            if self._speech_pipeline is None:
                return True
            previous_id = self._speech_pipeline.current_interaction_id
            if previous_id is not None:
                self._speech_pipeline.cancel_interaction(previous_id)
            return self._owns_current_ui(record)
        voice = record.ownership.activation.plan.voice_profile
        if voice is None:  # pragma: no cover - exact authority invariant
            return self._owns_current_ui(record)
        reference_audio = voice.neutral.reference_audio
        if not reference_audio.is_absolute():
            reference_audio = Path(__file__).resolve().parents[1] / reference_audio
        self._speech_pipeline.begin_interaction(
            interaction_id,
            chat_request=record.ownership,
            reference_audio=reference_audio,
            settings=voice.neutral.effective_settings(),
            user_submitted_at=record.request_started_at,
        )
        # A readiness loss or rejection at the frozen backend boundary must not
        # cancel a still-authoritative Chat reply.
        return self._owns_current_ui(record)

    def _on_speech_failed(self, failure: SpeechFailure) -> None:
        record = self._chat_records.get(failure.interaction_id)
        if record is not None:
            record.speech_failure = failure
        if (
            not self._current_interaction_has_authority(failure.interaction_id)
            or self._current_chat_was_cancelled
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
            not self._current_interaction_has_authority(interaction_id)
            or self._current_chat_was_cancelled
        ):
            return

    def _current_interaction_has_authority(self, interaction_id: str) -> bool:
        ownership = self._chat_interaction_ownership
        return (
            ownership is not None
            and ownership.request_id == interaction_id
            and self._chat_interaction_id == interaction_id
            and self._chat_activation is ownership.activation
            and ownership.activation_id == ownership.activation.activation_id
            and self._activation_coordinator.has_authority(ownership.activation)
            and not self._is_closing
        )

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
