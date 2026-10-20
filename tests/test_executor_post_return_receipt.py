"""ADR-0006 + AppClose F1/F2/F3: independent executor/return boundaries."""

from app.models.chat_execution import ResponseCompleteness

from dataclasses import replace
from threading import Event, Thread, get_ident
from time import monotonic

import pytest
import shiboken6
from PySide6.QtCore import QThread, QThreadPool, QTimer
from PySide6.QtTest import QTest

from app.services.app_close_coordinator import AppCloseState
from app.services.persistence_shutdown import PersistenceShutdownParticipant
from app.workers.chat_delivery_executor import (
    Acceptance, ExecutorIncompatible, ExecutorRejected, QtDeliveryExecutor, SynchronousDeliveryExecutor,
)
from app.workers.chat_worker_runner import ChatWorkerRunner, ChatWorkerDispatchRejected
from app.workers.chat_worker import ChatWorker
from app.services.openai_chat_service import OpenAIChatResult
from app.models.chat_timing import ChatTimingMetrics
from receipt_executor_helpers import drain_runner
from test_persistence_chat_execution import setup, prepare
from test_persistence_chat_leaf_continuation import pending_handoff
from test_persistence_chat_registration_recovery import finish
from test_persistence_shutdown import (
    ShutdownStore, ObservedOwner, CloseStore, compose, start, wait_for,
)


@pytest.fixture(autouse=True)
def participant_lifetimes(monkeypatch):
    participants = []
    initialize = PersistenceShutdownParticipant.__init__
    def tracked(participant, *args, **kwargs):
        initialize(participant, *args, **kwargs)
        participants.append(participant)
    monkeypatch.setattr(PersistenceShutdownParticipant, "__init__", tracked)
    yield
    for participant in participants:
        participant._timer.stop()


def eventually(predicate, *, timeout=5):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return
        QTest.qWait(2)
    assert predicate(), "bounded test observation did not converge"


@pytest.mark.parametrize("stage", ["original", "continuation"])
@pytest.mark.parametrize("hold", ["delivery_tail", "completion_callback"])
@pytest.mark.parametrize("stop", ["cancel", "shutdown"])
def test_f1_exact_qt_return_and_external_observer_are_independent(
        qapp, monkeypatch, stage, hold, stop):
    env = setup(ShutdownStore())
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    entered, release = Event(), Event()
    errors, pools, delivery_threads, observer_threads = [], [], [], []
    gui_thread = get_ident()

    class SinglePool(QThreadPool):
        def start(self, target):
            # The accepted actual virtual run includes the tail below. The
            # internal finally/map/helper cannot prove return of this frame.
            actual = type(target).run
            def held(candidate):
                delivery_threads.append(get_ident())
                actual(candidate)
                if hold == "delivery_tail":
                    entered.set()
                    if not release.wait(5):
                        errors.append("unreleased delivery tail")
            monkeypatch.setattr(type(target), "run", held)
            super().start(target)

    def pool_factory():
        pool = SinglePool()
        pools.append(pool)
        return pool
    backend = QtDeliveryExecutor(pool_factory=pool_factory)
    env.runner._thread_pool = backend

    notify = backend.notify
    def completion(reservation):
        observer_threads.append(get_ident())
        notify(reservation)
        if hold == "completion_callback":
            entered.set()
            if not release.wait(5):
                errors.append("unreleased observer callback")
    monkeypatch.setattr(backend, "notify", completion)
    env.adapter.advance()
    assert entered.wait(3)
    reservation = env.runner._executor_reservations[-1]
    ticket = reservation._ticket
    try:
        if stop == "cancel":
            env.adapter.cancel(execution)
        participant, harness = compose(qapp, env.core, env.adapter)
        start(participant, harness)
        # Both supported counterexamples must prevent storage close and quit.
        assert harness.app.quit_calls == 0 and not env.store.close_calls
        assert not participant.observe().settled
        facts = backend.observe(reservation)
        if hold == "delivery_tail":
            assert ticket.entry[0] and ticket.target._return_fact[0]
            assert facts.receipt is None and not execution.physical_returned
            assert participant.observe().adapters[0].pending_executor_deliveries == 1
        else:
            assert facts.receipt is not None and facts.acknowledged
            assert facts.cleanup_pending and ticket.observer.is_alive()
            assert participant.observe().adapters[0].pending_executor_cleanup == 1
        ticks = []
        timer = QTimer()
        timer.timeout.connect(lambda: ticks.append(True))
        timer.start(1)
        eventually(lambda: bool(ticks))
        timer.stop()
        assert not harness.app.quit_calls
    finally:
        release.set()
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert drain_runner(env.runner)
    assert not errors
    assert backend.observe(reservation).released
    assert ticket.target is ticket.pool is ticket.observer is None
    assert all(not shiboken6.isValid(pool) for pool in pools)
    assert delivery_threads and all(t != gui_thread for t in delivery_threads)
    assert observer_threads and all(t != gui_thread for t in observer_threads)
    assert set(observer_threads).isdisjoint(delivery_threads)
    assert env.store.close_calls == 1 and harness.app.quit_calls == 1


