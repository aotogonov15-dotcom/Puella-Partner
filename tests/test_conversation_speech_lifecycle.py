"""会話切替で Chat 回収後も残る exact Speech を停止・回収する。"""

from contextlib import contextmanager

import pytest

from app.main_window import MainWindow
from app.models.chat_timing import ChatTimingMetrics
from app.services.assistant_speech_pipeline import (
    AssistantSpeechPipeline, SpeechChunkStatus, SpeechInteractionStatus, VoiceSnapshot,
)
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.app_close_coordinator import AppCloseCoordinator, AppCloseState
from app.services.conversation_binding import ConversationLoadState

from test_a15_owner_cleanup import DelayedReleaseQueue
from test_app_close_coordinator import (
    FakeOwner, FakeTtsService as CloseTts, ManualScheduler, RecordingApplication,
)
from test_assistant_speech_pipeline import (
    FakePlaybackQueue, FakeTtsService, SENTENCES, committed_voice,
)
from test_chat_activation_ownership import NeverRunChatService
from test_conversation_binding import A, B, ReadStore
from test_main_window import FakeAudioPlayer
from test_main_window_interaction_ownership import ManualExecutionRunner, submit
from test_e8_product_speech_start import _pending_real_session


@contextmanager
def speech_window(*, public_composition=False, player=None, queue=None, activation=None,
                  coordinator=None, ahead_chunks=2):
    coordinator = coordinator or CharacterActivationCoordinator()
    activation = activation or committed_voice(coordinator, "character")
    runner, store, tts = ManualExecutionRunner(), ReadStore(), FakeTtsService()
    player = player or FakeAudioPlayer()
    window = MainWindow(
        chat_service=NeverRunChatService(), thread_pool=runner,
        activation_coordinator=coordinator, chat_activation=activation,
        conversation_store=store,
        **({"tts_service": tts, "audio_player": player} if public_composition else {}),
    )
    queue = window.audio_playback_queue if public_composition else queue or FakePlaybackQueue()
    if not public_composition:
        window._speech_pipeline = AssistantSpeechPipeline(
            tts, queue, activation_authorized=window._speech_activation_authorized,
            ahead_chunks=ahead_chunks,
        )
    try:
        window.open_conversation(A, character_id=activation.plan.character_id)
        store.complete(character_id=activation.plan.character_id)
        window._advance_conversation_binding()
        yield window, runner, store, tts, queue, player
    finally:
        window.speech_pipeline.shutdown()
        if public_composition:
            queue.shutdown()
        window._conversation_load_timer.stop()
        window.authorize_final_close()
        window.close()


def reply(window, runner, *, retire_chat=True, text=SENTENCES[0]):
    worker = submit(window, "synthetic speech lifecycle input")
    worker.signals.raw_delta_ready.emit(worker.interaction_id, text)
    worker.signals.reply_ready.emit(worker.interaction_id, text, ChatTimingMetrics())
    if retire_chat:
        worker.signals.finished.emit(worker.interaction_id)
        runner.complete(worker)
        assert worker.interaction_id not in window._chat_records
    return worker


@pytest.mark.parametrize("retire_chat", [False, True])
@pytest.mark.parametrize("speech_phase", ["pending_tts", "queued_playback", "playing"])
def test_switch_cancels_speech_across_chat_retirement(qapp, retire_chat, speech_phase):
    # Astra の最初の3再現ケースと、Chat record 回収前の対照を固定する。
    with speech_window() as (window, runner, _store, tts, queue, _player):
        activation = window.chat_activation
        worker = reply(window, runner, retire_chat=retire_chat)
        iid = worker.interaction_id
        assert window.speech_pipeline.interaction_status(iid) is SpeechInteractionStatus.ACTIVE
        tid = tts.requests[0]["request_id"]
        if speech_phase != "pending_tts":
            tts.succeed(tid)
            assert len(queue.enqueued) == 1
            if speech_phase == "playing":
                queue.start()
        window.open_conversation(B, character_id="character")
        assert window.chat_activation is activation
        assert window.speech_pipeline.interaction_status(iid) is SpeechInteractionStatus.CANCELLED
        assert not queue.enqueued and not tts.pending


