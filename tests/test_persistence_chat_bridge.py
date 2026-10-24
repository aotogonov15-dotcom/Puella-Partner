"""Exact UI/final Speech bridge with real owners and synthetic providers/TTS."""

from dataclasses import replace
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from time import monotonic

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from shiboken6 import isValid

from app.models.chat_execution import ResponseCompleteness as C
from app.models.chat_timing import ChatTimingMetrics
from app.models.conversation import ConversationId, TurnState
from app.models.conversation_create import CreateConversationCommand
from app.models.persistence import LogicalOutcome
from app.services.assistant_speech_pipeline import AssistantSpeechPipeline, SpeechInteractionStatus, VoiceSnapshot
from app.services.openai_chat_service import OpenAIChatResult
from app.services.persistence_chat_bridge import PersistenceChatBridge
from app.widgets.chat_panel import ChatPanel

from test_input_admission import AdmissionStore, environment, send, select
from test_persistence_chat_execution import Provider, sqlite_store
from test_assistant_speech_pipeline import FakePlaybackQueue, FakeTtsService, SENTENCES, committed_voice


TEXT = SENTENCES[0]


@pytest.fixture
def rig(qapp):
    made = []

    def make(store=None, *, speech=True, provider=None, automatic=False):
        env = environment(store, provider=provider or Provider(OpenAIChatResult(TEXT, ChatTimingMetrics(), C.COMPLETE)))
        if speech:
            env.activation = committed_voice(env.coordinator, "character")
        env.panel = ChatPanel()
        env.tts, env.queue = FakeTtsService(), FakePlaybackQueue()
        env.speech = AssistantSpeechPipeline(env.tts, env.queue, activation_authorized=env.coordinator.can_start_work)
        env.bridge = PersistenceChatBridge(
            env.input, env.panel, speech=env.speech if speech else None,
            voice_for_request=lambda request: VoiceSnapshot.create(Path("synthetic.wav")),
            automatic_progress=automatic,
        )
        made.append(env)
        return env

    yield make
    for env in made:
        env.bridge._timer.stop()
        env.speech.shutdown()
        env.panel.close()
        # Core -> recipient -> panel creates a deliberate owner cycle. close()
        # only hides QWidget; later off-thread GC can destroy its native UI on
        # that thread. This removes a demonstrated lifetime hazard, without
        # proving it caused the original native abort. Destroy these Qt objects
        # on the event-loop thread, without relying on cyclic GC or pumping
        # unrelated owners' events.
        for native in (env.bridge, env.speech, env.panel, env.tts, env.queue,
                       env.runner, env.coordinator):
            native.deleteLater()
            QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)
            assert not isValid(native)


def progress(env, count=8):
    for _ in range(count):
        env.bridge.advance()


def start(env):
    receipt = send(env)
    env.input.acknowledge(receipt)
    progress(env)
    return receipt.accepted


def finish_provider(env):
    accepted = start(env)
    env.pool.run()
    progress(env)
    return accepted


def finish_speech(env):
    for tid in tuple(env.tts.pending):
        env.tts.succeed(tid)
    while env.queue.enqueued:
        env.queue.start()
        env.queue.finish()
    progress(env)


def test_initial_commit_and_snapshot_gate_all_side_effects(rig):
    env = rig(AdmissionStore(hold_initial=True))
    accepted = start(env)
    assert accepted.execution.worker is None
    assert not env.pool.jobs and not env.provider.calls and not env.tts.requests
    assert env.speech.current_interaction_id is None
    env.store.release_saves()
    progress(env)
    execution = accepted.execution
    assert execution.snapshot is not None and not env.tts.requests
    env.pool.run()
    progress(env)
    assert len(env.provider.calls) == 1 and len(env.tts.requests) == 1
    assert env.panel._messages[-1].text == TEXT


def test_stream_is_provisional_and_final_replaces_it_once(rig):
    env = rig()
    accepted = start(env)
    execution = accepted.execution

    def stream(snapshot, *, on_delta, is_cancelled):
        on_delta("synthetic preview")
        progress(env)
        assert env.panel._messages[-1].provisional
        assert env.panel._messages[-1].text == "synthetic preview"
        assert not env.tts.requests
        on_delta(" extension")
        progress(env)
        return env.provider.result

    env.provider.stream_snapshot_with_metrics = stream
    env.pool.run()
    progress(env)
    assert len(env.panel._messages) == 2
    assert not env.panel._messages[-1].provisional
    assert env.panel._messages[-1].text == TEXT
    assert [r["text"] for r in env.tts.requests] == [TEXT]
    assert env.tts.requests[0]["request_id"] != execution.request.request_id  # Speech request is independent
    assert env.speech.owns_interaction(execution.request.request_id, execution.request)
    assert env.registry.is_authoritative(execution.request)
    finish_speech(env)
    assert execution.retired
    assert execution.worker.stream_preview() == (0, "")


