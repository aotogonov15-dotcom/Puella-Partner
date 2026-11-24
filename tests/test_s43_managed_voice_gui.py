"""Registered character voices through the normal GUI and a silent Native peer."""

from dataclasses import replace
import os
from pathlib import Path
from threading import Event
import pytest
from PySide6.QtWidgets import QInputDialog

from app.llm.http_offline import SyntheticBackend
from app.normal.irodori_launch import synthetic_launch_spec
from app.normal.managed_voice import ManagedVoiceConnection
from app.normal.reference_audio import DIRECTORY
from app.normal.tts_worker import TtsWorkerError
from app.s1.model import TerminalWrite
from test_normal_window import no_live_io
from test_s1_gui import wait
from test_s10_integration import connected, send
from test_s31_dialogue_gui import rows, select_reply_format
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


@pytest.mark.parametrize("structured,outcome", [
    (True, "committed"), (False, "committed"), (True, "absent"),
    (True, "pending"), (True, "stopped"),
])
def test_store_bound_voice_requires_first_save_confirmation(qapp, connected, tmp_path, monkeypatch, structured, outcome):
    from app.normal import controller as normal

    speech = "おかえりなさい。"
    full = f"うなずく。『機械の表示です。』「{speech}」"
    raw = envelope(("narration", "うなずく。"), ("quote", "機械の表示です。"), ("speech", speech)) if structured else full
    blocked, release = Event(), Event()
    connected.releases.append(release)
    fault = outcome in ("absent", "pending")

    def hook(stage, command, _connection):
        if not isinstance(command, TerminalWrite):
            return
        if stage == "before_commit":
            blocked.set()
            assert release.wait(8), "synthetic save barrier did not return"
            if fault and outcome == "absent":
                raise OSError("synthetic terminal save failure")
        if stage == "after_commit" and fault and outcome == "pending":
            raise OSError("synthetic terminal result loss")
        if stage == "before_fence" and fault and outcome == "pending":
            raise OSError("synthetic reconciliation failure")

    make_storage = normal.normal_storage
    monkeypatch.setattr(normal, "normal_storage", lambda target, characters: make_storage(target, characters, hook=hook))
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
        return ManagedVoiceConnection(synthetic_launch_spec(output_root=target.root / "audio"),
                                      peer_factory, store_id=target.store_id)

    controller, window, player = connected(mode="http-offline", backend_factory=lambda *_: SyntheticBackend(raw),
                                          managed_voice_factory=composition)
    select_reply_format(window, structured)
    register(qapp, controller, make_wav(tmp_path / "synthetic-reference.wav", seconds=1))
    choose_managed(window)
    window.audio_toggle_button.click()
    wait(qapp, lambda: controller.audio_ready)
    window.editor.setPlainText("ただいま。")
    window.send_button.click()
    prepared = ["preload", "claim_character", "prepare_voice"]
    try:
        wait(qapp, blocked.is_set)
        controller.poll()
        assert controller.state == "saving" and [frame["type"] for frame in frames] == prepared
        assert not player.started
        if outcome == "stopped":
            assert window.stop_button.isEnabled()
            window.stop_button.click()
            assert not controller.audio.can_stop
        release.set()

        if fault:
            wait(qapp, lambda: controller.state == ("unsaved" if outcome == "absent" else "pending"))
            assert controller.unsaved_text == full and not controller.audio.can_stop
    finally:
        fault = False
        release.set()
        if controller.state in ("unsaved", "pending"):
            window.retry_button.click()
    wait(qapp, controller.idle_boundary)
    assert rows(controller, controller.snapshot.selected) == [("SUCCEEDED", "ただいま。", full)]
    assert controller.session_requests_used == 1
    if outcome == "committed":
        wait(qapp, lambda: bool(player.started))
        assert [frame["text"] for frame in frames if frame["type"] == "generate"] == [speech]
    else:
        assert not player.started and [frame["type"] for frame in frames] == prepared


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


