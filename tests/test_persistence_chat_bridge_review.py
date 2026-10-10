"""Astra P1/P2 probes and acceptance/render/physical-ownership regressions."""

from dataclasses import replace
from threading import Event, get_ident
from time import monotonic

import pytest
from PySide6.QtTest import QTest

from app.models.conversation import ConversationId, TurnState
from app.models.persistence import LogicalOutcome, StopCause
from app.services.assistant_speech_pipeline import SpeechInteractionStatus as S
from app.services.input_admission import InputDisposition as D
from app.workers.chat_delivery_executor import QtDeliveryExecutor

from test_input_admission import send, select
from test_persistence_chat_bridge import rig, start, finish_provider, finish_speech, progress, TEXT


def saved_speech(env, phase):
    old = finish_provider(env)
    assert env.core.inspect(old.execution.ticket).logical_outcome is LogicalOutcome.TERMINAL_COMMITTED
    tid = env.tts.pending[0]
    if phase != "pending":
        env.tts.succeed(tid)
        if phase == "playing":
            env.queue.start()
    return old, tid


@pytest.mark.parametrize("phase", ["pending", "queued", "playing"])
def test_review_saved_predecessor_speech_is_superseded(rig, phase):
    env = rig()
    old, tid = saved_speech(env, phase)
    winner = env.core.inspect(old.execution.ticket).semantic
    stored = tuple(env.store.terminal_commands)
    new = send(env, "synthetic successor")
    assert new.disposition is D.ACCEPTED
    assert old.request is not new.accepted.request
    assert old.stop_cause is StopCause.SUPERSEDED and old.binding.fence._revoked
    assert not old.request.conversation_speech_current()
    env.input.acknowledge(new)
    progress(env)
    assert env.speech.interaction_status(old.request.request_id) is S.CANCELLED
    assert not env.queue.enqueued and not env.tts.pending
    assert env.core.inspect(old.execution.ticket).semantic is winner
    assert winner.state is TurnState.SUCCEEDED and tuple(env.store.terminal_commands) == stored
    env.pool.run()
    progress(env)
    assert env.speech.interaction_status(new.accepted.request.request_id) is S.ACTIVE
    assert len(env.tts.requests) == 2
    finish_speech(env)


def test_review_superseded_unpresented_final_cannot_begin_old_speech(rig):
    env = rig()
    old = start(env)
    env.pool.run()
    for _ in range(8):
        env.adapter.advance()
    ticket = old.execution.ticket
    final = env.core.final_reply_for(ticket, env.bridge)
    winner = env.core.inspect(ticket).semantic
    assert final is not None and not env.tts.requests
    assert env.core.inspect(ticket).logical_outcome is LogicalOutcome.TERMINAL_COMMITTED
    new = send(env, "synthetic successor before old presentation")
    env.input.acknowledge(new)
    assert new.disposition is D.ACCEPTED
    progress(env)
    assert not env.tts.requests and old.execution.retired
    assert env.core.final_reply_acknowledged(ticket, env.bridge, final.receipt)
    assert env.core.inspect(ticket).semantic is winner and winner.state is TurnState.SUCCEEDED


@pytest.mark.parametrize("surface,after", [("setPlainText", False), ("setPlainText", True),
                                         ("moveCursor", False), ("moveCursor", True)])
def test_review_native_render_failure_recovers_final_without_early_ack(rig, monkeypatch, surface, after):
    env = rig()
    accepted = start(env)
    original = getattr(env.panel.history_edit, surface)
    calls, acknowledgements = [], []
    ack = env.core.acknowledge_final_reply

    def acknowledge(*args):
        acknowledgements.append(args[2])
        return ack(*args)

    def fail_once(*args):
        calls.append(True)
        if len(calls) == 1:
            if after:
                original(*args)
            raise RuntimeError("synthetic native rendering failure")
        return original(*args)

    monkeypatch.setattr(env.core, "acknowledge_final_reply", acknowledge)
    monkeypatch.setattr(env.panel.history_edit, surface, fail_once)
    env.pool.run()
    with pytest.raises(RuntimeError):
        env.bridge.advance()
    assert env.panel._messages[-1].text == TEXT
    assert env.bridge.observe().pending_render
    assert not accepted.execution.presentation_completed and not env.tts.requests
    retained = env.bridge._records[accepted.execution].final
    assert retained is not None and env.core.final_reply_acknowledged(
        accepted.execution.ticket, env.bridge, retained.receipt)
    progress(env)
    assert TEXT in env.panel.history_edit.toPlainText()
    assert not env.bridge.observe().pending_render
    assert len(env.panel._messages) == 2 and acknowledgements == [retained]
    assert len(env.tts.requests) == 1
    finish_speech(env)
    assert accepted.execution.retired


