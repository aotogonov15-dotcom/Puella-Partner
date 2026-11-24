"""Two launches of app.normal with the production owners and synthetic I/O."""

from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Event

import pytest
import shiboken6
from PySide6 import QtCore, QtMultimedia, QtWidgets

from app.models.llm_settings import LLMSettings
from app.normal.catalog import Catalog
from app.normal.irodori_launch import synthetic_launch_spec
from app.normal.managed_voice import ManagedVoiceConnection
from app.normal.native_peer import offline_native_peer_factory
from app.normal.reference_audio import DIRECTORY
from app.normal.startup import StartupPreferences
from app.normal.startup_settings import StartupSettingsPanel
from app.normal.storage import NormalStore, NormalTarget
from app.normal.window import NormalWindow
from test_audio_tail_quality_players import install_mock_audio
from test_s1_gui import wait
from test_s31_dialogue_gui import rows, select_reply_format
from test_s31_structured_reply_probe import envelope
from test_s31_structured_sub_trial import synthetic_runtime
from test_s40_reference_audio import make_wav
from test_s48_output_recovery import install_mock_endpoints


INPUTS = ("今夜は月を見に行こう。", "双眼鏡も持っていこう。", "昨日の話を続けよう。",
          "曇ったらどうしようか。", "今度は晴れた日に行こう。")
SPEECH = ("月を見に行こう。", "双眼鏡もあるといいね。", "昨日は月の話をしたね。",
          "曇ったら次の機会にしよう。", "晴れた日に双眼鏡を持っていこう。")
PROSE, QUOTE = "空を見上げる。", "受付は北門です。"


def full_reply(index):
    return f"{PROSE}『{QUOTE}』「{SPEECH[index]}」"


