"""製品の反復利用・起動失敗・GCを実event loopの隔離processで観測する。"""

import faulthandler
import gc
import json
import os
from pathlib import Path
import sqlite3
import sys
from dataclasses import replace
from threading import Event, Thread, get_ident
from time import perf_counter

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
faulthandler.enable()


def fake_only_audit(event, args):
    if event == "import" and args[0].split(".")[0] in {
        "openai", "torch", "torchaudio", "torchcodec", "irodori_tts", "silentcipher",
    }:
        raise AssertionError("real backend import prohibited")
    if event.startswith(("socket.connect", "socket.bind", "socket.getaddrinfo", "socket.sendto")):
        raise AssertionError("external networking prohibited")


sys.addaudithook(fake_only_audit)

from PySide6.QtCore import QObject, QThread, QTimer
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from app.main import compose_persistent_application
from app.main_window import MainWindow
from app.models.character_activation import CharacterActivationPlan
from app.models.voice_profile import ResolvedNeutralVoiceProfile, ResolvedVoiceProfile
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services import conversation_store as storage
from app.services.tts_service import TtsService, TtsFakeWorkerLaunch
from app.services.user_settings import SettingsWorker, StartupDestination
from app.services.openai_chat_service import OpenAIChatResult, OpenAIChatService, OpenAIChatServiceCancelled
from app.models.chat_execution import ResponseCompleteness
from app.models.chat_timing import ChatTimingMetrics
from app.models.model_capacity import CAPACITY
from test_audio_player import FakeMediaPlayer
from test_main import make_profile
from test_product_composition import Provider


