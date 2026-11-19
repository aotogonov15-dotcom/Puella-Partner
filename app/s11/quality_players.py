"""Two local playback routes for the separately approved audio comparison."""
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
from time import monotonic
import wave

from PySide6.QtCore import QBuffer, QCoreApplication, QEventLoop, QIODevice, QObject, QThread, QTimer
from PySide6.QtMultimedia import QAudioFormat, QAudioOutput, QAudioSink, QMediaDevices, QMediaPlayer, QtAudio

from app.normal.audio import MAX_WAV_BYTES, _inspect
from app.services.audio_player import AudioPlayer
from app.services.pcm_playback import PcmPlayback, make_pcm_playback

from .gate import refused, safe_path
from .quality_gate import CLEANUP_SECONDS, GAIN, REFERENCE_IDLE_SECONDS, ROUTES, SAMPLE_RATE


EVENTS = (("started", ""), ("terminal", "completed"), ("released", ""))


class _WindowsWavLease:
    """Keep the checked name and bytes stable while Qt owns its path source."""
    def __init__(self, path):
        if os.name != "nt":
            refused("s29_player_platform_refused")
        import ctypes

        from app.services.emergency_files import _native_path
        from app.smoke.paths import _FileAttributeTagInfo, _kernel32

        self._handles = []
        self._kernel = _kernel32
        self.retained = False
        invalid = ctypes.c_void_p(-1).value
        try:
            # FILE_LIST_DIRECTORY makes each ancestor participate in the
            # no-delete sharing check. Opening only the WAV is insufficient
            # to bind the directory name under every Windows rename path.
            for item in (*reversed(path.parents), path):
                directory = item != path
                access = 0x81 if directory else 0x80000000  # LIST_DIRECTORY | READ_ATTRIBUTES / GENERIC_READ
                share = 3 if directory else 1  # FILE_SHARE_READ, plus FILE_SHARE_WRITE for directories
                flags = 0x02200000 if directory else 0x00200000  # OPEN_REPARSE_POINT; BACKUP_SEMANTICS for directories
                handle = self._kernel.CreateFileW(_native_path(item), access, share, None, 3, flags, None)
                if handle in (None, invalid):
                    refused("s29_player_source_lease_refused")
                self._handles.append(handle)
                attrs = _FileAttributeTagInfo()
                if (not self._kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(attrs), ctypes.sizeof(attrs))
                        or attrs.attributes & 0x400 or bool(attrs.attributes & 0x10) != directory):
                    refused("s29_player_source_lease_refused")
                name = ctypes.create_unicode_buffer(32768)
                length = self._kernel.GetFinalPathNameByHandleW(handle, name, len(name), 0)
                if (not 4 < length < len(name) or not name.value.startswith("\\\\?\\")
                        or Path(name.value[4:]) != item):
                    refused("s29_player_source_lease_refused")
        except BaseException:
            self.close()
            raise

    def close(self):
        while self._handles:
            handle = self._handles.pop()
            if not self._kernel.CloseHandle(handle):
                refused("s29_player_return_unconfirmed")


def _read_clip(path, checksum):
    with path.open("rb") as stream:
        raw = stream.read(MAX_WAV_BYTES + 1)
    if len(raw) > MAX_WAV_BYTES or sha256(raw).hexdigest() != checksum:
        refused("s29_player_source_changed")
    with wave.open(BytesIO(raw), "rb") as clip:
        frames = clip.getnframes()
        if (clip.getnchannels(), clip.getsampwidth(), clip.getframerate(), clip.getcomptype()) != (
                1, 2, SAMPLE_RATE, "NONE") or frames <= 0:
            refused("s29_player_format_refused")
        pcm = clip.readframes(frames)
    if len(pcm) != frames * 2:
        refused("s29_player_format_refused")
    return pcm, frames * 1000 // SAMPLE_RATE


