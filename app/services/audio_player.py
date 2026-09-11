"""Identity-safe Qt wrapper for one WAV playback attempt at a time."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable
from uuid import uuid4
import weakref

from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
import shiboken6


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
    backend: QMediaPlayer | None = None
    start_watchdog: QTimer | None = None
    progress_watchdog: QTimer | None = None
    lifecycle: _AttemptLifecycle = _AttemptLifecycle.ACCEPTED
    started: bool = False
    terminal_outcome: str | None = None
    terminal_message: str | None = None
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
    generation: int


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

    def __init__(
        self,
        *,
        media_player: QMediaPlayer | None = None,
        media_player_factory: Callable[[], QMediaPlayer] | None = None,
        backend_destroyed_connector: (
            Callable[[QMediaPlayer, Callable[..., None]], None] | None
        ) = None,
        audio_output: QAudioOutput | None = None,
        start_watchdog_ms: int = DEFAULT_START_WATCHDOG_MS,
        progress_watchdog_ms: int = DEFAULT_PROGRESS_WATCHDOG_MS,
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
        self._current: _Attempt | None = None
        self._release_pending: dict[str, _Attempt] = {}
        self._retired: dict[str, _Attempt] = {}
        self._waiting_play: _PlayOperation | None = None
        self._operations: deque[_Operation] = deque()
        self._operating = False
        self._operation_generation = 0
        self._stop_generation = 0

    @property
    def current_playback_id(self) -> str | None:
        return self._current.playback_id if self._current is not None else None

    def play(self, path: Path | str, *, playback_id: str | None = None) -> bool:
        self._operation_generation += 1
        attempt = _Attempt(
            path=Path(path).expanduser().resolve(strict=False),
            playback_id=playback_id or uuid4().hex,
            operation_generation=self._operation_generation,
        )
        operation = _PlayOperation(attempt)
        self._operations.append(operation)
        self._drain_operations()
        # A reentrant call is accepted into the serialized operation queue.
        return True if operation.result is None else operation.result

    def stop(self) -> None:
        self._operation_generation += 1
        generation = self._operation_generation
        self._stop_generation = generation
        cancelled = self._take_unstarted_before(generation)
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
        prefix: list[_Operation] = [_StopOperation(generation)]
        prefix.extend(
            _CancelUnstartedOperation(operation)
            for operation in cancelled
        )
        self._operations.extendleft(reversed(prefix))
        self._drain_operations()

    def retry_release(self, playback_id: str) -> bool:
        attempt = self._release_pending.get(playback_id)
        if attempt is None:
            return False
        self._operations.append(_RetryReleaseOperation(playback_id))
        self._drain_operations()
        return attempt.released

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
                    self._execute_play(operation)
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
            backend = self._new_backend()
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
            backend.setAudioOutput(self._audio_output)
            if not self._attempt_is_current(attempt):
                operation.result = False
                return
            backend.setSource(QUrl.fromLocalFile(str(operation.path)))
            if not self._attempt_is_current(attempt):
                operation.result = False
                return
            backend.play()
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
        attempt = self._current
        if (
            attempt is None
            or attempt.operation_generation >= operation.generation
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

    def _request_terminal(
        self,
        attempt: _Attempt,
        outcome: str,
        message: str | None = None,
    ) -> None:
        if not self._decide_terminal(attempt, outcome, message):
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
    ) -> bool:
        if attempt.terminal_outcome is not None:
            return False
        attempt.terminal_outcome = outcome
        attempt.terminal_message = message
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

    def _on_state_changed(
        self,
        attempt: _Attempt,
        state: QMediaPlayer.PlaybackState,
    ) -> None:
        if (
            not self._attempt_is_current(attempt)
            or attempt.started
            or state != QMediaPlayer.PlaybackState.PlayingState
        ):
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

    def _take_unstarted_before(self, generation: int) -> list[_PlayOperation]:
        cancelled: list[_PlayOperation] = []
        waiting = self._waiting_play
        if waiting is not None and waiting.generation < generation:
            self._waiting_play = None
            cancelled.append(waiting)

        retained: deque[_Operation] = deque()
        while self._operations:
            operation = self._operations.popleft()
            if (
                isinstance(operation, _PlayOperation)
                and operation.generation < generation
            ):
                cancelled.append(operation)
            else:
                retained.append(operation)
        self._operations = retained
        return cancelled

    def _new_backend(self) -> QMediaPlayer:
        if self._provided_backend is not None and not self._provided_backend_used:
            self._provided_backend_used = True
            backend = self._provided_backend
        elif self._media_player_factory is not None:
            backend = self._media_player_factory()
        else:
            backend = QMediaPlayer(self)
        return backend

    def _make_watchdog(self) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        return timer
