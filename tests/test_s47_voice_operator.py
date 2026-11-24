"""S47の通常Qt・SQLite・音声ownerをローカルfixtureで検証する。"""

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer

from app.normal.audio import _inspect
from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.native_peer import offline_native_peer_factory
from app.normal.tts_worker import TtsWorkerError
from app.s11 import daily_voice_operator as operator, gate
from app.s11.daily_voice_gate import DailyVoiceSession
from app.s11.daily_voice_ledger import DailyVoiceLedger
from test_s11_operator import no_live_io
from test_s40_reference_audio import make_wav
from test_s8_audio import Player


class _Player(Player):
    def unplayed_pcm(self, playback_id):
        if self.active == playback_id:
            return 1_000_000, 3_000_000


class _Native:
    live = False

    def __init__(self, plans, ledger, launch, authorize_generation, fault):
        self.plan = plans[0]
        self.plans, self.ledger, self.launch = plans, ledger, launch
        self.authorize_generation, self.fault = authorize_generation, fault
        self.peers, self.frames, self.results = [], [], {}
        self.closed = self.failure = False
        self.clips = iter((1, 2, 3) if launch == 1 else (4,))

    def check(self):
        if self.closed or self.failure:
            gate.refused("s47_modelled_native_stopped")

    def fail(self, code):
        self.failure = code

    def peer_factory(self, spec):
        self.check()
        assert spec == self.plan.launch and all(peer.returned for peer in self.peers)
        plan = self.plans[len(self.peers)]
        peer = offline_native_peer_factory(plan.launch)
        self.peers.append(peer)
        request = peer.request

        def observed(frame, cancel_event=None):
            self.frames.append(frame)
            if frame["type"] != "generate":
                return request(frame, cancel_event)
            clip = next(self.clips)
            if self.fault == "saved":
                saved_path = plan.group_root / "evidence" / f"saved-{clip}.json"
                substituted = gate.decode(gate.read_bounded(saved_path))
                substituted["generation"] = "0" * 32 if substituted["generation"] != "0" * 32 else "1" * 32
                saved_path.write_bytes(canonical(substituted) + b"\n")
            saved = DailyVoiceSession._saved_turn(SimpleNamespace(plan=plan), clip, frame["text"])
            if self.authorize_generation(clip, frame) != saved:
                self.fail("s47_saved_turn_substitution")
                gate.refused("s47_saved_turn_substitution")
            self.ledger.reserve("generate", clip, frame_sha256=sha256(canonical(frame)).hexdigest())
            response = request(frame, cancel_event)
            path = Path(frame["output_path"])
            identity, digest = _inspect(path)
            self.results[clip] = dict(clip=clip, output_path_sha256=sha256(canonical(str(path))).hexdigest(),
                                      file_bytes=identity[2], wav_sha256="0" * 64 if self.fault == "wav" else digest)
            return response

        peer.request = observed
        return peer

    def generation_result(self, clip):
        return self.results[clip]

    @property
    def lanes_returned(self):
        return tuple(plan.lane for plan, peer in zip(self.plans, self.peers) if peer.returned)

    def verify_completed(self):
        assert len(self.lanes_returned) == len(self.plans)
        return self.lanes_returned


