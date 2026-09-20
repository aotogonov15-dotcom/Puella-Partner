from __future__ import annotations

from collections import Counter
from pathlib import Path
import random

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QUrl, Signal
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from app.services.audio_player import AudioPlayer


class FakeMediaPlayer(QObject):
    errorOccurred = Signal(object, str)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    positionChanged = Signal(int)
    releaseCompleted = Signal()

    def __init__(
        self,
        *,
        auto_start: bool = True,
        events: list[object] | None = None,
        name: str = "backend",
    ) -> None:
        super().__init__()
        self.auto_start = auto_start
        self.events = events
        self.name = name
        self.audio_output = None
        self.state = QMediaPlayer.PlaybackState.StoppedState
        self.calls: list[object] = []
        self.stop_error: Exception | None = None
        self.stop_emits_error = False
        self.play_error: Exception | None = None
        self.release_error: Exception | None = None
        self.on_set_source: object | None = None
        self.on_play: object | None = None

    def _record(self, event: object) -> None:
        self.calls.append(event)
        if self.events is not None:
            self.events.append((self.name, event))

    def setAudioOutput(self, output: object) -> None:
        self.audio_output = output
        self._record(("audio_output", output))

    def playbackState(self) -> QMediaPlayer.PlaybackState:
        return self.state

    def stop(self) -> None:
        self._record("stop")
        self.state = QMediaPlayer.PlaybackState.StoppedState
        if self.stop_emits_error:
            self.errorOccurred.emit(QMediaPlayer.Error.ResourceError, "stop error")
        if self.stop_error is not None:
            raise self.stop_error

    def setSource(self, source: QUrl) -> None:
        self._record(("source", source))
        if source.isEmpty() and self.release_error is not None:
            raise self.release_error
        if not source.isEmpty() and callable(self.on_set_source):
            self.on_set_source()

    def play(self) -> None:
        self._record("play")
        if callable(self.on_play):
            self.on_play()
        if self.play_error is not None:
            raise self.play_error
        if self.auto_start:
            self.state = QMediaPlayer.PlaybackState.PlayingState
            self.playbackStateChanged.emit(self.state)

    def deleteLater(self) -> None:
        self._record("delete")
        self.releaseCompleted.emit()


def connect_fake_destroyed(backend: FakeMediaPlayer, callback: object) -> None:
    backend.releaseCompleted.connect(callback)


