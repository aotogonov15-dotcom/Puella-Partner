"""Production normal audio adapter over synthetic endpoints, HTTP and Native peers."""

from collections import deque
import sys
from threading import Event

import pytest
from PySide6 import QtMultimedia
from PySide6.QtCore import QObject

from app.llm.http_offline import SyntheticBackend
from app.normal.irodori_launch import synthetic_launch_spec
from app.normal.managed_voice import ManagedVoiceConnection
from app.normal.native_peer import offline_native_peer_factory
from app.normal.reference_audio import DIRECTORY
from app.normal.storage import NormalTarget
from app.s11 import quality_players
from app.services import audio_player
from test_audio_player import FakeMediaPlayer
from test_audio_tail_quality_players import no_live_io as fake_audio_output
from test_normal_window import gui, no_live_io
from test_s1_gui import wait
from test_s10_integration import send
from test_s31_dialogue_gui import rows, select_reply_format
from test_s31_structured_reply_probe import envelope
from test_s40_reference_audio import make_wav
from test_s43_managed_voice_gui import choose_managed, register


def install_mock_endpoints(monkeypatch, fake_audio_output):
    monkeypatch.setattr(QtMultimedia, "QMediaDevices", quality_players.QMediaDevices)
    monkeypatch.setattr(QtMultimedia, "QAudioOutput", quality_players.QAudioOutput)
    state = fake_audio_output
    state.update(supported=False, media=[], defer_release=False, before_source=lambda _: None)
    media_type = QtMultimedia.QMediaPlayer

    class Media(FakeMediaPlayer):
        PlaybackState = media_type.PlaybackState
        MediaStatus = media_type.MediaStatus

        def __init__(self, owner):
            super().__init__()
            self.setParent(owner)
            self.on_set_source = lambda: state["before_source"](self.audio_output)
            state["media"].append(self)

        def deleteLater(self):
            if not state["defer_release"]:
                QObject.deleteLater(self)

    monkeypatch.setattr(audio_player, "QMediaPlayer", Media)
    return state


@pytest.fixture
def endpoints(monkeypatch, fake_audio_output, gui):
    state = install_mock_endpoints(monkeypatch, fake_audio_output)
    yield state
    state["defer_release"] = False
    # Release any test-held backend before the normal GUI fixture closes.
    for controller in gui.controllers:
        adapter = controller.audio._player
        if adapter and adapter.player:
            for attempt in adapter.player._release_pending.values():
                if attempt.destruction_requested:
                    QObject.deleteLater(attempt.backend)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows registered reference and store leases")
