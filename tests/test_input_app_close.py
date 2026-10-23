"""Input final barrier: exact real owners, synthetic text/provider, Qt/SQLite."""

from dataclasses import replace
from threading import Event, Thread, get_ident
from time import monotonic, sleep
from types import SimpleNamespace
import sqlite3

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QThreadPool, QTimer
from PySide6.QtTest import QTest
from shiboken6 import isValid

from app.models.conversation import ConversationId, TurnState
from app.models.persistence import StopCause
from app.services.app_close_coordinator import AppCloseCoordinator, AppCloseState
from app.services.conversation_store import StoragePhase
from app.services.input_admission import InputAdmissionOwner, InputDisposition as D, InputPhase, InputReason
from app.services.persistence_chat_bridge import PersistenceChatBridge
from app.services.persistence_chat_execution import PreparationPhase
from app.services.persistence_shutdown import PersistenceShutdownParticipant, PersistenceShutdownRegistration
from app.widgets.chat_panel import ChatPanel
from app.workers.chat_delivery_executor import QtDeliveryExecutor

from test_app_close_coordinator import FakeOwner, FakeTtsService, FakeWindow, ManualScheduler, RecordingApplication
from test_input_admission import AdmissionStore, environment, intent, send, advance
from test_persistence_chat_execution import sqlite_store
from test_persistence_chat_bridge import rig, finish_provider


class ClosingAdmissionStore(AdmissionStore):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.close_calls = 0

    def close(self):
        self.close_calls += 1
        super().close()
        self.phase = StoragePhase.CLOSED


@pytest.fixture
def compose(qapp, monkeypatch):
    made = []

    def make(env=None, *, bridge=False, automatic=True):
        own_env = env is None or not hasattr(env, "bridge")
        env = env or environment(ClosingAdmissionStore())
        own_bridge = bridge and not hasattr(env, "bridge")
        if own_bridge:
            env.panel = ChatPanel()
            env.bridge = PersistenceChatBridge(env.input, env.panel, automatic_progress=automatic)
        selected_bridge = env.bridge if bridge else None
        participant = PersistenceShutdownParticipant([
            PersistenceShutdownRegistration(env.core, env.adapter, env.input, selected_bridge)])
        order, scheduler, app = [], ManualScheduler(), RecordingApplication()
        window = FakeWindow(order)
        pipeline = selected_bridge.speech if selected_bridge and selected_bridge.speech else FakeOwner(
            "pipeline", "accepts_new_interactions", order)
        queue, player = (FakeOwner("queue", "accepts_new_items", order),
                         FakeOwner("player", "accepts_new_playback", order))
        tts = FakeTtsService(order)
        coordinator = AppCloseCoordinator(
            app, window, pipeline=pipeline, playback_queue=queue, audio_player=player,
            tts_service=tts, persistence=participant, schedule_soon=scheduler.schedule_soon,
            schedule_later=scheduler.schedule_later, blocked_diagnostic_ms=1234)
        h = SimpleNamespace(env=env, participant=participant, coordinator=coordinator, app=app,
                            window=window, scheduler=scheduler, pipeline=pipeline, player=player,
                            queue=queue, tts=tts)
        natives = [participant, coordinator, app, window, queue, player, tts]
        if pipeline is not getattr(selected_bridge, "speech", None):
            natives.append(pipeline)
        if own_bridge:
            natives.extend([env.bridge, env.panel])
        if own_env:
            natives.extend([env.runner, env.coordinator])
        made.append((h, natives))
        return h

    yield make
    for h, natives in reversed(made):
        h.participant._timer.stop()
        if hasattr(h.env, "bridge") and isValid(h.env.bridge):
            h.env.bridge._timer.stop()
        for job in h.participant._jobs.values():
            if job.thread is not None:
                job.thread.join(5)
                assert not job.thread.is_alive()
        if isValid(h.env.runner):
            h.env.runner.execution_completed.disconnect(h.participant.notify_progress)
        # Deliberate owner cycles must never destroy QWidget on a worker/GC thread.
        for native in natives:
            if isValid(native):
                native.deleteLater()
                QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)
                assert not isValid(native)