@pytest.mark.parametrize("retire_chat", [False, True])
def test_constructor_late_tts_cannot_play_after_switch(qapp, retire_chat):
    # Astra の4件目。実 constructor の Speech/Playback wiring を通す。
    with speech_window(public_composition=True) as (window, runner, _store, tts, _queue, player):
        worker = reply(window, runner, retire_chat=retire_chat)
        tid = tts.requests[0]["request_id"]
        window.open_conversation(B, character_id="character")
        tts.succeed(tid)
        qapp.processEvents()
        assert player.paths == []
        assert window.speech_pipeline.interaction_status(worker.interaction_id) is SpeechInteractionStatus.CANCELLED
        assert tts.discarded == [(tid, tts.identities[tid].reservation_key)]


@pytest.mark.parametrize("retire_chat", [False, True])
@pytest.mark.parametrize("boundary", ["metadata_read", "tts_cancel", "playback_cancel"])
def test_callback_reentry_preserves_new_conversation_speech(qapp, monkeypatch, retire_chat, boundary):
    with speech_window() as (window, runner, store, tts, queue, _player):
        old = reply(window, runner, retire_chat=retire_chat)
        old_tid = tts.requests[0]["request_id"]
        if boundary == "playback_cancel":
            tts.succeed(old_tid)
            queue.start()
        nested = []

        def start_new():
            if nested:
                return
            # The outer switch has already fenced A, including a retained Chat.
            assert window.speech_pipeline.interaction_status(old.interaction_id) is SpeechInteractionStatus.CANCELLED
            nested.append(reply(window, runner))
            if boundary != "playback_cancel":
                tts.succeed(old_tid)
            new_tid = tts.requests[-1]["request_id"]
            tts.succeed(new_tid)
            assert len(queue.enqueued) >= 1

        if boundary == "metadata_read":
            original = store.read_conversation
            def read(cid):
                result = original(cid)
                start_new()
                return result
            monkeypatch.setattr(store, "read_conversation", read)
        elif boundary == "tts_cancel":
            original = tts.cancel_pending
            def cancel(ids):
                start_new()
                return original(ids)
            monkeypatch.setattr(tts, "cancel_pending", cancel)
        else:
            original = queue.cancel_items
            def cancel(ids):
                start_new()
                return original(ids)
            monkeypatch.setattr(queue, "cancel_items", cancel)

        window.open_conversation(B, character_id="character")
        assert len(nested) == 1
        current = nested[0]
        assert window.speech_pipeline.current_interaction_id == current.interaction_id
        assert window.speech_pipeline.interaction_status(current.interaction_id) is SpeechInteractionStatus.ACTIVE
        assert len(queue.enqueued) == 1
        assert not current.is_stop_requested()
        store.complete()
        window._advance_conversation_binding()
        queue.start()
        queue.finish()
        assert window.speech_pipeline.interaction_status(current.interaction_id) is SpeechInteractionStatus.COMPLETED


def test_reentrant_open_cannot_cancel_new_chat_or_speech(qapp, monkeypatch):
    with speech_window() as (window, runner, store, tts, queue, _player):
        old = reply(window, runner)
        original = store.read_conversation
        newer = []
        def read(cid):
            result = original(cid)
            if cid == B:
                newer.append(window.open_conversation(A, character_id="character"))
                newer.append(reply(window, runner))
            return result
        monkeypatch.setattr(store, "read_conversation", read)
        outer = window.open_conversation(B, character_id="character")
        assert outer.state is ConversationLoadState.STALE
        assert window.speech_pipeline.interaction_status(old.interaction_id) is SpeechInteractionStatus.CANCELLED
        assert window.speech_pipeline.interaction_status(newer[1].interaction_id) is SpeechInteractionStatus.ACTIVE
        store.complete(2)
        window._advance_conversation_binding()
        selection = window.conversation_binding.selection
        store.complete(1)
        window._advance_conversation_binding()
        assert window.conversation_binding.selection is selection
        assert selection.conversation.conversation_id == A
        tts.succeed(tts.requests[-1]["request_id"])
        assert len(queue.enqueued) == 1


