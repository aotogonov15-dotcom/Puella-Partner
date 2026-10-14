"""Event-driven application shutdown composition for GUI-owned resources."""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum
import logging

from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main_window import MainWindow
from app.services.assistant_speech_pipeline import AssistantSpeechPipeline
from app.services.audio_playback_queue import AudioPlaybackQueue
from app.services.audio_player import AudioPlayer
from app.services.character_activation_orchestrator import (
    CharacterActivationOrchestrator,
)
from app.services.character_session_manager import CharacterSessionManager
from app.services.tts_service import TtsService
from app.services.persistence_shutdown import PersistenceShutdownParticipant


logger = logging.getLogger(__name__)

DEFAULT_BLOCKED_DIAGNOSTIC_MS = 35_000
INITIAL_SHUTDOWN_RETRY_MS = 50
MAX_SHUTDOWN_RETRY_MS = 1_000

_ScheduleSoon = Callable[[Callable[[], None]], None]
_ScheduleLater = Callable[[int, Callable[[], None]], None]


class AppCloseState(str, Enum):
    """Monotonic shutdown states, except for recoverable BLOCKED work."""

    RUNNING = "running"
    DRAINING = "draining"
    BLOCKED = "blocked"
    QUIESCENT = "quiescent"
    QUIT_REQUESTED = "quit_requested"


class AppShutdownState(str, Enum):
    """Product-facing, monotonic application shutdown lifecycle."""

    RUNNING = "running"
    SHUTTING_DOWN = "shutting_down"
    SAFE_TO_EXIT = "safe_to_exit"


_ALLOWED_TRANSITIONS: dict[AppCloseState, frozenset[AppCloseState]] = {
    AppCloseState.RUNNING: frozenset({AppCloseState.DRAINING}),
    AppCloseState.DRAINING: frozenset(
        {AppCloseState.BLOCKED, AppCloseState.QUIESCENT}
    ),
    AppCloseState.BLOCKED: frozenset(
        {AppCloseState.DRAINING, AppCloseState.QUIESCENT}
    ),
    AppCloseState.QUIESCENT: frozenset(
        {
            AppCloseState.DRAINING,
            AppCloseState.BLOCKED,
            AppCloseState.QUIT_REQUESTED,
        }
    ),
    AppCloseState.QUIT_REQUESTED: frozenset(),
}


