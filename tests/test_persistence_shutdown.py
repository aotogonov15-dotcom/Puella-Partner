"""Storage barrier composition: synthetic bodies, exact owners, real Qt/SQLite."""

from dataclasses import replace
from threading import Event, Thread, get_ident
from time import monotonic, sleep
import ast
import inspect
import sqlite3

import pytest
from PySide6.QtCore import QThread, QTimer
from PySide6.QtTest import QTest

from app.models.conversation import TurnState
from app.models.conversation_create import AttemptDurability as D, CreateConversationCommand
from app.models.persistence import LogicalOutcome, PersistenceBlock, PersistenceObservation, PersistenceOperation
from app.models.storage_progress import StorageObservation, WriteFailureCategory
from app.services.app_close_coordinator import AppCloseState
from app.services.conversation_store import ConversationStore, StoragePhase
from app.services.persistence_chat_execution import ChatExecutionShutdownObservation
from app.services.persistence_shutdown import PersistenceShutdownParticipant, PersistenceShutdownRegistration
from app.services.turn_persistence import NonMaterializedDataOwner, PersistenceAdmissionClosed, TurnPersistenceOwner

from test_app_close_coordinator import make_harness
from test_persistence_chat_execution import GuardedStore, setup, prepare
from test_turn_persistence import CID, facts, uncertain_commit


@pytest.fixture(autouse=True)
def stop_participant_timers(qapp, monkeypatch):
    # BLOCKED cases deliberately retain owners. Stop their Qt scheduling at
    # test teardown so subsequent tests cannot drive a previous composition.
    participants = []
    initialize = PersistenceShutdownParticipant.__init__
    def tracked(participant, *args, **kwargs):
        initialize(participant, *args, **kwargs)
        participants.append(participant)
    monkeypatch.setattr(PersistenceShutdownParticipant, "__init__", tracked)
    yield
    for participant in participants:
        participant._timer.stop()
        for registration in participant._registrations:
            if registration.adapter is not None:
                registration.adapter.runner.execution_completed.disconnect(participant.notify_progress)


class CloseStore:
    def __init__(self, *, closed=False, phase=StoragePhase.READY):
        self.closed = closed
        self.phase = StoragePhase.CLOSED if closed else phase
        self.calls = 0
        self.generation = 0
        self.owner_session_id = "synthetic-store"
        self.hook = None
        self.entered = Event()
        self.release = Event()
        self.release.set()

    def observe(self):
        return StorageObservation(self.owner_session_id, "e" * 32,
                                  self.phase is StoragePhase.READY, 0, 0, 0,
                                  self.closed, self.generation)

    def close(self):
        self.calls += 1
        self.phase = StoragePhase.CLOSING
        self.entered.set()
        assert self.release.wait(5)
        if self.hook:
            self.hook()
        self.closed = True
        self.phase = StoragePhase.CLOSED
        self.generation += 1


class ObservedOwner:
    def __init__(self, store=None, **facts):
        self.store = store or CloseStore()
        self.value = PersistenceObservation(False, 0, 0, 0, 0, False, False, 0)
        self.value = replace(self.value, **facts)
        self.advance_calls = 0
        self.on_advance = None
        self.fail_observation = False

    def storage_owners(self):
        return (self.store,)

    def latch_shutdown(self):
        self.value = replace(self.value, new_admission_closed=True)

    def shutdown(self):
        self.latch_shutdown()

    def advance(self):
        self.advance_calls += 1
        if self.on_advance:
            self.on_advance()

    def next_retry_at(self):
        return None

    def observe(self):
        if self.fail_observation:
            raise RuntimeError("synthetic private text must not escape")
        return replace(self.value, storage_physically_closed=self.store.closed)


class ShutdownStore(GuardedStore):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.close_calls = 0
        self.on_close = None

    @property
    def phase(self):
        return StoragePhase.CLOSED if self.closed else StoragePhase.READY if self.open else StoragePhase.FAILED

    def close(self):
        self.close_calls += 1
        if self.on_close:
            self.on_close()
        super().close()


def compose(qapp, owner, adapter=None, **kwargs):
    participant = PersistenceShutdownParticipant(
        [PersistenceShutdownRegistration(owner, adapter)], **kwargs)
    harness = make_harness(qapp, persistence=participant)
    return participant, harness


