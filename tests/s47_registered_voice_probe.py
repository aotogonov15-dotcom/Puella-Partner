"""Two normal entry-process sessions with a silent registered-voice connection."""

from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from PySide6 import QtCore, QtWidgets
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtTest import QTest

from app.llm.http_offline import SyntheticBackend
from app.normal.audio import AudioPipeline
from app.normal.controller import NormalController
from app.normal.irodori_launch import synthetic_launch_spec
from app.normal.managed_voice import ManagedVoiceConnection
from app.normal.native_peer import offline_native_peer_factory
from app.normal.reference_audio import DIRECTORY
from app.normal.window import NormalWindow
from test_s1_gui import wait
from test_s8_audio import Player
from test_s31_dialogue_gui import rows
from test_s31_structured_reply_probe import envelope
from test_s40_reference_audio import make_wav


INPUTS = (
    "帰る途中で見た月について話そう。",
    "さっきの話を続けて。\n今度は雲の様子も教えて。",
    "少しだけ、続きを話してくれる？",
    "ここだけの話。白い傘を持ってきたよ。",
    "昨日見た空の話、覚えてる？",
)
SPEECH = ("おかえり。", "雲が流れていたよ。", "月がまた見えたよ。", "傘はここに置こう。", "月の話をしたね。")
NARRATION = "窓を眺める。"
QUOTE = "見回りはあとで。"


def reply(index):
    return f"{NARRATION}『{QUOTE}』「{SPEECH[index]}」"


