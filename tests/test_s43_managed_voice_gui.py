"""Registered character voices through the normal GUI and a silent Native peer."""

from dataclasses import replace
import os
import pytest

from app.llm.http_offline import SyntheticBackend
from app.normal.irodori_launch import synthetic_launch_spec
from app.normal.managed_voice import ManagedVoiceConnection
from app.normal.reference_audio import DIRECTORY
from app.normal.tts_worker import TtsWorkerError
from test_normal_window import no_live_io
from test_s1_gui import wait
from test_s10_integration import connected, send
from test_s31_dialogue_gui import rows
from test_s31_structured_reply_probe import envelope
from test_s40_reference_audio import make_wav


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows save and reference leases")


def choose_managed(window):
    box = window.audio_source_box
    index = box.findData("managed-irodori")
    assert index >= 0 and box.model().item(index).isEnabled()
    box.setCurrentIndex(index)
    assert window._change_audio_source(index)


def select(qapp, controller, conversation):
    if controller.snapshot.selected != conversation.id:
        assert controller.switch(conversation.id)
        wait(qapp, controller.idle_boundary)


def register(qapp, controller, path):
    assert controller.register_reference_audio(controller.selected_character_id, path, None)
    wait(qapp, lambda: not controller.protection_busy)
    assert controller.protection_result.outcome == "complete"


def test_gui_uses_selected_registrations_and_preserves_them_after_switch_and_shutdown(qapp, connected, tmp_path):
    speech = "おかえりなさい。"
    raw = envelope(("narration", "うなずく。"), ("quote", "機械の表示です。"), ("speech", speech))
    full_reply = "うなずく。『機械の表示です。』「おかえりなさい。」"
    frames = []

    def peer_factory(spec):
        peer = connected.peer_factory(spec)
        request = peer.request

        def record(frame, cancel_event=None):
            frames.append(frame)
            return request(frame, cancel_event)

        peer.request = record
        return peer

    def composition(target):
        return ManagedVoiceConnection(synthetic_launch_spec(output_root=target.root / "audio"), peer_factory)

    controller, window, player = connected(mode="http-offline", backend_factory=lambda *_: SyntheticBackend(raw),
                                          managed_voice_factory=composition)
    assert controller.apply_preferences(replace(controller.preferences, structured_reply=True))
    assert not controller.api_enabled and not controller.audio.enabled and not connected.peers
    first = controller.selected_conversation
    second = next(item for item in controller.snapshot.conversations if item.character_id != first.character_id)
    root = controller.storage.target.root
    samples = (make_wav(tmp_path / "a.wav"), make_wav(tmp_path / "b.wav", seconds=2))
    for context, sample in zip((first, second), samples):
        select(qapp, controller, context)
        register(qapp, controller, sample)
    select(qapp, controller, first)

    choose_managed(window)
    assert window.audio_toggle_button.text() == "キャラクター音声を有効化"
    window.audio_toggle_button.click()
    wait(qapp, lambda: controller.audio_ready)
    assert send(qapp, controller, window, "1件目") == full_reply
    wait(qapp, lambda: player.active is not None)
    old = player.paths[0]
    assert old.is_file() and player.stop_calls == 0

    assert controller.create_sub("合成SUB")
    wait(qapp, controller.idle_boundary)
    sub = controller.selected_conversation
    assert sub.role == "SUB" and sub.character_id == first.character_id
    wait(qapp, lambda: not old.exists())
    assert controller.audio_ready and player.stop_calls
    assert send(qapp, controller, window, "SUBの返答") == full_reply
    wait(qapp, lambda: len(player.started) == 2)
    sub_wav = player.paths[-1]

    select(qapp, controller, second)
    wait(qapp, lambda: not sub_wav.exists())
    assert player.stop_calls and controller.audio.enabled and not controller.audio_ready
    assert send(qapp, controller, window, "2件目") == full_reply
    wait(qapp, lambda: len(player.started) == 3)
    assert len(connected.peers) == 2 and connected.peers[0].returned
    assert [f["character_session_id"] for f in frames if f["type"] == "prepare_voice"] == [
        first.character_id, second.character_id]
    for frame, context, sample in zip((f for f in frames if f["type"] == "prepare_voice"), (first, second), samples):
        managed = root / DIRECTORY / (context.character_id + ".wav")
        assert frame["reference"]["files"] == [str(managed)]
        assert managed.read_bytes() == sample.read_bytes()
    generated = [frame for frame in frames if frame["type"] == "generate"]
    assert [f["text"] for f in generated] == [speech, speech, speech]
    assert [f["character_session_id"] for f in generated] == [first.character_id, first.character_id, second.character_id]
    assert all(f.get("prepared_voice_id") and not {"no_ref", "reference", "reference_revision"} & f.keys() for f in generated)
    assert rows(controller, first.id) == [("SUCCEEDED", "1件目", full_reply)]
    assert rows(controller, sub.id) == [("SUCCEEDED", "SUBの返答", full_reply)]
    assert rows(controller, second.id) == [("SUCCEEDED", "2件目", full_reply)]

    controller.begin_close()
    wait(qapp, lambda: controller.state == "closed", timeout=8)
    assert controller.storage.physically_closed and controller.audio.physically_closed
    assert all(peer.returned for peer in connected.peers)
    assert not list((root / "audio").rglob("*.wav"))
    assert len(list((root / DIRECTORY).glob("*.wav"))) == 2
    reopened, reopened_window, _ = connected(root, managed_voice_factory=composition)
    assert reopened.audio_backend == "fake" and not reopened.audio.enabled and not reopened.api_enabled
    assert len(connected.peers) == 2
    assert "登録済み" in reopened_window.reference_status.text()