def wait_for(participant, harness, predicate, timeout=5):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        participant.drive()
        harness.scheduler.run_all()
        if predicate():
            return
        QTest.qWait(2)
        sleep(.001)  # Yield the GIL to real Storage/close/observer threads within the same deadline.
    raise AssertionError(f"barrier did not converge: {participant.observe()}")


def start(participant, harness):
    harness.coordinator.request_close()
    harness.scheduler.run_all()


def wait_for_gui_tick(ticks):
    # Windows timer delivery need not occur within a fixed 20ms sleep. Keep
    # close held throughout and require actual event-loop progress by deadline.
    deadline = monotonic() + 2
    while not ticks and monotonic() < deadline:
        QTest.qWait(5)
    assert ticks, "Qt timer did not progress while close was held"


def test_optional_absence_preserves_legacy_exactly_once(qapp):
    harness = make_harness(qapp)
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    harness.coordinator.request_close()
    assert harness.app.quit_calls == harness.window.close_calls == 1


@pytest.mark.parametrize("axis,value", [
    ("unresolved_logical_tickets", 1), ("pending_physical_work", 1),
    ("pending_handoffs", 1), ("pending_private_retention", 1),
    ("retry_or_reconciliation_pending", True),
])
def test_each_core_axis_independently_blocks_quit_and_normal_close(qapp, axis, value):
    owner = ObservedOwner(**{axis: value})
    participant, harness = compose(qapp, owner)
    start(participant, harness)
    for _ in range(3):
        participant.drive()
        harness.scheduler.run_all()
    assert not harness.app.quit_calls and not owner.store.calls
    assert not participant.observe().drained
    assert any(b.startswith("persistence.") for b in harness.coordinator.blocking_owners)


def test_admission_and_physical_storage_close_are_independent_axes(qapp):
    owner = ObservedOwner()
    participant, harness = compose(qapp, owner)
    assert not participant.observe().settled
    participant.begin_shutdown()
    assert participant.observe().drained
    assert not participant.observe().settled
    owner.store.release.clear()
    try:
        start(participant, harness)
        assert owner.store.entered.wait(2)
        assert not harness.app.quit_calls
    finally:
        owner.store.release.set()
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert owner.store.calls == 1 and participant.observe().settled


def test_initial_wait_shutdown_late_commit_keeps_frozen_interrupted(qapp):
    store = ShutdownStore()
    store.settled = False
    env = setup(store)
    execution = prepare(env)
    participant, harness = compose(qapp, env.core, env.adapter)
    start(participant, harness)
    decision = env.core.inspect(execution.ticket).semantic
    assert (decision.state, decision.reason_code) == (TurnState.INTERRUPTED, "app_shutdown")
    assert not store.close_calls and not env.pool.jobs
    with pytest.raises(PersistenceAdmissionClosed):
        prepare(env)
    store.settled = True
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert env.core.inspect(execution.ticket).semantic is decision
    assert env.core.inspect(execution.ticket).logical_outcome is LogicalOutcome.TERMINAL_COMMITTED
    assert store.terminal_commands[0].terminal_op_id == decision.terminal_op_id
    assert store.close_calls == 1 and not env.provider.calls and not env.pool.jobs


def test_existing_semantic_winner_waits_for_terminal_storage(qapp):
    store = ShutdownStore()
    env = setup(store)
    execution = prepare(env)
    env.adapter.advance()
    env.pool.run()
    decision = env.core.inspect(execution.ticket).semantic
    assert decision.state is TurnState.SUCCEEDED
    store.settled = False
    participant, harness = compose(qapp, env.core, env.adapter)
    start(participant, harness)
    assert not harness.app.quit_calls and not store.close_calls
    store.settled = True
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert env.core.inspect(execution.ticket).semantic is decision


def test_nonmaterialized_recipient_retention_remains_in_barrier(qapp):
    store = ShutdownStore(initial=[(D.NOT_COMMITTED, None)])
    core = TurnPersistenceOwner(store)
    ticket = core.prepare(conversation_id=CID, character_id="character", user_text="synthetic input",
                          instructions="synthetic persona", request_owner=object(), accepted_at_us=101)
    core.advance()
    core.stop_saving(ticket)
    recipient = NonMaterializedDataOwner()
    assert core.resolve_not_materialized(ticket, recipient)
    participant, harness = compose(qapp, core)
    start(participant, harness)
    assert core.inspect(ticket).retired
    assert recipient.observe()[0] == 1
    assert "persistence.retention" in participant.observe().blockers
    assert not harness.app.quit_calls and not store.close_calls
    assert not participant._timer.isActive()  # idle retention does not poll


