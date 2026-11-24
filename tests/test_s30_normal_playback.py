"""Normal GUI with the production selector and synthetic PCM/device leaves."""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import wave

import pytest
from PySide6 import QtMultimedia
from PySide6.QtCore import QObject

from app.llm.http_offline import SyntheticBackend
from app.normal.audio import FakeSynthesizer, _QtPlayer
from app.normal.storage import NormalTarget
from app.s11 import quality_players
from app.services import audio_player
from app.services.pcm_playback import PcmPlayback
from test_audio_player import FakeMediaPlayer
from test_audio_tail_quality_players import no_live_io as fake_audio_output
from test_normal_window import gui, no_live_io
from test_s1_gui import wait


@pytest.mark.skipif(sys.platform != "win32", reason="Windows playback selection")
@pytest.mark.parametrize(
    "rate,supported,expected_backend",
    [(48000, True, "pcm"), (48000, False, "media"), (44100, True, "media")],
    ids=["supported-pcm", "unsupported-device", "unsupported-format"],
)
def test_normal_main_plays_stops_and_reopens_with_selected_backend(
    qapp, gui, monkeypatch, fake_audio_output, rate, supported, expected_backend,
):
    fake_audio_output.update(supported=supported, pcm_mode=True, raw_mode="held_active")
    monkeypatch.setattr(QtMultimedia, "QMediaDevices", quality_players.QMediaDevices)
    monkeypatch.setattr(QtMultimedia, "QAudioOutput", quality_players.QAudioOutput)
    media_instances = []
    media_type = QtMultimedia.QMediaPlayer

    class Media(FakeMediaPlayer):
        PlaybackState = media_type.PlaybackState
        MediaStatus = media_type.MediaStatus

        def __init__(self, owner):
            super().__init__()
            self.setParent(owner)
            media_instances.append(self)

        def deleteLater(self):
            QObject.deleteLater(self)

    monkeypatch.setattr(audio_player, "QMediaPlayer", Media)
    raw_samples = b"\x00\x01" * (rate // 10)
    writes = []

    def write_clip(synth, text, path):
        with wave.open(str(path), "wb") as clip:
            clip.setparams((1, 2, rate, 0, "NONE", ""))
            clip.writeframes(raw_samples)
        writes.append((synth, text, path))

    monkeypatch.setattr(FakeSynthesizer, "generate", write_clip)
    responses = {
        "first": "最初の合成返答です。",
        "stop_audio": "保存したあとで音声を停止します。",
        "after_stop": "停止後も続けられます。",
    }
    controller, window = gui(
        mode="http-offline", empty=True,
        backend_factory=lambda request, _: SyntheticBackend("「" + responses[request.user] + "」"),
    )
    assert not controller.api_enabled and not controller.audio.enabled
    window.show()
    window.main_button.click()
    wait(qapp, lambda: controller.idle_boundary() and controller.can_send)
    main = controller.selected_conversation
    assert main.role == "MAIN"
    assert [item.id for item in controller.snapshot.conversations] == [main.id]

    trace, created = [], []
    original_init = audio_player.AudioPlayer.__init__

    def observe_player(player, *args, **kwargs):
        original_init(player, *args, **kwargs)
        assert kwargs.get("media_player_factory") is None and kwargs.get("media_player") is None
        created.append(player)
        player.playback_attempt_started.connect(
            lambda event: trace.append(("started", event.playback_id, "", event.path.is_file())))
        player.playback_terminal.connect(
            lambda event: trace.append(("terminal", event.playback_id, event.outcome, event.path.is_file())))
        player.source_released.connect(
            lambda event: trace.append(("released", event.playback_id, "", event.path.is_file())))

    monkeypatch.setattr(audio_player.AudioPlayer, "__init__", observe_player)
    window.audio_toggle_button.click()
    wait(qapp, lambda: controller.audio.ready)
    worker = controller.audio._worker.thread
    target = controller.storage.target
    saved, playback_ids = [], []

    for number, (text, reply) in enumerate(responses.items(), 1):
        window.editor.setPlainText(text)
        assert window.send_button.isEnabled()
        window.send_button.click()
        wait(qapp, lambda: controller.idle_boundary() and len(controller.snapshot.turns) == number)
        wait(qapp, lambda: len(trace) == 3 * (number - 1) + 1)
        adapter = controller.audio._player
        assert isinstance(adapter, _QtPlayer) and created == [adapter.player]
        attempt = adapter.player._current
        backend = attempt.backend
        playback_ids.append(attempt.playback_id)
        wav = attempt.path
        assert wav.is_file()
        assert isinstance(backend, PcmPlayback if expected_backend == "pcm" else Media)
        assert adapter.unplayed_pcm("other-attempt") is None
        assert adapter.unplayed_pcm(attempt.playback_id) == ((0, 100_000) if expected_backend == "pcm" else None)
        assert controller.audio._worker.thread is worker and worker.is_alive()
        assert controller.snapshot.selected == main.id and controller.active is None

        turn = controller.snapshot.turns[-1]
        saved.append(turn)
        assert (turn.user, turn.assistant, turn.status) == (text, "「" + reply + "」", "SUCCEEDED")
        if number == 2:
            with closing(sqlite3.connect(target.database.as_uri() + "?mode=ro", uri=True)) as session:
                assert session.execute(
                    "SELECT status FROM turns WHERE conversation_id=? AND turn_id=?", (main.id, turn.id),
                ).fetchone() == ("SUCCEEDED",)
            assert window.stop_button.isEnabled()
            window.stop_button.click()
        elif expected_backend == "pcm":
            sink = fake_audio_output["raw"]
            sink._finish(sink.buffer)
            # The sink already consumed the WAV, before the settle terminal.
            assert adapter.unplayed_pcm(attempt.playback_id) is None
        else:
            assert backend.calls.count("play") == 1
            backend.mediaStatusChanged.emit(media_type.MediaStatus.EndOfMedia)

        wait(qapp, lambda: len(trace) == 3 * number and not wav.exists() and not controller.audio.can_stop)
        assert controller.snapshot.turns == tuple(saved) and controller.audio.ready
        assert controller.can_send and not controller.storage.physically_closed
        assert adapter.player.is_quiescent()

    assert len(set(playback_ids)) == 3 and len(writes) == 3
    assert writes[0][0] is writes[1][0] is writes[2][0]
    assert trace == [
        row for playback_id, outcome in zip(playback_ids, ("completed", "cancelled", "completed"))
        for row in (("started", playback_id, "", True), ("terminal", playback_id, outcome, True),
                    ("released", playback_id, "", True))
    ]
    if expected_backend == "pcm":
        assert fake_audio_output["starts"] == fake_audio_output["stops"] == ["pcm"] * 3
        assert fake_audio_output["opened"] == [raw_samples, raw_samples]
        assert not media_instances
    else:
        assert len(media_instances) == 3 and not fake_audio_output["starts"]

    history = window.history.toPlainText()
    window.close_button.click()
    wait(qapp, lambda: controller.state == "closed" and not window.isVisible())
    assert adapter.physically_closed and adapter.player is None and not worker.is_alive()
    assert controller.audio.physically_closed and controller.storage.physically_closed
    assert not list(Path(target.root).rglob("*.wav"))

    resumed, reopened = gui(target=NormalTarget.prepare(target.root, create=False), empty=True)
    assert resumed.selected_conversation.id == main.id and resumed.snapshot.turns == tuple(saved)
    assert reopened.history.toPlainText() == history
    assert not resumed.api_enabled and not resumed.audio.enabled and resumed.audio.physically_closed
    assert len(writes) == 3 and len(created) == 1
    reopened.close_button.click()
    wait(qapp, lambda: resumed.state == "closed")
    assert resumed.storage.physically_closed



@pytest.mark.parametrize("pcm_supported", [True, False])
@pytest.mark.skipif(sys.platform != "win32", reason="Windows playback selection")
def test_s30_comparison_uses_normal_selector_and_never_audibly_falls_back(
        qapp, fake_audio_output, monkeypatch, tmp_path, pcm_supported):
    from time import monotonic
    from app.normal.tts_worker import TtsWorkerError
    from app.s11 import quality_players

    file = tmp_path / "sample.wav"
    with wave.open(str(file), "wb") as clip:
        clip.setparams((1, 2, 48000, 0, "NONE", ""))
        clip.writeframes(b"\x00\x01" * 4800)
    fake_audio_output.update(supported=pcm_supported, pcm_mode=True)
    media_type = QtMultimedia.QMediaPlayer
    fallback_constructed = []

    class Media(FakeMediaPlayer):
        PlaybackState = media_type.PlaybackState
        MediaStatus = media_type.MediaStatus

        def __init__(self, owner):
            super().__init__()
            self.setParent(owner)
            fallback_constructed.append(True)

        def play(self):
            pytest.fail("S30 fallback crossed the audible boundary")

        def deleteLater(self):
            QObject.deleteLater(self)

    monkeypatch.setattr(audio_player, "QMediaPlayer", Media)

    def run():
        return quality_players.play_once(
            "gui", file, playback_id="s30", device_id_hex=b"trial-device".hex(),
            allowed=lambda: True, deadline=monotonic() + 2,
            pcm_comparison=True, normal_selection=True)

    if pcm_supported:
        result = run()
        assert result["owner_returned"] and result["position_ms"] == 100
        assert result["events"][1]["at"] >= result["pcm_idle_at"] + 0.5
        assert not fallback_constructed and fake_audio_output["starts"] == ["pcm"]
    else:
        with pytest.raises(TtsWorkerError, match="s29_player_start_refused"):
            run()
        assert fallback_constructed == [True] and not fake_audio_output["starts"]



@pytest.mark.parametrize("fault", [None, "first_incomplete", "wrong_exit", "boolean_exit", "float_exit"])
def test_fixed_output_order_and_single_attempt(qapp, tmp_path, monkeypatch, fault):
    from hashlib import sha256
    from types import SimpleNamespace
    from app.normal.tts_worker import TtsWorkerError
    from app.s11 import quality_players
    from app.s11.gate import write_once
    from scripts import prepare_s30_output_comparison as plan_tool

    prep, root = tmp_path / "prep", tmp_path / "evidence"
    prep.mkdir()
    fixture = tmp_path / "fixture.wav"
    fixture.write_bytes(b"local fake source")
    plan = dict(execution_sha="a" * 40, evidence_root=str(root),
                endpoints=[dict(step="bluetooth", device_id_hex=b"bt".hex()),
                           dict(step="wired", device_id_hex=b"wired".hex())],
                wav=dict(path=str(fixture), bytes=fixture.stat().st_size,
                         sha256=sha256(fixture.read_bytes()).hexdigest()),
                frames=4800, sample_rate=48000, idle_seconds=0.5, route_seconds=30)
    monkeypatch.setattr(plan_tool, "PREP", prep)
    monkeypatch.setattr(plan_tool, "plan_record", lambda sha, **kwargs: plan)
    monkeypatch.setattr(plan_tool, "endpoint_rows", lambda step: [row for row in plan["endpoints"] if row["step"] == step])
    write_once(prep / "trial-plan.json", plan)
    write_once(prep / "trial-binding.json", plan_tool.plan_binding(plan))

    selected = b"bt"
    monkeypatch.setattr(QtMultimedia, "QMediaDevices", SimpleNamespace(
        defaultAudioOutput=lambda: SimpleNamespace(id=lambda: selected)))
    pid, now = 831, 10.0
    monkeypatch.setattr(plan_tool, "os", SimpleNamespace(getpid=lambda: pid))
    called = []

    def play_once(route, path, *, allowed, device_id_hex, clock, pcm_comparison, normal_selection, **kwargs):
        assert route == "gui" and path == fixture and allowed()
        assert pcm_comparison and normal_selection and bytes.fromhex(device_id_hex) == selected
        called.append(device_id_hex)
        return dict(events=[dict(kind="started", outcome="", at=now),
                            dict(kind="terminal", outcome="completed", at=now + 1),
                            dict(kind="released", outcome="", at=now + 1.1)],
                    duration_ms=100, position_ms=100, owner_returned=True,
                    pcm_idle_at=now + (0.8 if fault == "first_incomplete" else 0.4))

    monkeypatch.setattr(quality_players, "play_once", play_once)

    def run(step, approval=None):
        return plan_tool.run_approved_output(
            plan, step, approval or plan_tool.approval_record(plan, step), clock=lambda: now)

    with pytest.raises(RuntimeError, match="exact playback approval"):
        run("bluetooth", dict(plan_tool.approval_record(plan, "bluetooth"), playback_approved=False))
    with pytest.raises(RuntimeError, match="default output"):
        run("wired")
    assert not root.exists() and not called

    if fault == "first_incomplete":
        with pytest.raises(TtsWorkerError, match="s29_playback_unconfirmed"):
            run("bluetooth")
        assert plan_tool._record(root / "bluetooth-result.json")["state"] == "UNKNOWN"
        selected = b"wired"
        with pytest.raises((OSError, ValueError, TtsWorkerError)):
            run("wired")
        assert called == [b"bt".hex()]
        return

    first = run("bluetooth")
    with pytest.raises(FileExistsError):
        run("bluetooth")
    selected = b"wired"
    with pytest.raises((OSError, ValueError, TtsWorkerError)):
        run("wired")  # A result alone is insufficient to switch outputs.
    assert not (root / "wired-start.json").exists()
    first_digest = sha256((root / "bluetooth-result.json").read_bytes()).hexdigest()
    exit_code = {"boolean_exit": False, "float_exit": 0.0}.get(fault, 0)
    write_once(root / "bluetooth-exit.json", dict(exit_code=exit_code, process_absent=True, exclusive_wav_read=True,
        operator_pid=first["operator_pid"], result_sha256="0" * 64 if fault == "wrong_exit" else first_digest))
    pid, now = 832, 15.0
    if fault:
        with pytest.raises(RuntimeError, match="first route exit"):
            run("wired")
        assert called == [b"bt".hex()]
        return
    assert run("wired")["state"] == "PASS"
    with pytest.raises(RuntimeError, match="already used"):
        run("wired")
    assert called == [b"bt".hex(), b"wired".hex()]

def test_plan_refuses_a_new_bluetooth_id_with_the_same_label(monkeypatch):
    from scripts import prepare_s30_output_comparison as plan_tool

    execution = "a" * 40
    monkeypatch.setattr(plan_tool, "repository_state", lambda: (execution, True))
    monkeypatch.setattr(plan_tool, "verify_sources", lambda: ({}, b"historical-id".hex()))
    monkeypatch.setattr(plan_tool, "endpoint_rows", lambda: [
        dict(step="bluetooth", label=plan_tool.ENDPOINTS[0][1], device_id_hex=b"new-id".hex()),
        dict(step="wired", label=plan_tool.ENDPOINTS[1][1], device_id_hex=b"wired-id".hex()),
    ])
    with pytest.raises(RuntimeError, match="S29 baseline"):
        plan_tool.plan_record(execution)


def test_measured_output_snapshot_can_bind_both_then_validate_wired_alone():
    from scripts import prepare_s30_output_comparison as plan_tool

    snapshot = [
        dict(label=plan_tool.ENDPOINTS[0][1], id=b"bt".hex(), pcm=True),
        dict(label=plan_tool.ENDPOINTS[1][1], id=b"wired".hex(), pcm=True),
    ]
    rows = plan_tool.bind_outputs(snapshot)
    assert [row["step"] for row in rows] == ["bluetooth", "wired"]
    assert plan_tool.bind_outputs(snapshot[1:], "wired") == rows[1:]
    with pytest.raises(RuntimeError, match="bluetooth"):
        plan_tool.bind_outputs(snapshot[1:], "bluetooth")
