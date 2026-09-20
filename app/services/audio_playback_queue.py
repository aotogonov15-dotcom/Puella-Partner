"""A small ordered playback service layered above AudioPlayer."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer, Signal

from app.services.audio_player import (
    AudioPlayer,
    PlaybackReleaseFailed,
    PlaybackReleased,
    PlaybackStarted,
    PlaybackTerminal,
)
from app.services.quiescence import QuiescenceTracker, tracks_quiescence
from app.services.speech_playback_ownership import (
    AudioArtifactOwnership,
    PlaybackOwnership,
)


@dataclass(frozen=True)
class PlaybackQueueItem:
    item_id: str
    path: Path
    artifact_ownership: AudioArtifactOwnership | None = field(
        default=None,
        compare=False,
        repr=False,
    )
    _start_authorized: Callable[[], bool] | None = field(
        default=None,
        compare=False,
        repr=False,
    )


@dataclass(frozen=True)
class PlaybackQueueStarted:
    item: PlaybackQueueItem
    playback_id: str
    ownership: PlaybackOwnership | None = None


@dataclass(frozen=True)
class PlaybackQueueTerminal:
    item: PlaybackQueueItem
    playback_id: str | None
    outcome: str
    message: str | None = None
    completed_at: float | None = None
    ownership: PlaybackOwnership | None = None


@dataclass(frozen=True)
class PlaybackQueueReleased:
    item: PlaybackQueueItem
    playback_id: str
    ownership: PlaybackOwnership | None = None


@dataclass(frozen=True)
class _PlaybackFailureBoundary:
    terminal: PlaybackQueueTerminal
    pending: tuple[PlaybackQueueItem, ...]


@dataclass(frozen=True)
class _TargetedCancellation:
    operation_id: int
    current: PlaybackQueueItem | None
    current_playback_id: str | None
    pending: tuple[PlaybackQueueItem, ...]


class AudioPlaybackQueue(QObject):
    """Play WAV items in FIFO order, advancing only after physical release."""

    item_started = Signal(object)
    item_terminal = Signal(object)
    item_released = Signal(object)
    queue_failed = Signal(object)
    quiescence_changed = Signal()

    def __init__(self, player: AudioPlayer, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._player = player
        self._pending: deque[PlaybackQueueItem] = deque()
        self._authorizing: PlaybackQueueItem | None = None
        self._current: PlaybackQueueItem | None = None
        self._current_playback_id: str | None = None
        self._current_ownership: PlaybackOwnership | None = None
        self._current_terminal: PlaybackTerminal | None = None
        self._current_failure: _PlaybackFailureBoundary | None = None
        self._live_item_ids: set[str] = set()
        self._cancellation_generation = 0
        self._pump_scheduled = False
        self._pump_requested = False
        self._clearing = False
        self._accepts_new_items = True
        self._quiescence = QuiescenceTracker(
            self.is_quiescent,
            self.quiescence_changed,
        )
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

    @property
    def accepts_new_items(self) -> bool:
        return self._accepts_new_items

    def is_quiescent(self) -> bool:
        """Whether every queue-owned item, pump, and mutation has settled."""

        tracker = getattr(self, "_quiescence", None)
        return (
            (tracker is None or not tracker.activity_in_progress)
            and self._authorizing is None
            and self._current is None
            and not self._pending
            and not self._live_item_ids
            and self._current_playback_id is None
            and self._current_ownership is None
            and self._current_terminal is None
            and self._current_failure is None
            and not self._pump_scheduled
            and not self._pump_requested
            and not self._clearing
        )

    def close_admission(self) -> None:
        """Close new queue admission without publishing callbacks."""

        self._accepts_new_items = False

    @tracks_quiescence
    def shutdown(self) -> None:
        """Close queue admission and cancel the exact currently owned items."""

        self.close_admission()
        self.clear_and_stop()

    @tracks_quiescence
    def enqueue(
        self,
        path: Path | str,
        *,
        item_id: str | None = None,
        artifact_ownership: AudioArtifactOwnership | None = None,
        start_authorized: Callable[[], bool] | None = None,
    ) -> str:
        if not self._accepts_new_items:
            raise RuntimeError("audio playback queue is shutting down")
        resolved_item_id = item_id or uuid4().hex
        if resolved_item_id in self._live_item_ids:
            raise ValueError(f"item_id is already live: {resolved_item_id}")
        item = PlaybackQueueItem(
            item_id=resolved_item_id,
            path=Path(path).expanduser().resolve(strict=False),
            artifact_ownership=artifact_ownership,
            _start_authorized=start_authorized,
        )
        if (
            artifact_ownership is not None
            and artifact_ownership.output_path != item.path
        ):
            raise ValueError("playback artifact path does not match queue path")
        self._live_item_ids.add(item.item_id)
        self._pending.append(item)
        self._schedule_pump()
        return item.item_id

    @tracks_quiescence
    def clear_pending(self) -> tuple[PlaybackQueueItem, ...]:
        removed = tuple(self._pending)
        self._pending.clear()
        self._retire_items(removed)
        for item in removed:
            self.item_terminal.emit(
                PlaybackQueueTerminal(item, None, "cancelled", "queue_cleared")
            )
        return removed

    @tracks_quiescence
    def clear_and_stop(self) -> None:
        if self._clearing:
            return
        self._clearing = True
        authorizing = self._authorizing
        self._authorizing = None
        pending = tuple(self._pending)
        self._pending.clear()
        locally_owned = pending if authorizing is None else (authorizing, *pending)
        self._retire_items(locally_owned)
        try:
            if self._current is not None:
                self._player.stop()
        finally:
            for item in locally_owned:
                self.item_terminal.emit(
                    PlaybackQueueTerminal(item, None, "cancelled", "queue_cleared")
                )
            self._clearing = False
        if self._pump_requested or (self._current is None and self._pending):
            self._pump_requested = False
            self._schedule_pump()

    @tracks_quiescence
    def cancel_items(
        self,
        item_ids: tuple[str, ...],
    ) -> tuple[PlaybackQueueItem, ...]:
        """Cancel only the live queue items named when this operation begins."""

        self._cancellation_generation += 1
        requested = frozenset(dict.fromkeys(item_ids))
        if not requested:
            return ()

        current = self._current
        current_target = (
            current
            if current is not None
            and current.item_id in requested
            and self._current_terminal is None
            else None
        )
        current_playback_id = (
            self._current_playback_id if current_target is not None else None
        )
        authorizing_target = (
            self._authorizing
            if self._authorizing is not None
            and self._authorizing.item_id in requested
            else None
        )
        pending_targets = tuple(
            item for item in self._pending if item.item_id in requested
        )
        operation = _TargetedCancellation(
            self._cancellation_generation,
            current_target,
            current_playback_id,
            pending_targets,
        )
        self._pending = deque(
            item for item in self._pending if item.item_id not in requested
        )
        if authorizing_target is not None:
            self._authorizing = None
        locally_owned = (
            operation.pending
            if authorizing_target is None
            else (authorizing_target, *operation.pending)
        )
        self._retire_items(locally_owned)

        # Every target is fixed before stop() or item_terminal can re-enter.
        if operation.current_playback_id is not None:
            self._player.stop(playback_id=operation.current_playback_id)
        for item in operation.pending:
            self.item_terminal.emit(
                PlaybackQueueTerminal(item, None, "cancelled", "item_cancelled")
            )
        if authorizing_target is not None:
            self.item_terminal.emit(
                PlaybackQueueTerminal(
                    authorizing_target,
                    None,
                    "cancelled",
                    "item_cancelled",
                )
            )
        self._ensure_pump_progress()
        current_items = () if operation.current is None else (operation.current,)
        authorizing_items = (
            () if authorizing_target is None else (authorizing_target,)
        )
        return current_items + authorizing_items + operation.pending

    def _schedule_pump(self) -> None:
        if not self._accepts_new_items:
            return
        if self._clearing:
            self._pump_requested = True
            return
        if self._pump_scheduled:
            return
        self._pump_scheduled = True
        QTimer.singleShot(0, self._pump)

    @tracks_quiescence
    def _pump(self) -> None:
        self._pump_scheduled = False
        if not self._accepts_new_items:
            return
        if self._clearing:
            self._pump_requested = True
            return
        if (
            self._authorizing is not None
            or self._current is not None
            or not self._pending
        ):
            return
        item = self._pending.popleft()
        # Keep the exact item visible to cancel/shutdown while its application
        # authorization callback is allowed to re-enter the queue.
        self._authorizing = item
        authorized = self._item_start_authorized(item)
        if not self._authorizing_item_is_eligible(item) or not authorized:
            self._settle_authorizing_item(item, "playback_not_authorized")
            return
        playback_id = uuid4().hex
        self._authorizing = None
        self._current = item
        self._current_playback_id = playback_id
        self._current_ownership = (
            PlaybackOwnership(item.artifact_ownership, item.item_id, playback_id)
            if item.artifact_ownership is not None
            else None
        )
        self._current_terminal = None
        self._current_failure = None
        accepted = self._player.play(
            item.path,
            playback_id=playback_id,
            start_authorized=(
                lambda owned=item, owned_playback_id=playback_id: (
                    self._player_start_authorized(owned, owned_playback_id)
                )
            ),
        )
        if (
            not accepted
            and self._matches_current(playback_id, item.path)
            and not self._player_owns_responsibility(playback_id)
        ):
            self._settle_unaccepted_current(item, playback_id)

    @tracks_quiescence
    def _on_started(self, event: PlaybackStarted) -> None:
        if not self._matches_current(event.playback_id, event.path):
            return
        self.item_started.emit(
            PlaybackQueueStarted(
                self._current,
                event.playback_id,
                self._current_ownership,
            )
        )

    @tracks_quiescence
    def _on_terminal(self, event: PlaybackTerminal) -> None:
        if not self._matches_current(event.playback_id, event.path):
            return
        if self._current_terminal is None:
            self._current_terminal = event
            if event.outcome == "failed":
                self._notify_current_failure(event)

    @tracks_quiescence
    def _on_released(self, event: PlaybackReleased) -> None:
        if not self._matches_current(event.playback_id, event.path):
            return
        terminal = self._current_terminal
        if terminal is None:
            return
        self.item_released.emit(
            PlaybackQueueReleased(
                self._current,
                event.playback_id,
                self._current_ownership,
            )
        )
        self._finalize_current(terminal)

    @tracks_quiescence
    def _on_release_failed(self, event: PlaybackReleaseFailed) -> None:
        if not self._matches_current(event.playback_id, event.path):
            return
        # A physical release problem cannot rewrite an already-fixed logical
        # result or expand its failure cohort to newer pending work.
        if self._current_terminal is not None:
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
        self._retire_items(pending)
        result = PlaybackQueueTerminal(
            current,
            terminal.playback_id,
            "failed",
            terminal.message,
            ownership=self._current_ownership,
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
        self._live_item_ids.discard(current.item_id)
        self._current = None
        self._current_playback_id = None
        ownership = self._current_ownership
        self._current_ownership = None
        self._current_terminal = None
        self._current_failure = None

        if failure is None:
            self.item_terminal.emit(
                PlaybackQueueTerminal(
                    current,
                    terminal.playback_id,
                    terminal.outcome,
                    terminal.message,
                    terminal.completed_at,
                    ownership,
                )
            )
        self._schedule_pump()

    def _matches_current(self, playback_id: str, path: Path) -> bool:
        return (
            self._current is not None
            and playback_id == self._current_playback_id
            and path == self._current.path
        )

    def _authorizing_item_is_eligible(self, item: PlaybackQueueItem) -> bool:
        return (
            self._accepts_new_items
            and not self._clearing
            and self._authorizing is item
            and item.item_id in self._live_item_ids
        )

    def _current_item_is_eligible(
        self,
        item: PlaybackQueueItem,
        playback_id: str,
    ) -> bool:
        return (
            self._accepts_new_items
            and not self._clearing
            and self._current is item
            and self._current_playback_id == playback_id
            and self._current_terminal is None
            and item.item_id in self._live_item_ids
        )

    def _player_start_authorized(
        self,
        item: PlaybackQueueItem,
        playback_id: str,
    ) -> bool:
        if not self._current_item_is_eligible(item, playback_id):
            return False
        if not self._item_start_authorized(item):
            return False
        return self._current_item_is_eligible(item, playback_id)

    def _settle_authorizing_item(
        self,
        item: PlaybackQueueItem,
        message: str,
    ) -> None:
        if self._authorizing is not item:
            # A callback may already have settled this exact item.  Its stale
            # outer continuation owns no terminal action, but it must preserve
            # progress for any later pending work left without an owner.
            self._ensure_pump_progress()
            return
        self._authorizing = None
        self._retire_items((item,))
        self.item_terminal.emit(
            PlaybackQueueTerminal(item, None, "cancelled", message)
        )
        self._ensure_pump_progress()

    def _ensure_pump_progress(self) -> None:
        if (
            self._accepts_new_items
            and not self._clearing
            and self._authorizing is None
            and self._current is None
            and self._pending
        ):
            self._schedule_pump()

    def _settle_unaccepted_current(
        self,
        item: PlaybackQueueItem,
        playback_id: str,
    ) -> None:
        if not self._matches_current(playback_id, item.path):
            return
        terminal = self._current_terminal
        failure = self._current_failure
        ownership = self._current_ownership
        self._live_item_ids.discard(item.item_id)
        self._current = None
        self._current_playback_id = None
        self._current_ownership = None
        self._current_terminal = None
        self._current_failure = None
        if failure is None:
            self.item_terminal.emit(
                PlaybackQueueTerminal(
                    item,
                    None,
                    terminal.outcome if terminal is not None else "cancelled",
                    (
                        terminal.message
                        if terminal is not None
                        else "playback_not_accepted"
                    ),
                    terminal.completed_at if terminal is not None else None,
                )
            )
        else:
            # Failure was already published at its logical boundary. Complete
            # the queue's release ownership locally because a rejecting player
            # has promised no later physical source callback.
            self.item_released.emit(
                PlaybackQueueReleased(item, playback_id, ownership)
            )
        self._schedule_pump()

    def _player_owns_responsibility(self, playback_id: str) -> bool:
        owns = getattr(self._player, "owns_playback_responsibility", None)
        if owns is None:
            return False
        try:
            return bool(owns(playback_id))
        except Exception:
            return False

    @staticmethod
    def _item_start_authorized(item: PlaybackQueueItem) -> bool:
        authorize = item._start_authorized
        if authorize is None:
            return True
        try:
            return bool(authorize())
        except Exception:
            return False

    def _retire_items(self, items: tuple[PlaybackQueueItem, ...]) -> None:
        for item in items:
            self._live_item_ids.discard(item.item_id)