def test_retained_final_survives_terminal_and_delta_notification_loss(rig):
    env = rig(speech=False)
    env.adapter._on_terminal = lambda *args: None
    accepted = start(env)
    execution = accepted.execution
    # Qt listeners are absent; neither terminal callback nor raw signal carries final ownership.
    env.pool.run()
    for _ in range(8):
        env.adapter.advance()
    assert env.core.inspect(execution.ticket).logical_outcome is LogicalOutcome.TERMINAL_COMMITTED
    assert not env.core.inspect(execution.ticket).retired
    final = env.core.final_reply_for(execution.ticket, env.bridge)
    assert final.text == TEXT and TEXT not in repr(final)
    assert env.core.observe().pending_handoffs
    progress(env)
    assert env.panel._messages[-1].text == TEXT
    assert execution.retired


@pytest.mark.parametrize("surface", ["final_ack", "render", "presentation_ack"])
def test_return_loss_recovers_exact_handoff_without_duplicate_ui_or_speech(rig, monkeypatch, surface):
    env = rig(speech=False)
    accepted = start(env)
    target, name = {
        "final_ack": (env.core, "acknowledge_final_reply"),
        "render": (env.panel, "apply_bridge_presentation"),
        "presentation_ack": (env.adapter, "acknowledge_presentation"),
    }[surface]
    original = getattr(target, name)
    lost = []

    def once(*args, **kwargs):
        result = original(*args, **kwargs)
        if not lost:
            lost.append(True)
            raise RuntimeError("synthetic caller return loss")
        return result

    monkeypatch.setattr(target, name, once)
    env.pool.run()
    with pytest.raises(RuntimeError):
        env.bridge.advance()
    progress(env)
    assert accepted.execution.retired
    assert len(env.panel._messages) == 2 and env.panel._messages[-1].text == TEXT
    assert env.bridge._records == {}


@pytest.mark.parametrize("surface", ["begin_interaction", "feed_delta", "finish_interaction"])
def test_speech_return_loss_never_replays_text_or_changes_winner(rig, monkeypatch, surface):
    env = rig()
    original = getattr(env.speech, surface)
    calls = []

    def lost(*args, **kwargs):
        calls.append(True)
        original(*args, **kwargs)
        raise RuntimeError("synthetic speech return loss")

    monkeypatch.setattr(env.speech, surface, lost)
    accepted = finish_provider(env)
    progress(env)
    assert calls == [True]
    assert len(env.tts.requests) <= 1
    assert env.core.inspect(accepted.execution.ticket).semantic.state is TurnState.SUCCEEDED
    assert env.panel._messages[-1].text == TEXT
    assert accepted.execution.retired
    observation=env.bridge.speech_delivery_observation
    assert observation.attempt==1 and observation.exception_observed
    assert observation.stage=={'begin_interaction':'begin_call','feed_delta':'feed_call',
                               'finish_interaction':'finish_call'}[surface]
    assert not observation.finish_returned


