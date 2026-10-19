"""Fakeのみ。実app.exec()と正式AppClose、別processで製品のサブ作成を検証。"""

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
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.tts_service import TtsService
from test_main import make_profile
from test_product_composition import Provider


def run(mode, directory, *, rename=False):
    app = QApplication([])
    for name in ("meiryo.ttc", "msgothic.ttc"):
        path = Path(os.environ["WINDIR"]) / "Fonts" / name
        if path.is_file():
            families = QFontDatabase.applicationFontFamilies(QFontDatabase.addApplicationFont(str(path)))
            if families:
                app.setFont(QFont(families[0], 10))
                break
    directory.mkdir(parents=True, exist_ok=True)
    identity_file = directory / "created-identities.json"
    ids = {} if mode == "create" else json.loads(identity_file.read_text(encoding="utf-8"))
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
    stage = "boot"
    titles = dict(main="日本語🌸メイン", saved="保存したサブ会話", empty="新しい会話")

    def edit(key):
        dialog = s.conversation_list
        for i in range(dialog.rows.topLevelItemCount()):
            item = dialog.rows.topLevelItem(i)
            if item.text(3) == ids[key]:
                dialog.rows.setCurrentItem(item)
                dialog.rename_button.click()
                dialog.title_input.setText(titles[key])
                dialog.grab().save(str(directory / f"rename-edit-{key}.png"))
                dialog.save_title_button.click()
                return
        raise AssertionError("rename target absent")

    def renamed(key):
        return (s._catalogue is not None and s._catalogue.result is not None
                and not any(job.kind == "rename" for job in s._jobs)
                and any(row.conversation.conversation_id.value == ids[key] and row.title == titles[key]
                        for row in s._catalogue.result.conversations))

    def selected():
        return p.binding.selection.conversation.conversation_id.value

    def choose(key):
        dialog = s.conversation_list
        listed = [dialog.rows.topLevelItem(i).text(3) for i in range(dialog.rows.topLevelItemCount())]
        assert set(listed) == set(ids.values())
        for i in range(dialog.rows.topLevelItemCount()):
            item = dialog.rows.topLevelItem(i)
            if item.data(0, Qt.ItemDataRole.UserRole) == ConversationId(ids[key]):
                if rename and mode == "resume":
                    assert item.text(0) == titles[key]
                dialog.rows.setCurrentItem(item)
                dialog.open_button.click()
                return
        raise AssertionError("created Conversation absent from UI")

    def tick():
        nonlocal stage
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
                if mode == "create":
                    ids["main"] = selected()
                    s._sub_action.trigger()
                    stage = "empty_created"
                else:
                    assert selected() == ids["main"]
                    if rename:
                        assert window.chat_panel.conversation_title.text() == titles["main"]
                    s._list_action.trigger()
                    stage = "list_empty"
            elif stage == "empty_created" and s.sending_ready:
                ids["empty"] = selected()
                assert ids["empty"] != ids["main"] and not window.history_edit.toPlainText()
                assert not provider.calls
                out["empty_durable"] = True
                s._list_action.trigger()
                stage = "list_create"
            elif stage == "list_create" and s._catalogue is not None and s._catalogue.result is not None:
                assert s.conversation_list.create_button.isEnabled()
                s.conversation_list.create_button.click()
                stage = "saved_created"
            elif stage == "saved_created" and s.sending_ready:
                ids["saved"] = selected()
                assert len(set(ids.values())) == 3
                identity_file.write_text(json.dumps(ids), encoding="utf-8")
                assert not provider.calls and not window.history_edit.toPlainText()
                out["history_did_not_execute"] = not provider.calls and tts.worker_generation == 0
                window.message_input.setText("synthetic UI sub input")
                window.send_current_message()
                stage = "saved"
            elif stage == "list_empty" and s._catalogue is not None and s._catalogue.result is not None:
                s.conversation_list.grab().save(str(directory / "list-resume.png"))
                choose("empty")
                stage = "empty_resumed"
            elif stage == "empty_resumed" and s.sending_ready:
                assert selected() == ids["empty"] and not window.history_edit.toPlainText()
                assert not provider.calls
                out["empty_durable"] = True
                s._list_action.trigger()
                stage = "list_saved"
            elif stage == "list_saved" and s._catalogue is not None and s._catalogue.result is not None:
                choose("saved")
                stage = "saved_resumed"
            elif stage == "saved_resumed" and s.sending_ready:
                assert selected() == ids["saved"] and "synthetic UI sub input" in window.history_edit.toPlainText()
                out["history_restored"] = True
                if rename:
                    assert window.chat_panel.conversation_title.text() == titles["saved"]
                out["history_did_not_execute"] = not provider.calls and tts.worker_generation == 0
                window.message_input.setText("synthetic resumed UI sub input")
                window.send_current_message()
                stage = "saved"
            elif stage == "saved" and provider.calls and not p.ux.snapshot().needs_attention:
                snapshot = provider.calls[0]
                assert snapshot.conversation_id == ConversationId(ids["saved"])
                assert [pair.user_text for pair in snapshot.historical_pairs] == (
                    ["synthetic UI sub input"] if mode == "resume" else [])
                out["context_correct"] = True
                s.select_character(s.profiles["test"])
                stage = "default"
            elif stage == "default" and s.sending_ready:
                assert selected() == ids["main"] and not window.history_edit.toPlainText()
                out["main_default"] = True
                if rename and mode == "create":
                    s._list_action.trigger()
                    stage = "rename_list"
                    return
                if rename:
                    assert window.chat_panel.conversation_title.text() == titles["main"]
                    out["rename_checked"] = True
                out["checked"] = True
                stage = "closing"
                close.request_close()
                s.create_sub()
            elif stage == "rename_list" and s._catalogue is not None and s._catalogue.result is not None:
                edit("main")
                stage = "rename_main"
            elif stage == "rename_main" and renamed("main"):
                assert window.chat_panel.conversation_title.text() == titles["main"]
                edit("saved")
                stage = "rename_sub"
            elif stage == "rename_sub" and renamed("saved"):
                assert selected() == ids["main"] and window.chat_panel.conversation_title.text() == titles["main"]
                s.conversation_list.grab().save(str(directory / "rename-list.png"))
                choose("saved")
                stage = "rename_selected"
            elif stage == "rename_selected" and s.sending_ready:
                assert window.chat_panel.conversation_title.text() == titles["saved"]
                out["rename_checked"] = True
                out["checked"] = True
                stage = "closing"
                close.request_close()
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
    out.update(ids=ids, qt_disposed=root.qt_disposed, storage_closed=store.observe().physically_closed,
               settings_closed=s.settings_worker.physically_closed,
               valid={name: isValid(native) for name, native in natives.items()}, provider_calls=len(provider.calls))
    assert not FORBIDDEN.intersection(sys.modules)
    with sqlite3.connect(store.storage_location) as db:
        out["turns"] = db.execute("SELECT conversation_id, status FROM turns ORDER BY turn_seq").fetchall()
        out["conversation_count"] = db.execute("SELECT count(*) FROM conversations").fetchone()[0]
        out["titles"] = dict(db.execute("SELECT conversation_id, title FROM conversations").fetchall())
        assert db.execute("SELECT count(*) FROM turns WHERE conversation_id=?", (ids["empty"],)).fetchone() == (0,)
    (directory / f"{mode}-facts.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out))


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]), rename=len(sys.argv) > 3 and sys.argv[3] == "rename")
