from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication

from app.services.audio_player import AudioPlayer


class FakeMediaPlayer(QObject):
    errorOccurred = Signal(object, str)
    playbackStateChanged = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.audio_output = None
        self.state = QMediaPlayer.PlaybackState.StoppedState
        self.calls: list[object] = []

    def setAudioOutput(self, output: object) -> None:
        self.audio_output = output

    def playbackState(self) -> QMediaPlayer.PlaybackState:
        return self.state

    def stop(self) -> None:
        self.calls.append("stop")
        self.state = QMediaPlayer.PlaybackState.StoppedState

    def setSource(self, source: QUrl) -> None:
        self.calls.append(("source", source))

    def play(self) -> None:
        self.calls.append("play")
        self.state = QMediaPlayer.PlaybackState.PlayingState
        self.playbackStateChanged.emit(self.state)


def make_player() -> tuple[AudioPlayer, FakeMediaPlayer]:
    media_player = FakeMediaPlayer()
    player = AudioPlayer(media_player=media_player, audio_output=QObject())
    return player, media_player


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

    assert media_player.calls[0][0] == "source"
    assert Path(media_player.calls[0][1].toLocalFile()) == path.resolve()
    assert media_player.calls[1] == "play"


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


def test_new_audio_stops_current_playback_before_replacing_source(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    path = tmp_path / "next.wav"
    path.write_bytes(b"fake")
    player, media_player = make_player()
    media_player.state = QMediaPlayer.PlaybackState.PlayingState

    player.play(path)

    assert media_player.calls[0] == "stop"
    assert media_player.calls[1][0] == "source"
    assert media_player.calls[2] == "play"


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

    assert failures == [(path.resolve(), "broken WAV")]