def pump(h, predicate=lambda: True, timeout=5):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        h.participant.drive()
        h.scheduler.run_all()
        if predicate():
            return
        QTest.qWait(2)
    raise AssertionError(f"input barrier did not converge: {h.participant.observe()}")


def close(h):
    h.coordinator.request_close()
    h.scheduler.run_all()


def finish(h):
    receipt = send(h.env)
    h.env.input.acknowledge(receipt)
    driver = h.env.bridge if hasattr(h.env, "bridge") else h.env.input
    deadline = monotonic() + 5
    while not h.env.pool.jobs and monotonic() < deadline:
        driver.advance()
        QTest.qWait(1)
        sleep(.001)  # QTest can retain the GIL; let real Storage/observer frames return.
    assert h.env.pool.jobs
    h.env.pool.run()
    while not receipt.accepted.execution.retired and monotonic() < deadline:
        driver.advance()
        QTest.qWait(1)
        sleep(.001)
    assert receipt.accepted.execution.retired
    return receipt


def test_idle_input_and_binding_are_in_final_barrier(compose):
    h = compose()
    close(h)
    pump(h, lambda: h.app.quit_calls == 1)
    assert h.participant.observe().inputs[0].settled
    assert h.participant.observe().bindings[0].settled
    assert h.env.store.close_calls == h.window.close_calls == h.app.quit_calls == 1
    h.coordinator.request_close()
    assert h.app.quit_calls == 1


@pytest.mark.parametrize("kind", ["held", "draft"])
def test_only_unsaved_input_blocks_without_spinning_or_auto_send(compose, kind):
    h = compose()
    first = send(h.env)
    h.env.input.acknowledge(first)
    if kind == "draft":
        draft = send(h.env, "synthetic latest draft")
        assert draft.disposition is D.DRAFT
    close(h)
    pump(h)
    observation = h.participant.observe()
    assert not observation.settled and not h.app.quit_calls
    assert "input.retention" in observation.blockers
    assert not h.participant._timer.isActive()
    assert not h.env.store.initial_commands and not h.env.store.close_calls
    retained = h.env.input.unsaved_owner.retained()
    assert retained[0].submission is first.intent.submission
    assert retained[0].binding is first.accepted.binding
    assert first.accepted.live_terminal is (TurnState.INTERRUPTED if kind == "held" else TurnState.CANCELLED)
    if kind == "draft":
        assert h.env.input.draft is draft.intent
        assert draft.intent.selection is h.env.selection
    h.scheduler.fire_diagnostic()
    h.scheduler.run_all()
    assert h.coordinator.state is AppCloseState.BLOCKED
    assert not h.env.provider.calls and not h.scheduler.soon


def test_input_latch_precedes_every_callback_capable_admission_closer(compose):
    h = compose()
    captured = intent(h.env)
    closer = h.window.close_admission
    seen = []
    def callback():
        seen.append(h.env.input.submit(captured))
        h.coordinator.request_close()
        h.participant.drive()
        closer()
    h.window.close_admission = callback
    h.coordinator._admission_steps = (*h.coordinator._admission_steps[:-2], callback, h.tts.close_admission)
    close(h)
    pump(h, lambda: h.app.quit_calls == 1)
    assert seen[0].reason is InputReason.CLOSED
    assert not h.env.store.initial_commands


def test_accepted_input_initial_wait_closes_only_after_late_terminal(compose):
    h = compose(environment(ClosingAdmissionStore(hold_initial=True)))
    receipt = send(h.env)
    h.env.input.acknowledge(receipt)
    h.env.input.advance()
    execution = receipt.accepted.execution
    close(h)
    assert not h.env.store.close_calls and not h.app.quit_calls
    decision = h.env.core.inspect(execution.ticket).semantic
    assert decision.state is TurnState.INTERRUPTED
    h.env.store.release_saves()
    h.participant.notify_progress()
    pump(h, lambda: h.app.quit_calls == 1)
    assert h.env.core.inspect(execution.ticket).semantic is decision
    assert len(h.env.store.terminal_commands) == 1 and not h.env.provider.calls


