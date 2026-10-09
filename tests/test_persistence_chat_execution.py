"""独立 adapter の観測可能な契約。実 OpenAI/GPU/TTS は使用しない。"""

from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Thread
from time import monotonic
from types import SimpleNamespace
import sqlite3

import pytest
from PySide6.QtCore import Qt

from app.models.character_activation import CharacterActivationPlan
from app.models.chat_execution import ChatExecutionEvent, ChatExecutionEventKind as E, ResponseCompleteness as C
from app.models.chat_submission import ChatSubmission
from app.models.chat_timing import ChatTimingMetrics
from app.models.conversation import Conversation, ConversationState, TurnState
from app.models.conversation_create import AttemptDurability as D, CreateConversationCommand
from app.models.persistence import LogicalOutcome, Materialization, PersistenceBlock, PersistenceOperation, StopCause
from app.models.storage_progress import WriteFailureCategory
from app.services.activation_owned_chat import ActivationOwnedChatRequestRegistry
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.conversation_store import ConversationStore
from app.services.openai_chat_service import OpenAIChatResult, OpenAIChatService, OpenAIChatServiceCancelled
from app.services.persistence_chat_execution import ChatExecutionFence, PersistenceChatExecutionAdapter
from app.services.turn_persistence import PersistenceAdmissionClosed, TurnPersistenceOwner
from app.workers.chat_worker import ChatWorker
from app.workers.chat_worker_runner import ChatWorkerDispatchRejected, ChatWorkerRunner
from app.workers.chat_delivery_executor import ReceiptExecutor, Acceptance

from test_turn_persistence import CID, FakeStore, facts, uncertain_commit


class GuardedStore(FakeStore):
    def _execution_admission_open_locked(self, store_id):
        return self.open and self.store_id == store_id

    def execution_admission_current_locked(self, store_id, attempts, *, mismatch_state):
        return self._execution_admission_open_locked(store_id) and not mismatch_state.evidence_mismatch

    @contextmanager
    def provider_entry_guard(self, store_id, attempts, *, mismatch_state):
        for aid, identity, recipient in attempts:
            self.check_turn_evidence(aid, identity)
        yield self.open and self.store_id == store_id


class ManualPool(ReceiptExecutor):
    def __init__(self):
        super().__init__()
        self.jobs = []
        self.error = None

    def start(self, job):
        if self.error:
            if isinstance(self.error, ChatWorkerDispatchRejected):
                # This fake positively knows it has not queued or run anything.
                ticket = self._exact(job._executor_reservation)
                ticket.acceptance = Acceptance.REJECTED
            raise self.error
        self._accepted(self._exact(job._executor_reservation))
        self.jobs.append(job)

    def submit(self, reservation):
        ticket = self._claim(reservation)
        if ticket is not None:
            self.start(ticket.target)

    def deliver(self, job):
        """Configured fake executor, outside the actual accepted run frame."""
        failed = True
        try:
            result = job.run()
            failed = False
            return result
        finally:
            self.publish_return(job._executor_reservation)
            if not failed:
                self.notify(job._executor_reservation)

    def _dispose(self, ticket):
        # The test fixture takes ownership of probe objects for late/stale
        # fault injection. It releases them at teardown, after actual return.
        ticket.target = ticket.notify = None
        ticket.cleanup_done = True
        self._generation += 1

    def run(self):
        self.deliver(self.jobs.pop(0))


class Provider:
    accepts_new_requests = True

    def __init__(self, result=None, error=None, hook=None):
        self.calls = []
        self.result = result or OpenAIChatResult("final", ChatTimingMetrics(), C.COMPLETE)
        self.error, self.hook = error, hook

    def stream_snapshot_with_metrics(self, snapshot, *, on_delta, is_cancelled):
        self.calls.append(snapshot)
        if self.hook:
            self.hook()
        if self.error:
            raise self.error
        if is_cancelled():
            raise OpenAIChatServiceCancelled()
        on_delta("synthetic delta")
        return self.result


def setup(store=None, *, provider=None, owner_kwargs=None, **kwargs):
    store = store or GuardedStore()
    core = TurnPersistenceOwner(store, **(owner_kwargs or {}))
    coordinator = CharacterActivationCoordinator()
    activation = coordinator.accept(CharacterActivationPlan("character", "Name", "accepted persona", None, None)).attempt
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    request = registry.accept(activation, request_id="exact-request")
    assert request is not None
    pool = ManualPool()
    runner = ChatWorkerRunner(thread_pool=pool)
    provider = provider or Provider()
    adapter = PersistenceChatExecutionAdapter(core, registry, provider, runner, **kwargs)
    return SimpleNamespace(store=store, core=core, coordinator=coordinator, registry=registry,
                           request=request, pool=pool, runner=runner, provider=provider, adapter=adapter)