def test_main_sub_main_registered_voice_separates_audio_release_from_saved_history(
        qapp, connected, tmp_path, monkeypatch):
    initial, branch, resumed, closing = "MAINの最初", "SUBだけの入力", "MAINの続き", "MAINの最後"
    segments = {
        initial: (("speech", "おかえりなさい。"), ("narration", "帳簿を開く。"),
                  ("quote", "受付は右です。"), ("speech", "続きを始めましょう。")),
        branch: (("narration", "別の紙を取る。"), ("speech", "こちらはサブの話です。"),
                 ("speech", "これもサブだけです。")),
        resumed: (("quote", "ここは資料室です。"), ("speech", "メインの話に戻ります。")),
        closing: (("narration", "手を振る。"), ("speech", "またお話ししましょう。")),
    }
    full = {
        initial: "「おかえりなさい。」帳簿を開く。『受付は右です。』「続きを始めましょう。」",
        branch: "別の紙を取る。「こちらはサブの話です。」「これもサブだけです。」",
        resumed: "『ここは資料室です。』「メインの話に戻ります。」",
        closing: "手を振る。「またお話ししましょう。」",
    }
    requests, exchanges, events = [], [], []

    def response(request, _control):
        requests.append((request.user, request.history))
        return SyntheticBackend(envelope(*segments[request.user]))

    def peer_factory(spec):
        peer = connected.peer_factory(spec)
        request = peer.request

        def record(frame, cancel_event=None):
            reply = request(frame, cancel_event)
            exchanges.append((frame, reply))
            return reply

        peer.request = record
        return peer

    def composition(target):
        return ManagedVoiceConnection(synthetic_launch_spec(output_root=target.root / "audio"), peer_factory)

    def generations():
        return [(frame, reply) for frame, reply in exchanges if frame["type"] == "generate"]

    controller, window, player = connected(
        mode="http-offline", backend_factory=response, managed_voice_factory=composition)
    select_reply_format(window, True)
    main = controller.selected_conversation
    root = controller.storage.target.root
    register(qapp, controller, make_wav(tmp_path / "source.wav"))
    poll = player.poll

    def record_events():
        batch = poll()
        events.extend(batch)
        return batch

    def queued_for_playback(path):
        # The Native reply precedes WAV inspection and admission to this queue.
        operation = controller.audio._current
        return operation is not None and [clip.path for clip in operation.clips] == [path]

    monkeypatch.setattr(player, "poll", record_events)
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("合成SUB", True))
    choose_managed(window)
    window.audio_toggle_button.click()
    wait(qapp, lambda: controller.audio_ready)
    assert not controller.api_enabled and len(connected.peers) == 1
    peer = connected.peers[0]

    assert send(qapp, controller, window, initial) == full[initial]
    for count in (1, 2):
        wait(qapp, lambda: len(player.started) == count and player.active is not None)
        player.finish()
    wait(qapp, lambda: not controller.audio.busy)
    assert full[initial] in window.history.toPlainText()

    assert window.sub_button.isEnabled()
    window.sub_button.click()
    wait(qapp, controller.idle_boundary)
    sub = controller.selected_conversation
    assert sub.role == "SUB" and sub.character_id == main.character_id and sub.id != main.id
    assert not controller.snapshot.turns
    assert send(qapp, controller, window, branch) == full[branch]
    wait(qapp, lambda: player.active is not None and len(generations()) == 4)
    sub_id, sub_wav = player.active, player.paths[-1]
    queued_sub_wav = Path(generations()[-1][0]["output_path"])
    wait(qapp, lambda: queued_for_playback(queued_sub_wav))
    assert sub_wav.is_file() and queued_sub_wav.is_file() and sub_wav != queued_sub_wav
    player.auto_release = False

    assert window.main_button.isEnabled()
    window.main_button.click()
    wait(qapp, lambda: controller.idle_boundary() and controller.snapshot.selected == main.id)
    wait(qapp, lambda: ("terminal", sub_id, "cancelled") in events and not queued_sub_wav.exists())
    assert ("released", sub_id, "") not in events and sub_wav.is_file()
    assert full[initial] in window.history.toPlainText() and full[branch] not in window.history.toPlainText()
    assert send(qapp, controller, window, resumed) == full[resumed]
    wait(qapp, lambda: len(generations()) == 5)
    resumed_wav = Path(generations()[-1][0]["output_path"])
    wait(qapp, lambda: queued_for_playback(resumed_wav))
    assert len(player.started) == 3 and player.active == sub_id
    player.release()
    wait(qapp, lambda: player.paths[-1] == resumed_wav and not sub_wav.exists())

    resumed_id = player.active
    assert window.stop_button.isEnabled()
    window.stop_button.click()
    wait(qapp, lambda: ("terminal", resumed_id, "cancelled") in events)
    assert resumed_wav.is_file() and controller.snapshot.turns[-1].assistant == full[resumed]
    player.release()
    wait(qapp, lambda: not resumed_wav.exists() and not controller.audio.busy)
    assert connected.peers == [peer] and not peer.returned and controller.audio_ready

    assert send(qapp, controller, window, closing) == full[closing]
    wait(qapp, lambda: len(player.started) == 5 and player.active is not None)
    closing_id, closing_wav = player.active, player.paths[-1]
    storage_close = []
    submit = controller.storage.submit

    def observe_storage_submission(operation, *args, **kwargs):
        if operation == "close":
            storage_close.append((controller.audio.physically_closed, peer.returned,
                                  ("released", closing_id, "") in events))
        return submit(operation, *args, **kwargs)

    monkeypatch.setattr(controller.storage, "submit", observe_storage_submission)
    assert window.close_button.isEnabled()
    assert not window._preferences_dirty() and not window.editor.toPlainText()
    window.close_button.click()
    wait(qapp, lambda: ("terminal", closing_id, "cancelled") in events)
    assert closing_wav.is_file() and ("released", closing_id, "") not in events
    assert controller.closing and not controller.storage.physically_closed and not storage_close
    assert controller.state != "closed" and not controller.audio.physically_closed
    player.release()
    wait(qapp, lambda: controller.state == "closed", timeout=8)
    assert controller.storage.physically_closed and controller.audio.physically_closed and peer.returned
    assert storage_close == [(True, True, True)]
    assert not list((root / "audio").rglob("*.wav"))
    assert (root / DIRECTORY / (main.character_id + ".wav")).is_file()

    prepares = [(frame, reply) for frame, reply in exchanges if frame["type"] == "prepare_voice"]
    assert len(prepares) == 1 and connected.peers == [peer]
    prepare, prepared = prepares[0]
    assert prepare["reference"]["files"] == [str(root / DIRECTORY / (main.character_id + ".wav"))]
    generated = generations()
    assert [frame["text"] for frame, _ in generated] == [
        "おかえりなさい。", "続きを始めましょう。", "こちらはサブの話です。",
        "これもサブだけです。", "メインの話に戻ります。", "またお話ししましょう。"]
    assert all(frame["character_session_id"] == main.character_id
               and frame["prepared_voice_id"] == prepared["prepared_voice_id"]
               and reply["cache_hit"] is True for frame, reply in generated)
    assert player.paths == [Path(generated[i][0]["output_path"]) for i in (0, 1, 2, 4, 5)]
    assert len(set(player.started)) == 5
    assert [identity for kind, identity, _ in events if kind == "released"] == player.started
    for identity, outcome in zip(player.started, ("completed", "completed", "cancelled", "cancelled", "cancelled")):
        clip_events = [(kind, value) for kind, clip, value in events if clip == identity]
        assert clip_events[0] == ("started", "") and clip_events[-1] == ("released", "")
        # The Fake player may repeat the terminal when shutdown follows stop.
        assert set(clip_events[1:-1]) == {("terminal", outcome)}
    assert requests == [(initial, ()), (branch, ()),
                        (resumed, ((initial, full[initial]),)),
                        (closing, ((initial, full[initial]), (resumed, full[resumed])))]
    assert rows(controller, main.id) == [("SUCCEEDED", text, full[text]) for text in (initial, resumed, closing)]
    assert rows(controller, sub.id) == [("SUCCEEDED", branch, full[branch])]

    reopened, reopened_window, reopened_player = connected(root, managed_voice_factory=composition)
    select(qapp, reopened, main)
    history = reopened_window.history.toPlainText()
    assert all(full[text] in history for text in (initial, resumed, closing))
    assert full[branch] not in history
    select(qapp, reopened, sub)
    sub_history = reopened_window.history.toPlainText()
    assert full[branch] in sub_history
    assert all(full[text] not in sub_history for text in (initial, resumed, closing))
    assert not reopened.api_enabled and not reopened.audio.enabled and not reopened_player.started
    assert connected.peers == [peer]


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
    target = controller.storage.target
    root = target.root
    spec = synthetic_launch_spec(output_root=root / "audio")
    connection = ManagedVoiceConnection(spec, connected.peer_factory, store_id=target.store_id)
    with pytest.raises(ValueError, match="managed_voice_output_refused"):
        connection.factory(root)
    with pytest.raises(ValueError, match="managed_voice_output_refused"):
        connection.factory(root.with_name("another-store"), store_id=target.store_id)
    assert not connected.peers
    synth = connection.factory(root, store_id=target.store_id)()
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
