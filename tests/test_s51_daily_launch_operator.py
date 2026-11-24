"""Exercise the regular Qt entry across independent, fully modelled processes."""

from collections import deque
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
import os
import subprocess
import sys
from threading import Event
from time import monotonic
from traceback import print_exc
from types import SimpleNamespace
from unittest.mock import patch
import wave

import pytest

from app.normal.audio import AudioPipeline, _inspect
from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.native_peer import offline_native_peer_factory
from app.normal.reference_audio import reference_audio
from app.normal.tts_worker import TtsWorkerError
from app.s11 import gate
from app.s11.daily_voice_operator import _digest
from app.s11.s51_daily_launch_ledger import S51DailyLaunchLedger
from app.s11.s51_daily_launch_operator import _Controller, run_gui
from scripts import s51_daily_launch_pilot as runner


DEVICE = b"test-AW920H".hex()
CHARACTER = "s1-akari"
SHARED_PROOF = ("schema", "slot", "launch", "scope_sha256", "bundle_sha256")


def _modelled_plan(root, store_id, launch):
    clip = launch + 1
    lane = f"{clip}-A"
    lane_root = root / "workers" / lane
    layout = replace(synthetic_launch_spec(output_root=root / "chat/audio"), work_root=str(lane_root / "scratch"))
    pin = runner.pin(root / "reference.wav")

    def verify_registered():
        ref = reference_audio(root / "chat", CHARACTER, confirm=True)
        assert ref.digest == pin.sha256 and ref.identity[3] == pin.bytes

    return SimpleNamespace(launch=layout, settings=None, character_id=CHARACTER, group_root=root,
                           store_id=store_id, device_id_hex=DEVICE, scope_sha256=runner.SCOPE_SHA256,
                           fingerprint=str(clip) * 64, reference_file=pin, root=lane_root,
                           lane=lane, clips=(clip,), verify_registered=verify_registered)


class _Player:
    def __init__(self, *, parent):
        self.events = deque()
        self.output_problem = ""
        self.cleanup_unconfirmed = self.can_retry_cleanup = self.physically_closed = False

    def arm_output(self):
        return True

    def play(self, path, *, playback_id, start_authorized):
        assert path.is_file()
        if not start_authorized():
            return False
        self.events.extend((("started", playback_id, ""), ("terminal", playback_id, "completed"),
                            ("released", playback_id, "")))
        return True

    def poll(self):
        events = tuple(self.events)
        self.events.clear()
        return events

    def is_quiescent(self):
        return not self.events

    def stop(self):
        return None

    def shutdown(self):
        self.physically_closed = True