@pytest.mark.parametrize('reason', ['speech', 'resolver', 'not_live', 'voice', 'begin', 'voice_error'])
def test_body_free_delivery_diagnostic_distinguishes_safe_no_feed_without_retry(rig, monkeypatch, reason):
    env=rig()
    if reason=='speech':
        env.bridge.speech=None
    elif reason=='resolver':
        env.bridge._voice=None
    elif reason=='not_live':
        monkeypatch.setattr(env.bridge,'_live',lambda execution:False)
    elif reason=='voice':
        env.bridge._voice=lambda request:None
    elif reason=='begin':
        monkeypatch.setattr(env.speech,'begin_interaction',lambda *args,**kwargs:False)
    else:
        def fail(request):
            raise RuntimeError('synthetic private error must not escape into observations')
        env.bridge._voice=fail
    accepted=finish_provider(env)
    observation=env.bridge.speech_delivery_observation
    progress(env,20)
    assert env.bridge.speech_delivery_observation is observation  # observation never re-drives delivery
    assert observation.attempt==1 and not observation.text_only
    assert observation.stage==dict(speech='speech_unavailable',resolver='voice_resolver_unavailable',
        not_live='not_live_before_voice',voice='voice_unavailable',begin='begin_unowned',
        voice_error='voice_call')[reason]
    assert observation.exception_observed==(reason=='voice_error')
    assert observation.begin_returned is (False if reason=='begin' else None)
    assert observation.begin_owned is (False if reason=='begin' else None)
    assert not observation.feed_returned and not observation.finish_returned
    assert not env.tts.requests and accepted.execution.retired
    assert env.core.inspect(accepted.execution.ticket).semantic.state is TurnState.SUCCEEDED
    assert env.panel._messages[-1].text==TEXT
    assert TEXT not in repr(observation) and 'synthetic private' not in repr(observation)
    with pytest.raises(AttributeError):
        observation.stage='finish_returned'  # immutable diagnostics, no ownership mutation


@pytest.mark.parametrize("stop", ["cancel", "switch", "shutdown"])
def test_stop_during_initial_wait_has_no_worker_speech_or_provider(rig, stop):
    env = rig(AdmissionStore(hold_initial=True))
    accepted = start(env)
    if stop == "cancel":
        env.bridge.cancel(accepted)
    elif stop == "switch":
        env.bridge.selection_changed()
        select(env, ConversationId("b" * 32))
    else:
        env.bridge.begin_shutdown()
    env.store.release_saves()
    progress(env)
    assert not env.pool.jobs and not env.provider.calls and not env.tts.requests
    expected = TurnState.INTERRUPTED if stop == "shutdown" else TurnState.CANCELLED
    assert env.core.inspect(accepted.execution.ticket).semantic.state is expected


@pytest.mark.parametrize("stop", ["cancel", "switch", "shutdown"])
def test_late_final_after_stop_cannot_replace_terminal_or_play(rig, stop):
    env = rig()
    accepted = start(env)

    def stream(snapshot, *, on_delta, is_cancelled):
        on_delta("provisional")
        env.bridge.advance()
        if stop == "cancel":
            env.bridge.cancel(accepted)
        elif stop == "switch":
            env.bridge.selection_changed()
            select(env, ConversationId("b" * 32))
        else:
            env.bridge.begin_shutdown()
        return env.provider.result

    env.provider.stream_snapshot_with_metrics = stream
    env.pool.run()
    progress(env)
    decision = env.core.inspect(accepted.execution.ticket).semantic
    assert decision.state is (TurnState.INTERRUPTED if stop == "shutdown" else TurnState.CANCELLED)
    assert env.core.final_reply_for(accepted.execution.ticket, env.bridge) is None
    assert not env.tts.requests
    if stop in ("switch", "shutdown"):
        assert not env.panel._messages
    else:
        assert env.panel._messages[-1].text == "provisional"


@pytest.mark.parametrize("boundary", ["render", "voice", "begin", "feed"])
def test_switch_reentry_at_final_delivery_cannot_start_or_finish_stale_speech(rig, monkeypatch, boundary):
    env = rig()
    accepted = start(env)
    switched = []

    def switch():
        if not switched:
            switched.append(True)
            env.bridge.selection_changed()
            select(env, ConversationId("b" * 32))

    if boundary == "voice":
        env.bridge._voice = lambda request: (switch() or VoiceSnapshot.create("synthetic.wav"))
    else:
        target, name = {
            "render": (env.panel, "apply_bridge_presentation"),
            "begin": (env.speech, "begin_interaction"),
            "feed": (env.speech, "feed_delta"),
        }[boundary]
        original = getattr(target, name)

        def reenter(*args, **kwargs):
            switch()
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, reenter)
    env.pool.run()
    progress(env)
    assert env.core.inspect(accepted.execution.ticket).semantic.state is TurnState.SUCCEEDED
    assert not env.tts.requests and not env.panel._messages
    assert accepted.execution.retired


def test_speech_failure_preserves_saved_success_and_exact_request_lifetime(rig):
    env = rig()
    accepted = finish_provider(env)
    assert not accepted.execution.retired
    env.tts.fail(env.tts.pending[0])
    progress(env)
    assert env.core.inspect(accepted.execution.ticket).semantic.state is TurnState.SUCCEEDED
    assert accepted.execution.retired
    assert env.panel._messages[-1].text == TEXT


