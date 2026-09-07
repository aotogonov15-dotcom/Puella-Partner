"""Long-lived Qt audio playback service."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer


class AudioPlayer(QObject):
    """Play generated WAV files, replacing any current playback."""

    playback_failed = Signal(str)

    def __init__(
        self,
        *,
        media_player: QMediaPlayer | None = None,
        audio_output: QAudioOutput | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._audio_output = audio_output or QAudioOutput(self)
        self._media_player = media_player or QMediaPlayer(self)
        self._media_player.setAudioOutput(self._audio_output)
        self._media_player.errorOccurred.connect(self._on_error)

    def play(self, path: Path | str) -> bool:
        audio_path = Path(path).expanduser().resolve(strict=False)
        if not audio_path.is_file():
            self.playback_failed.emit("再生する音声ファイルが見つかりません。")
            return False

        if self._media_player.playbackState() != QMediaPlayer.PlaybackState.StoppedState:
            self._media_player.stop()
        self._media_player.setSource(QUrl.fromLocalFile(str(audio_path)))
        self._media_player.play()
        return True

    def stop(self) -> None:
        self._media_player.stop()

    def _on_error(self, _error: QMediaPlayer.Error, error_string: str) -> None:
        message = error_string.strip() or "音声の再生に失敗しました。"
        self.playback_failed.emit(message)