@pytest.mark.parametrize("case", ["unknown", "mismatch"])
def test_mandatory_physical_close_preserves_logical_blocked(qapp, case):
    store = ShutdownStore(initial=[(D.UNKNOWN, None)] if case == "unknown" else ())
    env = setup(store)
    execution = prepare(env)
    if case == "mismatch":
        run = next(iter(store.runs.values()))
        corrupt = replace(run["result"], receipt=replace(run["result"].receipt, actual_store_id="f" * 32))
        run["result"] = corrupt
        with run["future"]._condition:
            run["future"]._result = corrupt
    store.open = False  # canonical incident has closed storage admission
    participant, harness = compose(qapp, env.core, env.adapter)
    start(participant, harness)
    wait_for(participant, harness, lambda: store.closed)
    participant.drive()
    harness.scheduler.run_all()
    assert store.close_calls == 1
    assert env.core.observe().unresolved_logical_tickets == 1
    assert env.core.inspect(execution.ticket).block in (PersistenceBlock.UNKNOWN, PersistenceBlock.EVIDENCE_MISMATCH)
    assert not harness.app.quit_calls


def test_terminal_callback_ack_failure_blocks_even_with_zero_workers(qapp):
    receipt_allowed = False
    callback_calls = []
    def callback(execution, decision):
        callback_calls.append(decision)
        if not receipt_allowed:
            raise RuntimeError("synthetic callback failure")
    env = setup(ShutdownStore(), on_terminal=callback)
    execution = prepare(env)
    participant, harness = compose(qapp, env.core, env.adapter)
    start(participant, harness)
    assert env.adapter.pending_worker_count() == 0
    observation = env.adapter.observe_shutdown()
    assert observation.pending_callback_acknowledgements and not observation.settled
    assert not harness.app.quit_calls and not env.store.close_calls
    receipt_allowed = True
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert all(d is callback_calls[0] for d in callback_calls)
    assert execution.retired and env.adapter.observe_shutdown().settled


def test_finished_signal_does_not_prove_runner_physical_return(qapp):
    env = setup(ShutdownStore())
    execution = prepare(env)
    env.adapter.advance()
    execution.worker.signals.finished.emit(env.request.request_id)
    participant, harness = compose(qapp, env.core, env.adapter)
    start(participant, harness)
    assert env.adapter.observe_shutdown().pending_workers == 1
    assert not harness.app.quit_calls and not env.store.close_calls
    env.pool.run()  # only the configured executor delivers its private job
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert not env.provider.calls


def test_acceptance_uncertain_preparation_keeps_barrier(qapp, monkeypatch):
    env = setup(ShutdownStore())
    monkeypatch.setattr(env.core, "prepare", lambda **kw: (_ for _ in ()).throw(RuntimeError()))
    with pytest.raises(RuntimeError):
        prepare(env)
    participant, harness = compose(qapp, env.core, env.adapter)
    start(participant, harness)
    assert env.adapter.pending_worker_count() == 0
    assert env.adapter.observe_shutdown().pending_preparations == 1
    assert not harness.app.quit_calls and not env.store.close_calls


def test_acceptance_uncertain_dispatch_never_resubmits(qapp):
    env = setup(ShutdownStore())
    def accept_then_lose_return(job):
        env.pool.jobs.append(job)
        raise RuntimeError("synthetic accepted dispatch return loss")
    env.pool.start = accept_then_lose_return
    execution = prepare(env)
    env.adapter.advance()
    participant, harness = compose(qapp, env.core, env.adapter)
    start(participant, harness)
    for _ in range(4):
        participant.drive()
    assert len(env.pool.jobs) == 1 and not execution.physical_returned
    assert not harness.app.quit_calls
    env.pool.run()
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)