@pytest.mark.parametrize("fault", [None, "wav", "pcm", "gui", "saved", "cleanup"])
def test_daily_voice_normal_qt_and_fail_closed(qapp, tmp_path, monkeypatch, no_live_io, fault):
    def denied(*args, **kwargs):
        raise AssertionError("physical audio prohibited")

    monkeypatch.setattr(operator, "_physical_player", denied)
    monkeypatch.setattr(operator, "_qt_device_snapshot", denied)
    monkeypatch.setattr(operator, "_INTERRUPT_DELAY", .03)
    stop, select = operator.NormalController.stop, operator.NormalController.select_character
    interruptions = []

    def stop_at_pcm(controller, *args):
        pilot = controller.pilot
        if not pilot.failure and not controller.closing:
            assert pilot.current.clip == 1 and controller.audio._playing.id == pilot.actions[-1]["playback_id"]
            assert pilot.players[-1].inner.unplayed_pcm(controller.audio._playing.id)
            interruptions.append("stop")
        return stop(controller, *args)

    def select_at_pcm(controller, character):
        pilot = controller.pilot
        if pilot.initialized:
            assert character == "s1-hikari" and pilot.current.clip == 2
            assert controller.audio._playing.id == pilot.actions[-1]["playback_id"]
            assert pilot.players[-1].inner.unplayed_pcm(controller.audio._playing.id)
            interruptions.append("switch")
        return select(controller, character)

    monkeypatch.setattr(operator.NormalController, "stop", stop_at_pcm)
    monkeypatch.setattr(operator.NormalController, "select_character", select_at_pcm)
    if fault == "gui":
        render = operator._Window.render

        def wrong_history(window):
            render(window)
            p = window.controller.pilot
            if p.current and p.current.clip == 1 and window.controller.idle_boundary():
                window.history.setPlainText("different")

        monkeypatch.setattr(operator._Window, "render", wrong_history)

    root = tmp_path / "pilot"
    root.mkdir()
    (root / "evidence").mkdir()
    scope = dict(run_root=str(root), chat_path=str(root / "chat"), evidence_path=str(root / "evidence"),
                 output={"device_id_hex": "1234"}, references={}, mock_turns=[])
    for index, (session, label, action) in enumerate(operator._ORDER):
        speech = ("窓辺で待ちましょう。" if index in (3, 4) else f"固定の返答 {index} です。")
        scope["mock_turns"].append(dict(session=session, character=label, expected=action,
            user=f"固定の入力 {index} です。", full=f"窓の外を見る。『見回りは後で。』「{speech}」",
            segments=[dict(kind="narration", text="窓の外を見る。"), dict(kind="quote", text="見回りは後で。"),
                      dict(kind="speech", text=speech)]))
    pins = {}
    for label, character, seconds in (("A", "s1-akari", 1), ("B", "s1-hikari", 2)):
        path = make_wav(tmp_path / f"{label}.wav", seconds=seconds)
        pin = gate.FilePin(str(path), path.stat().st_size, sha256(path.read_bytes()).hexdigest())
        scope["references"][label] = dict(character_id=character, path=pin.path, sha256=pin.sha256, bytes=pin.bytes)
        pins[label] = pin
    device_id = scope["output"]["device_id_hex"]
    scope_sha = sha256(canonical(scope)).hexdigest()

    def plan(lane, label):
        spec = replace(synthetic_launch_spec(output_root=root / "chat" / "audio"),
                       work_root=str(root / "workers" / lane / "runtime"))
        return SimpleNamespace(lane=lane, launch=spec, device_id_hex=device_id, settings=None,
                               reference_file=pins[label], character_id=scope["references"][label]["character_id"],
                               group_root=root, scope_sha256=scope_sha, verify_scope=lambda: scope)

    plans = {1: (plan("1-A", "A"), plan("1-B", "B")), 2: (plan("2-A", "A"),)}
    natives, players, drivers, errors = [], [], [], []
    release_held, retries = [], []

    @contextmanager
    def native_factory(plans, approvals, ledger, launch, *, authorize_generation):
        instance = _Native(plans, ledger, launch, authorize_generation, fault)
        natives.append(instance)
        try:
            yield instance
        finally:
            instance.closed = all(peer.returned for peer in instance.peers)

    def player_factory(*args, **kwargs):
        player = _Player()
        if fault == "pcm":
            player.unplayed_pcm = lambda _: None
        if fault == "cleanup" and len(players) == 1:
            shutdown = player.shutdown

            def stalled_shutdown():
                if not player.shutdown_called:
                    player.release_failed = True
                shutdown()

            player.shutdown = stalled_shutdown
        players.append(player)
        return player

    def drive():
        window = next((w for w in qapp.topLevelWidgets() if isinstance(w, operator._Window) and w.isVisible()), None)
        if window is None:
            return
        c, p = window.controller, window.controller.pilot
        try:
            assert not c.api_enabled and c.mode == "http-offline" and not window.provider_box.isEnabled()
            if c.closing and window.audio_retry_button.isEnabled():
                assert fault == "cleanup" and not window.send_button.isEnabled() and not window.audio_toggle_button.isEnabled()
                retries.append(True)
                window.audio_retry_button.click()
            elif fault is None and p.current and p.current.clip == 2 and players[-1].active:
                players[-1].auto_release = False
                if len(p.actions) == 2 and len(release_held) < 3:
                    path = players[-1].paths[-1]
                    assert path.is_file() and not natives[-1].peers[-1].returned
                    assert not window.send_button.isEnabled() and not window.audio_toggle_button.isEnabled()
                    release_held.append(True)
                    if len(release_held) == 3:
                        players[-1].release()
            elif p.current and p.current.terminal == "completed" and players and players[-1].active:
                players[-1].finish()
            elif p.completed:
                window.close_button.click()
            elif window.audio_toggle_button.isEnabled():
                assert not c.audio.enabled and c.audio_backend == "managed-irodori"
                drivers.append((p.launch, "enable", c.selected_character_id))
                window.audio_toggle_button.click()
            elif window.send_button.isEnabled():
                assert window.editor.toPlainText() == p.next_turn.user
                drivers.append((p.launch, "send", p.next_turn.clip))
                window.send_button.click()
        except Exception as error:
            errors.append(error)
            p.fail("test_s47_driver_failed")

    def timeout():
        for window in qapp.topLevelWidgets():
            if isinstance(window, operator._Window) and window.isVisible():
                window.controller.pilot.fail("test_s47_timeout")

    timer, watchdog = QTimer(), QTimer()
    timer.timeout.connect(drive)
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(timeout)
    deadline = monotonic() + 300

    def run(launch):
        return operator.run_daily_voice_gui_modelled(scope, plans[launch], launch, deadline,
            scope_sha256=scope_sha, native_factory=native_factory, player_factory=player_factory,
            device_reader=lambda: (device_id, [device_id]))

    timer.start(5)
    watchdog.start(15000)
    try:
        if fault:
            code = {"wav": "s47_play_source_mismatch", "pcm": "s47_unplayed_pcm_unconfirmed",
                    "gui": "s47_gui_history_mismatch", "saved": "s47_modelled_native_stopped",
                    "cleanup": "s47_audio_owner_unconfirmed"}[fault]
            with pytest.raises(TtsWorkerError, match=code):
                run(1)
            assert (root / "evidence" / "ledger" / "fault.json").is_file()
            assert not (root / "evidence" / "ledger" / "launch-1-finish.json").exists()
            assert len(natives[0].peers) == len(players) == (2 if fault == "cleanup" else 1)
            assert all(peer.returned for peer in natives[0].peers) and all(player.physically_closed for player in players)
            assert sum(len(player.started) for player in players) == (3 if fault == "cleanup" else int(fault == "pcm"))
            assert len(retries) == int(fault == "cleanup")
            if fault in ("gui", "saved"):
                assert not (root / "evidence" / "ledger" / "launch-1-generate-1.json").exists()
            assert not any((root / "chat" / "audio").rglob("*.wav"))
        else:
            first = run(1)
            gate.write_once(root / "evidence" / "gui-closed-1.json", dict(scope_sha256=scope_sha, **first))
            second = run(2)
            assert first["store_id"] == second["store_id"] and first["conversations"] == second["conversations"]
            assert first["fixture_posts"] == 4 and second["fixture_posts"] == 1
            assert first["off_at_start"] and second["off_at_start"]
            assert [item["terminal"] for item in first["playbacks"] + second["playbacks"]] == [
                "cancelled", "cancelled", "completed", "completed"]
            assert [item["clip"] for item in first["actions"]] == [1, 2]
            assert interruptions == ["stop", "switch"]
            assert len(release_held) == 3
            assert [item["playback_id"] for item in first["actions"]] == [
                item["playback_id"] for item in first["playbacks"][:2]]
            assert all(native.closed for native in natives)
            assert [native.lanes_returned for native in natives] == [("1-A", "1-B"), ("2-A",)]
            assert all(player.physically_closed for player in players)
            assert drivers == [(1, "send", 0), (1, "enable", "s1-akari"), (1, "send", 1), (1, "send", 2),
                               (1, "enable", "s1-hikari"), (1, "send", 3), (2, "enable", "s1-akari"), (2, "send", 4)]
            generated = [frame["text"] for native in natives for frame in native.frames if frame["type"] == "generate"]
            assert generated == [item["segments"][-1]["text"] for item in scope["mock_turns"][1:]]
            DailyVoiceLedger(root, scope_sha).verify_finished(2)
    except TtsWorkerError:
        if errors:
            raise errors[0]
        raise
    finally:
        timer.stop()
        watchdog.stop()
    assert not errors
