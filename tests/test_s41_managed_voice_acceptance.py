"""One normal GUI turn over fixed HTTP text, a synthetic WAV, and silent peers."""

from dataclasses import replace
from hashlib import sha256

import pytest

from app.llm.http_offline import SyntheticBackend
from app.normal import backup, reference_audio as references
from app.normal.irodori_launch import VoiceSnapshot, synthetic_launch_spec
from app.normal.tts_worker import TtsWorkerError
from app.s11 import gate, reference_gate
from test_s10_integration import connected, no_live_io, ready, send
from test_s1_gui import wait
from test_s31_dialogue_gui import rows
from test_s31_structured_reply_probe import envelope
from test_s40_reference_audio import make_wav


PROMPT = "今日の確認を一言でお願いします。"
NARRATION = "窓辺から振り返る。"
QUOTE = "準備は終わったよ。"
SPEECH = "こちらは準備できています。"
FULL_REPLY = f"{NARRATION}『{QUOTE}』「{SPEECH}」"


def freeze_selected_reference(controller, destination):
    """Exercise the prospective source boundary on fixtures under pytest's root."""
    selection = controller.selected_conversation
    if not controller.can_protect_data or selection is None or selection.role != "MAIN":
        raise ValueError("main_not_ready")
    target = controller.storage.target
    root = target.root
    character_id = selection.character_id
    confirmed = references.reference_audio(root, character_id, confirm=True)
    if confirmed is None:
        raise ValueError("missing_reference")
    source = root / references.DIRECTORY / f"{character_id}.wav"
    raw = backup._read(source, references.MAX_BYTES)
    if sha256(raw).hexdigest() != confirmed.digest:
        raise ValueError("managed_reference_changed")
    with destination.open("xb") as output:
        output.write(raw)
    pin = gate.FilePin(str(destination), len(raw), confirmed.digest)
    reference_gate.reference_format(destination)
    pin.verify()
    return target, selection, pin


def confirm_trial_binding(controller, target, selection, pin):
    current_target = controller.storage.target
    if (current_target.root, current_target.store_id) != (target.root, target.store_id):
        raise ValueError("store_changed")
    current = controller.selected_conversation
    if (not controller.can_protect_data or current is None or current.role != "MAIN"
            or (current.id, current.character_id) != (selection.id, selection.character_id)):
        raise ValueError("selection_changed")
    reference = references.reference_audio(target.root, current.character_id, confirm=True)
    if reference is None or reference.digest != pin.sha256:
        raise ValueError("managed_reference_changed")
    pin.verify()


def observing_peer_factory(connected, pin, character_id, accepted, rejected):
    def factory(spec):
        peer = connected.peer_factory(spec)
        send_frame = peer.request
        prepared = None

        def request(frame, cancel_event=None):
            nonlocal prepared
            kind = frame["type"]
            if kind in ("prepare_voice", "generate"):
                try:
                    pin.verify()
                    if (frame.get("character_session_id") != character_id or frame.get("no_ref")
                            or frame.get("reference", {}).get("files") != [pin.path]):
                        raise TtsWorkerError("unexpected_reference")
                    if kind == "generate" and (prepared is None or prepared != (
                            frame.get("prepared_voice_id"), frame.get("reference_revision"))):
                        raise TtsWorkerError("unexpected_handle")
                except TtsWorkerError:
                    rejected.append(kind)
                    raise
            response = send_frame(frame, cancel_event)
            if kind == "prepare_voice":
                prepared = response["prepared_voice_id"], response["reference_revision"]
            elif kind == "generate":
                assert prepared == (response["prepared_voice_id"], response["reference_revision"])
                assert response["cache_hit"] is True
            accepted.append((kind, frame.get("character_session_id"), frame.get("text")))
            return response

        peer.request = request
        return peer
    return factory