class AppCloseCoordinator(QObject):
    """Compose owner shutdown surfaces into one safe, exactly-once quit."""

    state_changed = Signal(object)
    blocking_owners_changed = Signal(object)

    def __init__(
        self,
        app: QApplication,
        window: MainWindow,
        *,
        pipeline: AssistantSpeechPipeline | None = None,
        playback_queue: AudioPlaybackQueue | None = None,
        audio_player: AudioPlayer,
        tts_service: TtsService,
        persistence: PersistenceShutdownParticipant | None = None,
        finalize_qt: Callable[[Callable[[], bool]], bool] | None = None,
        blocked_diagnostic_ms: int = DEFAULT_BLOCKED_DIAGNOSTIC_MS,
        schedule_soon: _ScheduleSoon | None = None,
        schedule_later: _ScheduleLater | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent if parent is not None else app)
        self._app = app
        self._window = window
        self._pipeline = pipeline
        self._playback_queue = playback_queue
        self._audio_player = audio_player
        self._tts_service = tts_service
        self._persistence = persistence
        if finalize_qt is not None and persistence is None:
            raise ValueError("Qt finalization requires the persistence final barrier")
        self._finalize_qt = finalize_qt
        if persistence is not None:
            persistence.validate_runtime(pipeline)
        self._persistence_progress_in_progress = False
        self._last_persistence_observation = None
        self._queued_persistence_generation = None
        self._quit_committing = False
        self._provisional_close_failed = False
        self._final_close_authorized = False
        self._final_window_closed = False
        self._app_quit_invoked = False
        self._factory_failure_complete = None
        self._blocked_diagnostic_ms = max(1, blocked_diagnostic_ms)
        # Default drives use this QObject context. Opt-in product disposal runs
        # on the app context, outside the native control receiver being deleted.
        self._schedule_soon_callback = schedule_soon or self._qt_schedule_soon
        self._schedule_later_callback = schedule_later or self._qt_schedule_later

        self._state = AppCloseState.RUNNING
        self._activation_orchestrator: CharacterActivationOrchestrator | None = None
        self._activation_cleanup_in_progress = False
        self._blocking_owners: tuple[str, ...] = ()
        self._initializing_shutdown = False
        self._reevaluation_scheduled = False
        self._reevaluating = False
        self._progress_in_flight = False
        self._reevaluation_deferred = False
        self._registry_close_in_progress = False
        self._quit_scheduled = False
        self._quit_requested = False
        self._diagnostic_scheduled = False
        self._diagnostic_deadline_reached = False
        self._retry_scheduled = False
        self._retry_delay_ms = INITIAL_SHUTDOWN_RETRY_MS
        self._shutdown_errors: dict[str, str] = {}
        self._observation_errors: dict[str, str] = {}
        self._registry_close_error: str | None = None
        self._about_to_quit_observed = False
        self._unexpected_about_to_quit = False

        # Close the pipeline and playback gates before MainWindow enters product
        # shutdown. Its product coordinator closes TTS before invoking the
        # callback-capable Chat provider closer.
        admission_steps: list[Callable[[], None]] = []
        if pipeline is not None:
            admission_steps.append(pipeline.close_admission)
        if playback_queue is not None:
            admission_steps.append(playback_queue.close_admission)
        admission_steps.append(audio_player.close_admission)
        admission_steps.append(window.close_admission)
        admission_steps.append(tts_service.close_admission)
        self._admission_steps = tuple(admission_steps)

        # MainWindow registers this TTS closer before its Chat provider closer.
        # Registering it here too is idempotent and retains integration with
        # windows that do not own that registration.
        product_coordinator = getattr(window, "activation_coordinator", None)
        if product_coordinator is not None:
            product_coordinator.register_shutdown_admission_closer(
                tts_service.close_admission
            )

        shutdown_steps: list[tuple[str, str, Callable[[], object]]] = [
            ("chat_admission", "chat", window.begin_shutdown),
        ]
        if persistence is not None:
            shutdown_steps.insert(0, ("persistence", "persistence", persistence.begin_shutdown))
        if pipeline is not None:
            shutdown_steps.append(("pipeline", "pipeline", pipeline.shutdown))
        shutdown_steps.append(
            ("chat_stop", "chat", window.stop_all_chat_workers)
        )
        if playback_queue is not None:
            shutdown_steps.append(("queue", "queue", playback_queue.shutdown))
        shutdown_steps.extend(
            (
                ("player", "player", audio_player.shutdown),
                ("tts", "tts", tts_service.shutdown),
            )
        )
        self._shutdown_steps = tuple(shutdown_steps)
        self._step_owners = {
            step_name: owner_name
            for step_name, owner_name, _callback in self._shutdown_steps
        }

        self._connect_completion_notifications()
        window.close_requested.connect(self.request_close)

    def _qt_schedule_soon(self, callback: Callable[[], None]) -> None:
        self._qt_schedule(0, callback)

    def _qt_schedule_later(self, delay_ms: int, callback: Callable[[], None]) -> None:
        self._qt_schedule(delay_ms, callback)

    def _qt_schedule(self, delay_ms: int, callback: Callable[[], None]) -> None:
        # Product finalization disposes this native receiver, including on a
        # successful first drive. Its dispatch context must survive that frame
        # and any caller return loss; the Python custody stays in the product root.
        if self._finalize_qt is None:
            QTimer.singleShot(delay_ms, self, callback)
            return
        # PySide's QObject-bound callable path does not retain its Python owner.
        # A plain Python trampoline keeps the exact method/owner alive and calls
        # its Python observations safely after native control disposal.
        def dispatch(owned_callback=callback):
            owned_callback()
        QTimer.singleShot(delay_ms, self._app, dispatch)

    @property
    def state(self) -> AppCloseState:
        return self._state

    @property
    def is_closing(self) -> bool:
        return self._state is not AppCloseState.RUNNING

    @property
    def shutdown_state(self) -> AppShutdownState:
        if self._state is AppCloseState.RUNNING:
            return AppShutdownState.RUNNING
        if self._state is AppCloseState.QUIT_REQUESTED:
            return AppShutdownState.SAFE_TO_EXIT
        return AppShutdownState.SHUTTING_DOWN

    def bind_activation_orchestrator(
        self,
        orchestrator: CharacterActivationOrchestrator,
        *,
        session_manager: CharacterSessionManager | None = None,
    ) -> None:
        """Install the C-C5 authority before application shutdown can start."""

        if self.is_closing or self._activation_orchestrator is not None:
            raise RuntimeError("activation shutdown authority is already fixed")
        if (
            isinstance(orchestrator, CharacterActivationOrchestrator)
            and session_manager is None
        ):
            raise ValueError("exact Session progress notification is required")
        self._activation_orchestrator = orchestrator
        orchestrator.stage_changed.connect(self._on_owner_notification)
        if session_manager is not None:
            session_manager.session_event.connect(self._on_owner_notification)
            session_manager.current_session_changed.connect(
                self._on_owner_notification
            )
        # C-C5 deliberately keeps Session/Runtime ownership. Observe public
        # completion signals, then ask only its authoritative completion fact.
        runtime_retired = getattr(self._tts_service, "runtime_retired", None)
        if runtime_retired is not None:
            runtime_retired.connect(self._on_owner_notification)

    @property
    def blocking_owners(self) -> tuple[str, ...]:
        return self._blocking_owners

    @property
    def quit_requested(self) -> bool:
        return self._quit_requested

    @property
    def about_to_quit_observed(self) -> bool:
        return self._about_to_quit_observed

    @property
    def unexpected_about_to_quit(self) -> bool:
        return self._unexpected_about_to_quit

    @Slot()
    def request_close(self) -> None:
        """Begin shutdown once, or use a later request to retry failed steps."""

        if self._initializing_shutdown:
            return
        if self._state is AppCloseState.QUIT_REQUESTED:
            return
        if self._state is not AppCloseState.RUNNING:
            if self._progress_in_flight:
                # An active reevaluation will read the authoritative result.
                # Maintenance/retry frames need one later reevaluation.
                if not self._reevaluating:
                    self._reevaluation_deferred = True
                return
            self._progress_in_flight = True
            try:
                self._retry_shutdown_maintenance()
                self._retry_failed_shutdown_steps()
            finally:
                self._progress_in_flight = False
                self._reevaluation_deferred = False
                self.schedule_reevaluation()
            return

        self._initializing_shutdown = True
        try:
            # Compose the app latch with the existing Product and TTS start
            # authorities. These mutations are bounded and callback-free;
            # admission notifications and shutdown closers run after G is
            # released.
            product_coordinator = getattr(self._window, "activation_coordinator", None)
            gate = getattr(product_coordinator, "speech_start_gate", None)
            latch_product = getattr(product_coordinator, "latch_shutdown", None)
            latch_tts = getattr(self._tts_service, "latch_admission_closed", None)
            if gate is not None:
                with gate.lock:
                    gate.shutdown()
                    if (
                        isinstance(self._pipeline, AssistantSpeechPipeline)
                        and self._pipeline._product_start_gate in (None, gate)
                    ):
                        self._pipeline._close_admission_unlocked()
                    if callable(latch_product):
                        latch_product()
                    if callable(latch_tts):
                        latch_tts()
                    self._state = AppCloseState.DRAINING
            else:
                if callable(latch_product):
                    latch_product()
                if callable(latch_tts):
                    latch_tts()
                self._state = AppCloseState.DRAINING
            if self._persistence is not None:
                self._invoke_shutdown_step("persistence_latch", self._persistence.latch_shutdown)
            for close_admission in self._admission_steps:
                close_admission()
            self.state_changed.emit(AppCloseState.DRAINING)
            self._render_status()
            for step_name, _owner_name, callback in self._shutdown_steps:
                self._invoke_shutdown_step(step_name, callback)
        finally:
            self._initializing_shutdown = False

        # The explicit post-initialization pass subsumes every synchronous
        # notification observed while stop requests were being issued.
        self._reevaluation_deferred = False
        self._schedule_blocked_diagnostic()
        self.schedule_reevaluation()

    @Slot()
    def schedule_reevaluation(self) -> None:
        """Coalesce owner notifications and always re-read current predicates."""

        if self._state in {AppCloseState.RUNNING, AppCloseState.QUIT_REQUESTED}:
            return
        if (self._registry_close_in_progress or self._activation_cleanup_in_progress
                or self._persistence_progress_in_progress):
            # Both progress drives can synchronously publish notifications.
            # The current reevaluation reads their result, so feeding those
            # notifications back would create a zero-tick retry loop.
            return
        if self._initializing_shutdown or self._progress_in_flight:
            self._reevaluation_deferred = True
            return
        if self._reevaluation_scheduled:
            return
        self._reevaluation_scheduled = True
        self._schedule_soon_callback(self._run_scheduled_reevaluation)

    @Slot()
    def on_about_to_quit(self) -> None:
        """Observe teardown only; normal asynchronous cleanup starts earlier."""

        self._about_to_quit_observed = True
        if self._state is AppCloseState.QUIT_REQUESTED and self._final_ready():
            return
        self._unexpected_about_to_quit = True
        logger.error(
            "QApplication is quitting before the app-close barrier completed; "
            "state=%s blockers=%s",
            self._state.value,
            self._blocking_owners,
        )

    def _connect_completion_notifications(self) -> None:
        notifications = (
            (self._window, "chat_quiescence_changed"),
            (self._pipeline, "quiescence_changed"),
            (self._playback_queue, "quiescence_changed"),
            (self._audio_player, "quiescence_changed"),
            (self._audio_player, "source_release_failed"),
            (self._tts_service, "quiescence_changed"),
            (self._persistence, "progress_changed"),
        )
        for owner, signal_name in notifications:
            if owner is None:
                continue
            signal = getattr(owner, signal_name, None)
            if signal is None:
                continue
            signal.connect(self._on_owner_notification)

    def _on_owner_notification(self, *_args: object) -> None:
        self.schedule_reevaluation()

    def _invoke_shutdown_step(
        self,
        step_name: str,
        callback: Callable[[], object],
    ) -> None:
        try:
            callback()
        except Exception as exc:
            if step_name.startswith("persistence"):
                self._shutdown_errors[step_name] = "persistence shutdown failed"
                logger.error("Persistence shutdown step failed")
            else:
                self._shutdown_errors[step_name] = str(exc) or type(exc).__name__
                logger.exception("Application shutdown step failed: %s", step_name)
        else:
            self._shutdown_errors.pop(step_name, None)

    def _retry_failed_shutdown_steps(self) -> None:
        if not self._shutdown_errors:
            return
        callbacks = {
            step_name: callback
            for step_name, _owner_name, callback in self._shutdown_steps
        }
        self._step_owners["persistence_latch"] = "persistence"
        if self._persistence is not None:
            callbacks["persistence_latch"] = self._persistence.latch_shutdown
        for step_name in tuple(self._shutdown_errors):
            callback = callbacks.get(step_name)
            if callback is not None:
                self._invoke_shutdown_step(step_name, callback)

    def _retry_shutdown_maintenance(self) -> None:
        """Ask the TTS owner to re-drive retained shutdown responsibilities."""

        try:
            self._tts_service.retry_shutdown_maintenance()
        except Exception as exc:
            self._shutdown_errors["tts_maintenance"] = (
                str(exc) or type(exc).__name__
            )
            self._step_owners["tts_maintenance"] = "tts"
            logger.exception("TTS shutdown maintenance retry failed")
        else:
            self._shutdown_errors.pop("tts_maintenance", None)

    def _schedule_blocked_diagnostic(self) -> None:
        if self._diagnostic_scheduled:
            return
        self._diagnostic_scheduled = True
        self._schedule_later_callback(
            self._blocked_diagnostic_ms,
            self._on_blocked_diagnostic_timeout,
        )

    def _on_blocked_diagnostic_timeout(self) -> None:
        self._diagnostic_scheduled = False
        if self._state in {
            AppCloseState.RUNNING,
            AppCloseState.QUIT_REQUESTED,
        }:
            return
        self._diagnostic_deadline_reached = True
        self.schedule_reevaluation()

    def _run_scheduled_reevaluation(self) -> None:
        self._reevaluation_scheduled = False
        if self._state in {AppCloseState.RUNNING, AppCloseState.QUIT_REQUESTED}:
            return
        if self._initializing_shutdown or self._progress_in_flight:
            self._reevaluation_deferred = True
            return

        self._progress_in_flight = True
        self._reevaluating = True
        try:
            self._reevaluate()
        finally:
            self._reevaluating = False
            self._progress_in_flight = False
            if self._reevaluation_deferred:
                self._reevaluation_deferred = False
                self.schedule_reevaluation()
            self._schedule_retry_if_needed()

    def _schedule_retry_if_needed(self) -> None:
        if self._state is AppCloseState.QUIT_REQUESTED:
            self._retry_scheduled = False
            self._retry_delay_ms = INITIAL_SHUTDOWN_RETRY_MS
            return
        if self._retry_scheduled or not self._retry_needed():
            if not self._retry_scheduled:
                self._retry_delay_ms = INITIAL_SHUTDOWN_RETRY_MS
            return
        self._retry_scheduled = True
        self._schedule_later_callback(
            self._retry_delay_ms,
            self._run_scheduled_retry,
        )

    def _retry_needed(self) -> bool:
        if self._state in {AppCloseState.RUNNING, AppCloseState.QUIT_REQUESTED}:
            return False
        owner_needs = tuple(
            self._owner_retry_needed(owner, name)
            for owner, name in (
                (self._activation_orchestrator, "shutdown_cleanup_retry_needed"),
                (self._audio_player, "has_retryable_release"),
                (self._tts_service, "shutdown_maintenance_retry_needed"),
            )
        )
        return bool(
            any(owner_needs)
            or self._shutdown_errors
            or self._observation_errors
            or self._registry_close_error
            or self._provisional_close_failed
        )

    def _owner_retry_needed(self, owner: object | None, name: str) -> bool:
        if owner is None:
            return False
        try:
            value = getattr(owner, name, False)
            result = bool(value() if callable(value) else value)
        except Exception as exc:
            self._observation_errors[name] = str(exc) or type(exc).__name__
            logger.exception("Application retry predicate failed: %s", name)
            return True
        self._observation_errors.pop(name, None)
        return result

    def _run_scheduled_retry(self) -> None:
        self._retry_scheduled = False
        if self._state in {AppCloseState.RUNNING, AppCloseState.QUIT_REQUESTED}:
            self._retry_delay_ms = INITIAL_SHUTDOWN_RETRY_MS
            return
        if self._progress_in_flight:
            # The timer has fired; the outer frame will queue an evaluation,
            # which restores a delayed retry if obligations still remain.
            self._reevaluation_deferred = True
            return
        self._progress_in_flight = True
        try:
            errors_before = len(self._shutdown_errors)
            obligations_before = getattr(
                self._activation_orchestrator, "cleanup_obligation_count", None
            )
            if (
                self._owner_retry_needed(
                    self._tts_service, "shutdown_maintenance_retry_needed"
                )
                or "tts_maintenance" in self._shutdown_errors
            ):
                self._retry_shutdown_maintenance()
            self._retry_failed_shutdown_steps()
            if len(self._shutdown_errors) < errors_before or (
                obligations_before is not None
                and getattr(
                    self._activation_orchestrator, "cleanup_obligation_count", None
                ) < obligations_before
            ):
                self._retry_delay_ms = INITIAL_SHUTDOWN_RETRY_MS
            else:
                self._retry_delay_ms = min(
                    MAX_SHUTDOWN_RETRY_MS, self._retry_delay_ms * 2
                )
        finally:
            self._progress_in_flight = False
            self._reevaluation_deferred = False
            self.schedule_reevaluation()

    def _reevaluate(self) -> None:
        self._drive_persistence()
        self._drive_activation_cleanup()
        self._retry_player_pending_releases()
        blockers = self._collect_owner_blockers()
        if blockers:
            self._record_waiting(blockers)
            return

        if not self._registry_closed():
            if not self._registry_can_close():
                self._record_waiting(("registry",))
                return
            try:
                self._registry_close_in_progress = True
                closed = bool(self._tts_service.close_owned_wav_registry())
            except Exception as exc:
                self._registry_close_error = str(exc) or type(exc).__name__
                logger.exception("Owned WAV Registry close failed")
                self._record_waiting(("registry",), hard_blocked=True)
                return
            finally:
                self._registry_close_in_progress = False
            if not closed:
                self._registry_close_error = "close returned false"
                self._record_waiting(("registry",), hard_blocked=True)
                return
            self._registry_close_error = None
        else:
            self._registry_close_error = None

        # Registry close emits a completion notification. Re-read every owner
        # instead of trusting that notification or any earlier snapshot.
        blockers = self._collect_owner_blockers()
        if not self._registry_closed():
            blockers = self._merge_blockers(blockers, ("registry",))
        if blockers:
            self._record_waiting(blockers)
            return

        if self._state is AppCloseState.BLOCKED:
            self._transition(AppCloseState.DRAINING)
        self._set_blocking_owners(())
        self._transition(AppCloseState.QUIESCENT)
        self._schedule_quit()

    def _retry_player_pending_releases(self) -> None:
        has_pending = getattr(self._audio_player, "has_retryable_release", None)
        if not callable(has_pending):
            has_pending = getattr(self._audio_player, "has_pending_release", None)
        retry_pending = getattr(
            self._audio_player,
            "retry_pending_releases",
            None,
        )
        if not callable(has_pending) or not callable(retry_pending):
            return
        try:
            if has_pending():
                retry_pending()
        except Exception as exc:
            self._shutdown_errors["player_release_retry"] = (
                str(exc) or type(exc).__name__
            )
            self._step_owners["player_release_retry"] = "player"
            logger.exception("Pending audio source release retry failed")
        else:
            self._shutdown_errors.pop("player_release_retry", None)

    def _record_waiting(
        self,
        blockers: tuple[str, ...],
        *,
        hard_blocked: bool = False,
    ) -> None:
        self._set_blocking_owners(blockers)
        should_block = (
            hard_blocked
            or self._diagnostic_deadline_reached
            or bool(self._shutdown_errors)
            or bool(self._observation_errors)
            or self._registry_close_error is not None
        )
        target = (
            AppCloseState.BLOCKED if should_block else AppCloseState.DRAINING
        )
        self._transition(target)

    def _drive_activation_cleanup(self) -> None:
        orchestrator = self._activation_orchestrator
        if orchestrator is None or self._activation_cleanup_in_progress:
            return
        self._activation_cleanup_in_progress = True
        try:
            if isinstance(orchestrator, QObject) and not isValid(orchestrator):
                if not orchestrator.shutdown_cleanup_complete:
                    raise RuntimeError("disposed activation owner has outstanding ownership")
            else:
                orchestrator.drive_shutdown_cleanup()
        except Exception as exc:
            self._shutdown_errors["activation_cleanup"] = (
                str(exc) or type(exc).__name__
            )
            self._step_owners["activation_cleanup"] = "activation"
            logger.exception("Exact activation shutdown cleanup drive failed")
        else:
            self._shutdown_errors.pop("activation_cleanup", None)
        finally:
            self._activation_cleanup_in_progress = False

    def _collect_owner_blockers(self) -> tuple[str, ...]:
        blockers: list[str] = []
        activation_checks: tuple[tuple[str, Callable[[], bool]], ...] = ()
        if self._activation_orchestrator is not None:
            activation_checks = (
                (
                    "activation",
                    lambda: self._read_bool(
                        self._activation_orchestrator,
                        "shutdown_cleanup_complete",
                    ),
                ),
            )
        checks: tuple[tuple[str, Callable[[], bool]], ...] = (
            *activation_checks,
            (
                "chat",
                lambda: (
                    self._read_bool(self._window, "is_closing")
                    and not self._read_bool(
                        self._window, "accepts_new_interactions"
                    )
                    and self._read_bool(self._window, "chat_quiescent")
                ),
            ),
            *(
                (
                    (
                        "pipeline",
                        lambda: (
                            not self._read_bool(
                                self._pipeline, "accepts_new_interactions"
                            )
                            and self._read_bool(self._pipeline, "is_quiescent")
                        ),
                    ),
                )
                if self._pipeline is not None
                else ()
            ),
            *(
                (
                    (
                        "queue",
                        lambda: (
                            not self._read_bool(
                                self._playback_queue, "accepts_new_items"
                            )
                            and self._read_bool(
                                self._playback_queue, "is_quiescent"
                            )
                        ),
                    ),
                )
                if self._playback_queue is not None
                else ()
            ),
            (
                "player",
                lambda: (
                    not self._read_bool(
                        self._audio_player, "accepts_new_playback"
                    )
                    and self._read_bool(self._audio_player, "is_quiescent")
                ),
            ),
            (
                "tts",
                lambda: (
                    self._read_bool(self._tts_service, "is_closing")
                    and self._read_bool(self._tts_service, "is_quiescent")
                ),
            ),
        )
        for owner_name, check in checks:
            try:
                ready = bool(check())
            except Exception as exc:
                ready = False
                self._observation_errors[owner_name] = (
                    str(exc) or type(exc).__name__
                )
                logger.exception(
                    "Application shutdown predicate failed: %s", owner_name
                )
            else:
                self._observation_errors.pop(owner_name, None)
            if not ready:
                blockers.append(owner_name)

        for step_name in self._shutdown_errors:
            owner_name = self._step_owners.get(step_name, step_name)
            if owner_name not in blockers:
                blockers.append(owner_name)
        if self._persistence is not None:
            try:
                observation = self._persistence.observe()
                self._last_persistence_observation = observation
                persistence_blockers = observation.blockers
                if not observation.settled and not persistence_blockers:
                    persistence_blockers = ("persistence.unsettled",)
            except Exception:
                self._observation_errors["persistence"] = "persistence observation failed"
                persistence_blockers = ("persistence.observation",)
            else:
                self._observation_errors.pop("persistence", None)
            blockers.extend(persistence_blockers)
        return tuple(blockers)

    def _drive_persistence(self) -> None:
        if self._persistence is None:
            return
        self._persistence_progress_in_progress = True
        try:
            # Final Qt disposal may already have destroyed its timers after
            # all duties settled. Reobserve rather than invoke an idle native
            # driver during finalizer caller-return-loss recovery.
            if isValid(self._persistence):
                self._persistence.drive()
            elif not self._persistence.observe().settled:
                raise RuntimeError("disposed persistence driver has outstanding ownership")
        except Exception:
            self._shutdown_errors["persistence_progress"] = "persistence progress failed"
            self._step_owners["persistence_progress"] = "persistence"
        else:
            self._shutdown_errors.pop("persistence_progress", None)
        finally:
            self._persistence_progress_in_progress = False

    @staticmethod
    def _read_bool(owner: object, attribute_name: str) -> bool:
        value = getattr(owner, attribute_name)
        return bool(value() if callable(value) else value)

    def _registry_can_close(self) -> bool:
        try:
            result = bool(self._tts_service.can_close_owned_wav_registry())
        except Exception as exc:
            self._observation_errors["registry"] = (
                str(exc) or type(exc).__name__
            )
            logger.exception("Owned WAV Registry readiness observation failed")
            return False
        self._observation_errors.pop("registry", None)
        return result

    def _registry_closed(self) -> bool:
        try:
            result = self._read_bool(
                self._tts_service,
                "owned_wav_registry_closed",
            )
        except Exception as exc:
            self._observation_errors["registry"] = (
                str(exc) or type(exc).__name__
            )
            logger.exception("Owned WAV Registry closed-state observation failed")
            return False
        self._observation_errors.pop("registry", None)
        return result

    def _final_ready(self) -> bool:
        if self._initializing_shutdown or self._shutdown_errors:
            return False
        blockers = self._collect_owner_blockers()
        registry_closed = self._registry_closed()
        if self._persistence is not None:
            previous = self._last_persistence_observation
            # A later predicate may reenter and change an earlier owner. Use
            # another full collection and the current generation, not a signal.
            blockers = self._merge_blockers(blockers, self._collect_owner_blockers())
            registry_closed = registry_closed and self._registry_closed()
            try:
                latest = self._persistence.observe()
            except Exception:
                self._observation_errors["persistence"] = "persistence observation failed"
                return False
            if (previous is None or previous != self._last_persistence_observation
                    or latest != self._last_persistence_observation
                    or self._state is AppCloseState.RUNNING):
                return False
        return (
            not blockers
            and not self._observation_errors
            and registry_closed
        )

    def _schedule_quit(self) -> None:
        if self._quit_scheduled or self._quit_requested:
            return
        if self._provisional_close_failed and self._retry_scheduled:
            return  # unrelated progress must not bypass the delayed failure retry
        if self._persistence is not None:
            if not self._final_ready():
                self.schedule_reevaluation()
                return
            self._queued_persistence_generation = self._last_persistence_observation.obligation_generation
        self._quit_scheduled = True
        self._schedule_soon_callback(self._request_quit_if_still_ready)

    def _request_quit_if_still_ready(self) -> None:
        self._quit_scheduled = False
        if self._quit_requested or self._quit_committing:
            return
        if self._persistence is not None:
            self._request_persistence_quit()
            return
        if not self._final_ready():
            blockers = self._collect_owner_blockers()
            if not self._registry_closed():
                blockers = self._merge_blockers(blockers, ("registry",))
            self._record_waiting(blockers or ("unknown",))
            self.schedule_reevaluation()
            return

        # Claim quit before close()/quit(), both of which can synchronously
        # re-enter through Qt callbacks.
        self._quit_requested = True
        self._diagnostic_scheduled = False
        self._retry_scheduled = False
        self._retry_delay_ms = INITIAL_SHUTDOWN_RETRY_MS
        self._transition(AppCloseState.QUIT_REQUESTED)
        try:
            self._window.authorize_final_close()
            self._window.close()
        finally:
            self._app.quit()

    def _request_persistence_quit(self) -> None:
        self._quit_committing = True
        try:
            if (not self._final_ready()
                    or self._last_persistence_observation.obligation_generation
                    != self._queued_persistence_generation):
                self._defer_persistence_quit()
                return
            # Window, state and status callbacks can synchronously publish late
            # evidence. Claim reentry exclusion, then recheck after each frame.
            self._quit_requested = True
            self._transition(AppCloseState.QUIT_REQUESTED)
            if not self._persistence_quit_still_ready():
                self._defer_persistence_quit()
                return
            if not self._final_close_authorized:
                self._window.authorize_final_close()
                self._final_close_authorized = True
            if not self._persistence_quit_still_ready():
                self._defer_persistence_quit()
                return
            if not self._final_window_closed:
                closed = self._window.close()
                if closed is False:
                    raise RuntimeError("final window close declined")
                self._final_window_closed = True
            if not self._persistence_quit_still_ready():
                self._defer_persistence_quit()
                return
            if self._finalize_qt is not None:
                if not self._finalize_qt(self._persistence_quit_still_ready):
                    self._defer_persistence_quit()
                    return
                if not self._persistence_quit_still_ready():
                    self._defer_persistence_quit()
                    return
            self._diagnostic_scheduled = self._retry_scheduled = False
            self._provisional_close_failed = False
            if self._about_to_quit_observed or self._app_quit_invoked:
                return
            if self._factory_failure_complete is not None:
                self._factory_failure_complete()
                return  # factory caller retains the original exception/exit code
            self._app_quit_invoked = True
            self._app.quit()
        except Exception:
            # authorize/close may fail before or after their side effect. Their
            # idempotent window contract permits recovery only while actual
            # QApplication teardown has not begun. Never quit in a finally.
            if not self._about_to_quit_observed and not self._app_quit_invoked:
                self._defer_persistence_quit(schedule=False)
                self._schedule_retry_if_needed()
            logger.error("Provisional application close failed")
        finally:
            self._quit_committing = False

    def _persistence_quit_still_ready(self) -> bool:
        return (self._final_ready() and self._state is AppCloseState.QUIT_REQUESTED
                and self._last_persistence_observation.obligation_generation
                == self._queued_persistence_generation)

    def _defer_persistence_quit(self, *, schedule=True) -> None:
        self._quit_requested = False
        # QUIT_REQUESTED was provisional during callback-capable publication;
        # QApplication.quit has not been called. The optional barrier may revoke
        # it on late evidence without changing the legacy transition contract.
        if self._state is AppCloseState.QUIT_REQUESTED:
            self._state = AppCloseState.QUIESCENT
        blockers = self._collect_owner_blockers()
        if not self._registry_closed():
            blockers = self._merge_blockers(blockers, ("registry",))
        self._record_waiting(blockers or ("persistence.generation",))
        if schedule:
            self.schedule_reevaluation()
        else:
            self._provisional_close_failed = True

    def _transition(self, target: AppCloseState) -> None:
        if target is self._state:
            self._render_status()
            return
        if target not in _ALLOWED_TRANSITIONS[self._state]:
            raise RuntimeError(
                f"invalid app-close transition: {self._state.value} -> "
                f"{target.value}"
            )
        self._state = target
        if isValid(self):
            self.state_changed.emit(target)
        self._render_status()

    def _set_blocking_owners(self, owners: tuple[str, ...]) -> None:
        normalized = self._merge_blockers((), owners)
        if normalized == self._blocking_owners:
            return
        self._blocking_owners = normalized
        if isValid(self):
            self.blocking_owners_changed.emit(normalized)
        self._render_status()

    def _render_status(self) -> None:
        if self._state is AppCloseState.RUNNING:
            return
        try:
            self._window.show_shutdown_status(
                self._state.value,
                self._blocking_owners,
            )
        except Exception:
            # A stale or faulty UX callback must not restart or weaken the
            # already-committed shutdown state.
            logger.exception("Unable to update application shutdown status")

    @staticmethod
    def _merge_blockers(
        first: tuple[str, ...],
        second: tuple[str, ...],
    ) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*first, *second)))