@pytest.mark.parametrize("failure", ["publication", "launch_return", "wrapper_return"])
def test_close_loss_keeps_exact_job_without_duplicate_close(qapp, monkeypatch, failure):
    owner = ObservedOwner()
    participant, harness = compose(qapp, owner)
    allowed = Event()
    if failure == "publication":
        original = participant._publish_close_result
        def publish(job):
            if not allowed.is_set():
                raise RuntimeError("synthetic publication loss")
            original(job)
        monkeypatch.setattr(participant, "_publish_close_result", publish)
    elif failure == "launch_return":
        original = Thread.start
        def start_thread(thread):
            original(thread)
            raise RuntimeError("synthetic start return loss")
        monkeypatch.setattr(Thread, "start", start_thread)
    else:
        original = participant._run_close
        def delayed_return(job):
            original(job)
            assert allowed.wait(5)
        monkeypatch.setattr(participant, "_run_close", delayed_return)
    try:
        start(participant, harness)
        assert owner.store.entered.wait(2)
        for _ in range(4):
            participant.drive()
            harness.scheduler.run_all()
        assert owner.store.calls == 1
        job = next(iter(participant._jobs.values()))
        if failure != "launch_return":
            assert not harness.app.quit_calls
        if failure == "wrapper_return":
            assert job.call.physically_returned and not job.physically_returned
        allowed.set()
        wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
        assert next(iter(participant._jobs.values())) is job and owner.store.calls == 1
    finally:
        allowed.set()


def test_close_failure_redrives_same_job_after_physical_return(qapp):
    owner = ObservedOwner()
    failures = [True]
    def fail_once():
        if failures.pop() if failures else False:
            raise RuntimeError("synthetic physical close failure")
    owner.store.hook = fail_once
    participant, harness = compose(qapp, owner)
    start(participant, harness)
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert len(participant._jobs) == 1 and owner.store.calls == 2


def test_close_during_gui_event_loop_does_not_block(qapp):
    owner = ObservedOwner()
    owner.store.release.clear()
    participant, harness = compose(qapp, owner)
    ticks = []
    timer = QTimer()
    timer.timeout.connect(lambda: ticks.append(get_ident()))
    timer.start(1)
    try:
        start(participant, harness)
        assert owner.store.entered.wait(2)
        assert participant._jobs[owner.store].thread.is_alive()
        ticks.clear()
        wait_for_gui_tick(ticks)
        assert ticks and not harness.app.quit_calls
        assert all(t == get_ident() for t in ticks)
    finally:
        timer.stop()
        owner.store.release.set()
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)


@pytest.mark.parametrize("point", ["queued", "state", "authorize", "close"])
def test_late_generation_and_reentry_defers_quit(qapp, monkeypatch, point):
    owner = ObservedOwner(CloseStore(closed=True))
    participant, harness = compose(qapp, owner)
    fired = False
    def late():
        nonlocal fired
        if fired:
            return
        fired = True
        owner.value = replace(owner.value, pending_handoffs=1,
                              obligation_generation=owner.value.obligation_generation + 1)
        harness.coordinator.request_close()
        harness.coordinator.schedule_reevaluation()
    if point == "state":
        harness.coordinator.state_changed.connect(lambda state: late() if state is AppCloseState.QUIT_REQUESTED else None)
    elif point in ("authorize", "close"):
        method = "authorize_final_close" if point == "authorize" else "close"
        original = getattr(harness.window, method)
        monkeypatch.setattr(harness.window, method, lambda: (original(), late()))
    harness.coordinator.request_close()
    # First evaluation starts the exact close job. Let it settle, then stop
    # between evaluation and queued quit instead of consuming all callbacks.
    deadline = monotonic() + 5
    while not harness.coordinator._quit_scheduled and monotonic() < deadline:
        participant.drive()
        if harness.scheduler.soon:
            harness.scheduler.run_next()
        QTest.qWait(1)
    assert harness.coordinator._quit_scheduled
    if point == "queued":
        late()
    harness.scheduler.run_all()
    assert fired and not harness.app.quit_calls
    owner.value = replace(owner.value, pending_handoffs=0, obligation_generation=owner.value.obligation_generation + 1)
    participant.notify_progress()
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    harness.coordinator.request_close()
    harness.scheduler.run_all()
    assert harness.app.quit_calls == 1


