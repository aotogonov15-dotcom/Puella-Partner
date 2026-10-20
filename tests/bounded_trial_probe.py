"""Real Qt/product ownership with synthetic long profile and offline transport."""

import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
os.environ["QT_QPA_PLATFORM"] = "offscreen"


def run(mode, root, trial_id):
    from app.smoke.trial import TrialPaths, LONG_TEXT, compose_trial
    from app.smoke.fakes import FakeStream
    from scripts.isolated_smoke import configure_environment
    paths = TrialPaths(root, trial_id=trial_id, model="gpt-5-mini", max_output_tokens=4096).reopen()
    configure_environment(paths)
    from app.smoke.authority import AUTHORITY_ROOT, OfflineAuthority
    authority = OfflineAuthority(paths)
    allowed_sqlite = {AUTHORITY_ROOT / "registry.sqlite3", authority.external.budget}
    # The probe forbids network, registry and non-isolated SQLite opens. Unlike
    # the historical smoke test, it does not inspect real HKCU/user DB metadata.
    def audit(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"} or event.startswith("winreg."):
            raise AssertionError("external access prohibited")
        if event == "sqlite3.connect":
            from urllib.parse import unquote, urlparse
            value = os.fsdecode(args[0])
            if value.startswith("file:"):
                value = unquote(urlparse(value).path).lstrip("/")
            assert Path(value).is_relative_to(paths.root) or Path(value) in allowed_sqlite, "SQLite outside isolation"
        if event == "open" and isinstance(args[0], (str, bytes)):
            value = Path(os.fsdecode(args[0]))
            assert value.name != ".env", "credential file access"
        if event == "import":
            assert args[0].split(".")[0] not in {"torch", "irodori_tts", "silentcipher"}
    sys.addaudithook(audit)
    from PySide6.QtCore import QProcess, QThread, QTimer
    from PySide6.QtWidgets import QApplication
    from shiboken6 import isValid
    from app.services.user_settings import StartupDestination
    app = QApplication([])
    window, close, sessions, orchestrator = compose_trial(app, paths)
    product = window.product_composition
    startup = window.persistent_startup
    store = window.conversation_binding.store
    settings = startup.settings_worker
    provider = window._chat_service
    client = provider._client
    speech = window.speech_pipeline
    tts, player = product.tts, product.player
    final = "合成の完成応答です。"
    partial = "これは発声しない未完成delta。"
    def stream(**kwargs):
        client.calls.append(kwargs)
        result = FakeStream()
        result.TEXT = partial
        result.get_final_response = lambda: SimpleNamespace(status="completed", error=None,
                                                             incomplete_details=None, output_text=final)
        return result
    client.stream = stream
    if mode == "authority-denied":
        def unavailable(path, value):
            path.with_suffix(".pending").write_bytes(b"partial")
            raise OSError("synthetic authority publication unavailable")
        provider.budget._publish = unavailable
    feeds, voices, releases, stops = [], [], [], []
    feed = speech.feed_delta
    def observed_feed(interaction, text):
        feeds.append(text)
        return feed(interaction, text)
    speech.feed_delta = observed_feed
    tts.generation_request_accepted.connect(voices.append)
    player.source_released.connect(releases.append)
    def stop_during_speech(_):
        # Stop the exact accepted Speech request while its Fake source is live.
        stops.append(window.request_chat_stop())
    player.playback_attempt_started.connect(stop_during_speech)
    expected = 2 if mode == "first" else 1
    sent = 0
    stage = "startup"
    errors = []
    facts = dict(pid=os.getpid(), mode=mode)
    def tick():
        nonlocal stage, sent
        try:
            if startup.page == "title":
                startup.title_screen.enter.click()
            if stage == "startup" and startup._routed and startup.settings is not None and not startup._jobs:
                startup.select_character(window.character_profiles[0], text_only=False)
                stage = "select"
            elif stage == "select" and startup.page == "create_main":
                assert mode == "first"
                startup.create_main()
                stage = "ready"
            elif stage == "select" and startup.sending_ready:
                stage = "ready"
            elif stage == "ready" and startup.sending_ready and window.speech_available:
                profile = window.character_profiles[0]
                assert profile.detailed_prompt == LONG_TEXT
                if mode == "resume" and sent == 0:
                    assert "synthetic trial 2" in window.history_edit.toPlainText()
                facts.update(conversation=window.conversation_binding.selection.conversation.conversation_id.value,
                             store=store.store_id)
                window.message_input.setText(f"synthetic trial {sent + (1 if mode == 'first' else 3)}")
                window.send_current_message()
                sent += 1
                stage = "sent"
            elif stage == "sent":
                if mode == "authority-denied":
                    if (not window.persistence_product.core.observe().unresolved_logical_tickets
                            and not window.persistence_product.adapter.observe_shutdown().progress_pending
                            and provider._budget_blocked):
                        assert client.calls == [] and feeds == voices == []
                        draft = "  synthetic unsent after authority rejection\u00a0 "
                        window.message_input.setText(draft)
                        window.send_current_message()
                        assert window.message_input.text() == draft
                        facts.update(draft_preserved=True, accepted_terminal_preserved=True)
                        window.message_input.clear()  # test withdraws its own synthetic draft
                        stage = "settings"
                    return
                settled = (len(client.calls) == sent and not window.message_input.text()
                           and not window.persistence_product.core.observe().unresolved_logical_tickets
                           and not window.persistence_product.adapter.observe_shutdown().progress_pending
                           and speech.interaction_history_count >= sent
                           and player.current_playback_id is None and not player.has_pending_release())
                if settled:
                    if sent < expected:
                        stage = "ready"
                    else:
                        if mode == "resume":
                            draft = "  synthetic unsent fourth\u00a0 "
                            window.message_input.setText(draft)
                            window.send_current_message()
                            assert window.message_input.text() == draft and len(client.calls) == 1
                            facts["draft_preserved"] = True
                            # Test explicitly withdraws its own synthetic draft;
                            # production never discards it to permit AppClose.
                            window.message_input.clear()
                        startup.set_destination(StartupDestination.LAST_CHARACTER_MAIN)
                        stage = "settings"
            elif stage == "settings" and not startup._jobs:
                facts["history_counts"] = [(len(call["input"]) - 1) // 2 for call in client.calls]
                assert all(LONG_TEXT in call["instructions"] for call in client.calls)
                if mode == "authority-denied":
                    assert feeds == voices == releases == []
                else:
                    assert feeds == [final] * expected, (len(feeds), len(voices))
                    assert len(voices) == expected and stops and all(stops)
                    assert len(releases) == expected
                facts.update(voices=len(voices), final_only=True, stop=bool(stops))
                close.request_close()
                stage = "closing"
        except Exception as exc:
            import traceback
            traceback.print_exc()
            errors.append(type(exc).__name__)
            timer.stop()
            close.request_close()
    timer = QTimer(app)
    timer.setInterval(5)
    timer.timeout.connect(tick)
    timer.start()
    def timeout():
        print(json.dumps(dict(stage=stage, errors=errors, calls=len(client.calls), voices=len(voices),
                              startup_error=startup.error, page=startup.page)), flush=True)
        os._exit(93)
    QTimer.singleShot(30000, app, timeout)
    window.show()
    code = app.exec()
    timer.stop()
    assert not errors and code == 0
    assert product.qt_disposed and store.observe().physically_closed and not settings._thread.is_alive()
    assert all(not isValid(obj) for obj in (window, close, sessions, orchestrator, product, tts, player))
    assert not any(p.state() != QProcess.ProcessState.NotRunning for p in app.findChildren(QProcess))
    assert not any(t.isRunning() for t in app.findChildren(QThread))
    assert not list(paths.wav.glob("*.wav"))
    connection = sqlite3.connect((paths.app / "conversations/conversations.sqlite3").as_uri() + "?mode=ro", uri=True)
    try:
        turns = connection.execute("SELECT status FROM turns ORDER BY turn_seq").fetchall()
        if mode == "authority-denied":
            assert turns == [("FAILED",)], turns
            assert connection.execute("SELECT user_text FROM turns").fetchone() == ("synthetic trial 3",)
        else:
            assert turns == [("SUCCEEDED",)] * (2 if mode == "first" else 3), turns
    finally:
        connection.close()
    facts.update(normal_appclose=True, physical_return=True)
    with (paths.logs / f"bounded-{mode}.json").open("x", encoding="utf-8") as file:
        json.dump(facts, file)
    print(json.dumps(facts), flush=True)


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
