"""S45 order and stop boundaries over the real window and synthetic leaves."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import sqlite3

import pytest
from PySide6.QtCore import QTimer

from app.normal.irodori_launch import canonical
from app.s11 import gate, managed_sequence_operator as operator
from app.s11.managed_sequence_gate import ManagedSequencePlan, ManagedSequenceSession
from app.s11.transport import modelled_peer_factory
from test_s11_operator import no_live_io
from test_s27_gui import no_physical_player
from test_s38_reference_gui import reference_plan
from test_s8_audio import Player


@pytest.fixture
def sequence_plan(reference_plan):
    rights = Path(reference_plan.rights_record.path)
    record = gate.decode(rights.read_bytes())
    record["scope"] = ManagedSequencePlan.reference_scope
    raw = canonical(record) + b"\n"
    rights.write_bytes(raw)
    return ManagedSequencePlan(**vars(replace(reference_plan, rights_record=gate.FilePin(
        str(rights), len(raw), sha256(raw).hexdigest()))))


class _HeldPlayer(Player):
    def __init__(self):
        super().__init__()
        self.auto_release = False
        self.stopped = set()

    def stop(self):
        if self.active not in self.stopped:
            self.stopped.add(self.active)
            super().stop()

    def unplayed_pcm(self, playback_id):
        if self.active == playback_id and playback_id not in self.stopped:
            return 1_000_000, 3_000_000
        return None


@pytest.mark.parametrize("fault", [
    None, "sub_natural_end", "wrong_wav", "sub_leaks_into_main", "shutdown_release_held", "wav_summary_changed",
    "sub_pcm_already_drained",
])
def test_bounded_reference_sequence(qapp, sequence_plan, monkeypatch, fault):
    def denied(*args, **kwargs):
        raise AssertionError("S45 modelled test cannot run real audio")

    monkeypatch.setattr(operator, "_physical_player", denied)
    monkeypatch.setattr(operator, "_qt_device_snapshot", denied)
    monkeypatch.setattr(operator, "approved_managed_sequence", denied)
    readonly_reopens = []
    connect = sqlite3.connect

    def count_reopen(database, *args, **options):
        if isinstance(database, str) and "?mode=ro&immutable=1" in database:
            readonly_reopens.append(database)
        return connect(database, *args, **options)

    monkeypatch.setattr(sqlite3, "connect", count_reopen)
    plan = sequence_plan
    session = ManagedSequenceSession(plan)
    session.initialize()
    peers = []

    def peer_factory(spec):
        assert not peers
        peer = modelled_peer_factory(session, spec)
        peers.append(peer)
        return peer

    player = _HeldPlayer()
    op = operator._SequenceOperator(session, peer_factory, lambda _: player, lambda: ("01", ["01"]))
    if fault == "sub_pcm_already_drained":
        progress = player.unplayed_pcm
        monkeypatch.setattr(player, "unplayed_pcm", lambda ident: None if op.controller.send_count == 2 else progress(ident))
    if fault == "wav_summary_changed":
        finished = op.finished

        def change_summary():
            op.sink.receipts[0]["sha256"] = "0" * 64
            finished()

        monkeypatch.setattr(op, "finished", change_summary)
    if fault == "sub_leaks_into_main":
        render = operator._SequenceWindow.render

        def append_sub_turn(window):
            render(window)
            c = window.controller
            if c.send_count == 3 and c.idle_boundary():
                window.history.setPlainText(window.history.toPlainText() + "\n\n" + plan.responses[1])

        monkeypatch.setattr(operator._SequenceWindow, "render", append_sub_turn)
    if fault == "wrong_wav":
        play = op.sink.play

        def substitute(path, **options):
            if session.counts["generate"] == 2:
                alternate = path.with_name("alternate.wav")
                alternate.write_bytes(path.read_bytes())
                try:
                    return play(alternate, **options)
                finally:
                    alternate.unlink()
            return play(path, **options)

        monkeypatch.setattr(op.sink, "play", substitute)

    errors, completed, held = [], set(), []
    seen_turns = []
    drive = QTimer()
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(lambda: op.fail("test_s45_timed_out"))
    drive.setInterval(5)

    def tick():
        c, w = op.controller, op.window
        try:
            if w is None:
                return
            if c.closing:
                if player.active:
                    if (fault == "shutdown_release_held" and session.failure is None
                            and op.sink.sequence[-1:] == [("terminal", "cancelled")] and len(held) < 5):
                        assert player.paths[-1].is_file() and not c.audio.physically_closed
                        assert not c.storage.physically_closed
                        assert not (op.evidence_root / "storage-close.json").exists()
                        held.append(True)
                    else:
                        player.release()
                return
            if session.failure:
                return
            if w.main_button.isEnabled():
                w.main_button.click()
            elif w.audio_toggle_button.isEnabled():
                w.audio_toggle_button.click()
            elif w.send_button.isEnabled():
                assert not c.api_enabled and c.mode == "http-offline"
                assert not w.provider_box.isEnabled() and not w.sub_button.isEnabled()
                assert w.editor.isReadOnly()
                seen_turns.append(c.selected_conversation.role)
                w.send_button.click()
            elif player.active and player.active not in completed and op.sink.sequence == [("started", "")]:
                if c.send_count == 1 or (fault == "sub_natural_end" and c.send_count == 2):
                    completed.add(player.active)
                    player.finish()
                    player.release()
            elif player.active and op.sink.sequence[-1:] == [("terminal", "cancelled")]:
                assert player.paths[-1].is_file() and not w.send_button.isEnabled()
                player.release()
        except BaseException as error:
            errors.append(error)
            op.fail("test_s45_driver_failed")

    drive.timeout.connect(tick)
    drive.start()
    timeout.start(15_000)
    try:
        result = op.run()
    finally:
        drive.stop()
        timeout.stop()
    if errors:
        raise errors[0]
    assert op.controller.storage.physically_closed and op.controller.audio.physically_closed
    assert len(peers) == 1 and peers[0].returned
    assert not list(Path(plan.launch.output_root).rglob("*.wav"))
    assert result["real_playback"] == 0
    assert result["failure"] != "test_s45_timed_out", op.session.failure

    if fault in {"sub_natural_end", "wrong_wav", "sub_leaks_into_main", "sub_pcm_already_drained"}:
        assert result["state"] == "UNKNOWN"
        expected = {"sub_natural_end": ["MAIN", "SUB"], "wrong_wav": ["MAIN"],
                    "sub_leaks_into_main": ["MAIN", "SUB", "MAIN"], "sub_pcm_already_drained": ["MAIN", "SUB"]}
        assert seen_turns == expected[fault]
        assert not (op.evidence_root / f"action-{len(seen_turns)}.json").exists()
        if fault == "sub_pcm_already_drained":
            assert result["failure"] == "s45_in_flight_audio_unconfirmed"
    elif fault == "wav_summary_changed":
        assert len(readonly_reopens) == 1
        assert result["state"] == "UNKNOWN" and result["failure"] == "s45_evidence_unconfirmed"
        published = gate.decode(gate.read_bounded(op.evidence_root / "result.json"))
        assert published["state"] == "UNKNOWN"
    else:
        from app.s11.managed_sequence_verify import verify_managed_sequence

        assert result["state"] == "PASS", result
        assert result["simulated_playback_started"] == 5
        assert seen_turns == ["MAIN", "SUB", "MAIN", "MAIN"]
        assert len(readonly_reopens) == 1
        assert verify_managed_sequence(plan, result)[0]["state"] == "PASS"
        if fault == "shutdown_release_held":
            assert len(held) == 5
