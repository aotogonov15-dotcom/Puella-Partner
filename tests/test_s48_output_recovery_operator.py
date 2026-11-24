"""Synthetic device/Native leaves over the one-session S48 GUI composition."""

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic
from types import SimpleNamespace
import wave

import pytest
from PySide6 import QtMultimedia
from PySide6.QtCore import QObject, QTimer
import shiboken6

from app.normal.audio import _inspect
from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.native_peer import offline_native_peer_factory
from app.normal.tts_worker import TtsWorkerError
from app.services import audio_player
from app.services.pcm_playback import PcmPlayback
from app.s11 import gate, output_recovery_operator as operator, quality_players
from app.s11.output_recovery_ledger import OutputRecoveryLedger
from test_audio_tail_quality_players import no_live_io as audio_leaves
from test_s11_operator import no_live_io
from test_s40_reference_audio import make_wav


@pytest.mark.parametrize("fault", [None, "terminal_first", "endpoint_after_poll", "terminal_only",
                                   "terminal_other", "early", "wrong_endpoint", "during_post",
                                   "offline_notification", "before_offline_send", "off_notification",
                                   "off_route_change", "stale", "format"])
def test_s48_ordinary_gui_with_stock_qt_and_isolated_leaves(qapp, tmp_path, monkeypatch, audio_leaves, no_live_io, fault):
    devices = audio_leaves
    success = fault in (None, "terminal_first", "endpoint_after_poll", "off_notification", "off_route_change")
    if fault == "terminal_only":
        monkeypatch.setattr(operator, "DISCONNECT_CONFIRM_SECONDS", .25, raising=False)
    monkeypatch.setattr(QtMultimedia, "QMediaDevices", quality_players.QMediaDevices)
    monkeypatch.setattr(QtMultimedia, "QAudioOutput", quality_players.QAudioOutput)

    class TestMedia(quality_players.QMediaPlayer):
        PlaybackState = QtMultimedia.QMediaPlayer.PlaybackState
        MediaStatus = QtMultimedia.QMediaPlayer.MediaStatus

    monkeypatch.setattr(audio_player, "QMediaPlayer", TestMedia)
    devices.update(supported=fault != "format", pcm_mode=True, raw_mode="held_active")
    exact, alternate = b"trial-device", b"alternate"
    device_id = exact.hex()
    root = tmp_path / "pilot"
    evidence = root / "evidence"
    evidence.mkdir(parents=True)
    source = make_wav(tmp_path / "isolated-reference.wav")
    pin = gate.FilePin(str(source), source.stat().st_size, sha256(source.read_bytes()).hexdigest())
    scope = dict(paths=dict(run_root=str(root), evidence=str(evidence), normal_store=str(root / "chat"),
                            worker_root=str(root / "workers"), private_reference_input=str(source)),
                 output=dict(device_id_hex=device_id, device_id_sha256=sha256(exact).hexdigest(),
                             fallback=False, application_gain=.05),
                 reference=dict(character_id="s1-akari", source=dict(sha256=pin.sha256, bytes=pin.bytes)),
                 phases=[])
    for phase, endpoint in enumerate(("connected", "disconnected", "reconnected"), 1):
        segments = [dict(kind="narration", text="ノートを開きます。")]
        if phase == 1:
            segments.append(dict(kind="quote", text="これは引用。"))
        segments.append(dict(kind="speech", text=f"{phase} 件目の台詞です。確認します。"))
        scope["phases"].append(dict(step=phase, state=endpoint, segments=segments, mock_posts=1,
                                    synth_attempts=int(phase != 2), playback_attempts=int(phase != 2)))
    digest = sha256(canonical(scope)).hexdigest()
    plans = tuple(SimpleNamespace(clip=phase, lane=f"{phase}-A", fingerprint=str(phase) * 64, settings=None,
                  launch=replace(synthetic_launch_spec(output_root=root / "chat" / "audio"),
                                 work_root=str(root / "workers" / f"{phase}-A")),
                  device_id_hex=device_id, reference_file=pin) for phase in (1, 3))
    deadline = monotonic() + 120
    supervisor = OutputRecoveryLedger(root, digest)
    supervisor.begin_launch(1, deadline=deadline)
    ledger = OutputRecoveryLedger(root, digest)
    ledger.admit_gui(deadline=deadline)
    allow_worker_return = Event()
    post_blocked, allow_post = Event(), Event()
    native_objects, delayed_backends = [], []
    hold_old = fault in (None, "during_post", "offline_notification")
    holds = {"backend": hold_old}

    def deferred_delete(backend):
        if holds["backend"]:
            delayed_backends.append(backend)
        else:
            QObject.deleteLater(backend)

    monkeypatch.setattr(PcmPlayback, "deleteLater", deferred_delete)
    original_connect = operator._FixtureBackend.connect_tcp

    def held_post(backend, *args, **kwargs):
        stream = original_connect(backend, *args, **kwargs)
        if fault in ("during_post", "offline_notification") and backend.phase.index == 2:
            post_blocked.set()
            assert allow_post.wait(5)
        return stream

    monkeypatch.setattr(operator._FixtureBackend, "connect_tcp", held_post)

    class Native:
        plan = plans[0]
        live = False

        def __init__(self, authorize_generation):
            self.authorize_generation = authorize_generation
            self.closed = self.failure = False
            self.peers, self.frames, self.results = [], [], {}

        def check(self):
            assert not self.closed
            ledger.check()

        def fail(self, code):
            self.failure = code
            ledger.fail()

        def peer_factory(self, launch):
            self.check()
            assert launch == plans[0].launch and all(peer.returned for peer in self.peers)
            plan = plans[len(self.peers)]
            clip = plan.clip
            ledger.reserve("native", clip, lane_sha256=plan.fingerprint)
            observer = OutputRecoveryLedger(root, digest)
            observer.observe(1, deadline=deadline, next_clip=clip, lane_sha256=plan.fingerprint)
            peer = offline_native_peer_factory(plan.launch)
            self.peers.append(peer)
            request, close = peer.request, peer.close

            def observed(frame, cancel_event=None):
                self.frames.append(frame)
                if frame["type"] != "generate":
                    return request(frame, cancel_event)
                saved = gate.decode(gate.read_bounded(evidence / f"saved-{clip}.json"))
                assert self.authorize_generation(clip, frame) == sha256(canonical(saved)).hexdigest()
                frame_sha = sha256(canonical(frame)).hexdigest()
                ledger.reserve("generate", clip, frame_sha256=frame_sha)
                observer.verify_generation(clip, frame_sha256=frame_sha)
                response = request(frame, cancel_event)
                path = Path(frame["output_path"])
                with wave.open(str(path), "wb") as stream:
                    stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
                    stream.writeframes(b"\x00\0" * 4800)
                identity, wav_sha = _inspect(path)
                self.results[clip] = dict(clip=clip, output_path_sha256=operator._digest(str(path)),
                                          file_bytes=identity[2], wav_sha256=wav_sha)
                return response

            def deferred_close():
                if clip == 1 and hold_old:
                    assert allow_worker_return.wait(6)
                return close()

            peer.request, peer.close = observed, deferred_close
            return peer

        def generation_result(self, clip):
            return self.results[clip]

        @property
        def lanes_returned(self):
            return tuple(plan.lane for peer, plan in zip(self.peers, plans) if peer.returned)

        def verify_completed(self):
            return self.lanes_returned

    @contextmanager
    def native_factory(_plans, approvals, _ledger, *, authorize_generation):
        assert _plans == plans and approvals == () and _ledger is ledger
        native = Native(authorize_generation)
        native_objects.append(native)
        try:
            yield native
        finally:
            native.closed = all(peer.returned for peer in native.peers)

    def set_route(default, ids):
        devices.update(reported_id=default, available_ids=ids)
        for monitor in devices["monitors"]:
            if shiboken6.isValid(monitor):
                monitor.audioOutputsChanged.emit()

    def finish_sink():
        sink = devices["raw"]
        sink._finish(sink.buffer)

    checked, errors = set(), []
    last_reset = None
    sent = ("  今日の予定は？  ", "切断中にも送れますか？", "復帰を確認します。")

    if fault == "endpoint_after_poll":
        normal_poll = operator.NormalController.poll

        def disappear_after_audio_poll(controller):
            normal_poll(controller)
            if isinstance(controller, operator._Controller) and "first" in checked and "endpoint_seen" not in checked:
                assert controller.audio.enabled
                checked.add("endpoint_seen")
                # The pilot's observation sees the loss before Qt's next audio poll.
                devices.update(reported_id=alternate, available_ids=[alternate])

        monkeypatch.setattr(operator.NormalController, "poll", disappear_after_audio_poll)

    def return_sources():
        holds["backend"] = False
        for backend in delayed_backends:
            if shiboken6.isValid(backend):
                QObject.deleteLater(backend)
        delayed_backends.clear()
        allow_worker_return.set()
        allow_post.set()

    def drive():
        nonlocal last_reset
        window = next((w for w in qapp.topLevelWidgets() if isinstance(w, operator._Window) and w.isVisible()), None)
        if window is None:
            return
        c, p = window.controller, window.controller.pilot
        try:
            assert c.mode == "http-offline" and not c.api_enabled and not window.provider_box.isEnabled()
            if p.failure or c.closing:
                return_sources()
            elif window.audio_toggle_button.isEnabled():
                assert not c.audio.enabled and c.audio.physically_closed
                if p.state == "third_enable":
                    assert not (evidence / "reconnect-off.json").exists()
                    assert ledger.counts()["playback_attempts"] == 1 and len(native_objects[0].peers) == 1
                    if fault in ("off_notification", "off_route_change") and "ready_reset" not in checked:
                        checked.add("ready_reset")
                        last_reset = p.clock()
                        if fault == "off_notification":
                            # Qt can report the same default again after the button appeared.
                            set_route(exact, [exact, alternate])
                        else:
                            # The click must recheck even if Qt hasn't delivered the signal.
                            devices.update(reported_id=alternate, available_ids=[exact, alternate])
                            window.audio_toggle_button.click()
                        assert not p.failure and not c.audio.enabled and not window.audio_toggle_button.isEnabled()
                        assert p.off_since is None and not (evidence / "reconnect-off.json").exists()
                        return
                    if last_reset is not None:
                        assert p.clock() - last_reset >= 3
                window.audio_toggle_button.click()
            elif c.can_send and p.state in ("first_ready", "disconnected", "third_ready"):
                if p.state == "disconnected" and fault == "before_offline_send":
                    set_route(alternate, [alternate])
                    return
                if p.state == "disconnected" and hold_old:
                    assert c.audio.busy and not c.audio.physically_closed and not window.audio_toggle_button.isEnabled()
                    assert p.players[0].path.exists() and not native_objects[0].peers[0].returned
                    checked.add("send_while_old_returns")
                window.editor.setPlainText("あ" * 121)
                assert not window.send_button.isEnabled() and not c.send("あ" * 121)
                window.editor.setPlainText(sent[len(p.inputs)])
                assert window.send_button.isEnabled() and not window.editor.isReadOnly()
                window.send_button.click()
            elif p.state == "first_turn" and p.players[0].events == [("started", "")] and "first" not in checked:
                devices["raw"]._progress = 50_000
                if p.players[0].last_progress is None:
                    return
                checked.add("first")
                if fault == "early":
                    finish_sink()
                elif fault == "wrong_endpoint":
                    set_route(alternate, [exact, alternate])
                elif fault in ("terminal_first", "terminal_only"):
                    # The sink stops before Windows removes AW920H from the list.
                    devices["raw"]._set_state(QtMultimedia.QtAudio.State.StoppedState)
                elif fault == "terminal_other":
                    owner = p.players[0].inner.player
                    owner._request_terminal(owner._current, "failed", "synthetic watchdog failure")
                elif fault != "endpoint_after_poll":
                    set_route(alternate, [alternate])
            elif p.state == "confirm_disconnect" and fault in ("terminal_first", "terminal_only"):
                assert not c.audio.enabled and not c.can_send and not window.audio_toggle_button.isEnabled()
                assert ledger.counts()["playback_attempts"] == 1
                if "terminal_wait" not in checked:
                    checked.add("terminal_wait")
                    if fault == "terminal_first":
                        # Later than the freshness bound for sampling active PCM.
                        QTimer.singleShot(200, lambda: set_route(alternate, [alternate]))
            elif post_blocked.is_set() and "post_checked" not in checked:
                checked.add("post_checked")
                if fault == "during_post":
                    set_route(exact, [exact, alternate])
                set_route(alternate, [alternate])
                return_sources()
            elif p.state == "wait_restore":
                assert not window.audio_toggle_button.isEnabled()
                if "restored" not in checked:
                    checked.add("restored")
                    set_route(alternate, [exact, alternate])
                    assert not p.failure and p.off_since is None
                    set_route(exact, [exact, alternate])
                    if fault is None:
                        assert not c.audio.physically_closed and p.off_since is None
                    return_sources()
                elif fault == "off_route_change" and "ready_reset" in checked and "default_restored" not in checked:
                    checked.add("default_restored")
                    set_route(exact, [exact, alternate])
            elif p.state == "off_window":
                assert not c.audio.enabled and not window.audio_toggle_button.isEnabled() and not c.can_send
                assert not (evidence / "reconnect-off.json").exists()
                if fault == "stale" and "injected" not in checked:
                    checked.add("injected")
                    old = p.players[0]
                    old.inner.events.append(("started", old.playback_id, ""))
                elif fault == "off_notification" and "injected" not in checked:
                    checked.add("injected")
                    last_reset = p.clock()
                    set_route(exact, [exact, alternate])
                    assert not p.failure and p.off_since is None
            elif p.state == "third_turn" and p.players[-1].events == [("started", "")] and "third" not in checked:
                checked.add("third")
                finish_sink()
            elif p.state == "listen":
                window.heard_button.click()
            elif p.completed:
                window.close_button.click()
        except Exception as error:
            errors.append(error)
            return_sources()
            p.fail("s48_test_driver_failed")

    timer = QTimer()
    timer.timeout.connect(drive)
    watchdog = QTimer()
    watchdog.setSingleShot(True)

    def timeout():
        return_sources()
        for window in qapp.topLevelWidgets():
            if window.isVisible() and isinstance(window, operator._Window):
                window.controller.pilot.fail("s48_test_watchdog")

    watchdog.timeout.connect(timeout)
    timer.start(5)
    watchdog.start(15000)
    try:
        def run():
            return operator.run_output_recovery_gui_modelled(scope, plans, ledger, scope_sha256=digest,
                native_factory=native_factory, device_reader=operator._qt_device_snapshot,
                player_factory=operator._QtPlayer, monitor_factory=QtMultimedia.QMediaDevices)

        if not success:
            expected = {"early": "s48_first_playback_ended_before_disconnect", "wrong_endpoint": "s48_unexpected_output",
                        "terminal_only": "s48_disconnect_confirmation_timeout",
                        "terminal_other": "s48_first_playback_ended_before_disconnect",
                        "during_post": "s48_required_absence_lost", "offline_notification": "s48_required_absence_lost",
                        "before_offline_send": "s48_required_absence_lost",
                        "stale": "s48_playback_outcome_unconfirmed",
                        "format": "s48_play_format_unconfirmed"}[fault]
            with pytest.raises(TtsWorkerError, match=expected):
                run()
            assert (evidence / "ledger" / "fault.json").is_file()
            assert len(native_objects[0].peers) == 1 and devices["starts"] == (["pcm"] if fault != "format" else [])
            assert not (evidence / "saved-3.json").exists()
            if fault == "terminal_only":
                assert "terminal_wait" in checked and not (evidence / "saved-2.json").exists()
        else:
            proof = run()
            assert proof["fixture_posts"] == 3 and proof["native_closed"] and proof["listener_heard_new_speech"]
            assert proof["listener_heard_initial_speech"] and proof["old_speech_absent_while_off"]
            assert proof["disconnect_initiated_during_playback"]
            assert proof["disconnected_save"]["endpoint_absent_from_acceptance_to_commit"]
            assert proof["reconnect_off"]["elapsed_us"] >= 3_000_000
            assert "restored" in checked
            if fault is None:
                assert "send_while_old_returns" in checked
            elif fault == "terminal_first":
                assert "terminal_wait" in checked and proof["disconnect"]["confirmation_delay_us"] >= 120_000
                assert proof["disconnect"]["observation_order"] == "terminal_first"
            elif fault == "endpoint_after_poll":
                assert "endpoint_seen" in checked and proof["disconnect"]["observation_order"] == "endpoint_first"
            else:
                assert "ready_reset" in checked
                assert ("injected" if fault == "off_notification" else "default_restored") in checked
            assert [item["clip"] for item in proof["playbacks"]] == [1, 3]
            assert [item["terminal"] for item in proof["playbacks"]] == [
                "failed" if fault == "terminal_first" else "cancelled", "completed"]
            generated = [frame["text"] for frame in native_objects[0].frames if frame["type"] == "generate"]
            assert generated == [scope["phases"][i]["segments"][-1]["text"] for i in (0, 2)]
            assert devices["starts"] == ["pcm", "pcm"] and set(devices["outputs"]) == {.05}
            assert not any(text.strip() in path.read_text(encoding="utf-8") for text in sent
                           for path in evidence.rglob("*.json"))
        assert not errors
        assert native_objects[0].closed and not list((root / "chat" / "audio").rglob("*.wav"))
    finally:
        return_sources()
        timer.stop()
        watchdog.stop()
