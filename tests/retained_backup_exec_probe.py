"""R5→retained READY→same main/sub, Fake 50k, rename, AppClose, next PID."""
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from time import perf_counter
import traceback

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid
from app.main import compose_persistent_application
from app.models.conversation import ConversationId
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.schema_maintenance import MaintenanceRequest, read_chain
from app.services.tts_service import TtsService
from app.services.user_settings import ConversationRef
from test_main import make_profile
from test_product_composition import Provider

LONG = ("あ🌸e\u0301\r\n\u00a0" * 8000)[:50000]
MAIN, SUB = ConversationId("a"*32), ConversationId("8"*32)


def run(mode, directory):
    request = MaintenanceRequest(**json.loads((directory / "request.json").read_bytes()))
    app = QApplication([])
    profile = replace(make_profile(voice_enabled=False), detailed_prompt=LONG)
    tts = TtsService(output_dir=directory / "wav", parent=app)
    player = AudioPlayer(audio_output=QObject(), parent=app)
    provider = Provider()
    store = ConversationStore(app_root=directory / "PuellaPartner")
    window, close, sessions, orchestrator = compose_persistent_application(app, profile,
        persistence_store=store, settings_path=directory / "settings.ini", chat_service=provider,
        tts_service=tts, audio_player=player)
    startup, product = window.persistent_startup, window.persistence_product
    window.show()
    state, pending = "boot", None
    facts = dict(pid=os.getpid(), mode=mode)
    beats, previous = [], [perf_counter()]
    heartbeat = QTimer()
    heartbeat.setInterval(5)
    def beat():
        now = perf_counter()
        beats.append((now-previous[0])*1000)
        previous[0] = now
    heartbeat.timeout.connect(beat)
    heartbeat.start()

    def rows(query):
        with sqlite3.connect(request.database) as db:
            return db.execute(query).fetchall()
    def open_conversation(cid):
        startup.open_saved(ConversationRef(request.store_id, "test", cid))
    def settled(count):
        return len(provider.calls) == count and window.chat_quiescent and not product.ux.snapshot().needs_attention
    def send(body):
        window.message_input.setText(body)
        window.send_current_message()
    def tick():
        nonlocal state, pending
        try:
            if state == "boot":
                if startup.settings is None or startup._start_result is None or not product.emergency.settled:
                    return
                if startup.page == "title":
                    startup.continue_title()
                if mode == "upgrade":
                    assert not startup.sending_ready
                    pending = window.product_composition.request_schema_upgrade(request)
                    state = "upgrading"
                else:
                    assert product.store.verify_retention()
                    open_conversation(SUB)
                    state = "sub_open"
            elif state == "upgrading" and pending["done"] and startup.settings_worker.physically_closed is False:
                assert pending["future"].result().ready
                if startup._jobs or startup.settings is None or not product.emergency.settled:
                    return
                if startup.page == "title":
                    startup.continue_title()
                if startup._entry_pending:
                    return
                open_conversation(MAIN)
                state = "main_open"
            elif state == "main_open" and startup.sending_ready:
                assert "合成" in window.history_edit.toPlainText()
                send("synthetic main new")
                state = "main_sent"
            elif state == "main_sent" and settled(1):
                assert provider.calls[0].instructions == profile.build_instructions()
                open_conversation(SUB)
                state = "sub_open"
            elif state == "sub_open" and startup.sending_ready:
                assert "synthetic old sub" in window.history_edit.toPlainText()
                assert "synthetic main new" not in window.history_edit.toPlainText()
                send("synthetic sub new " + mode)
                state = "sub_sent"
            elif state == "sub_sent" and settled(2 if mode == "upgrade" else 1):
                assert all(call.instructions == profile.build_instructions() for call in provider.calls)
                assert provider.calls[-1].historical_pairs[0].user_text == "synthetic old sub"
                startup._list_action.trigger()
                state = "listing"
            elif state == "listing" and startup._catalogue is not None and startup._catalogue.result is not None:
                startup.rename_listed_conversation(startup._catalogue, SUB, "synthetic retained " + mode)
                state = "renaming"
            elif state == "renaming" and not startup._jobs and startup._catalogue is not None and startup._catalogue.result is not None:
                assert rows("SELECT title FROM conversations WHERE conversation_id='" + SUB.value + "'") == [("synthetic retained " + mode,)]
                assert read_chain(Path(request.backup).parent)[-1]["phase"] == "VERIFIED_RETAINED"
                facts.update(main=MAIN.value, sub=SUB.value, turns=rows("SELECT count(*) FROM turns")[0][0],
                    backup_identity=Path(request.backup).stat().st_ino, backup_sha256=sha256(Path(request.backup).read_bytes()).hexdigest(),
                    full_prompt_exact=True, history_separated=True, heartbeat_max_ms=max(beats), provider_calls=len(provider.calls))
                state = "closing"
                close.request_close()
        except BaseException:
            traceback.print_exc()
            print(json.dumps(dict(state=state,failure=True)),flush=True)
            os._exit(3)
    timer = QTimer()
    timer.setInterval(10)
    timer.timeout.connect(tick)
    timer.start()
    watchdog = QTimer()
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(lambda: (print(json.dumps(dict(state=state,timeout=True,page=startup.page,error=startup.error,ready=startup._ready,retention=product.store.retention_healthy,phase=product.store.phase.value,stage=getattr(startup._navigation,"stage",None),jobs=[j.kind for j in startup._jobs],emergency=product.emergency.settled)),flush=True),os._exit(4)))
    watchdog.start(30000)
    result = app.exec()
    assert state == "closing" and result == 0
    assert window.product_composition.qt_disposed and not isValid(window)
    assert product.emergency.settled and product.settings_physically_closed
    assert all(owner.observe().physically_closed for owner in product.core.storage_owners())
    assert all(job.physically_returned for job in product.shutdown._jobs.values())
    assert product.adapter.observe_shutdown().settled
    facts["physically_closed"] = True
    print(json.dumps(facts),flush=True)
    return result

if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1], Path(sys.argv[2])))