def test_review_view_clear_failure_recovers_visible_empty_view(rig, monkeypatch):
    env = rig(speech=False)
    finish_provider(env)
    assert TEXT in env.panel.history_edit.toPlainText()
    original = env.panel.history_edit.setPlainText
    calls = []

    def fail_once(text):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("synthetic clear rendering failure")
        return original(text)

    monkeypatch.setattr(env.panel.history_edit, "setPlainText", fail_once)
    with pytest.raises(RuntimeError):
        env.bridge.selection_changed()
    assert env.binding.selection is None and not env.panel._messages
    assert env.bridge.observe().pending_render
    env.bridge.begin_shutdown()
    assert not env.bridge.observe().settled
    progress(env)
    assert env.panel.history_edit.toPlainText() == ""
    assert env.bridge.observe().settled


def test_same_projection_redelivery_retries_dirty_native_render_once(rig, monkeypatch):
    env = rig(speech=False)
    accepted = finish_provider(env)
    projection = env.panel._bridge_messages[accepted.request][0]
    original = env.panel.history_edit.setPlainText
    calls = []

    def fail_once(text):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError("synthetic render failure")
        return original(text)

    monkeypatch.setattr(env.panel.history_edit, "setPlainText", fail_once)
    with pytest.raises(RuntimeError):
        env.panel._render_history()
    assert env.panel.bridge_render_pending
    assert env.panel.apply_bridge_presentation(projection)
    assert env.panel.apply_bridge_presentation(projection)
    assert len(calls) == 2 and len(env.panel._messages) == 2
    assert not env.panel.apply_bridge_presentation(replace(projection, decision=None, text="synthetic late preview"))
    assert TEXT in env.panel.history_edit.toPlainText()


def test_render_callback_cannot_ack_model_before_native_render_finishes(rig, monkeypatch):
    env = rig(speech=False)
    accepted = start(env)
    original = env.panel.history_edit.setPlainText
    observed = []

    def render(text):
        projection = env.panel._bridge_messages[accepted.request][0]
        observed.append(env.panel.apply_bridge_presentation(projection))
        observed.append(env.panel.select_bridge_view(env.selection))
        assert not accepted.execution.presentation_completed
        env.bridge.advance()
        return original(text)

    monkeypatch.setattr(env.panel.history_edit, "setPlainText", render)
    env.pool.run()
    progress(env)
    assert observed == [False, False]
    assert accepted.execution.retired and TEXT in env.panel.history_edit.toPlainText()


def test_switch_after_failed_final_render_rejects_delayed_old_projection(rig, monkeypatch):
    env = rig()
    old = start(env)
    original = env.panel.history_edit.setPlainText
    calls = []

    def fail_once(text):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("synthetic final rendering failure")
        return original(text)

    monkeypatch.setattr(env.panel.history_edit, "setPlainText", fail_once)
    env.pool.run()
    with pytest.raises(RuntimeError):
        env.bridge.advance()
    old_projection = env.panel._bridge_messages[old.request][0]
    env.bridge.selection_changed()
    select(env, ConversationId("b" * 32))
    progress(env)
    old.execution.worker.signals.raw_delta_ready.emit(old.request.request_id, "synthetic old delta")
    progress(env)
    assert not env.panel.apply_bridge_presentation(old_projection)
    assert env.panel.history_edit.toPlainText() == "" and not env.tts.requests
    assert old.execution.retired


@pytest.mark.parametrize("text", ["", " \t\n", "\ud800", "x" * 16385],
                         ids=["empty", "whitespace", "invalid-utf8", "oversize"])