def run_registered_voice(main, target, *, restart):
    player = Player()
    frames, peers, requests, backends, errors, windows = [], [], [], [], [], []
    samples = target.with_name(target.name + "-reference-fixtures")

    def backend(request, _control):
        requests.append(request)
        response = SyntheticBackend(envelope(("narration", NARRATION), ("quote", QUOTE),
                                             ("speech", SPEECH[INPUTS.index(request.user)])))
        backends.append(response)
        return response

    def peer_factory(spec):
        assert all(peer.returned for peer in peers)
        peer = offline_native_peer_factory(spec)
        peers.append(peer)
        request = peer.request

        def record(frame, cancel_event=None):
            frames.append(frame)
            return request(frame, cancel_event)

        peer.request = record
        return peer

    def make_controller(*args, **kwargs):
        return NormalController(*args, **kwargs, backend_factory=backend,
                                audio_factory=lambda root, **kw: AudioPipeline(
                                    root, player_factory=lambda **_: player, **kw))

    def drive():
        app = QtWidgets.QApplication.instance()
        window = next(w for w in app.topLevelWidgets() if isinstance(w, NormalWindow))
        windows.append(window)
        c = window.controller
        try:
            wait(app, c.idle_boundary)
            assert not c.api_enabled and not c.audio.enabled and c.audio.physically_closed
            assert window.audio_source_box.currentData() == "fake"
            assert not any((requests, frames, peers, player.started))
            first, second = [profile.character_id for profile in c.catalog.profiles[:2]]

            def open_main(character):
                box = window.character_box
                assert box.isVisible() and box.isEnabled()
                index = box.findData(character)
                assert index >= 0 and box.model().item(index).isEnabled()
                box.setCurrentIndex(index)
                wait(app, lambda: c.idle_boundary() and c.selected_character_id == character)
                if c.selected_conversation is None or c.selected_conversation.role != "MAIN":
                    assert window.main_button.isVisible() and window.main_button.isEnabled()
                    window.main_button.click()
                    wait(app, lambda: c.idle_boundary() and c.selected_conversation is not None)
                assert c.selected_conversation.role == "MAIN"
                return c.selected_conversation.id

            def check_history(conversation, indices):
                assert rows(c, conversation) == [("SUCCEEDED", INPUTS[i], reply(i)) for i in indices]
                assert window.history.toPlainText() == "\n\n".join(
                    f"あなた [保存済み]\n{INPUTS[i]}\n\nキャラクター\n{reply(i)}" for i in indices)

            def send(index, history):
                conversation = c.selected_conversation.id
                editor = window.editor
                assert editor.isVisible() and editor.isEnabled() and not editor.isReadOnly()
                assert not editor.toPlainText()
                editor.setFocus()
                for line_number, line in enumerate(INPUTS[index].split("\n")):
                    if line_number:
                        QTest.keyClick(editor, QtCore.Qt.Key_Return)
                    event = QInputMethodEvent()
                    event.setCommitString(line)
                    app.sendEvent(editor, event)
                assert editor.toPlainText() == INPUTS[index]
                assert window.send_button.isVisible() and window.send_button.isEnabled()
                window.send_button.click()
                wait(app, lambda: c.idle_boundary() and c.snapshot.turns
                     and c.snapshot.turns[-1].user == INPUTS[index], timeout=6)
                check_history(conversation, (*history, index))
                request = requests[-1]
                assert request.character_id == c.selected_character_id and request.user == INPUTS[index]
                assert request.history == tuple((INPUTS[i], reply(i)) for i in history)

            def enable():
                box = window.audio_source_box
                assert box.isVisible() and box.isEnabled()
                index = box.findData("managed-irodori")
                assert index >= 0 and box.model().item(index).isEnabled()
                box.setCurrentIndex(index)
                box.activated.emit(index)
                assert not c.audio.enabled and not peers
                assert window.audio_toggle_button.text() == "キャラクター音声を有効化"
                assert window.audio_toggle_button.isVisible() and window.audio_toggle_button.isEnabled()
                window.audio_toggle_button.click()
                wait(app, lambda: c.audio_ready)

            def playing(count):
                wait(app, lambda: player.active is not None and len(player.started) == count)
                path = player.paths[-1]
                assert path.is_file()
                return path

            if restart:
                assert c.selected_character_id == second and c.selected_conversation.role == "MAIN"
                check_history(c.selected_conversation.id, (3,))
                first_main = open_main(first)
                check_history(first_main, (0, 1, 2))
                assert not c.audio.enabled and not peers and not player.started
                enable()
                send(4, (0, 1, 2))
                playing(1)
                expected_audio = [(first, 4)]
            else:
                samples.mkdir()
                for character, seconds in ((first, 1), (second, 2)):
                    open_main(character)
                    source = make_wav(samples / f"reference-{seconds}.wav", seconds=seconds)
                    assert c.register_reference_audio(character, source, None)
                    wait(app, lambda: not c.protection_busy)
                    assert c.protection_result.outcome == "complete"
                first_main = open_main(first)
                window.settings_toggle.click()
                assert window.structured_reply_check.isVisible() and window.structured_reply_check.isEnabled()
                window.structured_reply_check.click()
                assert window.apply_settings_button.isVisible() and window.apply_settings_button.isEnabled()
                window.apply_settings_button.click()
                assert c.preferences.structured_reply
                window.settings_toggle.click()
                assert not window.tabs.isVisible()
                send(0, ())
                assert not c.audio.enabled and not any((peers, frames, player.started))
                enable()
                send(1, (0,))
                stopped = playing(1)
                assert c.active is None and window.stop_button.text() == "音声を停止"
                assert window.stop_button.isVisible() and window.stop_button.isEnabled()
                window.stop_button.click()
                wait(app, lambda: player.is_quiescent() and not stopped.exists())
                assert c.audio.enabled and player.stop_calls == 1
                check_history(first_main, (0, 1))
                send(2, (0, 1))
                switched = playing(2)
                second_main = open_main(second)
                assert first_main != second_main and not c.snapshot.turns
                wait(app, lambda: not switched.exists())
                assert len(player.started) == 2 and player.is_quiescent() and not c.audio_ready
                send(3, ())
                playing(3)
                expected_audio = [(first, 1), (first, 2), (second, 3)]

            generated = [frame for frame in frames if frame["type"] == "generate"]
            actual = [(frame["character_session_id"], frame["text"]) for frame in generated]
            assert actual == [(character, SPEECH[i]) for character, i in expected_audio]
            assert player.paths == [Path(frame["output_path"]) for frame in generated]
            prepares = [frame for frame in frames if frame["type"] == "prepare_voice"]
            prepared_characters = [first] if restart else [first, second]
            assert [frame["character_session_id"] for frame in prepares] == prepared_characters
            for frame, character in zip(prepares, prepared_characters, strict=True):
                wav = target / DIRECTORY / f"{character}.wav"
                assert frame["reference"]["files"] == [str(wav)]
                sample = samples / f"reference-{1 if character == first else 2}.wav"
                assert wav.read_bytes() == sample.read_bytes()
            assert not c.api_enabled
        except Exception as error:
            errors.append(error)
        finally:
            if errors:
                c.begin_close()
            else:
                window.close()

    class DrivenApplication(QtWidgets.QApplication):
        def exec(self):
            QtCore.QTimer.singleShot(0, drive)
            return super().exec()

    def deny(*_args, **_kwargs):
        raise AssertionError("real audio or child process prohibited")

    args = ["--data-dir", str(target), "--mode", "http-offline"]
    if not restart:
        args.append("--create")
    connection = ManagedVoiceConnection(synthetic_launch_spec(output_root=target / "audio"), peer_factory)
    with ExitStack() as mocks:
        mocks.enter_context(patch.object(QtWidgets, "QApplication", DrivenApplication))
        mocks.enter_context(patch("app.normal.controller.NormalController", make_controller))
        mocks.enter_context(patch("app.normal.native_peer._load_win32_primitives", deny))
        mocks.enter_context(patch("app.normal.audio._QtPlayer", deny))
        mocks.enter_context(patch("subprocess.Popen", deny))
        assert main(args, managed_voice=connection) == 0
    if errors:
        raise errors[0]
    c = windows[0].controller
    assert c.state == "closed" and c.storage.physically_closed and c.audio.physically_closed
    assert player.shutdown_called and player.is_quiescent() and all(peer.returned for peer in peers)
    assert not list((target / "audio").rglob("*.wav")) and len(list((target / DIRECTORY).glob("*.wav"))) == 2
    for backend in backends:
        assert len(backend.streams) == 1
        stream = backend.streams[0]
        assert stream.closed and stream.writes[0].startswith(b"POST /v1/responses HTTP/1.1\r\n")
    assert c.usage_ledger.summary()["provider_known_estimated_usd"] == "0"
    assert len(c.usage_ledger.records) == (5 if restart else 4)
    assert {record["source"] for record in c.usage_ledger.records} == {"synthetic"}
    return {"normal_exit": True, "audio_released": True,
            "synthetic_posts": len(backends), "playbacks": len(player.started)}