@pytest.mark.parametrize("owner_name", ["chat", "pipeline", "queue", "player", "tts", "registry"])
def test_storage_settled_still_requires_runtime_barriers(qapp, owner_name):
    owner = ObservedOwner()
    participant = PersistenceShutdownParticipant([PersistenceShutdownRegistration(owner)])
    harness = make_harness(qapp, persistence=participant,
                           blocked_owner=owner_name, registry_exists=owner_name == "registry")
    start(participant, harness)
    wait_for(participant, harness, lambda: participant.observe().settled)
    assert not harness.app.quit_calls
    if owner_name == "registry":
        harness.tts.registry_safe = True
        harness.tts.quiescence_changed.emit()
    else:
        getattr(harness, "window" if owner_name == "chat" else owner_name).complete()
    harness.scheduler.run_all()
    assert harness.app.quit_calls == 1


def test_observation_failure_is_sanitized_blocked_and_recovers(qapp, caplog):
    owner = ObservedOwner()
    owner.fail_observation = True
    participant, harness = compose(qapp, owner)
    start(participant, harness)
    assert not harness.app.quit_calls and not owner.store.calls
    assert "persistence.observation" in harness.coordinator.blocking_owners
    assert "synthetic private text" not in caplog.text
    owner.fail_observation = False
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)


def test_observation_failure_still_allows_canonical_mandatory_cleanup(qapp):
    owner = ObservedOwner(CloseStore(phase=StoragePhase.FAILED), unresolved_logical_tickets=1)
    owner.fail_observation = True
    participant, harness = compose(qapp, owner)
    start(participant, harness)
    assert owner.store.entered.wait(2)
    deadline = monotonic() + 3
    while not owner.store.closed and monotonic() < deadline:
        QTest.qWait(1)
    assert owner.store.closed and not harness.app.quit_calls
    owner.fail_observation = False
    participant.drive()
    assert "persistence.logical" in participant.observe().blockers
    assert owner.store.calls == 1


def test_notification_publication_failure_retains_responsibility(qapp, monkeypatch):
    owner = ObservedOwner()
    participant, harness = compose(qapp, owner)
    original = participant._publish_progress
    monkeypatch.setattr(participant, "_publish_progress", lambda: (_ for _ in ()).throw(RuntimeError()))
    start(participant, harness)
    assert not harness.app.quit_calls and participant.observe().pending_notifications
    monkeypatch.setattr(participant, "_publish_progress", original)
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert owner.store.calls == 1


def test_exact_registration_and_adapter_driver_no_independent_core_drive(qapp, monkeypatch):
    env = setup(ShutdownStore())
    participant = PersistenceShutdownParticipant([PersistenceShutdownRegistration(env.core, env.adapter)])
    participant.register(PersistenceShutdownRegistration(env.core, env.adapter))
    assert len(participant._registrations) == 1
    with pytest.raises(ValueError):
        participant.register(PersistenceShutdownRegistration(env.core))
    with pytest.raises(ValueError):
        participant.register(PersistenceShutdownRegistration(ObservedOwner(), env.adapter))
    drives = []
    monkeypatch.setattr(env.adapter, "advance", lambda: drives.append("adapter"))
    monkeypatch.setattr(env.core, "advance", lambda: pytest.fail("independent core driver"))
    participant.begin_shutdown()
    participant.drive()
    assert drives == ["adapter"]
    with pytest.raises(ValueError):
        participant.register(PersistenceShutdownRegistration(env.core, env.adapter))


def test_body_free_observation_is_read_only_and_exposes_no_delivery(qapp, monkeypatch):
    env = setup(ShutdownStore())
    prepare(env)
    env.adapter.shutdown()
    env.adapter.advance()
    monkeypatch.setattr(env.adapter, "advance", lambda: pytest.fail("observation drove execution"))
    env.adapter._advance_requested = True
    observation = env.adapter.observe_shutdown()
    assert type(observation) is ChatExecutionShutdownObservation
    assert env.adapter.observe_shutdown() == observation
    assert env.adapter._advance_requested and observation.pending_actions == 1
    assert all(type(v) in (bool, int) for v in (getattr(observation, f) for f in observation.__dataclass_fields__))
    import app.services.persistence_shutdown as module
    tree = ast.parse(inspect.getsource(module))
    assert not any(isinstance(n, ast.Attribute) and n.attr in
                   ("_executions", "_continuations", "_candidate", "_delivery") for n in ast.walk(tree))