def test_invalid_input_does_not_stop_saved_speech(rig, text):
    env = rig()
    old, _ = saved_speech(env, "playing")
    rejected = send(env, text)
    assert rejected.disposition is D.REJECTED
    progress(env)
    assert not old.binding.fence._revoked
    assert env.speech.interaction_status(old.request.request_id) is S.ACTIVE
    assert len(env.queue.enqueued) == 1
    finish_speech(env)


def test_acceptance_publication_reentry_observes_old_exact_fence(rig, monkeypatch):
    env = rig()
    old, _ = saved_speech(env, "playing")
    winner = env.core.inspect(old.execution.ticket).semantic
    original = env.input._publish
    observed = []

    def publish(*args, **kwargs):
        receipt = original(*args, **kwargs)
        if receipt.disposition is D.ACCEPTED:
            observed.append(old.request.conversation_speech_current())
            env.bridge.advance()
            assert env.speech.interaction_status(old.request.request_id) is S.CANCELLED
            assert env.core.inspect(old.execution.ticket).semantic is winner
        return receipt

    monkeypatch.setattr(env.input, "_publish", publish)
    new = send(env, "synthetic reentrant successor")
    assert observed == [False]
    env.input.acknowledge(new)
    progress(env)
    env.pool.run()
    progress(env)
    assert env.speech.interaction_status(new.accepted.request.request_id) is S.ACTIVE
    assert winner.state is TurnState.SUCCEEDED
    finish_speech(env)


def test_successive_acceptances_and_duplicate_intent_do_not_stop_latest_speech(rig):
    env = rig()
    accepted = [finish_provider(env) for _ in range(3)]
    latest = accepted[-1]
    assert len(env.tts.requests) == 3 and len(env.tts.pending) == 1
    assert len(env.panel._messages) == 6
    for old in accepted[:-1]:
        assert env.speech.interaction_status(old.request.request_id) is S.CANCELLED
        assert env.core.inspect(old.execution.ticket).semantic.state is TurnState.SUCCEEDED
    assert env.input.submit(latest.intent) is latest.intent.receipt
    progress(env)
    assert not latest.binding.fence._revoked
    assert env.speech.interaction_status(latest.request.request_id) is S.ACTIVE
    assert len(env.tts.requests) == 3
    finish_speech(env)


def test_old_active_tts_physical_responsibility_survives_new_speech(rig):
    env = rig()
    old, tid = saved_speech(env, "pending")
    old_identity = env.tts.identities[tid]
    env.tts.pending.remove(tid)  # already physically active; pending cancel cannot retire it
    env.tts.active_id = tid
    new = send(env, "synthetic new Speech with old TTS still active")
    env.input.acknowledge(new)
    progress(env)
    assert old.execution.retired
    assert old_identity in env.speech._physical_tts_requests
    assert not env.speech.is_quiescent()
    env.pool.run()
    progress(env)
    assert env.speech.interaction_status(new.accepted.request.request_id) is S.ACTIVE
    latest_tid = env.tts.pending[0]
    env.tts.succeed(tid)
    progress(env)
    assert old_identity not in env.speech._physical_tts_requests
    assert (tid, old_identity.reservation_key) in env.tts.discarded
    assert env.tts.pending == [latest_tid]
    assert env.speech.interaction_status(new.accepted.request.request_id) is S.ACTIVE
    finish_speech(env)


def test_render_failure_cannot_delay_superseded_speech_cleanup(rig, monkeypatch):
    env = rig()
    old, _ = saved_speech(env, "playing")
    new = send(env, "synthetic successor during unavailable GUI")
    env.input.acknowledge(new)

    def fail(*args):
        raise RuntimeError("synthetic persistent render failure")

    monkeypatch.setattr(env.panel.history_edit, "setPlainText", fail)
    with pytest.raises(RuntimeError):
        env.bridge.advance()
    assert env.speech.interaction_status(old.request.request_id) is S.CANCELLED
    assert not env.queue.enqueued and env.bridge.observe().pending_render


def test_bridge_logical_shutdown_cannot_replace_speech_physical_barrier(rig):
    env = rig()
    old, tid = saved_speech(env, "pending")
    identity = env.tts.identities[tid]
    env.tts.pending.remove(tid)
    env.tts.active_id = tid
    env.bridge.begin_shutdown()
    env.speech.shutdown()
    progress(env)
    assert old.execution.retired and env.bridge.observe().settled
    assert env.adapter.observe_shutdown().settled
    assert identity in env.speech._physical_tts_requests and not env.speech.is_quiescent()
    env.tts.succeed(tid)
    progress(env)
    assert env.speech.is_quiescent()


