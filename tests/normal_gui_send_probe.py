"""新規合成rootのWindows Qt入力イベント→受付→保存→正式AppClose。本文は出力しない。"""

import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
from dataclasses import replace
from types import SimpleNamespace

from PySide6.QtCore import QObject, QEvent, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
from shiboken6 import isValid

from app.main import compose_persistent_application
from app.models.model_capacity import CAPACITY
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.offline_responses import FakeStream
from app.services.openai_chat_service import OpenAIChatService
from app.services.tts_service import TtsService
from app.smoke.fakes import FakeMediaPlayer
from app.smoke.paths import SmokePaths, load_catalogue
from app.smoke.worker_launch import worker_launch
from scripts.normal_gui_send_observer import NormalGuiSendObserver


def run(mode, directory, *, first_tts_trial=False):
    # This entry is intentionally unusable outside the pre-import isolation runner.
    assert sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
    assert os.environ.get("PUELLA_NATIVE_TEST_ROOT")
    assert directory.is_relative_to(Path(os.environ["PUELLA_NATIVE_FIXTURE_ROOT"]))
    assert not directory.exists()
    directory.mkdir()
    paths = SmokePaths(directory / "s").prepare()
    catalogue, voices = load_catalogue(paths)
    app = QApplication([])
    assert app.platformName() == "windows"
    fake = mode in {"fake", "fake_hold"}
    if first_tts_trial and not fake:raise ValueError('fixed Fake trial only')
    sealed = mode == "sealed"
    if sealed:
        from test_normal_chat_integration import sealed_service
        service = sealed_service()
    else:
        service = OpenAIChatService.offline_fake() if fake else OpenAIChatService()
    trial_observer=None
    if first_tts_trial:
        from app.smoke.tts_first_trial import compose_fake_first_trial
        graph,trial_observer=compose_fake_first_trial(app,paths)
        window,close,sessions,orchestrator=graph
        service=window._chat_service;store=window.product_composition.store
        tts=window.product_composition.tts;player=window.product_composition.player
    wire = []
    if fake:
        from app.services.offline_responses import FirstTtsTrialStream
        stream_type=FirstTtsTrialStream if first_tts_trial else FakeStream
        class Stream(stream_type):
            def __iter__(self):
                yield SimpleNamespace(type="response.output_text.delta", delta="synthetic preview differs from final")
        def stream(**kwargs):
            wire.append(kwargs)
            if first_tts_trial:
                return original_stream(**kwargs) # Preserve real one-shot Fake client.
            return Stream()
        original_stream=service._client.stream
        service._client.stream = stream
    if not first_tts_trial:
        store = ConversationStore(app_root=paths.app)
        tts = TtsService(output_dir=paths.wav, parent=app, **worker_launch(paths).tts_options())
        player = AudioPlayer(audio_output=object(), media_player_factory=FakeMediaPlayer, parent=app)
        window, close, sessions, orchestrator = compose_persistent_application(
            app, catalogue[0][0], persistence_store=store, settings_path=paths.settings,
            character_catalogue=catalogue, voice_profile_loader=voices, legacy_project_root=paths.root,
            chat_service=service, tts_service=tts, audio_player=player)
    startup, p, root = window.persistent_startup, window.persistence_product, window.product_composition
    window.show()
    out = dict(mode=mode, pid=os.getpid(), platform=app.platformName(), visible=window.isVisible(),
               failures=[], input_events=[], stages=[], quit_checks=[], about_checks=[])
    stage, intent = "startup", None
    closing_ticks = 0
    submit_text = "synthetic first GUI input"
    speech, generated, playback = [], [], []
    tts.generation_request_accepted.connect(lambda _event: speech.append(True))
    tts.generation_succeeded.connect(generated.append)
    player.playback_attempt_started.connect(lambda _event: playback.append(True))
    finals = []
    feed = window.speech_pipeline.feed_delta
    def feed_final(interaction, text):
        finals.append(text)
        return feed(interaction, text)
    window.speech_pipeline.feed_delta = feed_final

    class Events(QObject):
        def eventFilter(self, watched, event):
            if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
                out["input_events"].append(event.type().name)
            return False
    events = Events(window)
    window.send_button.installEventFilter(events)
    window.send_button.clicked.connect(lambda: out["input_events"].append("clicked"))
    diagnostics = NormalGuiSendObserver(window)
    observed = {
        ("app.services.persistence_editor", "submit"): "editor",
        ("app.services.input_admission", "submit"): "input",
        ("app.services.persistence_chat_execution", "prepare"): "request",
        ("app.services.turn_persistence", "prepare"): "turn",
        ("app.services.conversation_store", "write_initial_turn"): "initial_attempt",
        ("app.workers.chat_worker", "_commit_provider_entry"): "provider_gate",
        ("app.services.openai_chat_service", "stream_snapshot_with_metrics"): "provider",
        ("app.services.conversation_store", "write_terminal_turn"): "terminal_attempt",
    }
    def profile(frame, event, _arg):
        module, name = frame.f_globals.get("__name__"), frame.f_code.co_name
        if (event == "return" and module == "app.services.input_admission" and name == "_publish"
                and frame.f_locals.get("self") is p.admission):
            diagnostics.record_receipt(_arg)
        if event == "call":
            label = observed.get((module, name))
            if label is not None:
                out["stages"].append(label)
    sys.setprofile(profile)
    threading.setprofile(profile)
    stream_snapshot = service.stream_snapshot_with_metrics
    def observed_provider(snapshot, **kwargs):
        from app.workers.chat_worker import ProviderEntryAcceptance
        with p.adapter._lock:
            executions = [execution for execution in p.adapter._executions.values()
                          if execution.worker is not None and execution.worker.context_snapshot is snapshot]
            assert len(executions) == 1
            execution = executions[0]
            attempt = execution.control.provider_entry_attempt
            assert attempt.acceptance is ProviderEntryAcceptance.ACCEPTED and attempt.responsibility is execution
            assert execution.invocation_phase.value == "started" and attempt.invocation_started
            initial = p.core.inspect(execution.ticket).initial_receipts
            assert initial and all(receipt.attempt_durability.value == "COMMITTED" for receipt in initial)
        out["stages"].extend(("provider_gate", "provider"))
        return stream_snapshot(snapshot, **kwargs)
    service.stream_snapshot_with_metrics = observed_provider

    natives = dict(window=window, startup=startup, root=root, close=close, sessions=sessions,
                   orchestrator=orchestrator, store_thread=store._thread, tts=tts, player=player)
    destroyed = []
    owner_thread = threading.get_ident()
    for name, native in natives.items():
        native.destroyed.connect(lambda _obj=None, name=name: destroyed.append((name, threading.get_ident())))
    def checks():
        return dict(qt_disposed=root.qt_disposed, store_closed=store.observe().physically_closed,
            settings_closed=startup.settings_worker.physically_closed, persistence_settled=p.shutdown.observe().settled,
            client_closed=service.observe_client_cleanup()[0] == 0,
            tts_quiet=tts.is_quiescent(), speech_quiet=window.speech_pipeline.is_quiescent(),
            queue_quiet=window.audio_playback_queue.is_quiescent(), player_quiet=player.is_quiescent(),
            wav_closed=tts.owned_wav_registry_closed,
            wav_released=not tts.has_owned_wav_registry or not tts.owned_wavs.pending_responsibility_keys,
            wav_deleted=all(not result.output_path.exists() for result in generated),
            activation_retired=orchestrator.shutdown_cleanup_complete,
            natives_disposed=all(not isValid(native) for native in natives.values()))
    quit_app = app.quit
    def checked_quit():
        snapshot = checks()
        out["quit_checks"].append(snapshot)
        assert all(snapshot.values()), "physical ownership remains"
        quit_app()
    app.quit = checked_quit
    app.aboutToQuit.connect(lambda: out["about_checks"].append(checks()))
    destination = directory / "saved-draft.txt"
    QFileDialog.getSaveFileName = lambda *_args: (str(destination), "")
    def consent(_parent, _title, _message, _buttons, default):
        assert default == QMessageBox.StandardButton.No
        return QMessageBox.StandardButton.Yes
    QMessageBox.question = consent

    def mouse(button):
        assert button.isVisible() and button.isEnabled()
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)

    def rows():
        with sqlite3.connect(store.storage_location) as db:
            return db.execute("SELECT status,user_text,assistant_text,reason_code FROM turns ORDER BY turn_seq").fetchall()

    def start_close():
        window.close()  # Native QWidget close event enters the existing UX/owner.
        if not close.is_closing:
            mouse(p.ux.begin_close_button)
        assert close.is_closing

    def tick():
        nonlocal stage, intent, closing_ticks
        try:
            if stage == "startup" and startup.settings is not None and startup._start_result is not None:
                if startup.page == "title":
                    mouse(startup.title_screen.enter)
                startup.select_character(startup.profiles["smoke-test"], text_only=not fake)
                stage = "selecting"
            elif stage == "selecting" and startup.page == "create_main":
                startup.create_main()
                stage = "ready"
            elif stage == "ready" and startup.sending_ready:
                assert p.emergency.recovery_ready and p.binding.selection is not None
                assert window.accepts_new_interactions and window.send_button.isEnabled()
                if fake or sealed:
                    assert service.provider_label in window.windowTitle()
                else:
                    assert "Fake / Offline" not in window.windowTitle()
                if sealed:
                    from test_bounded_live_admission import contract
                    bound = replace(service.transport_binding, store_id=store.store_id,
                        character_id="smoke-test", conversation_id=p.binding.selection.conversation.conversation_id.value)
                    service._transport_binding = bound
                    service._admission_contract = contract(bound, window.chat_activation.plan.instructions)
                out["ready"] = True
                QTest.keyClicks(window.message_input, submit_text)
                assert window.message_input.text() == submit_text
                window.grab().save(str(directory / "before-send.png"))
                stage = "sending"  # A held gesture must not reenter this test driver.
                if mode == "fake_hold":
                    QTest.mousePress(window.send_button, Qt.MouseButton.LeftButton)
                    assert window.send_button.isDown()
                    QTest.qWait(180)  # Actual Windows Qt timers run between native input events.
                    out["down_after_hold"] = window.send_button.isDown()
                    assert out["down_after_hold"]
                    QTest.mouseRelease(window.send_button, Qt.MouseButton.LeftButton)
                else:
                    mouse(window.send_button)
                intent = p.editor._intent
                assert intent is not None
                stage = "receipt"
            elif stage == "receipt" and intent.receipt is not None:
                receipt = intent.receipt
                out["receipt"] = receipt.disposition.value
                out["reason"] = receipt.reason.value if receipt.reason is not None else None
                if fake or sealed:
                    assert receipt.accepted is not None
                    stage = "terminal"
                else:
                    assert out["receipt"] == "rejected" and out["reason"] == "not_ready"
                    assert rows() == [] and not p.adapter._executions
                    assert p.editor.last_submit_status == ("rejected", "not_ready")
                    assert submit_text not in window.statusBar().currentMessage()
                    assert "Provider" in window.statusBar().currentMessage()
                    assert window.message_input.text() == submit_text
                    out["draft_retained"] = True
                    window.grab().save(str(directory / "rejected.png"))
                    start_close()
                    p.ux.inspect()
                    stage = "settle"
            elif stage == "terminal":
                execution = intent.receipt.accepted.execution
                pipeline = window.speech_pipeline
                if (execution is None or not execution.retired or p.adapter.observe_shutdown().progress_pending
                        or pipeline.live_interaction_count or pipeline.live_request_index_count
                        or pipeline.live_submission_index_count or pipeline.live_playback_index_count
                        or not player.is_quiescent()):
                    return
                saved = rows()
                assert len(saved) == 1 and saved[0][1] == submit_text
                assert window.message_input.text() == ""
                observation = p.core.inspect(execution.ticket)
                assert observation.retired and observation.logical_outcome.value == "TERMINAL_COMMITTED"
                assert observation.initial_receipts and observation.terminal_receipts
                assert observation.physical_attempts and all(attempt.complete for attempt in observation.physical_attempts)
                out["terminal"] = saved[0][0]
                out["terminal_reason"] = saved[0][3]
                assert observation.semantic.state.value == saved[0][0]
                assert observation.semantic.reason_code == saved[0][3]
                assert all(receipt.attempt_durability.value == "COMMITTED"
                           for receipt in observation.terminal_receipts)
                out["exact_request"] = intent.receipt.accepted.binding.request is execution.request
                out["attempts_settled"] = True
                if fake:
                    expected=stream_type.TEXT
                    assert saved[0][0] == "SUCCEEDED" and saved[0][2] == expected
                    assert expected in window.history_edit.toPlainText()
                    assert finals == [expected] and speech and playback
                    assert len(wire) == 1 and wire[0]["input"] == [dict(role="user", content=submit_text)]
                    assert wire[0]["store"] is False and wire[0]["truncation"] == "disabled"
                    assert wire[0]["max_output_tokens"] == CAPACITY.output_reservation
                    out["display_matches_store"] = out["final_only_speech"] = True
                    if first_tts_trial:
                        assert not service.accepts_new_requests
                        from app.services.openai_chat_service import OpenAIChatServiceCancelled
                        try:service.stream_reply_with_metrics('synthetic second send')
                        except OpenAIChatServiceCancelled:pass
                        else:raise AssertionError('second Fake response accepted')
                        assert len(wire)==1
                        out['provider_entry_closed_after_first']=not service.accepts_new_requests
                else:
                    assert saved[0][0] == "FAILED" and saved[0][3] == "provider_error" and saved[0][2] is None
                    assert service._budget_blocked and service._credential_source.mock_calls == []
                    assert not finals and not speech and not playback
                    out["sealed_before_credential"] = True
                window.grab().save(str(directory / "terminal.png"))
                start_close()
                stage = "closing"
            elif stage == "settle":
                # Closed editor and live unsent Input are handled by the existing exact draft UX.
                assert not window.send_button.isEnabled()
                prior = intent
                window.send_current_message()
                assert p.editor.last_submit_status == ("rejected", "closed") and p.editor._intent is prior
                assert not out["quit_checks"] and window.message_input.text() == submit_text
                out["close_rejects_submit"] = True
                action = "save" if mode == "real_save" else "withdraw"
                mouse(p.ux.save_draft_button if action == "save" else p.ux.withdraw_draft_button)
                stage = "closing"
            elif stage == "closing":
                closing_ticks += 1
        except Exception as error:
            out["failures"].append(dict(stage=stage, error=type(error).__name__, line=error.__traceback__.tb_lineno))
            timer.stop()  # Preserve failure. Host watchdog owns an unreturned synthetic process.

    timer = QTimer(app)
    timer.setInterval(10)
    timer.timeout.connect(tick)
    timer.start()
    def watchdog():
        out["watchdog"] = stage
        (directory / "failure.json").write_text(json.dumps(out), encoding="utf-8")
        # No app.exit, forced disposal, GC, or fabricated owner settlement.
        raise RuntimeError("isolated GUI probe did not finish")
    QTimer.singleShot(20000, app, watchdog)
    result = app.exec()
    sys.setprofile(None)
    threading.setprofile(None)
    out.update(event_loop_return=result, checks=checks(), destroyed_on_owner_thread=
        len(destroyed) == len(natives) and all(thread == owner_thread for _, thread in destroyed),
        wire_calls=len(wire), speech_feed_calls=len(finals), speech_requests=len(speech),
        playback_starts=len(playback), saved_draft_matches=destination.exists() and
            destination.read_bytes() == submit_text.encode("utf-8"))
    out["send_diagnostics"] = diagnostics.records
    if trial_observer is not None:
        out['first_tts_trial']=trial_observer.snapshot()
        assert out['speech_requests']==out['playback_starts']==1
        assert out['first_tts_trial']['observation']=='observed'
    assert submit_text not in json.dumps(diagnostics.records) and FakeStream.TEXT not in json.dumps(diagnostics.records)
    assert not out["failures"] and "watchdog" not in out
    assert all(out["checks"].values()) and out["destroyed_on_owner_thread"]
    assert len(out["quit_checks"]) == len(out["about_checks"]) == 1
    (directory / "result.json").write_text(json.dumps(out), encoding="utf-8")
    print(json.dumps(out), flush=True)
    return result


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1], Path(sys.argv[2])))