def test_default_application_remains_legacy():
    from app import main
    tree = ast.parse(inspect.getsource(main))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    close = next(n for n in calls if isinstance(n.func, ast.Name) and n.func.id == "AppCloseCoordinator")
    assert not any(k.arg == "persistence" for k in close.keywords)


def test_duplicate_shutdown_and_notifications_keep_single_close_and_quit(qapp):
    owner = ObservedOwner()
    owner.store.release.clear()
    participant, harness = compose(qapp, owner)
    try:
        start(participant, harness)
        assert owner.store.entered.wait(2)
        for _ in range(20):
            participant.begin_shutdown()
            participant.notify_progress()
            harness.coordinator.request_close()
            participant.drive()
            harness.scheduler.run_all()
        assert owner.store.calls == 1 and not harness.app.quit_calls
    finally:
        owner.store.release.set()
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    for _ in range(10):
        participant.notify_progress()
        harness.coordinator.request_close()
    QTest.qWait(5)
    harness.scheduler.run_all()
    assert owner.store.calls == harness.app.quit_calls == 1


def test_settled_adapter_reentrant_shutdown_advance_and_rejected_prepare_allow_quit(qapp):
    env = setup(ShutdownStore())
    prepare(env)
    participant, harness = compose(qapp, env.core, env.adapter)
    callbacks = []
    def duplicate_operations(state):
        if state is AppCloseState.QUIT_REQUESTED:
            before = env.adapter.observe_shutdown()
            for _ in range(3):
                env.adapter.shutdown()
                env.adapter.advance()
                with pytest.raises(PersistenceAdmissionClosed):
                    prepare(env)
            assert env.adapter.observe_shutdown() == before
            callbacks.append(state)
    harness.coordinator.state_changed.connect(duplicate_operations)
    start(participant, harness)
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert callbacks == [AppCloseState.QUIT_REQUESTED] and env.store.close_calls == 1


def test_temporary_sqlite_terminal_commit_precedes_owner_thread_close(tmp_path, qapp, monkeypatch):
    from app.services import conversation_store as storage
    close_threads, release_threads = [], []
    connect = storage._connect
    class Connection:
        def __init__(self, inner):
            self.inner = inner
        def __getattr__(self, name):
            return getattr(self.inner, name)
        def close(self):
            self.inner.close()
            close_threads.append(QThread.currentThread())
    monkeypatch.setattr(storage, "_connect", lambda *a, **kw: Connection(connect(*a, **kw)))
    release = storage._ExclusiveOwner.release
    def record_release(exclusive):
        release(exclusive)
        release_threads.append(QThread.currentThread())
    monkeypatch.setattr(storage._ExclusiveOwner, "release", record_release)
    store = ConversationStore(app_root=tmp_path / "PuellaPartner")
    assert store.start().result(5).ready
    store.create_conversation(CreateConversationCommand(store.store_id, CID, "character", 100)).future.result(5)
    env = setup(store)
    execution = prepare(env)
    participant, harness = compose(qapp, env.core, env.adapter)
    try:
        start(participant, harness)
        wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
        assert store.observe().physically_closed and participant.observe().settled
        with sqlite3.connect(tmp_path / "PuellaPartner/conversations/conversations.sqlite3") as db:
            assert db.execute("SELECT status, reason_code FROM turns").fetchone() == ("INTERRUPTED", "app_shutdown")
        assert env.core.inspect(execution.ticket).retired
        assert not env.provider.calls and not env.pool.jobs
        assert close_threads == release_threads == [store._thread]
        assert store._thread.isFinished()
        job = participant._jobs[store]
        assert job.physically_returned and job.settled and job.attempts == 1
    finally:
        store.close()


def test_retry_deadline_is_driven_by_core_without_early_close(qapp):
    now = [10.0]
    store = ShutdownStore(initial=[(D.NOT_COMMITTED, facts(WriteFailureCategory.BUSY))])
    env = setup(store, owner_kwargs={"monotonic_clock": lambda: now[0]})
    execution = prepare(env)
    participant, harness = compose(qapp, env.core, env.adapter, monotonic_clock=lambda: now[0])
    start(participant, harness)
    assert env.adapter.next_retry_at() == pytest.approx(10.1)
    for _ in range(4):
        participant.drive()
    assert len(store.initial_commands) == 1 and not store.close_calls
    now[0] = 10.1
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert len(store.initial_commands) == 2
    assert env.core.inspect(execution.ticket).initial_additional_retries == 1
    assert store.close_calls == 1