@pytest.mark.parametrize("state", ["missing", "pending", "corrupt"])
def test_unavailable_voice_preserves_text_and_never_creates_native_peer(qapp, connected, state):
    def composition(target):
        return ManagedVoiceConnection(synthetic_launch_spec(output_root=target.root / "audio"), connected.peer_factory)

    controller, window, player = connected(managed_voice_factory=composition)
    root = controller.storage.target.root / DIRECTORY
    character_id = controller.selected_character_id
    if state != "missing":
        root.mkdir()
        if state == "pending":
            (root / f".{character_id}.pending").mkdir()
        else:
            (root / f"{character_id}.wav").write_bytes(b"synthetic invalid WAV")
    choose_managed(window)
    window.audio_toggle_button.click()
    wait(qapp, lambda: "音声の準備に失敗" in controller.audio_message)
    assert send(qapp, controller, window)
    assert not controller.audio_ready and not connected.peers and not player.started


def test_voice_is_unavailable_in_standard_composition_even_with_registered_wav(qapp, connected, tmp_path):
    controller, window, _ = connected()
    register(qapp, controller, make_wav(tmp_path / "source.wav"))
    assert window.audio_source_box.findData("managed-irodori") == -1
    assert not controller.configure_audio_backend("managed-irodori")
    assert not connected.peers and not controller.audio.enabled


@pytest.mark.parametrize("reply_change", [{"cache_hit": False}, {"prepared_voice_id": "0" * 32}])
def test_reprepared_or_different_handle_cannot_publish_a_clip(qapp, connected, tmp_path, reply_change):
    def peer_factory(spec):
        peer = connected.peer_factory(spec)
        request = peer.request

        def wrong_handle(frame, cancel_event=None):
            response = request(frame, cancel_event)
            return {**response, **reply_change} if frame["type"] == "generate" else response

        peer.request = wrong_handle
        return peer

    def composition(target):
        return ManagedVoiceConnection(synthetic_launch_spec(output_root=target.root / "audio"), peer_factory)

    controller, window, player = connected(mode="http-offline", managed_voice_factory=composition,
                                          backend_factory=lambda *_: SyntheticBackend("「合成の一言です。」"))
    register(qapp, controller, make_wav(tmp_path / "source.wav"))
    choose_managed(window)
    window.audio_toggle_button.click()
    wait(qapp, lambda: controller.audio_ready)
    assert send(qapp, controller, window) == "「合成の一言です。」"
    wait(qapp, lambda: connected.peers[0].returned and not controller.audio.busy, timeout=6)
    assert not controller.audio_ready and not player.started
    assert not list((controller.storage.target.root / "audio").rglob("*.wav"))