class _DeviceWatch:
    def __init__(self, owner, wanted):
        self.wanted = wanted
        self.invalidated = False
        self.monitor = QMediaDevices(owner)
        self.monitor.audioOutputsChanged.connect(self.invalidate)

    def invalidate(self, *_):
        self.invalidated = True

    def device(self):
        current = QMediaDevices.defaultAudioOutput()
        if self.invalidated or bytes(current.id()).hex() != self.wanted:
            self.invalidated = True
            refused("s29_player_device_mismatch")
        matches = [item for item in QMediaDevices.audioOutputs() if bytes(item.id()).hex() == self.wanted]
        if len(matches) != 1:
            self.invalidated = True
            refused("s29_player_device_mismatch")
        return matches[0]


class _Events:
    def __init__(self, clock):
        self.clock = clock
        self.rows = []
        self.failed = False
        self.position_ms = None
        self.pcm_idle_at = None

    def observe(self, kind, outcome=""):
        expected = EVENTS[len(self.rows):len(self.rows) + 1]
        if expected != ((kind, outcome),):
            self.failed = True
            return
        self.rows.append(dict(kind=kind, at=self.clock(), outcome=outcome))

    def position(self, position_ms):
        if position_ms >= 0 and (self.position_ms is None or position_ms > self.position_ms):
            self.position_ms = position_ms