def test_undeliverable_overdue_deadline_does_not_create_one_ms_busy_loop(qapp):
    owner = ObservedOwner(unresolved_logical_tickets=1, retry_or_reconciliation_pending=True)
    owner.next_retry_at = lambda: 0.0
    participant, harness = compose(qapp, owner)
    start(participant, harness)
    for _ in range(8):
        participant.drive()
    assert participant._timer.remainingTime() > 100
    assert not harness.app.quit_calls and not owner.store.calls


def test_generation_change_without_new_blocker_invalidates_queued_quit(qapp):
    owner = ObservedOwner(CloseStore(closed=True))
    participant, harness = compose(qapp, owner)
    harness.coordinator.request_close()
    deadline = monotonic() + 5
    while not harness.coordinator._quit_scheduled and monotonic() < deadline:
        participant.drive()
        if harness.scheduler.soon:
            harness.scheduler.run_next()
        QTest.qWait(1)
    assert harness.coordinator._quit_scheduled
    owner.value = replace(owner.value, obligation_generation=1)
    harness.scheduler.run_next()
    assert not harness.app.quit_calls
    harness.scheduler.run_all()
    assert harness.app.quit_calls == 1


def test_gui_keeps_progress_while_close_waits_on_serial_lock(tmp_path, qapp):
    store = ConversationStore(app_root=tmp_path / "PuellaPartner")
    assert store.start().result(5).ready
    owner = TurnPersistenceOwner(store)
    participant, harness = compose(qapp, owner)
    ticks = []
    timer = QTimer()
    timer.timeout.connect(lambda: ticks.append(True))
    timer.start(1)
    store._close_serial.acquire()  # independent fault: physical API waits
    try:
        start(participant, harness)
        assert participant._jobs[store].thread.is_alive()
        ticks.clear()
        wait_for_gui_tick(ticks)
        assert ticks and not harness.app.quit_calls and not store.observe().physically_closed
    finally:
        store._close_serial.release()
        timer.stop()
    try:
        wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    finally:
        store.close()


def test_close_reservation_failure_redrives_same_job_before_start(qapp, monkeypatch):
    owner = ObservedOwner()
    participant, harness = compose(qapp, owner)
    launch = participant._launch_close
    failures = [True]
    def lose_before_start(job):
        if failures.pop() if failures else False:
            raise MemoryError("synthetic pre-start allocation failure")
        launch(job)
    monkeypatch.setattr(participant, "_launch_close", lose_before_start)
    start(participant, harness)
    job = next(iter(participant._jobs.values()))
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert participant._jobs[owner.store] is job and owner.store.calls == 1


def test_all_shutdown_latches_precede_reentrant_claim_callbacks(qapp):
    first, second = ObservedOwner(), ObservedOwner()
    participant = PersistenceShutdownParticipant([PersistenceShutdownRegistration(first), PersistenceShutdownRegistration(second)])
    shutdown = first.shutdown
    def reentrant_claim():
        assert first.value.new_admission_closed and second.value.new_admission_closed
        participant.drive()
        shutdown()
    first.shutdown = reentrant_claim
    harness = make_harness(qapp, persistence=participant)
    start(participant, harness)
    wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
    assert first.store.calls == second.store.calls == 1