def test_provider_active_held_wait_preserves_exact_predecessor_and_unsaved_target(compose):
    h = compose(environment(ClosingAdmissionStore(hold_terminal=True)))
    first = send(h.env)
    h.env.input.acknowledge(first)
    advance(h.env)
    seen = []
    def during_provider():
        held = send(h.env, "synthetic accepted held")
        h.env.input.acknowledge(held)
        seen.append(held)
        assert held.accepted.phase is InputPhase.WAIT_PREDECESSOR_STORAGE
        close(h)
        assert not h.app.quit_calls and not h.env.store.close_calls
    h.env.provider.hook = during_provider
    h.env.pool.run()
    pump(h)
    held = seen[0]
    assert held.accepted.execution is None
    assert h.env.core.inspect(first.accepted.execution.ticket).semantic.reason_code == "superseded"
    h.env.store.release_saves()
    pump(h)
    retained = h.env.input.unsaved_owner.retained()[0]
    assert retained.accepted is held.accepted and retained.binding.selection is h.env.selection
    assert retained.binding.request is held.accepted.request
    assert retained.binding.request.activation is held.intent.activation
    assert len(h.env.store.initial_commands) == 1 and not h.app.quit_calls
    assert not h.participant._timer.isActive()


@pytest.mark.parametrize("failure", ["accept_return", "bad_receipt", "release_return"])
def test_unsaved_handoff_and_release_loss_recover_same_exact_data(compose, monkeypatch, failure):
    h = compose()
    receipt = send(h.env)
    h.env.input.acknowledge(receipt)
    recipient = h.env.input.unsaved_owner
    accept, release = recipient.accept, h.env.registry.release
    calls, armed = [], [True]
    def faulty_accept(data):
        calls.append(data)
        result = accept(data)
        if armed[0]:
            h.coordinator.request_close()
            assert not h.participant.observe().settled
            if failure == "bad_receipt":
                return replace(result)
            if failure == "accept_return":
                raise RuntimeError("synthetic acceptance return loss")
        return result
    def faulty_release(request):
        release(request)
        if armed[0] and failure == "release_return":
            raise RuntimeError("synthetic release return loss")
    monkeypatch.setattr(recipient, "accept", faulty_accept)
    monkeypatch.setattr(h.env.registry, "release", faulty_release)
    close(h)
    assert not h.app.quit_calls
    armed[0] = False
    pump(h, lambda: h.env.input.observe().pending_handoffs == 0)
    data = receipt.accepted.unsaved
    assert calls and all(call is data for call in calls)
    assert recipient.retained() == (data,) and recipient.owns(data, receipt.accepted.data_receipt)
    assert not h.app.quit_calls and h.env.input.observe().pending_private_retention == 1
    assert not h.participant._timer.isActive()


def test_ack_return_loss_is_recovered_without_quit_ack_or_resend(compose, monkeypatch):
    h = compose()
    receipt = send(h.env)
    advance(h.env)
    h.env.pool.run()
    advance(h.env)
    close(h)
    assert "input.ack" in h.participant.observe().blockers
    assert not h.participant._timer.isActive() and not h.app.quit_calls
    acknowledge = h.env.input.acknowledge
    def lost_return(value):
        acknowledge(value)
        raise RuntimeError("synthetic ack return loss")
    monkeypatch.setattr(h.env.input, "acknowledge", lost_return)
    with pytest.raises(RuntimeError):
        h.env.input.acknowledge(receipt)
    assert receipt.intent.receipt is receipt
    monkeypatch.setattr(h.env.input, "acknowledge", acknowledge)
    assert h.env.input.acknowledge(receipt)
    h.participant.notify_progress()
    pump(h, lambda: h.app.quit_calls == 1)
    assert len(h.env.store.initial_commands) == len(h.env.provider.calls) == 1