class _Reference:
    """Feed exactly the WAV's PCM bytes to an explicit QAudioSink."""
    def __init__(self, owner, watch, events, pcm, *, join_stream=False):
        fmt = QAudioFormat()
        fmt.setSampleRate(SAMPLE_RATE)
        fmt.setChannelCount(1)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        device = watch.device()
        if not device.isFormatSupported(fmt):
            refused("s29_player_format_unsupported")
        self.events = events
        self.join_stream = join_stream
        self.sink = QAudioSink(device, fmt, owner)
        self.sink.setVolume(GAIN)
        self.buffer = QBuffer(self.sink)
        self.buffer.setData(pcm)
        if not self.buffer.open(QIODevice.OpenModeFlag.ReadOnly):
            refused("s29_player_source_refused")
        self.pending = {"sink", "buffer"}
        self.sink.destroyed.connect(lambda *_: self._released("sink"))
        self.buffer.destroyed.connect(lambda *_: self._released("buffer"))

    def _observe_state(self, state):
        if self.events.failed:
            return
        self.events.position(self.sink.processedUSecs() // 1000)
        count = len(self.events.rows)
        if self.sink.error() != QtAudio.Error.NoError:
            self.events.failed = True
        elif state == QtAudio.State.ActiveState:
            if count == 0:
                self.events.observe("started")
            elif count > 1:
                self.events.failed = True
        elif state == QtAudio.State.IdleState:
            if self.buffer.atEnd() and count == 1:
                self.events.observe("terminal", "completed")
            elif count == 1 or count == 0 and self.buffer.atEnd():
                self.events.failed = True
        elif state != QtAudio.State.StoppedState or count:
            self.events.failed = True

    def start(self, path, playback_id, authorized):
        if not authorized():
            return False
        self.sink.start(self.buffer)
        self._observe_state(self.sink.state())
        return True

    def complete(self, now):
        # PySide6 6.11.1 fails to marshal QAudio::State in stateChanged.
        # The direct getter returns QtAudio.State on this same Qt owner.
        state = self.sink.state()
        self._observe_state(state)
        return (len(self.events.rows) >= 2 and state == QtAudio.State.IdleState
                and now >= self.events.rows[1]["at"] + REFERENCE_IDLE_SECONDS)

    def close(self):
        if len(self.events.rows) == 2 and not self.events.failed:
            # Shutdown is pumped by a new Qt loop. A restart or error can
            # arrive between the final playback poll and intentional Stop.
            try:
                state = self.sink.state()
                self._observe_state(state)
                if state != QtAudio.State.IdleState or not self.buffer.atEnd():
                    self.events.failed = True
            except Exception:
                self.events.failed = True
        if self.join_stream:
            self.sink.reset()
            if self.sink.state() != QtAudio.State.StoppedState:
                refused("s29_player_return_unconfirmed")
        else:
            self.sink.stop()
        self.sink.deleteLater()

    def _released(self, part):
        self.pending.discard(part)
        if not self.pending and len(self.events.rows) == 2:
            self.events.observe("released")

    def cleanup_done(self):
        return not self.pending


class _SelectionObservedPlayer(AudioPlayer):
    """Observe the normal selector without substituting its backend factory."""

    def __init__(self, observe_backend, **kwargs):
        super().__init__(**kwargs)
        self._observe_backend = observe_backend

    def _new_backend(self, path):
        media = super()._new_backend(path)
        self._observe_backend(media)
        return media


class _Gui:
    """Use the production AudioPlayer state and release contracts."""
    def __init__(self, owner, watch, events, playback_id, *, pcm_path=None, normal_selection=False):
        self.events, self.playback_id = events, playback_id
        self.watch = watch
        self.pcm_path = pcm_path
        self.output = QAudioOutput(watch.device(), owner)
        self.output.setVolume(GAIN)
        self.output.deviceChanged.connect(watch.invalidate)
        self.selected_pcm = None
        if normal_selection:
            self.player = _SelectionObservedPlayer(
                self._observe_selection, audio_output=self.output, parent=owner)
        else:
            self.player = AudioPlayer(audio_output=self.output, parent=owner,
                                      media_player_factory=self._media_player)
        self.output.setParent(self.player)
        self.player.playback_attempt_started.connect(lambda event: self._observe("started", event))
        self.player.playback_terminal.connect(lambda event: self._observe("terminal", event, event.outcome))
        self.player.source_released.connect(lambda event: self._observe("released", event))
        self.player.source_release_failed.connect(self._release_failed)
        self.pending = {"player", "output"}
        self.player.destroyed.connect(lambda *_: self.pending.discard("player"))
        self.output.destroyed.connect(lambda *_: self.pending.discard("output"))
        self.destruction_requested = False

    def _observe_selection(self, media):
        self.selected_pcm = isinstance(media, PcmPlayback)
        if self.selected_pcm:
            media.outputIdle.connect(self._pcm_idle)
            media.positionChanged.connect(self.events.position)

    def _media_player(self):
        if self.pcm_path is None:
            media = QMediaPlayer(self.player)
        else:
            media = make_pcm_playback(self.pcm_path, self.output, self.player, clock=self.events.clock)
            if media is None:
                refused("s29_player_format_unsupported")
            media.outputIdle.connect(self._pcm_idle)
        media.positionChanged.connect(self.events.position)
        return media

    def _pcm_idle(self, at):
        if self.events.pcm_idle_at is not None:
            self.events.failed = True
        self.events.pcm_idle_at = at

    def _observe(self, kind, event, outcome=""):
        if event.playback_id != self.playback_id:
            self.events.failed = True
        else:
            self.events.observe(kind, outcome)

    def _release_failed(self, _):
        self.events.failed = True

    def start(self, path, playback_id, authorized):
        def authorize_device():
            if bytes(self.output.device().id()).hex() != self.watch.wanted:
                self.watch.invalidate()
                return False
            if self.selected_pcm is False:
                return False
            return authorized()
        return self.player.play(path, playback_id=playback_id, start_authorized=authorize_device)

    def complete(self, now):
        return len(self.events.rows) == len(EVENTS)

    def close(self):
        self.player.shutdown()
        if self.player.has_retryable_release():
            self.player.retry_pending_releases()

    def cleanup_done(self):
        if not self.destruction_requested and self.player.is_quiescent():
            self.destruction_requested = True
            self.player.deleteLater()
        return not self.pending


def _wait(predicate, deadline, clock):
    """Pump the owning Qt thread through observed completion or deadline."""
    if clock() >= deadline:
        return False
    loop = QEventLoop()
    timer = QTimer()
    timer.setInterval(20)
    errors = []
    reached = False

    def poll():
        nonlocal reached
        try:
            reached = predicate()
            if reached or clock() >= deadline:
                loop.quit()
        except BaseException as error:
            errors.append(error)
            loop.quit()

    timer.timeout.connect(poll)
    timer.start()
    try:
        loop.exec()
    finally:
        timer.stop()
    if errors:
        raise errors[0]
    return reached


def play_once(route, path, *, playback_id, device_id_hex, allowed, deadline, clock=monotonic,
              pcm_comparison=False, normal_selection=False):
    """Internal leaf for the bounded quality runner on the owning Qt thread."""
    if (route not in ROUTES or type(playback_id) is not str or not playback_id
            or normal_selection and (route != "gui" or not pcm_comparison)):
        refused("s29_player_route_refused")
    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        refused("s29_player_owner_refused")
    if clock() >= deadline:
        refused("s29_player_start_refused")
    try:
        path = safe_path(path, exists=True)
        lease = _WindowsWavLease(path)
    except (OSError, ValueError):
        refused("s29_player_source_lease_refused")
    try:
        return _play_leased(app, lease, route, path, playback_id, device_id_hex, allowed, deadline, clock,
                            pcm_comparison=pcm_comparison, normal_selection=normal_selection)
    finally:
        if not lease.retained:
            lease.close()


def _play_leased(app, lease, route, path, playback_id, device_id_hex, allowed, deadline, clock,
                 *, pcm_comparison, normal_selection):
    # Verify the exact retained artifact after acquiring the lease, then keep
    # it through Qt's actual ownership return and the final proof check.
    try:
        permitted = clock() < deadline and allowed() is True
    except Exception:
        permitted = False
    if not permitted:
        refused("s29_player_start_refused")
    try:
        source = _inspect(path)
        pcm, duration_ms = _read_clip(path, source[1])
    except (OSError, ValueError, wave.Error, EOFError):
        refused("s29_player_source_refused")
    owner = QObject(app)
    player = None
    events = _Events(clock)

    def authorized():
        try:
            return (clock() < deadline and allowed() is True and _inspect(path) == source
                    and watch.device() is not None and clock() < deadline)
        except Exception:
            return False

    def completed():
        watch.device()
        return events.failed or player.complete(clock())

    cleanup_started = False

    def cleanup():
        nonlocal cleanup_started
        if not cleanup_started:
            cleanup_started = True
            # Queue deleteLater inside the same loop level that will wait for
            # actual destruction, including when a Qt slot invoked this route.
            player.close()
        return player.cleanup_done()

    try:
        watch = _DeviceWatch(owner, device_id_hex)
        if route == "reference":
            player = _Reference(owner, watch, events, pcm, join_stream=pcm_comparison)
        else:
            player = _Gui(owner, watch, events, playback_id, pcm_path=path if pcm_comparison else None,
                          normal_selection=normal_selection)
        if player.start(path, playback_id, authorized) is not True:
            refused("s29_player_start_refused")
        if not _wait(completed, deadline, clock) or events.failed:
            refused("s29_player_terminal_unconfirmed")
    finally:
        if player is None:
            owner.deleteLater()
        else:
            try:
                if not _wait(cleanup, clock() + CLEANUP_SECONDS, clock):
                    refused("s29_player_return_unconfirmed")
            except BaseException:
                # Leave the same QObject owner alive for outstanding cleanup.
                # Its parent is the application. The caller must stop the trial.
                owner._quality_player = player
                owner._quality_wav_lease = lease
                lease.retained = True
                refused("s29_player_return_unconfirmed")
            owner.deleteLater()
    if events.failed or len(events.rows) != len(EVENTS) or not authorized():
        refused("s29_player_evidence_unconfirmed")
    observation = dict(events=events.rows, duration_ms=duration_ms,
                       position_ms=events.position_ms, owner_returned=True)
    if route == "gui" and pcm_comparison:
        observation["pcm_idle_at"] = events.pcm_idle_at
    return observation