def test_switch_with_active_speech_cleans_late_tts_without_old_playback(rig):
    env = rig()
    accepted = finish_provider(env)
    tid = env.tts.pending[0]
    env.bridge.selection_changed()
    select(env, ConversationId("b" * 32))
    progress(env)
    env.tts.succeed(tid)
    progress(env)
    assert not env.queue.enqueued
    assert env.tts.discarded == [(tid, env.tts.identities[tid].reservation_key)]
    assert accepted.execution.retired


def test_final_and_recipient_copies_are_not_acknowledgement(rig):
    env = rig(speech=False)
    accepted = start(env)
    env.pool.run()
    ticket = accepted.execution.ticket
    final = env.core.final_reply_for(ticket, env.bridge)
    with pytest.raises(ValueError):
        env.core.acknowledge_final_reply(ticket, env.bridge, replace(final))
    with pytest.raises(ValueError):
        env.core.acknowledge_final_reply(ticket, object(), final)
    with pytest.raises(ValueError):
        env.core.acknowledge_final_reply(ticket, env.bridge, replace(final, receipt=replace(final.receipt)))
    progress(env)


def test_success_presented_before_terminal_save_completes_without_new_execution(rig):
    env = rig(AdmissionStore(hold_terminal=True), speech=False)
    accepted = finish_provider(env)
    assert env.panel._messages[-1].text == TEXT
    assert not accepted.execution.retired
    assert env.core.inspect(accepted.execution.ticket).semantic.state is TurnState.SUCCEEDED
    env.store.release_saves()
    progress(env)
    assert accepted.execution.retired and len(env.provider.calls) == 1


def test_real_sqlite_final_handoff_and_context_retirement(sqlite_store, rig):
    env = rig(sqlite_store, speech=False)
    receipt = send(env)
    env.input.acknowledge(receipt)
    deadline = monotonic() + 5
    while not env.pool.jobs and monotonic() < deadline:
        env.bridge.advance()
        Event().wait(.001)
    env.pool.run()
    while not receipt.accepted.execution.retired and monotonic() < deadline:
        env.bridge.advance()
        Event().wait(.001)
    assert receipt.accepted.execution.retired
    assert env.panel._messages[-1].text == TEXT
    assert env.core.inspect(receipt.accepted.execution.ticket).logical_outcome is LogicalOutcome.TERMINAL_COMMITTED


def test_timer_recovers_final_without_any_notification(qapp, rig):
    env = rig(speech=False, automatic=True)
    accepted = start(env)
    env.pool.run()
    deadline = monotonic() + 3
    while not accepted.execution.retired and monotonic() < deadline:
        qapp.processEvents()
        Event().wait(.001)
    assert accepted.execution.retired
    assert env.panel._messages[-1].text == TEXT


def test_bridge_observation_is_read_only_and_not_global_safe_exit(rig, monkeypatch):
    env = rig(AdmissionStore(hold_initial=True), speech=False)
    accepted = start(env)
    env.bridge.begin_shutdown()
    before = env.bridge.observe()
    monkeypatch.setattr(env.bridge, "advance", lambda: pytest.fail("observation advanced"))
    assert env.bridge.observe() == before and not before.settled
    assert not env.adapter.observe_shutdown().settled
    assert accepted.execution.worker is None


def test_event_loop_thread_restriction(rig):
    env = rig(speech=False)
    errors = []

    def wrong_thread():
        try:
            env.bridge.advance()
        except RuntimeError as exc:
            errors.append(type(exc))

    thread = Thread(target=wrong_thread)
    thread.start()
    thread.join(2)
    assert errors == [RuntimeError]


@pytest.mark.parametrize("phase", ["pending_tts", "queued", "playing"])
@pytest.mark.parametrize("stop", ["cancel", "switch", "shutdown"])
def test_stop_after_success_fences_each_speech_phase_preserving_winner(rig, phase, stop):
    env = rig()
    accepted = finish_provider(env)
    tid = env.tts.pending[0]
    if phase != "pending_tts":
        env.tts.succeed(tid)
        if phase == "playing":
            env.queue.start()
    if stop == "cancel":
        env.bridge.cancel(accepted)
    elif stop == "switch":
        env.bridge.selection_changed()
        select(env, ConversationId("b" * 32))
    else:
        env.bridge.begin_shutdown()
    progress(env)
    assert env.core.inspect(accepted.execution.ticket).semantic.state is TurnState.SUCCEEDED
    assert not env.queue.enqueued and not env.tts.pending
    assert accepted.execution.retired