def test_shutdown_inside_submit_waits_for_input_frame_and_rejected_candidate(compose, monkeypatch):
    h = compose()
    accept = h.env.registry.accept
    observed = []
    def reenter(*args, **kwargs):
        request = accept(*args, **kwargs)
        close(h)
        observed.append(h.participant.observe())
        assert not h.app.quit_calls
        return request
    monkeypatch.setattr(h.env.registry, "accept", reenter)
    receipt = send(h.env)
    assert receipt.disposition is D.REJECTED
    assert observed[0].inputs[0].pending_preparations
    pump(h, lambda: h.app.quit_calls == 1)
    assert not h.env.store.initial_commands
    assert not h.env.registry.requests_for_activation(h.env.activation.activation_id)


@pytest.mark.parametrize("point", ["queued", "state", "authorize", "window"])
@pytest.mark.parametrize("change", ["obligation", "generation"])
def test_late_input_change_revokes_provisional_quit(compose, monkeypatch, point, change):
    h = compose()
    observe = h.env.input.unsaved_owner.observe
    late = [False]
    def evidence():
        retained, generation = observe()
        return retained + int(late[0] and change == "obligation"), generation + int(late[0])
    monkeypatch.setattr(h.env.input.unsaved_owner, "observe", evidence)
    def update(*args):
        if point != "state" or args[0] is AppCloseState.QUIT_REQUESTED:
            late[0] = True
            h.coordinator.request_close()
    if point == "state":
        h.coordinator.state_changed.connect(update)
    elif point == "authorize":
        h.window.authorize_final_close = update
    elif point == "window":
        h.window.close = update
    h.coordinator.request_close()
    # Complete close jobs without consuming the queued quit callback.
    deadline = monotonic() + 5
    while not h.participant.observe().settled and monotonic() < deadline:
        h.participant.drive()
        QTest.qWait(2)
    h.scheduler.run_next()  # reevaluation queues quit
    if point == "queued":
        late[0] = True
    h.scheduler.run_next()  # exact provisional quit sees the new evidence
    assert not h.app.quit_calls and not h.coordinator.quit_requested
    if change == "obligation":
        h.scheduler.run_all()
        assert not h.app.quit_calls and "input.retention" in h.coordinator.blocking_owners


def test_reentrant_idempotent_shutdown_rejected_submit_and_empty_bridge_progress_do_not_invalidate_quit(compose):
    h = compose(bridge=True)
    captured = intent(h.env)
    def reenter():
        h.env.bridge.begin_shutdown()
        h.env.bridge.advance()
        h.participant.latch_shutdown()
        assert h.env.input.submit(captured).reason is InputReason.CLOSED
        h.coordinator.request_close()
    h.window.authorize_final_close = reenter
    close(h)
    pump(h, lambda: h.app.quit_calls == 1)
    assert not h.env.bridge._timer.isActive()


def test_binding_late_load_needs_collection_before_normal_close(compose):
    h = compose()
    load = h.env.binding.open(ConversationId("b" * 32), character_id="character")
    close(h)
    assert "input.binding" in h.participant.observe().blockers
    assert not h.env.store.close_calls
    h.env.store.complete()
    h.participant.notify_progress()
    pump(h, lambda: h.app.quit_calls == 1)
    assert h.env.binding.selection is None and load._submission is None


def test_prepare_return_loss_shutdown_stays_on_canonical_execution(compose, monkeypatch):
    h = compose()
    receipt = send(h.env)
    h.env.input.acknowledge(receipt)
    prepare = h.env.adapter.prepare_bound
    def lost_return(*args, **kwargs):
        execution = prepare(*args, **kwargs)
        close(h)
        raise RuntimeError("synthetic prepare return loss")
    monkeypatch.setattr(h.env.adapter, "prepare_bound", lost_return)
    h.env.input.advance()
    pump(h, lambda: h.app.quit_calls == 1)
    assert receipt.accepted.execution is receipt.accepted.handoff.execution
    assert len(h.env.store.initial_commands) == len(h.env.store.terminal_commands) == 1
    assert not h.env.provider.calls


