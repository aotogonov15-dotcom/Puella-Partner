"""Identity-safe Qt wrapper for one WAV playback attempt at a time."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from time import perf_counter
from typing import Callable
from uuid import uuid4
import sys
import weakref

from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
import shiboken6

from app.services.pcm_playback import PcmPlayback, make_pcm_playback
from app.services.quiescence import QuiescenceTracker, tracks_quiescence


DEFAULT_START_WATCHDOG_MS = 10_000
DEFAULT_PROGRESS_WATCHDOG_MS = 10_000


@dataclass(frozen=True)
class PlaybackStarted:
    playback_id: str
    path: Path


@dataclass(frozen=True)
class PlaybackTerminal:
    playback_id: str
    path: Path
    outcome: str
    message: str | None = None
    completed_at: float | None = None


@dataclass(frozen=True)
class PlaybackReleased:
    playback_id: str
    path: Path


@dataclass(frozen=True)
class PlaybackReleaseFailed:
    playback_id: str
    path: Path
    message: str


class _AttemptLifecycle(Enum):
    ACCEPTED = "accepted"
    WAITING = "waiting"
    ACTIVE = "active"
    RELEASE_PENDING = "release_pending"
    RETIRED = "retired"
    FINISHED = "finished"


@dataclass
class _Attempt:
    playback_id: str
    path: Path
    operation_generation: int
    start_authorized: Callable[[], bool] | None = field(default=None, repr=False)
    backend: QMediaPlayer | PcmPlayback | None = None
    start_watchdog: QTimer | None = None
    progress_watchdog: QTimer | None = None
    lifecycle: _AttemptLifecycle = _AttemptLifecycle.ACCEPTED
    started: bool = False
    terminal_outcome: str | None = None
    terminal_message: str | None = None
    playback_completed_at: float | None = None
    terminal_notified: bool = False
    released: bool = False
    release_notified: bool = False
    release_failure_emitted: bool = False
    destruction_requested: bool = False
    last_position: int = 0


@dataclass
class _PlayOperation:
    attempt: _Attempt
    result: bool | None = None

    @property
    def path(self) -> Path:
        return self.attempt.path

    @property
    def playback_id(self) -> str:
        return self.attempt.playback_id

    @property
    def generation(self) -> int:
        return self.attempt.operation_generation


@dataclass(frozen=True)
class _StopOperation:
    generation: int | None = None
    attempt: _Attempt | None = None


@dataclass(frozen=True)
class _CancelUnstartedOperation:
    operation: _PlayOperation


@dataclass(frozen=True)
class _TerminalOperation:
    attempt: _Attempt


@dataclass(frozen=True)
class _RetryReleaseOperation:
    playback_id: str


_Operation = (
    _PlayOperation
    | _StopOperation
    | _CancelUnstartedOperation
    | _TerminalOperation
    | _RetryReleaseOperation
)


class AudioPlayer(QObject):
    """Play one WAV with attempt identity; it deliberately owns no FIFO queue."""

    # Compatibility signals for the Phase 1 full-response MainWindow path.
    playback_failed = Signal(object, str)
    playback_started = Signal(object)

    playback_attempt_started = Signal(object)
    playback_terminal = Signal(object)
    source_released = Signal(object)
    source_release_failed = Signal(object)
    quiescence_changed = Signal()

    def __init__(
        self,
        *,
        media_player: QMediaPlayer | None = None,
        media_player_factory: Callable[[], QMediaPlayer | PcmPlayback] | None = None,
        backend_destroyed_connector: (
            Callable[[QMediaPlayer | PcmPlayback, Callable[..., None]], None] | None
        ) = None,
        audio_output: QAudioOutput | None = None,
        start_watchdog_ms: int = DEFAULT_START_WATCHDOG_MS,
        progress_watchdog_ms: int = DEFAULT_PROGRESS_WATCHDOG_MS,
        timer: Callable[[], float] = perf_counter,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if media_player is not None and media_player_factory is not None:
            raise ValueError("provide media_player or media_player_factory, not both")
        self._audio_output = audio_output or QAudioOutput(self)
        self._provided_backend = media_player
        self._provided_backend_used = False
        self._media_player_factory = media_player_factory
        self._backend_destroyed_connector = backend_destroyed_connector
        self._start_watchdog_ms = max(1, start_watchdog_ms)
        self._progress_watchdog_ms = max(1, progress_watchdog_ms)
        self._timer = timer
        self._current: _Attempt | None = None
        self._release_pending: dict[str, _Attempt] = {}
        self._retired: dict[str, _Attempt] = {}
        self._waiting_play: _PlayOperation | None = None
        self._in_flight_play: _PlayOperation | None = None
        self._operations: deque[_Operation] = deque()
        self._operating = False
        self._operation_generation = 0
        self._stop_generation = 0
        self._accepts_new_playback = True
        self._quiescence = QuiescenceTracker(
            self.is_quiescent,
            self.quiescence_changed,
        )
        self._factory_initialized = True

    @property
    def current_playback_id(self) -> str | None:
        return self._current.playback_id if self._current is not None else None

    @property
    def accepts_new_playback(self) -> bool:
        return self._accepts_new_playback

    def has_pending_release(self) -> bool:
        """Whether a source detach/destruction responsibility remains."""

        return bool(self._release_pending or self._retired)

    def has_retryable_release(self) -> bool:
        """Whether a failed detach needs another explicit release attempt."""

        return bool(self._release_pending)

    def owns_playback_responsibility(self, playback_id: str) -> bool:
        """Whether an exact attempt still owns a physical backend/source."""

        candidates = (
            self._current,
            self._release_pending.get(playback_id),
            self._retired.get(playback_id),
        )
        return any(
            attempt is not None
            and attempt.playback_id == playback_id
            and attempt.backend is not None
            and not attempt.released
            for attempt in candidates
        )

    def is_quiescent(self) -> bool:
        """Whether every accepted playback and physical source is settled."""

        tracker = getattr(self, "_quiescence", None)
        return (
            (tracker is None or not tracker.activity_in_progress)
            and self._current is None
            and self._waiting_play is None
            and self._in_flight_play is None
            and not self._operations
            and not self._operating
            and not self._release_pending
            and not self._retired
        )

    def close_admission(self) -> None:
        """Close new playback admission without publishing callbacks."""

        self._accepts_new_playback = False

    @tracks_quiescence
    def shutdown(self) -> None:
        """Close playback admission and stop all already accepted attempts."""

        self.close_admission()
        self.stop()

    @tracks_quiescence
    def play(
        self,
        path: Path | str,
        *,
        playback_id: str | None = None,
        start_authorized: Callable[[], bool] | None = None,
    ) -> bool:
        if not self._accepts_new_playback:
            return False
        self._operation_generation += 1
        attempt = _Attempt(
            path=Path(path).expanduser().resolve(strict=False),
            playback_id=playback_id or uuid4().hex,
            operation_generation=self._operation_generation,
            start_authorized=start_authorized,
        )
        operation = _PlayOperation(attempt)
        self._operations.append(operation)
        self._drain_operations()
        # A reentrant call is accepted into the serialized operation queue.
        return True if operation.result is None else operation.result

    @tracks_quiescence
    def stop(self, *, playback_id: str | None = None) -> None:
        if playback_id is None:
            self._operation_generation += 1
            generation: int | None = self._operation_generation
            self._stop_generation = generation
            target_attempt = None
        else:
            generation = None
            current = self._current
            in_flight = self._in_flight_play
            target_attempt = None
            for candidate in (
                current,
                in_flight.attempt if in_flight is not None else None,
            ):
                if (
                    candidate is not None
                    and candidate.playback_id == playback_id
                    and candidate.terminal_outcome is None
                ):
                    target_attempt = candidate
                    break
            if target_attempt is not None:
                # Invalidate this exact attempt before a synchronous backend
                # callback can return to another playback side effect.
                self._decide_terminal(
                    target_attempt,
                    "cancelled",
                    "playback_stopped",
                )
        cancelled = self._take_unstarted_before(
            generation,
            playback_id=playback_id,
        )
        for operation in cancelled:
            operation.result = False
            self._decide_unstarted_terminal(
                operation.attempt,
                "cancelled",
                "playback_stopped_before_start",
            )

        # Stop is a barrier: run it before any surviving post-stop work, then
        # notify every invalidated attempt through the serialized operation
        # drain.  All queue mutation is complete before signals can re-enter.
        prefix: list[_Operation] = []
        if playback_id is None:
            prefix.append(_StopOperation(generation=generation))
        elif target_attempt is not None:
            prefix.append(_StopOperation(attempt=target_attempt))
        prefix.extend(
            _CancelUnstartedOperation(operation)
            for operation in cancelled
        )
        self._operations.extendleft(reversed(prefix))
        self._drain_operations()

    @tracks_quiescence
    def retry_release(self, playback_id: str) -> bool:
        attempt = self._release_pending.get(playback_id)
        if attempt is None:
            return False
        self._operations.append(_RetryReleaseOperation(playback_id))
        self._drain_operations()
        return attempt.released

    @tracks_quiescence
    def retry_pending_releases(self) -> bool:
        """Retry all owner-held source releases without exposing its registry."""

        playback_ids = tuple(self._release_pending)
        for playback_id in playback_ids:
            self._operations.append(_RetryReleaseOperation(playback_id))
        self._drain_operations()
        return not self.has_pending_release()

    def _drain_operations(self) -> None:
        if self._operating:
            return
        self._operating = True
        try:
            while self._operations:
                if self._waiting_play is not None:
                    break
                operation = self._operations.popleft()
                if isinstance(operation, _PlayOperation):
                    self._in_flight_play = operation
                    try:
                        self._execute_play(operation)
                    finally:
                        if self._in_flight_play is operation:
                            self._in_flight_play = None
                elif isinstance(operation, _StopOperation):
                    self._execute_stop(operation)
                elif isinstance(operation, _CancelUnstartedOperation):
                    self._emit_attempt_notifications(operation.operation.attempt)
                elif isinstance(operation, _TerminalOperation):
                    self._execute_terminal(operation)
                else:
                    self._execute_retry_release(operation)
        finally:
            self._operating = False

    def _execute_play(self, operation: _PlayOperation) -> None:
        attempt = operation.attempt
        if attempt.terminal_outcome is not None:
            operation.result = False
            self._emit_attempt_notifications(attempt)
            return
        if (
            not self._start_is_authorized(attempt)
            or not self._attempt_is_admissible(attempt)
        ):
            self._finish_unstarted(
                attempt,
                "cancelled",
                "playback_not_authorized",
            )
            operation.result = False
            return
        if not operation.path.is_file():
            self._finish_unstarted(
                attempt,
                "failed",
                "再生する音声ファイルが見つかりません。",
            )
            operation.result = False
            return

        if self._release_pending:
            attempt.lifecycle = _AttemptLifecycle.WAITING
            self._waiting_play = operation
            if not self._release_all_pending() and self._waiting_play is operation:
                self._waiting_play = None
                self._finish_unstarted(
                    attempt,
                    "failed",
                    "前の音声sourceを解放できないため再生を開始できません。",
                )
                operation.result = False
            return

        if self._retired:
            attempt.lifecycle = _AttemptLifecycle.WAITING
            self._waiting_play = operation
            return

        if self._current is not None:
            previous = self._current
            self._current = None
            attempt.lifecycle = _AttemptLifecycle.WAITING
            self._waiting_play = operation
            self._set_terminal(previous, "cancelled", "playback_replaced")
            self._stop_backend(previous)
            self._release(previous)
            if (
                previous.playback_id in self._release_pending
                and self._waiting_play is operation
            ):
                self._waiting_play = None
                self._finish_unstarted(
                    attempt,
                    "failed",
                    "前の音声sourceを解放できないため再生を開始できません。",
                )
                operation.result = False
            return

        try:
            backend = self._new_backend(operation.path)
        except Exception as exc:
            self._finish_unstarted(
                attempt,
                "failed",
                str(exc) or "音声backendを作成できませんでした。",
            )
            operation.result = False
            return

        start_watchdog = self._make_watchdog()
        progress_watchdog = self._make_watchdog()
        attempt.backend = backend
        attempt.start_watchdog = start_watchdog
        attempt.progress_watchdog = progress_watchdog
        attempt.lifecycle = _AttemptLifecycle.ACTIVE
        self._current = attempt
        start_watchdog.timeout.connect(
            lambda owned=attempt: self._request_terminal(
                owned,
                "failed",
                "音声再生の開始がtimeoutしました。",
            )
        )
        progress_watchdog.timeout.connect(
            lambda owned=attempt: self._request_terminal(
                owned,
                "failed",
                "音声再生の進行がtimeoutしました。",
            )
        )

        try:
            self._connect_backend(attempt)
            # A synchronous factory callback can target this accepted attempt
            # before it reaches _current.  Adopt the created backend so its
            # physical release remains owned, but cross no playback boundary
            # after that callback has cancelled or superseded the attempt.
            if not self._attempt_can_start(attempt):
                operation.result = False
                return
            backend.setAudioOutput(self._audio_output)
            if not self._attempt_can_start(attempt):
                operation.result = False
                return
            backend.setSource(QUrl.fromLocalFile(str(operation.path)))
            if not self._attempt_can_start(attempt):
                operation.result = False
                return
            backend.play()
            # play() is the audible-entry boundary.  Reentrant work accepted
            # from inside the backend call is serialized after this attempt;
            # only a stop/terminal that already invalidated the current
            # attempt can change its result here.
            if not self._attempt_is_current(attempt):
                operation.result = False
                return
            if not attempt.started:
                start_watchdog.start(self._start_watchdog_ms)
            if operation.generation != self._operation_generation:
                operation.result = True
                return
        except Exception as exc:
            self._decide_terminal(
                attempt,
                "failed",
                str(exc) or "音声の再生に失敗しました。",
            )
            self._execute_terminal(_TerminalOperation(attempt))
            operation.result = False
            return

        # A newer command may have been accepted synchronously, but it cannot
        # mutate this attempt until this operation returns to the drain loop.
        operation.result = attempt.terminal_outcome is None

    def _execute_stop(self, operation: _StopOperation) -> None:
        if operation.attempt is not None:
            attempt = operation.attempt
            if attempt is not self._current:
                return
        else:
            attempt = self._current
            generation = operation.generation
            if (
                attempt is None
                or generation is None
                or attempt.operation_generation >= generation
            ):
                return
        self._current = None
        self._set_terminal(attempt, "cancelled", "playback_stopped")
        self._stop_backend(attempt)
        self._release(attempt)

    def _execute_terminal(self, operation: _TerminalOperation) -> None:
        attempt = operation.attempt
        if attempt is self._current:
            self._current = None
        self._emit_terminal_once(attempt)
        self._stop_backend(attempt)
        self._release(attempt)

    def _execute_retry_release(self, operation: _RetryReleaseOperation) -> None:
        attempt = self._release_pending.get(operation.playback_id)
        if attempt is not None:
            self._release(attempt)

    @tracks_quiescence
    def _request_terminal(
        self,
        attempt: _Attempt,
        outcome: str,
        message: str | None = None,
    ) -> None:
        if attempt.terminal_outcome is not None:
            return
        completed_at = self._timer() if outcome == "completed" else None
        if not self._decide_terminal(
            attempt,
            outcome,
            message,
            completed_at=completed_at,
        ):
            return
        self._operations.append(_TerminalOperation(attempt))
        self._drain_operations()

    def _set_terminal(
        self,
        attempt: _Attempt,
        outcome: str,
        message: str | None,
    ) -> None:
        self._decide_terminal(attempt, outcome, message)
        self._emit_terminal_once(attempt)

    def _decide_terminal(
        self,
        attempt: _Attempt,
        outcome: str,
        message: str | None,
        *,
        completed_at: float | None = None,
    ) -> bool:
        if attempt.terminal_outcome is not None:
            return False
        attempt.terminal_outcome = outcome
        attempt.terminal_message = message
        attempt.playback_completed_at = completed_at
        if attempt.start_watchdog is not None:
            attempt.start_watchdog.stop()
        if attempt.progress_watchdog is not None:
            attempt.progress_watchdog.stop()
        return True

    def _decide_unstarted_terminal(
        self,
        attempt: _Attempt,
        outcome: str,
        message: str | None,
    ) -> None:
        self._decide_terminal(attempt, outcome, message)
        if attempt.backend is None and not attempt.released:
            attempt.released = True
            attempt.lifecycle = _AttemptLifecycle.FINISHED

    def _finish_unstarted(
        self,
        attempt: _Attempt,
        outcome: str,
        message: str | None,
    ) -> None:
        self._decide_unstarted_terminal(attempt, outcome, message)
        self._emit_attempt_notifications(attempt)

    def _emit_attempt_notifications(self, attempt: _Attempt) -> None:
        self._emit_terminal_once(attempt)
        self._emit_release_once(attempt)

    def _emit_terminal_once(self, attempt: _Attempt) -> None:
        outcome = attempt.terminal_outcome
        if outcome is None or attempt.terminal_notified:
            return
        attempt.terminal_notified = True
        terminal = PlaybackTerminal(
            attempt.playback_id,
            attempt.path,
            outcome,
            attempt.terminal_message,
            attempt.playback_completed_at,
        )
        self.playback_terminal.emit(terminal)
        if outcome == "failed":
            self.playback_failed.emit(
                attempt.path,
                attempt.terminal_message or "音声の再生に失敗しました。",
            )

    def _connect_backend(self, attempt: _Attempt) -> None:
        backend = attempt.backend
        if backend is None:
            raise RuntimeError("playback backend is not assigned")
        backend.errorOccurred.connect(
            lambda _error, message, owned=attempt: self._request_terminal(
                owned,
                "failed",
                message.strip() or "音声の再生に失敗しました。",
            )
        )
        backend.playbackStateChanged.connect(
            lambda state, owned=attempt: self._on_state_changed(owned, state)
        )
        backend.mediaStatusChanged.connect(
            lambda status, owned=attempt: self._on_media_status_changed(owned, status)
        )
        backend.positionChanged.connect(
            lambda position, owned=attempt: self._on_position_changed(owned, position)
        )
        if isinstance(backend, PcmPlayback):
            backend.outputIdle.connect(
                lambda _at, owned=attempt: self._on_pcm_output_idle(owned)
            )
        owner = weakref.ref(self)
        destroyed_callback = (
            lambda *_args, owned=attempt, owner_ref=owner: (
                AudioPlayer._dispatch_backend_destroyed(owner_ref, owned)
            )
        )
        if self._backend_destroyed_connector is None:
            backend.destroyed.connect(destroyed_callback)
        else:
            self._backend_destroyed_connector(backend, destroyed_callback)

    @tracks_quiescence
    def _on_state_changed(
        self,
        attempt: _Attempt,
        state: QMediaPlayer.PlaybackState,
    ) -> None:
        if not self._attempt_is_current(attempt):
            return
        authorized = self._start_is_authorized(attempt)
        # Authorization is callback-capable.  It may synchronously stop,
        # release, shut down, or replace this attempt.  Publish no started
        # state or watchdog until the exact attempt is revalidated afterward.
        if not authorized:
            if self._attempt_is_current(attempt):
                self._request_terminal(
                    attempt,
                    "cancelled",
                    "playback_not_authorized",
                )
            return
        if attempt.started or state != QMediaPlayer.PlaybackState.PlayingState:
            return
        if not self._attempt_can_publish_started(attempt):
            if self._attempt_is_current(attempt):
                self._request_terminal(
                    attempt,
                    "cancelled",
                    "playback_not_authorized",
                )
            return
        attempt.started = True
        if attempt.start_watchdog is not None:
            attempt.start_watchdog.stop()
        attempt.last_position = 0
        if attempt.progress_watchdog is not None:
            attempt.progress_watchdog.start(self._progress_watchdog_ms)
        event = PlaybackStarted(attempt.playback_id, attempt.path)
        self.playback_attempt_started.emit(event)
        if self._attempt_is_current(attempt):
            self.playback_started.emit(attempt.path)

    def _attempt_can_publish_started(self, attempt: _Attempt) -> bool:
        return (
            self._attempt_is_startable(attempt)
            and attempt.lifecycle is _AttemptLifecycle.ACTIVE
            and attempt.backend is not None
            and not attempt.released
            and not attempt.destruction_requested
            and not attempt.started
        )

    @tracks_quiescence
    def _on_position_changed(self, attempt: _Attempt, position: int) -> None:
        if (
            not self._attempt_is_current(attempt)
            or not attempt.started
            or position <= attempt.last_position
        ):
            return
        attempt.last_position = position
        if attempt.progress_watchdog is not None:
            attempt.progress_watchdog.start(self._progress_watchdog_ms)

    def _on_pcm_output_idle(self, attempt: _Attempt) -> None:
        if self._attempt_is_current(attempt) and attempt.progress_watchdog is not None:
            # The PCM backend has verified full progress and now owns settle.
            attempt.progress_watchdog.stop()

    @tracks_quiescence
    def _on_media_status_changed(
        self,
        attempt: _Attempt,
        status: QMediaPlayer.MediaStatus,
    ) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._request_terminal(attempt, "completed")
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._request_terminal(attempt, "failed", "音声mediaが無効です。")

    def _stop_backend(self, attempt: _Attempt) -> None:
        backend = attempt.backend
        if backend is None:
            return
        try:
            backend.stop()
        except Exception:
            # Logical terminal was fixed before invoking the backend.
            pass

    def _release(self, attempt: _Attempt) -> bool:
        if attempt.released:
            self._emit_release_once(attempt)
            return True
        if attempt.destruction_requested:
            return False
        backend = attempt.backend
        if backend is None:
            attempt.released = True
            attempt.lifecycle = _AttemptLifecycle.FINISHED
            self._emit_release_once(attempt)
            return True
        try:
            backend.setSource(QUrl())
            backend.setAudioOutput(None)
        except Exception as exc:
            attempt.lifecycle = _AttemptLifecycle.RELEASE_PENDING
            self._release_pending[attempt.playback_id] = attempt
            self._emit_release_failure(attempt, exc)
            return False

        self._release_pending.pop(attempt.playback_id, None)
        attempt.destruction_requested = True
        attempt.lifecycle = _AttemptLifecycle.RETIRED
        self._retired[attempt.playback_id] = attempt
        try:
            backend.deleteLater()
        except Exception as exc:
            attempt.destruction_requested = False
            attempt.lifecycle = _AttemptLifecycle.RELEASE_PENDING
            self._retired.pop(attempt.playback_id, None)
            self._release_pending[attempt.playback_id] = attempt
            self._emit_release_failure(attempt, exc)
            return False
        return attempt.released

    def _emit_release_failure(self, attempt: _Attempt, error: Exception) -> None:
        if attempt.release_failure_emitted:
            return
        attempt.release_failure_emitted = True
        self.source_release_failed.emit(
            PlaybackReleaseFailed(
                attempt.playback_id,
                attempt.path,
                str(error) or "音声sourceを解放できませんでした。",
            )
        )

    def _emit_release_once(self, attempt: _Attempt) -> None:
        if not attempt.released or attempt.release_notified:
            return
        attempt.release_notified = True
        self.source_released.emit(PlaybackReleased(attempt.playback_id, attempt.path))

    @tracks_quiescence
    def _on_backend_destroyed(self, attempt: _Attempt) -> None:
        if attempt.released or self._retired.get(attempt.playback_id) is not attempt:
            return
        self._retired.pop(attempt.playback_id, None)
        self._release_pending.pop(attempt.playback_id, None)
        attempt.released = True
        attempt.lifecycle = _AttemptLifecycle.FINISHED
        if attempt.start_watchdog is not None:
            attempt.start_watchdog.deleteLater()
        if attempt.progress_watchdog is not None:
            attempt.progress_watchdog.deleteLater()
        self._emit_release_once(attempt)

        waiting = self._waiting_play
        if waiting is not None:
            self._waiting_play = None
            if waiting.generation != self._operation_generation:
                waiting.result = False
                self._decide_unstarted_terminal(
                    waiting.attempt,
                    "cancelled",
                    "playback_superseded",
                )
                self._emit_attempt_notifications(waiting.attempt)
            else:
                self._operations.appendleft(waiting)
        self._drain_operations()

    @staticmethod
    def _dispatch_backend_destroyed(
        owner_ref: weakref.ReferenceType[AudioPlayer],
        attempt: _Attempt,
    ) -> None:
        owner = owner_ref()
        if owner is None or not shiboken6.isValid(owner):
            return
        owner._on_backend_destroyed(attempt)

    def _release_all_pending(self) -> bool:
        for attempt in tuple(self._release_pending.values()):
            self._release(attempt)
        return not self._release_pending

    def _attempt_is_current(self, attempt: _Attempt) -> bool:
        return (
            attempt is self._current
            and attempt.terminal_outcome is None
            and attempt.operation_generation > self._stop_generation
        )

    def unplayed_pcm(self, playback_id: str) -> tuple[int, int] | None:
        """Observe the exact live attempt without altering playback or settle."""
        attempt = self._current
        if (attempt is None or attempt.playback_id != playback_id or not attempt.started
                or not self._attempt_is_current(attempt) or not isinstance(attempt.backend, PcmPlayback)):
            return None
        return attempt.backend.unplayed_progress()

    def _attempt_can_start(self, attempt: _Attempt) -> bool:
        if not self._attempt_is_startable(attempt):
            self._request_terminal(
                attempt,
                "cancelled",
                "playback_not_authorized",
            )
            return False

        # Authorization is an application callback and may synchronously
        # close admission, stop this attempt, or accept a newer playback.
        # Re-read exact authoritative state after it returns and before the
        # caller crosses the next backend boundary (especially play()).
        if (
            self._start_is_authorized(attempt)
            and self._attempt_is_startable(attempt)
        ):
            return True
        self._request_terminal(
            attempt,
            "cancelled",
            "playback_not_authorized",
        )
        return False

    def _attempt_is_startable(self, attempt: _Attempt) -> bool:
        return self._attempt_is_current(attempt) and self._attempt_is_admissible(
            attempt
        )

    def _attempt_is_admissible(self, attempt: _Attempt) -> bool:
        return (
            self._accepts_new_playback
            and attempt.terminal_outcome is None
            and attempt.operation_generation > self._stop_generation
            and attempt.operation_generation == self._operation_generation
        )

    @staticmethod
    def _start_is_authorized(attempt: _Attempt) -> bool:
        authorize = attempt.start_authorized
        if authorize is None:
            return True
        try:
            return bool(authorize())
        except Exception:
            return False

    def _take_unstarted_before(
        self,
        generation: int | None,
        *,
        playback_id: str | None = None,
    ) -> list[_PlayOperation]:
        cancelled: list[_PlayOperation] = []
        waiting = self._waiting_play
        if (
            waiting is not None
            and (generation is None or waiting.generation < generation)
            and (
                playback_id is None
                or waiting.playback_id == playback_id
            )
        ):
            self._waiting_play = None
            cancelled.append(waiting)

        retained: deque[_Operation] = deque()
        while self._operations:
            operation = self._operations.popleft()
            if (
                isinstance(operation, _PlayOperation)
                and (generation is None or operation.generation < generation)
                and (
                    playback_id is None
                    or operation.playback_id == playback_id
                )
            ):
                cancelled.append(operation)
            else:
                retained.append(operation)
        self._operations = retained
        return cancelled

    def _new_backend(self, path: Path) -> QMediaPlayer | PcmPlayback:
        if self._provided_backend is not None and not self._provided_backend_used:
            self._provided_backend_used = True
            backend = self._provided_backend
        elif self._media_player_factory is not None:
            backend = self._media_player_factory()
        else:
            pcm = (make_pcm_playback(path, self._audio_output, self)
                   if sys.platform == "win32" else None)
            backend = pcm if pcm is not None else QMediaPlayer(self)
        return backend

    def _make_watchdog(self) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        return timer