@pytest.mark.parametrize("failure", ["cancel", "discard"])
def test_cleanup_failure_is_owned_and_redriven_after_load_settles(qapp, monkeypatch, failure):
    with speech_window() as (window, runner, store, tts, queue, _player):
        old = reply(window, runner)
        tid = tts.requests[0]["request_id"]
        attempts = []
        recovered = False
        if failure == "discard":
            tts.pending.remove(tid)
            tts.active_id = tid
        original = tts.cancel_pending if failure == "cancel" else tts.discard_generated_output
        def fail_until_recovered(*args, **kwargs):
            attempts.append(args)
            if not recovered:
                raise RuntimeError("synthetic cleanup handoff failure")
            return original(*args, **kwargs)
        monkeypatch.setattr(tts, "cancel_pending" if failure == "cancel" else "discard_generated_output",
                            fail_until_recovered)
        window.open_conversation(B, character_id="character")
        if failure == "discard":
            tts.succeed(tid)
        store.complete()
        window._advance_conversation_binding()
        pipeline = window.speech_pipeline
        assert pipeline.has_pending_cancellations
        assert pipeline.live_interaction_count == 1
        assert window._conversation_load_timer.isActive()
        assert not queue.enqueued
        recovered = True
        window._conversation_load_timer.timeout.emit()
        assert len(attempts) >= 2
        assert not pipeline.has_pending_cancellations
        assert pipeline.live_interaction_count == 0
        assert pipeline.live_request_index_count == 0
        assert not window._conversation_load_timer.isActive()
        assert pipeline.interaction_status(old.interaction_id) is SpeechInteractionStatus.CANCELLED


def test_old_physical_tts_and_source_release_remain_in_appclose_barrier(qapp):
    queue = DelayedReleaseQueue()
    with speech_window(queue=queue) as (window, runner, store, tts, _queue, _player):
        old = reply(window, runner, text="".join(SENTENCES[:2]))
        first, late = [request["request_id"] for request in tts.requests]
        tts.succeed(first)
        queue.start()
        tts.pending.remove(late)
        tts.active_id = late
        window.open_conversation(B, character_id="character")
        store.complete()
        window._advance_conversation_binding()
        pipeline = window.speech_pipeline
        assert pipeline.live_interaction_count == 1
        assert pipeline.has_pending_cancellations
        app, scheduler, order = RecordingApplication(), ManualScheduler(), []
        close = AppCloseCoordinator(
            app, window, pipeline=pipeline,
            audio_player=FakeOwner("player", "accepts_new_playback", order),
            tts_service=CloseTts(order), schedule_soon=scheduler.schedule_soon,
            schedule_later=scheduler.schedule_later, parent=app,
        )
        close.request_close()
        scheduler.run_all()
        assert app.quit_calls == 0 and "pipeline" in close.blocking_owners
        tts.succeed(late)
        scheduler.run_all()
        assert not pipeline.has_pending_cancellations
        assert pipeline.live_interaction_count == 1 and pipeline.live_playback_index_count == 1
        assert app.quit_calls == 0
        queue.release_current()
        scheduler.run_all()
        assert pipeline.live_interaction_count == 0 and pipeline.live_playback_index_count == 0
        assert pipeline.interaction_status(old.interaction_id) is SpeechInteractionStatus.CANCELLED
        assert close.state is AppCloseState.QUIT_REQUESTED and app.quit_calls == 1


