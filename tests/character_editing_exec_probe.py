"""隔離root・Fakeだけの実Qt event loop。正常終了後の別PID復元を観測する。"""

import json
import os
from pathlib import Path
import sqlite3
import sys
import traceback

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PySide6.QtCore import QObject, QTimer
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main import compose_persistent_application, compose_startup_application
from app.services.audio_player import AudioPlayer
from app.services.character_profiles import CharacterProfiles
from app.services.conversation_store import ConversationStore
from app.models.conversation import ConversationId
from app.services.tts_service import TtsService
from app.services.user_settings import ConversationRef
from test_main import make_profile
from test_main_window import FakeChatService
from test_product_composition import Provider


INITIAL = "Synthetic original 🌸\r\n話し方は穏やか。\n記号[]{}\u00a0"
EDITED = "Synthetic edited Ω\r\n一人称と口調の新設定。\u2028\u2029"
LONG = ("日本語🌸\r\n記号[]{}\t\u00a0\u2028\u2029" * 4_000)[:50_000]


def run(mode, directory):
    global INITIAL, EDITED
    long_mode = mode.startswith("long_")
    if long_mode:
        mode = mode.removeprefix("long_")
        INITIAL = LONG
        EDITED = LONG + "\r\n合成・編集後"
    persistent = mode.startswith("persistent")
    creating = mode.endswith("create")
    directory.mkdir(parents=True, exist_ok=True)
    manifest_path = directory / "identities.json"
    manifest = {} if creating else json.loads(manifest_path.read_text(encoding="utf-8"))
    app = QApplication([])
    for filename in ("meiryo.ttc", "msgothic.ttc", "YuGothM.ttc"):
        path = Path(os.environ.get("WINDIR", "")) / "Fonts" / filename
        if path.is_file():
            font_id = QFontDatabase.addApplicationFont(str(path))
            families = QFontDatabase.applicationFontFamilies(font_id)
            if families:
                app.setFont(QFont(families[0], 10))
                break
    bundled = make_profile(voice_enabled=False)
    repo = CharacterProfiles(directory / "characters", [bundled])
    tts = TtsService(output_dir=directory / "wav", parent=app)
    player = AudioPlayer(audio_output=QObject(), parent=app)
    provider = Provider() if persistent else FakeChatService(replies=["synthetic reply"] * 4)
    if not persistent:
        provider.calls = provider.requests
    options = dict(character_repository=repo, settings_path=directory / "settings.ini",
        chat_service=provider, tts_service=tts, audio_player=player)
    store = ConversationStore(app_root=directory / "PuellaPartner") if persistent else None
    if store is not None:
        options["persistence_store"] = store
    graph = (compose_persistent_application if persistent else compose_startup_application)(app, bundled, **options)
    window, close, sessions, orchestrator = graph
    s = window.persistent_startup if persistent else window.application_startup
    editor = window.character_editing
    window.show()
    step = "boot"
    facts = dict(mode=mode, pid=os.getpid(), legacy_no_db=window.persistence_product is None)
    activation_before = None

    def ready():
        return s.sending_ready if persistent else window.accepts_new_interactions

    def rows(query):
        with sqlite3.connect(store.storage_location) as connection:
            return connection.execute(query).fetchall()

    def settled_turn(count):
        return (len(provider.calls) == count and window.chat_quiescent
            and (not persistent or not window.persistence_product.ux.snapshot().needs_attention))

    def draft(name, text):
        editor.open()
        dialog = editor.dialog
        assert dialog is not None
        dialog.fields["display_name"].setText(name)
        dialog.next.click()
        dialog.fields["personality"].setPlainText("Synthetic personality")
        dialog.next.click()
        dialog.fields["detailed_prompt"].setPlainText(text)
        dialog.back.click()
        dialog.next.click()
        assert dialog.fields["detailed_prompt"].toPlainText() == text
        dialog.next.click()
        return dialog

    def send(text):
        window.message_input.setText(text)
        window.send_current_message()

    def tick():
        nonlocal step, activation_before
        try:
            if step == "boot":
                if s.settings is None:
                    return
                if s.page == "title":
                    s.continue_title()
                if s.page != "home":
                    return
                assert not provider.calls
                if creating:
                    dialog = draft("Synthetic created character", INITIAL)
                    manifest["character"] = dialog.snapshot.profile.character_id
                    dialog.grab().save(str(directory / "wizard-review.png"))
                    step = "created"
                    dialog.save.click()
                    dialog.request_save()  # duplicate click cannot create another file
                else:
                    profile = repo.entries[manifest["character"]].profile
                    assert profile.detailed_prompt == EDITED
                    if persistent:
                        assert repo.entries[manifest["long_character"]].profile.detailed_prompt == LONG
                        ref = ConversationRef(store.store_id, profile.character_id, ConversationId(manifest["sub"]))
                        step = "resumed"
                        s.open_saved(ref)
                    else:
                        step = "resumed"
                        s.select_character(profile)
            elif step == "created" and editor.dialog is None:
                profile = repo.entries[manifest["character"]].profile
                assert profile.detailed_prompt == INITIAL
                step = "open_created"
                s.select_character(profile)
            elif step == "open_created":
                if persistent and s.page == "create_main":
                    s.create_main()
                if not ready():
                    return
                activation_before = window.chat_activation
                if persistent:
                    manifest["main"] = window.persistence_product.binding.selection.conversation.conversation_id.value
                step = "first_turn"
                send("synthetic main before editing")
            elif step == "first_turn" and settled_turn(1):
                if long_mode:
                    sent = provider.calls[0].instructions if persistent else provider.instructions[0]
                    assert sent == repo.entries[manifest["character"]].profile.build_instructions()
                    facts["long_instructions_exact"] = True
                if persistent:
                    assert provider.calls[0].instructions == repo.entries[manifest["character"]].profile.build_instructions()
                    step = "sub_created"
                    s.create_sub()
                else:
                    step = "edit"
            elif step == "sub_created" and ready():
                manifest["sub"] = window.persistence_product.binding.selection.conversation.conversation_id.value
                assert manifest["sub"] != manifest["main"]
                step = "sub_turn"
                send("synthetic sub before editing")
            elif step == "sub_turn" and settled_turn(2):
                step = "edit"
            elif step == "edit":
                s.character_selection()
                assert s.page == "characters"
                profile = repo.entries[manifest["character"]].profile
                editor.open(profile)
                dialog = editor.dialog
                assert dialog.fields["detailed_prompt"].toPlainText() == INITIAL
                dialog.fields["detailed_prompt"].setPlainText(EDITED)
                dialog.fields["user_address"].setPlainText("ユーザーさん")
                dialog.go(3)
                step = "edited"
                dialog.save.click()
            elif step == "edited" and editor.dialog is None:
                profile = repo.entries[manifest["character"]].profile
                assert profile.detailed_prompt == EDITED
                assert activation_before.plan.instructions != profile.build_instructions()
                if persistent:
                    dialog = draft("Synthetic long profile", LONG)
                    manifest["long_character"] = dialog.snapshot.profile.character_id
                    dialog.grab().save(str(directory / "wizard-long.png"))
                    step = "long_saved"
                    dialog.save.click()
                else:
                    step = "finish_create"
            elif step == "long_saved" and editor.dialog is None:
                assert repo.entries[manifest["long_character"]].profile.detailed_prompt == LONG
                step = "finish_create"
            elif step == "finish_create":
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                facts["main"] = manifest.get("main")
                facts["sub"] = manifest.get("sub")
                facts["character"] = manifest["character"]
                if persistent:
                    assert rows("SELECT count(*) FROM conversations") == [(2,)]
                    assert rows("SELECT count(*) FROM turns WHERE status='SUCCEEDED'") == [(2,)]
                step = "closing"
                close.request_close()
            elif step == "resumed" and ready():
                profile = repo.entries[manifest["character"]].profile
                assert window.chat_activation.plan.instructions == profile.build_instructions()
                if persistent:
                    selected = window.persistence_product.binding.selection.conversation
                    assert selected.conversation_id.value == manifest["sub"]
                    assert "synthetic sub before editing" in window.history_edit.toPlainText()
                    assert "synthetic main before editing" not in window.history_edit.toPlainText()
                step = "resumed_turn"
                send("synthetic after editing and restart")
            elif step == "resumed_turn" and settled_turn(1):
                profile = repo.entries[manifest["character"]].profile
                if long_mode:
                    sent = provider.calls[0].instructions if persistent else provider.instructions[0]
                    assert sent == profile.build_instructions() and profile.detailed_prompt == EDITED
                    facts["long_instructions_exact"] = True
                if persistent:
                    snapshot = provider.calls[0]
                    assert snapshot.instructions == profile.build_instructions()
                    assert len(snapshot.historical_pairs) == 1
                    assert snapshot.historical_pairs[0].user_text == "synthetic sub before editing"
                    assert rows("SELECT count(*) FROM conversations") == [(2,)]
                    assert rows("SELECT count(*) FROM turns WHERE status='SUCCEEDED'") == [(3,)]
                    step = "main_reopened"
                    s.open_saved(ConversationRef(store.store_id, profile.character_id, ConversationId(manifest["main"])))
                else:
                    assert provider.instructions[0] == profile.build_instructions()
                    step = "closing"
                    close.request_close()
            elif step == "main_reopened" and ready():
                assert window.persistence_product.binding.selection.conversation.conversation_id.value == manifest["main"]
                assert "synthetic main before editing" in window.history_edit.toPlainText()
                assert "synthetic sub before editing" not in window.history_edit.toPlainText()
                facts.update(main=manifest["main"], sub=manifest["sub"], character=manifest["character"], history_separated=True)
                step = "closing"
                close.request_close()
        except BaseException:
            traceback.print_exc()
            print(json.dumps(dict(step=step, failure=True)), flush=True)
            os._exit(3)  # isolated test child only; never a product shutdown path

    timer = QTimer()
    timer.setInterval(20)
    timer.timeout.connect(tick)
    timer.start()
    watchdog = QTimer()
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(lambda: (print(json.dumps(dict(timeout=True, step=step)), flush=True), os._exit(4)))
    watchdog.start(20_000)
    result = app.exec()
    facts.update(return_code=result, step=step, settled=editor.settled,
        settings_closed=s.settings_worker.physically_closed, provider_calls=len(provider.calls),
        storage_closed=store.observe().physically_closed if persistent else True,
        qt_disposed=window.product_composition.qt_disposed if persistent else False,
        database_files=len(list(directory.rglob("*.sqlite3"))))
    assert facts["settled"] and facts["settings_closed"] and facts["storage_closed"]
    if persistent:
        assert facts["qt_disposed"] and not isValid(window)
    else:
        assert window.persistence_product is None and not facts["database_files"]
    print(json.dumps(facts), flush=True)
    return result


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1], Path(sys.argv[2])))
