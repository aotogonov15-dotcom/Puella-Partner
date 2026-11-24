import os
from pathlib import Path
from time import monotonic
import wave

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QObject, QTimer, Signal
from PySide6.QtMultimedia import QMediaPlayer, QtAudio

from app.normal.tts_worker import TtsWorkerError
from app.s11 import quality_players
from app.services import pcm_playback
from app.services.audio_player import AudioPlayer
from test_audio_player import FakeMediaPlayer


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "approved.wav"
    pcm = b"\x00\x01" * 4800
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        stream.writeframes(pcm)
    return path, pcm


@pytest.fixture
def no_live_io(monkeypatch):
    return install_mock_audio(monkeypatch)


def install_mock_audio(monkeypatch):
    data = dict(starts=[], stops=[], outputs=[], monitors=[], opened=[], reported_id=b"trial-device",
                available_ids=None,
                supported=True, lose_endpoint=False, sink_delete=True, media_delete_delay=0, raw_mode=None,
                on_source=lambda path: None, pcm_mode=False, reset_fails=False)

    class Device:
        def __init__(self, identity):
            self.identity = identity

        def id(self):
            return self.identity

        def __eq__(self, other):
            return isinstance(other, Device) and self.id() == other.id()

        def isFormatSupported(self, fmt):
            data["format"] = fmt.sampleRate(), fmt.channelCount(), fmt.bytesPerSample()
            return data["supported"]

    class Devices(QObject):
        audioOutputsChanged = Signal()

        def __init__(self, parent):
            super().__init__(parent)
            data["monitors"].append(self)

        @staticmethod
        def audioOutputs():
            available = data["available_ids"]
            return [Device(value) for value in ([data["reported_id"]] if available is None else available)]

        @staticmethod
        def defaultAudioOutput():
            return Device(data["reported_id"])

    class Output(QObject):
        deviceChanged = Signal()
        volumeChanged = Signal(float)
        mutedChanged = Signal(bool)

        def __init__(self, device, owner):
            super().__init__(owner)
            self._device = device
            self._volume = 1.0
            self._muted = False

        def volume(self):
            return self._volume

        def isMuted(self):
            return self._muted

        def setMuted(self, muted):
            self._muted = muted
            self.mutedChanged.emit(muted)

        def setVolume(self, gain):
            data["outputs"].append(gain)
            self._volume = gain
            self.volumeChanged.emit(gain)

        def device(self):
            return self._device

    class RawSink(QObject):
        @property
        def stateChanged(self):
            raise TypeError("QAudio::State signal argument cannot be converted")

        def __init__(self, device, fmt, owner):
            super().__init__(owner)
            self._state = QtAudio.State.StoppedState
            self._progress = 0
            data["raw"] = self

        def setVolume(self, gain):
            data["outputs"].append(gain)

        def state(self):
            return self._state

        def _set_state(self, state):
            self._state = state

        def start(self, buffer):
            data["starts"].append("pcm" if data["pcm_mode"] else "reference")
            self.buffer = buffer
            if data["raw_mode"] == "held_active":
                self._set_state(QtAudio.State.ActiveState)
                return
            if data["raw_mode"] == "idle_without_start":
                self._finish(buffer)
                return
            if data["raw_mode"] == "delayed_active":
                QTimer.singleShot(0, lambda: self._begin(buffer, 60))
                return
            self._begin(buffer, 0)

        def _begin(self, buffer, delay):
            self._set_state(QtAudio.State.ActiveState)
            QTimer.singleShot(delay, lambda: self._finish(buffer))

        def _finish(self, buffer):
            if data["raw_mode"] != "early_idle":
                data["opened"].append(bytes(buffer.readAll()))
            self._progress = {"missing_frame": 99_979, "extra_frame": 100_020}.get(data["raw_mode"], 100_000)
            self._set_state(QtAudio.State.StoppedState if data["raw_mode"] == "stopped"
                            else QtAudio.State.IdleState)
            if data["lose_endpoint"]:
                data["monitors"][-1].audioOutputsChanged.emit()
            if data["raw_mode"] == "restarted":
                QTimer.singleShot(100, lambda: self._set_state(QtAudio.State.ActiveState))

        def error(self):
            if data["raw_mode"] == "error" and self._state == QtAudio.State.IdleState:
                return QtAudio.Error.IOError
            return QtAudio.Error.NoError

        def processedUSecs(self):
            return self._progress

        def stop(self):
            data["stops"].append("reference")
            self._set_state(QtAudio.State.StoppedState)

        def reset(self):
            data["stops"].append("pcm" if data["pcm_mode"] else "reference_reset")
            assert self.buffer.isOpen()
            if data["reset_fails"]:
                raise RuntimeError("reset failed")
            self._set_state(QtAudio.State.StoppedState)

        def deleteLater(self):
            if data["sink_delete"]:
                super().deleteLater()

    class Media(FakeMediaPlayer):
        def __init__(self, owner):
            super().__init__()
            self.setParent(owner)

        def setSource(self, source):
            super().setSource(source)
            if not source.isEmpty():
                path = Path(source.toLocalFile())
                data["on_source"](path)
                data["opened"].append(path)

        def play(self):
            data["starts"].append("gui")
            super().play()
            QTimer.singleShot(0, self._complete)

        def _complete(self):
            self.positionChanged.emit(100)
            if data["lose_endpoint"]:
                data["monitors"][-1].audioOutputsChanged.emit()
            self.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)

        def stop(self):
            data["stops"].append("gui")
            super().stop()

        def deleteLater(self):
            if data["media_delete_delay"]:
                QTimer.singleShot(data["media_delete_delay"], lambda: QObject.deleteLater(self))
            else:
                QObject.deleteLater(self)

    monkeypatch.setattr(quality_players, "QMediaDevices", Devices)
    monkeypatch.setattr(quality_players, "QAudioOutput", Output)
    monkeypatch.setattr(quality_players, "QAudioSink", RawSink)
    monkeypatch.setattr(pcm_playback, "QAudioSink", RawSink)
    data["make_output"] = lambda owner: Output(Devices.defaultAudioOutput(), owner)
    monkeypatch.setattr(quality_players, "QMediaPlayer", Media)
    if os.name != "nt":
        class FakeLease:
            def __init__(self, path):
                self.retained = False

            def close(self):
                pass

        monkeypatch.setattr(quality_players, "_WindowsWavLease", FakeLease)
    return data


