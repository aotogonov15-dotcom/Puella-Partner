"""実app.exec()のstartup→保存→AppCloseを隔離processで観測する。"""

import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event, get_ident

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from PySide6.QtCore import QObject, QTimer
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main import compose_persistent_application
from app.models.character_activation import CharacterActivationPlan
from app.models.character_session import ResolvedCharacterLora
from app.models.conversation import ConversationId
from app.models.conversation_create import AttemptDurability, CreateConversationCommand
from app.models.voice_profile import ResolvedNeutralVoiceProfile, ResolvedVoiceProfile
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.tts_service import TtsService, TtsFakeWorkerLaunch
from app.services.user_settings import ConversationRef, StartupDestination
from app.services.openai_chat_service import OpenAIChatResult
from app.models.chat_timing import ChatTimingMetrics
from app.models.chat_execution import ResponseCompleteness
from test_main import make_profile
from test_product_composition import Provider


def run(mode, directory, settings_path=None, gate=False):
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
    voice_mode = mode == "voice_switch"
    tts_options = dict(**TtsFakeWorkerLaunch.contract_tests().tts_options(),
        start_timeout_ms=10000, generation_timeout_ms=10000) if voice_mode else {}
    tts = TtsService(output_dir=directory / "wav", parent=app, **tts_options)
    player = AudioPlayer(audio_output=QObject(), parent=app)
    provider = Provider()
    window, close, sessions, orchestrator = compose_persistent_application(
        app, make_profile(voice_enabled=False), persistence_store=store,
        settings_path=settings_path or directory / "settings.ini", chat_service=provider,
        tts_service=tts, audio_player=player)
    startup = window.persistent_startup
    if voice_mode:
        reference = directory / "reference.wav"
        reference.write_bytes(b"synthetic fake reference")
        lora = directory / "fake-lora"
        lora.mkdir(exist_ok=True)
        plan = CharacterActivationPlan("test", "Test", "synthetic instructions",
            ResolvedVoiceProfile("test-voice", 1, ResolvedNeutralVoiceProfile(reference.resolve(), {}, {"seed": 7})),
            ResolvedCharacterLora(lora.resolve(), "irodori", "fake-base"))
        sessions.resolve_activation = lambda profile: plan
        provider.result = OpenAIChatResult("これは音声切替を検証するための十分に長い文章です。", ChatTimingMetrics(), ResponseCompleteness.COMPLETE)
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
    gate_enabled, release = Event(), Event()
    if gate:
        import app.services.user_settings as user_settings
        original_decode = user_settings.decode
        def decode_after_read(raw):
            snapshot = original_decode(raw)
            if gate_enabled.is_set():
                gate_enabled.clear()
                (directory / "after-read").touch()
                assert release.wait(20), "settings read gate was not released"
            return snapshot
        user_settings.decode = decode_after_read
    gui_ticks = 0
    voice_before = None
    sub_future = None
    sub_id = ConversationId("d" * 32)
    old_speech_id = None
    voice_requests = []

    def voice_identity():
        return (window.chat_activation, sessions.current_session, tts._current_worker,
                tts.worker_generation, tts.runtime_generation, tts.prepared_voice_binding,
                tts.product_speech_realization)

    def accepted_voice(identity):
        nonlocal old_speech_id, step
        voice_requests.append(identity)
        if voice_mode and len(voice_requests) == 1:
            old_speech_id = window.speech_pipeline.current_interaction_id
            assert old_speech_id is not None and window.speech_available
            startup.open_saved(ConversationRef(store.store_id, "test", sub_id))
            assert window.persistence_product.ux.dialog.isVisible()
            window.persistence_product.ux.continue_button.click()
            # B1 product preflight now refuses this save-pending navigation.
            # Retain the independent callback/fence physical-cleanup probe at
            # the lower-level navigation boundary, using the exact activation.
            startup._navigate_conversation(startup.profiles["test"],
                ConversationRef(store.store_id, "test", sub_id), window.chat_activation)
            assert voice_identity() == voice_before
            assert window.chat_activation is voice_before[0]
            window.speech_pipeline.feed_delta(old_speech_id, "stale synthetic speech callback")
            step = "voice_sub"
    if voice_mode:
        tts.generation_request_accepted.connect(accepted_voice)
    main_id = None
    intent = None
    timer = QTimer(app)
    timer.setInterval(5)

    def tick():
        nonlocal step, main_id, intent, gui_ticks, voice_before, sub_future
        if startup.page == "title":
            startup.title_screen.enter.click()
        gui_ticks += 1
        if (directory / "release-read").exists():
            release.set()
        if startup.settings_worker.waiting_for_lock:
            (directory / "waiting-lock").touch()
            if mode == "close_settings_wait" and gui_ticks >= 5:
                out["gui_ticks_while_waiting"] = gui_ticks
                close.request_close()
                step = "closing"
        if step == "starting" and startup._start_result is not None and startup.settings is not None:
            if mode in ("create", "race_create", "voice_switch"):
                assert startup.page == "home"
                startup.select_character(startup.profiles["test"], text_only=not voice_mode)
                step = "selecting"
            elif mode == "close_preparing":
                close.request_close()
                step = "closing"
            else:
                step = "resuming"
        elif step == "selecting" and startup.page == "create_main":
            assert window.conversation_binding.selection is None and not provider.calls
            window.grab().save(str(directory / "main-create.png"))
            if gate:
                gate_enabled.set()
            startup.create_main()
            startup.create_main()  # duplicate create action
            step = "creating"
        elif step == "creating" and startup.sending_ready:
            main_id = window.conversation_binding.selection.conversation.conversation_id.value
            if voice_mode:
                assert window.speech_available
                voice_before = voice_identity()
                sub_future = store.create_conversation(CreateConversationCommand(store.store_id, sub_id, "test", 1)).future
                step = "voice_sub_create"
                return
            window.message_input.setText("synthetic process restart input")
            window.send_current_message()
            step = "sending"
        elif step == "voice_sub_create" and sub_future.done():
            assert sub_future.result().attempt_durability is AttemptDurability.COMMITTED
            window.message_input.setText("synthetic voice main")
            window.send_current_message()
            step = "voice_main_send"
        elif step == "voice_sub" and startup.sending_ready:
            assert voice_identity() == voice_before and window.speech_available
            assert window.conversation_binding.selection.conversation.conversation_id == sub_id
            assert startup._navigation.activation is voice_before[0]
            assert window.speech_pipeline.interaction_status(old_speech_id).value != "active"
            out["voice_preserved"] = True
            out["lora_preserved"] = sessions.current_session.spec.character_lora == voice_before[0].plan.character_lora
            window.message_input.setText("synthetic voice sub")
            window.send_current_message()
            step = "voice_sub_send"
        elif (step == "voice_sub_send" and len(voice_requests) == 2
              and not window.persistence_product.adapter.observe_shutdown().progress_pending
              and not window.persistence_product.core.observe().unresolved_logical_tickets):
            assert voice_identity() == voice_before
            out["voice_requests"] = len(voice_requests)
            startup.open_saved(ConversationRef(store.store_id, "test", ConversationId(main_id)))
            step = "voice_main_return"
        elif step == "voice_main_return" and startup.sending_ready:
            assert voice_identity() == voice_before and window.speech_available
            assert window.conversation_binding.selection.conversation.conversation_id.value == main_id
            out["main_reopened_with_same_activation"] = True
            close.request_close()
            step = "closing"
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
                                blockers=close.blocking_owners,
                                activation_failure=str(window.activation_coordinator.failure))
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
    run(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]) if len(sys.argv) > 3 else None,
        len(sys.argv) > 4 and sys.argv[4] == "gate")