@pytest.mark.parametrize("stage", ["original", "continuation"])
@pytest.mark.parametrize("failure", ["notification", "publication", "submit_return", "ack_return", "release_return"])
def test_retained_qt_evidence_recovers_without_duplicate_submit(qapp, monkeypatch, stage, failure):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    backend = QtDeliveryExecutor()
    env.runner._thread_pool = backend
    calls = []
    submit = backend.submit
    def submitted(reservation):
        calls.append(reservation)
        submit(reservation)
        if failure == "submit_return":
            raise MemoryError("synthetic caller return loss")
    monkeypatch.setattr(backend, "submit", submitted)
    if failure == "notification":
        monkeypatch.setattr(backend, "notify", lambda reservation: None)
    elif failure in ("publication", "ack_return", "release_return"):
        name = {"publication": "publish_return", "ack_return": "acknowledge",
                "release_return": "release"}[failure]
        actual = getattr(backend, name)
        failures = [3 if failure == "publication" else 1]
        def lose(*args):
            if failures[0]:
                failures[0] -= 1
                if failure != "publication":
                    actual(*args)
                raise MemoryError("synthetic retained evidence publication loss")
            return actual(*args)
        monkeypatch.setattr(backend, name, lose)
    env.adapter.advance()
    def retired():
        env.adapter.advance()
        return execution.retired and env.runner.all_executions_completed()
    eventually(retired)
    assert len(calls) == 1
    reservation = calls[0]
    facts = backend.observe(reservation)
    assert facts.acceptance is Acceptance.ACCEPTED
    assert facts.receipt == reservation._receipt and facts.acknowledged and facts.released
    assert backend.observe_shutdown().settled
    assert len(env.provider.calls) <= 1


@pytest.mark.parametrize("stage", ["original", "continuation"])
def test_f1_original_counterexample_callback_still_inside_run_cannot_settle(qapp, monkeypatch, stage):
    env = setup(ShutdownStore())
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    backend = QtDeliveryExecutor()
    env.runner._thread_pool = backend
    entered, release = Event(), Event()
    gui_thread = get_ident()
    name = "_execution_returned" if stage == "original" else "_invocation_continuation_returned"
    actual = getattr(env.runner, name)
    errors = []
    def callback(*args):
        actual(*args)
        reservation = env.runner._executor_reservations[-1]
        if get_ident() != gui_thread and backend.observe(reservation).receipt is None:
            entered.set()  # callback's caller is still the accepted run finally
            if not release.wait(5):
                errors.append("unreleased in-run callback")
    monkeypatch.setattr(env.runner, name, callback)
    env.adapter.advance()
    assert entered.wait(3)
    reservation = env.runner._executor_reservations[-1]
    try:
        assert reservation._ticket.target._return_fact[0]
        assert backend.observe(reservation).receipt is None
        participant, harness = compose(qapp, env.core, env.adapter)
        start(participant, harness)
        for _ in range(3):
            participant.drive()
            harness.scheduler.run_all()
        assert not execution.physical_returned and not participant.observe().settled
        assert not env.store.close_calls and not harness.app.quit_calls
    finally:
        release.set()
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert not errors and drain_runner(env.runner)
    assert backend.observe(reservation).released and execution.retired
    assert env.store.close_calls == harness.app.quit_calls == 1


