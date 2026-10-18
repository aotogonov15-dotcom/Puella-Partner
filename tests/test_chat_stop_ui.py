"""実停止buttonと既存ownerの接続。実provider/GPU/mediaは使わない。"""

from threading import Event
from dataclasses import replace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent

from app.models.conversation import TurnState
from app.models.persistence import StopCause
from app.services.input_admission import InputDisposition
from app.services.openai_chat_service import OpenAIChatServiceCancelled
from test_product_composition import product, select, send, rows, wait_for, CID, SECOND
from test_persistence_chat_execution import Provider
from test_main_window import make_activated_window, HoldingThreadPool, FakeChatService


@pytest.mark.parametrize("mode", ["unknown_initial", "unknown_terminal", "failed_terminal"])
def test_ui_stop_preserves_unknown_or_failed_storage_without_resend(tmp_path, mode):
    import json
    from pathlib import Path
    import subprocess
    import sys

    result = subprocess.run([sys.executable, str(Path(__file__).with_name("unsaved_data_ux_probe.py")),
                             mode, str(tmp_path / "fault"), "stop_ui"],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)
    (tmp_path / "stdout.log").write_text(result.stdout, encoding="utf-8")
    (tmp_path / "stderr.log").write_text(result.stderr, encoding="utf-8")
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out["stop_ui_contract"] and out["checked"] and out["body_retained"]
    assert not out.get("watchdog") and out["quit_count"] == 0


def gated_provider():
    provider = Provider()
    entered, release = Event(), Event()
    callbacks = []

    def stream(snapshot, *, on_delta, is_cancelled):
        provider.calls.append(snapshot)
        callbacks.append(on_delta)
        on_delta("synthetic preview")
        entered.set()
        assert release.wait(6), "synthetic provider gate not released"
        # Deliberately return a late successful result, despite cancellation.
        return provider.result

    provider.stream_snapshot_with_metrics = stream
    return provider, entered, release, callbacks


def test_oracle_rejects_disconnected_stop_button_and_recovers(product):
    provider, entered, release, _ = gated_provider()
    env = product(provider=provider)
    select(env)
    try:
        accepted = send(env, "synthetic disconnected UI").receipt.accepted
        wait_for(entered.is_set)
        panel = env.window.chat_panel
        wait_for(panel.stop_button.isEnabled)
        panel.stop_requested.disconnect(env.window._on_chat_stop_requested)
        panel.stop_button.click()
        with pytest.raises(AssertionError):
            assert accepted.stop_cause is StopCause.USER_CANCELLED
        assert accepted.stop_cause is None and not accepted.execution.control.is_stop_requested()
        panel.stop_requested.connect(env.window._on_chat_stop_requested)
        panel.stop_button.click()
        assert accepted.stop_cause is StopCause.USER_CANCELLED
    finally:
        release.set()
        wait_for(lambda: accepted.execution.retired)


def test_ui_stream_stop_reentry_late_final_then_continue(product, monkeypatch):
    provider, entered, release, callbacks = gated_provider()
    env = product(provider=provider)
    select(env)
    try:
        first = send(env, "synthetic stopped input").receipt.accepted
        wait_for(entered.is_set)
        button = env.window.chat_panel.stop_button
        wait_for(button.isEnabled)
        seen = []
        cancel = env.p.adapter.cancel

        def reenter(execution, cause):
            seen.append(execution)
            button.click()
            assert not env.window.request_chat_stop()
            return cancel(execution, cause)

        monkeypatch.setattr(env.p.adapter, "cancel", reenter)
        button.click()
        button.click()
        assert first.stop_cause is StopCause.USER_CANCELLED
        assert seen == [first.execution]
        assert not button.isEnabled() and button.text() == "停止処理中…"
        assert not first.execution.retired  # click is not provider return
        release.set()
        wait_for(lambda: first.execution.retired)
        assert rows(env) == [(CID.value, "CANCELLED", "synthetic stopped input", None)]
        second = send(env, "synthetic continuation").receipt.accepted
        with pytest.raises(OpenAIChatServiceCancelled):
            callbacks[0]("stale old delta")
        wait_for(lambda: second.execution is not None and second.execution.retired)
        assert second.binding.selection is first.binding.selection
        assert second.binding.owner_session_id == first.binding.owner_session_id
        assert len(provider.calls) == 2 and provider.calls[1].historical_pairs == ()
        assert rows(env)[1] == (CID.value, "SUCCEEDED", "synthetic continuation", provider.result.reply)
        assert "stale old delta" not in env.window.history_edit.toPlainText()
        wait_for(lambda: not button.isEnabled() and button.text() == "停止")
    finally:
        release.set()