def test_retired_old_output_cleanup_is_redriven_before_failed_new_render(rig, monkeypatch):
    env = rig()
    old, tid = saved_speech(env, "pending")
    env.tts.pending.remove(tid)
    env.tts.active_id = tid
    new = send(env, "synthetic successor with delayed old output cleanup")
    env.input.acknowledge(new)
    progress(env)
    assert old.execution.retired
    discard = env.tts.discard_generated_output
    monkeypatch.setattr(env.tts, "discard_generated_output", lambda *args, **kwargs: False)
    env.tts.succeed(tid)
    assert env.speech.has_pending_cancellations
    monkeypatch.setattr(env.tts, "discard_generated_output", discard)

    def fail(*args):
        raise RuntimeError("synthetic new render failure")

    monkeypatch.setattr(env.panel.history_edit, "setPlainText", fail)
    env.pool.run()
    with pytest.raises(RuntimeError):
        env.bridge.advance()
    assert (tid, env.tts.identities[tid].reservation_key) in env.tts.discarded
    assert not env.speech.has_pending_cancellations and not env.speech._physical_tts_requests
    assert not new.accepted.execution.presentation_completed


def test_ack_and_ack_observation_return_loss_preserve_canonical_final(rig, monkeypatch):
    env = rig(speech=False)
    accepted = start(env)
    ack = env.core.acknowledge_final_reply
    observe = env.core.final_reply_acknowledged
    lost = []

    def lose_ack(*args):
        ack(*args)
        raise RuntimeError("synthetic ack return loss")

    def lose_observation(*args):
        if not lost:
            lost.append(True)
            raise RuntimeError("synthetic ack observation unavailable")
        return observe(*args)

    monkeypatch.setattr(env.core, "acknowledge_final_reply", lose_ack)
    monkeypatch.setattr(env.core, "final_reply_acknowledged", lose_observation)
    env.pool.run()
    with pytest.raises(RuntimeError):
        env.bridge.advance()
    retained = env.bridge._records[accepted.execution].final
    assert retained is not None
    monkeypatch.setattr(env.core, "acknowledge_final_reply", ack)
    progress(env)
    assert accepted.execution.retired and len(env.panel._messages) == 2
    assert env.panel._messages[-1].text == retained.text


def test_real_qt_delivery_renders_on_owner_thread_and_drains_before_cleanup(rig, qapp, monkeypatch):
    env = rig(speech=False, automatic=True)
    env.runner._thread_pool = QtDeliveryExecutor()
    preview_sent, release = Event(), Event()
    render_threads, worker_threads = [], []
    original = env.panel.history_edit.setPlainText

    def render(text):
        render_threads.append(get_ident())
        return original(text)

    def provider(snapshot, *, on_delta, is_cancelled):
        worker_threads.append(get_ident())
        on_delta("synthetic asynchronous preview")
        preview_sent.set()
        assert release.wait(5)
        return env.provider.result

    monkeypatch.setattr(env.panel.history_edit, "setPlainText", render)
    env.provider.stream_snapshot_with_metrics = provider
    receipt = send(env)
    env.input.acknowledge(receipt)
    deadline = monotonic() + 5
    try:
        while not preview_sent.is_set() and monotonic() < deadline:
            QTest.qWait(2)
        assert preview_sent.is_set()
        env.bridge.advance()
        assert env.panel._messages[-1].provisional
        assert "synthetic asynchronous preview" in env.panel.history_edit.toPlainText()
        assert not env.adapter.observe_shutdown().settled
    finally:
        release.set()
    while not receipt.accepted.execution.retired and monotonic() < deadline:
        QTest.qWait(2)
    assert receipt.accepted.execution.retired and TEXT in env.panel.history_edit.toPlainText()
    assert worker_threads[0] != get_ident() and set(render_threads) == {get_ident()}
    env.bridge.begin_shutdown()
    while not env.adapter.observe_shutdown().settled and monotonic() < deadline:
        QTest.qWait(2)
    assert env.adapter.observe_shutdown().settled and env.bridge.observe().settled
    # rig destroys native objects on this owning thread after executor duties drain.