def make_player(**backend_options: object) -> tuple[AudioPlayer, FakeMediaPlayer]:
    media_player = FakeMediaPlayer(**backend_options)
    player = AudioPlayer(
        media_player=media_player,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    return player, media_player


def test_c4_c_player_rechecks_authority_after_source_callback(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "owned.wav"
    path.write_bytes(b"wav")
    authorized = [True]
    player, backend = make_player()
    terminals = []
    starts = []
    player.playback_terminal.connect(terminals.append)
    player.playback_attempt_started.connect(starts.append)
    backend.on_set_source = lambda: authorized.__setitem__(0, False)

    assert not player.play(
        path,
        playback_id="owned-playback",
        start_authorized=lambda: authorized[0],
    )

    assert "play" not in backend.calls
    assert starts == []
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("owned-playback", "cancelled")
    ]


def test_c4_f1_authorization_shutdown_immediately_before_play_prevents_play(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "authorization-shutdown.wav"
    path.write_bytes(b"wav")
    player, backend = make_player()
    calls = 0

    def authorize() -> bool:
        nonlocal calls
        calls += 1
        if calls == 4:
            player.shutdown()
        return True

    assert not player.play(
        path,
        playback_id="authorization-shutdown",
        start_authorized=authorize,
    )

    assert "play" not in backend.calls


def test_c4_f1_authorization_targeted_stop_before_play_prevents_play(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "authorization-stop.wav"
    path.write_bytes(b"wav")
    player, backend = make_player()
    calls = 0

    def authorize() -> bool:
        nonlocal calls
        calls += 1
        if calls == 4:
            player.stop(playback_id="authorization-stop")
        return True

    assert not player.play(
        path,
        playback_id="authorization-stop",
        start_authorized=authorize,
    )

    assert "play" not in backend.calls


def test_c4_f1_set_source_admission_close_prevents_play(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "source-close.wav"
    path.write_bytes(b"wav")
    player, backend = make_player()
    backend.on_set_source = player.close_admission

    assert not player.play(path, playback_id="source-close")

    assert "play" not in backend.calls


def test_c4_f1_source_acquired_but_never_played_waits_for_physical_release(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "source-release-barrier.wav"
    path.write_bytes(b"wav")
    backend = FakeMediaPlayer()
    release_callbacks: list[object] = []
    player = AudioPlayer(
        media_player=backend,
        audio_output=QObject(),
        backend_destroyed_connector=lambda _backend, callback: (
            release_callbacks.append(callback)
        ),
    )
    releases = []
    player.source_released.connect(releases.append)
    backend.on_set_source = player.close_admission

    assert not player.play(path, playback_id="source-release-barrier")

    assert "play" not in backend.calls
    assert player.has_pending_release()
    assert releases == []
    assert len(release_callbacks) == 1

    release_callback = release_callbacks[0]
    assert callable(release_callback)
    release_callback()

    assert [event.playback_id for event in releases] == [
        "source-release-barrier"
    ]
    assert player.is_quiescent()


def test_c4_f1_newer_playback_from_authorization_prevents_old_play(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    old_path = tmp_path / "authorization-old.wav"
    new_path = tmp_path / "authorization-new.wav"
    old_path.write_bytes(b"wav")
    new_path.write_bytes(b"wav")
    backends: list[FakeMediaPlayer] = []

    def factory() -> FakeMediaPlayer:
        backend = FakeMediaPlayer(name=f"backend-{len(backends)}")
        backends.append(backend)
        return backend

    player = AudioPlayer(
        media_player_factory=factory,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    calls = 0

    def authorize_old() -> bool:
        nonlocal calls
        calls += 1
        if calls == 4:
            assert player.play(new_path, playback_id="new")
        return True

    assert not player.play(
        old_path,
        playback_id="old",
        start_authorized=authorize_old,
    )

    assert "play" not in backends[0].calls
    assert "play" in backends[1].calls


def test_c4f3_playing_authorization_shutdown_cannot_publish_started(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "playing-shutdown.wav"
    path.write_bytes(b"wav")
    backend = FakeMediaPlayer(auto_start=False)
    player = AudioPlayer(
        media_player=backend,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    armed = False
    started = []
    terminals = []
    releases = []
    player.playback_attempt_started.connect(started.append)
    player.playback_terminal.connect(terminals.append)
    player.source_released.connect(releases.append)

    def authorize() -> bool:
        if armed:
            player.shutdown()
        return True

    assert player.play(path, playback_id="A", start_authorized=authorize)
    attempt = player._current
    assert attempt is not None and attempt.start_watchdog is not None
    armed = True
    backend.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PlayingState)

    assert started == []
    assert not attempt.started
    assert not attempt.start_watchdog.isActive()
    assert attempt.progress_watchdog is not None
    assert not attempt.progress_watchdog.isActive()
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled")
    ]
    assert [event.playback_id for event in releases] == ["A"]
    assert player.is_quiescent()


def test_c4f3_playing_authorization_targeted_stop_cannot_publish_started(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "playing-stop.wav"
    path.write_bytes(b"wav")
    backend = FakeMediaPlayer(auto_start=False)
    player = AudioPlayer(
        media_player=backend,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    armed = False
    started = []
    terminals = []
    releases = []
    player.playback_attempt_started.connect(started.append)
    player.playback_terminal.connect(terminals.append)
    player.source_released.connect(releases.append)

    def authorize() -> bool:
        if armed:
            player.stop(playback_id="A")
        return True

    assert player.play(path, playback_id="A", start_authorized=authorize)
    attempt = player._current
    assert attempt is not None
    armed = True
    backend.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PlayingState)

    assert started == []
    assert not attempt.started
    assert attempt.progress_watchdog is not None
    assert not attempt.progress_watchdog.isActive()
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled")
    ]
    assert [event.playback_id for event in releases] == ["A"]
    assert player.is_quiescent()


def test_c4f3_playing_authorization_replacement_cannot_mutate_new_attempt(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "playing-old.wav"
    second = tmp_path / "playing-new.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    backends = [FakeMediaPlayer(auto_start=False), FakeMediaPlayer()]
    player = AudioPlayer(
        media_player_factory=lambda: backends.pop(0),
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    armed = False
    started = []
    terminals = []
    player.playback_attempt_started.connect(started.append)
    player.playback_terminal.connect(terminals.append)

    def authorize_old() -> bool:
        nonlocal armed
        if armed:
            armed = False
            assert player.play(second, playback_id="B")
        return True

    assert player.play(first, playback_id="A", start_authorized=authorize_old)
    old_attempt = player._current
    assert old_attempt is not None and old_attempt.backend is not None
    old_backend = old_attempt.backend
    armed = True
    old_backend.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PlayingState)

    assert [event.playback_id for event in started] == ["B"]
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled")
    ]
    assert not old_attempt.started
    assert old_attempt.progress_watchdog is not None
    assert not old_attempt.progress_watchdog.isActive()
    assert player.current_playback_id == "B"

    player.stop()
    flush_deletes(qapp)


def test_c4_j_cleanup_waits_for_physical_source_release_barrier(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "held.wav"
    path.write_bytes(b"wav")
    backend = FakeMediaPlayer()
    release_callbacks: list[object] = []
    player = AudioPlayer(
        media_player=backend,
        audio_output=QObject(),
        backend_destroyed_connector=lambda _backend, callback: (
            release_callbacks.append(callback)
        ),
    )
    releases = []

    def cleanup(event: object) -> None:
        releases.append(event)
        path.unlink()

    player.source_released.connect(cleanup)
    assert player.play(path, playback_id="held")
    player.stop(playback_id="held")

    assert path.exists()
    assert releases == []
    assert player.has_pending_release()

    assert callable(release_callbacks[0])
    release_callbacks[0]()

    assert not path.exists()
    assert len(releases) == 1
    assert not player.has_pending_release()


def flush_deletes(qapp: QApplication) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def test_player_quiescence_waits_for_physical_backend_release(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "held.wav"
    path.write_bytes(b"wav")
    backend = FakeMediaPlayer()
    release_callbacks: list[object] = []
    player = AudioPlayer(
        media_player=backend,
        audio_output=QObject(),
        backend_destroyed_connector=lambda _backend, callback: release_callbacks.append(
            callback
        ),
    )
    observations: list[bool] = []
    player.quiescence_changed.connect(
        lambda: observations.append(player.is_quiescent())
    )

    assert player.is_quiescent()
    assert player.play(path, playback_id="held")
    assert not player.is_quiescent()
    backend.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)

    assert player.current_playback_id is None
    assert not player.is_quiescent()
    release_callbacks[0]()

    assert player.is_quiescent()
    assert observations[-1] is True
    assert player.is_quiescent()
    assert player.is_quiescent()


def test_player_release_retry_and_shutdown_gate_are_part_of_readiness(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "retry.wav"
    path.write_bytes(b"wav")
    player, backend = make_player()
    assert player.play(path, playback_id="retry")
    backend.release_error = RuntimeError("source busy")
    backend.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)

    assert player.has_pending_release()
    assert not player.is_quiescent()
    backend.release_error = None
    assert player.retry_pending_releases()
    assert not player.has_pending_release()
    assert player.is_quiescent()

    player.shutdown()
    assert not player.accepts_new_playback
    assert not player.play(path, playback_id="late")


def test_missing_file_emits_playback_failure(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    player, media_player = make_player()
    failures: list[tuple[Path | None, str]] = []
    player.playback_failed.connect(lambda path, message: failures.append((path, message)))

    assert not player.play(tmp_path / "missing.wav")
    assert failures == [
        (
            (tmp_path / "missing.wav").resolve(),
            "再生する音声ファイルが見つかりません。",
        )
    ]
    assert media_player.calls == []


def test_play_sets_local_source_and_starts_playback(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "voice.wav"
    path.write_bytes(b"fake")
    player, media_player = make_player()

    assert player.play(path)

    sources = [
        call
        for call in media_player.calls
        if isinstance(call, tuple) and call[0] == "source"
    ]
    assert Path(sources[0][1].toLocalFile()) == path.resolve()
    assert "play" in media_player.calls
    player.stop()
    flush_deletes(qapp)


def test_playback_started_emits_resolved_path_once_when_playing(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "voice.wav"
    path.write_bytes(b"fake")
    player, media_player = make_player()
    started_paths: list[Path] = []
    player.playback_started.connect(started_paths.append)

    assert player.play(path)
    media_player.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PlayingState)

    assert started_paths == [path.resolve()]
    player.stop()
    flush_deletes(qapp)


def test_new_audio_stops_and_releases_previous_attempt(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    backends: list[FakeMediaPlayer] = []

    def factory() -> FakeMediaPlayer:
        backend = FakeMediaPlayer(name=str(len(backends)))
        backends.append(backend)
        return backend

    player = AudioPlayer(
        media_player_factory=factory,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    assert player.play(first, playback_id="A")
    assert player.play(second, playback_id="B")
    flush_deletes(qapp)

    assert "stop" in backends[0].calls
    assert any(
        isinstance(call, tuple) and call[0] == "source" and call[1].isEmpty()
        for call in backends[0].calls
    )
    assert "play" in backends[1].calls
    assert player.current_playback_id == "B"
    player.stop()
    flush_deletes(qapp)


def test_media_error_includes_current_output_path(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "broken.wav"
    path.write_bytes(b"fake")
    player, media_player = make_player()
    failures: list[tuple[Path | None, str]] = []
    player.playback_failed.connect(lambda path, message: failures.append((path, message)))

    assert player.play(path)
    media_player.errorOccurred.emit(QMediaPlayer.Error.ResourceError, "broken WAV")
    flush_deletes(qapp)

    assert failures == [(path.resolve(), "broken WAV")]


def test_attempt_identity_ignores_late_events_from_stopped_backend(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first_path = tmp_path / "first.wav"
    second_path = tmp_path / "second.wav"
    first_path.write_bytes(b"first")
    second_path.write_bytes(b"second")
    backends: list[FakeMediaPlayer] = []

    def factory() -> FakeMediaPlayer:
        backend = FakeMediaPlayer()
        backends.append(backend)
        return backend

    player = AudioPlayer(
        media_player_factory=factory,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    terminals = []
    started = []
    player.playback_terminal.connect(terminals.append)
    player.playback_attempt_started.connect(started.append)

    assert player.play(first_path, playback_id="A")
    player.stop()
    assert player.play(second_path, playback_id="B")
    backends[0].errorOccurred.emit(QMediaPlayer.Error.ResourceError, "late A")
    backends[0].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    backends[0].playbackStateChanged.emit(QMediaPlayer.PlaybackState.PlayingState)
    flush_deletes(qapp)

    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled")
    ]
    assert [event.playback_id for event in started] == ["A", "B"]
    assert player.current_playback_id == "B"
    player.stop()
    flush_deletes(qapp)


def test_targeted_stale_stop_does_not_stop_current_attempt(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    backends: list[FakeMediaPlayer] = []

    def factory() -> FakeMediaPlayer:
        backend = FakeMediaPlayer(name=str(len(backends)))
        backends.append(backend)
        return backend

    player = AudioPlayer(
        media_player_factory=factory,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    terminals = []
    player.playback_terminal.connect(terminals.append)

    assert player.play(first, playback_id="A")
    player.stop(playback_id="A")
    assert player.play(second, playback_id="B")
    player.stop(playback_id="A")

    assert player.current_playback_id == "B"
    assert all(event.playback_id != "B" for event in terminals)
    assert backends[-1].calls.count("stop") == 0
    player.stop()
    flush_deletes(qapp)


@pytest.mark.parametrize("_iteration", range(10))
def test_targeted_stop_during_set_source_prevents_play_side_effects(
    qapp: QApplication,
    tmp_path: Path,
    _iteration: int,
) -> None:
    path = tmp_path / f"reentrant-{_iteration}.wav"
    path.write_bytes(b"wav")
    events: list[object] = []
    backend = FakeMediaPlayer(events=events, name="A")
    player = AudioPlayer(
        media_player=backend,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    started = []
    terminals = []
    releases = []
    player.playback_attempt_started.connect(started.append)
    player.playback_terminal.connect(terminals.append)
    player.source_released.connect(releases.append)

    def targeted_stop() -> None:
        events.append("targeted-stop-A")
        player.stop(playback_id="A")

    backend.on_set_source = targeted_stop

    assert not player.play(path, playback_id="A")

    assert "play" not in backend.calls
    assert started == []
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled")
    ]
    assert [event.playback_id for event in releases] == ["A"]
    assert events.index("targeted-stop-A") < events.index(("A", "stop"))
    assert events.index(("A", "stop")) < events.index(("A", "delete"))


def test_end_and_error_are_terminal_once_and_release_source(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "voice.wav"
    path.write_bytes(b"voice")
    player, backend = make_player()
    terminals = []
    releases = []
    player.playback_terminal.connect(terminals.append)
    player.source_released.connect(releases.append)

    assert player.play(path, playback_id="attempt")
    backend.errorOccurred.emit(QMediaPlayer.Error.ResourceError, "broken")
    backend.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.InvalidMedia)
    backend.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    flush_deletes(qapp)

    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("attempt", "failed")
    ]
    assert [event.playback_id for event in releases] == ["attempt"]
    empty_sources = [
        call
        for call in backend.calls
        if isinstance(call, tuple) and call[0] == "source" and call[1].isEmpty()
    ]
    assert len(empty_sources) == 1


def test_normal_end_emits_started_completed_and_release_once(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "voice.wav"
    path.write_bytes(b"voice")
    player, backend = make_player()
    started = []
    terminals = []
    releases = []
    player.playback_attempt_started.connect(started.append)
    player.playback_terminal.connect(terminals.append)
    player.source_released.connect(releases.append)

    assert player.play(path, playback_id="normal")
    backend.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
    backend.playbackStateChanged.emit(QMediaPlayer.PlaybackState.StoppedState)
    flush_deletes(qapp)

    assert [event.playback_id for event in started] == ["normal"]
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("normal", "completed")
    ]
    assert [event.playback_id for event in releases] == ["normal"]


def test_startup_and_progress_watchdogs_are_distinct(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "voice.wav"
    path.write_bytes(b"voice")
    backend = FakeMediaPlayer(auto_start=False)
    player = AudioPlayer(
        media_player=backend,
        audio_output=QObject(),
        start_watchdog_ms=1,
        progress_watchdog_ms=1_000,
        backend_destroyed_connector=connect_fake_destroyed,
    )
    terminals = []
    player.playback_terminal.connect(terminals.append)
    assert player.play(path, playback_id="startup")
    QTest.qWait(30)
    flush_deletes(qapp)
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("startup", "failed")
    ]

    backend2 = FakeMediaPlayer()
    player2 = AudioPlayer(
        media_player=backend2,
        audio_output=QObject(),
        start_watchdog_ms=1_000,
        progress_watchdog_ms=1,
        backend_destroyed_connector=connect_fake_destroyed,
    )
    terminals2 = []
    player2.playback_terminal.connect(terminals2.append)
    assert player2.play(path, playback_id="progress")
    QTest.qWait(30)
    flush_deletes(qapp)
    assert [(event.playback_id, event.outcome) for event in terminals2] == [
        ("progress", "failed")
    ]


def test_progress_watchdog_resets_only_for_strictly_increasing_position(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "voice.wav"
    path.write_bytes(b"voice")
    backend = FakeMediaPlayer()
    player = AudioPlayer(
        media_player=backend,
        audio_output=QObject(),
        progress_watchdog_ms=35,
        backend_destroyed_connector=connect_fake_destroyed,
    )
    terminals = []
    player.playback_terminal.connect(terminals.append)
    assert player.play(path, playback_id="position")
    QTest.qWait(20)
    backend.positionChanged.emit(1)
    QTest.qWait(25)
    backend.positionChanged.emit(1)
    QTest.qWait(60)
    flush_deletes(qapp)
    assert len(terminals) == 1
    assert terminals[0].outcome == "failed"


def test_stale_old_watchdogs_cannot_terminate_new_attempt(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    player = AudioPlayer(
        media_player_factory=FakeMediaPlayer,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    terminals = []
    player.playback_terminal.connect(terminals.append)
    assert player.play(first, playback_id="A")
    old_attempt = player._current
    assert old_attempt is not None
    assert player.play(second, playback_id="B")

    old_attempt.start_watchdog.timeout.emit()
    old_attempt.progress_watchdog.timeout.emit()
    flush_deletes(qapp)

    assert player.current_playback_id == "B"
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled")
    ]
    player.stop()
    flush_deletes(qapp)


def test_reentrant_replace_cannot_overwrite_newer_play_request(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    paths = {name: tmp_path / f"{name}.wav" for name in "ABC"}
    for path in paths.values():
        path.write_bytes(b"wav")
    backends: list[FakeMediaPlayer] = []

    def factory() -> FakeMediaPlayer:
        backend = FakeMediaPlayer(name=str(len(backends)))
        backends.append(backend)
        return backend

    player = AudioPlayer(
        media_player_factory=factory,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
    )
    terminals = []
    player.playback_terminal.connect(terminals.append)

    def reenter(event: object) -> None:
        if event.playback_id == "A":
            player.play(paths["C"], playback_id="C")

    player.playback_terminal.connect(reenter)
    assert player.play(paths["A"], playback_id="A")
    assert not player.play(paths["B"], playback_id="B")
    flush_deletes(qapp)

    assert player.current_playback_id == "C"
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled"),
        ("B", "cancelled"),
    ]
    assert len(backends) == 2
    player.stop()
    flush_deletes(qapp)


def test_stop_backend_sync_error_cannot_change_cancelled_terminal(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "voice.wav"
    path.write_bytes(b"voice")
    player, backend = make_player()
    backend.stop_emits_error = True
    backend.stop_error = RuntimeError("stop failed")
    terminals = []
    releases = []
    player.playback_terminal.connect(terminals.append)
    player.source_released.connect(releases.append)
    assert player.play(path, playback_id="A")

    player.stop()
    flush_deletes(qapp)

    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled")
    ]
    assert [event.playback_id for event in releases] == ["A"]
    assert player.current_playback_id is None


def test_release_failure_is_explicit_and_retryable(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "voice.wav"
    path.write_bytes(b"voice")
    player, backend = make_player()
    backend.release_error = RuntimeError("busy source")
    failures = []
    releases = []
    player.source_release_failed.connect(failures.append)
    player.source_released.connect(releases.append)
    assert player.play(path, playback_id="A")
    backend.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)

    assert [event.playback_id for event in failures] == ["A"]
    assert releases == []
    assert not player.retry_release("A")
    assert len(failures) == 1

    backend.release_error = None
    assert player.retry_release("A")
    flush_deletes(qapp)
    assert [event.playback_id for event in releases] == ["A"]


def test_reentrant_rejected_play_preserves_surviving_startup_watchdog(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    first.write_bytes(b"wav")
    backend = FakeMediaPlayer(auto_start=False)
    player = AudioPlayer(
        media_player=backend,
        audio_output=QObject(),
        start_watchdog_ms=10_000,
        backend_destroyed_connector=connect_fake_destroyed,
    )
    terminals = []
    player.playback_terminal.connect(terminals.append)
    backend.on_play = lambda: player.play(
        tmp_path / "missing.wav",
        playback_id="B",
    )

    assert player.play(first, playback_id="A")

    attempt = player._current
    assert attempt is not None
    assert attempt.playback_id == "A"
    assert attempt.start_watchdog.isActive()
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("B", "failed")
    ]

    attempt.start_watchdog.timeout.emit()
    flush_deletes(qapp)
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("B", "failed"),
        ("A", "failed"),
    ]


def test_reentrant_rejected_play_preserves_surviving_progress_watchdog(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    first.write_bytes(b"wav")
    backend = FakeMediaPlayer()
    player = AudioPlayer(
        media_player=backend,
        audio_output=QObject(),
        progress_watchdog_ms=10_000,
        backend_destroyed_connector=connect_fake_destroyed,
    )
    terminals = []
    player.playback_terminal.connect(terminals.append)
    player.playback_attempt_started.connect(
        lambda _event: player.play(tmp_path / "missing.wav", playback_id="B")
    )

    assert player.play(first, playback_id="A")

    attempt = player._current
    assert attempt is not None
    assert attempt.playback_id == "A"
    assert attempt.progress_watchdog.isActive()
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("B", "failed")
    ]
    player.stop()
    flush_deletes(qapp)


class DeferredDeleteMediaPlayer(FakeMediaPlayer):
    def deleteLater(self) -> None:
        self._record("delete")
        QObject.deleteLater(self)


@pytest.mark.parametrize("_iteration", range(10))
def test_stale_duplicate_targeted_stop_does_not_supersede_waiting_playback(
    qapp: QApplication,
    tmp_path: Path,
    _iteration: int,
) -> None:
    first = tmp_path / f"first-{_iteration}.wav"
    second = tmp_path / f"second-{_iteration}.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    backends: list[DeferredDeleteMediaPlayer] = []

    def factory() -> DeferredDeleteMediaPlayer:
        backend = DeferredDeleteMediaPlayer(name="A" if not backends else "B")
        backends.append(backend)
        return backend

    player = AudioPlayer(media_player_factory=factory, audio_output=QObject())
    started = []
    terminals = []
    releases = []
    player.playback_attempt_started.connect(started.append)
    player.playback_terminal.connect(terminals.append)
    player.source_released.connect(releases.append)

    assert player.play(first, playback_id="A")
    player.stop(playback_id="A")
    assert player.play(second, playback_id="B")
    player.stop(playback_id="A")
    player.stop(playback_id="unknown")

    assert len(backends) == 1
    assert player.current_playback_id is None
    assert [event.playback_id for event in started] == ["A"]
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled")
    ]
    assert releases == []

    flush_deletes(qapp)

    assert len(backends) == 2
    assert player.current_playback_id == "B"
    assert [event.playback_id for event in started] == ["A", "B"]
    assert all(event.playback_id != "B" for event in terminals)
    assert [event.playback_id for event in releases] == ["A"]
    player.stop()
    flush_deletes(qapp)


@pytest.mark.parametrize("_iteration", range(10))
def test_targeted_stop_terminal_callback_can_queue_surviving_playback(
    qapp: QApplication,
    tmp_path: Path,
    _iteration: int,
) -> None:
    first = tmp_path / f"callback-first-{_iteration}.wav"
    second = tmp_path / f"callback-second-{_iteration}.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    backends: list[DeferredDeleteMediaPlayer] = []

    def factory() -> DeferredDeleteMediaPlayer:
        backend = DeferredDeleteMediaPlayer(name="A" if not backends else "B")
        backends.append(backend)
        return backend

    player = AudioPlayer(media_player_factory=factory, audio_output=QObject())
    started = []
    terminals = []
    player.playback_attempt_started.connect(started.append)
    player.playback_terminal.connect(terminals.append)
    player.playback_terminal.connect(
        lambda event: (
            player.play(second, playback_id="B")
            if event.playback_id == "A"
            else None
        )
    )

    assert player.play(first, playback_id="A")
    player.stop(playback_id="A")
    player.stop(playback_id="A")

    assert len(backends) == 1
    assert [event.playback_id for event in started] == ["A"]
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled")
    ]

    flush_deletes(qapp)

    assert len(backends) == 2
    assert player.current_playback_id == "B"
    assert [event.playback_id for event in started] == ["A", "B"]
    assert all(event.playback_id != "B" for event in terminals)
    player.stop()
    flush_deletes(qapp)


@pytest.mark.parametrize("_iteration", range(10))
def test_duplicate_targeted_stop_during_release_retry_preserves_waiting_playback(
    qapp: QApplication,
    tmp_path: Path,
    _iteration: int,
) -> None:
    first = tmp_path / f"retry-first-{_iteration}.wav"
    second = tmp_path / f"retry-second-{_iteration}.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    backends: list[DeferredDeleteMediaPlayer] = []

    def factory() -> DeferredDeleteMediaPlayer:
        backend = DeferredDeleteMediaPlayer(name="A" if not backends else "B")
        backends.append(backend)
        return backend

    player = AudioPlayer(media_player_factory=factory, audio_output=QObject())
    started = []
    terminals = []
    releases = []
    release_failures = []
    player.playback_attempt_started.connect(started.append)
    player.playback_terminal.connect(terminals.append)
    player.source_released.connect(releases.append)
    player.source_release_failed.connect(release_failures.append)

    assert player.play(first, playback_id="A")
    backends[0].release_error = RuntimeError("source busy")
    player.stop(playback_id="A")
    backends[0].release_error = None
    assert not player.retry_release("A")
    assert player.play(second, playback_id="B")
    player.stop(playback_id="A")

    assert len(backends) == 1
    assert [event.playback_id for event in started] == ["A"]
    assert [event.playback_id for event in release_failures] == ["A"]
    assert releases == []

    flush_deletes(qapp)

    assert len(backends) == 2
    assert player.current_playback_id == "B"
    assert [event.playback_id for event in started] == ["A", "B"]
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled")
    ]
    assert [event.playback_id for event in releases] == ["A"]
    player.stop()
    flush_deletes(qapp)


def test_actual_qobject_destruction_precedes_release_and_next_playback(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    events: list[object] = []
    backends: list[DeferredDeleteMediaPlayer] = []

    def factory() -> DeferredDeleteMediaPlayer:
        name = "A" if not backends else "B"
        backend = DeferredDeleteMediaPlayer(events=events, name=name)
        backend.destroyed.connect(
            lambda _object=None, owned=name: events.append((owned, "destroyed"))
        )
        backends.append(backend)
        return backend

    player = AudioPlayer(media_player_factory=factory, audio_output=QObject())
    releases = []
    player.source_released.connect(
        lambda event: (
            releases.append(event),
            events.append((event.playback_id, "released")),
        )
    )
    assert player.play(first, playback_id="A")
    assert player.play(second, playback_id="B")

    assert len(backends) == 1
    assert releases == []
    assert ("A", "delete") in events
    assert ("B", "play") not in events

    flush_deletes(qapp)

    assert len(backends) == 2
    assert [event.playback_id for event in releases] == ["A"]
    assert events.index(("A", "destroyed")) < events.index(("A", "released"))
    assert events.index(("A", "released")) < events.index(("B", "play"))
    player.stop()
    flush_deletes(qapp)


def test_stop_cancels_all_pre_stop_unstarted_plays_without_stale_start(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    paths = {name: tmp_path / f"{name}.wav" for name in "ABCD"}
    for path in paths.values():
        path.write_bytes(b"wav")
    events: list[object] = []
    backends: list[DeferredDeleteMediaPlayer] = []

    def factory() -> DeferredDeleteMediaPlayer:
        name = "A" if not backends else "D"
        backend = DeferredDeleteMediaPlayer(events=events, name=name)
        backend.destroyed.connect(
            lambda _object=None, owned=name: events.append((owned, "destroyed"))
        )
        backends.append(backend)
        return backend

    player = AudioPlayer(media_player_factory=factory, audio_output=QObject())
    started = []
    terminals = []
    releases = []
    player.playback_attempt_started.connect(started.append)
    player.playback_terminal.connect(terminals.append)
    player.source_released.connect(releases.append)

    assert player.play(paths["A"], playback_id="A")
    assert player.play(paths["B"], playback_id="B")
    assert player.play(paths["C"], playback_id="C")
    player.stop()
    assert player.play(paths["D"], playback_id="D")

    assert [event.playback_id for event in started] == ["A"]
    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled"),
        ("B", "cancelled"),
        ("C", "cancelled"),
    ]
    assert [event.playback_id for event in releases] == ["B", "C"]
    assert len(backends) == 1

    flush_deletes(qapp)

    assert [event.playback_id for event in started] == ["A", "D"]
    assert all(event.playback_id not in {"B", "C"} for event in started)
    assert [event.playback_id for event in releases] == ["B", "C", "A"]
    assert len({event.playback_id for event in releases}) == 3
    assert len(backends) == 2
    assert events.index(("A", "destroyed")) < events.index(("D", "play"))

    player.stop()
    flush_deletes(qapp)


def test_reentrant_stop_keeps_unstarted_cancelled_when_source_clear_fails(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    first = tmp_path / "A.wav"
    second = tmp_path / "B.wav"
    first.write_bytes(b"wav")
    second.write_bytes(b"wav")
    backends: list[DeferredDeleteMediaPlayer] = []
    destroyed: list[str] = []

    def factory() -> DeferredDeleteMediaPlayer:
        backend = DeferredDeleteMediaPlayer(name=f"backend-{len(backends)}")
        backend.destroyed.connect(
            lambda _object=None: destroyed.append("destroyed")
        )
        backends.append(backend)
        return backend

    player = AudioPlayer(media_player_factory=factory, audio_output=QObject())
    terminals = []
    releases = []
    release_failures = []

    def stop_from_a_terminal(event: object) -> None:
        terminals.append(event)
        if event.playback_id == "A":
            player.stop()
            qapp.processEvents()

    player.playback_terminal.connect(stop_from_a_terminal)
    player.source_released.connect(releases.append)
    player.source_release_failed.connect(release_failures.append)

    assert player.play(first, playback_id="A")
    backends[0].release_error = RuntimeError("source still attached")
    assert not player.play(second, playback_id="B")

    assert [(event.playback_id, event.outcome) for event in terminals] == [
        ("A", "cancelled"),
        ("B", "cancelled"),
    ]
    assert [event.playback_id for event in releases] == ["B"]
    assert [event.playback_id for event in release_failures] == ["A"]
    assert len(backends) == 1

    backends[0].release_error = None
    assert not player.retry_release("A")
    assert destroyed == []
    flush_deletes(qapp)

    assert destroyed == ["destroyed"]
    assert [event.playback_id for event in releases] == ["B", "A"]
    assert Counter(event.playback_id for event in terminals) == {"A": 1, "B": 1}
    assert Counter(event.playback_id for event in releases) == {"A": 1, "B": 1}


def test_fixed_seed_operation_sequences_preserve_audio_invariants(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    rng = random.Random(20_260_910)
    paths = [tmp_path / f"voice-{index}.wav" for index in range(8)]
    for path in paths:
        path.write_bytes(b"wav")
    backends: list[FakeMediaPlayer] = []

    def factory() -> FakeMediaPlayer:
        backend = FakeMediaPlayer(auto_start=bool(rng.getrandbits(1)))
        backends.append(backend)
        return backend

    player = AudioPlayer(
        media_player_factory=factory,
        audio_output=QObject(),
        backend_destroyed_connector=connect_fake_destroyed,
        start_watchdog_ms=10_000,
        progress_watchdog_ms=10_000,
    )
    started = []
    terminals = []
    releases = []
    release_failures = []
    player.playback_attempt_started.connect(started.append)
    player.playback_terminal.connect(terminals.append)
    player.source_released.connect(releases.append)
    player.source_release_failed.connect(release_failures.append)

    next_id = 0
    accepted_ids: list[str] = []
    for _step in range(120):
        action = rng.randrange(6)
        if action <= 2:
            playback_id = f"attempt-{next_id}"
            next_id += 1
            accepted_ids.append(playback_id)
            player.play(rng.choice(paths), playback_id=playback_id)
        elif action == 3:
            player.stop()
        elif action == 4 and backends:
            backend = rng.choice(backends)
            backend.errorOccurred.emit(QMediaPlayer.Error.ResourceError, "stale/error")
        elif backends:
            backend = rng.choice(backends)
            backend.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)

        attempt = player._current
        if attempt is not None and rng.randrange(5) == 0:
            attempt.start_watchdog.timeout.emit()
        qapp.processEvents()

    player.stop()
    flush_deletes(qapp)

    terminal_counts = Counter(event.playback_id for event in terminals)
    release_counts = Counter(event.playback_id for event in releases)
    release_failure_counts = Counter(
        event.playback_id for event in release_failures
    )
    started_counts = Counter(event.playback_id for event in started)
    accepted = set(accepted_ids)
    assert all(count == 1 for count in terminal_counts.values())
    assert all(count == 1 for count in release_counts.values())
    assert all(count == 1 for count in started_counts.values())
    assert set(terminal_counts) == accepted
    assert accepted <= set(release_counts) | set(release_failure_counts)
    assert set(started_counts) <= set(terminal_counts)


def test_targeted_stop_owns_attempt_during_backend_factory_reentry(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    paths = {name: tmp_path / f"factory-{name}.wav" for name in "ABC"}
    for path in paths.values():
        path.write_bytes(b"wav")

    for iteration in range(10):
        backends: list[FakeMediaPlayer] = []
        player: AudioPlayer
        observed_factory_quiescence: list[bool] = []

        def factory() -> FakeMediaPlayer:
            backend = FakeMediaPlayer(name=f"backend-{len(backends)}")
            backends.append(backend)
            if len(backends) == 1:
                observed_factory_quiescence.append(player.is_quiescent())
                player.stop(playback_id="A")
                player.stop(playback_id="A")
                player.stop(playback_id="unknown")
                assert player.play(paths["B"], playback_id="B")
            return backend

        player = AudioPlayer(
            media_player_factory=factory,
            audio_output=QObject(),
            backend_destroyed_connector=connect_fake_destroyed,
        )
        started = []
        terminals = []
        releases = []
        player.playback_attempt_started.connect(started.append)
        player.playback_terminal.connect(terminals.append)
        player.source_released.connect(releases.append)

        assert not player.play(paths["A"], playback_id="A")
        assert observed_factory_quiescence == [False]
        assert [event.playback_id for event in started] == ["B"]
        assert [(event.playback_id, event.outcome) for event in terminals] == [
            ("A", "cancelled"),
        ]
        assert [event.playback_id for event in releases] == ["A"]
        assert "play" not in backends[0].calls
        assert backends[0].calls.count("delete") == 1

        player.stop(playback_id="A")
        assert [event.playback_id for event in started] == ["B"]
        assert len(terminals) == 1
        assert len(releases) == 1

        backends[1].mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
        assert player.play(paths["C"], playback_id="C")
        assert [event.playback_id for event in started] == ["B", "C"]
        player.stop()
        flush_deletes(qapp)

        assert Counter(event.playback_id for event in terminals) == {
            "A": 1,
            "B": 1,
            "C": 1,
        }
        assert Counter(event.playback_id for event in releases) == {
            "A": 1,
            "B": 1,
            "C": 1,
        }