def test_observation_unavailable_does_not_erase_input_or_mandatory_cleanup(compose, monkeypatch):
    h = compose()
    receipt = send(h.env)
    h.env.input.acknowledge(receipt)
    h.env.store.phase = StoragePhase.FAILED
    h.env.store.open = False
    observe = h.env.input.unsaved_owner.observe
    monkeypatch.setattr(h.env.input.unsaved_owner, "observe", lambda: (False, 0))
    close(h)
    pump(h, lambda: h.env.store.closed)
    assert not h.app.quit_calls and "persistence.observation" in h.coordinator.blocking_owners
    monkeypatch.setattr(h.env.input.unsaved_owner, "observe", observe)
    pump(h)
    assert h.env.input.unsaved_owner.retained()[0].accepted is receipt.accepted
    assert not h.participant.observe().settled


def test_input_observation_has_no_progress_ack_or_payload(compose, monkeypatch):
    h = compose()
    receipt = send(h.env)
    h.env.input.begin_shutdown()
    monkeypatch.setattr(h.env.input, "advance", lambda: pytest.fail("observation drove input"))
    observation = h.participant.observe()
    assert observation.inputs[0].pending_acknowledgements == 1
    assert receipt.intent.submission.user_text not in repr(observation)
    assert not h.env.store.initial_commands and not receipt.accepted.data_receipt


def test_bridge_callback_render_failure_and_notification_loss_are_driven_by_participant(compose, monkeypatch):
    h = compose(bridge=True)
    receipt = finish(h)
    h.env.panel._history_render_pending = True
    render = h.env.panel.select_bridge_view
    blocked = [True]
    def fail_render(selection):
        if blocked[0]:
            h.participant.drive()
            h.coordinator.request_close()
            return False
        return render(selection)
    monkeypatch.setattr(h.env.panel, "select_bridge_view", fail_render)
    publish = h.participant._publish_progress
    monkeypatch.setattr(h.participant, "_publish_progress", lambda: (_ for _ in ()).throw(RuntimeError("synthetic notification loss")))
    close(h)
    assert not h.app.quit_calls and not h.env.store.close_calls
    assert h.participant._timer.isActive() and not h.env.bridge._timer.isActive()
    blocked[0] = False
    monkeypatch.setattr(h.participant, "_publish_progress", publish)
    pump(h, lambda: h.app.quit_calls == 1)
    assert len(h.env.provider.calls) == 1 and receipt.accepted.execution.retired


def test_input_barrier_with_real_sqlite_qthread_close(sqlite_store, compose, monkeypatch):
    env = environment(sqlite_store)
    h = compose(env, bridge=True)
    receipt = finish(h)
    close_thread = []
    original = sqlite_store.close
    def record():
        close_thread.append(get_ident())
        original()
    monkeypatch.setattr(sqlite_store, "close", record)
    close(h)
    pump(h, lambda: h.app.quit_calls == 1)
    assert close_thread and close_thread[0] != get_ident()
    assert sqlite_store.observe().physically_closed
    assert h.participant.observe().settled and receipt.accepted.execution.retired
    with sqlite3.connect(sqlite_store._app_root / "conversations/conversations.sqlite3") as db:
        assert db.execute("SELECT status FROM turns").fetchall() == [("SUCCEEDED",)]


def test_bridge_speech_physical_return_is_independent_of_logical_cancel(rig, compose):
    env = rig()
    h = compose(env, bridge=True)
    accepted = finish_provider(env)
    tid = env.tts.pending[0]
    env.tts.active_id = tid
    env.tts.pending.remove(tid)
    close(h)
    pump(h)
    assert not env.speech.is_quiescent() and not h.app.quit_calls
    assert env.core.inspect(accepted.execution.ticket).semantic.state is TurnState.SUCCEEDED
    env.tts.fail(tid, physically_complete=False)
    pump(h)
    assert not h.app.quit_calls
    env.tts.complete_physically(tid)
    h.participant.notify_progress()
    pump(h, lambda: h.app.quit_calls == 1)
    assert h.participant.observe().settled and env.speech.is_quiescent()


