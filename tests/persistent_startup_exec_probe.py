"""実app.exec()のstartup→保存→AppCloseを隔離processで観測する。"""

import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import get_ident

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PySide6.QtCore import QObject, QTimer
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main import compose_persistent_application
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.tts_service import TtsService
from app.services.user_settings import StartupDestination
from test_main import make_profile
from test_product_composition import Provider


def run(mode, directory):
    app = QApplication([])
    # offscreen has no Windows platform font fallback. Load an installed OS
    # Japanese font for visual QA; production uses the normal platform fonts.
    fonts = Path(os.environ.get("WINDIR", "")) / "Fonts"
    for filename in ("meiryo.ttc", "msgothic.ttc", "YuGothM.ttc"):
        path = fonts / filename
        if path.is_file():
            font_id = QFontDatabase.addApplicationFont(str(path))
            families = QFontDatabase.applicationFontFamilies(font_id)
            if families:
                app.setFont(QFont(families[0], 10))
                break
    directory.mkdir(exist_ok=True)
    store = ConversationStore(app_root=directory / "PuellaPartner")
    tts = TtsService(output_dir=directory / "wav", parent=app)
    player = AudioPlayer(audio_output=QObject(), parent=app)
    provider = Provider()
    window, close, sessions, orchestrator = compose_persistent_application(
        app, make_profile(voice_enabled=False), persistence_store=store,
        settings_path=directory / "settings.ini", chat_service=provider,
        tts_service=tts, audio_player=player)
    startup = window.persistent_startup
    root = window.product_composition
    window.show()
    out = dict(mode=mode, thread=get_ident())
    natives = dict(window=window, startup=startup, tts=tts, player=player,
                   sessions=sessions, orchestrator=orchestrator, close=close, root=root)
    destroyed = []
    for name, native in natives.items():
        native.destroyed.connect(lambda _obj=None, name=name: destroyed.append((name, get_ident())))
    about = []
    app.aboutToQuit.connect(lambda: about.append({name: isValid(native) for name, native in natives.items()}))
    step = "starting"
    main_id = None
    intent = None
    timer = QTimer(app)
    timer.setInterval(5)

    def tick():
        nonlocal step, main_id, intent
        if step == "starting" and startup._start_result is not None and startup.settings is not None:
            if mode == "create":
                assert startup.page == "home"
                startup.select_character(startup.profiles["test"])
                step = "selecting"
            elif mode == "close_preparing":
                close.request_close()
                step = "closing"
            else:
                step = "resuming"
        elif step == "selecting" and startup.page == "create_main":
            assert window.conversation_binding.selection is None and not provider.calls
            window.grab().save(str(directory / "main-create.png"))
            startup.create_main()
            startup.create_main()  # duplicate create action
            step = "creating"
        elif step == "creating" and startup.sending_ready:
            main_id = window.conversation_binding.selection.conversation.conversation_id.value
            window.message_input.setText("synthetic process restart input")
            window.send_current_message()
            step = "sending"
        elif (step == "sending" and len(provider.calls) == 1
              and not window.persistence_product.core.observe().unresolved_logical_tickets
              and not window.persistence_product.adapter.observe_shutdown().progress_pending):
            startup.set_destination(StartupDestination.LAST_CHARACTER_MAIN)
            step = "settings"
        elif step == "settings" and startup.settings.destination is StartupDestination.LAST_CHARACTER_MAIN and not startup._jobs:
            window.grab().save(str(directory / "main-chat.png"))
            step = "closing"
            close.request_close()
        elif step == "resuming" and startup.sending_ready:
            main_id = window.conversation_binding.selection.conversation.conversation_id.value
            out["history_reopened"] = "synthetic process restart input" in window.history_edit.toPlainText()
            out["history_did_not_execute"] = not provider.calls and tts.worker_generation == 0
            window.message_input.setText("synthetic continued input")
            window.send_current_message()
            step = "continuing"
        elif (step == "continuing" and len(provider.calls) == 1
              and not window.persistence_product.core.observe().unresolved_logical_tickets
              and not window.persistence_product.adapter.observe_shutdown().progress_pending):
            snapshot = provider.calls[0]
            out["previous_context_reused"] = (snapshot.conversation_id.value == main_id
                and len(snapshot.historical_pairs) == 1
                and snapshot.historical_pairs[0].user_text == "synthetic process restart input")
            step = "closing"
            close.request_close()
            # Old startup callbacks remain body-free and cannot reopen admission.
            startup.select_character(startup.profiles["test"])
            startup.create_main()
            startup.home()

    timer.timeout.connect(tick)
    timer.start()

    def watchdog():
        out["watchdog"] = dict(step=step, page=startup.page, error=startup.error,
                                blockers=close.blocking_owners)
        print(json.dumps(out), flush=True)
        os._exit(94)  # isolated diagnostic only, never a product exit policy
    QTimer.singleShot(15000, app, watchdog)
    if mode == "close_preparing":
        QTimer.singleShot(0, app, close.request_close)
    out["event_loop_return"] = app.exec()
    out.update(main_id=main_id, provider_calls=len(provider.calls),
        qt_disposed=root.qt_disposed, storage_closed=store.observe().physically_closed,
        settings_closed=startup.settings_worker.physically_closed, about=about,
        destroyed=destroyed, valid={name: isValid(native) for name, native in natives.items()})
    if store.storage_location and store.storage_location.exists():
        with sqlite3.connect(store.storage_location) as db:
            out["conversation_count"] = db.execute("SELECT count(*) FROM conversations").fetchone()[0]
            out["turns"] = db.execute("SELECT conversation_id, status FROM turns").fetchall()
    print(json.dumps(out))


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]))
