"""Fakeのみ。実app.exec/正常AppClose/別PIDで一覧選択と続行を確認する。"""

import json
import os
from pathlib import Path
import sqlite3
import sys
import traceback

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
FORBIDDEN = {"openai", "torch", "torchaudio", "torchcodec", "irodori_tts", "silentcipher"}


class NoBackend:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in FORBIDDEN:
            raise AssertionError("real backend import prohibited")


def audit(event, args):
    if event.startswith(("socket.connect", "socket.bind", "socket.getaddrinfo", "socket.sendto")):
        raise AssertionError("networking prohibited")


sys.meta_path.insert(0, NoBackend())
sys.addaudithook(audit)

from PySide6.QtCore import QObject, QTimer, Qt
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main import compose_persistent_application
from app.models.conversation import ConversationId
from app.models.conversation_create import CreateConversationCommand
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.tts_service import TtsService
from test_main import make_profile
from test_product_composition import Provider

SUB, OTHER = ConversationId("b" * 32), ConversationId("c" * 32)


def run(mode, directory):
    app = QApplication([])
    for name in ("meiryo.ttc", "msgothic.ttc"):
        path = Path(os.environ["WINDIR"]) / "Fonts" / name
        if path.is_file():
            families = QFontDatabase.applicationFontFamilies(QFontDatabase.addApplicationFont(str(path)))
            if families:
                app.setFont(QFont(families[0], 10))
                break
    directory.mkdir(parents=True, exist_ok=True)
    store = ConversationStore(app_root=directory / "PuellaPartner")
    provider = Provider()
    tts = TtsService(output_dir=directory / "wav", parent=app)
    player = AudioPlayer(audio_output=QObject(), parent=app)
    window, close, sessions, orchestrator = compose_persistent_application(
        app, make_profile(voice_enabled=False), persistence_store=store,
        settings_path=directory / "settings.ini", chat_service=provider,
        tts_service=tts, audio_player=player)
    s, p, root = window.persistent_startup, window.persistence_product, window.product_composition
    window.show()
    out = dict(pid=os.getpid(), mode=mode, errors=[], checked=False)
    natives = dict(window=window, startup=s, root=root, tts=tts, player=player,
                   sessions=sessions, orchestrator=orchestrator, close=close)
    stage, main, create_futures = "boot", None, []

    def choose(cid):
        dialog = s.conversation_list
        ids = [dialog.rows.topLevelItem(i).text(3) for i in range(dialog.rows.topLevelItemCount())]
        assert set(ids) == {main.value, SUB.value} and OTHER.value not in ids
        out["listed"] = ids
        for index in range(dialog.rows.topLevelItemCount()):
            item = dialog.rows.topLevelItem(index)
            if item.data(0, Qt.ItemDataRole.UserRole) == cid:
                dialog.rows.setCurrentItem(item)
                dialog.open_button.click()
                return
        raise AssertionError("saved Conversation absent from actual list")

    def tick():
        nonlocal stage, main, create_futures
        if s.page == "title":
            s.title_screen.enter.click()
        try:
            if stage == "boot" and s.page == "home" and s.settings is not None:
                s.select_character(s.profiles["test"])
                stage = "character"
            elif stage == "character" and s.page == "create_main":
                assert mode == "create"
                s.create_main()
                stage = "main"
            elif stage in ("character", "main") and s.sending_ready:
                main = p.binding.selection.conversation.conversation_id
                out["main"] = main.value
                if mode == "create":
                    create_futures = [store.create_conversation(CreateConversationCommand(
                        store.store_id, cid, character, 1)).future for cid, character in ((SUB, "test"), (OTHER, "other"))]
                    stage = "seeding"
                else:
                    s._list_action.trigger()
                    stage = "listing"
            elif stage == "seeding" and all(future.done() for future in create_futures):
                for future in create_futures:
                    future.result()
                s._list_action.trigger()
                stage = "listing"
            elif stage == "listing" and s._catalogue is not None and s._catalogue.result is not None:
                s.conversation_list.grab().save(str(directory / f"list-{mode}.png"))
                choose(SUB)
                stage = "selected"
            elif stage == "selected" and s.sending_ready:
                assert p.binding.selection.conversation.conversation_id == SUB and not provider.calls
                if mode == "resume":
                    assert "synthetic saved sub input" in window.history_edit.toPlainText()
                    out["history_restored"] = True
                out["history_did_not_execute"] = not provider.calls and tts.worker_generation == 0
                window.message_input.setText("synthetic saved sub input" if mode == "create" else "synthetic resumed sub input")
                window.send_current_message()
                stage = "saved"
            elif stage == "saved" and provider.calls and not p.ux.snapshot().needs_attention:
                snapshot = provider.calls[0]
                assert snapshot.conversation_id == SUB
                if mode == "resume":
                    assert [pair.user_text for pair in snapshot.historical_pairs] == ["synthetic saved sub input"]
                out["context_correct"] = True
                s.select_character(s.profiles["test"])
                stage = "default"
            elif stage == "default" and s.sending_ready:
                assert p.binding.selection.conversation.conversation_id == main
                assert "synthetic saved sub input" not in window.history_edit.toPlainText()
                out["main_default"] = True
                out["checked"] = True
                stage = "closing"
                close.request_close()
                s.show_conversations()
                s.select_listed_conversation(SUB)
        except BaseException:
            out["errors"].append(traceback.format_exc())
            stage = "failed"
            close.request_close()

    timer = QTimer(app)
    timer.setInterval(5)
    timer.timeout.connect(tick)
    timer.start()
    def watchdog():
        print(json.dumps(dict(out, watchdog=stage)), flush=True)
        os._exit(94)
    QTimer.singleShot(20000, app, watchdog)
    out["event_loop_return"] = app.exec()
    out.update(qt_disposed=root.qt_disposed, storage_closed=store.observe().physically_closed,
               settings_closed=s.settings_worker.physically_closed,
               valid={name: isValid(native) for name, native in natives.items()}, provider_calls=len(provider.calls))
    assert not FORBIDDEN.intersection(sys.modules)
    with sqlite3.connect(store.storage_location) as db:
        out["turns"] = db.execute("SELECT conversation_id, status, user_text FROM turns ORDER BY turn_seq").fetchall()
        out["conversation_count"] = db.execute("SELECT count(*) FROM conversations").fetchone()[0]
    (directory / f"{mode}-facts.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out))


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]))
