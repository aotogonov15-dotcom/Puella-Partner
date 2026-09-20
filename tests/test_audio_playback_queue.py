from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QUrl, Signal
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication

from app.services.audio_playback_queue import AudioPlaybackQueue
from app.services.audio_player import AudioPlayer, PlaybackTerminal


class QueueMediaPlayer(QObject):
    errorOccurred = Signal(object, str)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    positionChanged = Signal(int)
    releaseCompleted = Signal()

    def __init__(self, events: list[object] | None = None, name: str = "") -> None:
        super().__init__()
        self.events = events
        self.name = name
        self.release_error: Exception | None = None
        self.auto_release = True
        self.on_set_source: object | None = None
        self.play_calls = 0

    def _record(self, event: object) -> None:
        if self.events is not None:
            self.events.append((self.name, event))

    def setAudioOutput(self, output: object) -> None:
        self._record(("audio_output", output))

    def setSource(self, source: QUrl) -> None:
        self._record(("source", source))
        if source.isEmpty() and self.release_error is not None:
            raise self.release_error
        if not source.isEmpty() and callable(self.on_set_source):
            self.on_set_source()

    def play(self) -> None:
        self.play_calls += 1
        self._record("play")
        self.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PlayingState)

    def stop(self) -> None:
        self._record("stop")
        self.playbackStateChanged.emit(QMediaPlayer.PlaybackState.StoppedState)

    def deleteLater(self) -> None:
        self._record("delete")
        if self.auto_release:
            self.releaseCompleted.emit()


def connect_fake_destroyed(backend: QueueMediaPlayer, callback: object) -> None:
    backend.releaseCompleted.connect(callback)