def run_daily_voice(main, target, *, restart, voice_case="matched"):
    frames, peers, requests, windows, errors = [], [], [], [], []
    return_old_worker = Event()
    startup_path = target.parent / "normal-startup.json"
    refused = voice_case != "matched"

    def reply(request):
        requests.append(request)
        index = INPUTS.index(request.user)
        return envelope(("narration", PROSE), ("quote", QUOTE), ("speech", SPEECH[index]))

    def peer_factory(spec):
        assert all(peer.returned for peer in peers)
        peer = offline_native_peer_factory(spec)
        peers.append(peer)
        request = peer.request

        def observe(frame, cancel_event=None):
            frames.append(frame)
            return request(frame, cancel_event)

        peer.request = observe
        if restart and len(peers) == 1:
            close = peer.close

            def wait_to_return():
                assert return_old_worker.wait(8), "simulated output's worker did not return"
                return close()

            peer.close = wait_to_return
        return peer

    def drive():
        app = QtWidgets.QApplication.instance()
        window = next(widget for widget in app.topLevelWidgets() if isinstance(widget, NormalWindow))
        windows.append(window)
        c = window.controller
        try:
            wait(app, lambda: c.idle_boundary() and not window.navigation_pending)
            assert c.api_access_state == "closed" and not runtime.enabled and not window.api_consent.isChecked()
            assert not c.audio.enabled and c.audio.physically_closed and not c.session_requests_used
            assert not any((reads, backends, frames, peers, endpoints["monitors"]))
            assert window.startup_preferences.path == startup_path
            if restart:
                assert window.page == "conversation"
                assert (c.selected_conversation.character_id, c.selected_conversation.id) == (
                    window.startup_preferences.last.character_id, window.startup_preferences.last.conversation_id)
            else:
                assert window.page == "character_selection" and not c.can_send
                window.character_picker.setCurrentIndex(window.character_picker.findData(c.characters[0][0]))
                assert window.create_main_button.isEnabled()
                window.create_main_button.click()
                wait(app, lambda: c.idle_boundary() and window.page == "conversation")
            if refused:
                assert not c.managed_voice_available and window.registered_audio_button is None
                assert window.audio_source_box.findData("managed-irodori") < 0
                assert ("登録音声接続を確認できません" in window.audio_status.text()) == (voice_case != "absent")
                assert c.can_send and window.page == "conversation"
                window.close()
                return
            assert "CLOSED" in window.connection_status.text() and not window.send_button.isEnabled()
            assert "無効" in window.audio_status.text() and window.registered_audio_button.isVisible()
            conversation = c.selected_conversation
            assert conversation is not None and conversation.role == "MAIN"

            def check_history(count):
                expected = [("SUCCEEDED", INPUTS[i], full_reply(i)) for i in range(count)]
                assert rows(c, conversation.id) == expected
                assert window.history.toPlainText() == "\n\n".join(
                    f"あなた [保存済み]\n{user}\n\nキャラクター\n{answer}" for _, user, answer in expected)

            def check_usage(count):
                ledger = c.usage_ledger
                assert len(ledger.records) == count and not ledger.warnings
                expected_totals = (900 * count, 72 * count)
                saved = ledger.summary(saved_only=True)
                totals = saved["usage_by_source"]["provider"]
                assert (totals["input_tokens"], totals["output_tokens"]) == expected_totals
                assert all(r["state"] == "reported" and r["outcome"] == "SUCCEEDED" for r in ledger.records)
                for record in ledger.records:
                    path = ledger.directory / (record["generation"] + ".json")
                    assert json.loads(path.read_bytes()) == record
                assert Decimal(saved["provider_known_estimated_usd"]) == sum(
                    Decimal(r["estimated_usd"]) for r in ledger.records)
                window.usage_button.click()
                assert window.usage_records.isVisible()
                assert window.usage_records.toPlainText().count(" / 成功") == count
                status = window.usage_status.text()
                assert f"入力 {expected_totals[0]:,} ／ 出力 {expected_totals[1]:,} tokens" in status
                assert f"標準単価の既知分小計：USD {saved['provider_known_estimated_usd']}" in status
                assert "読取・記録不明：0件" in status
                window.settings_toggle.click()

            def enable_registered():
                button = window.registered_audio_button
                assert button.isVisible() and button.isEnabled() and not c.audio.enabled
                button.click()
                wait(app, lambda: c.audio_ready)
                assert c.audio_backend == "managed-irodori" and not button.isVisible()

            def send(index):
                window.editor.setPlainText(INPUTS[index])
                assert window.send_button.isVisible() and window.send_button.isEnabled()
                window.send_button.click()
                wait(app, lambda: c.idle_boundary() and len(c.snapshot.turns) == index + 1, timeout=6)
                check_history(index + 1)
                request = requests[-1]
                assert request.conversation_id == conversation.id and request.user == INPUTS[index]
                assert request.history == tuple((INPUTS[i], full_reply(i)) for i in range(index))

            def playing(count):
                wait(app, lambda: len(endpoints["media"]) == count and c.audio._playing is not None)
                assert endpoints["media"][-1].calls.count("play") == 1
                path = c.audio._playing.path
                assert path.is_file()
                return path

            def wait_wav_release(path):
                # The probe runs inside app.exec(). Deliver deletions posted
                # by the outer event loop before entering wait()'s nested loop.
                QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
                wait(app, lambda: not path.exists())

            if restart:
                check_history(2)
                check_usage(2)
                assert not reads and not backends and not peers
                enable_registered()
                assert c.api_access_state == "closed" and not reads
            else:
                assert not window.registered_audio_button.isEnabled()
                window.registered_audio_button.click()
                assert not c.audio.enabled and not peers and not endpoints["monitors"]
                source = make_wav(target.with_name("s50-synthetic-reference.wav"), seconds=1)
                assert c.register_reference_audio(conversation.character_id, source, None)
                wait(app, lambda: not c.protection_busy)
                assert c.protection_result.outcome == "complete"
                select_reply_format(window, True)
                assert window.open_startup_settings()
                settings = window.findChild(StartupSettingsPanel)
                settings.destination_box.setCurrentIndex(settings.destination_box.findData("last_conversation"))
                settings.save_button.click()
                assert StartupPreferences(startup_path).destination == "last_conversation"
                settings.window().close()

            window.api_consent.setChecked(True)
            assert window.api_button.isEnabled()
            window.api_button.click()
            assert c.api_access_state == "enabled" and not reads

            if not restart:
                send(0)
                assert not c.audio.enabled and not peers and not endpoints["media"]
                enable_registered()
                send(1)
                wav = playing(1)
                assert window.stop_button.text() == "音声を停止"
                window.stop_button.click()
                wait_wav_release(wav)
                assert c.audio.enabled and c.api_access_state == "enabled"
                check_history(2)
            else:
                send(2)
                old_wav = playing(1)
                old_media = endpoints["media"][-1]
                endpoints.update(defer_release=True, reported_id=b"", available_ids=[])
                endpoints["monitors"][-1].audioOutputsChanged.emit()
                wait(app, lambda: not c.audio.enabled)
                assert "stop" in old_media.calls and old_wav.is_file()
                assert not window.audio_toggle_button.isEnabled() and c.api_access_state == "enabled"
                send(3)
                assert old_wav.is_file() and not peers[0].returned and not c.audio.enabled
                assert len(endpoints["media"]) == 1

                endpoints.update(reported_id=b"trial-device", available_ids=[b"trial-device"])
                assert not window.audio_toggle_button.isEnabled() and not c.audio.enabled
                endpoints["defer_release"] = False
                QtCore.QObject.deleteLater(old_media)
                wait_wav_release(old_wav)
                assert not window.audio_toggle_button.isEnabled() and not peers[0].returned
                return_old_worker.set()
                wait(app, lambda: c.audio.physically_closed and window.audio_toggle_button.isEnabled())
                assert not c.audio.enabled and len(endpoints["media"]) == 1 and old_media.calls.count("play") == 1
                window.audio_toggle_button.click()
                wait(app, lambda: c.audio_ready)
                send(4)
                playing(2)
                assert bytes(endpoints["media"][-1].audio_output.device().id()) == b"trial-device"

            check_usage(5 if restart else 2)
            expected = [SPEECH[i] for i in ((2, 4) if restart else (1,))]
            assert [f["text"] for f in frames if f["type"] == "generate"] == expected
            assert [f["reference"]["files"] for f in frames if f["type"] == "prepare_voice"] == [
                [str(target / DIRECTORY / f"{conversation.character_id}.wav")]] * (2 if restart else 1)
            assert all(media.calls.count("play") == 1 for media in endpoints["media"])
            window.close()
        except Exception as error:
            errors.append(error)
            endpoints["defer_release"] = False
            return_old_worker.set()
            for media in endpoints["media"]:
                if shiboken6.isValid(media):
                    QtCore.QObject.deleteLater(media)
            c.begin_close()

    class DrivenApplication(QtWidgets.QApplication):
        def exec(self):
            QtCore.QTimer.singleShot(0, drive)
            return super().exec()

    def deny(*args, **kwargs):
        raise AssertionError("Native audio or runtime launch prohibited")

    with pytest.MonkeyPatch.context() as mock:
        endpoints = install_mock_endpoints(mock, install_mock_audio(mock))
        mock.setattr(QtMultimedia, "QAudioSink", deny)
        runtime, reads, backends = synthetic_runtime(mock, reply, model=LLMSettings().model, service_tier="default")
        mock.setattr("app.normal.session_runtime.SessionRuntime", lambda: runtime)
        mock.setattr("app.normal.native_peer._load_win32_primitives", deny)
        mock.setattr("subprocess.Popen", deny)
        mock.setattr(QtWidgets, "QApplication", DrivenApplication)
        original = NormalTarget.prepare(target, create=not restart)
        prefs = StartupPreferences(startup_path)
        if restart:
            assert prefs.recent.root == str(target) and prefs.recent.store_id == original.store_id
            assert prefs.destination == "last_conversation" and prefs.last is not None
        else:
            store = NormalStore(original, characters=Catalog(original.root / "characters").characters)
            try:
                assert not store.open().conversations
            finally:
                assert store.close()
            prefs.remember(original)
            prefs.set_destination("character_selection")
        mock.setattr("app.normal.startup.default_startup_path", lambda: startup_path)
        mock.setattr("app.normal.launch.LaunchDialog.exec", deny)
        mock.setattr(QtWidgets.QMessageBox, "warning", deny)
        args = ["--mode", "fake" if refused else "openai"]
        output = target
        if voice_case == "other-root":
            output = target.with_name("another-store")
        elif voice_case == "case-alias":
            output = target.with_name(target.name.upper())
        store_id = original.store_id if voice_case not in ("unbound", "absent") else None
        if voice_case == "other-id":
            store_id = ("1" if store_id[0] == "0" else "0") + store_id[1:]
        connection = None if voice_case == "absent" else ManagedVoiceConnection(
            synthetic_launch_spec(output_root=output / "audio"), peer_factory, store_id=store_id)
        assert main(args, managed_voice=connection) == 0
    if errors:
        raise errors[0]
    c = windows[0].controller
    assert c.state == "closed" and c.storage.physically_closed and c.audio.physically_closed
    assert c.api_access_state == "closed" and not runtime.enabled
    assert all(peer.returned for peer in peers) and not list((target / "audio").rglob("*.wav"))
    assert len(reads) == len(backends) == (0 if refused else 3 if restart else 2)
    if voice_case == "other-root":
        assert not output.exists()
    for backend in backends:
        stream, = backend.streams
        assert stream.closed and stream.writes[0].startswith(b"POST /v1/responses HTTP/1.1\r\n")
    usage_hashes = {path.name: sha256(path.read_bytes()).hexdigest() for path in (target / "usage").glob("*.json")}
    reference = target / DIRECTORY / f"{c.selected_conversation.character_id}.wav"
    startup_record = json.loads(startup_path.read_bytes())
    assert set(startup_record) == {"schema", "recent", "destination", "last"}
    assert startup_record["destination"] == "last_conversation"
    assert startup_record["last"]["conversation_id"] == c.selected_conversation.id
    return dict(pid=os.getpid(), normal_exit=True, main_id=c.selected_conversation.id,
                synthetic_posts=len(backends), playbacks=len(endpoints["media"]), usage_hashes=usage_hashes,
                reference_sha256=sha256(reference.read_bytes()).hexdigest(), startup_resume=restart,
                registered_voice_available=c.managed_voice_available)