@pytest.mark.parametrize("scenario", ["selected", "copy_changed_after_prepare", "character_switched"])
def test_registered_reference_through_a_normal_gui_turn(qapp, connected, tmp_path, scenario):
    body = envelope(("narration", NARRATION), ("quote", QUOTE), ("speech", SPEECH))
    backend = SyntheticBackend(body)
    controller, window, player = connected(mode="http-offline", backend_factory=lambda *_: backend)
    assert controller.apply_preferences(replace(controller.preferences, structured_reply=True))

    first = controller.selected_conversation
    second = next(conv for conv in controller.snapshot.conversations if conv.character_id != first.character_id)
    samples = (make_wav(tmp_path / "first.wav"), make_wav(tmp_path / "second.wav", seconds=2))
    for conversation, sample in zip((first, second), samples):
        if controller.snapshot.selected != conversation.id:
            assert controller.switch(conversation.id)
            wait(qapp, controller.idle_boundary)
        assert controller.register_reference_audio(conversation.character_id, sample, None)
        wait(qapp, lambda: not controller.protection_busy)
        assert controller.protection_result.outcome == "complete"

    frozen = tmp_path / "trial-reference.wav"
    target, selection, pin = freeze_selected_reference(controller, frozen)
    assert selection.id == second.id
    assert frozen.read_bytes() == samples[1].read_bytes() != samples[0].read_bytes()
    confirm_trial_binding(controller, target, selection, pin)
    accepted, rejected = [], []
    voice = VoiceSnapshot(reference={"files": [pin.path]}, revision=pin.sha256)
    spec = synthetic_launch_spec(output_root=controller.storage.target.root / "audio")
    assert controller.configure_irodori(spec, {selection.character_id: voice},
        peer_factory=observing_peer_factory(connected, pin, selection.character_id, accepted, rejected))
    ready(qapp, controller, window)

    if scenario == "copy_changed_after_prepare":
        frozen.write_bytes(samples[0].read_bytes())
    elif scenario == "character_switched":
        assert controller.switch(first.id)
        wait(qapp, controller.idle_boundary)

    cid = controller.selected_conversation.id
    assert send(qapp, controller, window, PROMPT) == FULL_REPLY
    assert FULL_REPLY in window.history.toPlainText()
    assert rows(controller, cid) == [("SUCCEEDED", PROMPT, FULL_REPLY)]
    assert len(backend.streams) == 1 and backend.streams[0].closed

    if scenario == "selected":
        wait(qapp, lambda: player.active is not None)
        output = player.paths[0]
        assert output.is_file() and len(player.started) == 1
        player.finish()
        wait(qapp, lambda: not output.exists())
    elif scenario == "copy_changed_after_prepare":
        wait(qapp, lambda: rejected == ["generate"])
    else:
        wait(qapp, lambda: "音声の準備に失敗" in controller.audio_message)
        assert not controller.audio.ready

    controller.begin_close()
    wait(qapp, lambda: controller.state == "closed", timeout=8)
    assert controller.storage.physically_closed and controller.audio.physically_closed
    assert all(peer.returned for peer in connected.peers)
    handles = [(kind, character, text) for kind, character, text in accepted if kind in ("prepare_voice", "generate")]
    expected = [("prepare_voice", selection.character_id, None)]
    if scenario == "selected":
        expected.append(("generate", selection.character_id, SPEECH))
        assert not rejected and len(player.started) == 1
    else:
        assert not player.started
    assert handles == expected
    assert not list((controller.storage.target.root / "audio").rglob("*.wav"))


@pytest.mark.parametrize("scenario", ["missing", "pending", "invalid"])
def test_unavailable_registered_audio_cannot_be_frozen(qapp, connected, tmp_path, scenario):
    controller, _, player = connected()
    root = controller.storage.target.root / references.DIRECTORY
    character_id = controller.selected_character_id
    if scenario != "missing":
        root.mkdir()
        if scenario == "pending":
            (root / f".{character_id}.pending").mkdir()
        else:
            (root / f"{character_id}.wav").write_bytes(b"invalid WAV fixture")
    destination = tmp_path / "trial-reference.wav"
    with pytest.raises(ValueError):
        freeze_selected_reference(controller, destination)
    assert not destination.exists() and not player.started
    assert not connected.peers and not controller.audio.enabled and not controller.api_enabled


def test_replacing_saved_audio_invalidates_the_prior_trial_pin(qapp, connected, tmp_path):
    controller, _, player = connected()
    character_id = controller.selected_character_id
    first = make_wav(tmp_path / "original.wav")
    second = make_wav(tmp_path / "replacement.wav", seconds=2)
    assert controller.register_reference_audio(character_id, first, None)
    wait(qapp, lambda: not controller.protection_busy)
    assert controller.protection_result.outcome == "complete"
    target, selection, pin = freeze_selected_reference(controller, tmp_path / "trial-reference.wav")
    confirm_trial_binding(controller, target, selection, pin)

    current = references.reference_audio(controller.storage.target.root, character_id, confirm=True)
    assert controller.register_reference_audio(character_id, second, current)
    wait(qapp, lambda: not controller.protection_busy)
    assert controller.protection_result.outcome == "complete"
    with pytest.raises(ValueError, match="managed_reference_changed"):
        confirm_trial_binding(controller, target, selection, pin)
    pin.verify()  # A valid old copy alone cannot admit this trial.
    assert not connected.peers and not player.started


def test_restored_copy_with_the_same_ids_is_a_different_trial_target(qapp, connected, tmp_path):
    controller, _, _ = connected()
    source = make_wav(tmp_path / "original.wav")
    assert controller.register_reference_audio(controller.selected_character_id, source, None)
    wait(qapp, lambda: not controller.protection_busy)
    assert controller.protection_result.outcome == "complete"
    target, selection, pin = freeze_selected_reference(controller, tmp_path / "trial-reference.wav")

    included, restored = tmp_path / "included", tmp_path / "restored"
    for operation, arguments in (("create_backup", (included, True)), ("restore_backup", (included, restored))):
        assert controller.protect_data(operation, *arguments)
        wait(qapp, lambda: not controller.protection_busy)
        assert controller.protection_result.outcome == "complete"

    reopened, _, player = connected(restored)
    assert reopened.storage.target.store_id == target.store_id
    assert reopened.selected_conversation.id == selection.id
    assert reopened.selected_character_id == selection.character_id
    restored_reference = references.reference_audio(restored, selection.character_id, confirm=True)
    assert restored_reference.digest == pin.sha256
    with pytest.raises(ValueError, match="store_changed"):
        confirm_trial_binding(reopened, target, selection, pin)
    assert not connected.peers and not player.started