def test_completed_new_request_never_falls_back_to_old_stopping_request(product):
    provider = Provider()
    entered, release = Event(), Event()

    def stream(snapshot, *, on_delta, is_cancelled):
        provider.calls.append(snapshot)
        if len(provider.calls) == 1:
            on_delta("synthetic old preview")
            entered.set()
            assert release.wait(6)
        return provider.result

    provider.stream_snapshot_with_metrics = stream
    env = product(provider=provider)
    progress_frames = []

    def reenter_progress():
        progress_frames.append(env.p.bridge._driving)
        env.p.bridge.advance()

    env.p.bridge.progressed.connect(reenter_progress)
    select(env)
    try:
        first = send(env, "synthetic old pending return").receipt.accepted
        wait_for(entered.is_set)
        wait_for(env.window.chat_panel.stop_button.isEnabled)
        env.window.chat_panel.stop_button.click()
        wait_for(lambda: rows(env) and rows(env)[0][1] == "CANCELLED")
        second = send(env, "synthetic new completed").receipt.accepted
        assert second is not None
        wait_for(lambda: second.execution is not None and second.execution.retired)
        assert not first.execution.retired
        assert env.p.admission.current_accepted(env.window.chat_activation) is None
        env.window._refresh_chat_panel_state()
        assert env.window.chat_panel.stop_button.text() == "停止"
        assert not env.window.chat_panel.stop_button.isEnabled()
        assert progress_frames and all(progress_frames)
    finally:
        release.set()


def test_ui_stop_during_terminal_save_preserves_success_and_draft(product):
    entered, release = Event(), Event()

    def hook(stage):
        if stage == "before_terminal_commit":
            entered.set()
            assert release.wait(6)

    env = product(hook=hook)
    select(env)
    try:
        accepted = send(env, "synthetic saved body").receipt.accepted
        wait_for(entered.is_set)
        wait_for(lambda: env.window.chat_panel.stop_button.isEnabled())
        decision = env.p.core.inspect(accepted.execution.ticket).semantic
        assert decision.state is TurnState.SUCCEEDED
        env.window.message_input.setText("synthetic unsent draft")
        env.window.chat_panel.stop_button.click()
        assert accepted.stop_cause is StopCause.USER_CANCELLED
        assert env.window.message_input.text() == "synthetic unsent draft"
        assert env.p.core.inspect(accepted.execution.ticket).semantic is decision
        release.set()
        wait_for(lambda: accepted.execution.retired)
        assert rows(env) == [(CID.value, "SUCCEEDED", "synthetic saved body", env.provider.result.reply)]
        assert env.window.chat_panel._messages[-1].text == env.provider.result.reply
    finally:
        release.set()


def test_ui_stop_before_initial_commit_keeps_original_target_and_never_enters_provider(product):
    entered, release = Event(), Event()

    def hook(stage):
        if stage == "before_initial_commit":
            entered.set()
            assert release.wait(6)

    env = product(hook=hook)
    select(env)
    try:
        accepted = send(env, "synthetic initial stop").receipt.accepted
        wait_for(entered.is_set)
        wait_for(env.window.chat_panel.stop_button.isEnabled)
        binding = accepted.binding
        env.window.chat_panel.stop_button.click()
        assert accepted.stop_cause is StopCause.USER_CANCELLED and not env.provider.calls
        release.set()
        wait_for(lambda: accepted.execution.retired)
        assert accepted.binding is binding
        assert rows(env) == [(CID.value, "CANCELLED", "synthetic initial stop", None)]
        assert not env.provider.calls
    finally:
        release.set()


def test_ui_stop_never_promotes_unaccepted_draft(product, monkeypatch):
    env = product()
    select(env)
    advance = env.p.admission.advance
    monkeypatch.setattr(env.p.admission, "advance", lambda: None)
    first = send(env, "synthetic held").receipt.accepted
    draft = send(env, "synthetic draft")
    assert draft.receipt.disposition is InputDisposition.DRAFT
    assert first.stop_cause is StopCause.SUPERSEDED
    assert env.p.admission.current_accepted(env.window.chat_activation) is first
    assert not env.window.chat_panel.stop_button.isEnabled()
    env.window.chat_panel.stop_button.click()
    assert draft.receipt.accepted is None and env.p.admission.draft is draft
    assert env.window.message_input.text() == "synthetic draft"
    monkeypatch.setattr(env.p.admission, "advance", advance)
    env.p.bridge.advance()
    assert not env.provider.calls and not rows(env)
    assert env.p.admission.unsaved_owner.retained()[0].accepted is first


@pytest.mark.parametrize("action", ["conversation", "character", "close"])
def test_ui_stop_after_navigation_or_close_cannot_target_old_request(product, action):
    provider, entered, release, _ = gated_provider()
    env = product(provider=provider)
    select(env)
    try:
        accepted = send(env, "synthetic navigation race").receipt.accepted
        wait_for(entered.is_set)
        if action == "conversation":
            env.window.open_conversation(SECOND, character_id="test")
        elif action == "character":
            env.window.activation_coordinator.accept(replace(env.window.chat_activation.plan, character_id="other"))
        else:
            env.close.request_close()
        cause = accepted.stop_cause
        env.window.chat_panel.stop_button.click()
        assert not env.window.request_chat_stop()
        assert accepted.stop_cause is cause
        assert accepted.binding.conversation.conversation_id == CID
    finally:
        release.set()
        wait_for(lambda: accepted.execution.retired)