def make_queue() -> tuple[AudioPlaybackQueue, list[QueueMediaPlayer]]:
    backends: list[QueueMediaPlayer] = []

    def factory() -> QueueMediaPlayer:
        backend = QueueMediaPlayer()
        backends.append(backend)
        return backend

    player = AudioPlayer(
        media_player_factory=factory,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    return AudioPlaybackQueue(player), backends


def process(qapp: QApplication) -> None:
    qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def test_c4_playback_queue_rechecks_authority_before_player_submission(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "stale.wav"
    path.write_bytes(b"wav")
    queue, backends = make_queue()
    authorized = [True]
    terminals = []
    queue.item_terminal.connect(terminals.append)
    queue.enqueue(
        path,
        item_id="stale",
        start_authorized=lambda: authorized[0],
    )

    authorized[0] = False
    process(qapp)

    assert backends == []
    assert [(event.item.item_id, event.outcome) for event in terminals] == [
        ("stale", "cancelled")
    ]
    assert queue.current is None


def test_queue_quiescence_waits_for_release_and_scheduled_pump(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "queued.wav"
    path.write_bytes(b"wav")
    queue, backends = make_queue()
    changes: list[bool] = []
    queue.quiescence_changed.connect(lambda: changes.append(queue.is_quiescent()))

    assert queue.is_quiescent()
    queue.enqueue(path, item_id="queued")
    assert not queue.is_quiescent()
    process(qapp)
    backends[0].release_error = RuntimeError("source busy")
    backends[0].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)

    assert not queue.is_quiescent()
    backends[0].release_error = None
    assert queue._player.retry_release(queue._current_playback_id or "")
    assert not queue.is_quiescent()
    process(qapp)

    assert queue.is_quiescent()
    assert changes[-1] is True


def test_queue_shutdown_closes_admission_and_is_synchronously_observable(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    queue, _backends = make_queue()
    observations: list[bool] = []
    queue.quiescence_changed.connect(lambda: observations.append(queue.is_quiescent()))

    queue.shutdown()

    assert not queue.accepts_new_items
    assert queue.is_quiescent()
    assert not observations  # Already quiescent; the current predicate prevents a miss.
    queue.quiescence_changed.emit()
    queue.quiescence_changed.emit()
    assert observations == [True, True]
    assert queue.is_quiescent()
    with pytest.raises(RuntimeError, match="shutting down"):
        queue.enqueue(tmp_path / "late.wav", item_id="late")


def test_fifo_and_sequential_advancement(qapp: QApplication, tmp_path: Path) -> None:
    paths = [tmp_path / f"{index}.wav" for index in range(3)]
    for path in paths:
        path.write_bytes(b"wav")
    queue, backends = make_queue()
    started: list[str] = []
    terminals = []
    queue.item_started.connect(lambda event: started.append(event.item.item_id))
    queue.item_terminal.connect(terminals.append)
    for index, path in enumerate(paths):
        queue.enqueue(path, item_id=str(index))

    process(qapp)
    assert started == ["0"]
    assert [item.item_id for item in queue.pending] == ["1", "2"]
    backends[0].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    process(qapp)
    assert started == ["0", "1"]
    backends[1].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    process(qapp)
    backends[2].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    process(qapp)
    assert [event.item.item_id for event in terminals] == ["0", "1", "2"]
    assert all(event.outcome == "completed" for event in terminals)


def test_failure_clears_pending_and_stale_terminal_does_not_advance(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    queue, backends = make_queue()
    terminals = []
    failures = []
    queue.item_terminal.connect(terminals.append)
    queue.queue_failed.connect(failures.append)
    queue.enqueue(first, item_id="first")
    queue.enqueue(second, item_id="second")
    process(qapp)
    backends[0].errorOccurred.emit(QMediaPlayer.Error.ResourceError, "broken")
    process(qapp)

    assert [(event.item.item_id, event.outcome) for event in terminals] == [
        ("first", "failed"),
        ("second", "cancelled"),
    ]
    assert len(failures) == 1
    queue._on_terminal(PlaybackTerminal("stale", first.resolve(), "completed"))
    process(qapp)
    assert len(backends) == 1


def test_clear_and_stop_cancels_current_and_pending_once(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    queue, _backends = make_queue()
    terminals = []
    queue.item_terminal.connect(terminals.append)
    queue.enqueue(first, item_id="first")
    queue.enqueue(second, item_id="second")
    process(qapp)
    queue.clear_and_stop()
    process(qapp)

    assert sorted(
        (event.item.item_id, event.outcome) for event in terminals
    ) == [("first", "cancelled"), ("second", "cancelled")]
    assert queue.current is None
    assert queue.pending == ()


def test_clear_pending_does_not_stop_current(qapp: QApplication, tmp_path: Path) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    queue, backends = make_queue()
    terminals = []
    queue.item_terminal.connect(terminals.append)
    queue.enqueue(first, item_id="first")
    queue.enqueue(second, item_id="second")
    process(qapp)

    removed = queue.clear_pending()
    backends[0].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    process(qapp)

    assert [item.item_id for item in removed] == ["second"]
    assert [(event.item.item_id, event.outcome) for event in terminals] == [
        ("second", "cancelled"),
        ("first", "completed"),
    ]
    assert len(backends) == 1


def test_next_item_starts_only_after_previous_source_release(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    events: list[object] = []
    backends: list[QueueMediaPlayer] = []

    def factory() -> QueueMediaPlayer:
        backend = QueueMediaPlayer(events, str(len(backends)))
        backends.append(backend)
        return backend

    player = AudioPlayer(
        media_player_factory=factory,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    queue = AudioPlaybackQueue(player)
    player.source_released.connect(
        lambda event: events.append((event.playback_id, "released"))
    )
    queue.enqueue(first, item_id="first")
    queue.enqueue(second, item_id="second")
    process(qapp)

    backends[0].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    process(qapp)

    release_index = next(
        index for index, event in enumerate(events) if event[1] == "released"
    )
    second_play_index = events.index(("1", "play"))
    assert release_index < second_play_index
    queue.clear_and_stop()
    process(qapp)


def test_release_failure_preserves_completed_result_and_pending_until_retry(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    queue, backends = make_queue()
    terminals = []
    failures = []
    releases = []
    queue.item_terminal.connect(terminals.append)
    queue.queue_failed.connect(failures.append)
    queue.item_released.connect(releases.append)
    queue.enqueue(first, item_id="first")
    queue.enqueue(second, item_id="second")
    process(qapp)
    backends[0].release_error = RuntimeError("source busy")

    backends[0].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    process(qapp)

    assert terminals == []
    assert failures == []
    assert len(backends) == 1
    assert releases == []
    assert queue.current is not None
    assert queue.current.item_id == "first"
    assert [item.item_id for item in queue.pending] == ["second"]

    backends[0].release_error = None
    playback_id = queue._current_playback_id
    assert playback_id is not None
    assert queue._player.retry_release(playback_id)
    assert [event.item.item_id for event in releases] == ["first"]
    process(qapp)
    assert [(event.item.item_id, event.outcome) for event in terminals] == [
        ("first", "completed"),
    ]
    assert len(backends) == 2
    assert queue.current is not None
    assert queue.current.item_id == "second"


def test_end_of_media_timestamp_survives_delayed_release_and_duplicates(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    backends: list[QueueMediaPlayer] = []
    timestamps = iter((110.0, 210.0))

    def factory() -> QueueMediaPlayer:
        backend = QueueMediaPlayer()
        backend.auto_release = False
        backends.append(backend)
        return backend

    player = AudioPlayer(
        media_player_factory=factory,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
        timer=lambda: next(timestamps),
    )
    queue = AudioPlaybackQueue(player)
    terminals = []
    queue.item_terminal.connect(terminals.append)
    queue.enqueue(first, item_id="first")
    queue.enqueue(second, item_id="second")
    process(qapp)

    backends[0].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    backends[0].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    assert terminals == []
    assert queue.current is not None
    assert queue.current.item_id == "first"

    backends[0].releaseCompleted.emit()
    process(qapp)
    assert len(terminals) == 1
    assert terminals[0].item.item_id == "first"
    assert terminals[0].completed_at == pytest.approx(110.0)
    assert queue.current is not None
    assert queue.current.item_id == "second"

    # A stale duplicate from the old backend cannot consume the new attempt's
    # timestamp or complete its queue item.
    backends[0].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    assert len(terminals) == 1
    backends[1].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    backends[1].releaseCompleted.emit()
    process(qapp)
    assert [event.completed_at for event in terminals] == [110.0, 210.0]


def test_cancel_items_is_targeted_idempotent_and_unknown_safe(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    paths = {name: tmp_path / f"{name}.wav" for name in "ABC"}
    for path in paths.values():
        path.write_bytes(b"wav")
    queue, backends = make_queue()
    terminals = []
    queue.item_terminal.connect(terminals.append)
    for name in "ABC":
        queue.enqueue(paths[name], item_id=name)
    process(qapp)

    removed = queue.cancel_items(("B", "B", "unknown"))
    assert [item.item_id for item in removed] == ["B"]
    assert queue.cancel_items(("B", "unknown")) == ()
    assert queue.current is not None
    assert queue.current.item_id == "A"
    assert [item.item_id for item in queue.pending] == ["C"]

    queue.cancel_items(("A", "unknown"))
    process(qapp)
    assert [(event.item.item_id, event.outcome) for event in terminals] == [
        ("B", "cancelled"),
        ("A", "cancelled"),
    ]
    assert len(backends) == 2
    assert queue.current is not None
    assert queue.current.item_id == "C"


def test_failure_targets_are_fixed_before_delayed_release_and_new_work_survives(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    old_current = tmp_path / "old-current.wav"
    old_pending = tmp_path / "old-pending.wav"
    new_pending = tmp_path / "new-pending.wav"
    for path in (old_current, old_pending, new_pending):
        path.write_bytes(b"wav")

    queue, backends = make_queue()
    started: list[str] = []
    terminals = []
    releases = []
    queue.item_started.connect(lambda event: started.append(event.item.item_id))

    def on_terminal(event: object) -> None:
        terminals.append(event)
        if event.item.item_id == "old-current" and event.outcome == "failed":
            queue.enqueue(new_pending, item_id="new-pending")

    queue.item_terminal.connect(on_terminal)
    queue.item_released.connect(releases.append)
    queue.enqueue(old_current, item_id="old-current")
    queue.enqueue(old_pending, item_id="old-pending")
    process(qapp)
    backends[0].auto_release = False

    backends[0].errorOccurred.emit(QMediaPlayer.Error.ResourceError, "broken")

    assert [(event.item.item_id, event.outcome) for event in terminals] == [
        ("old-current", "failed"),
        ("old-pending", "cancelled"),
    ]
    assert terminals[1].message == "previous_playback_failed"
    assert releases == []
    assert queue.current is not None
    assert queue.current.item_id == "old-current"

    process(qapp)
    assert started == ["old-current"]
    assert [item.item_id for item in queue.pending] == ["new-pending"]
    assert len(backends) == 1

    backends[0].releaseCompleted.emit()
    process(qapp)

    assert [event.item.item_id for event in releases] == ["old-current"]
    assert started == ["old-current", "new-pending"]
    assert all(event.item.item_id != "new-pending" for event in terminals)
    assert len(backends) == 2

    # A stale duplicate physical-release callback is identity-isolated.
    backends[0].releaseCompleted.emit()
    backends[1].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    process(qapp)

    assert [event.item.item_id for event in releases] == [
        "old-current",
        "new-pending",
    ]
    assert [(event.item.item_id, event.outcome) for event in terminals] == [
        ("old-current", "failed"),
        ("old-pending", "cancelled"),
        ("new-pending", "completed"),
    ]


def test_clear_and_stop_reentrant_enqueue_does_not_ghost_start_old_items(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    third = tmp_path / "third.wav"
    for path in (first, second, third):
        path.write_bytes(b"wav")
    queue, backends = make_queue()
    terminals = []

    def on_terminal(event: object) -> None:
        terminals.append(event)
        if event.item.item_id == "second":
            queue.enqueue(third, item_id="third")
            qapp.processEvents()

    queue.item_terminal.connect(on_terminal)
    queue.enqueue(first, item_id="first")
    queue.enqueue(second, item_id="second")
    process(qapp)

    queue.clear_and_stop()
    process(qapp)

    assert sorted(
        (event.item.item_id, event.outcome) for event in terminals[:2]
    ) == [("first", "cancelled"), ("second", "cancelled")]
    assert len(backends) == 2
    assert queue.current is not None
    assert queue.current.item_id == "third"
    queue.clear_and_stop()
    process(qapp)


def test_factory_reentrant_targeted_cancel_does_not_start_old_queue_item(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    paths = {name: tmp_path / f"factory-queue-{name}.wav" for name in "ABC"}
    for path in paths.values():
        path.write_bytes(b"wav")

    for _iteration in range(10):
        backends: list[QueueMediaPlayer] = []
        backend_events: list[object] = []
        queue: AudioPlaybackQueue

        def factory() -> QueueMediaPlayer:
            backend = QueueMediaPlayer(backend_events, name=str(len(backends)))
            backends.append(backend)
            if len(backends) == 1:
                assert [item.item_id for item in queue.cancel_items(("A",))] == ["A"]
                assert queue.cancel_items(("unknown",)) == ()
                queue.enqueue(paths["B"], item_id="B")
                queue.enqueue(paths["C"], item_id="C")
            return backend

        player = AudioPlayer(
            media_player_factory=factory,
            audio_output=QObject(),
            backend_destroyed_connector=connect_fake_destroyed,
        )
        queue = AudioPlaybackQueue(player)
        started: list[str] = []
        terminals = []
        releases: list[str] = []
        queue.item_started.connect(lambda event: started.append(event.item.item_id))
        queue.item_terminal.connect(terminals.append)
        queue.item_released.connect(lambda event: releases.append(event.item.item_id))

        queue.enqueue(paths["A"], item_id="A")
        process(qapp)
        process(qapp)

        assert started == ["B"]
        assert [(event.item.item_id, event.outcome) for event in terminals] == [
            ("A", "cancelled"),
        ]
        assert releases == ["A"]
        assert ("0", "play") not in backend_events
        assert backend_events.count(("0", "delete")) == 1
        assert queue.current is not None and queue.current.item_id == "B"
        assert [item.item_id for item in queue.pending] == ["C"]

        backends[1].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
        process(qapp)
        assert started == ["B", "C"]
        backends[2].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
        process(qapp)
        assert [(event.item.item_id, event.outcome) for event in terminals] == [
            ("A", "cancelled"),
            ("B", "completed"),
            ("C", "completed"),
        ]
        assert releases == ["A", "B", "C"]


def test_c4f2_authorization_shutdown_settles_exact_item_without_playback(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "authorization-shutdown.wav"
    path.write_bytes(b"wav")
    queue, backends = make_queue()
    terminals = []
    queue.item_terminal.connect(terminals.append)

    def authorize() -> bool:
        queue.shutdown()
        return True

    queue.enqueue(path, item_id="A", start_authorized=authorize)
    process(qapp)

    assert backends == []
    assert [(event.item.item_id, event.playback_id) for event in terminals] == [
        ("A", None)
    ]
    assert queue._authorizing is None
    assert queue.current is None
    assert queue.is_quiescent()


def test_c4f2_authorization_targeted_cancel_catches_exact_item(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "authorization-cancel.wav"
    path.write_bytes(b"wav")
    queue, backends = make_queue()
    cancelled: list[str] = []

    def authorize() -> bool:
        cancelled.extend(item.item_id for item in queue.cancel_items(("A",)))
        return True

    queue.enqueue(path, item_id="A", start_authorized=authorize)
    process(qapp)

    assert cancelled == ["A"]
    assert backends == []
    assert queue._authorizing is None
    assert queue.current is None
    assert queue.is_quiescent()


def test_c4f3_authorizing_cancel_resumes_later_pending_item(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "authorizing-a.wav"
    second = tmp_path / "pending-b.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    queue, backends = make_queue()
    terminals = []
    queue.item_terminal.connect(terminals.append)

    def cancel_a() -> bool:
        assert [item.item_id for item in queue.cancel_items(("A",))] == ["A"]
        return True

    queue.enqueue(first, item_id="A", start_authorized=cancel_a)
    queue.enqueue(second, item_id="B")
    process(qapp)

    assert [(event.item.item_id, event.outcome) for event in terminals] == [
        ("A", "cancelled")
    ]
    assert len(backends) == 1
    assert backends[0].play_calls == 1
    assert queue.current is not None and queue.current.item_id == "B"
    assert queue.pending == ()


def test_c4f3_authorizing_rejection_resumes_later_pending_item(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "rejected-a.wav"
    second = tmp_path / "pending-b.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    queue, backends = make_queue()
    terminals = []
    queue.item_terminal.connect(terminals.append)

    queue.enqueue(first, item_id="A", start_authorized=lambda: False)
    queue.enqueue(second, item_id="B")
    process(qapp)

    assert [(event.item.item_id, event.outcome) for event in terminals] == [
        ("A", "cancelled")
    ]
    assert len(backends) == 1
    assert queue.current is not None and queue.current.item_id == "B"


def test_c4f3_authorizing_shutdown_does_not_restart_pending_item(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "shutdown-a.wav"
    second = tmp_path / "shutdown-b.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    queue, backends = make_queue()
    terminals = []
    queue.item_terminal.connect(terminals.append)

    def shutdown_queue() -> bool:
        queue.shutdown()
        return True

    queue.enqueue(first, item_id="A", start_authorized=shutdown_queue)
    queue.enqueue(second, item_id="B")
    process(qapp)

    assert [(event.item.item_id, event.outcome) for event in terminals] == [
        ("A", "cancelled"),
        ("B", "cancelled"),
    ]
    assert backends == []
    assert queue.current is None
    assert queue.pending == ()
    assert not queue._pump_scheduled
    assert queue.is_quiescent()


def test_c4f2_queue_and_player_shutdown_during_authorization_leave_no_phantom(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "authorization-full-shutdown.wav"
    path.write_bytes(b"wav")
    queue, backends = make_queue()

    def authorize() -> bool:
        queue.shutdown()
        queue._player.shutdown()
        return True

    queue.enqueue(path, item_id="A", start_authorized=authorize)
    process(qapp)

    assert backends == []
    assert queue._authorizing is None
    assert queue.current is None
    assert queue.is_quiescent()
    assert queue._player.is_quiescent()


def test_c4f2_queue_admission_close_during_set_source_prevents_backend_play(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "queue-source-close.wav"
    path.write_bytes(b"wav")
    backends: list[QueueMediaPlayer] = []
    queue: AudioPlaybackQueue

    def factory() -> QueueMediaPlayer:
        backend = QueueMediaPlayer()
        backend.auto_release = False
        backend.on_set_source = queue.close_admission
        backends.append(backend)
        return backend

    player = AudioPlayer(
        media_player_factory=factory,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    queue = AudioPlaybackQueue(player)
    queue.enqueue(path, item_id="A", start_authorized=lambda: True)
    process(qapp)

    assert len(backends) == 1
    assert backends[0].play_calls == 0
    assert queue.current is not None
    assert not queue.is_quiescent()

    backends[0].releaseCompleted.emit()
    process(qapp)

    assert queue.current is None
    assert queue.is_quiescent()


def test_c4f2_player_rejection_settles_without_nonexistent_release(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    class RejectingPlayer(QObject):
        playback_attempt_started = Signal(object)
        playback_terminal = Signal(object)
        source_released = Signal(object)
        source_release_failed = Signal(object)

        def play(self, *_args: object, **_kwargs: object) -> bool:
            return False

        def stop(self, **_kwargs: object) -> None:
            pass

    path = tmp_path / "rejected.wav"
    path.write_bytes(b"wav")
    queue = AudioPlaybackQueue(RejectingPlayer())  # type: ignore[arg-type]
    terminals = []
    queue.item_terminal.connect(terminals.append)

    queue.enqueue(path, item_id="A")
    process(qapp)

    assert [(event.item.item_id, event.playback_id, event.message) for event in terminals] == [
        ("A", None, "playback_not_accepted")
    ]
    assert queue.current is None
    assert queue._authorizing is None
    assert queue.is_quiescent()


def test_c4f2_rejecting_player_terminal_without_release_completes_queue_ownership(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    class RejectingTerminalPlayer(QObject):
        playback_attempt_started = Signal(object)
        playback_terminal = Signal(object)
        source_released = Signal(object)
        source_release_failed = Signal(object)

        def play(
            self,
            path: Path,
            *,
            playback_id: str,
            **_kwargs: object,
        ) -> bool:
            self.playback_terminal.emit(
                PlaybackTerminal(
                    playback_id,
                    path.resolve(strict=False),
                    "failed",
                    "rejected",
                )
            )
            return False

        def stop(self, **_kwargs: object) -> None:
            pass

    path = tmp_path / "rejected-terminal.wav"
    path.write_bytes(b"wav")
    queue = AudioPlaybackQueue(RejectingTerminalPlayer())  # type: ignore[arg-type]
    terminals = []
    releases = []
    queue.item_terminal.connect(terminals.append)
    queue.item_released.connect(releases.append)

    queue.enqueue(path, item_id="A")
    process(qapp)

    assert [(event.item.item_id, event.outcome) for event in terminals] == [
        ("A", "failed")
    ]
    assert [event.item.item_id for event in releases] == ["A"]
    assert queue.current is None
    assert queue.is_quiescent()
