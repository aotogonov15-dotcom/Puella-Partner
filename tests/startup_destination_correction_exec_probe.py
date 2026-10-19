"""別PID/実event loopで通常モードの切替・stale通知・終了を観測する。"""

from dataclasses import replace
import json
import os
from pathlib import Path
import sys

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QSettings, QThread, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main import compose_startup_application
from app.services.audio_player import AudioPlayer
from app.services.tts_service import TtsService
from app.services.user_settings import SettingsWorker, UserSettings, encode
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
    second = replace(first, character_id="second", display_name="Second")
    provider = FakeChatService()
    tts = TtsService(output_dir=directory / "wav", parent=app)
    output = QObject()
    player = AudioPlayer(audio_output=output, parent=app)
    output.setParent(player)
    window, close, sessions, orchestrator = compose_startup_application(app, first,
        settings_path=path, character_catalogue=((first, second), ()),
        chat_service=provider, tts_service=tts, audio_player=player)
    s = window.application_startup
    window.show()
    stage = "boot"
    facts = dict(pid=os.getpid(), rejected=False, stale_ignored=False)
    old_button = None
    target = None

    def during_switch(_index):
        if s.stack.currentWidget() is s.chat_page:
            assert window.chat_activation.plan.character_id == first.character_id
            s.advance()
            assert not window.accepts_new_interactions
            window.message_input.setText("synthetic switch input")
            # A delayed enabled projection must not authorize submission.
            window.chat_panel.set_accepting_messages(True)
            window.send_button.click()
            QTest.keyClick(window.message_input, Qt.Key.Key_Return)
            window.send_current_message()
            assert window._latest_chat_submission is None and not provider.requests
            assert window.message_input.text() == "synthetic switch input"
            facts["rejected"] = True

    def tick():
        nonlocal stage, old_button, target
        try:
            if stage == "boot" and s.page == "home":
                assert window.persistence_product is None and window.conversation_binding is None
                s.select_character(first)
                stage = "a"
            elif stage == "a" and window.accepts_new_interactions:
                s.home()
                s.character_selection()
                old_button = s.panel.buttons[0]
                window.application_startup.stack.currentChanged.connect(during_switch)
                s.panel.buttons[1].click()
                window.application_startup.stack.currentChanged.disconnect(during_switch)
                stage = "b"
            elif stage == "b" and window.accepts_new_interactions:
                target = window.chat_activation
                assert target.plan.character_id == second.character_id
                old_button.clicked.emit()
                assert window.chat_activation is target and s.sending_ready
                facts["stale_ignored"] = True
                window.send_current_message()
                assert window._latest_chat_submission.activation is target
                assert not window.message_input.text()
                stage = "sent"
            elif stage == "sent" and len(provider.requests) == 1 and window.chat_quiescent:
                assert provider.requests == ["synthetic switch input"]
                s.home()
                s.character_selection()
                s.panel.buttons[0].click()
                stage = "reselected"
            elif stage == "reselected" and window.accepts_new_interactions:
                assert window.chat_activation.plan.character_id == first.character_id
                facts["reselected"] = True
                close.request_close()
                s.select_character(second)  # late callback after close
                assert not window.accepts_new_interactions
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
    # Legacy close returns through its existing barrier. Dispose the retained
    # test graph explicitly on the GUI thread after that physical return.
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