@pytest.mark.parametrize("field", ["session", "ticket", "generation", "execution", "kind", "worker", "evidence"])
def test_conflicting_or_stale_receipt_is_sticky_and_cleanup_is_independent(qapp, monkeypatch, field):
    env = setup()
    execution = prepare(env)
    monkeypatch.setattr(env.pool, "notify", lambda reservation: None)
    env.adapter.advance()
    reservation = env.pool.jobs[0]._executor_reservation
    env.pool.run()
    canonical = env.pool.observe(reservation)
    receipt = canonical.receipt
    changes = {
        "session": {"session": "stale-session"},
        "ticket": {"ticket_id": "stale-ticket"},
        "generation": {"binding": replace(receipt.binding, delivery_generation=0)},
        "execution": {"binding": replace(receipt.binding, execution_generation="stale-execution")},
        "kind": {"binding": replace(receipt.binding, kind="CONTINUATION")},
        "worker": {"binding": replace(receipt.binding, worker_identity=-1)},
        "evidence": {"evidence": "conflicting-proof"},
    }
    observe = env.pool.observe
    monkeypatch.setattr(env.pool, "observe", lambda r: replace(observe(r), receipt=replace(receipt, **changes[field])))
    env.adapter.advance()
    assert not execution.handle.is_completed() and not execution.retired
    assert reservation._conflict
    monkeypatch.setattr(env.pool, "observe", observe)
    for _ in range(3):
        env.adapter.advance()
    facts = observe(reservation)
    assert not facts.cleanup_pending and facts.conflict and not facts.released
    assert not execution.physical_returned
    env.adapter.shutdown()
    observation = env.adapter.observe_shutdown()
    assert observation.executor_conflicts == 1 and not observation.settled
    assert len(env.provider.calls) == 1 and not env.pool.jobs


