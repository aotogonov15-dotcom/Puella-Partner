"""一時SQLite/INIだけを使うタイトル→main/sub→正常終了→別PID再起動。"""

import json
import os
from pathlib import Path
import sqlite3
import sys

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PySide6.QtCore import QObject, QTimer, Qt
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main import compose_persistent_application, compose_startup_application
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.tts_service import TtsService
from app.services.user_settings import StartupDestination
from test_main import make_profile
from test_product_composition import Provider


def run(mode, directory):
    app = QApplication([])
    fonts = Path(os.environ.get("WINDIR", "")) / "Fonts"
    for name in ("meiryo.ttc", "msgothic.ttc", "YuGothM.ttc"):
        if (fonts / name).is_file():
            font_id = QFontDatabase.addApplicationFont(str(fonts / name))
            families = QFontDatabase.applicationFontFamilies(font_id)
            if families:
                app.setFont(QFont(families[0], 10))
                break
    directory.mkdir(exist_ok=True)
    provider = Provider()
    tts = TtsService(output_dir=directory / "wav", parent=app)
    output = QObject()
    player = AudioPlayer(audio_output=output, parent=app)
    output.setParent(player)
    store = None if mode == "legacy" else ConversationStore(app_root=directory / "PuellaPartner")
    profile = make_profile(voice_enabled=False)
    options = dict(settings_path=directory / "settings.ini", character_catalogue=((profile,), ()),
                   chat_service=provider, tts_service=tts, audio_player=player)
    factory = compose_startup_application if mode == "legacy" else compose_persistent_application
    if store is not None:
        options["persistence_store"] = store
    window, close, sessions, orchestrator = factory(app, profile, **options)
    s = window.application_startup if mode == "legacy" else window.persistent_startup
    window.show()
    out = dict(mode=mode, pid=os.getpid())
    stage = "boot"
    title_ticks = 0
    root = getattr(window, "product_composition", None)
    natives = (window, s, close, sessions, orchestrator, tts, player)

    def saved():
        p = window.persistence_product
        return (not p.core.observe().unresolved_logical_tickets
                and not p.adapter.observe_shutdown().progress_pending and not p.ux.snapshot().needs_attention)

    def preferences(show_title, destination):
        s.show_settings()
        out["preference"] = (show_title, destination.value)

    def tick():
        nonlocal stage, title_ticks
        if s.page == "title":
            assert not window.send_button.isEnabled() and not provider.calls
            title_ticks += 1
            if title_ticks == 8:
                window.grab().save(str(directory / (mode + "-title.png")))
                if mode == "title_close":
                    close.request_close()
                    s.continue_title()
                    stage = "closing"
                else:
                    QTest.mouseClick(s.title_screen.enter, Qt.MouseButton.LeftButton)
            return
        if stage == "boot" and s.settings is not None:
            if mode == "create":
                assert title_ticks >= 8 and s.page == "home"
                window.grab().save(str(directory / "home.png"))
                s.select_character(profile)
                stage = "main"
            elif mode == "legacy":
                assert s.page == "home" and window.persistence_product is None
                assert "--persistent" in s.panel.detail.text()
                out["legacy_no_store"] = True
                close.request_close()
                stage = "closing"
            elif s.sending_ready:
                assert title_ticks == 0 and not s.settings.show_title
                ref = window.conversation_binding.selection.conversation.conversation_id
                main = s.settings.main_for(store.store_id, profile.character_id).conversation_id
                assert (ref == main) == (mode == "resume_main")
                expected = "synthetic main" if mode == "resume_main" else "synthetic sub"
                assert expected in window.history_edit.toPlainText() and not provider.calls
                out.update(restored=ref.value, main=main.value, history=True)
                preferences(mode == "resume_main", StartupDestination.LAST_CHARACTER_MAIN)
                stage = "preferences_open"
        elif stage == "main" and s.page == "create_main":
            s.create_main()
            stage = "main_ready"
        elif stage == "main_ready" and s.sending_ready:
            out["main"] = window.conversation_binding.selection.conversation.conversation_id.value
            window.message_input.setText("synthetic main")
            window.send_current_message()
            stage = "main_saved"
        elif stage == "main_saved" and len(provider.calls) == 1 and saved():
            s.create_sub()
            stage = "sub_ready"
        elif stage == "sub_ready" and s.sending_ready:
            out["sub"] = window.conversation_binding.selection.conversation.conversation_id.value
            assert out["main"] != out["sub"]
            window.message_input.setText("synthetic sub")
            window.send_current_message()
            stage = "sub_saved"
        elif stage == "sub_saved" and len(provider.calls) == 2 and saved():
            preferences(False, StartupDestination.LAST_CONVERSATION)
            stage = "preferences_open"
        elif stage == "preferences_open" and s.settings_dialog.isVisible():
            dialog = s.settings_dialog
            show_title, value = out["preference"]
            dialog.show_title.setChecked(show_title)
            dialog.destination.setCurrentIndex(dialog.destination.findData(StartupDestination(value)))
            dialog.grab().save(str(directory / "settings.png"))
            dialog.save.click()
            stage = "preferences_saved"
        elif stage == "preferences_saved" and not s._jobs:
            assert s.settings.show_title == out["preference"][0]
            assert s.settings.destination.value == out["preference"][1]
            s.settings_dialog.hide()
            stage = "closing"
            close.request_close()
            s.continue_title()  # stale callbacks after shutdown

    timer = QTimer(app)
    timer.setInterval(10)
    timer.timeout.connect(tick)
    timer.start()

    def watchdog():
        print(json.dumps(dict(error="watchdog", stage=stage, page=s.page)), flush=True)
        os._exit(94)
    QTimer.singleShot(15000, app, watchdog)
    out["return"] = app.exec()
    out.update(title_ticks=title_ticks, settings_closed=s.settings_worker.physically_closed,
               provider_calls=len(provider.calls), settled=s.settled)
    if store is not None:
        out.update(qt_disposed=root.qt_disposed, storage_closed=store.observe().physically_closed,
                   native_valid=[isValid(native) for native in natives])
        with sqlite3.connect(store.storage_location) as db:
            out["conversations"] = db.execute("SELECT count(*) FROM conversations").fetchone()[0]
            out["turns"] = db.execute("SELECT conversation_id, status FROM turns ORDER BY conversation_id").fetchall()
    print(json.dumps(out), flush=True)


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]))