def prepare(env, **kwargs):
    return env.adapter.prepare(
        env.request, ChatSubmission(1, "accepted input", 7),
        Conversation(CID, "character", ConversationState.LIVE),
        predecessor_resolved=kwargs.pop("predecessor_resolved", True),
        fence=kwargs.pop("fence", ChatExecutionFence()), accepted_at_us=101, **kwargs,
    )


def drive(env, predicate, timeout=5):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        env.adapter.advance()
        if predicate():
            return
        Event().wait(.001)
    raise AssertionError(f"no progress: {env.core.observe()}")


@pytest.fixture
def sqlite_store(tmp_path, qapp):
    store = ConversationStore(app_root=tmp_path / "PuellaPartner")
    assert store.start().result(5).ready
    store.create_conversation(CreateConversationCommand(store.store_id, CID, "character", 100)).future.result(5)
    yield store
    store.close()


def test_one_turn_sqlite_initial_snapshot_entry_final_terminal(sqlite_store, qapp):
    env = setup(sqlite_store)
    execution = prepare(env)
    assert env.provider.calls == [] and env.pool.jobs == [] and execution.worker is None
    drive(env, lambda: bool(env.pool.jobs))
    snapshot = execution.snapshot
    assert snapshot.current_user_text == "accepted input" and snapshot.instructions == "accepted persona"
    assert env.core.snapshot_for(execution.ticket, env.request) is snapshot
    assert not env.core.provider_entered(execution.ticket)
    env.pool.run()
    assert env.provider.calls == [snapshot]
    assert execution.control.provider_entry_committed and env.core.provider_entered(execution.ticket)
    decision = env.core.inspect(execution.ticket).semantic
    assert decision.state is TurnState.SUCCEEDED
    assert decision.context_sha256 == snapshot.context_sha256
    drive(env, lambda: execution.retired)
    assert env.core.inspect(execution.ticket).logical_outcome is LogicalOutcome.TERMINAL_COMMITTED
    with sqlite3.connect(sqlite_store._app_root / "conversations/conversations.sqlite3") as db:
        assert db.execute("SELECT status, user_text, assistant_text FROM turns").fetchone() == ("SUCCEEDED", "accepted input", "final")
    assert env.adapter.pending_worker_count() == 0


def test_initial_unsettled_starts_no_worker_provider_or_speech(qapp):
    store = GuardedStore()
    store.settled = False
    allocations = []
    env = setup(store, worker_factory=lambda *a, **k: allocations.append(k))
    execution = prepare(env)
    for _ in range(3):
        env.adapter.advance()
    assert not allocations and not env.provider.calls and not env.pool.jobs
    assert execution.worker is None


@pytest.mark.parametrize("case", ["unknown", "missing", "wrong", "mismatch", "unavailable", "closed"])
def test_initial_and_snapshot_prohibitions_call_provider_zero(qapp, monkeypatch, case):
    env = setup(GuardedStore(initial=[(D.UNKNOWN, None)]) if case == "unknown" else None)
    execution = prepare(env)
    if case in {"missing", "wrong", "mismatch"}:
        run = next(iter(env.store.runs.values()))
        original = run["result"]
        if case == "missing":
            corrupt = replace(original, history_input=None)
        elif case == "wrong":
            corrupt = replace(original, history_input=replace(original.history_input, attempt_id="f" * 32))
        else:
            corrupt = replace(original, receipt=replace(original.receipt, actual_store_id="d" * 32))
        run["result"] = corrupt
        with run["future"]._condition:
            run["future"]._result = corrupt
    if case == "unavailable":
        monkeypatch.setattr(env.core, "_build_snapshot", lambda *a: (_ for _ in ()).throw(RuntimeError()))
    if case == "closed":
        env.store.open = False
    for _ in range(4):
        env.adapter.advance()
    assert env.provider.calls == [] and env.pool.jobs == [] and execution.worker is None
    if case in {"missing", "wrong", "mismatch"}:
        assert env.core.inspect(execution.ticket).block is PersistenceBlock.EVIDENCE_MISMATCH


def test_nonready_and_inspection_store_fail_preparation(qapp):
    env = setup()
    env.store.open = False
    with pytest.raises(PersistenceAdmissionClosed):
        prepare(env)
    assert env.provider.calls == [] and env.store.initial_commands == []


def test_predecessor_and_nonlive_binding_fail_closed(qapp):
    env = setup()
    with pytest.raises(ValueError, match="predecessor"):
        prepare(env, predecessor_resolved=False)
    with pytest.raises(ValueError, match="LIVE"):
        env.adapter.prepare(env.request, ChatSubmission(1, "input", 1),
                            Conversation(CID, "character", ConversationState.DELETED),
                            predecessor_resolved=True, fence=ChatExecutionFence())
    assert env.provider.calls == [] and env.store.initial_commands == []