def test_registered_voice_disconnect_keeps_free_input_and_requires_new_enable(qapp, gui, endpoints, tmp_path):
    target = NormalTarget.prepare(tmp_path / "isolated", create=True)
    peers, commands = [], []
    hold_http, return_worker = Event(), Event()
    gui.releases.extend((hold_http, return_worker))
    inputs = deque()
    quote, narration = "表示は閉館です。", "窓の外を見ます。"
    spoken = {text: text + "への返事です。" for text in ("甲の自由入力", "乙の自由入力", "切断中の入力", "再有効化後の入力")}

    def peer_factory(spec):
        peer = offline_native_peer_factory(spec)
        peers.append(peer)
        request, close = peer.request, peer.close

        def record(frame, cancel_event=None):
            commands.append(frame)
            return request(frame, cancel_event)

        def held_close():
            if len(peers) > 1 and peer is peers[1]:
                assert return_worker.wait(6)
            return close()

        peer.request, peer.close = record, held_close
        return peer

    def backend(request, _control):
        inputs.append(request.user)
        response = SyntheticBackend(envelope(("narration", narration), ("quote", quote),
                                             ("speech", spoken[request.user])))
        if request.user == "切断中の入力":
            connect = response.connect_tcp

            def held_connect(*args, **kwargs):
                assert hold_http.wait(6)
                return connect(*args, **kwargs)

            response.connect_tcp = held_connect
        return response

    def full(text):
        return narration + f"『{quote}』「{spoken[text]}」"

    connection = ManagedVoiceConnection(synthetic_launch_spec(output_root=target.root / "audio"), peer_factory)
    controller, window = gui(mode="http-offline", target=target, backend_factory=backend, managed_voice=connection)
    window._distinguish_audio_stop = True  # Same option as app.normal.__main__.
    window.show()
    select_reply_format(window, True)
    first = controller.selected_conversation
    second = next(item for item in controller.snapshot.conversations if item.character_id != first.character_id)
    for item, seconds in ((first, 1), (second, 2), (first, None)):
        window.character_box.setCurrentIndex(window.character_box.findData(item.character_id))
        wait(qapp, lambda: controller.idle_boundary() and controller.selected_character_id == item.character_id)
        if seconds:
            register(qapp, controller, make_wav(tmp_path / (item.character_id + ".wav"), seconds=seconds))

    assert not controller.audio.enabled and not controller.api_enabled and not peers and not endpoints["monitors"]
    choose_managed(window)
    assert not controller.audio.enabled and window.audio_toggle_button.text() == "キャラクター音声を有効化"
    window.audio_toggle_button.click()
    wait(qapp, lambda: controller.audio_ready)
    assert send(qapp, controller, window, "甲の自由入力") == full("甲の自由入力")
    wait(qapp, lambda: len(endpoints["media"]) == 1 and controller.audio._playing is not None)
    first_wav = controller.audio._playing.path
    assert first_wav.is_file() and window.stop_button.text() == "音声を停止"
    window.stop_button.click()
    wait(qapp, lambda: not first_wav.exists())
    assert controller.audio.enabled and rows(controller, first.id) == [("SUCCEEDED", "甲の自由入力", full("甲の自由入力"))]

    window.character_box.setCurrentIndex(window.character_box.findData(second.character_id))
    wait(qapp, lambda: controller.idle_boundary() and controller.selected_character_id == second.character_id)
    assert send(qapp, controller, window, "乙の自由入力") == full("乙の自由入力")
    wait(qapp, lambda: len(endpoints["media"]) == 2 and controller.audio._playing is not None)
    old_wav = controller.audio._playing.path
    old_media = endpoints["media"][-1]
    assert old_wav.is_file() and len(peers) == 2 and peers[0].returned
    endpoints["defer_release"] = True
    window.editor.setPlainText("切断中の入力")
    window.send_button.click()
    wait(qapp, lambda: controller.state == "generating" and len(inputs) == 3)

    old_monitor = endpoints["monitors"][-1]
    # Qt can deliver a notification after the snapshot has returned to the same ID.
    old_monitor.audioOutputsChanged.emit()
    assert "stop" in old_media.calls and old_wav.is_file()
    endpoints["reported_id"] = b"reconnected-device"
    wait(qapp, lambda: not controller.audio.enabled)
    assert controller.state == "generating" and controller.active is not None and not controller.closing
    assert old_wav.is_file() and not peers[1].returned and "切断" in window.audio_status.text()
    assert not window.audio_toggle_button.isEnabled()
    hold_http.set()
    wait(qapp, lambda: controller.idle_boundary() and len(controller.snapshot.turns) == 2)
    saved = [("SUCCEEDED", text, full(text)) for text in ("乙の自由入力", "切断中の入力")]
    assert rows(controller, second.id) == saved and full("切断中の入力") in window.history.toPlainText()
    assert window.send_button.isEnabled() and not window.audio_toggle_button.isEnabled()
    assert old_wav.is_file() and old_media.calls.count("play") == 1

    endpoints["defer_release"] = False
    QObject.deleteLater(old_media)
    wait(qapp, lambda: not old_wav.exists())
    assert not window.audio_toggle_button.isEnabled() and not peers[1].returned
    return_worker.set()
    wait(qapp, lambda: controller.audio.physically_closed and window.audio_toggle_button.isEnabled())
    assert peers[1].returned and not controller.audio.enabled and len(endpoints["media"]) == 2
    assert "もう一度有効" in window.audio_status.text()
    window.audio_toggle_button.click()
    wait(qapp, lambda: controller.audio_ready)
    assert send(qapp, controller, window, "再有効化後の入力") == full("再有効化後の入力")
    wait(qapp, lambda: len(endpoints["media"]) == 3 and controller.audio._playing is not None)
    assert bytes(endpoints["media"][-1].audio_output.device().id()) == b"reconnected-device"
    assert [(frame["character_session_id"], frame["text"]) for frame in commands if frame["type"] == "generate"] == [
        (first.character_id, spoken["甲の自由入力"]), (second.character_id, spoken["乙の自由入力"]),
        (second.character_id, spoken["再有効化後の入力"]),
    ]
    assert [frame["reference"]["files"] for frame in commands if frame["type"] == "prepare_voice"] == [
        [str(target.root / DIRECTORY / (item.character_id + ".wav"))] for item in (first, second, second)
    ]
    window.close_button.click()
    wait(qapp, lambda: controller.state == "closed", timeout=8)
    assert controller.storage.physically_closed and controller.audio.physically_closed
    assert all(peer.returned for peer in peers) and not list((target.root / "audio").rglob("*.wav"))
    reopened, reopened_window = gui(target=NormalTarget.prepare(target.root, create=False), managed_voice=connection)
    assert rows(reopened, second.id) == saved + [("SUCCEEDED", "再有効化後の入力", full("再有効化後の入力"))]
    assert not reopened.audio.enabled and not reopened.api_enabled and len(peers) == 3
    assert "無効" in reopened_window.audio_status.text()