def play(route, path, *, permit=lambda: True, seconds=2.0):
    return quality_players.play_once(route, path, playback_id="sample", device_id_hex=b"trial-device".hex(),
                                     allowed=permit, deadline=monotonic() + seconds)


@pytest.mark.parametrize("route", ["reference", "gui"])
def test_route_plays_bound_sample_and_observes_release(qapp, no_live_io, clip, route):
    path, pcm = clip
    report = play(route, path)
    assert no_live_io["starts"] == [route]
    assert no_live_io["outputs"] == [0.05]
    assert no_live_io["opened"] == ([pcm] if route == "reference" else [path])
    assert report["owner_returned"] is True
    assert report["duration_ms"] == report["position_ms"] == 100
    assert [(row["kind"], row["outcome"]) for row in report["events"]] == list(quality_players.EVENTS)
    stamps = [row["at"] for row in report["events"]]
    assert stamps == sorted(stamps) and path.is_file()
    if route == "reference":
        assert no_live_io["format"] == (48000, 1, 2)
        assert stamps[2] - stamps[1] >= 0.5


@pytest.mark.parametrize("route", ["reference", "gui"])
def test_output_change_latches_failure_even_when_same_id_seen_again(qapp, no_live_io, clip, route):
    no_live_io["lose_endpoint"] = True
    with pytest.raises(TtsWorkerError, match="device_mismatch"):
        play(route, clip[0])
    assert no_live_io["starts"] == no_live_io["stops"] == [route]
    assert clip[0].is_file()


def test_reference_refuses_unsupported_exact_format_and_does_not_fallback(qapp, no_live_io, clip):
    no_live_io["supported"] = False
    with pytest.raises(TtsWorkerError, match="format_unsupported"):
        play("reference", clip[0])
    assert not no_live_io["starts"] and not no_live_io["outputs"]


def test_reference_allows_asynchronous_start_observed_by_getter(qapp, no_live_io, clip):
    no_live_io["raw_mode"] = "delayed_active"
    result = play("reference", clip[0])
    assert result["owner_returned"] is True


@pytest.mark.parametrize("mode", ["idle_without_start", "early_idle", "stopped", "error", "restarted"])
def test_reference_requires_active_eof_and_idle_without_error(qapp, no_live_io, clip, mode):
    no_live_io["raw_mode"] = mode
    with pytest.raises(TtsWorkerError, match="terminal_unconfirmed"):
        play("reference", clip[0])
    assert no_live_io["starts"] == no_live_io["stops"] == ["reference"]