@pytest.mark.parametrize("category", [WriteFailureCategory.BUSY, WriteFailureCategory.LOCKED])
def test_retry_deadlines_and_budget_are_owned_only_by_core(qapp, category):
    clock = [0.0]
    env = setup(GuardedStore(initial=[(D.NOT_COMMITTED, facts(category))] * 3),
                owner_kwargs={"monotonic_clock": lambda: clock[0]})
    execution = prepare(env)
    env.adapter.advance()
    assert env.adapter.next_retry_at() == .1
    clock[0] = .099
    env.adapter.advance()
    assert len(env.store.initial_commands) == 1
    clock[0] = .1
    env.adapter.advance()
    env.adapter.advance()
    assert env.adapter.next_retry_at() == .6
    clock[0] = .6
    env.adapter.advance()
    env.adapter.advance()
    assert env.adapter.next_retry_at() is None
    assert len(env.store.initial_commands) == 3
    assert env.core.inspect(execution.ticket).initial_additional_retries == 2
    assert env.core.inspect(execution.ticket).semantic.reason_code == "initial_save_failed"
    assert env.provider.calls == []


@pytest.mark.parametrize("action", ["stop", "gate", "activation", "fence", "release", "shutdown", "cancel"])
def test_reentrant_authorization_never_leaves_entered_evidence(qapp, action):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()

    class ReentrantProvider(Provider):
        @property
        def accepts_new_requests(self):
            actions = {"stop": execution.control.request_stop, "gate": env.adapter._gate.close,
                       "activation": lambda: env.request.admission.close(env.request.activation_id),
                       "fence": execution.fence.revoke, "release": lambda: env.registry.release(env.request),
                       "shutdown": env.adapter.shutdown, "cancel": lambda: env.adapter.cancel(execution)}
            actions[action]()
            return True

    execution.worker.service = env.adapter.service = ReentrantProvider()
    env.pool.run()
    assert execution.worker.service.calls == []
    assert not execution.control.provider_entry_committed
    assert not env.core.provider_entered(execution.ticket)


@pytest.mark.parametrize("action", ["stop", "gate", "activation", "fence", "shutdown"])
def test_reentry_during_persistence_validation_rechecks_runtime_leaf(qapp, monkeypatch, action):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    original = env.store.check_turn_evidence
    def check(*a, **k):
        original(*a, **k)
        {"stop": execution.control.request_stop, "gate": env.adapter._gate.close,
         "activation": lambda: env.request.admission.close(env.request.activation_id),
         "fence": execution.fence.revoke, "shutdown": env.adapter.shutdown}[action]()
    monkeypatch.setattr(env.store, "check_turn_evidence", check)
    env.pool.run()
    assert not env.provider.calls and not env.core.provider_entered(execution.ticket)
    assert not execution.control.provider_entry_committed


def test_duplicate_entry_and_signals_do_not_create_second_terminal(qapp):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    assert env.adapter.enter(execution)
    assert not env.adapter.enter(execution)
    result = OpenAIChatResult("final", ChatTimingMetrics(), C.COMPLETE)
    event = ChatExecutionEvent(E.FINAL, result)
    execution.worker._publish_semantic_event(event)
    winner = env.core.inspect(execution.ticket).semantic
    execution.worker._publish_semantic_event(event)
    execution.worker._publish_semantic_event(ChatExecutionEvent(E.FINISHED))
    assert env.core.inspect(execution.ticket).semantic is winner
    assert len(env.store.terminal_commands) == 0
    env.adapter.advance()
    assert len(env.store.terminal_commands) == 1


@pytest.mark.parametrize("fact,text,reason", [
    (C.COMPLETE, "valid", None), (C.INCOMPLETE, "partial", "provider_incomplete"),
    (C.INVALID, "text", "provider_result_invalid"), (C.UNVERIFIED, "text", "provider_result_invalid"),
    (C.EMPTY, "", "provider_empty_result"), (C.ERROR, "text", "provider_error"),
    (C.COMPLETE, "  ", "provider_empty_result"), (C.COMPLETE, "\ud800", "provider_result_invalid"),
])
def test_typed_final_outcome(qapp, fact, text, reason):
    env = setup(provider=Provider(OpenAIChatResult(text, ChatTimingMetrics(), fact)))
    execution = prepare(env)
    env.adapter.advance()
    env.pool.run()
    decision = env.core.inspect(execution.ticket).semantic
    assert decision.state is (TurnState.SUCCEEDED if reason is None else TurnState.FAILED)
    assert decision.reason_code == reason
    env.adapter.advance()
    assert len(env.store.terminal_commands) == 1


def test_provider_exception_is_typed_failure_without_message_parsing(qapp):
    env = setup(provider=Provider(error=RuntimeError("synthetic error text")))
    execution = prepare(env)
    env.adapter.advance()
    env.pool.run()
    assert env.core.inspect(execution.ticket).semantic.reason_code == "provider_error"