def test_continuous_switches_keep_each_delayed_tts_exact(qapp):
    with speech_window(ahead_chunks=8) as (window, runner, store, tts, queue, _player):
        old = []
        for cid in (B, A, B, A):
            worker = reply(window, runner)
            tid = tts.requests[-1]["request_id"]
            tts.pending.remove(tid)
            tts.active_id = tid
            old.append((worker.interaction_id, tid))
            window.open_conversation(cid, character_id="character")
        current = reply(window, runner)
        current_tid = tts.requests[-1]["request_id"]
        for _iid, tid in reversed(old):
            tts.succeed(tid)
            assert window.speech_pipeline.interaction_status(current.interaction_id) is SpeechInteractionStatus.ACTIVE
            assert not queue.enqueued
        for index in (4, 2, 1, 3):
            store.complete(index)
            window._advance_conversation_binding()
        assert window.conversation_binding.selection.conversation.conversation_id == A
        assert window.speech_pipeline.live_interaction_count == 1
        assert all(window.speech_pipeline.interaction_status(iid) is SpeechInteractionStatus.CANCELLED for iid, _ in old)
        tts.succeed(current_tid)
        assert len(queue.enqueued) == 1


def test_same_character_switch_preserves_exact_session_and_runtime(qapp, tmp_path):
    session_tts, sessions, coordinator, activation, session, gate, result = _pending_real_session(tmp_path)
    session_tts.prepare_succeeded.emit(result)
    assert gate.readiness is not None
    assert coordinator.commit(activation).outcome.value == "committed"
    provenance = (session.character_session_id, session.worker_generation, session.runtime_generation)
    calls = (len(session_tts.preload_calls), len(session_tts.claim_calls), len(session_tts.prepare_calls))
    with speech_window(coordinator=coordinator, activation=activation) as (window, runner, store, tts, _queue, _player):
        for cid in (B, A, B):
            reply(window, runner)
            assert tts.pending
            window.open_conversation(cid, character_id="a")
            store.complete(character_id="a")
            window._advance_conversation_binding()
            assert window.chat_activation is activation and sessions.current_session is session
            assert session.state.value == "active"
            assert provenance == (session.character_session_id, session.worker_generation, session.runtime_generation)
        assert calls == (len(session_tts.preload_calls), len(session_tts.claim_calls), len(session_tts.prepare_calls))
        assert session_tts.retire_calls == []


def test_switch_fences_in_progress_speech_begin(qapp, monkeypatch):
    with speech_window() as (window, _runner, _store, tts, _queue, _player):
        request = window._chat_request_registry.accept(window.chat_activation, request_id="pending-begin")
        original = VoiceSnapshot.create
        def switch_during_settings_copy(reference_audio, settings):
            voice = original(reference_audio, settings)
            window.open_conversation(B, character_id="character")
            return voice
        monkeypatch.setattr(VoiceSnapshot, "create", staticmethod(switch_during_settings_copy))
        try:
            assert not window.speech_pipeline.begin_interaction(
                request.request_id, chat_request=request, reference_audio="synthetic.wav",
            )
            assert window.speech_pipeline.current_interaction_id is None
            assert window.speech_pipeline.live_interaction_count == 0 and tts.requests == []
        finally:
            window._chat_request_registry.release(request)


def test_ready_output_receipt_callback_cannot_revive_old_speech(qapp, monkeypatch):
    with speech_window() as (window, runner, store, tts, queue, _player):
        old = reply(window, runner)
        tid = tts.requests[0]["request_id"]
        pipeline = window.speech_pipeline
        original_enqueue = pipeline._enqueue_ready_in_order
        monkeypatch.setattr(pipeline, "_enqueue_ready_in_order", lambda _interaction: None)
        tts.succeed(tid)
        assert pipeline.chunks_for_interaction(old.interaction_id)[0].status is SpeechChunkStatus.READY
        monkeypatch.setattr(pipeline, "_enqueue_ready_in_order", original_enqueue)
        nested = []
        def receipt(identity):
            assert identity == tts.identities[tid]
            assert pipeline.interaction_status(old.interaction_id) is SpeechInteractionStatus.CANCELLED
            if not nested:
                nested.append(reply(window, runner))
                tts.succeed(tts.requests[-1]["request_id"])
            return None
        monkeypatch.setattr(tts, "output_cleanup_receipt", receipt, raising=False)
        window.open_conversation(B, character_id="character")
        assert len(nested) == 1 and pipeline.interaction_status(nested[0].interaction_id) is SpeechInteractionStatus.ACTIVE
        assert tts.discarded == [(tid, tts.identities[tid].reservation_key)]
        assert len(queue.enqueued) == 1
        store.complete()
        window._advance_conversation_binding()


