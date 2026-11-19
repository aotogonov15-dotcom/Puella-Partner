"""S28 bounded operator on the normal GUI with a modelled Native worker and no audio output."""
from dataclasses import replace

import pytest
from PySide6.QtCore import QTimer

from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.tts_worker import TtsWorkerError
from app.s11.gate import TrialPlan, decode, read_bounded
from app.s11 import session_operator as operator
from app.s11.session_gate import AudioSession, AudioSessionPlan
from app.s11.session_verify import verify_audio_session
from app.s11.transport import modelled_peer_factory
from test_normal_window import no_live_io
from test_s8_audio import Player


@pytest.mark.parametrize("fault", [None, "second_completed", "early_stop", "deadline", "wrong_wav"])
def test_bounded_gui(qapp, tmp_path, monkeypatch, fault):
    def denied(*args, **kwargs):
        raise AssertionError("S28 offline test forbids live device or worker access")

    monkeypatch.setattr(operator, "trial_peer_factory", denied)
    monkeypatch.setattr(operator, "_physical_player", denied)
    monkeypatch.setattr(operator, "_qt_device_snapshot", denied)
    monkeypatch.setattr(operator, "approved_audio_session", denied)
    root = tmp_path / "fixed-run"
    launch = replace(synthetic_launch_spec(output_root=root / "chat/audio"),
                     work_root=str(root / "runtime"))
    plan = AudioSessionPlan(TrialPlan(launch, str(root), (),
        dict(name="synthetic", uuid="synthetic", pci_bus_id="synthetic")), "01")
    session = AudioSession(plan)
    session.initialize()
    peer = None

    def factory(spec):
        nonlocal peer
        assert peer is None
        peer = modelled_peer_factory(session, spec)
        return peer

    player = Player()
    op = operator._SessionOperator(session, factory, lambda _: player, lambda: ("01", ["01"]))
    if fault == "wrong_wav":
        play = op.sink.play

        def substitute(path, **options):
            if session.sent == 2:
                alternate = tmp_path / "different.wav"
                alternate.write_bytes(path.read_bytes())
                path = alternate
            return play(path, **options)

        monkeypatch.setattr(op.sink, "play", substitute)
    timer = QTimer()
    timer.setInterval(5)
    errors = []
    finished = set()
    stop_pending = False
    ticks = 0

    def drive():
        nonlocal stop_pending, ticks
        ticks += 1
        c, w = op.controller, op.window
        try:
            assert ticks < 1500
            if w is None:
                return
            if c.closing:
                if player.active:
                    player.release()
                return
            if w.main_button.isEnabled():
                w.main_button.click()
            elif c.main_count and c.idle_boundary() and not c.prepare_count:
                w.audio_toggle_button.click()
            elif w.send_button.isEnabled():
                w.send_button.click()
            elif stop_pending and op.sink.stop_id and op.sink.sequence[-1] == ("terminal", "cancelled"):
                assert not w.send_button.isEnabled()
                assert player.paths[-1].is_file()
                assert c.snapshot.turns[-1].status == "SUCCEEDED"
                if fault == "deadline":
                    session.deadline = session.clock() - 1
                else:
                    player.release()
                    player.auto_release = True
                    stop_pending = False
            elif (player.active and player.active not in finished
                    and op.sink.sequence == [("started", "")] and c.saved_count == c.send_count):
                finished.add(player.active)
                if fault == "early_stop":
                    w.stop_button.click()
                elif c.send_count == 2 and fault != "second_completed":
                    player.auto_release = False
                    stop_pending = True
                    w.stop_button.click()
                else:
                    player.finish()
            elif c.completed_before_close:
                w.close_button.click()
        except BaseException as error:
            errors.append(error)
            player.auto_release = True
            player.release()
            op.fail("s28_driver_failed")

    timer.timeout.connect(drive)
    timer.start()
    try:
        result = op.run()
    finally:
        timer.stop()
    assert not errors, errors
    assert peer.returned and op.controller.storage.physically_closed and player.physically_closed
    assert not list(root.rglob("*.wav"))
    disk = decode(read_bounded(root / "evidence/result.json"))
    if fault is None:
        assert result["state"] == "PASS"
        assert verify_audio_session(plan, result)
        assert len(finished) == 3 and session.counts == operator.COUNTS
        for name, changes in (
            ("saved-2", {"observed_at": session.deadline}),
            ("playback-1", {"output_path_sha256": "f" * 64}),
            ("reopen", {"child_pid": 1}),
        ):
            path = root / "evidence" / (name + ".json")
            original = read_bounded(path)
            try:
                path.write_bytes(canonical(dict(decode(original), **changes)) + b"\n")
                with pytest.raises(TtsWorkerError, match="s28_acceptance_evidence_unconfirmed"):
                    verify_audio_session(plan, result)
            finally:
                path.write_bytes(original)
    else:
        assert disk["state"] == result["state"] == "UNKNOWN"
        assert result["closure"]["storage_closed"]
        assert not (root / "evidence/reopen.json").exists()
        assert session.counts["generate"] == (1 if fault == "early_stop" else 2)
        if fault == "deadline":
            assert disk["deadline_exceeded"] is True
        if fault == "wrong_wav":
            assert disk["failure"] == "s28_playback_source_refused"
            assert len(player.started) == 1