@pytest.mark.parametrize("kind", ["allocation", "dispatch"])
def test_preparation_failure_is_rejected(qapp, kind):
    def fail(*a, **k):
        raise RuntimeError("synthetic allocation failure")
    env = setup(**({"worker_factory": fail} if kind == "allocation" else {}))
    if kind == "dispatch":
        env.pool.error = ChatWorkerDispatchRejected("synthetic dispatch failure")
    execution = prepare(env)
    env.adapter.advance()
    decision = env.core.inspect(execution.ticket).semantic
    assert decision.state is TurnState.REJECTED
    assert decision.reason_code == f"worker_{kind}_failed"
    assert not env.provider.calls
    # A generic factory failure cannot prove that no worker was allocated.
    assert execution.physical_returned is (kind == "dispatch")


@pytest.mark.parametrize("winner", ["cancel", "superseded", "shutdown", "final"])
def test_first_winner_late_final_cancel_shutdown(qapp, winner):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    assert env.adapter.enter(execution)
    event = ChatExecutionEvent(E.FINAL, OpenAIChatResult("final", ChatTimingMetrics(), C.COMPLETE))
    actions = {"cancel": lambda: env.adapter.cancel(execution),
               "superseded": lambda: env.adapter.cancel(execution, StopCause.SUPERSEDED),
               "shutdown": env.adapter.shutdown,
               "final": lambda: execution.worker._publish_semantic_event(event)}
    actions[winner]()
    decision = env.core.inspect(execution.ticket).semantic
    for action in actions.values():
        action()
    assert env.core.inspect(execution.ticket).semantic is decision
    env.adapter.advance()
    assert len(env.store.terminal_commands) == 1


def test_shutdown_initial_wait_late_commit_preserves_interrupted(qapp):
    env = setup()
    env.store.settled = False
    execution = prepare(env)
    env.adapter.shutdown()
    decision = env.core.inspect(execution.ticket).semantic
    assert decision.state is TurnState.INTERRUPTED and decision.context_sha256 is None
    with pytest.raises(PersistenceAdmissionClosed):
        prepare(env)
    env.adapter.advance()
    env.store.settled = True
    env.adapter.advance()
    assert env.store.terminal_commands[0].terminal_state is TurnState.INTERRUPTED
    assert env.core.inspect(execution.ticket).semantic is decision
    assert not env.provider.calls and not env.pool.jobs


def test_semantic_claim_precedes_external_callback_and_failure_redrives(qapp):
    calls = []
    def callback(execution, decision):
        assert env.core.inspect(execution.ticket).semantic is decision
        calls.append(decision)
        env.adapter.cancel(execution)
        if len(calls) == 1:
            raise RuntimeError("synthetic UI failure")
    env = setup(on_terminal=callback)
    execution = prepare(env)
    env.adapter.advance()
    env.pool.run()
    env.adapter.advance()
    assert not execution.notified
    env.adapter.advance()
    assert execution.notified and calls[0] is calls[1]
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.SUCCEEDED