@pytest.mark.parametrize("late_change", ["active", "error"])
def test_reference_rechecks_state_before_intentional_stop(qapp, no_live_io, clip, monkeypatch, late_change):
    complete = quality_players._Reference.complete

    def invalidate():
        if late_change == "active":
            no_live_io["raw"]._set_state(QtAudio.State.ActiveState)
        else:
            no_live_io["raw_mode"] = "error"

    def complete_with_late_change(player, now):
        finished = complete(player, now)
        if finished:
            QTimer.singleShot(0, invalidate)
        return finished

    monkeypatch.setattr(quality_players._Reference, "complete", complete_with_late_change)
    with pytest.raises(TtsWorkerError, match="evidence_unconfirmed"):
        play("reference", clip[0])
    assert no_live_io["starts"] == no_live_io["stops"] == ["reference"]
    with clip[0].open("r+b"):
        pass


@pytest.mark.parametrize("route", ["reference", "gui"])
def test_source_change_at_authority_recheck_refuses_actual_start(qapp, no_live_io, clip, route):
    path, _ = clip
    approvals = 0

    def permit():
        nonlocal approvals
        approvals += 1
        if approvals == 2:
            with path.open("r+b") as stream:
                stream.seek(-1, 2)
                stream.write(b"\x02")
        return True

    with pytest.raises(TtsWorkerError, match="start_refused"):
        play(route, path, permit=permit)
    assert not no_live_io["starts"]


@pytest.mark.skipif(os.name != "nt", reason="Win32 sharing and rename behavior")
def test_gui_setsource_cannot_write_or_swap_the_wav_or_its_parent(qapp, no_live_io, clip):
    path, _ = clip
    old = path.read_bytes()
    replacement = path.with_name("replacement.wav")
    replacement.write_bytes(old[:-1] + b"\x02")
    other_directory = path.parent.with_name(path.parent.name + "-moved")
    attempted = []

    def permitted():
        with pytest.raises(PermissionError):
            with path.open("r+b"):
                pass
        return True

    def adversary(name):
        assert name == path and permitted()
        with pytest.raises(PermissionError):
            replacement.replace(name)
        with pytest.raises(PermissionError):
            name.parent.rename(other_directory)
        assert name.read_bytes() == old
        attempted.append(True)

    no_live_io["on_source"] = adversary
    assert play("gui", path, permit=permitted)["owner_returned"] is True
    assert attempted == [True]
    assert path.read_bytes() == old and replacement.is_file() and not other_directory.exists()
    # A real lease was held for playback and completed release only.
    with path.open("r+b"):
        pass


def test_cleanup_timeout_never_claims_owner_return(qapp, no_live_io, clip, monkeypatch):
    no_live_io["sink_delete"] = False
    monkeypatch.setattr(quality_players, "CLEANUP_SECONDS", 0.06)
    try:
        with pytest.raises(TtsWorkerError, match="return_unconfirmed"):
            play("reference", clip[0])
        assert no_live_io["starts"] == no_live_io["stops"] == ["reference"]
        assert clip[0].is_file()
        if os.name == "nt":
            with pytest.raises(PermissionError):
                with clip[0].open("r+b"):
                    pass
    finally:
        owner = no_live_io["raw"].parent()
        lease = owner._quality_wav_lease
        owner.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        lease.close()


def test_gui_waits_for_natural_release_before_closing_its_owner(qapp, no_live_io, clip, monkeypatch):
    no_live_io["media_delete_delay"] = 90
    finished = []
    close = quality_players._Gui.close

    def record_close(player):
        finished.append([event["kind"] for event in player.events.rows])
        close(player)

    monkeypatch.setattr(quality_players._Gui, "close", record_close)
    assert play("gui", clip[0])["owner_returned"] is True
    assert finished == [["started", "terminal", "released"]]


@pytest.mark.parametrize("route", ["reference", "gui"])
def test_owner_returns_when_route_starts_inside_running_qt_loop(qapp, no_live_io, clip, route):
    result = []
    loop = QEventLoop()

    def run():
        try:
            result.append(play(route, clip[0]))
        except TtsWorkerError as error:
            result.append(error)
        finally:
            loop.quit()

    QTimer.singleShot(0, run)
    loop.exec()
    assert len(result) == 1 and isinstance(result[0], dict), result
    assert result[0]["owner_returned"] is True


def test_pcm_gui_uses_exact_frames_and_releases_after_idle(qapp, no_live_io, clip):
    path, pcm = clip
    no_live_io["pcm_mode"] = True
    result = quality_players.play_once(
        "gui", path, playback_id="sample", device_id_hex=b"trial-device".hex(),
        allowed=lambda: True, deadline=monotonic() + 2, pcm_comparison=True)
    assert no_live_io["starts"] == no_live_io["stops"] == ["pcm"]
    assert no_live_io["opened"] == [pcm]
    started, terminal, released = result["events"]
    assert started["at"] <= result["pcm_idle_at"]
    assert result["pcm_idle_at"] + pcm_playback.PCM_SETTLE_SECONDS <= terminal["at"] <= released["at"]
    assert result["owner_returned"] and result["position_ms"] == result["duration_ms"] == 100