def run(mode, directory, exit_order="natural", quit_fault="normal", provider_kind="fixture"):
    assert exit_order in ("natural", "storage_first", "source_first")
    assert quit_fault in ("normal", "early_quit")
    assert mode == "journey_resume" or (exit_order == "natural" and quit_fault == "normal")
    journey = mode in ("journey_create", "journey_resume")
    creating = mode in ("repeat", "journey_create", "stop_create")
    stop_mode = mode in ("stop_create", "stop_resume")
    app = QApplication([])
    font_path = Path(os.environ.get("WINDIR", "")) / "Fonts/meiryo.ttc"
    if font_path.is_file():
        font_id = QFontDatabase.addApplicationFont(str(font_path))
        families = QFontDatabase.applicationFontFamilies(font_id)
        if families:
            app.setFont(QFont(families[0], 10))
    directory.mkdir(parents=True, exist_ok=True)
    from app.services import emergency_files
    from synthetic_windows_privacy import privacy_for_root
    emergency_files.WindowsPrivacy = privacy_for_root(directory)
    out = dict(mode=mode, pid=os.getpid(), gui_thread=get_ident(), checkpoints=[], callback_errors=[])
    release, returned = Event(), Event()
    started_workers = []
    real_start = Thread.start
    real_run = SettingsWorker._run

    def settings_run(worker):
        real_run(worker)
        if mode == "settings_return_loss":
            returned.set()
            assert release.wait(15), "isolated return gate not released"

    def settings_start(thread):
        if thread.name != "PuellaUserSettings":
            return real_start(thread)
        started_workers.append(thread)
        if mode == "settings_start_fail":
            raise RuntimeError("synthetic pre-start failure")
        real_start(thread)
        raise RuntimeError("synthetic post-start return loss")

    if mode.startswith("settings_"):
        SettingsWorker._run = settings_run
        Thread.start = settings_start

    real_storage_start = storage._StorageThread.start

    def storage_start(thread):
        if mode == "storage_start_fail":
            raise RuntimeError("synthetic native pre-start failure")
        real_storage_start(thread)
        raise RuntimeError("synthetic native start return loss")

    def hook(stage):
        if mode == "permission" and stage == "after_discovery":
            raise PermissionError(13, "synthetic denied storage")
        if mode == "storage_return_loss" and stage == "after_discovery":
            returned.set()
            assert release.wait(15), "isolated startup gate not released"

    if mode in ("storage_return_loss", "storage_start_fail"):
        storage._StorageThread.start = storage_start

    store = ConversationStore(app_root=directory / "PuellaPartner", _test_hook=hook)
    storage_close_entered, storage_close_release = Event(), Event()
    close_store = store.close

    def gated_store_close():
        # The existing participant's close-job thread owns this call. Hold its
        # entry before SQLite/QThread close, without changing any product state.
        if mode == "journey_resume" and exit_order == "source_first":
            storage_close_entered.set()
            assert storage_close_release.wait(15), "isolated Storage close gate not released"
        return close_store()

    store.close = gated_store_close
    voice = mode in ("repeat", "resume") or journey
    tts_options = TtsFakeWorkerLaunch.contract_tests().tts_options() if voice else {}
    tts = TtsService(output_dir=directory / "wav", parent=app, **tts_options)
    backends = []

    def backend():
        class NativeMedia(FakeMediaPlayer):
            def deleteLater(self):
                self.release_requested = True
                if not self.hold_release:
                    QObject.deleteLater(self)
        native = NativeMedia()
        # Fault injection belongs to the fake media boundary. The real player,
        # Speech, WAV registry and AppClose must retain their physical duties.
        native.hold_release = mode == "journey_resume" and len(backends) in (0, 2)
        native.release_requested = False
        native.setParent(app)
        # Use real AudioPlayer/source/queue ownership with a deterministic media
        # backend. EndOfMedia is scheduled after the actual started notification.
        def end():
            if isValid(native):
                native.mediaStatusChanged.emit(QMediaPlayer.MediaStatus.EndOfMedia)
        native.on_play = lambda: QTimer.singleShot(0, native, end)
        backends.append(native)
        return native

    player = AudioPlayer(media_player_factory=backend, audio_output=QObject(app), parent=app)
    assert provider_kind in ("fixture", "responses")
    provider = OpenAIChatService.offline_fake() if provider_kind == "responses" else Provider()
    wire_calls = []
    if provider_kind == "responses":
        from types import SimpleNamespace
        from app.services.offline_responses import FakeStream
        provider.calls = []
        class Stream(FakeStream):
            def __iter__(self):
                yield SimpleNamespace(type="response.output_text.delta", delta="synthetic provisional only")
        def stream(**kwargs):
            snapshot = provider.calls[-1]
            assert kwargs == dict(model="gpt-5-mini", instructions=snapshot.instructions,
                input=[item for pair in snapshot.historical_pairs for item in (
                    dict(role="user", content=pair.user_text), dict(role="assistant", content=pair.assistant_text))]
                    + [dict(role="user", content=snapshot.current_user_text)],
                reasoning=dict(effort="minimal"), store=False, truncation="disabled", max_output_tokens=CAPACITY.output_reservation)
            wire_calls.append(len(snapshot.historical_pairs))
            result = Stream()
            result.TEXT = provider.result.reply
            return result
        provider._client.stream = stream
    stop_entered, stop_release = Event(), Event()
    stop_callbacks = []
    if mode == "stop_create":
        original_stream = provider.stream_snapshot_with_metrics

        def stop_stream(snapshot, *, on_delta, is_cancelled):
            if not provider.calls:
                provider.calls.append(snapshot)
                stop_callbacks.append(on_delta)
                on_delta("synthetic stop preview")
                stop_entered.set()
                assert stop_release.wait(6), "isolated stop gate not released"
                return provider.result
            return original_stream(snapshot, on_delta=on_delta, is_cancelled=is_cancelled)

        provider.stream_snapshot_with_metrics = stop_stream
    deltas = []
    expected = {"test": [], "second": []}
    if mode == "journey_resume":
        expected["test"] = [(f"synthetic journey test {i}", f"synthetic reply test {i}") for i in range(3)]
    if journey:
        stream = provider.stream_snapshot_with_metrics

        def journey_stream(snapshot, *, on_delta, is_cancelled):
            deltas.append(on_delta)
            if provider_kind == "responses":
                provider.calls.append(snapshot)
            provider.result = OpenAIChatResult(
                f"synthetic reply {snapshot.character_id} {len(snapshot.historical_pairs)}",
                ChatTimingMetrics(), ResponseCompleteness.COMPLETE)
            return stream(snapshot, on_delta=on_delta, is_cancelled=is_cancelled)

        provider.stream_snapshot_with_metrics = journey_stream
    profile = make_profile(voice_enabled=voice)
    catalogue = ((profile, replace(profile, character_id="second", display_name="Synthetic B")), ()) if journey else None
    started_at = perf_counter()
    try:
        window, close, sessions, orchestrator = compose_persistent_application(
            app, profile, persistence_store=store, character_catalogue=catalogue,
            settings_path=directory / "settings.ini", chat_service=provider,
            tts_service=tts, audio_player=player)
        out["factory_returned"] = True
    except Exception as exc:
        # RED diagnosis only: recover the already composed graph without using
        # a product force-exit. The partial constructor must not orphan Storage.
        out.update(factory_returned=False, factory_error=type(exc).__name__)
        window = next(w for w in app.topLevelWidgets() if isinstance(w, MainWindow))
        close = window.product_composition.close
        sessions = window.product_composition.sessions
        orchestrator = window.product_composition.orchestrator
    startup = getattr(window, "persistent_startup", None)
    root = window.product_composition
    if voice:
        reference = directory / "reference.wav"
        reference.write_bytes(b"synthetic fake reference")
        def resolve(profile):
            resolved = ResolvedVoiceProfile(f"fake-{profile.character_id}", 1,
                ResolvedNeutralVoiceProfile(reference.resolve(), {}, {})) if profile.voice is not None and profile.voice.enabled else None
            return CharacterActivationPlan(profile.character_id, profile.display_name,
                profile.build_instructions() if provider_kind == "responses" else
                    f"synthetic instructions {profile.character_id}", resolved, None)
        sessions.resolve_activation = resolve
    window.show()
    out.update(qt_platform=app.platformName(), window_visible=window.isVisible(), provider_kind=provider_kind)
    if provider_kind == "responses":
        assert window.windowTitle().endswith("[Fake / Offline]")
        out["provider_titles"] = [dict(stage="factory", title=window.windowTitle())]
        window.windowTitleChanged.connect(lambda title: out["provider_titles"].append(
            dict(stage="title_changed", title=title)))
    natives = dict(window=window, root=root, tts=tts, player=player,
        close=close, sessions=sessions, orchestrator=orchestrator, storage=store._thread)
    if startup is not None:
        natives["startup"] = startup
    destroyed = []
    for name, native in natives.items():
        native.destroyed.connect(lambda _obj=None, name=name: destroyed.append((name, get_ident())))
    speech = []
    tts.generation_request_accepted.connect(lambda identity: speech.append(identity))
    playback = []
    player.playback_attempt_started.connect(lambda event: playback.append(event.playback_id))
    results = []
    tts.generation_succeeded.connect(results.append)
    speech_interactions = []

    def accepted_speech(_identity):
        speech_interactions.append(window.speech_pipeline.current_interaction_id)
        if mode == "journey_resume" and len(speech) == 2:
            replay_old_callbacks()  # Reenter while B owns an accepted Speech request.

    tts.generation_request_accepted.connect(accepted_speech)
    tts.shutdown_finished.connect(lambda: out.update(
        fake_process_returned=tts._process.state() == tts._process.ProcessState.NotRunning))
    about, quit_attempts = [], []
    pipeline, queue = window.speech_pipeline, window.audio_playback_queue
    delivered_finals = []
    if provider_kind == "responses":
        feed = pipeline.feed_delta
        def feed_final(interaction, text):
            if interaction == pipeline.current_interaction_id:
                assert text == provider.result.reply
                delivered_finals.append(text)
            return feed(interaction, text)
        pipeline.feed_delta = feed_final

    def quit_checks():
        # Product owner evidence at the actual quit boundary, independent of
        # the outer verification Job's later process containment/return.
        return dict(disposed=root.qt_disposed,
            storage_closed=store.observe().physically_closed,
            settings_closed=startup.settings_worker.physically_closed,
            persistence_settled=close._persistence.observe().settled,
            chat_quiet=window.chat_quiescent, pipeline_quiet=pipeline.is_quiescent(),
            queue_quiet=queue.is_quiescent(), tts_quiet=tts.is_quiescent(),
            wav_closed=tts.owned_wav_registry_closed,
            wav_released=not tts.has_owned_wav_registry or not tts.owned_wavs.pending_responsibility_keys,
            wav_deleted=all(not result.output_path.exists() for result in results),
            player_quiet=player.is_quiescent(), activation_retired=orchestrator.shutdown_cleanup_complete,
            sessions_retired=all(s.runtime_retirement_complete for s in journey_sessions),
            natives_disposed=all(not isValid(native) for native in natives.values()))

    real_quit = app.quit

    def checked_quit():
        checks = quit_checks()
        accepted = all(checks.values())
        quit_attempts.append(dict(accepted=accepted, checks=checks))
        assert accepted, "quit attempted before all product obligations settled"
        real_quit()

    app.quit = checked_quit
    app.aboutToQuit.connect(lambda: about.append(quit_checks()))
    normal_request_quit = close._request_persistence_quit
    gc_stop = Event()
    gc_counts = []
    gc_seconds = []

    def collect():
        while not gc_stop.wait(.005):
            before = perf_counter()
            gc_counts.append(gc.collect())
            gc_seconds.append(perf_counter() - before)

    collector = Thread(target=collect, name="IsolatedQtGC")
    stress_gc = provider_kind == "fixture"
    if stress_gc:
        collector.start()
    else:
        # The normal Responses journey verifies user operations and physical
        # return. Keep explicit full GC at its boundaries; the existing fixture
        # journeys separately retain their concurrent full-GC stress contract.
        gc_counts.append(gc.collect())
    stage = "startup"
    sent = 0
    identities = None
    resume_voice_selected = False
    ticks = 0
    held_ticks = 0
    last_tick = perf_counter()
    max_gap = 0
    send_times = []
    journey_sessions = []
    conversations = {}
    release_ticks = 0
    order_ticks = 0
    close_observations = []

    def select_voice(character_id):
        menu = next((action.menu() for action in window.menuBar().actions() if action.text() == "キャラクター"), None)
        assert menu is not None, [action.text() for action in window.menuBar().actions()]
        label = f"{startup.profiles[character_id].display_name} — 音声"
        action = next(action for action in menu.actions() if action.text() == label)
        assert action.isEnabled() and menu.menuAction().isVisible()
        action.trigger()

    def replay_old_callbacks():
        before = window.history_edit.toPlainText(), len(speech), len(playback), window.windowTitle()
        try:
            deltas[0]("synthetic stale Chat callback")
        except OpenAIChatServiceCancelled:
            pass  # The exact old provider callback must reject its retired request.
        else:
            raise AssertionError("old Chat callback was not rejected")
        window.speech_pipeline.feed_delta(speech_interactions[0], "synthetic stale Speech callback")
        tts.generation_succeeded.emit(results[0])
        assert (window.history_edit.toPlainText(), len(speech), len(playback), window.windowTitle()) == before
        out["old_callbacks_fenced"] = out.get("old_callbacks_fenced", 0) + 1

    def assert_source_held():
        assert player.has_pending_release() and not player.is_quiescent()
        assert player.owns_playback_responsibility(playback[-1])
        assert tts.owned_wavs.pending_responsibility_keys
        assert not tts.can_close_owned_wav_registry()
        assert results[-1].output_path.exists()
        assert not root.qt_disposed and isValid(window)

    def held_source_ready():
        return mode == "journey_resume" and sent in (1, 3) and backends[-1].release_requested

    def assert_not_quit():
        assert close.is_closing and not about and not quit_attempts
        assert not root.qt_disposed and isValid(window)

    def release_media():
        native = next(b for b in backends if isValid(b) and b.hold_release and b.release_requested)
        native.hold_release = False
        QObject.deleteLater(native)

    def observe_close():
        observation = close._persistence.observe()
        facts = dict(storage_closed=store.observe().physically_closed,
            close_jobs_pending=observation.pending_close_jobs,
            source_pending=not player.is_quiescent(),
            wav_pending=bool(tts.owned_wavs.pending_responsibility_keys),
            quit_observed=bool(about), disposed=root.qt_disposed)
        close_observations.append(facts)
        return facts

    def inject_early_quit():
        if quit_fault == "early_quit":
            # Deliberate AppClose regression: bypass its final owner barrier.
            # checked_quit must reject it; callback_error restores the method
            # and releases only fake gates for normal product-owned cleanup.
            close._request_persistence_quit = app.quit
            close._request_persistence_quit()
    timer = QTimer(app)
    timer.setInterval(5)

    def tick():
        nonlocal stage, sent, identities, ticks, held_ticks, last_tick, max_gap, resume_voice_selected, release_ticks, order_ticks
        if provider_kind == "responses" and isValid(window):
            title = window.windowTitle()
            assert title.endswith(" [Fake / Offline]") and title.count("[Fake / Offline]") == 1
            assert window.windowHandle().title() == title
            if close.is_closing:
                out["closing_provider_title"] = title
        if startup.page == "title":
            startup.title_screen.enter.click()
        now = perf_counter()
        max_gap = max(max_gap, now - last_tick)
        last_tick = now
        ticks += 1
        if stop_mode and stage.startswith("stop_"):
            p = window.persistence_product
            button = window.chat_panel.stop_button
            if stage == "stop_stream" and stop_entered.is_set() and button.isEnabled():
                accepted = p.admission.current_accepted(window.chat_activation)
                assert accepted is not None and accepted.execution is not None
                window.grab().save(str(directory / "stop-available.png"))
                button.click()
                button.click()
                assert accepted.stop_cause.value == "user_cancelled"
                assert not button.isEnabled() and button.text() == "停止処理中…"
                assert not accepted.execution.retired
                window.grab().save(str(directory / "stop-requested.png"))
                out["stop_before_return"] = True
                stop_release.set()
                stage = "stop_draining"
            elif (stage == "stop_draining" and not p.core.observe().unresolved_logical_tickets
                  and not p.adapter.observe_shutdown().progress_pending):
                with sqlite3.connect(store.storage_location) as db:
                    assert db.execute("SELECT status, assistant_text FROM turns").fetchall() == [("CANCELLED", None)]
                window.message_input.setText("synthetic stop continuation")
                window.send_button.click()
                sent += 1
                try:
                    stop_callbacks[0]("synthetic stale stop delta")
                except OpenAIChatServiceCancelled:
                    out["old_callback_fenced"] = True
                stage = "stop_saving"
            elif (stage == "stop_saving" and len(provider.calls) == sent
                  and not p.core.observe().unresolved_logical_tickets
                  and not p.adapter.observe_shutdown().progress_pending):
                snapshot = provider.calls[-1]
                assert snapshot.conversation_id.value == out["conversation_id"]
                assert len(snapshot.historical_pairs) == (0 if creating else 1)
                assert window.message_input.text() == "" and not button.isEnabled()
                assert "synthetic stale stop delta" not in window.history_edit.toPlainText()
                out["continued_same_conversation"] = True
                out["context_pairs"] = len(snapshot.historical_pairs)
                startup.set_destination(StartupDestination.LAST_CHARACTER_MAIN)
                stage = "settings"
            return
        if mode == "storage_return_loss" and returned.is_set() and not release.is_set():
            out["running_not_falsely_closed"] = QThread.isRunning(store._thread) and not store._physical_closed
            release.set()
        if mode == "settings_return_loss" and returned.is_set() and not release.is_set():
            held_ticks += 1
            if held_ticks == 5:
                out["close_waited_for_settings_return"] = isValid(window) and not root.qt_disposed
                out["gui_ticks_while_held"] = held_ticks
                release.set()
        if stage == "startup":
            if not out["factory_returned"]:
                close.request_close()
                stage = "closing"
            elif mode.startswith("settings_") and startup.error is not None:
                out["visible_start_error"] = startup.page == "error" and startup.panel.isVisible()
                out["sending_disabled"] = not startup.sending_ready and not window.send_button.isEnabled()
                close.request_close()
                stage = "closing"
            elif startup._start_result is not None and mode in ("permission", "storage_return_loss", "storage_start_fail"):
                out["start_ready"] = startup._start_result.ready
                out["failure"] = startup._start_result.failure.value
                out["visible_start_error"] = startup.page == "error" and startup.panel.isVisible()
                out["sending_disabled"] = not startup.sending_ready and not window.send_button.isEnabled()
                close.request_close()
                stage = "closing"
            elif startup.settings is not None and startup._start_result is not None and startup._start_result.ready:
                out["startup_ms"] = (now - started_at) * 1000
                if creating:
                    assert startup.page == "home" and not window.send_button.isEnabled()
                    if journey:
                        select_voice("test")
                    else:
                        startup.select_character(startup.profiles["test"], text_only=False)
                    stage = "selecting"
                else:
                    stage = "ready"
        elif (stage == "selecting" and startup.page == "create_main"
              and startup.panel.buttons and startup.panel.buttons[0].isVisible()
              and startup.panel.buttons[0].width() > 0):
            assert window.conversation_binding.selection is None
            if journey:
                assert creating or sent == 1  # Only A's first visit or B's first visit may create.
            else:
                assert not provider.calls
            window.grab().save(str(directory / "readiness-create.png"))
            startup.panel.buttons[0].click()
            stage = "ready"
        elif stage == "selecting" and startup.sending_ready:
            assert journey and not creating
            stage = "ready"
        elif stage == "ready" and startup.sending_ready:
            if provider_kind == "responses":
                character = window.conversation_binding.selection.conversation.character_id
                assert window.windowTitle() == f"Puella Partner — {startup.profiles[character].display_name} — メインチャット [Fake / Offline]"
                out["provider_titles"].append(dict(stage="ready", character=character, title=window.windowTitle()))
            if stop_mode:
                selection = window.conversation_binding.selection
                out["conversation_id"] = selection.conversation.conversation_id.value
                out["history_only_no_execution"] = not provider.calls and not speech and tts.worker_generation == 0
                assert len(window.chat_panel._messages) == (0 if creating else 4)
                window.message_input.setText("synthetic stop first" if creating else "synthetic stop resumed")
                window.send_button.click()
                sent += 1
                stage = "stop_stream" if creating else "stop_saving"
                return
            if mode in ("resume", "journey_resume") and not resume_voice_selected:
                out["history_only_no_execution"] = not provider.calls and not speech and tts.worker_generation == 0
                assert len(window.chat_panel._messages) == 6
                resume_voice_selected = True
                if journey:
                    select_voice("test")
                else:
                    startup.select_character(startup.profiles["test"], text_only=False)
                return
            if identities is None:
                identities = (window.chat_activation, sessions.current_session, tts.worker_generation)
                out["conversation_id"] = window.conversation_binding.selection.conversation.conversation_id.value
                if journey:
                    cid = window.conversation_binding.selection.conversation.character_id
                    assert cid == ("second" if mode == "journey_resume" and sent == 1 else "test")
                    conversation_id = out["conversation_id"]
                    assert conversations.setdefault(cid, conversation_id) == conversation_id
                    assert len(set(conversations.values())) == len(conversations)
                    session = sessions.current_session
                    assert session.spec.character_id == cid and session.can_accept_speech
                    assert all(session is not previous for previous in journey_sessions)
                    assert all(previous.runtime_retirement_complete for previous in journey_sessions)
                    journey_sessions.append(session)
                    if mode == "journey_resume" and sent:
                        assert tts.worker_generation > out["checkpoints"][-1]["worker"]
                    pairs = expected[cid]
                    assert [m.text for m in window.chat_panel._messages] == [text for pair in pairs for text in pair]
                    # Replay actual old provider/Speech/TTS callback inputs after
                    # a new Character has acquired authority. No owner state is edited.
                    if mode == "journey_resume" and sent == 1:
                        replay_old_callbacks()
                if creating:
                    out["history_only_no_execution"] = not provider.calls and not speech
            assert identities == (window.chat_activation, sessions.current_session, tts.worker_generation)
            target = 3 if creating or journey else 1
            if sent < target:
                before = perf_counter()
                cid = window.conversation_binding.selection.conversation.character_id
                text = (f"synthetic journey {cid} {len(expected[cid])}" if journey
                    else f"synthetic readiness {mode} {sent}")
                window.message_input.setText(text)
                window.send_button.click()
                send_times.append(perf_counter() - before)
                sent += 1
                stage = "sending"
            else:
                startup.set_destination(StartupDestination.LAST_CHARACTER_MAIN)
                stage = "settings"
        elif (stage == "sending" and len(provider.calls) == sent and len(playback) == sent
              and (held_source_ready() or (window.speech_pipeline.live_interaction_count == 0 and player.is_quiescent()))
              and not window.persistence_product.core.observe().unresolved_logical_tickets
              and (held_source_ready() or (not window.persistence_product.adapter.observe_shutdown().progress_pending
                  and not window.persistence_product.adapter.presentation_executions(window.persistence_product.bridge)))):
            snapshot = provider.calls[-1]
            assert snapshot.conversation_id.value == out["conversation_id"]
            if journey:
                cid = snapshot.character_id
                result = results[-1]
                binding = sessions.current_session.neutral_binding
                assert result.accepted_request == speech[-1]
                assert result.runtime_generation == binding.runtime_generation == sessions.current_session.runtime_generation
                assert result.prepared_voice_id == binding.prepared_voice_id
                assert binding.character_session_id == sessions.current_session.character_session_id
                assert snapshot.instructions == (startup.profiles[cid].build_instructions()
                    if provider_kind == "responses" else f"synthetic instructions {cid}")
                assert [(pair.user_text, pair.assistant_text) for pair in snapshot.historical_pairs] == expected[cid]
                expected[cid].append((snapshot.current_user_text, provider.result.reply))
                assert [m.text for m in window.chat_panel._messages] == [text for pair in expected[cid] for text in pair]
            else:
                assert len(snapshot.historical_pairs) == (sent - 1 if creating else 3)
                assert [pair.user_text for pair in snapshot.historical_pairs] == [
                    f"synthetic readiness repeat {index}" for index in range(sent - 1 if creating else 3)]
            assert window.message_input.text() == ""
            assert window.send_button.isEnabled()
            assert len(window.chat_panel._messages) == (len(expected[cid]) * 2 if journey else sent * 2 if creating else 8)
            out["checkpoints"].append(dict(turn=sent, context_pairs=len(provider.calls[-1].historical_pairs),
                messages=len(window.chat_panel._messages), speech=len(speech), playback=len(playback),
                character=snapshot.character_id, conversation=out["conversation_id"],
                session=sessions.current_session.character_session_id, worker=tts.worker_generation,
                runtime=sessions.current_session.runtime_generation))
            if provider_kind == "responses":
                assert "synthetic provisional only" not in window.history_edit.toPlainText()
                window.grab().save(str(directory / f"responses-{mode}-{sent}.png"))
            if mode == "journey_resume" and sent < 3:
                identities = None
                select_voice("second" if sent == 1 else "test")
                stage = "switch_release" if sent == 1 else "selecting"
            elif mode == "journey_resume":
                assert_source_held()
                window.close()
                stage = "close_release"
            else:
                stage = "ready"
        elif stage in ("switch_release", "close_release"):
            assert_source_held()
            release_ticks += 1
            if stage == "close_release":
                assert_not_quit()
                assert not tts.owned_wav_registry_closed
                out["close_waited_for_source"] = True
                facts = observe_close()
                if exit_order == "storage_first":
                    if not facts["storage_closed"] or facts["close_jobs_pending"]:
                        return
                    order_ticks += 1
                    if order_ticks < 5:
                        return
                    out["storage_first_accepted"] = True
                    inject_early_quit()
                elif exit_order == "source_first" and not storage_close_entered.is_set():
                    return
            else:
                assert not startup.sending_ready and not window.send_button.isEnabled()
                out["switch_waited_for_source"] = True
            if release_ticks >= 5:
                out[stage + "_ticks"] = release_ticks
                release_ticks = 0
                release_media()
                stage = ("storage_release" if stage == "close_release" and exit_order == "source_first"
                    else "closing" if stage == "close_release" else "selecting")
        elif stage == "storage_release":
            assert_not_quit()
            facts = observe_close()
            assert storage_close_entered.is_set() and not facts["storage_closed"]
            assert facts["close_jobs_pending"] and not close._persistence.observe().settled
            if (not facts["source_pending"] and not facts["wav_pending"] and pipeline.is_quiescent()
                    and tts.is_quiescent() and all(not result.output_path.exists() for result in results)):
                order_ticks += 1
                if order_ticks == 5:
                    out["source_first_accepted"] = True
                    out["storage_wait_ticks"] = order_ticks
                    inject_early_quit()
                    storage_close_release.set()
                    stage = "closing"
        elif stage == "settings" and not startup._jobs:
            window.grab().save(str(directory / f"readiness-{mode}.png"))
            stage = "closing"
            window.close()  # actual user closeEvent, then the existing AppClose barrier

    timer.timeout.connect(tick)
    timer.start()

    def callback_error(kind, error, traceback):
        # Qt reports slot exceptions without failing app.exec(). Retain the
        # failure, release only fake gates, and request the normal close owner.
        out["callback_errors"].append(kind.__name__)
        sys.__excepthook__(kind, error, traceback)
        timer.stop()
        close._request_persistence_quit = normal_request_quit
        storage_close_release.set()
        stop_release.set()
        for native in backends:
            if isValid(native) and native.hold_release:
                native.hold_release = False
                if native.release_requested:
                    QObject.deleteLater(native)
        close.request_close()

    sys.excepthook = callback_error

    def watchdog():
        print(json.dumps(dict(out, watchdog=stage, blockers=close.blocking_owners,
            gc_collections=len(gc_counts), gc_seconds=sum(gc_seconds), max_gui_tick_gap_ms=max_gap * 1000,
            provider_calls=len(provider.calls), speech_requests=len(speech), playback_starts=len(playback),
            pipeline_quiet=window.speech_pipeline.is_quiescent(), player_quiet=player.is_quiescent(),
            logical=window.persistence_product.core.observe().unresolved_logical_tickets,
            execution=window.persistence_product.adapter.observe_shutdown().progress_pending,
            presentations=len(window.persistence_product.adapter.presentation_executions(window.persistence_product.bridge)))), flush=True)
        os._exit(93)  # isolated diagnosis only

    QTimer.singleShot(18000, app, watchdog)
    out["event_loop_return"] = app.exec()
    timer.stop()
    release.set()
    gc_stop.set()
    if stress_gc:
        collector.join(5)
    else:
        gc_counts.append(gc.collect())
    out.update(qt_disposed=root.qt_disposed, storage_closed=store.observe().physically_closed,
        settings_closed=startup.settings_worker.physically_closed if startup is not None else None,
        workers_returned=all(not t.is_alive() for t in started_workers),
        valid={name: isValid(native) for name, native in natives.items()}, destroyed=destroyed,
        provider_calls=len(provider.calls), speech_requests=len(speech), playback_starts=len(playback),
        gc_collections=len(gc_counts), gc_stress=stress_gc, max_gui_tick_gap_ms=max_gap * 1000,
        submit_call_ms=[value * 1000 for value in send_times], about_to_quit=about,
        quit_attempts=quit_attempts, exit_order=exit_order, close_observations=close_observations,
        wav_pending=list(tts.owned_wavs.pending_responsibility_keys) if tts.has_owned_wav_registry else [],
        wav_registry_closed=tts.owned_wav_registry_closed,
        generated_wavs_deleted=all(not result.output_path.exists() for result in results),
        gc_returned=not collector.is_alive())
    if provider_kind == "responses":
        out["wire_history_pairs"] = wire_calls
        out["final_only_speech_deliveries"] = len(delivered_finals)
    if store.storage_location is not None and store.storage_location.exists():
        with sqlite3.connect(store.storage_location) as db:
            out["turns"] = db.execute("SELECT turn_seq, status FROM turns ORDER BY turn_seq").fetchall()
            out["conversation_count"] = db.execute("SELECT count(*) FROM conversations").fetchone()[0]
            if journey:
                for cid, pairs in expected.items():
                    rows = db.execute("SELECT t.user_text, t.assistant_text, t.status FROM turns t JOIN conversations c USING(conversation_id) WHERE c.character_id=? ORDER BY t.turn_seq", (cid,)).fetchall()
                    assert rows == [(user, reply, "SUCCEEDED") for user, reply in pairs]
                out["histories_isolated"] = True
                out["conversations"] = dict(db.execute("SELECT character_id, conversation_id FROM conversations"))
    print(json.dumps(out), flush=True)


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]), *sys.argv[3:])