def test_legacy_stop_button_fences_callback_and_continues(qapp, monkeypatch):
    pool = HoldingThreadPool()
    window = make_activated_window(chat_service=FakeChatService(replies=["synthetic next"]), thread_pool=pool)
    try:
        window.message_input.setText("synthetic first")
        window.send_button.click()
        old = window._current_chat_record()
        button = window.chat_panel.stop_button
        assert button.isEnabled()
        stop = old.worker.request_stop
        calls = []

        def reenter():
            calls.append(True)
            button.click()
            assert window.request_chat_stop()
            return stop()

        monkeypatch.setattr(old.worker, "request_stop", reenter)
        button.click()
        button.click()
        assert calls == [True]
        assert old.worker.is_stop_requested() and old.cancel_reason == "user_cancelled"
        assert button.text() == "停止処理中…" and not button.isEnabled()
        pool.workers[0].run()
        window.message_input.setText("synthetic next")
        window.send_button.click()
        window._on_raw_delta_ready(old.interaction_id, "synthetic stale", old.worker)
        pool.workers[1].run()
        assert "synthetic stale" not in window.history_edit.toPlainText()
        assert not button.isEnabled()
        assert window.persistence_product is None
    finally:
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("persistent", [False, True])
def test_ui_stop_active_tts_keeps_physical_duty_and_success_body(qapp, tmp_path, persistent):
    from types import SimpleNamespace
    from PySide6.QtCore import QObject
    from app.main_window import MainWindow
    from app.models.conversation_create import CreateConversationCommand
    from app.services.audio_player import AudioPlayer
    from app.services.character_activation_coordinator import CharacterActivationCoordinator
    from app.services.conversation_store import ConversationStore
    from test_assistant_speech_pipeline import FakeTtsService, committed_voice, SENTENCES
    from test_main_window import SyncThreadPool, FakeStreamingChatService
    from app.services.openai_chat_service import OpenAIChatResult
    from app.models.chat_execution import ResponseCompleteness
    from app.models.chat_timing import ChatTimingMetrics

    coordinator = CharacterActivationCoordinator()
    activation = committed_voice(coordinator, "test")
    tts = FakeTtsService()
    player = AudioPlayer(audio_output=QObject())
    store = None
    final = SENTENCES[0]
    if persistent:
        store = ConversationStore(app_root=tmp_path / "PuellaPartner")
        assert store.start().result(5).ready
        store.create_conversation(CreateConversationCommand(store.store_id, CID, "test", 100)).future.result(5)
    service = (Provider(OpenAIChatResult(final, ChatTimingMetrics(), ResponseCompleteness.COMPLETE))
               if persistent else FakeStreamingChatService(deltas=[final], reply=final))
    options = {} if persistent else dict(thread_pool=SyncThreadPool())
    window = MainWindow(chat_service=service, tts_service=tts, audio_player=player,
                        activation_coordinator=coordinator, chat_activation=activation,
                        conversation_store=store, persistence_sending=persistent, **options)
    p = window.persistence_product
    try:
        if persistent:
            select(SimpleNamespace(window=window, p=p))
        window.message_input.setText("synthetic audio stop")
        window.send_button.click()
        wait_for(lambda: bool(tts.pending))
        tid = tts.pending.pop(0)
        tts.active_id = tid  # Fake generator entry; cancel_pending cannot reclaim it.
        wait_for(window.chat_panel.stop_button.isEnabled)
        window.chat_panel.stop_button.click()
        assert window.speech_pipeline.has_pending_cancellations
        assert tts.active_id == tid
        assert final in window.history_edit.toPlainText()
        if persistent:
            wait_for(lambda: rows(SimpleNamespace(store=store))[0][1] == "SUCCEEDED")
        window.speech_pipeline.shutdown()
        assert not window.speech_pipeline.is_quiescent()
        tts.succeed(tid)  # Late result is discarded by the original owner.
        wait_for(window.speech_pipeline.is_quiescent)
        assert window.audio_playback_queue.pending == () and window.audio_playback_queue.current is None
        assert final in window.history_edit.toPlainText()
    finally:
        for tid in tuple(tts.pending):
            tts.fail(tid)
        if tts.active_id is not None:
            tts.fail(tts.active_id)
        if p is not None:
            p.bridge.begin_shutdown()
        window.speech_pipeline.shutdown()
        player.shutdown()
        tts.shutdown()
        if p is not None:
            wait_for(lambda: p.adapter.observe_shutdown().settled)
            store.close()
        for native in (window, coordinator, tts, player):
            native.deleteLater()
            QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)