@pytest.mark.parametrize("mode", ["missing_frame", "extra_frame", "early_idle", "error", "restarted", "stopped"])
def test_pcm_gui_refuses_early_or_unstable_finish(qapp, no_live_io, clip, mode):
    no_live_io.update(pcm_mode=True, raw_mode=mode)
    with pytest.raises(TtsWorkerError, match="s29_player_terminal_unconfirmed"):
        quality_players.play_once(
            "gui", clip[0], playback_id="sample", device_id_hex=b"trial-device".hex(),
            allowed=lambda: True, deadline=monotonic() + 2, pcm_comparison=True)
    assert no_live_io["starts"] == no_live_io["stops"] == ["pcm"]


def test_pcm_gui_no_fallback_for_unsupported_output(qapp, no_live_io, clip):
    no_live_io["supported"] = False
    with pytest.raises(TtsWorkerError, match="s29_player_start_refused"):
        quality_players.play_once(
            "gui", clip[0], playback_id="sample", device_id_hex=b"trial-device".hex(),
            allowed=lambda: True, deadline=monotonic() + 2, pcm_comparison=True)
    assert no_live_io["starts"] == []


@pytest.mark.parametrize("failed_reset", [False, True])
def test_normal_pcm_stop_during_settle_preserves_release_ownership(qapp, no_live_io, clip, monkeypatch, failed_reset):
    from app.services import audio_player

    monkeypatch.setattr(audio_player, "sys", type("Windows", (), {"platform": "win32"}))
    no_live_io.update(pcm_mode=True, raw_mode="held_active", reset_fails=failed_reset)
    output = no_live_io["make_output"](qapp)
    player = AudioPlayer(audio_output=output)
    output.setParent(player)
    terminal = []
    releases = []
    player.playback_terminal.connect(terminal.append)
    player.source_released.connect(releases.append)

    assert player.play(clip[0], playback_id="saying")
    no_live_io["raw"]._finish(no_live_io["raw"].buffer)
    player._current.backend._poll()
    assert player._current.backend._idle_at is not None
    assert not terminal and not releases
    output.setVolume(0.07)
    output.setMuted(True)
    assert no_live_io["outputs"][-2:] == [0.07, 0.0]

    player.stop(playback_id="saying")
    assert [row.outcome for row in terminal] == ["cancelled"]
    assert not releases and player.owns_playback_responsibility("saying")
    if failed_reset:
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not releases and player.has_retryable_release()
        no_live_io["reset_fails"] = False
        player.retry_pending_releases()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert [row.playback_id for row in releases] == ["saying"]
    assert player.is_quiescent()


def test_pcm_rejects_nonaligned_header_for_fallback(qapp, no_live_io, clip):
    path, _ = clip
    raw = bytearray(path.read_bytes())
    raw[34] = 15
    path.write_bytes(raw)
    assert pcm_playback.make_pcm_playback(path, no_live_io["make_output"](qapp), qapp) is None
    assert "raw" not in no_live_io


def test_pcm_idle_settle_does_not_trip_short_progress_watchdog(qapp, no_live_io, clip, monkeypatch):
    from app.services import audio_player

    monkeypatch.setattr(audio_player, "sys", type("Windows", (), {"platform": "win32"}))
    no_live_io["pcm_mode"] = True
    player = AudioPlayer(audio_output=no_live_io["make_output"](qapp), progress_watchdog_ms=140)
    outcomes = []
    player.playback_terminal.connect(lambda record: outcomes.append(record.outcome))
    assert player.play(clip[0], playback_id="settle")
    assert quality_players._wait(player.is_quiescent, monotonic() + 1.5, monotonic)
    assert outcomes == ["completed"]
    assert no_live_io["stops"] == ["pcm"]


def test_r3_reference_joins_stream_before_releasing(qapp, no_live_io, clip):
    result = quality_players.play_once(
        "reference", clip[0], playback_id="sample", device_id_hex=b"trial-device".hex(),
        allowed=lambda: True, deadline=monotonic() + 2, pcm_comparison=True)
    assert no_live_io["starts"] == ["reference"]
    assert no_live_io["stops"] == ["reference_reset"]
    assert result["owner_returned"] and result["events"][-1]["kind"] == "released"
