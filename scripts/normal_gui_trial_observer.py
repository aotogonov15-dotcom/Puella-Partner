"""Approved one-shot entry and read-only observations; all input uses Windows GUI."""
import json
from dataclasses import asdict
import os
from pathlib import Path
import sqlite3
import sys
import time

REPO = Path(r"C:\onseiAi\Puella-Partner")
EVIDENCE = REPO / "outputs/send-recovery-real-run-06"
AUTHORITY = Path(r"C:\onseiAi\PuellaPartner-Trial-Authority")


def publish(name, facts):
    with (EVIDENCE / name).open("x", encoding="utf-8") as file:
        json.dump(facts, file, indent=2)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())


def run(operation):
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        return 2
    if operation not in {"initialize", "issue", "resume"}:
        return 2
    sys.path.insert(0, str(REPO))
    sys.path.append(str(REPO / ".venv/Lib/site-packages"))
    from app.smoke.scoped_activation import require_scoped_operation
    scope = require_scoped_operation(operation)  # Before native observation/import.
    from app.smoke.windows_user_paths import windows_user_directories
    home, local = windows_user_directories()
    os.environ.clear()
    os.environ.update(SystemRoot=r"C:\Windows", WINDIR=r"C:\Windows",
                      PATH=r"C:\Windows\System32", USERPROFILE=str(home), LOCALAPPDATA=str(local))
    from scripts.scoped_live_trial import main
    if operation != "resume":
        return main([operation])

    # Profiling observes existing factory/worker/Speech boundaries; it never
    # replaces a product function, emits a signal, sends text or closes an owner.
    from PySide6.QtCore import QTimer
    from shiboken6 import isValid
    from scripts.normal_gui_send_observer import NormalGuiSendObserver
    from app.services.input_admission import InputReceipt
    from app.models.persistence import AcceptedFinalReply
    from app.models.conversation import TurnState
    references, finals, feed_texts, generated = {}, [], [], []
    final_receipts = []
    counts = dict(chat_workers=0, speech_requests=0, playback_starts=0)
    state = dict(observation_failed=False, response_published=False, fake_process_returned=False)

    def increment(key):
        counts[key] += 1

    def inspect_quit():
        composition, window = references["composition"], references["window"]
        tts, player = composition.tts, composition.player
        return dict(qt_disposed=composition.qt_disposed,
            storage_closed=composition.store.observe().physically_closed,
            settings_closed=composition.startup.settings_worker.physically_closed,
            persistence_settled=composition.close._persistence.observe().settled,
            chat_quiet=window.chat_quiescent,
            pipeline_quiet=references["pipeline"].is_quiescent(),
            queue_quiet=references["queue"].is_quiescent(),
            tts_quiet=tts.is_quiescent(), player_quiet=player.is_quiescent(),
            client_cleanup_complete=references["service"].observe_client_cleanup()[0] == 0,
            wav_registry_closed=tts.owned_wav_registry_closed,
            wav_released=not tts.has_owned_wav_registry or not tts.owned_wavs.pending_responsibility_keys,
            wav_deleted=all(not result.output_path.exists() for result in generated),
            activation_retired=composition.orchestrator.shutdown_cleanup_complete,
            natives_disposed=all(not isValid(native) for native in references["natives"].values()),
            fake_process_returned=state["fake_process_returned"])

    def about_to_quit():
        try:
            references["timer"].stop()
            state["quit_checks"] = inspect_quit()
        except Exception:
            state["observation_failed"] = True

    def publish_send_observations():
        observer = references['send_observer']
        observer.record('poll')
        facts = dict(events=observer.records, latest=observer.latest, dropped=observer.dropped)
        signature = json.dumps(facts, sort_keys=True)
        if signature != state.get('send_signature'):
            state['send_sequence'] = state.get('send_sequence', 0) + 1
            publish('gui-send-state-%04d.json' % state['send_sequence'], facts)
            state['send_signature'] = signature

    def capture_response():
        try:
            publish_send_observations()
            window = references["window"]
            pipeline = references["pipeline"]
            player = references["composition"].player
            if (not finals or state["response_published"] or not window.chat_quiescent
                    or references["service"].observe_client_cleanup()[0] != 0
                    or pipeline.live_interaction_count != 0
                    or pipeline.live_request_index_count != 0
                    or pipeline.live_submission_index_count != 0
                    or pipeline.live_playback_index_count != 0
                    or player.current_playback_id is not None or player.has_pending_release()
                    or not references["queue"].is_quiescent()
                    or window.persistence_product.core.observe().unresolved_logical_tickets
                    or window.persistence_product.adapter.observe_shutdown().progress_pending):
                return
            facts = dict(canonical_completed_results=len(finals),
                nonempty_final=bool(finals[0].strip()),
                gui_contains_exact_final=finals[0] in window.history_edit.toPlainText(),
                real_provider_visible="OpenAI / Real (bounded trial)" in window.windowTitle(),
                qt_platform=references["app"].platformName(),
                speech_feed_calls=len(feed_texts),
                speech_feed_equals_final=feed_texts == [finals[0]],
                generated_fake_wavs=len(generated),
                speech_delivery=(asdict(window.persistence_product.bridge.speech_delivery_observation)
                    if window.persistence_product.bridge.speech_delivery_observation is not None else None),
                **counts)
            publish("gui-response-verification.json", facts)
            state["response_facts"] = facts
            state["response_published"] = True
        except Exception:
            state["observation_failed"] = True
            references["timer"].stop()

    def profile(frame, event, argument):
        try:
            module, name = frame.f_globals.get("__name__"), frame.f_code.co_name
            if module == "app.smoke.scoped_activation" and name == "compose_scoped_trial" and event == "return":
                if references or not isinstance(argument, tuple) or len(argument) != 4:
                    state["observation_failed"] = True
                    return
                window, close, sessions, orchestrator = argument
                composition = window.product_composition
                references.update(window=window, composition=composition, app=composition.app,
                    service=window._chat_service, pipeline=window.speech_pipeline,
                    queue=window.audio_playback_queue)
                references["send_observer"] = NormalGuiSendObserver(window)
                references["natives"] = dict(window=window, root=composition, tts=composition.tts,
                    player=composition.player, close=close, sessions=sessions,
                    orchestrator=orchestrator, storage=composition.store._thread, startup=composition.startup)
                composition.tts.generation_request_accepted.connect(lambda _identity: increment("speech_requests"))
                composition.tts.generation_succeeded.connect(generated.append)
                composition.player.playback_attempt_started.connect(lambda _event: increment("playback_starts"))
                def tts_returned():
                    try:
                        process = composition.tts._process
                        state["fake_process_returned"] = process.state() == process.ProcessState.NotRunning
                    except Exception:
                        state["observation_failed"] = True
                composition.tts.shutdown_finished.connect(tts_returned)
                composition.app.aboutToQuit.connect(about_to_quit)
                timer = QTimer(composition.app)
                references["timer"] = timer
                timer.setInterval(100)
                timer.timeout.connect(capture_response)
                timer.start()
                publish("gui-composed.json", dict(qt_platform=composition.app.platformName(),
                    real_provider_label="OpenAI / Real (bounded trial)" in window.windowTitle(),
                    fake_media=composition.player._media_player_factory.__module__ == "app.smoke.fakes"))
            elif (module == 'app.services.input_admission' and name == '_publish'
                    and event == 'return' and references and type(argument) is InputReceipt
                    and frame.f_locals.get('self') is references['window'].persistence_product.admission):
                references['send_observer'].record_receipt(argument)
            elif module == "app.workers.chat_worker" and name == "__init__" and event == "return" and references:
                worker = frame.f_locals.get("self")
                if type(worker).__name__ == "ChatWorker":
                    increment("chat_workers")
            elif (module == "app.services.turn_persistence" and name == "final_reply_for"
                    and event == "return" and references and type(argument) is AcceptedFinalReply
                    and frame.f_locals.get("self") is references["window"].persistence_product.core
                    and frame.f_locals.get("recipient") is references["window"].persistence_product.bridge
                    and argument.receipt.decision.state is TurnState.SUCCEEDED):
                if not any(receipt is argument.receipt for receipt in final_receipts):
                    final_receipts.append(argument.receipt)
                    finals.append(argument.text)
            elif (module == "app.services.assistant_speech_pipeline" and name == "feed_delta"
                    and event == "call" and references
                    and frame.f_locals.get("self") is references["pipeline"]):
                feed_texts.append(frame.f_locals["raw_delta"])
        except Exception:
            state["observation_failed"] = True

    sys.setprofile(profile)
    try:
        code = main(["resume", "--windows-gui"])
    finally:
        sys.setprofile(None)
    checks = inspect_quit() if references else {}
    registration = json.loads((AUTHORITY / scope.trial_id / "registered.json").read_text(encoding="utf-8"))
    database = references["composition"].store.storage_location
    db = sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)
    readback_close_confirmed = False
    try:
        rows = db.execute("SELECT conversation_id,user_text,assistant_text,status FROM turns ORDER BY turn_seq").fetchall()
        conversations = db.execute("SELECT conversation_id,character_id FROM conversations").fetchall()
    finally:
        try:
            db.close()  # Exactly one close attempt, independent of transaction context.
            readback_close_confirmed = True
        except Exception:
            references["readback_close_unknown"] = db  # No second close or success claim.
            state["observation_failed"] = True
            try:
                publish("readback-close-unknown.json", dict(close_attempts=1,
                    connection_close="UNKNOWN", same_frame_retained=True, no_relaunch=True))
            finally:
                while True:  # Keep this exact frame/db; never close again or claim return.
                    try:
                        time.sleep(0.05)
                    except KeyboardInterrupt:
                        continue
    saved_match = len(rows) == 1 and len(finals) == 1 and rows[0][2] == finals[0] and rows[0][3] == "SUCCEEDED"
    facts = dict(event_loop_return=code, observation_failed=state["observation_failed"],
        canonical_completed_results=len(finals), store_turns=len(rows),
        succeeded_saved_body_equals_completed=saved_match,
        correct_conversation=len(rows) == 1 and rows[0][0] == registration["conversation_id"],
        correct_character=conversations == [(registration["conversation_id"], "smoke-test")],
        correct_store=len(final_receipts) == 1 and final_receipts[0].ticket.store_id == registration["store_id"],
        readback_connection_closed=readback_close_confirmed,
        response=state.get("response_facts"), quit_boundary=state.get("quit_checks"),
        physical_cleanup=checks, generated_fake_wavs=len(generated), **counts)
    publish("normal-gui-final-verification.json", facts)
    response = state.get("response_facts") or {}
    expected_response = dict(canonical_completed_results=1, nonempty_final=True,
        gui_contains_exact_final=True, real_provider_visible=True, qt_platform="windows",
        speech_feed_calls=1, speech_feed_equals_final=True, chat_workers=1)
    return 0 if (code == 0 and not state["observation_failed"] and saved_match
                 and state.get("response_published") and checks and all(checks.values())
                 and state.get("quit_checks") and all(state["quit_checks"].values())
                 and all(type(response.get(key)) is type(value) and response[key] == value
                         for key, value in expected_response.items())
                 and len(generated) >= 1 and counts["speech_requests"] == len(generated)
                 and counts["playback_starts"] == len(generated)
                 and all(facts[key] is True for key in ("correct_conversation", "correct_character",
                     "correct_store", "readback_connection_closed"))) else 2


if __name__ == "__main__":
    try:
        result = run(sys.argv[1] if len(sys.argv) == 2 else "")
    except Exception:
        sys.stderr.write("Normal GUI trial refused or observation UNKNOWN; do not relaunch.\n")
        result = 2
    raise SystemExit(result)
