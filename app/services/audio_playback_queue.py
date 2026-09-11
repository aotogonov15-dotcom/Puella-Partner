"""A small ordered playback service layered above AudioPlayer."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer, Signal

from app.services.audio_player import (
    AudioPlayer,
    PlaybackReleaseFailed,
    PlaybackReleased,
    PlaybackStarted,
    PlaybackTerminal,
)


@dataclass(frozen=True)
class PlaybackQueueItem:
    item_id: str
    path: Path


@dataclass(frozen=True)
class PlaybackQueueStarted:
    item: PlaybackQueueItem
    playback_id: str


@dataclass(frozen=True)
class PlaybackQueueTerminal:
    item: PlaybackQueueItem
    playback_id: str | None
    outcome: str
    message: str | None = None


@dataclass(frozen=True)
class PlaybackQueueReleased:
    item: PlaybackQueueItem
    playback_id: str


@dataclass(frozen=True)
class _PlaybackFailureBoundary:
    terminal: PlaybackQueueTerminal
    pending: tuple[PlaybackQueueItem, ...]


class AudioPlaybackQueue(QObject):
    """Play WAV items in FIFO order, advancing only after physical release."""

    item_started = Signal(object)
    item_terminal = Signal(object)
    item_released = Signal(object)
    queue_failed = Signal(object)

    def __init__(self, player: AudioPlayer, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._player = player
        self._pending: deque[PlaybackQueueItem] = deque()
        self._current: PlaybackQueueItem | None = None
        self._current_playback_id: str | None = None
        self._current_terminal: PlaybackTerminal | None = None
        self._current_failure: _PlaybackFailureBoundary | None = None
        self._pump_scheduled = False
        self._pump_requested = False
        self._clearing = False
        player.playback_attempt_started.connect(self._on_started)
        player.playback_terminal.connect(self._on_terminal)
        player.source_released.connect(self._on_released)
        player.source_release_failed.connect(self._on_release_failed)

    @property
    def current(self) -> PlaybackQueueItem | None:
        return self._current

    @property
    def pending(self) -> tuple[PlaybackQueueItem, ...]:
        return tuple(self._pending)

    def enqueue(self, path: Path | str, *, item_id: str | None = None) -> str:
        item = PlaybackQueueItem(
            item_id=item_id or uuid4().hex,
            path=Path(path).expanduser().resolve(strict=False),
        )
        self._pending.append(item)
        self._schedule_pump()
        return item.item_id

    def clear_pending(self) -> tuple[PlaybackQueueItem, ...]:
        removed = tuple(self._pending)
        self._pending.clear()
        for item in removed:
            self.item_terminal.emit(
                PlaybackQueueTerminal(item, None, "cancelled", "queue_cleared")
            )
        return removed

    def clear_and_stop(self) -> None:
        if self._clearing:
            return
        self._clearing = True
        pending = tuple(self._pending)
        self._pending.clear()
        try:
            if self._current is not None:
                self._player.stop()
        finally:
            for item in pending:
                self.item_terminal.emit(
                    PlaybackQueueTerminal(item, None, "cancelled", "queue_cleared")
                )
            self._clearing = False
        if self._pump_requested or (self._current is None and self._pending):
            self._pump_requested = False
            self._schedule_pump()

    def _schedule_pump(self) -> None:
        if self._clearing:
            self._pump_requested = True
            return
        if self._pump_scheduled:
            return
        self._pump_scheduled = True
        QTimer.singleShot(0, self._pump)

    def _pump(self) -> None:
        self._pump_scheduled = False
        if self._clearing:
            self._pump_requested = True
            return
        if self._current is not None or not self._pending:
            return
        item = self._pending.popleft()
        playback_id = uuid4().hex
        self._current = item
        self._current_playback_id = playback_id
        self._current_terminal = None
        self._current_failure = None
        self._player.play(item.path, playback_id=playback_id)

    def _on_started(self, event: PlaybackStarted) -> None:
        if not self._matches_current(event.playback_id, event.path):
            return
        self.item_started.emit(PlaybackQueueStarted(self._current, event.playback_id))

    def _on_terminal(self, event: PlaybackTerminal) -> None:
        if not self._matches_current(event.playback_id, event.path):
            return
        if self._current_terminal is None:
            self._current_terminal = event
            if event.outcome == "failed":
                self._notify_current_failure(event)

    def _on_released(self, event: PlaybackReleased) -> None:
        if not self._matches_current(event.playback_id, event.path):
            return
        terminal = self._current_terminal
        if terminal is None:
            return
        self.item_released.emit(
            PlaybackQueueReleased(self._current, event.playback_id)
        )
        self._finalize_current(terminal)

    def _on_release_failed(self, event: PlaybackReleaseFailed) -> None:
        if not self._matches_current(event.playback_id, event.path):
            return
        terminal = PlaybackTerminal(
            event.playback_id,
            event.path,
            "failed",
            event.message,
        )
        self._current_terminal = terminal
        self._notify_current_failure(terminal)

    def _notify_current_failure(self, terminal: PlaybackTerminal) -> None:
        current = self._current
        if current is None or self._current_failure is not None:
            return

        pending = tuple(self._pending)
        self._pending.clear()
        result = PlaybackQueueTerminal(
            current,
            terminal.playback_id,
            "failed",
            terminal.message,
        )
        boundary = _PlaybackFailureBoundary(result, pending)
        # Freeze both the logical result and its cancellation targets before
        # any signal can synchronously enqueue work for a newer interaction.
        self._current_failure = boundary

        self.item_terminal.emit(boundary.terminal)
        for item in boundary.pending:
            self.item_terminal.emit(
                PlaybackQueueTerminal(
                    item,
                    None,
                    "cancelled",
                    "previous_playback_failed",
                )
            )
        self.queue_failed.emit(boundary.terminal)

    def _finalize_current(self, terminal: PlaybackTerminal) -> None:
        current = self._current
        if current is None:
            return
        failure = self._current_failure
        self._current = None
        self._current_playback_id = None
        self._current_terminal = None
        self._current_failure = None

        if failure is None:
            self.item_terminal.emit(
                PlaybackQueueTerminal(
                    current,
                    terminal.playback_id,
                    terminal.outcome,
                    terminal.message,
                )
            )
        self._schedule_pump()

    def _matches_current(self, playback_id: str, path: Path) -> bool:
        return (
            self._current is not None
            and playback_id == self._current_playback_id
            and path == self._current.path
        )
