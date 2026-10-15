"""ネットワーク・実audio deviceを使わないSmoke用境界。"""

from types import SimpleNamespace

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtMultimedia import QMediaPlayer


class FakeClient:
    def __init__(self):
        self.responses = self
        self.calls = []
        self.options = []

    def with_options(self, **options):
        self.options.append(options)
        return self

    def stream(self, **kwargs):
        self.calls.append(kwargs)
        return FakeStream()

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return FakeStream().get_final_response()


class FakeStream:
    TEXT = "これは隔離した合成Smoke応答です。音声と保存の終了を確認します。"

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def __iter__(self):
        yield SimpleNamespace(type="response.output_text.delta", delta=self.TEXT)

    def get_final_response(self):
        return SimpleNamespace(status="completed", error=None, incomplete_details=None,
                               output_text=self.TEXT)


class FakeMediaPlayer(QObject):
    errorOccurred = Signal(object, str)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    positionChanged = Signal(int)

    def setAudioOutput(self, output):
        pass

    def setSource(self, source):
        self.source = source

    def playbackState(self):
        return QMediaPlayer.PlaybackState.StoppedState

    def stop(self):
        pass

    def play(self):
        self.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PlayingState)
        QTimer.singleShot(10, self, lambda: self.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia))