def test_registration_rejects_other_exact_adapter_input_bridge_and_runtime(rig, compose):
    h, other = compose(), compose()
    with pytest.raises(ValueError):
        h.participant.register(PersistenceShutdownRegistration(h.env.core, h.env.adapter, other.env.input))
    env = rig()
    with pytest.raises(ValueError):
        h.participant.register(PersistenceShutdownRegistration(env.core, env.adapter, env.input, env.bridge))
    with pytest.raises(ValueError):
        PersistenceShutdownParticipant([PersistenceShutdownRegistration(h.env.core, h.env.adapter, h.env.input, env.bridge)])
    h.participant.register(PersistenceShutdownRegistration(h.env.core, h.env.adapter, h.env.input))
    assert len(h.participant.observe().inputs) == 1
    close(h)
    with pytest.raises(ValueError):
        h.participant.register(PersistenceShutdownRegistration(other.env.core, other.env.adapter, other.env.input))


def test_registered_adapter_cannot_omit_existing_input_or_bridge(rig, compose):
    h = compose()
    with pytest.raises(ValueError):
        PersistenceShutdownParticipant([PersistenceShutdownRegistration(h.env.core, h.env.adapter)])
    with pytest.raises(ValueError):
        InputAdmissionOwner(h.env.binding, h.env.adapter)
    env = rig(speech=False)
    with pytest.raises(ValueError):
        PersistenceShutdownParticipant([PersistenceShutdownRegistration(env.core, env.adapter, env.input)])


def test_late_attached_bridge_invalidates_old_registration_and_cannot_quit(compose):
    h = compose()
    h.env.panel = ChatPanel()
    h.env.bridge = PersistenceChatBridge(h.env.input, h.env.panel, automatic_progress=False)
    try:
        with pytest.raises(ValueError):
            h.participant.observe()
        close(h)
        assert h.env.input.observe().new_admission_closed
        assert not h.app.quit_calls and h.coordinator.state is AppCloseState.BLOCKED
    finally:
        for native in (h.env.bridge, h.env.panel):
            native.deleteLater()
            QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)


def test_participant_rejects_off_thread_drive_observation_and_registration(compose):
    h = compose()
    errors = []
    def run():
        for operation in (h.participant.drive, h.participant.observe, h.participant.begin_shutdown,
                          lambda: h.participant.register(PersistenceShutdownRegistration(h.env.core))):
            try:
                operation()
            except RuntimeError:
                errors.append(True)
    thread = Thread(target=run)
    thread.start()
    thread.join(5)
    assert len(errors) == 4
    close(h)
    pump(h, lambda: h.app.quit_calls == 1)


def test_failed_latch_still_closes_other_inputs_and_retains_retry(compose, monkeypatch):
    first, second = compose(), compose()
    first.participant.register(PersistenceShutdownRegistration(second.env.core, second.env.adapter, second.env.input))
    latch = first.env.adapter.latch_shutdown
    armed = [True]
    def failing_latch():
        if armed[0]:
            raise RuntimeError("synthetic latch failure")
        latch()
    monkeypatch.setattr(first.env.adapter, "latch_shutdown", failing_latch)
    close(first)
    assert first.env.input.observe().new_admission_closed
    assert second.env.input.observe().new_admission_closed
    assert send(second.env).reason is InputReason.CLOSED
    assert not first.app.quit_calls
    armed[0] = False
    first.scheduler.fire_retry()
    first.scheduler.run_all()
    pump(first, lambda: first.app.quit_calls == 1)


def test_permanent_preparation_uncertainty_retains_input_and_never_reprepares(compose, monkeypatch):
    h = compose()
    receipt = send(h.env)
    h.env.input.acknowledge(receipt)
    calls = []
    def uncertain(*args, **kwargs):
        calls.append(kwargs["handoff"])
        raise RuntimeError("synthetic unknown preparation acceptance")
    monkeypatch.setattr(h.env.adapter, "prepare_bound", uncertain)
    h.env.input.advance()
    assert receipt.accepted.phase is InputPhase.PREPARATION_UNCERTAIN
    close(h)
    for _ in range(10):
        pump(h)
    assert len(calls) == 1 and not h.env.store.initial_commands
    assert not h.app.quit_calls and "input.preparation" in h.participant.observe().blockers
    assert h.participant._delay_ms == 1000
    assert not h.scheduler.soon