@pytest.mark.parametrize("fault", ["changed", "absent", "backend"])
def test_normal_output_fences_new_playback_and_keeps_text_on_route_fault(qapp, gui, endpoints, fault):
    reply = "「音声出力を模擬します。」"
    controller, window = gui(mode="http-offline", backend_factory=lambda *_: SyntheticBackend(reply))
    endpoints.update(reported_id=b"", available_ids=[])
    window.audio_toggle_button.click()
    wait(qapp, lambda: controller.audio.physically_closed and window.audio_toggle_button.isEnabled())
    assert not controller.audio.enabled and "出力先を確認できません" in window.audio_status.text()

    endpoints.update(reported_id=b"initial", available_ids=[b"initial", b"alternate"])
    window.audio_toggle_button.click()
    wait(qapp, lambda: controller.audio_ready)
    if fault == "changed":
        # During source binding, a route change must fence actual backend.play().
        endpoints["before_source"] = lambda output: output.deviceChanged.emit()
    elif fault == "absent":
        # Missing route without Qt's change signal must still be caught by polling.
        endpoints["available_ids"] = [b"alternate"]
    assert send(qapp, controller, window, "自由入力") == reply
    if fault == "backend":
        wait(qapp, lambda: controller.audio._playing is not None and bool(endpoints["media"]))
        media = endpoints["media"][-1]
        assert media.calls.count("play") == 1
        media.errorOccurred.emit(QtMultimedia.QMediaPlayer.Error.ResourceError, "synthetic output error")

    wait(qapp, lambda: not controller.audio.enabled and controller.audio.physically_closed
         and window.audio_toggle_button.isEnabled())
    assert not list((controller.storage.target.root / "audio").rglob("*.wav"))
    assert rows(controller, controller.selected_conversation.id) == [("SUCCEEDED", "自由入力", reply)]
    assert window.send_button.isEnabled() and window.audio_toggle_button.isEnabled()
    assert "もう一度有効" in window.audio_status.text()
    if fault != "backend":
        assert all("play" not in media.calls for media in endpoints["media"])
