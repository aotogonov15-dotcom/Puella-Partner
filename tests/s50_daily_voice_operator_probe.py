"""The S50 runner with real GUI/storage/ledger and isolated HTTP/audio leaves."""

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import wave

from PySide6 import QtMultimedia
from PySide6.QtCore import QObject, QTimer
import shiboken6

from app.normal.audio import _inspect
from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.native_peer import offline_native_peer_factory
from app.services import audio_player
from app.services.pcm_playback import PcmPlayback
from app.s11 import gate, quality_players, s50_daily_voice_operator as operator
from app.s11.s50_daily_voice_ledger import S50DailyVoiceLedger
from scripts import s50_daily_voice_pilot as runner
from test_audio_tail_quality_players import no_live_io as audio_leaves
from test_s11_operator import no_live_io


EXACT_OUTPUT = b"synthetic-device"


def modelled_scope(root, source):
    pin = gate.FilePin(str(source), source.stat().st_size, sha256(source.read_bytes()).hexdigest())
    scope = dict(paths=dict(run_root="outputs/" + root.name), output=dict(device_id_hex=EXACT_OUTPUT.hex()),
                 source=dict(sha256=pin.sha256, bytes=pin.bytes), phases=[])
    for index, action in enumerate(operator._ACTIONS, 1):
        scope["phases"].append(dict(index=index, launch=1 if index <= 2 else 2, audio_action=action,
            user=f"{index}件目の固定入力です。", history_pairs=index - 1, input_tokens=900, output_tokens=72,
            segments=[dict(kind="narration", text="観測ノートを開く。"), dict(kind="quote", text="受付は北門です。"),
                      dict(kind="speech", text=f"{index}件目の本人発話です。")]))
    return pin, scope, sha256(canonical(scope)).hexdigest()