def test_semantic_bridge_failure_retains_same_event_before_finished(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    complete = env.core.complete_final
    monkeypatch.setattr(env.core, "complete_final", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    env.pool.run()
    events = execution.worker.pending_semantic_events()
    assert len(events) == 2 and events[0].kind is E.FINAL
    assert env.core.inspect(execution.ticket).semantic is None
    env.adapter.advance()
    assert execution.worker.pending_semantic_events() == events
    monkeypatch.setattr(env.core, "complete_final", complete)
    env.adapter.advance()
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.SUCCEEDED
    assert execution.worker.pending_semantic_events() == ()


def test_finished_signal_is_not_physical_runner_return(qapp):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    observed = []
    def finished(_):
        env.adapter.advance()
        observed.append((execution.physical_returned, env.adapter.pending_worker_count(), execution.retired))
    execution.worker.signals.finished.connect(finished, Qt.ConnectionType.DirectConnection)
    env.pool.run()
    assert observed == [(False, 1, False)]
    assert execution.physical_returned
    env.adapter.advance()
    assert execution.retired


def test_registry_retirement_failure_redrives_same_execution(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    env.pool.run()
    release = env.registry.release
    monkeypatch.setattr(env.registry, "release", lambda *a: (_ for _ in ()).throw(RuntimeError()))
    env.adapter.advance()
    assert not execution.retired and len(env.provider.calls) == 1
    monkeypatch.setattr(env.registry, "release", release)
    env.adapter.advance()
    assert execution.retired and len(env.provider.calls) == 1


def test_terminal_storage_failure_keeps_frozen_payload(qapp):
    env = setup(GuardedStore(terminal=[(D.NOT_COMMITTED, facts(WriteFailureCategory.OTHER_SQLITE))]))
    execution = prepare(env)
    env.adapter.advance()
    env.pool.run()
    payload = env.core.terminal_payload(execution.ticket)
    env.adapter.advance()
    env.adapter.shutdown()
    env.adapter.advance()
    assert env.core.terminal_payload(execution.ticket) is payload
    assert payload.assistant_text == "final" and payload.terminal_state is TurnState.SUCCEEDED
    assert not execution.retired


def test_default_composition_does_not_use_adapter():
    root = Path(__file__).resolve().parents[1]
    for name in ("app/main.py", "app/main_window.py"):
        source = (root / name).read_text(encoding="utf-8")
        assert "persistence_chat_execution" not in source
        assert "PersistenceChatExecutionAdapter" not in source


class ResponseStream:
    def __init__(self, final):
        self.final = final

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def __iter__(self):
        yield SimpleNamespace(type="response.output_text.delta", delta="delta cannot prove final")

    def get_final_response(self):
        return self.final


class SnapshotClient:
    def __init__(self, final):
        self.final, self.calls = final, []
        self.responses = self

    def with_options(self, **kwargs):
        assert kwargs == {"max_retries": 0}
        return self

    def stream(self, **kwargs):
        self.calls.append(kwargs)
        return ResponseStream(self.final)


def seed(core, text, reply):
    request = object()
    ticket = core.prepare(conversation_id=CID, character_id="character", user_text=text,
                          instructions="prior persona", request_owner=request, accepted_at_us=100)
    deadline = monotonic() + 5
    while core.snapshot_for(ticket, request) is None:
        assert monotonic() < deadline
        core.advance()
        Event().wait(.001)
    assert core.record_provider_entry(ticket, request)
    core.complete_final(ticket, request, reply, complete=True, exact_live=True)
    while not core.inspect(ticket).retired:
        assert monotonic() < deadline
        core.advance()
        Event().wait(.001)


def test_original_history_is_provider_input_despite_db_profile_ui_changes(sqlite_store, qapp, monkeypatch):
    client = SnapshotClient(SimpleNamespace(status="completed", output_text="provider final"))
    service = OpenAIChatService(client=client, instructions="mutable current persona")
    env = setup(sqlite_store, provider=service)
    seed(env.core, "prior user 1", "prior assistant 1")
    seed(env.core, "prior user 2", "prior assistant 2")
    execution = prepare(env)
    drive(env, lambda: bool(env.pool.jobs))
    snapshot = execution.snapshot
    assert [p.turn_seq for p in snapshot.historical_pairs] == [1, 2]
    with sqlite3.connect(sqlite_store._app_root / "conversations/conversations.sqlite3") as db:
        db.execute("DELETE FROM turns WHERE turn_seq < 3")
        db.execute("UPDATE conversations SET title='later title', revision=revision+1")
    service.instructions = "changed current profile"
    ui_input = ChatSubmission(2, "later editor text", 8)
    assert ui_input.user_text != snapshot.current_user_text
    def fail(*a, **k):
        raise AssertionError("history must not be reread")
    monkeypatch.setattr(sqlite_store, "read_context_history", fail)
    from app.services import conversation_store as storage
    monkeypatch.setattr(storage, "_history_rows", fail)
    env.pool.run()
    assert client.calls[0]["instructions"] == "accepted persona"
    assert client.calls[0]["input"] == [
        {"role": "user", "content": "prior user 1"},
        {"role": "assistant", "content": "prior assistant 1"},
        {"role": "user", "content": "prior user 2"},
        {"role": "assistant", "content": "prior assistant 2"},
        {"role": "user", "content": "accepted input"},
    ]
    assert execution.snapshot is snapshot
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.SUCCEEDED
    drive(env, lambda: execution.retired)


@pytest.mark.parametrize("status,text,error,expected", [
    ("completed", "final", None, C.COMPLETE), ("incomplete", "partial", None, C.INCOMPLETE),
    ("queued", "text", None, C.INCOMPLETE), ("completed", 10, None, C.INVALID),
    ("completed", "\ud800", None, C.INVALID), ("completed", "", None, C.EMPTY),
    ("completed", "  ", None, C.EMPTY), (None, "text", None, C.INVALID),
    ("failed", "text", None, C.ERROR), ("completed", "text", object(), C.ERROR),
])
def test_real_service_snapshot_path_has_typed_facts_and_no_delta_fallback(qapp, status, text, error, expected):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    client = SnapshotClient(SimpleNamespace(status=status, output_text=text, error=error))
    service = OpenAIChatService(client=client)
    deltas = []
    result = service.stream_snapshot_with_metrics(execution.snapshot, on_delta=deltas.append)
    assert result.completeness is expected
    assert deltas == ["delta cannot prove final"]
    if not isinstance(text, str):
        assert result.reply == ""
    else:
        assert result.reply == text
    assert client.calls[0]["input"] == [{"role": "user", "content": "accepted input"}]


def test_bound_worker_does_not_use_legacy_service_fallback(qapp):
    class LegacyOnly:
        def generate_reply(self, *a, **k):
            raise AssertionError("legacy fallback is prohibited")
    env = setup(provider=LegacyOnly())
    execution = prepare(env)
    env.adapter.advance()
    env.pool.run()
    assert env.core.inspect(execution.ticket).semantic.reason_code == "provider_error"


@pytest.mark.parametrize("shutdown", [False, True])
def test_cancel_after_entry_tracks_physical_worker_return(qapp, shutdown):
    entered, resume = Event(), Event()
    provider = Provider(hook=lambda: (entered.set(), resume.wait(3)))
    env = setup(provider=provider)
    execution = prepare(env)
    env.adapter.advance()
    thread = Thread(target=env.pool.run)
    thread.start()
    try:
        assert entered.wait(2)
        if shutdown:
            env.adapter.shutdown()
        else:
            env.adapter.cancel(execution, StopCause.SUPERSEDED)
        decision = env.core.inspect(execution.ticket).semantic
        assert decision.reason_code == ("app_shutdown" if shutdown else "superseded")
        env.adapter.advance()
        assert not execution.physical_returned and not execution.retired
        assert env.core.inspect(execution.ticket).logical_outcome is LogicalOutcome.TERMINAL_COMMITTED
    finally:
        resume.set()
        thread.join(3)
    assert not thread.is_alive()
    env.adapter.advance()
    assert execution.retired and env.core.inspect(execution.ticket).semantic is decision
    assert len(provider.calls) == 1


@pytest.mark.parametrize("action", ["stop", "gate", "activation", "fence", "shutdown"])
def test_stop_or_revoke_wins_before_worker_provider_entry(qapp, action):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    {"stop": execution.control.request_stop, "gate": env.adapter._gate.close,
     "activation": lambda: env.request.admission.close(env.request.activation_id),
     "fence": execution.fence.revoke, "shutdown": env.adapter.shutdown}[action]()
    env.pool.run()
    assert not env.provider.calls and not env.core.provider_entered(execution.ticket)


@pytest.mark.parametrize("action", ["activation", "fence", "shutdown", "cancel"])
def test_semantic_clock_reentrancy_rechecks_exact_live_final(qapp, action):
    armed = [False]
    def utc():
        if armed[0]:
            armed[0] = False
            {"activation": lambda: env.request.admission.close(env.request.activation_id),
             "fence": execution.fence.revoke, "shutdown": env.adapter.shutdown,
             "cancel": lambda: env.adapter.cancel(execution)}[action]()
        return 105
    env = setup(owner_kwargs={"utc_clock": utc})
    execution = prepare(env)
    env.adapter.advance()
    armed[0] = True
    env.pool.run()
    assert env.core.inspect(execution.ticket).semantic.state is not TurnState.SUCCEEDED


def test_shutdown_reentrant_initial_submission_retains_owner(qapp):
    env = setup()
    env.store.hook = lambda command: env.adapter.shutdown()
    execution = prepare(env)
    assert env.core.inspect(execution.ticket).semantic.state is TurnState.INTERRUPTED
    env.adapter.advance()
    assert len(env.store.initial_commands) == len(env.store.terminal_commands) == 1
    assert not env.provider.calls


def test_storage_retirement_failure_redrives_same_attempt(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    ack = env.store.acknowledge_turn_result
    def fail(*a, **k):
        raise RuntimeError("synthetic retirement failure")
    monkeypatch.setattr(env.store, "acknowledge_turn_result", fail)
    env.adapter.advance()
    assert execution.worker is None and len(env.store.initial_commands) == 1
    monkeypatch.setattr(env.store, "acknowledge_turn_result", ack)
    env.adapter.advance()
    env.pool.run()
    assert len(env.store.initial_commands) == 1
    assert len(env.provider.calls) == 1


def test_dispatch_return_loss_keeps_reserved_handle_until_runner_return(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    start = env.pool.start
    def uncertain(job):
        start(job)
        raise RuntimeError("synthetic return loss after dispatch")
    monkeypatch.setattr(env.pool, "start", uncertain)
    env.adapter.advance()
    assert execution.handle is not None and not execution.physical_returned
    assert env.runner.live_execution_count == 1
    assert env.core.inspect(execution.ticket).semantic.reason_code == "worker_dispatch_failed"
    env.pool.run()
    assert execution.physical_returned and env.runner.live_execution_count == 0
    env.adapter.advance()
    assert execution.retired and not env.provider.calls


@pytest.mark.parametrize("entered,shutdown", [(False, False), (True, False), (True, True)])
def test_worker_return_without_semantic_event_evaluates_known_shutdown_first(qapp, entered, shutdown):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    if entered:
        assert env.adapter.enter(execution)
    execution.worker.run = lambda: None
    if shutdown:
        env.adapter.shutdown()
    env.pool.run()
    env.adapter.advance()
    decision = env.core.inspect(execution.ticket).semantic
    assert decision.state is (TurnState.INTERRUPTED if shutdown else TurnState.FAILED if entered else TurnState.REJECTED)


def test_false_retirement_ack_keeps_same_execution(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    env.pool.run()
    release = env.registry.release
    monkeypatch.setattr(env.registry, "release", lambda *a: False)
    env.adapter.advance()
    assert not execution.retired
    monkeypatch.setattr(env.registry, "release", release)
    env.adapter.advance()
    assert execution.retired


@pytest.mark.parametrize("action", ["stop", "gate", "activation", "fence", "shutdown", "cancel"])
def test_competing_threads_keep_runtime_entry_and_evidence_consistent(qapp, action):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    barrier = Barrier(3)
    errors = []
    def race(callback):
        try:
            barrier.wait(3)
            callback()
        except BaseException as exc:
            errors.append(exc)
    stop = {"stop": execution.control.request_stop, "gate": env.adapter._gate.close,
            "activation": lambda: env.request.admission.close(env.request.activation_id),
            "fence": execution.fence.revoke, "shutdown": env.adapter.shutdown,
            "cancel": lambda: env.adapter.cancel(execution)}[action]
    threads = [Thread(target=race, args=(env.pool.run,)), Thread(target=race, args=(stop,))]
    for thread in threads:
        thread.start()
    barrier.wait(3)
    for thread in threads:
        thread.join(3)
        assert not thread.is_alive(), "entry/stop lock ordering deadlocked"
    assert not errors
    assert execution.control.provider_entry_committed == env.core.provider_entered(execution.ticket)
    assert bool(env.provider.calls) == execution.control.provider_entry_committed
    env.adapter.advance()
    assert len(env.store.terminal_commands) == 1


def test_terminal_retry_driving_preserves_winner_and_separate_budget(qapp):
    clock = [0.]
    store = GuardedStore(
        initial=[(D.NOT_COMMITTED, facts(WriteFailureCategory.BUSY)), (D.COMMITTED, None)],
        terminal=[(D.NOT_COMMITTED, facts(WriteFailureCategory.LOCKED)),
                  (D.NOT_COMMITTED, facts(WriteFailureCategory.BUSY)), (D.COMMITTED, None)],
    )
    env = setup(store, owner_kwargs={"monotonic_clock": lambda: clock[0]})
    execution = prepare(env)
    env.adapter.advance()
    clock[0] = .1
    env.adapter.advance()
    env.adapter.advance()
    env.pool.run()
    decision = env.core.inspect(execution.ticket).semantic
    payload = env.core.terminal_payload(execution.ticket)
    env.adapter.shutdown()
    env.adapter.advance()
    assert env.adapter.next_retry_at() == .2
    clock[0] = .2
    env.adapter.advance()
    env.adapter.advance()
    assert env.adapter.next_retry_at() == .7
    clock[0] = .7
    env.adapter.advance()
    env.adapter.advance()
    env.adapter.advance()
    view = env.core.inspect(execution.ticket)
    assert view.semantic is decision and view.logical_outcome is LogicalOutcome.TERMINAL_COMMITTED
    assert view.initial_additional_retries == 1 and view.terminal_additional_retries == 2
    assert all(command is payload for command in store.terminal_commands)
    assert len(env.provider.calls) == 1 and execution.retired


def test_runner_allocation_failure_is_proven_predispatch(qapp, monkeypatch):
    from app.workers import chat_worker_runner as runner_module
    env = setup()
    execution = prepare(env)
    def fail(*a):
        raise MemoryError("synthetic runner allocation failure")
    monkeypatch.setattr(runner_module, "ChatWorkerExecutionHandle", fail)
    env.adapter.advance()
    assert execution.physical_returned and not env.pool.jobs and not env.provider.calls
    assert env.core.inspect(execution.ticket).semantic.reason_code == "worker_dispatch_failed"


def test_nonready_actual_store_never_creates_worker(tmp_path, qapp):
    store = ConversationStore(app_root=tmp_path / "unstarted")
    env = setup(store)
    with pytest.raises(PersistenceAdmissionClosed):
        prepare(env)
    assert not env.pool.jobs and not env.provider.calls
    assert not (tmp_path / "unstarted").exists()


def test_reused_request_id_keeps_exact_execution_and_late_signal_separate(qapp):
    env = setup()
    old = prepare(env)
    env.adapter.advance()
    env.pool.run()
    env.adapter.advance()
    assert old.retired
    old_winner = env.core.inspect(old.ticket).semantic
    new_request = env.registry.accept(env.request.activation, request_id=env.request.request_id)
    new = env.adapter.prepare(new_request, ChatSubmission(2, "new accepted input", 8),
                              Conversation(CID, "character", ConversationState.LIVE),
                              predecessor_resolved=True, fence=ChatExecutionFence(), accepted_at_us=106)
    env.adapter.advance()
    old.worker._publish_semantic_event(ChatExecutionEvent(E.FINAL, OpenAIChatResult("late", ChatTimingMetrics(), C.COMPLETE)))
    env.adapter.cancel(old)
    assert env.core.inspect(old.ticket).semantic is old_winner
    assert env.core.inspect(new.ticket).semantic is None and not new.control.is_stop_requested()
    env.pool.run()
    assert env.core.inspect(new.ticket).semantic.state is TurnState.SUCCEEDED


def test_reentrant_storage_gate_observation_cannot_start_worker(qapp, monkeypatch):
    env = setup()
    execution = prepare(env)
    env.core.advance()
    assert env.core.snapshot_for(execution.ticket, env.request) is not None
    observe = env.store.observe
    def stale_observation():
        prior = observe()
        env.store.open = False
        return prior
    monkeypatch.setattr(env.store, "observe", stale_observation)
    env.adapter.advance()
    assert execution.worker is None and env.pool.jobs == [] and env.provider.calls == []


def test_lost_prepare_return_recovers_only_registered_ticket(qapp, monkeypatch):
    env = setup()
    real_prepare = env.core.prepare
    captured = []
    def uncertain(**kwargs):
        captured.append(real_prepare(**kwargs))
        raise RuntimeError("synthetic lost prepare return after registration")
    monkeypatch.setattr(env.core, "prepare", uncertain)
    with pytest.raises(RuntimeError):
        prepare(env)
    execution = env.adapter.execution_for(env.request)
    assert execution.ticket is captured[0]
    with pytest.raises(ValueError, match="already"):
        prepare(env)
    env.adapter.advance()
    assert env.core.inspect(execution.ticket).semantic.reason_code == "preparation_failed"
    assert len(env.store.initial_commands) == len(env.store.terminal_commands) == 1
    assert not env.pool.jobs and not env.provider.calls
    env.adapter.advance()
    assert execution.retired


@pytest.fixture
def uncertain_sqlite_store(tmp_path, qapp, monkeypatch):
    armed = [False]
    uncertain_commit(monkeypatch, armed)
    store = ConversationStore(app_root=tmp_path / "PuellaPartner")
    assert store.start().result(5).ready
    store.create_conversation(CreateConversationCommand(store.store_id, CID, "character", 100)).future.result(5)
    yield store, armed
    store.close()


def test_actual_unknown_and_inspection_never_open_provider_or_write_gate(uncertain_sqlite_store, qapp):
    sqlite_store, armed = uncertain_sqlite_store
    env = setup(sqlite_store)
    armed[0] = True
    execution = prepare(env)
    drive(env, lambda: bool(env.core.inspect(execution.ticket).initial_receipts))
    receipt = env.core.inspect(execution.ticket).initial_receipts[0]
    assert receipt.attempt_durability is D.UNKNOWN
    winner = env.core.inspect(execution.ticket).semantic
    assert winner.reason_code == "initial_save_failed"
    assert not env.provider.calls and not env.pool.jobs and execution.worker is None
    sqlite_store.close()
    env.adapter.advance()
    inspection = ConversationStore(app_root=sqlite_store._app_root)
    assert not inspection.start_initial_inspection(sqlite_store, receipt).result(5).ready
    database = sqlite_store._app_root / "conversations/conversations.sqlite3"
    image = database.read_bytes()
    try:
        inspection_env = setup(inspection)
        with pytest.raises(PersistenceAdmissionClosed):
            prepare(inspection_env)
        env.core.request_reconciliation(execution.ticket, PersistenceOperation.INITIAL, inspection)
        drive(env, lambda: env.core.inspect(execution.ticket).materialization is Materialization.CONFIRMED)
        drive(env, lambda: inspection.observe().pending_physical_work == 0)
        assert env.core.inspect(execution.ticket).semantic is winner
        assert not env.core.inspect(execution.ticket).terminal_receipts
        assert env.core.inspect(execution.ticket).block is PersistenceBlock.STORAGE_GATE
        assert database.read_bytes() == image
        assert not env.provider.calls and not inspection_env.provider.calls
    finally:
        inspection.close()


def test_worker_allocation_reentry_cannot_commit_unregistered_execution(qapp):
    observations = []
    def factory(*a, **k):
        observations.append(k["snapshot_entry"]())
        assert not k["control"].provider_entry_committed
        return ChatWorker(*a, **k)
    env = setup(worker_factory=factory)
    execution = prepare(env)
    env.adapter.advance()
    assert observations == [False] and env.provider.calls == []
    assert not env.core.provider_entered(execution.ticket)
    env.pool.run()
    assert len(env.provider.calls) == 1
    assert execution.control.provider_entry_committed and env.core.provider_entered(execution.ticket)