def test_cleanup_failure_is_retained_and_redriven_without_duplicate_tts(rig, monkeypatch):
    env = rig()
    accepted = finish_provider(env)
    original = env.tts.cancel_pending
    calls = []

    def fail_once(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("synthetic cleanup failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(env.tts, "cancel_pending", fail_once)
    try:
        env.bridge.cancel(accepted)
    except Exception:
        pass  # canonical pipeline retains cancellation, not a successful cleanup
    assert env.speech.has_pending_cancellations
    assert not env.speech.is_quiescent()
    progress(env)
    assert not env.speech.has_pending_cancellations
    env.speech.close_admission()
    assert env.speech.is_quiescent()
    assert len(env.tts.requests) == 1 and accepted.execution.retired


def test_final_claim_return_loss_still_delivers_canonical_body(rig, monkeypatch):
    env = rig(speech=False)
    original = env.core.complete_final
    calls = []

    def lose(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(result)
        raise RuntimeError("synthetic final claim return loss")

    monkeypatch.setattr(env.core, "complete_final", lose)
    accepted = finish_provider(env)
    assert env.panel._messages[-1].text == TEXT
    assert env.core.inspect(accepted.execution.ticket).semantic is calls[0]
    assert accepted.execution.retired


@pytest.mark.parametrize("completeness", [C.INCOMPLETE, C.INVALID, C.EMPTY, C.UNVERIFIED])
def test_unaccepted_provider_final_is_never_speech_or_success_ui(rig, completeness):
    env = rig(provider=Provider(OpenAIChatResult(TEXT, ChatTimingMetrics(), completeness)))
    accepted = finish_provider(env)
    assert env.core.inspect(accepted.execution.ticket).semantic.state is TurnState.FAILED
    assert env.core.final_reply_for(accepted.execution.ticket, env.bridge) is None
    assert not env.tts.requests
    assert env.panel._messages[-1].text == "synthetic delta"
    assert env.panel._messages[-1].outcome == "FAILED"


def test_render_reentry_progress_cannot_duplicate_final_or_speech(rig, monkeypatch):
    env = rig()
    original = env.panel._render_history
    calls = []

    def reenter():
        calls.append(True)
        env.bridge.advance()
        original()

    monkeypatch.setattr(env.panel, "_render_history", reenter)
    accepted = finish_provider(env)
    finish_speech(env)
    assert calls and len(env.panel._messages) == 2
    assert len(env.tts.requests) == 1 and accepted.execution.retired


def test_new_selection_speech_survives_old_cleanup_reentry(rig, monkeypatch):
    env = rig()
    old = finish_provider(env)
    original = env.tts.cancel_pending
    nested = []

    def cancel_and_switch(*args, **kwargs):
        if not nested:
            select(env)  # same Conversation reopened: different exact selection/fence
            receipt = send(env, "synthetic second input")
            nested.append(receipt.accepted)
            env.input.acknowledge(receipt)
            progress(env)
            env.pool.run()
            progress(env)
        return original(*args, **kwargs)

    monkeypatch.setattr(env.tts, "cancel_pending", cancel_and_switch)
    env.bridge.selection_changed()
    progress(env)
    assert old.execution.retired
    new = nested[0]
    assert env.speech.owns_interaction(new.request.request_id, new.request)
    assert env.speech.interaction_status(new.request.request_id) is SpeechInteractionStatus.ACTIVE
    assert len(env.tts.pending) == 1
    assert env.panel._messages[0].text == "synthetic second input"


def test_inner_speech_start_guard_reentry_rechecks_conversation_fence(rig, monkeypatch):
    env = rig()
    accepted = start(env)
    admission_type = type(accepted.request.admission)
    original = admission_type._scoped_start_guard
    registry_commit = env.registry.commit_if_authoritative
    inside = []
    revoked = []

    def mark(*args, **kwargs):
        inside.append(True)
        try:
            return registry_commit(*args, **kwargs)
        finally:
            inside.pop()

    @contextmanager
    def guard(admission, *args, **kwargs):
        with original(admission, *args, **kwargs) as admitted:
            if admission is accepted.request.admission and inside and not revoked:
                revoked.append(True)
                env.binding.cancel(accepted.binding)
            yield admitted

    monkeypatch.setattr(env.registry, "commit_if_authoritative", mark)
    monkeypatch.setattr(admission_type, "_scoped_start_guard", guard)
    env.pool.run()
    progress(env)
    assert revoked and not env.tts.requests
    assert env.speech.current_interaction_id is None
    assert env.core.inspect(accepted.execution.ticket).semantic.state is TurnState.SUCCEEDED


def test_queued_tts_context_carries_exact_request_and_fence_veto(rig, monkeypatch):
    env = rig()
    original = env.tts.generate
    contexts = []

    def generate(*args, **kwargs):
        contexts.append(kwargs["activation_context"])
        return original(*args, **kwargs)

    monkeypatch.setattr(env.tts, "generate", generate)
    accepted = finish_provider(env)
    context = contexts[0]
    assert context.chat_request is accepted.request and context.is_open
    env.binding.cancel(accepted.binding)
    assert not context.is_open and not context.try_commit("queued-generation")
    progress(env)
    assert not env.queue.enqueued


def test_two_sqlite_conversations_do_not_receive_delayed_old_text(sqlite_store, rig):
    env = rig(sqlite_store, speech=False)
    cid = ConversationId("b" * 32)
    sqlite_store.create_conversation(CreateConversationCommand(sqlite_store.store_id, cid, "character", 100)).future.result(5)

    def turn(text):
        env.provider.result = OpenAIChatResult(text, ChatTimingMetrics(), C.COMPLETE)
        receipt = send(env)
        env.input.acknowledge(receipt)
        deadline = monotonic() + 5
        while not env.pool.jobs and monotonic() < deadline:
            env.bridge.advance()
            Event().wait(.001)
        env.pool.run()
        while not receipt.accepted.execution.retired and monotonic() < deadline:
            env.bridge.advance()
            Event().wait(.001)
        assert receipt.accepted.execution.retired
        return receipt.accepted.execution

    old = turn("synthetic first final")
    env.bridge.selection_changed()
    select(env, cid)
    new = turn("synthetic second final")
    old.worker.signals.raw_delta_ready.emit(old.request.request_id, "synthetic delayed delta")
    old.worker.signals.reply_ready.emit(old.request.request_id, "synthetic delayed final", ChatTimingMetrics())
    progress(env)
    assert new.conversation.conversation_id == cid
    assert env.panel._messages[-1].text == "synthetic second final"
    assert len(env.panel._messages) == 2


def test_missing_ui_ack_retains_final_and_does_not_start_speech(rig, monkeypatch):
    env = rig()
    accepted = start(env)
    original = env.panel.apply_bridge_presentation
    attempts = []

    def unreceived(*args):
        attempts.append(True)
        if len(attempts) == 1:
            return False
        return original(*args)

    monkeypatch.setattr(env.panel, "apply_bridge_presentation", unreceived)
    env.pool.run()
    env.bridge.advance()
    assert not accepted.execution.presentation_completed and not env.tts.requests
    assert env.bridge._records[accepted.execution].final.text == TEXT
    progress(env)
    assert env.panel._messages[-1].text == TEXT and len(env.tts.requests) == 1


def test_input_stop_callback_observes_old_speech_already_fenced(rig, monkeypatch):
    env = rig()
    accepted = finish_provider(env)
    original = env.adapter.cancel
    observed = []

    def stop(*args, **kwargs):
        observed.append(env.speech.interaction_status(accepted.request.request_id))
        env.bridge.advance()
        return original(*args, **kwargs)

    monkeypatch.setattr(env.adapter, "cancel", stop)
    env.bridge.cancel(accepted)
    progress(env)
    assert observed and all(s is SpeechInteractionStatus.CANCELLED for s in observed)
    assert not env.queue.enqueued


def test_absent_speech_observation_does_not_release_exact_request(rig, monkeypatch):
    env = rig()
    accepted = finish_provider(env)
    original = env.speech.interaction_status
    monkeypatch.setattr(env.speech, "interaction_status", lambda iid: None)
    progress(env)
    assert not accepted.execution.presentation_completed
    assert env.registry.is_authoritative(accepted.request)
    monkeypatch.setattr(env.speech, "interaction_status", original)
    finish_speech(env)
    assert accepted.execution.retired