def test_operator_process(qapp, monkeypatch, audio_leaves, no_live_io):
    devices = audio_leaves
    monkeypatch.setattr(QtMultimedia, "QMediaDevices", quality_players.QMediaDevices)
    monkeypatch.setattr(QtMultimedia, "QAudioOutput", quality_players.QAudioOutput)

    class TestMedia(quality_players.QMediaPlayer):
        PlaybackState = QtMultimedia.QMediaPlayer.PlaybackState
        MediaStatus = QtMultimedia.QMediaPlayer.MediaStatus

    monkeypatch.setattr(audio_player, "QMediaPlayer", TestMedia)
    exact, alternate = EXACT_OUTPUT, b"alternate"
    devices.update(pcm_mode=True, raw_mode="held_active", reported_id=exact, available_ids=[exact, alternate])
    root = Path(os.environ["PUELLA_S50_MODELLED_ROOT"])
    launch = int(os.environ["PUELLA_S50_MODELLED_LAUNCH"])
    deadline = float(os.environ["PUELLA_S50_MODELLED_DEADLINE"])
    evidence = root / "evidence"
    pin, scope, digest = modelled_scope(root, root.parent / "test-reference.wav")
    monkeypatch.setattr(runner, "RUN_ROOT", root)
    monkeypatch.setattr(runner, "EVIDENCE", evidence)
    monkeypatch.setattr(runner, "SCOPE_SHA256", digest)
    allow_worker_return = Event()
    held_backends, errors, frames, checks = [], [], [], set()
    hold = False

    def deferred_delete(backend):
        if hold:
            held_backends.append(backend)
        else:
            QObject.deleteLater(backend)

    monkeypatch.setattr(PcmPlayback, "deleteLater", deferred_delete)

    def route(default, available):
        devices.update(reported_id=default, available_ids=available)
        for monitor in devices["monitors"]:
            if shiboken6.isValid(monitor):
                monitor.audioOutputsChanged.emit()

    def release_sources():
        nonlocal hold
        hold = False
        for backend in held_backends:
            if shiboken6.isValid(backend):
                QObject.deleteLater(backend)
        held_backends.clear()

    def run(launch):
        nonlocal hold
        ledger = S50DailyVoiceLedger(root, digest)
        ledger.admit_gui(launch=launch, deadline=deadline)
        plans = tuple(SimpleNamespace(clips=(clip,), lane=f"{clip}-A", fingerprint=str(clip) * 64,
                     character_id="s1-akari", group_root=root, device_id_hex=exact.hex(),
                     settings=None, reference_file=pin,
                     launch=replace(synthetic_launch_spec(output_root=root / "chat" / "audio"),
                                    work_root=str(root / "workers" / f"{clip}-A")))
                      for clip in operator._CLIPS[launch])
        peers, results = [], {}

        class Native:
            plan, live, closed = plans[0], False, False

            def check(self):
                assert not self.closed
                ledger.check()

            def fail(self, _):
                ledger.fail()

            def peer_factory(self, specification):
                self.check()
                assert specification == self.plan.launch and all(peer.returned for peer in peers)
                plan = plans[len(peers)]
                clip, = plan.clips
                ledger.reserve("native", clip, lane_sha256=plan.fingerprint)
                observer = S50DailyVoiceLedger(root, digest)
                observer.observe(launch, deadline=deadline, next_clip=clip, lane_sha256=plan.fingerprint)
                peer = offline_native_peer_factory(plan.launch)
                peers.append(peer)
                request, close = peer.request, peer.close

                def observed(frame, cancel_event=None):
                    frames.append(frame)
                    frame_sha = sha256(canonical(frame)).hexdigest()
                    if frame["type"] == "prepare_voice":
                        ledger.reserve("prepare", clip, frame_sha256=frame_sha)
                        observer.verify_preparation(clip, frame_sha256=frame_sha)
                    if frame["type"] != "generate":
                        return request(frame, cancel_event)
                    saved = gate.decode(gate.read_bounded(evidence / f"saved-{clip}.json"))
                    assert self.authorize_generation(clip, frame) == sha256(canonical(saved)).hexdigest()
                    ledger.reserve("generate", clip, frame_sha256=frame_sha)
                    observer.verify_generation(clip, frame_sha256=frame_sha)
                    response = request(frame, cancel_event)
                    path = Path(frame["output_path"])
                    with wave.open(str(path), "wb") as stream:
                        stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
                        stream.writeframes(b"\x00\0" * 4800)
                    identity, wav_sha = _inspect(path)
                    results[clip] = dict(clip=clip, output_path_sha256=operator._digest(str(path)),
                                         file_bytes=identity[2], wav_sha256=wav_sha)
                    return response

                def deferred_close():
                    if clip == 3:
                        assert allow_worker_return.wait(8)
                    return close()

                peer.request, peer.close = observed, deferred_close
                return peer

            def generation_result(self, clip):
                return results[clip]

            @property
            def lanes_returned(self):
                return tuple(plan.lane for peer, plan in zip(peers, plans) if peer.returned)

            def verify_completed(self):
                return self.lanes_returned

        @contextmanager
        def native_factory(_plans, approvals, _ledger, _launch, *, authorize_generation):
            assert _plans == plans and approvals == () and _ledger is ledger and _launch == launch
            native = Native()
            native.authorize_generation = authorize_generation
            try:
                yield native
            finally:
                native.closed = all(peer.returned for peer in peers)

        reset_at = None

        def drive():
            nonlocal hold, reset_at
            window = next((w for w in qapp.topLevelWidgets() if isinstance(w, operator._Window) and w.isVisible()), None)
            if window is None:
                return
            c, p = window.controller, window.controller.pilot
            try:
                if c.closing or p.failure:
                    release_sources()
                    allow_worker_return.set()
                elif p.state == "consent":
                    assert c.api_access_state == "closed" and not c.audio.enabled
                    assert not window.send_button.isEnabled() and not window.api_button.isEnabled()
                    assert len(p.saved) == (launch - 1) * 2
                    if launch == 2:
                        window.usage_button.click()
                        assert window.usage_records.isVisible()
                        assert window.usage_records.toPlainText().count(" / 成功") == 2
                        assert "入力 1,800 ／ 出力 144 tokens" in window.usage_status.text()
                        assert "読取・記録不明：0件" in window.usage_status.text()
                        window.settings_toggle.click()
                    window.api_consent.setChecked(True)
                    assert window.api_button.isEnabled()
                    window.api_button.click()
                    assert c.api_enabled
                elif p.state == "voice_enable":
                    assert window.registered_audio_button.isVisible() and window.registered_audio_button.isEnabled()
                    window.registered_audio_button.click()
                elif c.can_send:
                    assert window.send_button.isEnabled()
                    if p.state == "disconnected":
                        assert not c.audio.enabled and p.players[0].path.is_file() and not peers[0].returned
                        checks.add("save_while_old_wav_held")
                    window.send_button.click()
                elif p.state == "turn" and p.players and p.players[-1].events == [("started", "")]:
                    if p.current.index == 2 and p.can_stop:
                        devices["raw"]._progress = 50_000
                        assert window.stop_button.isEnabled() and window.stop_button.text() == "音声を停止"
                        window.stop_button.click()
                    elif p.current.index == 3 and not p.disconnect:
                        devices["raw"]._progress = 50_000
                        if p.players[-1].last_progress is not None:
                            hold = True
                            route(alternate, [alternate])
                    elif p.current.index == 5:
                        devices["raw"]._finish(devices["raw"].buffer)
                elif p.state == "wait_restore" and "reconnect" not in checks:
                    checks.add("reconnect")
                    route(exact, [exact, alternate])
                    assert not c.audio.enabled and not c.audio.physically_closed
                    release_sources()
                elif p.state == "wait_restore" and not p.players[0].path.exists() and not allow_worker_return.is_set():
                    assert not c.audio.enabled and not window.audio_toggle_button.isEnabled()
                    assert not allow_worker_return.is_set() and not peers[0].returned
                    checks.add("wav_return_not_enough")
                    allow_worker_return.set()
                elif p.state == "off_window" and "last_notice" not in checks:
                    checks.add("last_notice")
                    assert not c.audio.enabled and not window.audio_toggle_button.isEnabled()
                    reset_at = p.clock()
                    route(exact, [exact, alternate])
                elif p.state == "restore_enable":
                    assert reset_at is not None and p.clock() - reset_at >= 3
                    assert not c.audio.enabled and peers[0].returned
                    assert ledger.counts()["playback_attempts"] == 2 and devices["starts"] == ["pcm"]
                    assert window.audio_toggle_button.isEnabled()
                    window.audio_toggle_button.click()
                elif p.state == "listen":
                    window.heard_button.click()
                elif p.completed:
                    window.close_button.click()
            except Exception as error:
                errors.append(error)
                release_sources()
                allow_worker_return.set()
                p.fail("s50_test_driver_failed")

        timer = QTimer()
        timer.timeout.connect(drive)
        timer.start(5)
        watchdog = QTimer()
        watchdog.setSingleShot(True)

        def timeout():
            release_sources()
            allow_worker_return.set()
            for window in qapp.topLevelWidgets():
                if isinstance(window, operator._Window) and window.isVisible():
                    window.controller.pilot.fail("s50_test_watchdog")

        watchdog.timeout.connect(timeout)
        watchdog.start(12_000)
        try:
            result = operator.run_s50_daily_voice_gui_modelled(scope, plans, ledger, launch=launch, scope_sha256=digest,
                native_factory=native_factory, device_reader=operator._qt_device_snapshot,
                player_factory=operator._QtPlayer, monitor_factory=QtMultimedia.QMediaDevices)
        except BaseException:
            if errors:
                raise errors[0]
            raise
        finally:
            timer.stop()
            watchdog.stop()
        assert not errors
        gate.write_once(evidence / f"gui-closed-{launch}.json", result)
        ledger.finish_launch()
        prior = gate.decode(gate.read_bounded(evidence / "gui-closed-1.json")) if launch == 2 else None
        runner._verify_store(scope, "s1-akari", result, prior)
        return result

    result = run(launch)
    if launch == 1:
        assert result["audio_stop"]["clip"] == 2
    else:
        assert result["disconnect"]["clip"] == 3 and result["disconnected_save"]["step"] == 4
        assert result["reconnect_off"]["elapsed_us"] >= 3_000_000
        assert checks == {"save_while_old_wav_held", "reconnect", "wav_return_not_enough", "last_notice"}
    clips = operator._CLIPS[launch]
    assert [frame["text"] for frame in frames if frame["type"] == "generate"] == [
        scope["phases"][i - 1]["segments"][-1]["text"] for i in clips]
    assert devices["starts"] == ["pcm"] * len(clips)
    gate.write_once(evidence / f"modelled-process-{launch}.json", dict(pid=os.getpid()))