@pytest.mark.parametrize("owner_settlement_delayed", [False, True])
@pytest.mark.parametrize("close_delay", ["none", "wrapper_return", "publication"])
def test_real_unknown_inspection_residual_pending_stays_read_only_blocked(
        tmp_path, qapp, monkeypatch, owner_settlement_delayed, close_delay):
    armed = [False]
    uncertain_commit(monkeypatch, armed)
    source = ConversationStore(app_root=tmp_path / "PuellaPartner")
    assert source.start().result(5).ready
    source.create_conversation(CreateConversationCommand(source.store_id, CID, "character", 100)).future.result(5)
    core = TurnPersistenceOwner(source)
    settlement_held = [owner_settlement_delayed]
    acknowledge = source.acknowledge_turn_result
    def held_acknowledgement(*args, **kwargs):
        if settlement_held[0]:
            raise MemoryError("synthetic owner attempt settlement delay")
        return acknowledge(*args, **kwargs)
    monkeypatch.setattr(source, "acknowledge_turn_result", held_acknowledgement)
    armed[0] = True
    ticket = core.prepare(conversation_id=CID, character_id="character", user_text="synthetic input",
                          instructions="synthetic persona", request_owner=object(), accepted_at_us=101)
    participant, harness = compose(qapp, core)
    close_held, release_close = Event(), Event()
    if close_delay == "wrapper_return":
        run_close = participant._run_close
        def held_return(job):
            run_close(job)
            if job.store is source:
                close_held.set()
                assert release_close.wait(5)
        monkeypatch.setattr(participant, "_run_close", held_return)
    elif close_delay == "publication":
        publish = participant._publish_close_result
        def held_publication(job):
            if job.store is source and not release_close.is_set():
                close_held.set()
                raise MemoryError("synthetic close result publication delay")
            publish(job)
        monkeypatch.setattr(participant, "_publish_close_result", held_publication)

    def close_job_settled(store):
        job = participant._jobs.get(store)
        # QThread close and attempt handoff can precede close API completion,
        # exact Python thread return, result publication, and a successful retry.
        return (job is not None and job.physically_returned and job.call.succeeded
                and job.published and job.settled
                and store.phase is StoragePhase.CLOSED and store.observe().physically_closed)

    inspector = None
    try:
        start(participant, harness)
        if owner_settlement_delayed:
            wait_for(participant, harness, lambda: source.observe().physically_closed
                     and bool(core.inspect(ticket).initial_receipts))
            attempts = core.inspect(ticket).physical_attempts
            assert not (attempts and all(attempt.complete for attempt in attempts))
            inspector = ConversationStore(app_root=source._app_root)
            with pytest.raises(ValueError, match="original attempt settlement"):
                core.request_reconciliation(ticket, PersistenceOperation.INITIAL, inspector)
            if close_delay != "none":
                wait_for(participant, harness, close_held.is_set)
            settlement_held[0] = False
        def original_attempt_settled():
            observation = core.inspect(ticket)
            return (source.observe().physically_closed and bool(observation.initial_receipts)
                    and bool(observation.physical_attempts)
                    and all(attempt.complete for attempt in observation.physical_attempts)
                    and core.observe().pending_physical_work == 0)
        wait_for(participant, harness, original_attempt_settled)
        if close_delay != "none":
            wait_for(participant, harness, close_held.is_set)
            job = participant._jobs[source]
            assert not close_job_settled(source)
            assert participant.observe().pending_close_jobs == 1 and not harness.app.quit_calls
            if close_delay == "wrapper_return":
                assert job.call.physically_returned and not job.physically_returned
            else:
                assert job.physically_returned and not job.published
            release_close.set()
        wait_for(participant, harness, lambda: original_attempt_settled() and close_job_settled(source))
        original = core.inspect(ticket).initial_receipts[0]
        assert original.attempt_durability is D.UNKNOWN and not harness.app.quit_calls
        if inspector is None:
            inspector = ConversationStore(app_root=source._app_root)
        assert not inspector.start_initial_inspection(source, original).result(5).ready
        assert inspector.phase is StoragePhase.INSPECTION
        database = source._app_root / "conversations/conversations.sqlite3"
        before = database.read_bytes()
        core.request_reconciliation(ticket, PersistenceOperation.INITIAL, inspector)
        participant.notify_progress()
        wait_for(participant, harness, lambda: close_job_settled(inspector))
        participant.drive()
        assert core.inspect(ticket).block is PersistenceBlock.STORAGE_GATE
        assert core.observe().unresolved_logical_tickets == 1 and not harness.app.quit_calls
        assert core.inspect(ticket).initial_receipts == (original,)
        assert not core.inspect(ticket).terminal_receipts and database.read_bytes() == before
    finally:
        release_close.set()
        settlement_held[0] = False
        core.advance()
        for job in participant._jobs.values():
            if job.thread is not None:
                job.thread.join(5)
                assert not job.thread.is_alive()
        if inspector is not None:
            inspector.close()
        source.close()
