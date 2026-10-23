"""ネットワーク・実audio deviceを使わないSmoke用境界。"""

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtMultimedia import QMediaPlayer
from app.services.offline_responses import FakeClient, FakeStream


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