def test_previous_reference_is_held_until_its_peer_really_returns(qapp, connected, tmp_path):
    controller, _, _ = connected()
    first = controller.selected_character_id
    other = next(item for item in controller.snapshot.conversations if item.character_id != first)
    for item, sample in ((controller.selected_conversation, "a.wav"), (other, "b.wav")):
        select(qapp, controller, item)
        register(qapp, controller, make_wav(tmp_path / sample))
    root = controller.storage.target.root
    spec = synthetic_launch_spec(output_root=root / "audio")
    synth = ManagedVoiceConnection(spec, connected.peer_factory).factory(root)()
    try:
        synth.prepare_cancellable(first, None)
        first_peer = connected.peers[0]
        close = first_peer.close
        first_peer.close = lambda: False  # No acknowledgement of physical return.
        try:
            with pytest.raises(TtsWorkerError, match="audio_worker_return_unknown"):
                synth.prepare_cancellable(other.character_id, None)
            assert len(connected.peers) == 1 and not first_peer.returned
            recorded = root / DIRECTORY / (first + ".wav")
            with pytest.raises(PermissionError):
                recorded.open("r+b")
        finally:
            first_peer.close = close
        synth.close()
        synth.prepare_cancellable(other.character_id, None)
        assert first_peer.returned and len(connected.peers) == 2
        with recorded.open("r+b"):
            pass
    finally:
        synth.close()


def test_switch_return_unknown_requires_gui_recheck_before_enabling_the_new_voice(qapp, connected, tmp_path):
    def composition(target):
        return ManagedVoiceConnection(synthetic_launch_spec(output_root=target.root / "audio"), connected.peer_factory)

    controller, window, player = connected(mode="http-offline", managed_voice_factory=composition,
                                          backend_factory=lambda *_: SyntheticBackend("「返答です。」"))
    first = controller.selected_conversation
    second = next(item for item in controller.snapshot.conversations if item.character_id != first.character_id)
    for item, sample in ((first, "a.wav"), (second, "b.wav")):
        select(qapp, controller, item)
        register(qapp, controller, make_wav(tmp_path / sample))
    select(qapp, controller, first)
    choose_managed(window)
    window.audio_toggle_button.click()
    wait(qapp, lambda: controller.audio_ready)
    peer = connected.peers[0]
    close = peer.close
    peer.close = lambda: False
    try:
        select(qapp, controller, second)
        assert send(qapp, controller, window, "切替後の本文") == "「返答です。」"
        wait(qapp, lambda: controller.audio_cleanup_unconfirmed and window.audio_retry_button.isEnabled())
        assert not controller.audio.enabled and not controller.audio.physically_closed
        assert not window.audio_toggle_button.isEnabled() and not controller.can_protect_data
        assert len(connected.peers) == 1 and not peer.returned and not player.started
    finally:
        peer.close = close

    window.audio_retry_button.click()
    wait(qapp, lambda: controller.can_configure_audio)
    assert peer.returned and len(connected.peers) == 1 and not player.started
    window.audio_toggle_button.click()
    wait(qapp, lambda: controller.audio_ready)
    assert send(qapp, controller, window, "確認後の本文") == "「返答です。」"
    wait(qapp, lambda: len(player.started) == 1)
    assert len(connected.peers) == 2
