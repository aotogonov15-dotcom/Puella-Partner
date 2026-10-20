"""実Qt event loop、実persistent製品graph、合成provider/TTSの別process検証。"""

import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import get_ident

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from app.smoke.paths import SmokePaths
from scripts.isolated_smoke import configure_environment


def run(mode, directory):
    paths = SmokePaths(directory).prepare()
    configure_environment(paths)
    from PySide6.QtCore import QProcess, QThread, QTimer
    from PySide6.QtWidgets import QApplication
    from shiboken6 import isValid
    from scripts.isolated_smoke import compose_smoke
    from app.services.user_settings import SettingsWorker, StartupDestination

    # Audit Python-visible access + explicit native Settings entry points.
    # C++ Qt/codec/system accesses are NOT covered by sys audit hooks.
    settings_calls = []
    native = SettingsWorker._native
    lock_path = SettingsWorker._lock_path
    def checked_native(owner):
        assert owner.ini_path == paths.settings
        settings_calls.append("ini")
        return native(owner)
    def checked_lock(owner):
        path = Path(lock_path(owner))
        assert path.is_relative_to(paths.root)
        settings_calls.append("lock")
        return str(path)
    SettingsWorker._native, SettingsWorker._lock_path = checked_native, checked_lock
    accesses = []
    def audit(event, args):
        if event in {"open", "sqlite3.connect", "os.mkdir", "os.remove", "os.rename"}:
            if args and isinstance(args[0], (str, bytes)):
                value = os.fsdecode(args[0])
                if value.startswith("file:"):
                    from urllib.parse import unquote, urlparse
                    value = unquote(urlparse(value).path).lstrip("/")
                assert "PuellaPartner" not in value or Path(value).is_relative_to(paths.root), event
                accesses.append(event)
    sys.addaudithook(audit)
    app = QApplication([])
    window, close, sessions, orchestrator = compose_smoke(app, paths,
        model="gpt-5-mini", max_output_tokens=32768)
    startup = window.persistent_startup
    settings_worker = startup.settings_worker
    store = window.conversation_binding.store
    assert store.emergency_location.is_relative_to(paths.root)
    product = window.product_composition
    client = window._chat_service._client
    attempts = []
    reserve = window._chat_service._before_send
    def observed_reserve():
        try:
            return reserve()
        finally:
            attempts.append(True)
    window._chat_service._before_send = observed_reserve
    tts = product.tts
    player = product.player
    natives = (window, close, sessions, orchestrator, startup, product, tts, player)
    destroyed = []
    for native_object in natives:
        native_object.destroyed.connect(lambda *_: destroyed.append(get_ident()))
    voice_requests, playback, playback_ends = [], [], []
    tts.generation_request_accepted.connect(voice_requests.append)
    player.playback_attempt_started.connect(playback.append)
    player.playback_terminal.connect(playback_ends.append)
    result = dict(mode=mode)
    stage = "startup"
    count = 0
    expected = 2 if mode == "first" else 2 if mode == "resume" else 0
    ticks = 0
    errors = []

    def settled():
        required_calls = count if mode == "first" else min(count, 1)
        return (len(attempts) >= count and len(client.calls) >= required_calls
            and not window.message_input.text()
            and not window.persistence_product.core.observe().unresolved_logical_tickets
            and not window.persistence_product.adapter.observe_shutdown().progress_pending
            and window.speech_pipeline.interaction_history_count >= len(client.calls)
            and player.current_playback_id is None and not player.has_pending_release())

    def tick():
        nonlocal stage, count, ticks
        if startup.page == "title":
            startup.title_screen.enter.click()
        ticks += 1
        try:
            if (stage == "startup" and startup._routed and startup.settings is not None
                    and not startup._jobs and (startup.page == "home" or startup.sending_ready)):
                startup.select_character(window.character_profiles[0], text_only=False)
                stage = "select"
            elif stage == "select" and startup.page == "create_main":
                assert mode == "first"
                startup.create_main()
                stage = "ready"
            elif stage == "select" and startup.sending_ready:
                stage = "ready"
            elif stage == "ready" and startup.sending_ready and window.speech_available:
                assert store.storage_location.is_relative_to(paths.root)
                result["conversation"] = window.conversation_binding.selection.conversation.conversation_id.value
                if mode == "resume" and count == 0:
                    assert "synthetic input 2" in window.history_edit.toPlainText()
                    assert not client.calls
                    result["restored_history"] = True
                if expected == 0:
                    close.request_close()
                    stage = "closing"
                else:
                    window.message_input.setText(f"synthetic input {count + (3 if mode == 'resume' else 1)}")
                    window.send_current_message()
                    count += 1
                    stage = "sent"
            elif stage == "sent" and settled():
                if count < expected:
                    stage = "ready"
                else:
                    startup.set_destination(StartupDestination.LAST_CHARACTER_MAIN)
                    stage = "settings"
            elif stage == "settings" and not startup._jobs:
                result["calls"] = len(client.calls)
                if mode == "resume":
                    assert len(client.calls) == 1
                    assert len(client.calls[0]["input"]) == 5
                else:
                    assert len(client.calls) == 2
                assert voice_requests and playback and playback_ends
                assert all(end.outcome == "completed" for end in playback_ends)
                assert all(call["store"] is False and call["max_output_tokens"] == 32768
                           and call["model"] == "gpt-5-mini" for call in client.calls)
                assert all(option == {"max_retries": 0} for option in client.options)
                close.request_close()
                stage = "closing"
        except Exception as exc:
            import traceback
            traceback.print_exc()
            errors.append(type(exc).__name__ + ":" + str(exc))
            timer.stop()
            # Test failure uses regular close where possible; watchdog remains
            # a failure, never counts as a successful AppClose.
            close.request_close()

    timer = QTimer(app)
    timer.setInterval(5)
    timer.timeout.connect(tick)
    timer.start()
    def timeout():
        print(json.dumps(dict(timeout_stage=stage, page=startup.page,
            startup_error=startup.error, storage=str(store.phase), errors=errors,
            calls=len(client.calls), voice=len(voice_requests), playback=len(playback),
            ends=len(playback_ends), speech=window.speech_available,
            text_only=window.chat_activation.plan.is_text_only if window.chat_activation else None)), flush=True)
        os._exit(93)
    QTimer.singleShot(25000, app, timeout)
    window.show()
    code = app.exec()
    timer.stop()
    assert not errors, errors
    assert code == 0 and product.qt_disposed and store.observe().physically_closed
    assert not settings_worker._thread.is_alive()
    assert all(not isValid(native_object) for native_object in natives)
    assert len(destroyed) == len(natives) and set(destroyed) == {get_ident()}
    assert not any(p.state() != QProcess.ProcessState.NotRunning for p in app.findChildren(QProcess))
    assert not any(t.isRunning() for t in app.findChildren(QThread))
    with sqlite3.connect(paths.app / "conversations" / "conversations.sqlite3") as connection:
        result["turns"] = connection.execute("SELECT status, conversation_id FROM turns ORDER BY turn_seq").fetchall()
    result.update(gui_ticks=ticks, voices=len(voice_requests), playback=len(playback),
                  settings_ini=bool(settings_calls), python_access_events=len(accesses),
                  cleanup_owner_thread=True, settings_returned=True)
    print(json.dumps(result))


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]))
