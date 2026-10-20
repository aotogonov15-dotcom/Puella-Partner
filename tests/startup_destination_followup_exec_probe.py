"""Fakeだけで通常StartupのStop/描画/再選択/物理終了を観測する。"""

from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from threading import Event

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QSettings, QThread, QTimer
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main import compose_startup_application
from app.services.audio_player import AudioPlayer
from app.services.tts_service import TtsService
from app.services.user_settings import SettingsWorker, UserSettings, encode
from app.services.voice_profile_loader import VoiceProfileLoader
from test_chat_stop_reentrancy import OnStopDisable
from test_main import make_profile
from test_main_window import FakeChatService


def run(directory):
    app = QApplication([])
    directory.mkdir(exist_ok=True)
    path = directory / "settings.ini"
    native = QSettings(str(path), QSettings.Format.IniFormat)
    native.setValue(SettingsWorker.KEY, encode(replace(UserSettings(), show_title=False)))
    native.sync()
    first = make_profile(voice_enabled=False)
    second = replace(first, character_id="second", display_name="Second", voice_profile_id="missing-followup")
    provider = FakeChatService()
    entered, release = Event(), Event()

    def reply(user_text, instructions=None):
        provider.requests.append(user_text)
        entered.set()
        assert release.wait(10), "synthetic provider gate timed out"
        return "synthetic response"

    provider.generate_reply = reply
    tts = TtsService(output_dir=directory / "wav", parent=app)
    output = QObject()
    player = AudioPlayer(audio_output=output, parent=app)
    output.setParent(player)
    window, close, sessions, orchestrator = compose_startup_application(app, first,
        settings_path=path, character_catalogue=((first, second), ()),
        chat_service=provider, tts_service=tts, audio_player=player)
    sessions._voice_profiles = VoiceProfileLoader(profile_root=directory / "empty-profiles",
                                                 asset_root=directory / "empty-assets")
    s = window.application_startup
    window.show()
    stage, old = "boot", None
    facts = dict(pid=os.getpid())

    def tick():
        nonlocal stage, old
        try:
            if stage == "boot" and s.page == "home":
                home_button = s.panel.buttons[0]
                listener = OnStopDisable(s.character_selection)
                home_button.installEventFilter(listener)
                s.character_selection()
                home_button.removeEventFilter(listener)
                assert listener.fired and s.panel.actions.count() == len(s.panel.buttons) == 3
                home_button.clicked.emit()
                assert s.page == "characters"
                s.panel.buttons[0].click()
                facts["current_button_worked"] = window.accepts_new_interactions
                window.message_input.setText("synthetic A request")
                window.send_current_message()
                stage = "active_a"
            elif stage == "active_a" and entered.is_set():
                old = window._current_chat_record().ownership
                window.message_input.setText("synthetic retained draft")
                s.select_character(second, text_only=False)
                assert not window.accepts_new_interactions and window.chat_activation is old.activation
                assert window.chat_panel.stop_button.isEnabled()
                window.send_current_message()
                facts["draft_retained"] = window.message_input.text() == "synthetic retained draft"
                targets = []
                window.chat_panel.stop_requested.connect(targets.append)
                window.chat_panel.stop_button.click()
                record = window._current_chat_record()
                facts["stop_exact_a"] = (targets == [old] and record.ownership is old
                    and record.worker.is_stop_requested() and record.cancel_reason == "user_cancelled")
                assert not window.accepts_new_interactions and not window.send_button.isEnabled()
                release.set()
                stage = "stopped_a"
            elif stage == "stopped_a" and window.chat_quiescent:
                assert window.message_input.text() == "synthetic retained draft"
                window.message_input.clear()  # Explicit synthetic user action.
                s.home()
                s.character_selection()
                s.panel.buttons[1].click()  # Text-only retry does not resolve missing voice.
                assert window.accepts_new_interactions
                release.clear()
                entered.clear()
                window.message_input.setText("synthetic B request")
                window.send_current_message()
                current = window._current_chat_record()
                window._on_chat_stop_requested(old)
                facts["stale_stop_rejected"] = (current.ownership is not old
                    and current.ownership.character_id == second.character_id
                    and current.cancel_reason is None and not current.worker.is_stop_requested())
                release.set()
                stage = "active_b"
            elif stage == "active_b" and len(provider.requests) == 2 and window.chat_quiescent:
                s.home()
                s.character_selection()
                s.panel.buttons[0].click()
                facts["home_reselected"] = (window.accepts_new_interactions
                    and window.chat_activation.plan.character_id == first.character_id)
                close.request_close()
                assert not window.request_chat_stop()
                stage = "closing"
        except BaseException as error:
            print(json.dumps(dict(error=repr(error), stage=stage)), flush=True)
            os._exit(95)

    timer = QTimer(app)
    timer.timeout.connect(tick)
    timer.start(10)

    def watchdog():
        print(json.dumps(dict(error="watchdog", stage=stage, page=s.page)), flush=True)
        os._exit(94)

    QTimer.singleShot(15000, app, watchdog)
    facts["return"] = app.exec()
    timer.stop()
    facts.update(settings_closed=s.settings_worker.physically_closed, settled=s.settled,
        chat_quiescent=window.chat_quiescent, cleanup_complete=orchestrator.shutdown_cleanup_complete,
        provider_calls=len(provider.requests), no_store=window.persistence_product is None)
    assert stage == "closing" and all(facts[key] for key in (
        "settings_closed", "settled", "chat_quiescent", "cleanup_complete"))
    # The test retains native owners after the normal legacy close barrier.
    # Dispose those references on the GUI thread, separately from AppClose.
    natives = (window, s, close, sessions, orchestrator, tts, player, output)
    destroyed = []
    for obj in natives:
        obj.destroyed.connect(lambda _obj=None: destroyed.append(QThread.currentThread() is app.thread()))
    for obj in natives:
        if isValid(obj):
            obj.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    facts.update(native_valid=[isValid(obj) for obj in natives],
        destroyed_count=len(destroyed), destroyed_on_gui=all(destroyed))
    assert len(destroyed) == len(natives) and all(destroyed) and not any(facts["native_valid"])
    print(json.dumps(facts), flush=True)


if __name__ == "__main__":
    run(Path(sys.argv[1]))