@pytest.mark.parametrize("retire_chat", [False, True])
@pytest.mark.parametrize("playback_phase", ["queued", "playing"])
def test_constructor_stops_queued_and_playing_audio(qapp, retire_chat, playback_phase):
    with speech_window(public_composition=True) as (window, runner, _store, tts, queue, player):
        worker = reply(window, runner, retire_chat=retire_chat)
        tid = tts.requests[0]["request_id"]
        tts.succeed(tid)
        if playback_phase == "playing":
            qapp.processEvents()
            assert player.current is not None
        else:
            assert player.paths == []
        window.open_conversation(B, character_id="character")
        qapp.processEvents()
        assert player.current is None
        assert len(player.paths) == (1 if playback_phase == "playing" else 0)
        assert window.speech_pipeline.interaction_status(worker.interaction_id) is SpeechInteractionStatus.CANCELLED
        assert window.speech_pipeline.live_playback_index_count == 0
        assert window.speech_pipeline.live_interaction_count == 0


def test_bound_request_release_does_not_lose_speech_stop_owner(qapp):
    with speech_window() as (window, _runner, store, tts, queue, _player):
        pipeline = window.speech_pipeline
        binding = window.accept_conversation_request(window.conversation_binding.selection, request_id="bound-speech")
        assert pipeline.begin_interaction(
            binding.request.request_id, chat_request=binding.request, reference_audio="synthetic.wav",
        )
        pipeline.feed_delta(binding.request.request_id, SENTENCES[0])
        pipeline.finish_interaction(binding.request.request_id, SENTENCES[0])
        tid = tts.requests[0]["request_id"]
        window._chat_request_registry.release(binding.request)
        window._advance_conversation_binding()
        assert window.conversation_binding.observe().live_bindings == 0 and not window._chat_records
        window.open_conversation(B, character_id="character")
        tts.succeed(tid)
        assert binding.conversation.conversation_id == A and binding.fence._revoked
        assert pipeline.interaction_status(binding.request.request_id) is SpeechInteractionStatus.CANCELLED
        assert pipeline.live_interaction_count == 0 and not queue.enqueued
        store.complete()
        window._advance_conversation_binding()


def test_nested_switch_during_cleanup_keeps_new_speech_current(qapp, monkeypatch):
    with speech_window() as (window, runner, store, tts, queue, _player):
        old = reply(window, runner)
        old_tid = tts.requests[0]["request_id"]
        original_cancel = tts.cancel_pending
        nested = []
        def cancel(ids):
            if not nested:
                nested.append(window.open_conversation(A, character_id="character"))
                nested.append(reply(window, runner))
            return original_cancel(ids)
        monkeypatch.setattr(tts, "cancel_pending", cancel)
        outer = window.open_conversation(B, character_id="character")
        assert outer.state is ConversationLoadState.STALE
        tts.succeed(old_tid)
        assert window.speech_pipeline.interaction_status(old.interaction_id) is SpeechInteractionStatus.CANCELLED
        assert window.speech_pipeline.interaction_status(nested[1].interaction_id) is SpeechInteractionStatus.ACTIVE
        assert not queue.enqueued
        store.complete(2)
        store.complete(1)
        window._advance_conversation_binding()
        assert window.conversation_binding.selection.conversation.conversation_id == A
        tts.succeed(tts.requests[-1]["request_id"])
        assert len(queue.enqueued) == 1