def _child(root, launch, deadline, fault):
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtTest import QTest
    from app.normal.startup import StartupPreferences

    startup = root / runner.STARTUP_FILE
    store_id = StartupPreferences(startup).recent.store_id
    scope, _ = runner._scope()
    digest = runner.SCOPE_SHA256
    evidence = root / "evidence"
    ledger = S51DailyLaunchLedger(root, digest)
    ledger.admit_gui(launch=launch, deadline=deadline)
    plan = _modelled_plan(root, store_id, launch)
    clip, = plan.clips
    native_evidence = plan.root / "evidence"
    release = Event()
    close_entered = Event()
    expired = Event()
    cancelled = Event()
    save_retry_observed = Event()
    history = []
    driver_errors = []
    route = [DEVICE]
    attempts = []

    @contextmanager
    def native(*, authorize_generation):
        class Native:
            live = closed = False

            def __init__(self):
                self.plan, self.peer, self.result = plan, None, None

            def check(self):
                assert not self.closed
                ledger.check()

            def fail(self, code):
                if code == "s51_user_stopped":
                    assert cancelled.is_set()
                ledger.fail()

            def peer_factory(self, specification):
                self.check()
                assert specification == plan.launch and self.peer is None
                ledger.reserve("native", clip, lane_sha256=plan.fingerprint)
                native_evidence.mkdir(parents=True)
                observer = S51DailyLaunchLedger(root, digest)
                observer.observe(launch, deadline=deadline, next_clip=clip, lane_sha256=plan.fingerprint)
                self.peer = peer = offline_native_peer_factory(plan.launch)
                request, close = peer.request, peer.close

                def observed(frame, cancel_event=None):
                    witness = {"frame_sha256": _digest(frame)}
                    if frame["type"] == "prepare_voice":
                        ledger.reserve("prepare", clip, **witness)
                        observer.verify_preparation(clip, **witness)
                        gate.write_once(native_evidence / "parent-prepare_voice.json", witness)
                        gate.write_once(native_evidence / "child-prepare_voice.json", witness)
                    if frame["type"] != "generate":
                        return request(frame, cancel_event)
                    attempts.append(frame["text"])
                    receipt = gate.decode(gate.read_bounded(evidence / f"saved-{clip}.json"))
                    assert authorize_generation(clip, frame) == _digest(receipt)
                    ledger.reserve("generate", clip, **witness)
                    observer.verify_generation(clip, **witness)
                    proof = dict(witness, saved_sha256=_digest(receipt))
                    gate.write_once(native_evidence / f"parent-generate-{clip}.json", proof)
                    gate.write_once(native_evidence / f"child-generate-{clip}.json", proof)
                    response = request(frame, cancel_event)
                    path = Path(frame["output_path"])
                    identity, sha = _inspect(path)
                    self.result = dict(witness, clip=clip, output_path_sha256=_digest(str(path)),
                                       file_bytes=identity[2], wav_sha256=sha)
                    gate.write_once(native_evidence / f"reference-generate-{clip}.json", self.result)
                    return response

                def hold_close():
                    if fault == "late_return":
                        close_entered.set()
                        assert release.wait(15)
                    return close()

                peer.request, peer.close = observed, hold_close
                return peer

            def generation_result(self, index):
                assert index == clip
                return self.result

            def verify_completed(self):
                assert self.peer.returned and attempts == ["受け取りました。"]
                gate.write_once(native_evidence / "lane-returned.json", dict(
                    schema="puella-s51-native-lane-return-v1", scope_sha256=digest, plan=plan.fingerprint,
                    lane=plan.lane, clips=[clip], generation_sha256=[_digest(self.result)]))
                return (clip,)

        authority = Native()
        try:
            yield authority
        finally:
            if authority.peer is not None:
                assert authority.peer.returned
            authority.closed = True

    def on_window(window):
        c = window.controller
        p = c.pilot
        timer = QTimer(window)
        timer.setInterval(15)

        def click(widget):
            assert widget.isVisible() and widget.isEnabled()
            QTest.mouseClick(widget, Qt.LeftButton)

        def step():
            try:
                if close_entered.is_set() and not release.is_set():
                    expired.set()
                    if p.failure is not None:
                        assert p.failure == "s51_owner_return_unconfirmed"
                        assert c.closing and not c.audio.physically_closed and not c.storage.physically_closed
                        release.set()
                        history.append("owner_retained")
                    return
                state = p.state
                if state == "create_main" and not window.navigation_pending and window.character_picker.isEnabled():
                    if state in history:
                        return
                    history.append(state)
                    assert window.page == "character_selection" and not c.audio.enabled
                    assert not c.set_mode("openai") and not c.enable_api()
                    window.character_picker.setCurrentIndex(window.character_picker.findData(CHARACTER))
                    click(window.create_main_button)
                elif state == "send" and "send" + str(p.next_phase.index) not in history:
                    history.append("send" + str(p.next_phase.index))
                    window.editor.setPlainText("違う入力です。" if fault == "wrong_input" else p.next_phase.user)
                    click(window.send_button)
                    if fault == "user_stop":
                        cancelled.clear()
                        click(window.stop_button)
                        assert cancelled.is_set() and not c.closing and not p.failure_recorded
                elif state == "voice_enable" and state not in history:
                    history.append(state)
                    assert not c.audio.enabled and not p.players
                    assert len(c.snapshot.turns) == launch and not attempts
                    if fault == "route_changed":
                        route[:] = ["other-device"]
                    click(window.registered_audio_button)
                elif state == "listen" and state not in history:
                    history.append(state)
                    click(window.heard_button)
                elif state == "destination" and state not in history:
                    history.append(state)
                    click(window.startup_settings_button)
                    dialog = window._startup_dialog
                    box = dialog.panel.destination_box
                    box.setCurrentIndex(box.findData("last_conversation"))
                    click(dialog.panel.save_button)
                    dialog.reject()
                elif state == "complete" and state not in history:
                    history.append(state)
                    click(window.close_button)
            except BaseException as error:
                print_exc()
                driver_errors.append(error)
                release.set()
                p.fail("s51_modelled_driver_failed")

        timer.timeout.connect(step)
        timer.start()

    def clock():
        return deadline + 1 if expired.is_set() else monotonic()

    def deny(*_args, **_kwargs):
        pytest.fail("model must not access real network or credentials")

    cancel = AudioPipeline.cancel

    def observed_cancel(audio):
        cancel(audio)
        cancelled.set()

    write_result = _Controller._write_result

    def unknown_then_reconcile(controller, purpose, result):
        if purpose == "terminal" and not save_retry_observed.is_set():
            assert result.outcome == "committed"
            write_result(controller, purpose, replace(result, outcome="unknown"))
            assert controller.state == "pending" and controller.pilot.failure == "s51_owner_unconfirmed"
            save_retry_observed.set()
            controller.retry()
            return
        write_result(controller, purpose, result)

    kwargs = dict(launch=launch, store_id=store_id, startup_path=startup, native=native, player_factory=_Player,
                  device_reader=lambda: (route[0], route), on_window=on_window, clock=clock)
    with ExitStack() as mocks:
        for operation in ("socket.socket.connect", "socket.socket.connect_ex"):
            mocks.enter_context(patch(operation, deny))
        if os.name == "nt":
            mocks.enter_context(patch("winreg.OpenKey", deny))
        mocks.enter_context(patch.object(AudioPipeline, "cancel", observed_cancel))
        if fault == "save_unknown":
            mocks.enter_context(patch.object(_Controller, "_write_result", unknown_then_reconcile))
        if fault:
            expected = {"wrong_input": "s51_fixed_input_mismatch", "route_changed": "s51_output_changed",
                        "late_return": "s51_owner_return_unconfirmed", "user_stop": "s51_user_stopped",
                        "save_unknown": "s51_owner_unconfirmed"}[fault]
            with pytest.raises(TtsWorkerError, match=expected):
                run_gui(scope, plan, ledger, **kwargs)
            if fault == "late_return":
                assert "owner_retained" in history
            if fault == "save_unknown":
                assert save_retry_observed.is_set() and not (evidence / "saved-1.json").exists()
        else:
            result = run_gui(scope, plan, ledger, **kwargs)
            proof = gate.decode(gate.read_bounded(evidence / f"model-authority-{launch}.json"))
            gate.write_once(evidence / f"gui-closed-{launch}.json", dict(result, **{key: proof[key] for key in SHARED_PROOF}))
            ledger.finish_launch()
    assert not driver_errors, driver_errors
    gate.write_once(evidence / f"model-process-{launch}.json", dict(pid=os.getpid(), history=history))