def test_pending_supersede_delivery_loss_shutdown_preserves_existing_winner_and_exact_stop(compose, monkeypatch):
    h = compose(environment(ClosingAdmissionStore(hold_initial=True)))
    first = send(h.env)
    h.env.input.acknowledge(first)
    h.env.input.advance()
    cancel = h.env.adapter.cancel
    armed, stopped = [True], []
    def lost_stop(execution, cause):
        stopped.append((execution, cause))
        cancel(execution, cause)
        if armed[0]:
            raise RuntimeError("synthetic stop delivery return loss")
    monkeypatch.setattr(h.env.adapter, "cancel", lost_stop)
    draft = send(h.env, "synthetic draft during supersede")
    assert draft.disposition is D.DRAFT
    decision = h.env.core.inspect(first.accepted.execution.ticket).semantic
    assert decision.reason_code == "superseded"
    assert h.env.input.observe().pending_stops
    close(h)
    assert not h.app.quit_calls
    armed[0] = False
    h.env.store.release_saves()
    pump(h, lambda: first.accepted.execution.retired)
    assert h.env.core.inspect(first.accepted.execution.ticket).semantic is decision
    assert all(execution is first.accepted.execution and cause is StopCause.SUPERSEDED
               for execution, cause in stopped)
    assert h.env.input.draft is draft.intent and not h.app.quit_calls
    assert not h.participant._timer.isActive()


def test_terminal_callback_failure_is_kept_separate_from_storage_and_input_ack(compose, monkeypatch):
    h = compose()
    receipt = send(h.env)
    h.env.input.acknowledge(receipt)
    advance(h.env)
    calls, armed = [], [True]
    def terminal(execution, decision):
        calls.append((execution, decision))
        h.coordinator.request_close()
        if armed[0]:
            raise RuntimeError("synthetic terminal callback failure")
    h.env.adapter._on_terminal = terminal
    h.env.pool.run()
    close(h)
    assert calls and not h.app.quit_calls and not h.env.store.close_calls
    assert h.participant.observe().adapters[0].pending_callback_acknowledgements
    armed[0] = False
    pump(h, lambda: h.app.quit_calls == 1)
    assert all(execution is receipt.accepted.execution and decision is calls[0][1]
               for execution, decision in calls)
    assert len(h.env.store.terminal_commands) == 1


@pytest.mark.parametrize("hold", ["delivery_tail", "observer_callback"])
def test_real_qt_delivery_and_observer_cleanup_block_input_appclose_without_gui_wait(compose, monkeypatch, hold):
    h = compose()
    entered, release = Event(), Event()
    pools, errors = [], []
    class SinglePool(QThreadPool):
        def start(self, target):
            actual = type(target).run
            def held(candidate):
                actual(candidate)
                if hold == "delivery_tail":
                    entered.set()
                    if not release.wait(5):
                        errors.append("delivery not released")
            monkeypatch.setattr(type(target), "run", held)
            super().start(target)
    def make_pool():
        pool = SinglePool()
        pools.append(pool)
        return pool
    executor = QtDeliveryExecutor(pool_factory=make_pool)
    h.env.runner._thread_pool = executor  # test-only injection, before acceptance
    notify = executor.notify
    def held_notification(reservation):
        notify(reservation)
        if hold == "observer_callback":
            entered.set()
            if not release.wait(5):
                errors.append("observer not released")
    monkeypatch.setattr(executor, "notify", held_notification)
    receipt = send(h.env)
    h.env.input.acknowledge(receipt)
    advance(h.env)
    assert entered.wait(3)
    ticks, timer = [], QTimer()
    timer.timeout.connect(lambda: ticks.append(True))
    timer.start(1)
    try:
        close(h)
        observation = h.participant.observe()
        assert not h.app.quit_calls and not h.env.store.close_calls
        assert not observation.settled
        assert (observation.adapters[0].pending_executor_deliveries if hold == "delivery_tail"
                else observation.adapters[0].pending_executor_cleanup)
        deadline = monotonic() + 2
        while not ticks and monotonic() < deadline:
            QTest.qWait(2)
        assert ticks
    finally:
        timer.stop()
        release.set()
    pump(h, lambda: h.app.quit_calls == 1)
    assert not errors and executor.observe_shutdown().settled
    assert all(not isValid(pool) for pool in pools)