def test_reservation_return_loss_recovers_exact_ticket(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    reserve = env.pool.reserve
    calls, tickets = [], []
    def lost(reservation, *args):
        reserve(reservation, *args)
        tickets.append(reservation._ticket)
        if len(tickets) == 1:
            raise MemoryError("synthetic reservation return loss")
    monkeypatch.setattr(env.pool, "reserve", lost)
    start_call = env.pool.start
    def counted(target):
        calls.append(target)
        start_call(target)
    monkeypatch.setattr(env.pool, "start", counted)
    env.adapter.advance()
    assert not env.pool.jobs and not execution.physical_returned
    finish(env, execution)
    assert len(calls) == 1 and len(tickets) == 2 and tickets[0] is tickets[1]


def test_bare_async_executor_fails_before_admission(qapp):
    calls = []
    class Bare:
        def start(self, target):
            calls.append(target)
    with pytest.raises(ExecutorIncompatible):
        ChatWorkerRunner(thread_pool=Bare())
    assert calls == []


def test_real_main_window_legacy_send_waits_for_executor_cleanup(qapp, monkeypatch):
    from test_app_close_coordinator import make_activated_window
    calls = []
    class Service:
        accepts_new_requests = True
        def generate_reply_with_metrics(self, user_text, **kwargs):
            calls.append(user_text)
            return OpenAIChatResult("legacy synthetic reply", ChatTimingMetrics(), completeness=ResponseCompleteness.COMPLETE)
    window = make_activated_window(chat_service=Service())
    runner = window._thread_pool
    backend = runner._get_executor()
    publish = backend._publish_cleanup
    held = [True]
    def pending(ticket):
        if held[0]:
            raise MemoryError("synthetic cleanup publication delay")
        return publish(ticket)
    monkeypatch.setattr(backend, "_publish_cleanup", pending)
    try:
        window.message_input.setText("legacy synthetic input")
        window.send_current_message()
        eventually(lambda: "legacy synthetic reply" in window.history_edit.toPlainText())
        assert calls == ["legacy synthetic input"]
        assert not window.chat_quiescent and not runner.all_executions_completed()
        assert backend.observe_shutdown().pending_cleanup == 1
        held[0] = False
        eventually(lambda: window.chat_quiescent)
        assert runner.all_executions_completed() and backend.observe_shutdown().settled
        assert calls == ["legacy synthetic input"]
    finally:
        held[0] = False
        assert drain_runner(runner)
        window.authorize_final_close()
        window.close()


def test_threaded_progress_survives_foreign_qt_wrapper_failure(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    def unavailable():
        raise RuntimeError("foreign adopted Qt thread wrapper unavailable")
    monkeypatch.setattr(QThread, "currentThread", unavailable)
    errors = []
    def deliver():
        try:
            env.pool.run()
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=deliver)
    thread.start()
    thread.join(3)
    assert not thread.is_alive() and not errors
    finish(env, execution)
    assert execution.retired and env.runner.all_executions_completed()
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("stage", ["original", "continuation"])
@pytest.mark.parametrize("acceptance", [Acceptance.ACCEPTED, Acceptance.UNCERTAIN])
def test_typed_rejection_after_acceptance_never_rejects_or_resubmits(qapp, monkeypatch, stage, acceptance):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    calls = []
    submit = env.pool.submit
    def lose(reservation):
        calls.append(reservation)
        submit(reservation)
        reservation._ticket.acceptance = acceptance
        raise ChatWorkerDispatchRejected("synthetic typed error after queue acceptance")
    monkeypatch.setattr(env.pool, "submit", lose)
    env.adapter.advance()
    target = env.pool.jobs[0]
    for _ in range(3):
        env.adapter.advance()
    assert len(calls) == 1 and len(env.pool.jobs) == 1
    assert not execution.handle.rejection_confirmed
    assert env.pool.observe(calls[0]).receipt is None
    if stage == "continuation":
        assert not target._rejected[0] and env.runner.owns_invocation_continuation(execution.handle)
    else:
        assert not execution.handle.is_completed() and env.runner.owns_execution(execution.handle)
    env.pool.run()
    finish(env, execution)
    assert len(calls) == 1 and env.runner.all_executions_completed()


def test_protocol_positive_rejection_type_settles_without_return_receipt(qapp):
    env = setup()
    execution = prepare(env)
    calls = []
    def reject(target):
        calls.append(target)
        raise ExecutorRejected("positive synchronous nonacceptance")
    backend = SynchronousDeliveryExecutor(reject)
    env.runner._thread_pool = backend
    finish(env, execution)
    assert len(calls) == 1 and execution.handle.rejection_confirmed
    assert backend.observe_shutdown().settled
    facts = backend.observe(calls[0]._executor_reservation)
    assert facts.acceptance is Acceptance.REJECTED and facts.receipt is None and facts.released


@pytest.mark.parametrize("reject", [False, True])
def test_explicit_synchronous_executor_outside_run_evidence(qapp, reject):
    env = setup()
    execution = prepare(env)
    calls = []
    def execute(target):
        calls.append(target)
        if reject:
            raise ChatWorkerDispatchRejected("positive synchronous nonacceptance")
        target.run()
        assert not execution.handle.is_completed()  # submission still owns frame
        raise MemoryError("synthetic synchronous return loss")
    backend = SynchronousDeliveryExecutor(execute)
    env.runner._thread_pool = backend
    finish(env, execution)
    assert len(calls) == 1 and backend.observe_shutdown().settled
    reservation = calls[0]._executor_reservation
    facts = backend.observe(reservation)
    assert facts.released
    assert (facts.receipt is None) is reject
    assert execution.handle.rejection_confirmed is reject


def test_capacity_rejects_original_without_allocating_another_pool(qapp, monkeypatch):
    env = setup()
    first = prepare(env)
    entered, release = Event(), Event()
    env.provider.hook = lambda: (entered.set(), release.wait(5))
    pools = []
    def factory():
        pool = QThreadPool()
        pools.append(pool)
        return pool
    backend = QtDeliveryExecutor(capacity=1, pool_factory=factory)
    env.runner._thread_pool = backend
    env.adapter.advance()
    assert entered.wait(3)
    try:
        env.request = env.registry.accept(env.request.activation, request_id="another-exact-request")
        second = prepare(env)
        env.adapter.advance()
        assert second.handle.rejection_confirmed and second.physical_returned
        assert len(pools) == len(backend._tickets) == 1
        assert not first.physical_returned
    finally:
        release.set()
    eventually(lambda: (env.adapter.advance(), env.runner.all_executions_completed())[1])
    assert len(pools) == 1 and not shiboken6.isValid(pools[0])


def test_capacity_continuation_waits_on_same_unsubmitted_duty(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    pending_handoff(env, execution, monkeypatch)
    backend = QtDeliveryExecutor(capacity=1)
    env.runner._thread_pool = backend
    # A real reserved resource (no accepted execution) occupies the sole slot.
    from app.workers.chat_delivery_executor import DeliveryReservation, DeliveryBinding
    from PySide6.QtCore import QRunnable
    blocker = QRunnable.create(lambda: None)
    held = DeliveryReservation(DeliveryBinding("capacity-owner", 1, 1, "held", "CONTINUATION", 1), "fixture")
    backend.reserve(held, blocker, bytearray(1), lambda: None)
    for _ in range(3):
        env.adapter.advance()
    job = env.runner._continuations[execution.handle.identity][1]
    assert not job._submission_call.started and not job._delivery_entered[0]
    assert execution.handle.invocation_continuation_pending and not execution.retired
    assert not env.provider.calls
    backend.reject(held)
    backend.recover(held)
    backend.release(held)
    eventually(lambda: (env.adapter.advance(), execution.retired and env.runner.all_executions_completed())[1])
    assert job._executor_reservation._receipt is not None and len(env.provider.calls) == 1


@pytest.mark.parametrize("capacity", [1, 8])
def test_qt_resource_peak_never_exceeds_reservation_capacity(qapp, capacity):
    release = Event()
    starts = [Event() for _ in range(capacity)]
    class Service:
        def __init__(self, started):
            self.started = started
        def generate_reply_with_metrics(self, *args, **kwargs):
            self.started.set()
            assert release.wait(5)
            return OpenAIChatResult("synthetic final", ChatTimingMetrics(), completeness=ResponseCompleteness.COMPLETE)
    backend = QtDeliveryExecutor(capacity=capacity)
    runner = ChatWorkerRunner(executor=backend)
    try:
        handles = [runner.start(ChatWorker(Service(started), "synthetic", interaction_id=str(i)))
                   for i, started in enumerate(starts)]
        assert all(started.wait(3) for started in starts)
        assert len(backend._tickets) == capacity
        assert sum(t.pool is not None for t in backend._tickets.values()) == capacity
        assert sum(t.observer.is_alive() for t in backend._tickets.values()) == capacity
        with pytest.raises(ChatWorkerDispatchRejected):
            runner.start(ChatWorker(Service(Event()), "saturated"))
        assert len(backend._tickets) == capacity
        assert all(not h.is_completed() for h in handles)
    finally:
        release.set()
    assert drain_runner(runner)
    assert not backend._tickets and all(h.is_return_settled() for h in handles)


def test_qt_preacceptance_preparation_failure_redrives_same_ticket(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    factories = []
    def factory():
        factories.append(True)
        if len(factories) == 1:
            raise MemoryError("synthetic preacceptance pool allocation failure")
        return QThreadPool()
    backend = QtDeliveryExecutor(pool_factory=factory)
    env.runner._thread_pool = backend
    env.adapter.advance()
    ticket = next(iter(backend._tickets.values()))
    assert ticket.acceptance is Acceptance.RESERVED and not env.provider.calls
    assert not execution.handle._submission_call.started
    eventually(lambda: (env.adapter.advance(), execution.retired and env.runner.all_executions_completed())[1])
    assert len(factories) == 2 and ticket.released
    assert len(env.provider.calls) == 1


def test_actual_entry_unknown_is_not_an_empty_pool_return_proof(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    class EmptyPool(QThreadPool):
        def start(self, target):
            pass  # faulty executor: nominal acceptance with no actual entry
    backend = QtDeliveryExecutor(pool_factory=EmptyPool)
    env.runner._thread_pool = backend
    env.adapter.advance()
    reservation = env.runner._executor_reservations[0]
    eventually(lambda: backend.observe(reservation).conflict)
    env.adapter.advance()
    eventually(lambda: (env.runner.recover_executor_resources(),
                         not backend.observe(reservation).cleanup_pending)[1])
    assert backend.observe(reservation).receipt is None
    assert not backend.observe(reservation).cleanup_pending
    assert not execution.handle.is_completed() and not env.runner.all_executions_completed()
    assert not env.provider.calls


def test_reserve_publication_failure_is_owned_in_fixed_slot(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    from app.workers.chat_delivery_executor import DeliveryReservation
    actual = DeliveryReservation.__setattr__
    failures = [1]
    def lost(reservation, name, value):
        if name == "_ticket" and value is not None and failures[0]:
            failures[0] -= 1
            raise MemoryError("synthetic reservation field publication failure")
        return actual(reservation, name, value)
    monkeypatch.setattr(DeliveryReservation, "__setattr__", lost)
    env.adapter.advance()
    held = next(iter(env.pool._tickets.values()))
    assert held.acceptance is Acceptance.RESERVED and not env.pool.jobs
    finish(env, execution)
    assert held.released and not env.pool._tickets and len(env.provider.calls) == 1


def test_logical_blocked_alone_does_not_start_registry_retry_polling(qapp):
    from app.models.conversation_create import AttemptDurability
    from app.models.storage_progress import WriteFailureCategory
    from test_turn_persistence import facts
    env = setup(ShutdownStore(initial=[(AttemptDurability.NOT_COMMITTED,
                                       facts(WriteFailureCategory.OTHER_SQLITE))]))
    execution = prepare(env)
    participant, harness = compose(qapp, env.core, env.adapter)
    start(participant, harness)
    env.adapter.advance()
    observation = env.adapter.observe_shutdown()
    assert not execution.retired and observation.pending_registry_retirements == 1
    assert observation.pending_registry_release_retries == 0
    assert not observation.progress_pending
    participant.drive()
    assert not participant._timer.isActive() and not harness.app.quit_calls


@pytest.fixture
def qt_schedulers():
    timers = []
    yield timers
    for timer in tuple(timers):
        timer.stop()
        timer.timeout.disconnect()
        shiboken6.delete(timer)
    timers.clear()


def use_qt_scheduling(harness, timers):
    def schedule(delay, callback):
        timer = QTimer(harness.coordinator)
        timer.setSingleShot(True)
        def invoke():
            timers.remove(timer)
            timer.deleteLater()
            callback()
        timer.timeout.connect(invoke)
        timers.append(timer)
        timer.start(delay)
    harness.coordinator._schedule_soon_callback = lambda callback: schedule(0, callback)
    harness.coordinator._schedule_later_callback = schedule


@pytest.mark.parametrize("permanent", [False, True])
def test_f2_registry_only_pending_recovers_automatically_or_backs_off(qapp, monkeypatch, qt_schedulers, permanent):
    env = setup(ShutdownStore())
    execution = prepare(env)
    armed, calls = [True], []
    actual = env.registry.release
    def release(request):
        calls.append(request)
        if armed[0]:
            raise MemoryError("synthetic registry retirement failure")
        return actual(request)
    monkeypatch.setattr(env.registry, "release", release)
    env.adapter.advance()
    env.pool.run()
    participant, harness = compose(qapp, env.core, env.adapter)
    use_qt_scheduling(harness, qt_schedulers)
    harness.coordinator.request_close()
    eventually(lambda: participant._timer.isActive() and bool(calls))
    observation = env.adapter.observe_shutdown()
    assert observation.pending_registry_retirements == 1 and observation.progress_pending
    assert not any((observation.pending_workers, observation.pending_actions,
                    observation.pending_invocations, observation.pending_callback_acknowledgements,
                    observation.pending_executor_cleanup))
    assert not harness.app.quit_calls
    if permanent:
        eventually(lambda: participant._delay_ms == 1000)
        before = len(calls)
        QTest.qWait(1100)
        assert len(calls) - before <= 3  # delayed bounded polling, no zero-tick spin
        assert not execution.retired and not harness.app.quit_calls
        assert participant._timer.isActive()
    armed[0] = False
    # No manual wake/drive/evaluation; Qt timers must finish the retained duty.
    eventually(lambda: harness.app.quit_calls == 1)
    assert execution.retired and env.store.close_calls == 1


@pytest.mark.parametrize("stage", ["authorize_final_close", "close"])
@pytest.mark.parametrize("late", ["none", "owner", "generation"])
def test_f3_provisional_exception_rechecks_all_barriers_and_quits_once(qapp, monkeypatch, stage, late):
    owner = ObservedOwner(CloseStore(closed=True))
    participant, harness = compose(qapp, owner)
    actual = getattr(harness.window, stage)
    failures = [1]
    calls = []
    def fail_once():
        calls.append(stage)
        if failures[0]:
            failures[0] -= 1
            if late == "owner":
                harness.player.set_busy()
            elif late == "generation":
                owner.value = replace(owner.value, unresolved_logical_tickets=1, obligation_generation=1)
            raise MemoryError("synthetic provisional window failure")
        return actual()
    monkeypatch.setattr(harness.window, stage, fail_once)
    harness.coordinator.request_close()
    wait_for(participant, harness, lambda: bool(calls))
    assert not harness.app.quit_calls
    assert not harness.coordinator._quit_requested and not harness.coordinator._quit_committing
    assert harness.coordinator.state is not AppCloseState.QUIT_REQUESTED
    if late != "none":
        harness.scheduler.fire_retry()
        harness.scheduler.run_all()
        assert not harness.app.quit_calls
        if late == "owner":
            harness.player.complete()
        else:
            owner.value = replace(owner.value, unresolved_logical_tickets=0, obligation_generation=2)
    harness.scheduler.fire_retry()
    harness.scheduler.run_all()
    assert harness.app.quit_calls == 1
    assert harness.window.authorize_calls == harness.window.close_calls == 1
    assert harness.coordinator.state is AppCloseState.QUIT_REQUESTED


def test_f3_permanent_window_exception_uses_delayed_retry(qapp, monkeypatch):
    participant, harness = compose(qapp, ObservedOwner(CloseStore(closed=True)))
    calls = []
    def failure():
        calls.append(True)
        raise MemoryError("synthetic permanent window failure")
    monkeypatch.setattr(harness.window, "close", failure)
    start(participant, harness)
    eventually(lambda: (harness.scheduler.run_all(), bool(calls))[1])
    assert len(calls) == 1 and not harness.app.quit_calls
    for _ in range(6):
        assert harness.scheduler.fire_retry() >= 50
        harness.scheduler.run_all()
    assert len(calls) == 7 and harness.window.authorize_calls == 1
    assert not harness.app.quit_calls and harness.scheduler.max_retry_pending == 1