@pytest.mark.parametrize("fault", ("", "wrong_input", "route_changed", "late_return", "user_stop", "save_unknown"))
def test_normal_entry_guarded_modelled_launches(tmp_path, fault):
    root = tmp_path / "pilot"
    evidence = root / "evidence"
    evidence.mkdir(parents=True)
    target = runner._initialize_store(root)
    with wave.open(str(root / "reference.wav"), "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\x00\x01" * 4800)
    scope, _ = runner._scope()
    supervisor = S51DailyLaunchLedger(root, runner.SCOPE_SHA256)
    deadline = monotonic() + 300
    probe = f"import runpy; runpy.run_path({str(Path(__file__))!r}, run_name='__main__')"
    env = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP") if name in os.environ}
    env.update(QT_QPA_PLATFORM="offscreen")
    prior, pids = None, set()
    for launch in ((1,) if fault else (1, 2)):
        supervisor.begin_launch(launch, deadline=deadline)
        proof = dict(schema=runner.GUI_SCHEMA, slot=str(launch) * 32, launch=launch,
                     scope_sha256=runner.SCOPE_SHA256, bundle_sha256="a" * 64)
        gate.write_once(evidence / f"model-authority-{launch}.json", proof)
        process = subprocess.run([sys.executable, "-B", "-c", probe, str(root), str(launch), str(deadline), fault],
                                 env=env, cwd=Path(__file__).resolve().parents[1], capture_output=True,
                                 encoding="utf-8", errors="replace", timeout=27)
        assert process.returncode == 0, process.stdout + process.stderr
        pid = gate.decode(gate.read_bounded(evidence / f"model-process-{launch}.json"))["pid"]
        assert pid != os.getpid() and pid not in pids
        pids.add(pid)
        closure = evidence / f"gui-closed-{launch}.json"
        if fault:
            assert not closure.exists() and not (evidence / "gui-closed-2.json").exists()
            if fault != "late_return":
                assert supervisor.counts()["synth_attempts"] == supervisor.counts()["playback_attempts"] == 0
            return
        result = gate.decode(gate.read_bounded(closure))
        plan = _modelled_plan(root, target.store_id, launch)
        runner._verify_receipt(root, scope, plan, proof, result, supervisor, prior)
        if prior is not None:
            stale = dict(prior["playbacks"][0], playback_id=result["playbacks"][0]["playback_id"])
            with pytest.raises(TtsWorkerError, match="s51_playback_reused"):
                runner._verify_receipt(root, scope, plan, proof, result, supervisor, dict(prior, playbacks=[stale]))
        supervisor.verify_finished(launch)
        assert supervisor.counts() == runner.COUNTS[launch - 1]
        prior = result


if __name__ == "__main__":
    _child(Path(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]), sys.argv[4])
