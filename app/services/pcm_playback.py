"""Qt PCM output for the Windows speech WAV format."""

import os
from pathlib import Path
from time import monotonic
import wave

from PySide6.QtCore import QBuffer, QIODevice, QObject, QTimer, Signal
from PySide6.QtMultimedia import QAudioFormat, QAudioSink, QMediaPlayer, QtAudio


from app.services.trial_wav import inspect_wave


PCM_SAMPLE_RATE = 48000
PCM_SETTLE_SECONDS = 0.5
MAX_PCM_WAV_BYTES = 8 * 1024 * 1024


def make_pcm_playback(path, output, owner, *, clock=monotonic):
    """Select an exact PCM source and supported device before crossing play()."""
    if path.suffix.lower() != ".wav":
        return None
    try:
        with path.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            if not 44 <= size <= MAX_PCM_WAV_BYTES:
                return None

            def read_at(offset, length):
                source.seek(offset)
                data = source.read(length)
                if len(data) != length:
                    raise ValueError("Incomplete PCM header")
                return data

            header = inspect_wave(read_at, size)
            if (header["encoding"], header["channels"], header["sample_rate"], header["bits"]) != (
                    "PCM", 1, PCM_SAMPLE_RATE, 16):
                return None
            source.seek(0)
            with wave.open(source, "rb") as clip:
                pcm = clip.readframes(header["frames"])
            if len(pcm) != header["frames"] * 2:
                return None
    except (EOFError, ValueError, wave.Error):
        return None

    fmt = QAudioFormat()
    fmt.setSampleRate(PCM_SAMPLE_RATE)
    fmt.setChannelCount(1)
    fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
    device = output.device()
    if not device.isFormatSupported(fmt):
        return None
    return PcmPlayback(path, pcm, device, fmt, owner, clock=clock)


class PcmPlayback(QObject):
    """An AudioPlayer attempt backed by a Qt-owned PCM buffer and audio sink."""

    errorOccurred = Signal(object, str)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    positionChanged = Signal(int)
    outputIdle = Signal(float)

    def __init__(self, path, pcm, device, fmt, owner, *, clock=monotonic):
        super().__init__(owner)
        self._path = path
        self._device_id = bytes(device.id())
        self._clock = clock
        self._duration_us = len(pcm) // 2 * 1_000_000 // PCM_SAMPLE_RATE
        self._output = None
        self._sink = QAudioSink(device, fmt, self)
        self._buffer = QBuffer(self)
        self._buffer.setData(pcm)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(20)
        self._poll_timer.timeout.connect(self._poll)
        self._started = False
        self._needs_reset = False
        self._idle_at = None

    def setAudioOutput(self, output):
        if self._output is not None:
            self._output.volumeChanged.disconnect(self._update_volume)
            self._output.mutedChanged.disconnect(self._update_volume)
        self._output = output
        if output is not None:
            output.volumeChanged.connect(self._update_volume)
            output.mutedChanged.connect(self._update_volume)
            self._update_volume()

    def _update_volume(self, *_):
        self._sink.setVolume(0.0 if self._output.isMuted() else self._output.volume())

    def setSource(self, source):
        if source.isEmpty():
            self.stop()
            self._buffer.close()
            self._buffer.setData(b"")
        elif Path(source.toLocalFile()) != self._path:
            raise ValueError("PCM source differs from the selected WAV")

    def play(self):
        if bytes(self._output.device().id()) != self._device_id:
            raise RuntimeError("Audio output changed before PCM playback")
        if not self._buffer.open(QIODevice.OpenModeFlag.ReadOnly):
            raise RuntimeError("Could not open the PCM buffer")
        self._needs_reset = True
        self._sink.start(self._buffer)
        self._poll_timer.start()
        self._poll()

    def stop(self):
        self._poll_timer.stop()
        if self._needs_reset:
            # Windows reset synchronously joins the output worker. stop() can
            # return while Qt is still draining its ring buffer.
            self._sink.reset()
            if self._sink.state() != QtAudio.State.StoppedState:
                raise RuntimeError("PCM audio output release is unconfirmed")
            self._needs_reset = False

    def unplayed_progress(self):
        """Return exact active PCM progress, excluding the post-output settle."""
        if (self._output is None or not self._started or not self._needs_reset or self._idle_at is not None
                or not self._poll_timer.isActive() or self._sink.state() != QtAudio.State.ActiveState
                or self._sink.error() != QtAudio.Error.NoError
                or bytes(self._output.device().id()) != self._device_id):
            return None
        processed = self._sink.processedUSecs()
        if type(processed) is int and 0 <= processed < self._duration_us:
            return processed, self._duration_us
        return None

    def _poll(self):
        if not self._needs_reset or not self._poll_timer.isActive():
            return
        # Getter polling avoids the QtAudio::State PySide signal-marshalling issue.
        if bytes(self._output.device().id()) != self._device_id or self._sink.error() != QtAudio.Error.NoError:
            self._fail("PCM audio output changed or failed")
            return
        state = self._sink.state()
        processed = self._sink.processedUSecs()
        at_end = self._buffer.atEnd()
        if state == QtAudio.State.ActiveState and self._idle_at is None:
            if self._publish_started():
                self.positionChanged.emit(min(processed, self._duration_us) // 1000)
            return
        if state == QtAudio.State.IdleState:
            if not self._started and not at_end:
                return  # The first fill can be asynchronous.
            if at_end and processed == self._duration_us:
                if self._publish_started():
                    self._observe_idle()
                return
        self._fail("PCM audio output ended before completing the WAV")

    def _publish_started(self):
        if not self._started:
            self._started = True
            self.playbackStateChanged.emit(QMediaPlayer.PlaybackState.PlayingState)
        # A started observer can synchronously cancel or replace this attempt.
        return self._poll_timer.isActive()

    def _observe_idle(self):
        self.positionChanged.emit(self._duration_us // 1000)
        if not self._poll_timer.isActive():
            return
        now = self._clock()
        if self._idle_at is None:
            self._idle_at = now
            self.outputIdle.emit(now)
        elif now >= self._idle_at + PCM_SETTLE_SECONDS:
            self._poll_timer.stop()
            self.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)

    def _fail(self, message):
        self._poll_timer.stop()
        self.errorOccurred.emit(QMediaPlayer.Error.ResourceError, message)
