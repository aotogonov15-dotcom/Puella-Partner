"""Observable lifecycle ownership, using synthetic stores and controllable facts."""

from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import replace
from itertools import permutations
from threading import Barrier, Event, Thread
from time import monotonic
from uuid import uuid4
import gc
import sqlite3
import subprocess
import sys
from pathlib import Path
import weakref

import pytest

from app.models.conversation import ConversationId, PersistedTurn, TurnState
from app.models.conversation_create import AttemptDurability as D, CreateConversationCommand, WriteStage
from app.models.conversation_initial import (
    InitialEvidence as IE, InitialHistoryInput, InitialInterpretation as II, InitialReason as IR,
    ParentObservation, TurnObservation,
)
from app.models.conversation_terminal import TerminalEvidence as TE, TerminalInterpretation as TI, TerminalReason as TR
from app.models.persistence import (
    LogicalOutcome as L, Materialization as M, PersistenceBlock as B, PersistenceOperation as O,
    PersistenceProgress as P, PreparationFailure, StopCause,
)
from app.models.storage_progress import (
    ResultCollectionDenied, StorageEvidenceMismatch, StorageObservation, TurnAttemptObservation,
    WriteFailureCategory as C, WriteFailureFacts,
)
from app.models.turn_evidence import validate_initial_history, validate_turn_receipt, validate_turn_result, validate_turn_result_agreement
from app.services import conversation_store as storage
from app.services import turn_persistence as persistence
from app.services.conversation_store import ConversationStore, InitialSubmission, TerminalSubmission, StoragePhase
from app.services.turn_persistence import (
    NonMaterializedDataOwner, PersistenceAdmissionClosed, PersistenceObservationUnavailable, TurnPersistenceOwner,
)


CID = ConversationId("a" * 32)


def drive(core, predicate, timeout=10):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        core.advance()
        if predicate():
            return
        Event().wait(0.001)
    raise AssertionError(f"core did not progress: {core.observe()}")


@pytest.fixture
def stores(tmp_path):
    owners = []

    def make(name="PuellaPartner", hook=None):
        owner = ConversationStore(app_root=tmp_path / name, _test_hook=hook)
        owners.append(owner)
        assert owner.start().result(10).ready
        owner.create_conversation(CreateConversationCommand(owner.store_id, CID, "character", 100)).future.result(10)
        return owner

    yield make, owners
    for owner in reversed(owners):
        for attempt_id in owner.pending_initial_results():
            try:
                token = owner._turn_tracking[attempt_id].result_owner
                result = owner.collect_initial_result(attempt_id, result_owner=token)
                if result.history_input is not None:
                    owner.collect_initial_history_input(attempt_id, result_owner=token)
            except (LookupError, RuntimeError, ValueError):
                pass
        for attempt_id in owner.pending_terminal_results():
            try:
                owner.collect_terminal_result(attempt_id, result_owner=owner._turn_tracking[attempt_id].result_owner)
            except (LookupError, RuntimeError, ValueError):
                pass
        try:
            owner.close()
        except RuntimeError:
            # Contradictory evidence intentionally retains result responsibility
            # even after repair. Close must still settle SQLite and the QThread.
            remaining = owner.pending_initial_results() + owner.pending_terminal_results()
            assert remaining and all(owner._turn_tracking[aid].evidence_mismatch for aid in remaining)
            assert owner.observe().physically_closed


def prepare(core, request=None, text="synthetic user"):
    request = request if request is not None else object()
    ticket = core.prepare(conversation_id=CID, character_id="character", user_text=text,
                          instructions="synthetic persona", request_owner=request, accepted_at_us=101)
    return ticket, request


def ready(core, ticket, request):
    drive(core, lambda: core.snapshot_for(ticket, request) is not None)
    assert core.record_provider_entry(ticket, request)


class AcknowledgingFuture(Future):
    def __init__(self, acknowledge):
        super().__init__()
        self.acknowledge = acknowledge

    def result(self, timeout=None):
        result = super().result(timeout)
        self.acknowledge()
        return result


class FakeStore:
    """An adapter with independently controlled durable and physical facts."""

    @property
    def terminal_admission_open(self):
        return self.open

    def __init__(self, initial=(), terminal=()):
        self.owner_session_id = uuid4().hex
        self.store_id = "e" * 32
        self.open = True
        self.closed = False
        self.generation = 0
        self.initial_outcomes = list(initial)
        self.terminal_outcomes = list(terminal)
        self.initial_commands = []
        self.terminal_commands = []
        self.runs = {}
        self.settled = True
        self.private = False
        self.reconciliation_result = None
        self.reconciliations = []
        self.hook = None

    def _submit(self, command, initial):
        attempt_id = uuid4().hex
        outcomes = self.initial_outcomes if initial else self.terminal_outcomes
        durability, failure = outcomes.pop(0) if outcomes else (D.COMMITTED, None)
        known = durability is D.COMMITTED
        if initial:
            history = (InitialHistoryInput(self.store_id, CID, command.character_id, command.turn_id,
                       attempt_id, 1, 0, 2, command.context_policy_version, command.persona_sha256, ()) if known else None)
            result = storage._initial_result(command, self.owner_session_id, attempt_id, durability,
                IE.CONFIRMED if known else IE.UNDETERMINED,
                II.NEW_COMMIT if known else II.UNRESOLVED if durability is D.UNKNOWN else II.REJECTED,
                IR.NEW_COMMIT if known else IR.COMMIT_UNKNOWN if durability is D.UNKNOWN else IR.SQLITE_PROVEN_NONCOMMIT,
                WriteStage.COMMIT_CONFIRMED if known else WriteStage.COMMIT_ATTEMPTED if durability is D.UNKNOWN else WriteStage.PRECHECK,
                actual_store_id=self.store_id, parent=ParentObservation.LIVE if known else ParentObservation.NOT_OBSERVED,
                turn=TurnObservation.PENDING if known else TurnObservation.NOT_OBSERVED,
                seq=1 if known else None, history=history, failure=failure)
        else:
            result = storage._terminal_result(command, self.owner_session_id, attempt_id, durability,
                TE.CONFIRMED if known else TE.UNDETERMINED,
                TI.NEW_COMMIT if known else TI.UNRESOLVED if durability is D.UNKNOWN else TI.REJECTED,
                TR.NEW_COMMIT if known else TR.COMMIT_UNKNOWN if durability is D.UNKNOWN else TR.SQLITE_PROVEN_NONCOMMIT,
                WriteStage.COMMIT_CONFIRMED if known else WriteStage.COMMIT_ATTEMPTED if durability is D.UNKNOWN else WriteStage.PRECHECK,
                actual_store_id=self.store_id, failure=failure, parent=ParentObservation.LIVE if known else ParentObservation.NOT_OBSERVED,
                turn=TurnObservation(command.terminal_state.value) if known else TurnObservation.NOT_OBSERVED)
        run = {"command": command, "result": result, "receipt": False, "history": not initial or history is None}
        self.runs[attempt_id] = run
        future = AcknowledgingFuture(lambda: run.update(receipt=True))
        run["future"] = future
        (self.initial_commands if initial else self.terminal_commands).append(command)
        if self.hook:
            self.hook(command)
        future.set_result(result)
        self.generation += 1
        return InitialSubmission(attempt_id, future) if initial else TerminalSubmission(attempt_id, future)

    def read_turn_result(self, submission, **kwargs):
        if not kwargs.get("handoff", True):
            return Future.result(submission.future, 0)
        return submission.future.result(0)

    def validate_turn_result_sources(self, attempt_id, sources, **kwargs):
        held = self.runs[attempt_id]["result"]
        submission = kwargs.get("submission")
        if submission is not None and submission.future.done() and not submission.future.cancelled() and submission.future.exception(0) is None:
            sources = (*sources, Future.result(submission.future, 0))
        for source in sources:
            validate_turn_result(self.runs[attempt_id]["command"], source)
            validate_turn_result_agreement(held, source)
        if "history" in kwargs:
            validate_initial_history(self.initial_commands[-1], held, kwargs["history"])
        return held

    @contextmanager
    def turn_result_ingestion(self, submission, result, validation, **kwargs):
        self.validate_turn_result_sources(submission.attempt_id, (result,), submission=submission, **kwargs)
        if self.runs[submission.attempt_id]["result"] is not validation:
            raise StorageEvidenceMismatch("validated source changed")
        yield

    def acknowledge_turn_result(self, submission, result, **kwargs):
        self.validate_turn_result_sources(submission.attempt_id, (result,), **kwargs)
        if type(result) is storage.InitialResult:
            self.collect_initial_result(submission.attempt_id)
            if "history" in kwargs:
                self.collect_initial_history_input(submission.attempt_id)
        else:
            self.collect_terminal_result(submission.attempt_id)

    def write_initial_turn(self, command, **kwargs):
        return self._submit(command, True)

    def write_terminal_turn(self, command, **kwargs):
        return self._submit(command, False)

    def collect_initial_result(self, attempt_id, **kwargs):
        if not self.settled and kwargs.get("handoff", True):
            raise RuntimeError("synthetic delivery still running")
        if kwargs.get("handoff", True):
            self.runs[attempt_id]["receipt"] = True
        return self.runs[attempt_id]["result"]

    collect_terminal_result = collect_initial_result

    def collect_initial_history_input(self, attempt_id, **kwargs):
        if kwargs.get("handoff", True):
            self.runs[attempt_id]["history"] = True
        return self.runs[attempt_id]["result"].history_input

    def observe_turn_attempt(self, attempt_id):
        run = self.runs[attempt_id]
        receipt = run["result"].receipt
        return TurnAttemptObservation(self.owner_session_id, attempt_id, receipt.logical_identity,
            self.settled and (receipt.attempt_durability is not D.UNKNOWN or self.closed), self.settled,
            run["receipt"], run["history"], self.private,
            self.settled and run["receipt"] and run["history"], not self.settled, False)

    def observe(self):
        physical = [self.observe_turn_attempt(attempt_id) for attempt_id in self.runs]
        return StorageObservation(self.owner_session_id, self.store_id, self.open,
            sum(not p.complete for p in physical),
            sum(not p.receipt_handed_off or not p.history_handed_off for p in physical),
            int(self.private), self.closed, self.generation)

    def close(self):
        self.closed, self.open = True, False
        self.generation += 1

    def reconcile_unknown_initial(self, command, prior_store, receipt, *, submission_owner=None):
        self.reconciliations.append((command, prior_store, receipt))
        future = Future()
        attempt_id = uuid4().hex
        if submission_owner is not None:
            submission_owner.future = future
            submission_owner.attempt_id = attempt_id
            submission_owner.accepted = True
            submission_owner.acceptance_uncertain = False
        future.set_result(self.reconciliation_result(command, attempt_id))
        return future

    reconcile_unknown_terminal = reconcile_unknown_initial

    def recover_reconciliation_submission(self, submission):
        pass

    def release_unknown_turn_command(self, receipt, **kwargs):
        assert self.closed and receipt.owner_session_id == self.owner_session_id

    def check_turn_evidence(self, attempt_id, logical_identity, **kwargs):
        if self.runs[attempt_id]["command"].logical_identity != logical_identity:
            raise StorageEvidenceMismatch("tracking provenance mismatch")

    def turn_evidence_mismatch(self, attempt_id):
        return False


def facts(category):
    primary = 5 if category is C.BUSY else 6 if category is C.LOCKED else None
    return WriteFailureFacts(category, primary, primary + 256 if primary else None)


def test_lifecycle_has_continuous_owner_and_separate_logical_physical_completion(stores):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    view = core.inspect(ticket)
    assert view.materialization is M.CONFIRMED and not view.retired and view.logical_outcome is L.UNRESOLVED
    assert store.pending_initial_results() == ()  # attempt retires, lifecycle does not
    assert core.observe().unresolved_logical_tickets == 1
    decision = core.complete_final(ticket, request, " 完全な応答 ", complete=True, exact_live=True)
    payload = core.terminal_payload(ticket)
    assert payload.assistant_text == " 完全な応答 " and payload.context_sha256 == decision.context_sha256
    assert core.inspect(ticket).logical_outcome is L.UNRESOLVED
    core.shutdown()
    drive(core, lambda: core.inspect(ticket).retired)
    assert core.inspect(ticket).semantic is decision
    assert core.inspect(ticket).logical_outcome is L.TERMINAL_COMMITTED
    assert core.initial_command(ticket) is None and core.terminal_payload(ticket) is None
    assert not core.observe().settled  # shared connection/thread still owned
    store.close()
    assert core.observe().settled


@pytest.mark.parametrize("order", list(permutations(("cancel", "shutdown", "final"))))
def test_first_winner_and_payload_survive_every_late_event_order(order):
    store, core = FakeStore(), None
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    operations = {"cancel": lambda: core.cancel(ticket), "shutdown": core.shutdown,
                  "final": lambda: core.complete_final(ticket, request, "final", complete=True, exact_live=True)}
    operations[order[0]]()
    winner, payload = core.inspect(ticket).semantic, core.terminal_payload(ticket)
    for event in order[1:]:
        operations[event]()
        assert core.inspect(ticket).semantic is winner and core.terminal_payload(ticket) is payload
    core.advance()
    for _ in range(5):
        core.advance()
    assert len(store.initial_commands) == len(store.terminal_commands) == 1
    assert core.inspect(ticket).retired
    assert core.cancel(ticket) is winner


def test_simultaneous_cancel_shutdown_and_complete_final_have_one_winner():
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    barrier = Barrier(4)
    errors = []

    def run(action):
        try:
            barrier.wait()
            action()
        except BaseException as exc:
            errors.append(exc)

    actions = [lambda: core.cancel(ticket), core.shutdown,
               lambda: core.complete_final(ticket, request, "final", complete=True, exact_live=True)]
    threads = [Thread(target=run, args=(action,)) for action in actions]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive()
    assert not errors
    winner = core.inspect(ticket).semantic
    core.advance()
    assert len(store.terminal_commands) == 1
    assert store.terminal_commands[0].terminal_op_id == winner.terminal_op_id


@pytest.mark.parametrize("shutdown", [False, True])
def test_late_initial_commit_attaches_to_frozen_terminal_without_provider_restart(stores, shutdown):
    entered, release = Event(), Event()

    def hook(event):
        if event == "before_initial_commit":
            entered.set()
            assert release.wait(10)

    make, _ = stores
    store = make(hook=hook)
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    try:
        assert entered.wait(10)
        if shutdown:
            core.shutdown()
        else:
            core.cancel(ticket)
        winner, payload = core.inspect(ticket).semantic, core.terminal_payload(ticket)
        assert payload.context_sha256 is None
        assert not core.record_provider_entry(ticket, request)
    finally:
        release.set()
    drive(core, lambda: core.inspect(ticket).retired)
    assert core.inspect(ticket).semantic is winner
    assert not core.record_provider_entry(ticket, request)
    with sqlite3.connect(store._app_root / "conversations/conversations.sqlite3") as connection:
        row = connection.execute("SELECT status,terminal_op_id,context_sha256 FROM turns WHERE turn_id=?",
                                 (ticket.turn_id.value,)).fetchone()
    assert row == (winner.state.value, winner.terminal_op_id, None)


@pytest.mark.parametrize("category", [C.BUSY, C.LOCKED])
def test_retry_requires_all_facts_has_fixed_backoff_and_never_resets_budget(category):
    now = [0.0]
    store = FakeStore(initial=[(D.NOT_COMMITTED, facts(category))] * 3)
    core = TurnPersistenceOwner(store, monotonic_clock=lambda: now[0])
    ticket, _ = prepare(core)
    command = core.initial_command(ticket)
    core.advance()
    assert core.next_retry_at() == pytest.approx(0.1)
    for _ in range(10):
        core.advance()
    now[0] = 0.099
    core.advance()
    assert len(store.initial_commands) == 1
    now[0] = 0.1
    core.advance()
    core.advance()
    assert core.next_retry_at() == pytest.approx(0.6)
    now[0] = 0.599
    core.advance()
    assert len(store.initial_commands) == 2
    now[0] = 0.6
    core.advance()
    for _ in range(10):
        core.advance()
    assert len(store.initial_commands) == 3 and all(value is command for value in store.initial_commands)
    assert core.inspect(ticket).initial_additional_retries == 2
    assert core.inspect(ticket).semantic.reason_code == "initial_save_failed"
    assert core.next_retry_at() is None and core.inspect(ticket).logical_outcome is L.UNRESOLVED


@pytest.mark.parametrize("failure", [None, facts(C.OTHER_SQLITE), facts(C.NON_SQLITE), facts(C.UNCLASSIFIED),
    WriteFailureFacts(C.BUSY), WriteFailureFacts(C.BUSY, 5, 6)])
def test_unproven_retry_category_or_numeric_facts_never_admit_write(failure):
    store = FakeStore(initial=[(D.NOT_COMMITTED, failure)])
    core = TurnPersistenceOwner(store)
    ticket, _ = prepare(core)
    for _ in range(10):
        core.advance()
    assert len(store.initial_commands) == 1 and core.next_retry_at() is None
    assert core.inspect(ticket).logical_outcome is L.UNRESOLVED


def test_retry_waits_for_settlement_handoff_retirement_and_rechecks_gate():
    store = FakeStore(initial=[(D.NOT_COMMITTED, facts(C.BUSY))])
    store.settled = False
    now = [0.0]
    core = TurnPersistenceOwner(store, monotonic_clock=lambda: now[0])
    ticket, _ = prepare(core)
    core.advance()
    assert core.next_retry_at() is None and core.observe().pending_physical_work
    store.settled = True
    core.advance()
    assert core.next_retry_at() == 0.1
    store.open = False
    now[0] = 0.1
    core.advance()
    assert len(store.initial_commands) == 1 and core.inspect(ticket).logical_outcome is L.UNRESOLVED


def test_terminal_retry_uses_independent_budget_and_frozen_payload_during_shutdown():
    now = [0.0]
    store = FakeStore(initial=[(D.NOT_COMMITTED, facts(C.BUSY)), (D.COMMITTED, None)],
                      terminal=[(D.NOT_COMMITTED, facts(C.LOCKED))] * 2 + [(D.COMMITTED, None)])
    core = TurnPersistenceOwner(store, monotonic_clock=lambda: now[0])
    ticket, request = prepare(core)
    core.advance()
    now[0] = 0.1
    core.advance()
    ready(core, ticket, request)
    core.complete_final(ticket, request, "frozen", complete=True, exact_live=True)
    command = core.terminal_payload(ticket)
    core.shutdown()
    core.advance()
    assert core.next_retry_at() == 0.2
    now[0] = 0.2
    core.advance()
    core.advance()
    assert core.next_retry_at() == 0.7
    now[0] = 0.7
    core.advance()
    core.advance()
    assert core.inspect(ticket).retired
    assert core.inspect(ticket).initial_additional_retries == 1
    assert core.inspect(ticket).terminal_additional_retries == 2
    assert len(store.terminal_commands) == 3 and all(value is command for value in store.terminal_commands)


@pytest.mark.parametrize("entered,authority,stop,state,reason", [
    (False, True, None, TurnState.REJECTED, "worker_finished_before_entry"),
    (True, True, None, TurnState.FAILED, "worker_finished_without_result"),
    (False, False, None, TurnState.CANCELLED, "activation_revoked"),
    (True, True, StopCause.SUPERSEDED, TurnState.CANCELLED, "superseded"),
])
def test_generic_finish_respects_entry_and_known_stop_precedence(entered, authority, stop, state, reason):
    core = TurnPersistenceOwner(FakeStore())
    ticket, request = prepare(core)
    core.advance()
    if entered:
        assert core.record_provider_entry(ticket, request)
    decision = core.worker_finished(ticket, request, authority_valid=authority, stop_cause=stop)
    assert (decision.state, decision.reason_code) == (state, reason)
    core.shutdown()
    assert core.worker_finished(ticket, request, authority_valid=False) is decision


def test_nonmaterialization_requires_complete_lineage_stop_policy_and_real_data_handoff():
    store = FakeStore(initial=[(D.NOT_COMMITTED, facts(C.NON_SQLITE))])
    core = TurnPersistenceOwner(store)
    ticket, _ = prepare(core)
    core.advance()
    recipient = NonMaterializedDataOwner()
    assert not core.resolve_not_materialized(ticket, recipient)
    core.stop_saving(ticket)

    class FailedRecipient(NonMaterializedDataOwner):
        def accept(self, data):
            raise RuntimeError("synthetic handoff refusal")

    assert not core.resolve_not_materialized(ticket, FailedRecipient())
    assert core.initial_command(ticket).user_text == "synthetic user"
    assert core.inspect(ticket).logical_outcome is L.UNRESOLVED
    assert core.resolve_not_materialized(ticket, recipient)
    assert core.inspect(ticket).logical_outcome is L.NOT_MATERIALIZED
    assert core.inspect(ticket).materialization is M.PROVEN_ABSENT and core.inspect(ticket).retired
    assert recipient.retained(ticket).initial_command.turn_id == ticket.turn_id
    core.shutdown()
    store.close()
    assert core.observe().pending_private_retention == 1 and not core.observe().settled


def test_handoff_failure_after_accept_and_reentrant_callbacks_keep_both_responsibilities():
    core = TurnPersistenceOwner(FakeStore(initial=[(D.NOT_COMMITTED, facts(C.NON_SQLITE))]))
    ticket, _ = prepare(core)
    core.advance()
    core.stop_saving(ticket)

    class ReentrantRecipient(NonMaterializedDataOwner):
        fail = True

        def accept(self, data):
            receipt = super().accept(data)
            core.shutdown()
            core.advance()
            assert core.observe().pending_handoffs > 0
            assert not core.resolve_not_materialized(ticket, self)
            if self.fail:
                raise RuntimeError("synthetic callback failure after receiving data")
            return receipt

    recipient = ReentrantRecipient()
    assert not core.resolve_not_materialized(ticket, recipient)
    assert core.observe().pending_private_retention == 2
    recipient.fail = False
    assert core.resolve_not_materialized(ticket, recipient)
    assert core.observe().pending_private_retention == 1


def test_unknown_with_busy_is_never_write_retried_or_downgraded_by_absence_inspection():
    source = FakeStore(initial=[(D.UNKNOWN, facts(C.BUSY))])
    core = TurnPersistenceOwner(source)
    ticket, request = prepare(core)
    core.advance()
    original = core.inspect(ticket).initial_receipts[0]
    decision = core.inspect(ticket).semantic
    assert decision.reason_code == "initial_save_failed" and not core.record_provider_entry(ticket, request)
    assert core.next_retry_at() is None
    core.stop_saving(ticket)
    assert not core.resolve_not_materialized(ticket, NonMaterializedDataOwner())
    source.close()
    core.advance()
    inspection = FakeStore()
    inspection.open = False
    inspection.reconciliation_result = lambda command, attempt: storage._initial_result(
        command, inspection.owner_session_id, attempt, D.NOT_COMMITTED, IE.ABSENT_AT_OBSERVATION,
        II.ABSENCE_CONFIRMED, IR.ABSENCE_CONFIRMED, WriteStage.PRECHECK, actual_store_id=source.store_id,
        parent=ParentObservation.LIVE, turn=TurnObservation.ABSENT)
    core.request_reconciliation(ticket, O.INITIAL, inspection)
    core.advance()
    assert core.inspect(ticket).initial_receipts[0] is original and original.attempt_durability is D.UNKNOWN
    assert core.inspect(ticket).semantic is decision
    assert not core.resolve_not_materialized(ticket, NonMaterializedDataOwner())
    assert len(source.initial_commands) == 1 and core.inspect(ticket).materialization is M.UNCONFIRMED


def test_observation_is_read_only_and_no_single_barrier_axis_implies_settled():
    store = FakeStore(initial=[(D.NOT_COMMITTED, facts(C.BUSY))])
    core = TurnPersistenceOwner(store)
    ticket, _ = prepare(core)
    core.advance()
    core.shutdown()
    before = core.observe()
    for _ in range(10):
        assert core.observe() == before
    assert before.new_admission_closed and before.unresolved_logical_tickets == 1
    assert before.retry_or_reconciliation_pending and before.pending_private_retention
    assert not before.settled
    with pytest.raises(PersistenceAdmissionClosed):
        prepare(core)
    with pytest.raises(ValueError):
        core.cancel(replace(ticket))


@pytest.mark.parametrize("category,code", [(C.BUSY, 261), (C.LOCKED, 262), (C.OTHER_SQLITE, 11)])
def test_storage_numeric_failure_facts_do_not_use_exception_messages(category, code):
    error = sqlite3.OperationalError("message deliberately says a different error")
    error.sqlite_errorcode = code
    evidence = storage._write_failure_facts(error)
    assert evidence.category is category and evidence.sqlite_primary_code == code & 255
    assert evidence.sqlite_extended_code == code
    assert storage._write_failure_facts(RuntimeError("database is locked")).category is C.NON_SQLITE
    assert storage._write_failure_facts(sqlite3.OperationalError("database is locked")).category is C.OTHER_SQLITE


def test_storage_receipt_carries_numeric_failure_with_original_stage_and_noncommit(stores):
    def hook(event):
        if event == "before_initial_insert":
            error = sqlite3.OperationalError("synthetic code evidence")
            error.sqlite_errorcode = 261
            raise error

    make, _ = stores
    store = make(hook=hook)
    now = [0.0]
    core = TurnPersistenceOwner(store, monotonic_clock=lambda: now[0])
    ticket, _ = prepare(core)
    drive(core, lambda: core.next_retry_at() is not None)
    receipt = core.inspect(ticket).initial_receipts[0]
    assert receipt.failure == facts(C.BUSY) and receipt.attempt_durability is D.NOT_COMMITTED
    assert receipt.stage is WriteStage.TRANSACTION_ACTIVE
    assert core.next_retry_at() == 0.1
    core.stop_saving(ticket)


def test_future_cancellation_and_callback_failure_do_not_lose_initial_commit(stores, monkeypatch):
    blocked, release = Event(), Event()

    def hook(event):
        if event == "before_initial_commit":
            blocked.set()
            assert release.wait(10)

    make, _ = stores
    store = make(hook=hook)
    core = TurnPersistenceOwner(store)
    submit = store.write_initial_turn

    def cancelled(command, **kwargs):
        result = submit(command, **kwargs)
        assert result.future.cancel()
        return result

    monkeypatch.setattr(store, "write_initial_turn", cancelled)
    ticket, _ = prepare(core)
    try:
        assert blocked.wait(10)
        core.cancel(ticket)
        core.advance()
        assert core.observe().pending_physical_work and not core.inspect(ticket).retired
    finally:
        release.set()
    drive(core, lambda: core.inspect(ticket).retired)
    assert core.inspect(ticket).logical_outcome is L.TERMINAL_COMMITTED
    assert core.inspect(ticket).initial_receipts[0].attempt_durability is D.COMMITTED


def test_reentrant_submission_callback_sees_registered_owner_and_shutdown_stays_closed():
    store = FakeStore()
    core = TurnPersistenceOwner(store)

    def hook(command):
        observed = core.observe()
        assert observed.unresolved_logical_tickets == 1
        core.shutdown()
        core.advance()
        with pytest.raises(PersistenceAdmissionClosed):
            prepare(core)

    store.hook = hook
    ticket, request = prepare(core)
    store.hook = None
    core.advance()
    assert core.inspect(ticket).semantic.state is TurnState.INTERRUPTED
    assert not core.record_provider_entry(ticket, request)
    assert core.inspect(ticket).retired


@pytest.mark.parametrize("allocation_failure", [MemoryError, ValueError])
def test_original_snapshot_ignores_later_database_changes_and_releases_raw_history(stores, monkeypatch, allocation_failure):
    make, _ = stores
    store = make()
    first = TurnPersistenceOwner(store)
    prior, request = prepare(first, text="prior user")
    ready(first, prior, request)
    first.complete_final(prior, request, "prior answer", complete=True, exact_live=True)
    drive(first, lambda: first.inspect(prior).retired)
    captured = []
    real_history = storage._history_rows

    class ObservedRow(PersistedTurn):
        pass

    def history(*args):
        rows = tuple(ObservedRow(row.turn, row.user_text, row.assistant_text) for row in real_history(*args))
        captured.extend(weakref.ref(row) for row in rows)
        return rows

    monkeypatch.setattr(storage, "_history_rows", history)
    core = TurnPersistenceOwner(store)
    collect = store.collect_initial_history_input
    handoff_failures = [1]

    def fail_handoff_once(attempt_id, **kwargs):
        if handoff_failures[0]:
            handoff_failures[0] -= 1
            raise RuntimeError("synthetic history handoff failure")
        return collect(attempt_id, **kwargs)

    monkeypatch.setattr(store, "collect_initial_history_input", fail_handoff_once)
    build = persistence.build_recent_pairs_context
    build_failures = [1]

    def fail_build_once(**kwargs):
        if build_failures[0]:
            build_failures[0] -= 1
            raise allocation_failure("synthetic snapshot construction failure")
        return build(**kwargs)

    monkeypatch.setattr(persistence, "build_recent_pairs_context", fail_build_once)
    ticket, request = prepare(core)
    drive(core, lambda: core.inspect(ticket).block is B.HANDOFF_FAILED)
    assert captured[0]() is not None and store.pending_initial_results()
    core.advance()
    assert core.inspect(ticket).block is B.SNAPSHOT_FAILED and captured[0]() is not None
    assert core.observe().pending_handoffs
    ready(core, ticket, request)
    drive(core, lambda: not store.observe().pending_physical_work)
    core.advance()
    snapshot = core.snapshot_for(ticket, request)
    assert snapshot.historical_pairs[0].user_text == "prior user"
    revision, digest = snapshot.conversation_revision, snapshot.context_sha256
    gc.collect()
    assert captured[0]() is None  # neither core nor Future keeps raw PersistedTurn rows
    later = TurnPersistenceOwner(store)
    subsequent, subsequent_request = prepare(later, text="subsequent user")
    ready(later, subsequent, subsequent_request)
    later.complete_final(subsequent, subsequent_request, "subsequent answer", complete=True, exact_live=True)
    drive(later, lambda: later.inspect(subsequent).retired)
    assert core.snapshot_for(ticket, request) is snapshot
    assert snapshot.context_sha256 == digest and snapshot.conversation_revision == revision
    assert snapshot.historical_pairs[0].assistant_text == "prior answer"
    core.cancel(ticket)
    drive(core, lambda: core.inspect(ticket).retired)


@pytest.mark.parametrize("field,value", [("attempt_id", "0" * 32), ("store_id", "0" * 32),
    ("history_upper_seq", 9), ("snapshot_revision", 0), ("persona_sha256", "0" * 64),
    ("context_policy_version", "different-policy")])
def test_wrong_original_provenance_never_publishes_snapshot_or_restores_execution(field, value):
    store = FakeStore()
    original = store.collect_initial_history_input

    def wrong(attempt_id, **kwargs):
        return replace(original(attempt_id, **kwargs), **{field: value})

    store.collect_initial_history_input = wrong
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    for _ in range(3):
        core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    assert core.snapshot_for(ticket, request) is None and not core.record_provider_entry(ticket, request)
    core.cancel(ticket)
    core.advance()
    assert not store.terminal_commands and not core.inspect(ticket).retired


def test_terminal_logical_commit_does_not_retire_pending_callback_or_private_retention():
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    core.complete_final(ticket, request, "final", complete=True, exact_live=True)
    store.settled = False
    store.private = True
    core.advance()
    assert core.inspect(ticket).logical_outcome is L.TERMINAL_COMMITTED
    assert not core.inspect(ticket).retired and core.observe().pending_physical_work
    core.shutdown()
    store.close()
    assert not core.observe().settled
    store.settled = True
    core.advance()
    assert not core.inspect(ticket).retired
    store.private = False
    core.advance()
    assert core.inspect(ticket).retired and core.observe().settled


def uncertain_commit(monkeypatch, armed):
    connect = storage._connect

    class Connection:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def commit(self):
            self.inner.commit()
            if armed[0]:
                armed[0] = False
                raise sqlite3.OperationalError("synthetic acknowledgement lost after COMMIT")

    monkeypatch.setattr(storage, "_connect", lambda *args, **kwargs: Connection(connect(*args, **kwargs)))


def test_real_initial_unknown_reconciles_read_only_and_keeps_frozen_rejection(stores, monkeypatch):
    armed = [False]
    uncertain_commit(monkeypatch, armed)
    make, owners = stores
    source = make()
    core = TurnPersistenceOwner(source)
    armed[0] = True
    ticket, request = prepare(core)
    drive(core, lambda: bool(core.inspect(ticket).initial_receipts))
    original = core.inspect(ticket).initial_receipts[0]
    assert original.attempt_durability is D.UNKNOWN
    winner = core.inspect(ticket).semantic
    assert winner.state is TurnState.REJECTED and winner.reason_code == "initial_save_failed"
    assert source.observe().pending_private_retention  # command/history are separate from public unavailable
    assert core.snapshot_for(ticket, request) is None
    source.close()
    core.advance()
    inspection = ConversationStore(app_root=source._app_root)
    owners.append(inspection)
    assert not inspection.start_initial_inspection(source, original).result(10).ready
    assert inspection.phase is StoragePhase.INSPECTION
    database = source._app_root / "conversations/conversations.sqlite3"
    before = database.read_bytes()
    core.request_reconciliation(ticket, O.INITIAL, inspection)
    drive(core, lambda: core.inspect(ticket).materialization is M.CONFIRMED)
    assert core.inspect(ticket).semantic is winner
    assert core.inspect(ticket).initial_receipts == (original,) and original.attempt_durability is D.UNKNOWN
    assert core.inspect(ticket).progress is P.BLOCKED
    assert core.inspect(ticket).logical_outcome is L.UNRESOLVED and not core.inspect(ticket).retired
    assert not core.record_provider_entry(ticket, request) and core.snapshot_for(ticket, request) is None
    assert not core.inspect(ticket).terminal_receipts
    assert database.read_bytes() == before
    core.shutdown()
    inspection.close()
    assert not core.observe().settled and core.observe().unresolved_logical_tickets == 1


def test_real_terminal_unknown_reconciliation_preserves_receipt_and_releases_completion_payload(stores, monkeypatch):
    armed = [False]
    uncertain_commit(monkeypatch, armed)
    make, owners = stores
    source = make()
    core = TurnPersistenceOwner(source)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    winner = core.complete_final(ticket, request, "frozen answer", complete=True, exact_live=True)
    payload = core.terminal_payload(ticket)
    armed[0] = True
    drive(core, lambda: bool(core.inspect(ticket).terminal_receipts))
    original = core.inspect(ticket).terminal_receipts[0]
    assert original.attempt_durability is D.UNKNOWN and core.next_retry_at() is None
    core.shutdown()
    source.close()
    core.advance()
    inspection = ConversationStore(app_root=source._app_root)
    owners.append(inspection)
    assert inspection.start().result(10).ready
    core.request_reconciliation(ticket, O.TERMINAL, inspection)
    drive(core, lambda: core.inspect(ticket).retired)
    assert core.inspect(ticket).semantic is winner
    assert core.inspect(ticket).terminal_receipts == (original,)
    assert original.attempt_durability is D.UNKNOWN and core.inspect(ticket).logical_outcome is L.TERMINAL_COMMITTED
    assert source.observe().pending_private_retention == 0
    assert core.initial_command(ticket) is None and core.terminal_payload(ticket) is None
    assert source._unknown_terminal_receipts[original.attempt_id] is original
    assert payload.assistant_text == "frozen answer"
    inspection.close()
    assert core.observe().settled


def settled_unknown_reconciliation(stores, monkeypatch, kind):
    armed = [False]
    uncertain_commit(monkeypatch, armed)
    make, owners = stores
    source = make()
    core = TurnPersistenceOwner(source)
    if kind == "initial":
        armed[0] = True
    ticket, request = prepare(core)
    operation = O.INITIAL if kind == "initial" else O.TERMINAL
    if kind == "terminal":
        ready(core, ticket, request)
        core.complete_final(ticket, request, "synthetic final", complete=True, exact_live=True)
        armed[0] = True
    op = core._op(core._record(ticket), operation)
    drive(core, lambda: bool(op.writes and op.writes[-1].receipt))
    prior = op.writes[-1]
    assert prior.receipt.attempt_durability is D.UNKNOWN
    source.close()
    drive(core, lambda: prior.complete)
    assert prior.physical.retired and not getattr(source, f"_{kind}_attempts")
    inspector = ConversationStore(app_root=source._app_root)
    owners.append(inspector)
    if kind == "initial":
        assert not inspector.start_initial_inspection(source, prior.receipt).result(10).ready
    else:
        assert inspector.start().result(10).ready
    return source, core, ticket, request, operation, op, prior, inspector


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("allocation_failure", [False, True])
@pytest.mark.parametrize("retained_evidence", [True, False])
def test_retired_unknown_missing_tracking_before_request_is_persistent_contradiction(
        stores, monkeypatch, kind, allocation_failure, retained_evidence):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    aid = prior.physical.attempt_id
    tracking = source._turn_tracking.pop(aid)
    commands = getattr(source, f"_unknown_{kind}_commands")
    receipts = getattr(source, f"_unknown_{kind}_receipts")
    command, receipt = commands[aid], receipts[aid]
    if not retained_evidence:
        del commands[aid], receipts[aid]
    database = source._app_root / "conversations/conversations.sqlite3"
    image = database.read_bytes()

    class NoNewLatchEntries(set):
        def add(self, value):
            raise MemoryError("synthetic diagnostic allocation failure")

    monkeypatch.setattr(source, "_turn_evidence_mismatches", NoNewLatchEntries())
    old_new = StorageEvidenceMismatch.__new__
    faults = []

    def fail_new(cls, *args, **kwargs):
        faults.append(True)
        raise MemoryError("single-shot preflight mismatch allocation failure")

    if allocation_failure:
        monkeypatch.setattr(StorageEvidenceMismatch, "__new__", staticmethod(fail_new))
    core.request_reconciliation(ticket, operation, inspector)
    monkeypatch.setattr(StorageEvidenceMismatch, "__new__", old_new)
    assert faults == ([True] if allocation_failure else [])
    assert core._record(ticket).evidence_mismatch
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    assert not source._turn_evidence_mismatches
    reconciliation = op.reconciliations[0]
    assert reconciliation.future is None and not reconciliation.complete

    source._turn_tracking[aid] = tracking
    commands[aid], receipts[aid] = command, receipt
    core.cancel(ticket)
    core.shutdown()
    for _ in range(3):
        core.advance()
        with pytest.raises(ValueError):
            core.request_reconciliation(ticket, operation, inspector)
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.progress is P.BLOCKED
    assert not view.retired and view.logical_outcome is L.UNRESOLVED and not op.confirmed
    assert not core.record_provider_entry(ticket, request)
    assert op.additional_retries == 0 and len(op.writes) == 1
    if kind == "initial":
        assert view.materialization is M.UNCONFIRMED and not core._record(ticket).terminal.writes
    assert database.read_bytes() == image and inspector.observe().pending_physical_work == 0
    inspector.close()
    assert not core.observe().settled


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("missing", [
    ("tracking",), ("command",), ("receipt",), ("tracking", "command"),
    ("tracking", "receipt"), ("command", "receipt"), ("tracking", "command", "receipt"),
])
@pytest.mark.parametrize("allocation_failure", [False, True])
def test_reconciliation_preflight_provenance_survives_missing_evidence_and_immediate_repair(
        stores, monkeypatch, kind, missing, allocation_failure):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    aid = prior.physical.attempt_id
    registries = {
        "tracking": source._turn_tracking,
        "command": getattr(source, f"_unknown_{kind}_commands"),
        "receipt": getattr(source, f"_unknown_{kind}_receipts"),
    }
    original = inspector._validate_unknown_turn_reconciliation
    propagated, latches, slots = [], [], []
    database = source._app_root / "conversations/conversations.sqlite3"
    image = database.read_bytes()

    class NoNewLatchEntries(set):
        def add(self, value):
            raise MemoryError("synthetic diagnostic allocation failure")

    monkeypatch.setattr(source, "_turn_evidence_mismatches", NoNewLatchEntries())
    old_new = StorageEvidenceMismatch.__new__

    def fail_new(cls, *args, **kwargs):
        raise MemoryError("synthetic typed mismatch allocation failure")

    if allocation_failure:
        monkeypatch.setattr(StorageEvidenceMismatch, "__new__", staticmethod(fail_new))

    def lose_after_preflight(command, previous, receipt, submission, **kwargs):
        # API entry proves ticket preflight has succeeded. Restore before the
        # core's postflight so only the authoritative validator can retain the
        # contradiction; a later lookup cannot rediscover this transient loss.
        slots.append(submission)
        removed = {name: registries[name].pop(aid) for name in missing}
        try:
            return original(command, previous, receipt, submission, **kwargs)
        except Exception as exc:
            propagated.append(type(exc))
            latches.append(submission.evidence_mismatch)
            raise
        finally:
            for name, value in removed.items():
                registries[name][aid] = value

    monkeypatch.setattr(inspector, "_validate_unknown_turn_reconciliation", lose_after_preflight)
    core.request_reconciliation(ticket, operation, inspector)
    monkeypatch.setattr(StorageEvidenceMismatch, "__new__", old_new)
    reconciliation = op.reconciliations[0]
    assert slots == [reconciliation.submission_owner]
    assert propagated == [MemoryError if allocation_failure else StorageEvidenceMismatch]
    assert latches == [True] and reconciliation.submission_owner.evidence_mismatch
    assert reconciliation.submission_owner.known_attempt
    assert not source._turn_evidence_mismatches
    assert reconciliation.future is None and not reconciliation.complete
    assert core._record(ticket).evidence_mismatch
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH

    core.cancel(ticket)
    core.shutdown()
    inspector.close()
    for _ in range(3):
        core.advance()
        with pytest.raises(ValueError):
            core.request_reconciliation(ticket, operation, inspector)
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.progress is P.BLOCKED
    assert view.logical_outcome is L.UNRESOLVED and not view.retired and not op.confirmed
    assert not core.record_provider_entry(ticket, request)
    assert op.additional_retries == 0 and len(op.writes) == 1
    if kind == "initial":
        assert view.materialization is M.UNCONFIRMED and not core._record(ticket).terminal.writes
    assert prior.receipt.attempt_durability is D.UNKNOWN and database.read_bytes() == image
    assert inspector.observe().physically_closed and not core.observe().settled


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_unknown_reconciliation_attempt_id_keeps_lookup_classification(stores, monkeypatch, kind):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    unknown = "0" * 32
    command = core._command(core._record(ticket), operation)
    submission = storage.TurnReconciliationSubmission(unknown, prior.result_owner)
    with pytest.raises(LookupError):
        source.check_turn_evidence(unknown, command.logical_identity, result_owner=prior.result_owner)
    with pytest.raises(LookupError):
        source.observe_turn_attempt(unknown)
    with pytest.raises(LookupError):
        getattr(inspector, f"reconcile_unknown_{kind}")(
            command, source, replace(prior.receipt, attempt_id=unknown), submission_owner=submission)
    assert not submission.evidence_mismatch and not source.turn_evidence_mismatch(unknown)
    assert not submission.known_attempt
    assert not submission.accepted and not submission.acceptance_uncertain and submission.future is None
    assert core.inspect(ticket).block is not B.EVIDENCE_MISMATCH


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_standalone_reconciliation_preserves_established_provenance_across_presubmission_failure(
        stores, monkeypatch, kind):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    aid = prior.physical.attempt_id
    command = core._command(core._record(ticket), operation)
    submission = storage.TurnReconciliationSubmission(aid, prior.result_owner)
    submit = getattr(inspector, f"reconcile_unknown_{kind}")
    future_type = storage.Future

    def fail_future():
        raise MemoryError("synthetic allocation after authoritative validation")

    monkeypatch.setattr(storage, "Future", fail_future)
    with pytest.raises(MemoryError):
        submit(command, source, prior.receipt, submission_owner=submission)
    monkeypatch.setattr(storage, "Future", future_type)
    assert submission.known_attempt and not submission.evidence_mismatch
    assert not submission.accepted and not submission.acceptance_uncertain and submission.future is None
    registries = (source._turn_tracking, getattr(source, f"_unknown_{kind}_commands"),
                  getattr(source, f"_unknown_{kind}_receipts"))
    removed = [registry.pop(aid) for registry in registries]
    try:
        with pytest.raises(StorageEvidenceMismatch):
            submit(command, source, prior.receipt, submission_owner=submission)
        assert submission.evidence_mismatch
    finally:
        for registry, value in zip(registries, removed):
            registry[aid] = value
    with pytest.raises(StorageEvidenceMismatch):
        submit(command, source, prior.receipt, submission_owner=submission)
    core.request_reconciliation(ticket, operation, inspector)
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH and not op.confirmed
    assert inspector.observe().pending_physical_work == 0


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("temporary_lookup", [False, True])
def test_retired_unknown_preflight_lookup_recovery_and_normal_reconciliation(
        stores, monkeypatch, kind, temporary_lookup):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    original = source.check_turn_evidence
    calls = []

    def lookup_once(*args, **kwargs):
        calls.append(args[0])
        if len(calls) == 1:
            raise LookupError("synthetic temporary lookup failure")
        return original(*args, **kwargs)

    if temporary_lookup:
        monkeypatch.setattr(source, "check_turn_evidence", lookup_once)
    core.request_reconciliation(ticket, operation, inspector)
    reconciliation = op.reconciliations[0]
    if temporary_lookup:
        assert core.inspect(ticket).block is B.HANDOFF_FAILED and reconciliation.future is None
        assert not core._record(ticket).evidence_mismatch and not reconciliation.submission_owner.evidence_mismatch
        core.request_reconciliation(ticket, operation, inspector)
    drive(core, lambda: reconciliation.complete)
    assert op.reconciliations == [reconciliation] and reconciliation.ingested and op.confirmed
    assert core.inspect(ticket).block is not B.EVIDENCE_MISMATCH
    assert op.additional_retries == 0 and len(op.writes) == 1
    assert prior.receipt.attempt_durability is D.UNKNOWN
    assert core.inspect(ticket).logical_outcome is (L.TERMINAL_COMMITTED if kind == "terminal" else L.UNRESOLVED)


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("corruption", ["character", "target", "command", "receipt", "receipt_attempt", "tracking", "recipient"])
@pytest.mark.parametrize("allocation_failure", [False, True])
def test_retired_unknown_reconciliation_latches_before_exception_and_survives_repair(
        stores, monkeypatch, kind, corruption, allocation_failure):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    aid = prior.physical.attempt_id
    command = core._command(core._record(ticket), operation)
    commands = getattr(source, f"_unknown_{kind}_commands")
    receipts = getattr(source, f"_unknown_{kind}_receipts")
    tracking = source._turn_tracking[aid]
    original_receipt = prior.receipt
    root = inspector._app_root
    method = f"reconcile_unknown_{kind}"
    submit = getattr(inspector, method)
    propagated = []

    class NoNewLatchEntries(set):
        def add(self, value):
            raise MemoryError("synthetic diagnostic latch allocation failure")

    monkeypatch.setattr(source, "_turn_evidence_mismatches", NoNewLatchEntries())

    def corrupt_then_submit(value, previous, receipt, **kwargs):
        if corruption == "character":
            commands[aid] = replace(command, character_id="other")
        elif corruption == "target":
            inspector._app_root = root / "other"
        elif corruption == "command":
            commands[aid] = (replace(command, user_text="different", user_utf8_bytes=9) if kind == "initial" else
                             replace(command, assistant_text="different", assistant_utf8_bytes=9))
        elif corruption == "receipt":
            receipts[aid] = replace(receipt, owner_session_id="0" * 32)
        elif corruption == "receipt_attempt":
            receipt = replace(receipt, attempt_id="0" * 32)
        elif corruption == "recipient":
            tracking.result_owner = object()
        else:
            del source._turn_tracking[aid]
        try:
            return submit(value, previous, receipt, **kwargs)
        except Exception as exc:
            propagated.append(type(exc))
            raise

    monkeypatch.setattr(inspector, method, corrupt_then_submit)
    old_new = StorageEvidenceMismatch.__new__
    failures = []

    def fail_new(cls, *args, **kwargs):
        if not failures:
            failures.append(True)
            raise MemoryError("single-shot typed mismatch allocation failure")
        return old_new(cls, *args, **kwargs)

    if allocation_failure:
        monkeypatch.setattr(StorageEvidenceMismatch, "__new__", staticmethod(fail_new))
    core.request_reconciliation(ticket, operation, inspector)
    monkeypatch.setattr(StorageEvidenceMismatch, "__new__", old_new)
    reconciliation = op.reconciliations[0]
    assert propagated == [MemoryError if allocation_failure else StorageEvidenceMismatch]
    assert reconciliation.submission_owner.evidence_mismatch
    assert reconciliation.future is None and not reconciliation.complete
    assert not source._turn_evidence_mismatches
    if corruption != "tracking":
        assert tracking.evidence_mismatch and source.turn_evidence_mismatch(aid)
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    commands[aid], receipts[aid] = command, original_receipt
    source._turn_tracking[aid] = tracking
    tracking.result_owner = prior.result_owner
    inspector._app_root = root
    monkeypatch.setattr(inspector, method, submit)
    core.cancel(ticket)
    core.shutdown()
    for _ in range(3):
        core.advance()
        with pytest.raises(ValueError):
            core.request_reconciliation(ticket, operation, inspector)
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.progress is P.BLOCKED
    assert view.logical_outcome is L.UNRESOLVED and not view.retired and not op.confirmed
    if kind == "initial":
        assert view.materialization is M.UNCONFIRMED and not core._record(ticket).terminal.writes
    assert not core.record_provider_entry(ticket, request)
    assert op.additional_retries == 0 and len(op.writes) == 1
    assert inspector.observe().pending_physical_work == 0
    inspector.close()
    assert inspector.observe().physically_closed and not core.observe().settled


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("boundary", ["validation", "method_lookup", "future", "job", "queue_before"])
@pytest.mark.parametrize("redrive", ["advance", "explicit"])
@pytest.mark.parametrize("failure_count", [1, 3])
def test_reconciliation_proven_presubmission_failure_redrives_same_obligation(
        stores, monkeypatch, kind, boundary, redrive, failure_count):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    submitted = []
    queue = inspector._thread.commands
    put = queue.put

    def count_put(job, *args, **kwargs):
        if isinstance(job, (storage._InspectInitialJob, storage._InspectTerminalJob)):
            submitted.append(job)
        return put(job, *args, **kwargs)

    monkeypatch.setattr(queue, "put", count_put)
    if boundary == "validation":
        target, name = core, "_validate_receipt"
    elif boundary == "method_lookup":
        target, name = ConversationStore, "__getattribute__"
    elif boundary == "future":
        target, name = storage, "Future"
    elif boundary == "job":
        target, name = storage, f"_{kind}_result"
    else:
        target, name = queue, "put"
    original = getattr(target, name)
    faults = [failure_count]
    # Exhausted business write retries cannot prevent mutation-free redrive.
    op.additional_retries = 2
    database = source._app_root / "conversations/conversations.sqlite3"
    image = database.read_bytes()

    def fail_before_acceptance(*args, **kwargs):
        applies = (boundary != "method_lookup" or
                   (args[0] is inspector and args[1] == f"reconcile_unknown_{kind}"))
        if applies and faults[0]:
            faults[0] -= 1
            raise MemoryError("synthetic proven pre-submission failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, fail_before_acceptance)
    core.request_reconciliation(ticket, operation, inspector)
    reconciliation = op.reconciliations[0]
    submission = reconciliation.submission_owner
    for _ in range(failure_count):
        assert reconciliation.failed and not reconciliation.complete and reconciliation.future is None
        assert not submission.accepted and not submission.acceptance_uncertain
        assert inspector.observe().pending_physical_work == 0 and not submitted
        observation = core.observe()
        assert observation.retry_or_reconciliation_pending and not observation.settled
        assert observation.pending_physical_work == 0 and observation.unresolved_logical_tickets == 1
        if not faults[0]:
            break
        if redrive == "advance":
            core.advance()
        else:
            core.request_reconciliation(ticket, operation, inspector)
    assert faults == [0] and op.reconciliations == [reconciliation]
    monkeypatch.setattr(target, name, original)
    if redrive == "explicit":
        core.request_reconciliation(ticket, operation, inspector)
    drive(core, lambda: reconciliation.complete)
    assert len(submitted) == 1 and op.reconciliations == [reconciliation]
    assert reconciliation.ingested and op.confirmed and not reconciliation.failed
    assert op.additional_retries == 2 and len(op.writes) == 1
    assert database.read_bytes() == image
    assert prior.receipt.attempt_durability is D.UNKNOWN
    assert core.inspect(ticket).block is not B.EVIDENCE_MISMATCH
    if kind == "terminal":
        assert core.inspect(ticket).retired and core.inspect(ticket).logical_outcome is L.TERMINAL_COMMITTED
    else:
        assert not core.record_provider_entry(ticket, request) and not core._record(ticket).terminal.writes


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("boundary", ["classification", "queue_after", "wake", "api_return", "uncertain_return"])
@pytest.mark.parametrize("closing", [False, True])
def test_reconciliation_accepted_or_uncertain_failure_recovers_existing_future_without_duplicate(
        stores, monkeypatch, kind, boundary, closing):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    queue = inspector._thread.commands
    put = queue.put
    submitted = []
    blocked, release = Event(), Event()
    inspect_name = f"_inspect_{kind}"
    inspect = getattr(storage, inspect_name)

    def held_inspection(*args, **kwargs):
        blocked.set()
        assert release.wait(10)
        return inspect(*args, **kwargs)

    monkeypatch.setattr(storage, inspect_name, held_inspection)

    def queue_fault(job, *args, **kwargs):
        if isinstance(job, (storage._InspectInitialJob, storage._InspectTerminalJob)):
            submitted.append(job)
            if boundary in ("queue_after", "wake"):
                # Fail inside _put's post-append accounting, before notify.
                class FailingGeneration(int):
                    def __add__(self, value):
                        queue.generation = int(self)
                        raise MemoryError("synthetic accepted queue accounting failure")
                queue.generation = FailingGeneration(queue.generation)
        return put(job, *args, **kwargs)

    monkeypatch.setattr(queue, "put", queue_fault)
    if boundary == "classification":
        def fail_fallible_classification_after_append(value, types):
            if ((type(value) is storage._InspectInitialJob or type(value) is storage._InspectTerminalJob)
                    and any(held is value for held in queue.queue)):
                raise MemoryError("synthetic classification allocation after acceptance")
            return isinstance(value, types)

        monkeypatch.setattr(storage, "isinstance", fail_fallible_classification_after_append, raising=False)
    if boundary == "wake":
        wake = queue._wake_accepted
        failures = [1]

        def fail_wake_once():
            if failures[0]:
                failures[0] -= 1
                raise MemoryError("synthetic accepted notification failure")
            wake()

        monkeypatch.setattr(queue, "_wake_accepted", fail_wake_once)
    method = f"reconcile_unknown_{kind}"
    submit = getattr(inspector, method)

    def return_fault(*args, **kwargs):
        future = submit(*args, **kwargs)
        if boundary == "uncertain_return":
            kwargs["submission_owner"].accepted = False
            kwargs["submission_owner"].acceptance_uncertain = True
        raise MemoryError("synthetic lost accepted API return")

    if boundary not in ("classification", "queue_after", "wake"):
        monkeypatch.setattr(inspector, method, return_fault)
    core.request_reconciliation(ticket, operation, inspector)
    reconciliation = op.reconciliations[0]
    future = reconciliation.future
    close_thread = None
    close_errors = []

    def close_inspector():
        try:
            inspector.close()
        except Exception as exc:
            close_errors.append(exc)

    try:
        assert future is reconciliation.submission_owner.future and future is not None
        core.advance()  # Re-notify an accepted queue whose first wake also failed.
        assert blocked.wait(10)
        assert len(submitted) == 1 and inspector.observe().pending_physical_work
        core.cancel(ticket)
        core.shutdown()
        core.request_reconciliation(ticket, operation, inspector)
        core.advance()
        assert reconciliation.future is future and not reconciliation.complete and len(submitted) == 1
        if closing:
            close_thread = Thread(target=close_inspector)
            close_thread.start()
            deadline = monotonic() + 5
            while inspector.phase is not StoragePhase.CLOSING and monotonic() < deadline:
                Event().wait(0.001)
            assert inspector.phase is StoragePhase.CLOSING
            core.advance()
            assert not reconciliation.complete and reconciliation.future is future
    finally:
        release.set()
        if close_thread is not None:
            close_thread.join(10)
            assert not close_thread.is_alive() and not close_errors
    drive(core, lambda: reconciliation.complete)
    assert reconciliation.result is Future.result(future, 0)
    assert reconciliation.ingested and len(submitted) == 1 and op.confirmed
    assert op.additional_retries == 0 and len(op.writes) == 1
    assert prior.receipt.attempt_durability is D.UNKNOWN and not core.record_provider_entry(ticket, request)
    assert core.inspect(ticket).logical_outcome is (L.TERMINAL_COMMITTED if kind == "terminal" else L.UNRESOLVED)


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("published", [False, True])
def test_reconciliation_closed_store_publication_failure_keeps_obligation(stores, monkeypatch, kind, published):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    inspector.close()
    core.cancel(ticket)
    core.shutdown()
    set_result = Future.set_result
    faults, acquired = [1], []

    def fail_once(future, result):
        acquired.append(result)
        if faults[0]:
            faults[0] -= 1
            if published:
                set_result(future, result)
            raise MemoryError("synthetic blocked publication failure")
        return set_result(future, result)

    monkeypatch.setattr(Future, "set_result", fail_once)
    core.request_reconciliation(ticket, operation, inspector)
    reconciliation = op.reconciliations[0]
    future = reconciliation.future
    assert future is not None
    assert not reconciliation.complete and not op.confirmed
    core.advance()
    assert reconciliation.complete and reconciliation.ingested
    assert op.reconciliations == [reconciliation] and op.reconciliation_required
    assert core.inspect(ticket).logical_outcome is L.UNRESOLVED and not core.inspect(ticket).retired
    assert core.observe().pending_physical_work == 0 and not core.observe().settled
    assert op.additional_retries == 0 and prior.receipt.attempt_durability is D.UNKNOWN
    assert acquired == [reconciliation.result] and reconciliation.result is acquired[0]
    assert reconciliation.submission_owner.pending_result is None
    if published:
        assert reconciliation.result is Future.result(future, 0)


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("helper_failures", [1, 3])
@pytest.mark.parametrize("publication_failures", [0, 2])
@pytest.mark.parametrize("before_acquisition", [False, True])
def test_reconciliation_acquisition_retains_result_before_fallible_completion(
        stores, monkeypatch, kind, helper_failures, publication_failures, before_acquisition):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    entered, release = Event(), Event()
    acquired, submitted, helper_values, publication_values, callbacks = [], [], [], [], []
    inspect = getattr(storage, f"_inspect_{kind}")
    complete = getattr(storage._StorageThread, f"_complete_{kind}_inspection")
    queue = inspector._thread.commands
    put = queue.put
    helper_left, publication_left = [helper_failures], [publication_failures]
    database = source._app_root / "conversations/conversations.sqlite3"
    image = database.read_bytes()
    op.additional_retries = 2

    def inspect_result(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        if before_acquisition:
            raise MemoryError("synthetic failure before canonical acquisition")
        result = inspect(*args, **kwargs)
        acquired.append(result)
        return result

    def fail_helper_entry(future, result, submission=None):
        helper_values.append(result)
        if helper_left[0]:
            helper_left[0] -= 1
            raise MemoryError("synthetic completion helper entry failure")
        return complete(future, result, submission)

    class PublicationFuture(Future):
        def __init__(self):
            super().__init__()
            self.add_done_callback(lambda future: callbacks.append(Future.result(future, 0)))

        def set_result(self, result):
            publication_values.append(result)
            if publication_left[0]:
                publication_left[0] -= 1
                raise MemoryError("synthetic repeated publication failure")
            return super().set_result(result)

    def count_put(job, *args, **kwargs):
        if type(job) in (storage._InspectInitialJob, storage._InspectTerminalJob):
            submitted.append(job)
        return put(job, *args, **kwargs)

    monkeypatch.setattr(storage, f"_inspect_{kind}", inspect_result)
    monkeypatch.setattr(storage._StorageThread, f"_complete_{kind}_inspection", staticmethod(fail_helper_entry))
    monkeypatch.setattr(storage, "Future", PublicationFuture)
    monkeypatch.setattr(queue, "put", count_put)
    core.request_reconciliation(ticket, operation, inspector)
    reconciliation = op.reconciliations[0]
    future = reconciliation.future
    try:
        assert entered.wait(10)
    finally:
        release.set()
    assert inspector._settlement_attempt.wait(10)
    exact = submitted[0].fallback if before_acquisition else acquired[0]
    for _ in range(helper_failures + publication_failures + 1):
        if not Future.done(future):
            assert reconciliation.submission_owner.pending_result is exact
            assert inspector._thread._active_job is submitted[0]
            core.advance()
            core.request_reconciliation(ticket, operation, inspector)
            assert reconciliation.future is future and not reconciliation.complete
            assert core.observe().pending_physical_work and not core.observe().settled
        try:
            inspector.close()
            break
        except RuntimeError as exc:
            assert isinstance(exc.__cause__, MemoryError)
    assert inspector.observe().physically_closed
    drive(core, lambda: reconciliation.complete)
    assert helper_left == publication_left == [0]
    assert all(value is exact for value in helper_values + publication_values)
    assert callbacks == [exact] and Future.result(future, 0) is exact and reconciliation.result is exact
    assert reconciliation.submission_owner.pending_result is None
    assert len(submitted) == 1 and op.reconciliations == [reconciliation]
    assert op.additional_retries == 2 and len(op.writes) == 1
    assert prior.receipt.attempt_durability is D.UNKNOWN and database.read_bytes() == image
    assert not core.record_provider_entry(ticket, request)
    if before_acquisition:
        assert not acquired and exact.receipt.reason is (IR.RECOVERY_REQUIRED if kind == "initial" else TR.RECOVERY_REQUIRED)
        assert not op.confirmed and core.inspect(ticket).logical_outcome is L.UNRESOLVED
    else:
        assert exact.receipt.reason is (IR.EXACT_REPLAY if kind == "initial" else TR.EXACT_REPLAY)
        assert op.confirmed and reconciliation.ingested
        assert core.inspect(ticket).logical_outcome is (L.TERMINAL_COMMITTED if kind == "terminal" else L.UNRESOLVED)
    assert core.observe().settled is (kind == "terminal" and not before_acquisition)


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("failure", ["none", "publication_before", "publication_after", "callback", "cancellation", "active_release"])
@pytest.mark.parametrize("uncertain", [False, True])
@pytest.mark.parametrize("closing", [False, True])
@pytest.mark.parametrize("helper_failure", [False, True])
def test_reconciliation_publication_boundary_retains_exact_work_without_resubmission(
        stores, monkeypatch, kind, failure, uncertain, closing, helper_failure):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    blocked, release = Event(), Event()
    inspected, submitted, callbacks, failures = [], [], [], []
    inspect = getattr(storage, f"_inspect_{kind}")
    complete = getattr(storage._StorageThread, f"_complete_{kind}_inspection")
    helper_values, helper_faults = [], []
    thread = inspector._thread
    release_active = thread._release_active_job
    release_faults = []
    queue = inspector._thread.commands
    put = queue.put
    database = source._app_root / "conversations/conversations.sqlite3"
    image = database.read_bytes()
    op.additional_retries = 2

    def hold_inspection(*args, **kwargs):
        blocked.set()
        assert release.wait(10)
        result = inspect(*args, **kwargs)
        inspected.append(result)
        return result

    def count_put(job, *args, **kwargs):
        if type(job) in (storage._InspectInitialJob, storage._InspectTerminalJob):
            submitted.append(job)
        return put(job, *args, **kwargs)

    def fail_helper_once(future, result, submission=None):
        helper_values.append(result)
        if helper_failure and not helper_faults:
            helper_faults.append(result)
            raise MemoryError("synthetic helper entry failure with publication/close overlap")
        return complete(future, result, submission)

    def fail_active_release_once():
        job = thread._active_job
        if (failure == "active_release" and not release_faults and submitted
                and job is submitted[0] and Future.done(job.future)):
            release_faults.append(job)
            assert job.submission_owner.pending_result is None
            raise MemoryError("synthetic active-job release after completed publication")
        return release_active()

    class CallbackFailure(BaseException):
        pass

    def fail_callback(future):
        callbacks.append(Future.result(future, 0))
        raise CallbackFailure("synthetic callback failure after publication")

    class PublicationFuture(Future):
        def __init__(self):
            super().__init__()
            if failure == "callback":
                self.add_done_callback(fail_callback)

        def set_result(self, result):
            if failure in ("publication_before", "publication_after") and not failures:
                failures.append(result)
                if failure == "publication_after":
                    super().set_result(result)
                raise MemoryError("single-shot inspection publication failure")
            return super().set_result(result)

    monkeypatch.setattr(storage, f"_inspect_{kind}", hold_inspection)
    monkeypatch.setattr(storage._StorageThread, f"_complete_{kind}_inspection", staticmethod(fail_helper_once))
    monkeypatch.setattr(thread, "_release_active_job", fail_active_release_once)
    monkeypatch.setattr(queue, "put", count_put)
    monkeypatch.setattr(storage, "Future", PublicationFuture)
    method = f"reconcile_unknown_{kind}"
    submit = getattr(inspector, method)

    def uncertain_return(*args, **kwargs):
        submit(*args, **kwargs)
        slot = kwargs["submission_owner"]
        slot.accepted, slot.acceptance_uncertain = False, True
        raise MemoryError("synthetic lost acceptance return")

    if uncertain:
        monkeypatch.setattr(inspector, method, uncertain_return)
    core.request_reconciliation(ticket, operation, inspector)
    reconciliation = op.reconciliations[0]
    future = reconciliation.future
    close_thread = None
    close_errors = []

    def close_inspector():
        try:
            inspector.close()
        except BaseException as exc:
            close_errors.append(exc)

    try:
        assert blocked.wait(10)
        assert future is reconciliation.submission_owner.future and len(submitted) == 1
        if failure == "cancellation":
            assert future.cancel()
        core.cancel(ticket)
        core.shutdown()
        if closing:
            close_thread = Thread(target=close_inspector)
            close_thread.start()
            deadline = monotonic() + 5
            while inspector.phase is not StoragePhase.CLOSING and monotonic() < deadline:
                Event().wait(0.001)
            assert inspector.phase is StoragePhase.CLOSING
        for _ in range(3):
            core.request_reconciliation(ticket, operation, inspector)
            core.advance()
            assert reconciliation.future is future and not reconciliation.complete and len(submitted) == 1
            assert core.observe().retry_or_reconciliation_pending and not core.observe().settled
    finally:
        release.set()
        if close_thread is not None:
            close_thread.join(10)
            assert not close_thread.is_alive()
            if close_errors:
                assert helper_failure and failure in ("publication_before", "active_release")
                assert len(close_errors) == 1 and isinstance(close_errors[0].__cause__, MemoryError)
    if helper_failure or failure in ("publication_before", "active_release"):
        # An escaped publication frame fails storage closed. Explicit physical
        # close still proves QThread return independently of recovered evidence.
        for _ in range(3):
            try:
                inspector.close()
                break
            except RuntimeError as exc:
                assert helper_failure and failure in ("publication_before", "active_release")
                assert isinstance(exc.__cause__, MemoryError)
                assert reconciliation.submission_owner.pending_result is (None if failure == "active_release" else inspected[0])
                assert inspector._thread._active_job is submitted[0]
                core.advance()
                if op.reconciliation_required:
                    core.request_reconciliation(ticket, operation, inspector)
                else:
                    with pytest.raises(ValueError):
                        core.request_reconciliation(ticket, operation, inspector)
                assert reconciliation.future is future and len(submitted) == 1
        assert inspector.observe().physically_closed
    drive(core, lambda: reconciliation.complete)
    assert op.reconciliations == [reconciliation] and len(submitted) == 1
    assert op.additional_retries == 2 and len(op.writes) == 1
    assert helper_faults == ([inspected[0]] if helper_failure else [])
    assert release_faults == ([submitted[0]] if failure == "active_release" else [])
    assert all(value is inspected[0] for value in helper_values)
    assert reconciliation.submission_owner.pending_result is None
    assert database.read_bytes() == image and prior.receipt.attempt_durability is D.UNKNOWN
    assert not core.record_provider_entry(ticket, request)
    view = core.inspect(ticket)
    if failure == "cancellation":
        # Cancellation raced an already executing inspection. Its eventual
        # exact acquisition is evidence even without Future publication.
        assert future.cancelled() and reconciliation.result is inspected[0]
        assert reconciliation.ingested and op.confirmed and view.block is not B.EVIDENCE_MISMATCH
        assert view.logical_outcome is (L.TERMINAL_COMMITTED if kind == "terminal" else L.UNRESOLVED)
        if kind == "initial":
            assert view.progress is P.BLOCKED and not view.retired
    else:
        assert inspected and reconciliation.result is inspected[0] and Future.result(future, 0) is inspected[0]
        assert reconciliation.ingested and op.confirmed and view.block is not B.EVIDENCE_MISMATCH
        assert callbacks == ([inspected[0]] if failure == "callback" else [])
        assert view.logical_outcome is (L.TERMINAL_COMMITTED if kind == "terminal" else L.UNRESOLVED)
        if kind == "initial":
            assert view.progress is P.BLOCKED and not core._record(ticket).terminal.writes
    inspector.close()
    assert core.observe().settled is (kind == "terminal")


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("uncertain", [False, True])
def test_reconciliation_published_future_does_not_complete_held_callback_or_close(
        stores, monkeypatch, kind, uncertain):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    published, release = Event(), Event()
    submitted, close_errors = [], []
    queue = inspector._thread.commands
    put = queue.put
    database = source._app_root / "conversations/conversations.sqlite3"
    image = database.read_bytes()
    op.additional_retries = 2

    class CallbackFailure(BaseException):
        pass

    def hold_callback(future):
        published.set()
        assert release.wait(10)
        raise CallbackFailure("synthetic held publication callback failure")

    class CallbackFuture(Future):
        def __init__(self):
            super().__init__()
            self.add_done_callback(hold_callback)

    def count_put(job, *args, **kwargs):
        if type(job) in (storage._InspectInitialJob, storage._InspectTerminalJob):
            submitted.append(job)
        return put(job, *args, **kwargs)

    monkeypatch.setattr(queue, "put", count_put)
    monkeypatch.setattr(storage, "Future", CallbackFuture)
    method = f"reconcile_unknown_{kind}"
    submit = getattr(inspector, method)

    def uncertain_return(*args, **kwargs):
        submit(*args, **kwargs)
        slot = kwargs["submission_owner"]
        slot.accepted, slot.acceptance_uncertain = False, True
        raise MemoryError("synthetic lost callback-active API return")

    if uncertain:
        monkeypatch.setattr(inspector, method, uncertain_return)
    core.request_reconciliation(ticket, operation, inspector)
    reconciliation = op.reconciliations[0]
    future = reconciliation.future
    close_thread = None

    def close_inspector():
        try:
            inspector.close()
        except BaseException as exc:
            close_errors.append(exc)

    try:
        assert published.wait(10) and Future.done(future)
        result = Future.result(future, 0)
        assert reconciliation.submission_owner.pending_result is result
        core.cancel(ticket)
        core.shutdown()
        close_thread = Thread(target=close_inspector)
        close_thread.start()
        deadline = monotonic() + 5
        while inspector.phase is not StoragePhase.CLOSING and monotonic() < deadline:
            Event().wait(0.001)
        assert inspector.phase is StoragePhase.CLOSING
        for _ in range(3):
            if op.reconciliation_required:
                core.request_reconciliation(ticket, operation, inspector)
            else:
                with pytest.raises(ValueError):
                    core.request_reconciliation(ticket, operation, inspector)
            core.advance()
            assert reconciliation.future is future and reconciliation.result is result
            assert reconciliation.ingested and op.confirmed and not reconciliation.complete
            assert len(submitted) == 1 and not core.inspect(ticket).retired
            assert core.observe().pending_physical_work and not core.observe().settled
    finally:
        release.set()
        if close_thread is not None:
            close_thread.join(10)
            assert not close_thread.is_alive() and not close_errors
    drive(core, lambda: reconciliation.complete)
    assert reconciliation.result is result and reconciliation.submission_owner.pending_result is None
    assert len(submitted) == 1 and op.additional_retries == 2 and len(op.writes) == 1
    assert database.read_bytes() == image and prior.receipt.attempt_durability is D.UNKNOWN
    assert core.inspect(ticket).logical_outcome is (L.TERMINAL_COMMITTED if kind == "terminal" else L.UNRESOLVED)
    assert core.observe().settled is (kind == "terminal")


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_reconciliation_unknown_adapter_acceptance_without_future_never_resubmits(stores, monkeypatch, kind):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    calls = []

    def uncertain(*args, **kwargs):
        calls.append(kwargs["submission_owner"])
        raise MemoryError("synthetic unprovable adapter acceptance")

    monkeypatch.setattr(inspector, f"reconcile_unknown_{kind}", uncertain)
    core.request_reconciliation(ticket, operation, inspector)
    reconciliation = op.reconciliations[0]
    assert reconciliation.submission_owner.acceptance_uncertain and reconciliation.future is None
    core.cancel(ticket)
    core.shutdown()
    inspector.close()
    for _ in range(3):
        core.request_reconciliation(ticket, operation, inspector)
        core.advance()
    assert calls == [reconciliation.submission_owner] and not reconciliation.complete
    assert core.inspect(ticket).logical_outcome is L.UNRESOLVED and not core.inspect(ticket).retired
    assert core.observe().pending_physical_work and core.observe().retry_or_reconciliation_pending
    assert op.additional_retries == 0 and len(op.writes) == 1


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_reconciliation_registration_reentry_uses_same_obligation(stores, monkeypatch, kind):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    method = f"reconcile_unknown_{kind}"
    submit = getattr(inspector, method)
    calls = []

    def reenter(*args, **kwargs):
        calls.append(kwargs["submission_owner"])
        core.request_reconciliation(ticket, operation, inspector)
        core.cancel(ticket)
        core.shutdown()
        core.advance()
        return submit(*args, **kwargs)

    monkeypatch.setattr(inspector, method, reenter)
    core.request_reconciliation(ticket, operation, inspector)
    reconciliation = op.reconciliations[0]
    drive(core, lambda: reconciliation.complete)
    assert calls == [reconciliation.submission_owner] and op.reconciliations == [reconciliation]
    assert reconciliation.ingested and op.confirmed and op.additional_retries == 0
    assert core.inspect(ticket).logical_outcome is (L.TERMINAL_COMMITTED if kind == "terminal" else L.UNRESOLVED)


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("corruption", ["future", "attempt_id"])
@pytest.mark.parametrize("allocation_failure", [False, True])
def test_reconciliation_submission_owner_contradiction_blocks_after_repair(
        stores, monkeypatch, kind, corruption, allocation_failure):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    method = f"reconcile_unknown_{kind}"
    submit = getattr(inspector, method)
    originals = []

    def replace_return(*args, **kwargs):
        future = submit(*args, **kwargs)
        result = Future.result(future, 10)
        originals.append(result)
        if corruption == "future":
            other = Future()
            other.set_result(result)
            return other
        with future._condition:
            future._result = replace(result, receipt=replace(result.receipt, attempt_id="0" * 32))
        return future

    monkeypatch.setattr(inspector, method, replace_return)
    old_new = StorageEvidenceMismatch.__new__
    failures = []

    def fail_new(cls, *args, **kwargs):
        if not failures:
            failures.append(True)
            raise MemoryError("single-shot inspection owner mismatch allocation failure")
        return old_new(cls, *args, **kwargs)

    if allocation_failure:
        monkeypatch.setattr(StorageEvidenceMismatch, "__new__", staticmethod(fail_new))
    core.request_reconciliation(ticket, operation, inspector)
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    if allocation_failure:
        assert failures == [True]
    monkeypatch.setattr(StorageEvidenceMismatch, "__new__", old_new)
    reconciliation = op.reconciliations[0]
    future = reconciliation.submission_owner.future
    if future is not None:
        with future._condition:
            future._result = originals[0]
    for _ in range(3):
        core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH and not core.inspect(ticket).retired
    assert core.inspect(ticket).logical_outcome is L.UNRESOLVED and not op.confirmed
    assert not core.record_provider_entry(ticket, request) and op.additional_retries == 0
    inspector.close()
    assert inspector.observe().physically_closed and not core.observe().settled


def test_duplicate_notification_callback_failure_and_close_race_keep_ownership(stores, monkeypatch):
    entered, release, close_done = Event(), Event(), Event()
    make, _ = stores
    source = make()
    core = TurnPersistenceOwner(source)
    submit = source.write_terminal_turn
    errors = []

    def terminal(command, **kwargs):
        result = submit(command, **kwargs)

        def callback(future):
            # Publication is not callback return or attempt retirement.
            core.advance()
            core.shutdown()
            entered.set()
            assert release.wait(10)
            raise RuntimeError("synthetic callback failure")

        result.future.add_done_callback(callback)
        return result

    monkeypatch.setattr(source, "write_terminal_turn", terminal)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    winner = core.complete_final(ticket, request, "final", complete=True, exact_live=True)
    # Run advance on another caller thread: a completed Future can invoke an
    # added callback synchronously, still covered by the reserved write owner.
    advance = Thread(target=core.advance)
    advance.start()
    assert entered.wait(10)

    def close():
        try:
            source.close()
        except RuntimeError as exc:
            errors.append(type(exc))
        finally:
            close_done.set()

    closer = Thread(target=close)
    closer.start()
    release.set()
    advance.join(10)
    closer.join(10)
    assert not advance.is_alive() and not closer.is_alive() and close_done.is_set()
    drive(core, lambda: core.inspect(ticket).retired)
    source.close()
    before = core.observe()
    for _ in range(5):
        core.advance()
    assert core.inspect(ticket).semantic is winner
    assert len(core.inspect(ticket).terminal_receipts) == 1
    assert core.observe().settled and core.observe().obligation_generation >= before.obligation_generation


def test_late_logical_initial_commit_on_permitted_gate_saves_exact_frozen_payload():
    source = FakeStore(initial=[(D.UNKNOWN, facts(C.BUSY))])
    now = [0.0]
    core = TurnPersistenceOwner(source, monotonic_clock=lambda: now[0])
    ticket, request = prepare(core)
    core.advance()
    payload = core.terminal_payload(ticket)
    original = core.inspect(ticket).initial_receipts[0]
    core.stop_saving(ticket)
    source.close()
    core.advance()
    inspector = FakeStore(terminal=[(D.NOT_COMMITTED, facts(C.BUSY)), (D.COMMITTED, None)])
    inspector.reconciliation_result = lambda command, attempt: storage._initial_result(
        command, inspector.owner_session_id, attempt, D.NOT_COMMITTED, IE.CONFIRMED,
        II.EXACT_PRIOR_COMMIT, IR.EXACT_REPLAY, WriteStage.PRECHECK, actual_store_id=source.store_id,
        parent=ParentObservation.LIVE, turn=TurnObservation.PENDING, seq=1)
    core.request_reconciliation(ticket, O.INITIAL, inspector)
    core.advance()
    assert inspector.terminal_commands == [payload]
    assert not core.record_provider_entry(ticket, request)
    assert core.snapshot_for(ticket, request) is None
    assert core.inspect(ticket).initial_receipts == (original,)
    assert core.inspect(ticket).initial_reconciliation_receipts[0].attempt_durability is D.NOT_COMMITTED
    # Ending initial continuation cannot remove the distinct terminal retry.
    assert core.next_retry_at() is not None
    now[0] = core.next_retry_at()
    core.advance()
    core.advance()
    assert core.inspect(ticket).retired and inspector.terminal_commands == [payload, payload]


def test_cancelled_reconciliation_can_be_redriven_without_write_retry_or_budget_reset():
    source = FakeStore(initial=[(D.UNKNOWN, None)])
    core = TurnPersistenceOwner(source)
    ticket, _ = prepare(core)
    core.advance()
    source.close()
    core.advance()
    inspector = FakeStore()
    cancelled = Future()
    cancelled.cancel()
    inspector.reconcile_unknown_initial = lambda *args, **kwargs: cancelled
    core.request_reconciliation(ticket, O.INITIAL, inspector)
    core.advance()
    assert core.inspect(ticket).logical_outcome is L.UNRESOLVED
    assert core.inspect(ticket).initial_additional_retries == 0
    inspector.reconcile_unknown_initial = lambda command, *args, **kwargs: completed_initial_reconciliation(inspector, command)
    core.request_reconciliation(ticket, O.INITIAL, inspector)
    core.advance()
    assert core.inspect(ticket).retired
    assert len(source.initial_commands) == 1 and len(inspector.terminal_commands) == 1


def completed_initial_reconciliation(store, command):
    future = Future()
    future.set_result(storage._initial_result(command, store.owner_session_id, uuid4().hex, D.NOT_COMMITTED,
        IE.CONFIRMED, II.EXACT_PRIOR_COMMIT, IR.EXACT_REPLAY, WriteStage.PRECHECK,
        actual_store_id=store.store_id, parent=ParentObservation.LIVE, turn=TurnObservation.PENDING, seq=1))
    return future


def test_observation_failure_or_changing_generations_never_become_zero_or_complete():
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    prepare(core)
    observe = store.observe

    def changes():
        store.generation += 1
        return observe()

    store.observe = changes
    with pytest.raises(PersistenceObservationUnavailable):
        core.observe()

    def fails():
        raise RuntimeError("synthetic observation failure")

    store.observe = fails
    with pytest.raises(RuntimeError):
        core.observe()


@pytest.mark.parametrize("complete,text,live,state", [
    (False, "partial", True, TurnState.FAILED), (True, "", True, TurnState.FAILED),
    (True, "valid", False, None),
])
def test_success_requires_complete_nonempty_exact_live_final(complete, text, live, state):
    core = TurnPersistenceOwner(FakeStore())
    ticket, request = prepare(core)
    assert core.complete_final(ticket, request, text, complete=complete, exact_live=live) is None
    ready(core, ticket, request)
    assert core.complete_final(ticket, object(), text, complete=complete, exact_live=live) is None
    result = core.complete_final(ticket, request, text, complete=complete, exact_live=live)
    assert (result.state if result else None) is state


def test_admission_exception_after_transfer_keeps_original_obligation_without_resubmitting():
    store = FakeStore()
    submit = store.write_initial_turn

    def transferred_then_raised(command, **kwargs):
        submit(command, **kwargs)
        raise RuntimeError("synthetic adapter return failure")

    store.write_initial_turn = transferred_then_raised
    core = TurnPersistenceOwner(store)
    ticket, _ = prepare(core)
    for _ in range(5):
        core.advance()
    assert len(store.initial_commands) == 1 and core.inspect(ticket).block is B.SUBMISSION_FAILED
    assert core.observe().pending_physical_work and core.observe().unresolved_logical_tickets == 1
    core.stop_saving(ticket)
    assert not core.resolve_not_materialized(ticket, NonMaterializedDataOwner())


def test_preparation_failure_reason_and_terminal_timestamp_are_captured_once():
    clock = [50]
    core = TurnPersistenceOwner(FakeStore(), utc_clock=lambda: clock[0])
    ticket, _ = prepare(core)
    result = core.reject_preparation(ticket, PreparationFailure.WORKER_DISPATCH_FAILED)
    assert result.terminal_at_us == 101
    assert result.reason_code == "worker_dispatch_failed"
    payload = core.terminal_payload(ticket)
    clock[0] = 999
    assert core.cancel(ticket) is result and core.terminal_payload(ticket) is payload
    core.advance()
    assert core.inspect(ticket).retired


@pytest.mark.parametrize("boundary", ["put", "get"])
def test_observation_generation_fault_cannot_orphan_an_accepted_job(stores, monkeypatch, boundary):
    make, _ = stores
    source = make()
    core = TurnPersistenceOwner(source)
    drive(core, lambda: source.observe().pending_physical_work == 0)
    queue = source._thread.commands
    failures = [1]

    class FailingGeneration(int):
        def __add__(self, value):
            if failures[0]:
                failures[0] -= 1
                raise MemoryError("synthetic observation generation allocation failure")
            return int(self) + value

    if boundary == "put":
        with queue.mutex:
            queue.generation = FailingGeneration(queue.generation)
    else:
        get = queue._get

        def get_with_generation_fault():
            queue.generation = FailingGeneration(queue.generation)
            return get()

        monkeypatch.setattr(queue, "_get", get_with_generation_fault)
    ticket, request = prepare(core)
    if boundary == "put":
        ready(core, ticket, request)
        core.cancel(ticket)
        drive(core, lambda: core.inspect(ticket).retired)
        assert core.inspect(ticket).logical_outcome is L.TERMINAL_COMMITTED
    else:
        drive(core, lambda: bool(core.inspect(ticket).initial_receipts))
        receipt = core.inspect(ticket).initial_receipts[0]
        assert receipt.attempt_durability is D.NOT_COMMITTED
        assert core.inspect(ticket).materialization is M.UNCONFIRMED
        assert core.snapshot_for(ticket, request) is None
    source.close()
    assert source.observe().pending_physical_work == source.observe().pending_handoffs == 0


def test_inconsistent_terminal_commit_evidence_stays_blocked_without_replacing_winner():
    source = FakeStore()
    core = TurnPersistenceOwner(source)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    winner = core.complete_final(ticket, request, "final", complete=True, exact_live=True)
    submit = source.write_terminal_turn

    def inconsistent(command, **kwargs):
        submission = submit(command, **kwargs)
        result = submission.future.result()
        future = Future()
        future.set_result(replace(result, receipt=replace(result.receipt, stage=WriteStage.PRECHECK)))
        return TerminalSubmission(submission.attempt_id, future)

    source.write_terminal_turn = inconsistent
    for _ in range(3):
        core.advance()
    assert core.inspect(ticket).logical_outcome is L.UNRESOLVED
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH and not core.inspect(ticket).retired
    assert core.cancel(ticket) is winner
    assert len(source.terminal_commands) == 1


@pytest.mark.parametrize("outer, inner, expected", [
    ("cancel", "shutdown", TurnState.INTERRUPTED),
    ("shutdown", "cancel", TurnState.CANCELLED),
    ("final", "cancel", TurnState.CANCELLED),
    ("cancel", "cancel", TurnState.CANCELLED),
    ("final", "final", TurnState.SUCCEEDED),
])
@pytest.mark.parametrize("clock_failure", [False, True])
def test_semantic_clock_reentrancy_keeps_first_complete_winner(outer, inner, expected, clock_failure):
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    digest = core.snapshot_for(ticket, request).context_sha256
    actions = {
        "cancel": lambda text: core.cancel(ticket),
        "shutdown": lambda text: core.shutdown(),
        "final": lambda text: core.complete_final(ticket, request, text, complete=True, exact_live=True),
    }
    winner = []
    calls = []

    def clock():
        calls.append(True)
        if len(calls) == 1:
            actions[inner]("inner answer")
            winner.append((core.inspect(ticket).semantic, core.terminal_payload(ticket)))
            if clock_failure:
                raise MemoryError("outer clock failed after reentrant winner")
            return 900
        return 200

    core._utc = clock
    actions[outer]("outer answer")
    decision, payload = winner[0]
    assert core.inspect(ticket).semantic is decision
    assert core.terminal_payload(ticket) is payload
    assert decision.state is expected and payload.terminal_state is expected
    assert payload.terminal_at_us == decision.terminal_at_us == 200
    assert payload.terminal_op_id == decision.terminal_op_id
    assert payload.reason_code == decision.reason_code
    assert payload.context_sha256 == decision.context_sha256 == digest
    assert payload.assistant_text == ("inner answer" if expected is TurnState.SUCCEEDED else None)
    assert payload.assistant_utf8_bytes == decision.assistant_utf8_bytes
    core.cancel(ticket)
    core.shutdown()
    core.complete_final(ticket, request, "late answer", complete=True, exact_live=True)
    for _ in range(3):
        core.advance()
    assert core.inspect(ticket).semantic is decision and core.inspect(ticket).retired
    assert store.terminal_commands == [payload]


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("handoff_completed", [False, True])
def test_owner_redrives_same_attempt_retirement_after_handoff(kind, handoff_completed):
    class RetirementStore(FakeStore):
        def __init__(self):
            super().__init__()
            self.failed = False
            self.retired = set()
            self.collections = []
            self.delivery_done = set()

        def retire(self, attempt_id):
            if attempt_id in self.retired:
                return
            run = self.runs[attempt_id]
            initial = isinstance(run["result"], storage.InitialResult)
            tested = initial == (kind == "initial")
            if tested and handoff_completed and attempt_id not in self.delivery_done:
                return
            if run["receipt"] and run["history"]:
                if tested and not self.failed:
                    self.failed = True
                    raise MemoryError("single-shot physical retirement failure")
                self.retired.add(attempt_id)

        def collect_initial_result(self, attempt_id, **kwargs):
            self.collections.append(attempt_id)
            result = super().collect_initial_result(attempt_id, **kwargs)
            self.retire(attempt_id)
            return result

        collect_terminal_result = collect_initial_result

        def collect_initial_history_input(self, attempt_id, **kwargs):
            history = super().collect_initial_history_input(attempt_id, **kwargs)
            if not handoff_completed:
                self.retire(attempt_id)
            return history

        def observe_turn_attempt(self, attempt_id):
            observed = super().observe_turn_attempt(attempt_id)
            initial = isinstance(self.runs[attempt_id]["result"], storage.InitialResult)
            if initial == (kind == "initial") and handoff_completed and attempt_id not in self.delivery_done:
                return replace(observed, retired=False, delivery_settled=False, transaction_settled=False,
                               execution_pending=True)
            return replace(observed, retired=attempt_id in self.retired)

    store = RetirementStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    if kind == "terminal":
        # Finish the unrelated initial retirement before the tested terminal.
        aid = next(iter(store.runs))
        core.advance()
        store.retire(aid)
        core.advance()
        assert core.record_provider_entry(ticket, request)
        core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    core.advance()
    aid = list(store.runs)[-1]
    run = store.runs[aid]
    if handoff_completed:
        assert run["receipt"] and run["history"]
        store.delivery_done.add(aid)
        with pytest.raises(MemoryError, match="physical retirement"):
            store.retire(aid)  # delivery returns after the handoffs
    else:
        if kind == "terminal":
            # Receipt arrived through the Future, but storage handoff/retirement
            # is still owed. Exercise collection failure on the owner path.
            run["receipt"] = False
        core.advance()
    for _ in range(4):
        core.advance()
    assert store.failed and aid in store.retired
    assert core.inspect(ticket).physical_attempts[-1].complete
    if handoff_completed or kind == "terminal":
        assert aid in store.collections
    assert len(core.inspect(ticket).initial_receipts) == 1
    if kind == "initial":
        core.cancel(ticket)
        # This fake's delivery completes independently of receipt acknowledgement.
        core.advance()
        store.retire(list(store.runs)[-1])
    for _ in range(4):
        core.advance()
    assert core.inspect(ticket).retired
    assert len(store.initial_commands) == len(store.terminal_commands) == 1
    store.close()
    assert core.observe().settled


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("handoff_completed", [False, True])
def test_real_storage_retirement_fault_is_redriven_by_owner(stores, monkeypatch, kind, handoff_completed):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        winner = core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    prepared, execute, handed_off, release = Event(), Event(), Event(), Event()
    submissions, failures, callbacks = [], [], []
    real_submit = getattr(store, f"write_{kind}_turn")
    real_retire = getattr(store, f"_retire_{kind}_locked")

    def hook(event):
        if handoff_completed and event == f"before_{kind}_commit":
            prepared.set()
            assert execute.wait(10)

    def callback(future):
        core.advance()
        callbacks.append(core.inspect(ticket))
        handed_off.set()
        assert release.wait(10)

    def submit(command, **kwargs):
        submission = real_submit(command, **kwargs)
        submissions.append(submission)
        if handoff_completed:
            submission.future.add_done_callback(callback)
        return submission

    def retire(attempt_id):
        failures.append(attempt_id)
        monkeypatch.setattr(store, f"_retire_{kind}_locked", real_retire)
        raise MemoryError("single-shot exact attempt retirement failure")

    monkeypatch.setattr(store, "_hook", hook)
    monkeypatch.setattr(store, f"write_{kind}_turn", submit)
    monkeypatch.setattr(store, f"_retire_{kind}_locked", retire)
    if kind == "initial":
        ticket, request = prepare(core)
    else:
        core.advance()
    submission, = submissions
    try:
        if handoff_completed:
            assert prepared.wait(10)
            execute.set()
            assert handed_off.wait(10)
            physical = store.observe_turn_attempt(submission.attempt_id)
            assert physical.receipt_handed_off and physical.history_handed_off
            assert not physical.delivery_settled and not physical.retired
        else:
            store.read_context_history(CID, before_turn_seq=1).result(10)
            core.advance()
    finally:
        execute.set()
        release.set()
    if handoff_completed:
        assert store._settlement_attempt.wait(10)
        assert failures == [submission.attempt_id]
        assert not store.observe_turn_attempt(submission.attempt_id).retired
        assert callbacks
    drive(core, lambda: store.observe_turn_attempt(submission.attempt_id).complete, timeout=2)
    assert failures == [submission.attempt_id] and len(submissions) == 1
    assert len(core.inspect(ticket).initial_receipts) == 1
    if kind == "initial":
        core.cancel(ticket)
        if handoff_completed:
            # The worker incident correctly closes write admission. Retirement
            # can finish, but no recovery authority is invented for PENDING.
            core.advance()
            assert core.inspect(ticket).block is B.STORAGE_GATE
        else:
            drive(core, lambda: core.inspect(ticket).retired)
    else:
        drive(core, lambda: core.inspect(ticket).retired)
        assert core.inspect(ticket).semantic is winner
        assert len(core.inspect(ticket).terminal_receipts) == 1
    store.close()
    assert store.observe().pending_physical_work == 0
    assert core.observe().settled == (kind == "terminal" or not handoff_completed)


def test_preparation_clock_reentrancy_cannot_reopen_shutdown_admission():
    store = FakeStore()
    core = TurnPersistenceOwner(store)

    def clock():
        core.shutdown()
        return 200

    core._utc = clock
    with pytest.raises(PersistenceAdmissionClosed):
        core.prepare(conversation_id=CID, character_id="character", user_text="synthetic",
                     instructions="synthetic persona", request_owner=object())
    assert store.initial_commands == []
    assert core.observe().new_admission_closed
    assert core.observe().unresolved_logical_tickets == 0


@pytest.mark.parametrize("boundary", ["prepare", "claim"])
def test_owner_generation_fault_preserves_registration_and_frozen_obligations(boundary):
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    if boundary == "claim":
        ticket, request = prepare(core)
        ready(core, ticket, request)
    blocked = True

    class GenerationFault(int):
        def __add__(self, value):
            if blocked:
                raise MemoryError("observation generation fault")
            return int(self) + value

    core._generation = GenerationFault(core._generation)
    if boundary == "prepare":
        ticket, request = prepare(core)
    winner = core.cancel(ticket)
    payload = core.terminal_payload(ticket)
    with pytest.raises(PersistenceObservationUnavailable):
        core.observe()
    blocked = False
    for _ in range(3):
        core.advance()
    assert core.inspect(ticket).semantic is winner and core.inspect(ticket).retired
    assert store.terminal_commands == [payload] and len(store.initial_commands) == 1
    store.close()
    assert core.observe().settled


def test_data_handoff_generation_fault_keeps_private_retention_in_barrier():
    store = FakeStore(initial=[(D.NOT_COMMITTED, facts(C.OTHER_SQLITE))])
    core = TurnPersistenceOwner(store)
    ticket, _ = prepare(core)
    core.advance()
    core.stop_saving(ticket)
    recipient = NonMaterializedDataOwner()
    blocked = True

    class GenerationFault(int):
        def __add__(self, value):
            if blocked:
                raise MemoryError("data observation generation fault")
            return int(self) + value

    recipient._generation = GenerationFault(0)
    assert core.resolve_not_materialized(ticket, recipient)
    assert core.inspect(ticket).retired
    retained = recipient.retained(ticket)
    assert retained.initial_command.user_text == "synthetic user"
    with pytest.raises(PersistenceObservationUnavailable):
        core.observe()
    blocked = False
    receipt = recipient.accept(retained)  # exact duplicate handoff repairs observation
    assert recipient.owns(retained, receipt)
    store.close()
    assert core.observe().pending_private_retention == 1 and not core.observe().settled


def test_clock_failure_before_any_winner_leaves_no_partial_payload():
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    ready(core, ticket, request)

    def failing_clock():
        raise MemoryError("clock failed before claim")

    core._utc = failing_clock
    with pytest.raises(MemoryError, match="before claim"):
        core.cancel(ticket)
    assert core.inspect(ticket).semantic is None and core.terminal_payload(ticket) is None
    assert store.terminal_commands == []
    core._utc = lambda: 200
    winner = core.cancel(ticket)
    payload = core.terminal_payload(ticket)
    core.advance()
    assert core.inspect(ticket).semantic is winner and core.inspect(ticket).retired
    assert store.terminal_commands == [payload]


@pytest.mark.parametrize("boundary", ["schedule", "deadline"])
@pytest.mark.parametrize("action", ["stop_saving", "close"])
def test_retry_clock_callback_rechecks_continuation_and_gate(boundary, action):
    store = FakeStore(initial=[(D.NOT_COMMITTED, facts(C.BUSY))])
    core = TurnPersistenceOwner(store, monotonic_clock=lambda: 0.0)
    ticket, _ = prepare(core)
    if boundary == "deadline":
        core.advance()
        assert core.next_retry_at() == 0.1
    calls = []

    def clock():
        calls.append(True)
        if action == "stop_saving":
            core.stop_saving(ticket)
        else:
            store.close()
        return 1.0

    core._monotonic = clock
    core.advance()
    assert calls == [True] and core.next_retry_at() is None
    assert len(store.initial_commands) == 1 and core.inspect(ticket).initial_additional_retries == 0
    core.stop_saving(ticket)
    assert core.resolve_not_materialized(ticket, NonMaterializedDataOwner())


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("boundary", ["delivery_hook", "future_publication"])
def test_storage_held_commit_recovers_without_future_publication(stores, monkeypatch, kind, boundary):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        winner = core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    executing, release = Event(), Event()
    submissions, collected, failures = [], [], []
    submit = getattr(store, f"write_{kind}_turn")
    collect = getattr(store, f"collect_{kind}_result")

    def hook(event):
        if event == f"{kind}_delivery_pending":
            executing.set()
            assert release.wait(10)
            if boundary == "delivery_hook":
                failures.append(event)
                raise MemoryError("single-shot delivery failure")

    def publish(future, result):
        failures.append("future_publication")
        monkeypatch.setattr(future, "set_result", lambda result: Future.set_result(future, result))
        raise MemoryError("single-shot publication failure")

    def capture(command, **kwargs):
        submission = submit(command, **kwargs)
        submissions.append(submission)
        if boundary == "future_publication":
            monkeypatch.setattr(submission.future, "set_result", lambda result: publish(submission.future, result))
        return submission

    def collect_exact(attempt_id, **kwargs):
        result = collect(attempt_id, **kwargs)
        collected.append((attempt_id, result))
        return result

    monkeypatch.setattr(store, "_hook", hook)
    monkeypatch.setattr(store, f"write_{kind}_turn", capture)
    monkeypatch.setattr(store, f"collect_{kind}_result", collect_exact)
    if kind == "initial":
        ticket, request = prepare(core)
    else:
        core.advance()
    submission, = submissions
    try:
        assert executing.wait(10)
        attempt = getattr(store, f"_{kind}_attempts")[submission.attempt_id]
        result = attempt.result
        assert result.receipt.attempt_durability is D.COMMITTED
        for _ in range(3):
            core.advance()
        assert not submission.future.done() and not collected
        assert not store.observe_turn_attempt(submission.attempt_id).delivery_settled
        assert not store.observe_turn_attempt(submission.attempt_id).retired
        assert core.inspect(ticket).logical_outcome is L.UNRESOLVED
        assert not (core.inspect(ticket).initial_receipts if kind == "initial" else core.inspect(ticket).terminal_receipts)
    finally:
        release.set()
    deadline = monotonic() + 10
    while not store.observe_turn_attempt(submission.attempt_id).transaction_settled:
        assert monotonic() < deadline
        Event().wait(0.001)
    assert not submission.future.done() and len(failures) == 1
    assert store.observe_turn_attempt(submission.attempt_id).execution_pending is False
    assert getattr(store, f"_{kind}_attempts")[submission.attempt_id].result is result
    # Recovery uses the original result/history, with no new read or write.
    monkeypatch.setattr(store, "read_context_history", lambda *a, **kw: pytest.fail("unexpected history reread"))
    for _ in range(4):
        core.advance()
    assert collected and all(aid == submission.attempt_id and value is result for aid, value in collected)
    assert store.observe_turn_attempt(submission.attempt_id).complete
    assert len(submissions) == 1 and not submission.future.done()
    if kind == "initial":
        assert core.inspect(ticket).materialization is M.CONFIRMED
        assert core.snapshot_for(ticket, request) is not None
        winner = core.cancel(ticket)
    core.shutdown()
    drive(core, lambda: core.inspect(ticket).retired)
    view = core.inspect(ticket)
    assert view.logical_outcome is L.TERMINAL_COMMITTED and view.semantic is winner
    assert len(view.initial_receipts) == len(view.terminal_receipts) == 1
    assert view.initial_additional_retries == view.terminal_additional_retries == 0
    assert core.initial_command(ticket) is None and core.terminal_payload(ticket) is None
    store.close()
    assert core.observe().settled


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("boundary", ["_validate_receipt", "_apply_evidence"])
def test_allocation_failure_keeps_collected_result_for_same_attempt(monkeypatch, kind, boundary):
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    if kind == "terminal":
        ready(core, ticket, request)
        winner = core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    original = getattr(core, boundary)
    fault = [True]
    results = []

    def fail(record, operation, value, *args):
        if operation is (O.INITIAL if kind == "initial" else O.TERMINAL):
            results.append(value)
            if fault[0]:
                raise MemoryError("temporary evidence-processing allocation failure")
        return original(record, operation, value, *args)

    monkeypatch.setattr(core, boundary, fail)
    for _ in range(3):
        core.advance()
    assert core.inspect(ticket).block is B.HANDOFF_FAILED
    assert not core.inspect(ticket).retired and core.initial_command(ticket) is not None
    fault[0] = False
    core.advance()
    assert results and all(value is results[0] for value in results)
    if kind == "initial":
        assert core.snapshot_for(ticket, request) is not None
        winner = core.cancel(ticket)
    core.shutdown()
    drive(core, lambda: core.inspect(ticket).retired)
    assert core.inspect(ticket).semantic is winner and core.inspect(ticket).block is None
    assert len(store.initial_commands) == len(store.terminal_commands) == 1
    store.close()
    assert core.observe().settled


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("source", ["future", "storage"])
@pytest.mark.parametrize("field", ["attempt_id", "conversation_id", "expected_store_id", "owner_session_id", "payload"])
def test_real_receipt_contradiction_is_persistent(kind, source, field):
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        winner = core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    submit = getattr(store, f"write_{kind}_turn")
    captured = []

    def contradict(command, **kwargs):
        submission = submit(command, **kwargs)
        run = store.runs[submission.attempt_id]
        original = run["result"]
        changes = {field: "0" * 32}
        if field == "conversation_id":
            changes[field] = ConversationId("0" * 32)
        if field == "payload":
            changes = {"user_utf8_bytes" if kind == "initial" else "assistant_utf8_bytes": 999}
        bad = replace(original, receipt=replace(original.receipt, **changes))
        future = Future()
        if source == "future":
            future.set_result(bad)
        else:
            run["result"] = bad
        captured.append((run, original))
        return type(submission)(submission.attempt_id, future)

    setattr(store, f"write_{kind}_turn", contradict)
    if kind == "initial":
        ticket, request = prepare(core)
    for _ in range(3):
        core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    (run, original), = captured
    run["result"] = original
    if kind == "initial":
        winner = core.cancel(ticket)
        assert core.snapshot_for(ticket, request) is None
    core.shutdown()
    for _ in range(3):
        core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    assert not core.inspect(ticket).retired and core.inspect(ticket).semantic is winner
    assert len(store.initial_commands) == 1 and len(store.terminal_commands) == (kind == "terminal")


@pytest.mark.parametrize("boundary", ["physical", "physical_owner", "retirement_receipt", "retirement_evidence", "retirement_observation"])
def test_evidence_mismatch_during_retirement_survives_mechanical_failure_and_repair(boundary):
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    winner = core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    observe, collect = store.observe_turn_attempt, store.collect_terminal_result
    state = ["hold"]
    original_owner = store.owner_session_id

    def observation(attempt_id):
        if state[0] == "mismatch" and boundary == "physical_owner":
            store.owner_session_id = "0" * 32
        elif state[0] == "repaired":
            store.owner_session_id = original_owner
        physical = observe(attempt_id)
        if state[0] == "mechanical":
            raise ValueError("temporary observation failure")
        if state[0] == "mismatch" and boundary == "physical":
            return replace(physical, attempt_id="0" * 32)
        return replace(physical, retired=False) if state[0] != "repaired" else physical

    def collection(attempt_id, **kwargs):
        result = collect(attempt_id, **kwargs)
        if state[0] == "mismatch" and boundary == "retirement_receipt":
            return replace(result, receipt=replace(result.receipt, terminal_at_us=result.receipt.terminal_at_us + 1))
        if state[0] == "mismatch" and boundary == "retirement_evidence":
            return replace(result, receipt=replace(result.receipt, stage=WriteStage.PRECHECK))
        if state[0] == "mismatch" and boundary == "retirement_observation":
            return replace(result, observation=replace(result.observation, turn=TurnObservation.PENDING))
        return result

    store.observe_turn_attempt = observation
    store.collect_terminal_result = collection
    core.advance()
    assert core.inspect(ticket).logical_outcome is L.TERMINAL_COMMITTED
    assert not core.inspect(ticket).retired
    state[0] = "mismatch"
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    state[0] = "mechanical"
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    state[0] = "repaired"
    core.shutdown()
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.physical_attempts[-1].complete
    assert view.progress is P.BLOCKED and core.observe().unresolved_logical_tickets == 1
    assert view.semantic is winner and not view.retired
    assert core.terminal_payload(ticket) is not None
    assert len(store.initial_commands) == len(store.terminal_commands) == 1
    store.close()
    assert not core.observe().settled


def test_repaired_physical_attempt_cannot_nonmaterialize_after_evidence_mismatch():
    store = FakeStore(initial=[(D.NOT_COMMITTED, facts(C.OTHER_SQLITE))])
    core = TurnPersistenceOwner(store)
    ticket, _ = prepare(core)
    observe = store.observe_turn_attempt
    state = ["hold"]

    def observation(attempt_id):
        physical = observe(attempt_id)
        if state[0] == "mismatch":
            return replace(physical, attempt_id="0" * 32)
        return replace(physical, retired=False) if state[0] == "hold" else physical

    store.observe_turn_attempt = observation
    core.advance()
    state[0] = "mismatch"
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    state[0] = "repaired"
    core.advance()
    assert core.inspect(ticket).physical_attempts[0].complete
    core.stop_saving(ticket)
    recipient = NonMaterializedDataOwner()
    assert not core.resolve_not_materialized(ticket, recipient)
    assert recipient.observe()[0] == 0
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    assert core.inspect(ticket).logical_outcome is L.UNRESOLVED
    assert core.initial_command(ticket) is not None and not core.inspect(ticket).retired
    assert len(store.initial_commands) == 1 and not store.terminal_commands


@pytest.mark.parametrize("failure", [MemoryError, ValueError])
def test_terminal_acknowledgement_retirement_failure_is_recoverable_after_validation(stores, monkeypatch, failure):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    winner = core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    submissions, attempts = [], []
    submit = store.write_terminal_turn
    retire = store._retire_terminal_locked
    fault = [True]
    executing, release = Event(), Event()

    def hook(event):
        if event == "terminal_delivery_pending":
            executing.set()
            assert release.wait(10)

    def capture(command, **kwargs):
        submission = submit(command, **kwargs)
        submissions.append(submission)
        return submission

    def fail_retirement(attempt_id):
        attempts.append(attempt_id)
        if fault[0]:
            raise failure("temporary mechanical retirement failure")
        return retire(attempt_id)

    monkeypatch.setattr(store, "write_terminal_turn", capture)
    monkeypatch.setattr(store, "_retire_terminal_locked", fail_retirement)
    monkeypatch.setattr(store, "_hook", hook)
    core.advance()
    submission, = submissions
    try:
        assert executing.wait(10)
        assert not submission.future.done()
    finally:
        release.set()
    deadline = monotonic() + 10
    while not store.observe_turn_attempt(submission.attempt_id).transaction_settled:
        assert monotonic() < deadline
        Event().wait(0.001)
    assert submission.future.done()
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert len(attempts) == 3  # Only post-validation acknowledgement redrives retirement.
    assert view.block is B.HANDOFF_FAILED and not view.retired
    assert len(view.terminal_receipts) == 1 and view.logical_outcome is L.TERMINAL_COMMITTED
    assert not store.observe_turn_attempt(submission.attempt_id).complete
    assert core.terminal_payload(ticket) is not None
    assert core.observe().pending_physical_work and core.observe().pending_private_retention
    fault[0] = False
    core.shutdown()
    drive(core, lambda: core.inspect(ticket).retired)
    view = core.inspect(ticket)
    assert view.block is None and view.logical_outcome is L.TERMINAL_COMMITTED
    assert view.semantic is winner and view.physical_attempts[-1].complete
    assert all(attempt_id == submission.attempt_id for attempt_id in attempts)
    assert len(submissions) == len(view.terminal_receipts) == 1
    assert view.terminal_additional_retries == 0
    assert core.initial_command(ticket) is None and core.terminal_payload(ticket) is None
    assert not core.observe().pending_handoffs and not core.observe().pending_private_retention
    store.close()
    assert core.observe().settled


@pytest.mark.parametrize("boundary", ["future", "validation", "ingestion", "observation", "payload_release"])
@pytest.mark.parametrize("failure", [MemoryError, ValueError])
def test_reconciliation_mechanical_failure_reuses_exact_result(monkeypatch, boundary, failure):
    source = FakeStore(terminal=[(D.UNKNOWN, None)])
    core = TurnPersistenceOwner(source)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    winner = core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    core.advance()
    source.close()
    core.advance()
    original = core.inspect(ticket).terminal_receipts[0]
    inspector = FakeStore()
    inspector.reconciliation_result = lambda command, attempt: storage._terminal_result(
        command, inspector.owner_session_id, attempt, D.NOT_COMMITTED, TE.CONFIRMED,
        TI.EXACT_PRIOR_COMMIT, TR.EXACT_REPLAY, WriteStage.PRECHECK, actual_store_id=source.store_id,
        parent=ParentObservation.LIVE, turn=TurnObservation.SUCCEEDED)
    core.request_reconciliation(ticket, O.TERMINAL, inspector)
    reconciliation = core._record(ticket).terminal.reconciliations[0]
    future = reconciliation.future
    result = future.result()
    fault = [True]
    if boundary == "future":
        target, method = future, "result"
    elif boundary == "validation":
        target, method = core, "_validate_receipt"
    elif boundary == "ingestion":
        target, method = core, "_apply_evidence"
    elif boundary == "observation":
        target, method = inspector, "observe"
    else:
        target, method = source, "release_unknown_turn_command"
    real = getattr(target, method)

    def fail(*args, **kwargs):
        if fault[0]:
            raise failure("temporary inspection machinery failure")
        return real(*args, **kwargs)

    monkeypatch.setattr(target, method, fail)
    for _ in range(3):
        core.advance()
    assert core.inspect(ticket).block is B.HANDOFF_FAILED and not core.inspect(ticket).retired
    assert core.terminal_payload(ticket) is not None
    if boundary != "future":
        assert reconciliation.result is result
    fault[0] = False
    core.shutdown()
    drive(core, lambda: core.inspect(ticket).retired)
    view = core.inspect(ticket)
    assert view.block is None and view.semantic is winner
    assert view.logical_outcome is L.TERMINAL_COMMITTED
    assert view.terminal_receipts == (original,) and original.attempt_durability is D.UNKNOWN
    assert view.terminal_reconciliation_receipts == (result.receipt,)
    assert reconciliation.result is result and len(inspector.reconciliations) == 1
    assert len(source.initial_commands) == len(source.terminal_commands) == 1
    assert not inspector.initial_commands and not inspector.terminal_commands
    assert core.terminal_payload(ticket) is None
    inspector.close()
    assert core.observe().settled


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("failure", ["publication", "hook", "cancellation", "none"])
def test_managed_result_rejects_competing_collector_and_future(stores, monkeypatch, kind, failure):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        winner = core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    entered, release = Event(), Event()
    submissions = []
    submit = getattr(store, f"write_{kind}_turn")

    def hook(event):
        if event == f"{kind}_delivery_pending":
            entered.set()
            assert release.wait(10)
            if failure == "hook":
                raise MemoryError("synthetic publication hook failure")

    def capture(command, **kwargs):
        value = submit(command, **kwargs)
        submissions.append(value)
        return value

    monkeypatch.setattr(store, "_hook", hook)
    monkeypatch.setattr(store, f"write_{kind}_turn", capture)
    if kind == "initial":
        ticket, request = prepare(core)
    else:
        core.advance()
    submission, = submissions
    try:
        assert entered.wait(10)
        exact = getattr(store, f"_{kind}_attempts")[submission.attempt_id].result
        if failure == "publication":
            def fail(value):
                raise MemoryError("synthetic Future publication failure")
            monkeypatch.setattr(submission.future, "set_result", fail)
        elif failure == "cancellation":
            assert submission.future.cancel()
    finally:
        release.set()
    # FIFO barrier proves delivery and the job have returned without collecting.
    store.read_context_history(CID, before_turn_seq=1).result(10)
    before = store.observe_turn_attempt(submission.attempt_id)
    assert before.delivery_settled and not before.retired
    for token in (None, object(), ticket, request, submission.future):
        with pytest.raises(ResultCollectionDenied):
            getattr(store, f"collect_{kind}_result")(submission.attempt_id, result_owner=token)
        if kind == "initial":
            with pytest.raises(ResultCollectionDenied):
                store.collect_initial_history_input(submission.attempt_id, result_owner=token)
    if failure == "none":
        with pytest.raises(ResultCollectionDenied):
            submission.future.result(0)
    assert store.observe_turn_attempt(submission.attempt_id) == before
    monkeypatch.setattr(store, "read_context_history", lambda *a, **kw: pytest.fail("history reread"))
    core.advance()
    run = (core._record(ticket).initial if kind == "initial" else core._record(ticket).terminal).writes[0]
    assert run.receipt is exact.receipt and run.complete
    assert len(submissions) == 1 and core.inspect(ticket).block is None
    if kind == "initial":
        assert core.snapshot_for(ticket, request) is not None
        winner = core.cancel(ticket)
    core.shutdown()
    drive(core, lambda: core.inspect(ticket).retired)
    view = core.inspect(ticket)
    assert view.semantic is winner and view.logical_outcome is L.TERMINAL_COMMITTED
    assert len(view.initial_receipts) == len(view.terminal_receipts) == 1
    assert view.initial_additional_retries == view.terminal_additional_retries == 0
    store.close()
    assert core.observe().settled


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("corruption", ["logical_index", "tracking", "attempt", "target"])
def test_storage_ownership_contradiction_persists_after_repair(stores, kind, corruption):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    if kind == "terminal":
        ready(core, ticket, request)
        core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
        core._submit(core._record(ticket), O.TERMINAL)
    op = core._record(ticket).initial if kind == "initial" else core._record(ticket).terminal
    run = op.writes[0]
    assert not run.complete
    store.read_context_history(CID, before_turn_seq=1).result(10)
    aid = run.submission.attempt_id
    attempt = getattr(store, f"_{kind}_attempts")[aid]
    index = getattr(store, f"_{kind}_by_logical")
    tracking = store._turn_tracking[aid]
    original = attempt.result
    with store._lock:
        if corruption == "logical_index":
            index[attempt.logical_identity] = "0" * 32
        elif corruption == "tracking":
            tracking.logical_identity = (attempt.logical_identity[0], "wrong identity")
        else:
            field = "attempt_id" if corruption == "attempt" else "conversation_id"
            value = "0" * 32 if corruption == "attempt" else ConversationId("0" * 32)
            attempt.result = replace(original, receipt=replace(original.receipt, **{field: value}))
    try:
        with pytest.raises(StorageEvidenceMismatch):
            getattr(store, f"collect_{kind}_result")(aid, result_owner=run.result_owner)
        core.advance()
        assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
        assert not core.record_provider_entry(ticket, request) and not core.inspect(ticket).retired
    finally:
        with store._lock:
            index[attempt.logical_identity] = aid
            tracking.logical_identity = attempt.logical_identity
            attempt.result = original
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and not view.retired
    assert view.logical_outcome is L.UNRESOLVED and not op.confirmed
    assert not core.record_provider_entry(ticket, request)


@pytest.mark.parametrize("corruption", ["none", "type", "identity", "attempt_id", "turn_seq",
    "snapshot_revision", "persona_sha256", "context_policy_version"])
def test_history_handoff_validates_before_success_flag(corruption):
    store = FakeStore()
    collect = store.collect_initial_history_input

    def corrupt(aid, **kwargs):
        original = collect(aid, **kwargs)  # staged body acquisition has no acknowledgement
        if corruption == "none":
            return None
        if corruption == "type":
            return object()
        if corruption == "identity":
            return replace(original)
        changes = {"attempt_id": "0" * 32, "turn_seq": original.turn_seq + 1,
                   "snapshot_revision": original.snapshot_revision + 1,
                   "persona_sha256": "0" * 64, "context_policy_version": "wrong policy"}
        return replace(original, **{corruption: changes[corruption]})

    store.collect_initial_history_input = corrupt
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    core.advance()
    record = core._record(ticket)
    assert record.initial.writes[0].history_required and not record.initial.writes[0].history_received
    assert record.raw_history is None and core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    assert not record.initial.confirmed and not record.initial.writes[0].ingested
    assert core.snapshot_for(ticket, request) is None and not core.record_provider_entry(ticket, request)
    core.cancel(ticket)
    for _ in range(3):
        core.advance()
    assert not store.terminal_commands and not core.inspect(ticket).retired


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("corruption", ["parent_absent", "parent_deleted", "turn_absent", "turn_wrong",
    "noncommit", "noncommit_observed_terminal", "unknown", "replay_stage", "replay_payload",
    "replay_state", "reason", "untyped_observation"])
def test_result_bundle_contradictions_block_before_ingestion(kind, corruption):
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    if kind == "terminal":
        ready(core, ticket, request)
        core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
        core._submit(core._record(ticket), O.TERMINAL)
    run = list(store.runs.values())[-1]
    original = run["result"]
    r, o = original.receipt, original.observation
    if corruption == "parent_absent":
        o = replace(o, parent=ParentObservation.ABSENT)
    elif corruption == "parent_deleted":
        o = replace(o, parent=ParentObservation.DELETED)
    elif corruption == "turn_absent":
        o = replace(o, turn=TurnObservation.ABSENT)
    elif corruption == "turn_wrong":
        o = replace(o, turn=TurnObservation.SUCCEEDED if kind == "initial" else TurnObservation.PENDING)
    elif corruption == "untyped_observation":
        o = replace(o, parent="LIVE")
    elif corruption in ("noncommit", "unknown"):
        r = replace(r, attempt_durability=D.NOT_COMMITTED if corruption == "noncommit" else D.UNKNOWN)
    elif corruption == "noncommit_observed_terminal":
        r = replace(r, attempt_durability=D.NOT_COMMITTED, stage=WriteStage.PRECHECK,
                    initial_evidence=IE.UNDETERMINED, interpretation=II.REJECTED,
                    reason=IR.SQLITE_PROVEN_NONCOMMIT, confirmed_turn_seq=None, history_upper_seq=None) if kind == "initial" else replace(
                    r, attempt_durability=D.NOT_COMMITTED, stage=WriteStage.PRECHECK,
                    terminal_evidence=TE.UNDETERMINED, interpretation=TI.REJECTED, reason=TR.SQLITE_PROVEN_NONCOMMIT)
        o = replace(o, turn=TurnObservation.SUCCEEDED)
        if kind == "initial":
            original = replace(original, history_input=None)
    elif corruption in ("replay_stage", "replay_payload", "replay_state"):
        r = replace(r, attempt_durability=D.NOT_COMMITTED, reason=IR.EXACT_REPLAY if kind == "initial" else TR.EXACT_REPLAY,
                    interpretation=II.EXACT_PRIOR_COMMIT if kind == "initial" else TI.EXACT_PRIOR_COMMIT,
                    stage=WriteStage.COMMIT_CONFIRMED if corruption == "replay_stage" else WriteStage.PRECHECK)
        if kind == "initial":
            original = replace(original, history_input=None)
        if corruption == "replay_payload":
            field = "user_utf8_bytes" if kind == "initial" else "assistant_utf8_bytes"
            r = replace(r, **{field: 999})
        elif corruption == "replay_state":
            o = replace(o, turn=TurnObservation.ABSENT if kind == "initial" else TurnObservation.PENDING)
    elif corruption == "reason":
        r = replace(r, reason=IR.PARENT_DELETED if kind == "initial" else TR.PARENT_DELETED)
    bad = replace(original, receipt=r, observation=o)
    run["result"] = bad
    run["future"]._result = bad
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and not view.retired
    assert view.logical_outcome is L.UNRESOLVED and not core.record_provider_entry(ticket, request)
    assert not (core._record(ticket).initial if kind == "initial" else core._record(ticket).terminal).confirmed


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("case", ["new", "replay_pending", "replay_terminal", "noncommit", "unknown",
    "deleted", "absent", "pending", "recovery_blocked"])
def test_canonical_bundle_matrix(kind, case):
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    if kind == "terminal":
        ready(core, ticket, request)
        core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
        core._submit(core._record(ticket), O.TERMINAL)
    record = core._record(ticket)
    command = core._command(record, O.INITIAL if kind == "initial" else O.TERMINAL)
    original = list(store.runs.values())[-1]["result"]
    reason, interpretation, evidence = (IR, II, IE) if kind == "initial" else (TR, TI, TE)
    changes, parent, turn = {}, ParentObservation.LIVE, original.observation.turn
    reconciliation = False
    if case.startswith("replay"):
        changes = dict(attempt_durability=D.NOT_COMMITTED, reason=reason.EXACT_REPLAY,
                       interpretation=interpretation.EXACT_PRIOR_COMMIT, stage=WriteStage.PRECHECK)
        if kind == "initial" and case == "replay_terminal":
            turn = TurnObservation.CANCELLED
    elif case != "new":
        changes = dict(attempt_durability=D.NOT_COMMITTED, reason=reason.SQLITE_PROVEN_NONCOMMIT,
                       interpretation=interpretation.REJECTED, stage=WriteStage.PRECHECK)
        parent, turn = ParentObservation.NOT_OBSERVED, TurnObservation.NOT_OBSERVED
        ev = evidence.UNDETERMINED
        if case in ("unknown", "recovery_blocked"):
            changes.update(attempt_durability=D.UNKNOWN, interpretation=interpretation.UNRESOLVED,
                           reason=reason.COMMIT_UNKNOWN if case == "unknown" else reason.RECOVERY_BLOCKED)
            reconciliation = case == "recovery_blocked"
        elif case == "deleted":
            parent, turn = ParentObservation.DELETED, TurnObservation.ABSENT
            changes.update(reason=reason.PARENT_DELETED)
        elif case == "absent":
            reconciliation = True
            parent, turn = ParentObservation.LIVE, TurnObservation.ABSENT
            ev = evidence.ABSENT_AT_OBSERVATION
            changes.update(reason=reason.ABSENCE_CONFIRMED, interpretation=interpretation.ABSENCE_CONFIRMED)
        elif case == "pending":
            # Initial reconciliation confirms the immutable initial row; terminal does not write it.
            reconciliation = True
            parent, turn = ParentObservation.LIVE, TurnObservation.PENDING
            ev = IE.CONFIRMED if kind == "initial" else TE.PENDING_AT_OBSERVATION
            changes.update(reason=IR.EXACT_REPLAY if kind == "initial" else TR.PENDING_OBSERVED,
                           interpretation=II.EXACT_PRIOR_COMMIT if kind == "initial" else TI.PENDING_OBSERVED)
        changes["initial_evidence" if kind == "initial" else "terminal_evidence"] = ev
        if kind == "initial" and ev is not IE.CONFIRMED:
            changes.update(confirmed_turn_seq=None, history_upper_seq=None)
    result = replace(original, receipt=replace(original.receipt, **changes),
                     observation=replace(original.observation, parent=parent, turn=turn))
    if kind == "initial" and case != "new":
        result = replace(result, history_input=None)
    validate_turn_receipt(command, result.receipt, store.owner_session_id, result.receipt.attempt_id)
    validate_turn_result(command, result, reconciliation=reconciliation)
    assert result.receipt.attempt_durability is (D.COMMITTED if case == "new" else
                                               D.UNKNOWN if case in ("unknown", "recovery_blocked") else D.NOT_COMMITTED)


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_unknown_command_release_is_bound_to_exact_lifecycle_owner(stores, monkeypatch, kind):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        core.complete_final(ticket, request, "answer", complete=True, exact_live=True)

    def unknown(connection, command, session, aid, verified_store, hook, settling, progress):
        factory = storage._initial_result if kind == "initial" else storage._terminal_result
        return factory(command, session, aid, D.UNKNOWN,
                       IE.UNDETERMINED if kind == "initial" else TE.UNDETERMINED,
                       II.UNRESOLVED if kind == "initial" else TI.UNRESOLVED,
                       IR.COMMIT_UNKNOWN if kind == "initial" else TR.COMMIT_UNKNOWN,
                       WriteStage.PRECHECK, actual_store_id=verified_store), True

    monkeypatch.setattr(storage, f"_execute_{kind}", unknown)
    if kind == "initial":
        ticket, request = prepare(core)
    else:
        core.advance()
    drive(core, lambda: bool(core.inspect(ticket).initial_receipts if kind == "initial" else core.inspect(ticket).terminal_receipts))
    store.close()
    core.advance()
    record = core._record(ticket)
    run = (record.initial if kind == "initial" else record.terminal).writes[0]
    receipt = run.receipt
    assert run.complete and receipt.attempt_durability is D.UNKNOWN
    assert not run.history_required and not run.history_received and record.raw_history is None
    commands = getattr(store, f"_unknown_{kind}_commands")
    command = commands[receipt.attempt_id]
    for token in (None, object(), ticket, receipt):
        with pytest.raises(ResultCollectionDenied):
            store.release_unknown_turn_command(receipt, result_owner=token)
        assert commands[receipt.attempt_id] is command
    store.release_unknown_turn_command(receipt, result_owner=run.result_owner)
    assert receipt.attempt_id not in commands
    assert not core.inspect(ticket).retired and not core.record_provider_entry(ticket, request)


def test_unknown_public_collection_preserves_lookup_failure(stores):
    make, _ = stores
    store = make()
    for collector in (store.collect_initial_result, store.collect_terminal_result, store.collect_initial_history_input):
        with pytest.raises(LookupError):
            collector("0" * 32)
    store.close()


def pending_managed_write(store, core, kind):
    ticket, request = prepare(core)
    if kind == "terminal":
        ready(core, ticket, request)
        core.complete_final(ticket, request, "synthetic final", complete=True, exact_live=True)
        core._submit(core._record(ticket), O.TERMINAL)
    record = core._record(ticket)
    op = record.initial if kind == "initial" else record.terminal
    run = op.writes[0]
    # FIFO barrier proves publication has returned without acknowledging it.
    store.read_context_history(CID, before_turn_seq=1).result(10)
    attempt = getattr(store, f"_{kind}_attempts")[run.submission.attempt_id]
    return ticket, request, run, attempt


def contradictory_valid_results(original, kind, difference):
    """Each side is admissible individually; only source agreement rejects it."""
    initial = kind == "initial"
    ev, interpretation, reason = (IE, II, IR) if initial else (TE, TI, TR)
    changes = dict(attempt_durability=D.NOT_COMMITTED, interpretation=interpretation.REJECTED,
                   reason=reason.SQLITE_PROVEN_NONCOMMIT, stage=WriteStage.PRECHECK, failure=facts(C.BUSY))
    changes["initial_evidence" if initial else "terminal_evidence"] = ev.UNDETERMINED
    if initial:
        changes.update(confirmed_turn_seq=None, history_upper_seq=None)
    noncommit = replace(original, receipt=replace(original.receipt, **changes),
                        observation=replace(original.observation, parent=ParentObservation.NOT_OBSERVED,
                                            turn=TurnObservation.NOT_OBSERVED))
    if initial:
        noncommit = replace(noncommit, history_input=None)
    if difference == "durability":
        return original, noncommit
    if difference == "parent":
        absent = replace(noncommit, receipt=replace(noncommit.receipt, reason=reason.PARENT_ABSENT),
                         observation=replace(noncommit.observation, parent=ParentObservation.ABSENT,
                                             turn=TurnObservation.ABSENT))
        deleted = replace(absent, receipt=replace(absent.receipt, reason=reason.PARENT_DELETED),
                          observation=replace(absent.observation, parent=ParentObservation.DELETED))
        return absent, deleted
    if difference == "turn":
        if initial:
            replay = replace(original, history_input=None, receipt=replace(original.receipt,
                attempt_durability=D.NOT_COMMITTED, interpretation=II.EXACT_PRIOR_COMMIT,
                reason=IR.EXACT_REPLAY, stage=WriteStage.PRECHECK))
            return replay, replace(replay, observation=replace(replay.observation, turn=TurnObservation.CANCELLED))
        pending = replace(noncommit, receipt=replace(noncommit.receipt, reason=TR.INVALID_COMMAND,
                          stage=WriteStage.TRANSACTION_ACTIVE),
                          observation=replace(noncommit.observation, parent=ParentObservation.LIVE,
                                              turn=TurnObservation.PENDING))
        absent = replace(pending, receipt=replace(pending.receipt, reason=TR.TARGET_ABSENT),
                         observation=replace(pending.observation, turn=TurnObservation.ABSENT))
        return pending, absent
    if difference == "interpretation":
        rejected = replace(noncommit, receipt=replace(noncommit.receipt, reason=reason.RECOVERY_REQUIRED))
        return rejected, replace(rejected, receipt=replace(rejected.receipt, interpretation=interpretation.UNRESOLVED))
    if difference == "reason":
        return noncommit, replace(noncommit, receipt=replace(noncommit.receipt, reason=reason.RECOVERY_REQUIRED))
    if difference == "stage":
        return noncommit, replace(noncommit, receipt=replace(noncommit.receipt, stage=WriteStage.TRANSACTION_ACTIVE))
    if difference == "failure":
        return noncommit, replace(noncommit, receipt=replace(noncommit.receipt, failure=facts(C.LOCKED)))
    if difference == "history":
        return original, replace(original, history_input=replace(original.history_input,
                                snapshot_revision=original.history_input.snapshot_revision + 1))
    raise AssertionError(difference)


@pytest.mark.parametrize("kind,difference,boundary", [
    (kind, difference, boundary) for kind in ("initial", "terminal")
    for difference in ("durability", "parent", "turn", "interpretation", "reason", "stage", "failure")
    for boundary in (("future", "read", "collection", "history") if kind == "initial" else ("future", "read", "collection"))
] + [("initial", "history", boundary) for boundary in ("future", "read", "collection", "history")])
@pytest.mark.parametrize("corrupt_source", ["held", "future"])
def test_dual_source_contradiction_precedes_acceptance_and_retirement(
        stores, monkeypatch, kind, difference, boundary, corrupt_source):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store, monotonic_clock=lambda: 100.0)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    original = attempt.result
    left, right = contradictory_valid_results(original, kind, difference)
    for result in (left, right):
        validate_turn_receipt(attempt.command, result.receipt, store.owner_session_id, run.submission.attempt_id)
        validate_turn_result(attempt.command, result)
    held, published = (left, right) if corrupt_source == "future" else (right, left)
    with store._lock:
        attempt.result = held
    with attempt.future._condition:
        attempt.future._result = published
    aid = run.submission.attempt_id
    before = store.observe_turn_attempt(aid)
    monkeypatch.setattr(store, "read_context_history", lambda *a, **kw: pytest.fail("DB history reread"))
    with pytest.raises(StorageEvidenceMismatch):
        if boundary == "future":
            attempt.future.result(0, result_owner=run.result_owner)
        elif boundary == "read":
            store.read_turn_result(run.submission, result_owner=run.result_owner)
        elif boundary == "collection":
            getattr(store, f"collect_{kind}_result")(aid, result_owner=run.result_owner)
        else:
            store.collect_initial_history_input(aid, result_owner=run.result_owner)
    assert store.observe_turn_attempt(aid) == before
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    # Restoring both publications cannot clear either owner's contradiction.
    with store._lock:
        attempt.result = original
    with attempt.future._condition:
        attempt.future._result = original
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and not view.retired
    assert view.logical_outcome is L.UNRESOLVED
    assert core.next_retry_at() is None
    assert view.initial_additional_retries == view.terminal_additional_retries == 0
    assert not core.record_provider_entry(ticket, request)
    assert store.observe_turn_attempt(aid) == before
    assert not run.ingested and run.receipt is None
    if kind == "initial":
        assert view.semantic is None and core.terminal_payload(ticket) is None
        assert core.snapshot_for(ticket, request) is None
    assert len(core._record(ticket).initial.writes) == 1
    assert len(core._record(ticket).terminal.writes) == (kind == "terminal")


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_equal_dual_source_results_accept_distinct_wrappers(stores, kind):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    original = attempt.result
    with attempt.future._condition:
        attempt.future._result = replace(original, receipt=replace(original.receipt),
                                         observation=replace(original.observation))
    core.advance()
    if kind == "initial":
        assert core.snapshot_for(ticket, request) is not None
        assert core.record_provider_entry(ticket, request)
        core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    drive(core, lambda: core.inspect(ticket).retired)
    assert core.inspect(ticket).block is None
    assert store.observe_turn_attempt(original.receipt.attempt_id).complete


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("delivered", ["contradiction", "none"])
@pytest.mark.parametrize("read_failure", [False, True])
def test_adapter_future_is_checked_against_canonical_sources_before_handoff(stores, monkeypatch, kind, delivered, read_failure):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    adapter = Future()
    result = contradictory_valid_results(attempt.result, kind, "durability")[1] if delivered == "contradiction" else None
    adapter.set_result(result)
    run.submission = type(run.submission)(run.submission.attempt_id, adapter)
    before = store.observe_turn_attempt(run.submission.attempt_id)
    if read_failure:
        def unavailable(*args, **kwargs):
            raise RuntimeError("synthetic publication adapter unavailable")
        monkeypatch.setattr(store, "read_turn_result", unavailable)
    core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and not view.retired
    assert view.logical_outcome is L.UNRESOLVED and not core.record_provider_entry(ticket, request)
    assert store.observe_turn_attempt(run.submission.attempt_id) == before
    adapter._result = attempt.result
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH and not run.ingested


@pytest.mark.parametrize("corruption", ["missing", "none", "type", "attempt", "store", "conversation",
    "character", "turn", "seq", "upper_seq", "revision", "persona", "policy"])
@pytest.mark.parametrize("boundary", ["future", "collection", "history"])
def test_new_initial_commit_requires_original_history_before_handoff(stores, corruption, boundary):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, "initial")
    original = attempt.result
    history = original.history_input
    changes = {"attempt": {"attempt_id": "0" * 32}, "store": {"store_id": "0" * 32},
               "conversation": {"conversation_id": ConversationId("0" * 32)},
               "character": {"character_id": "wrong"}, "turn": {"turn_id": storage.TurnId("0" * 32)},
               "seq": {"turn_seq": history.turn_seq + 1}, "upper_seq": {"history_upper_seq": 99},
               "revision": {"snapshot_revision": 0}, "persona": {"persona_sha256": "0" * 64},
               "policy": {"context_policy_version": "wrong"}}
    if corruption == "missing":
        bad = object.__new__(storage.InitialResult)
        object.__setattr__(bad, "receipt", original.receipt)
        object.__setattr__(bad, "observation", original.observation)
    else:
        bad_history = None if corruption == "none" else object() if corruption == "type" else replace(history, **changes[corruption])
        bad = replace(original, history_input=bad_history)
    # Even two identical sources must be rejected when mandatory data is absent.
    with store._lock:
        attempt.result = bad
    with attempt.future._condition:
        attempt.future._result = bad
    aid = run.submission.attempt_id
    before = store.observe_turn_attempt(aid)
    with pytest.raises(StorageEvidenceMismatch):
        if boundary == "future":
            attempt.future.result(0, result_owner=run.result_owner)
        elif boundary == "collection":
            store.collect_initial_result(aid, result_owner=run.result_owner)
        else:
            store.collect_initial_history_input(aid, result_owner=run.result_owner)
    assert store.observe_turn_attempt(aid) == before
    core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.semantic is None
    assert view.materialization is M.UNCONFIRMED and view.logical_outcome is L.UNRESOLVED
    assert not core.record_provider_entry(ticket, request) and not view.retired
    assert core.snapshot_for(ticket, request) is None and core.terminal_payload(ticket) is None
    with store._lock:
        attempt.result = original
    with attempt.future._condition:
        attempt.future._result = original
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    assert not core._record(ticket).terminal.writes and not run.ingested


@pytest.mark.parametrize("corruption", ["missing", "none", "type"])
def test_core_rejects_missing_required_history_from_adapter(corruption):
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    run = next(iter(store.runs.values()))
    original = run["result"]
    if corruption == "missing":
        result = object.__new__(storage.InitialResult)
        object.__setattr__(result, "receipt", original.receipt)
        object.__setattr__(result, "observation", original.observation)
    else:
        result = replace(original, history_input=None if corruption == "none" else object())
    run["future"] = Future()
    run["future"].set_result(result)
    core._record(ticket).initial.writes[0].submission = InitialSubmission(original.receipt.attempt_id, run["future"])
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    assert core.inspect(ticket).semantic is None and core.terminal_payload(ticket) is None
    assert not core.record_provider_entry(ticket, request) and not core.inspect(ticket).retired
    run["future"]._result = original
    for _ in range(3):
        core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH and not store.terminal_commands


@pytest.mark.parametrize("case", ["unknown", "replay"])
def test_canonical_unavailable_history_is_accepted_without_provider_entry(case):
    store = FakeStore(initial=[(D.UNKNOWN, None)] if case == "unknown" else ())
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    run = next(iter(store.runs.values()))
    if case == "replay":
        original = run["result"]
        replay = replace(original, history_input=None, receipt=replace(original.receipt,
            attempt_durability=D.NOT_COMMITTED, interpretation=II.EXACT_PRIOR_COMMIT,
            reason=IR.EXACT_REPLAY, stage=WriteStage.PRECHECK))
        run["result"], run["future"]._result, run["history"] = replay, replay, True
    core.advance()
    view = core.inspect(ticket)
    assert view.block is not B.EVIDENCE_MISMATCH
    assert view.semantic.reason_code == ("initial_save_failed" if case == "unknown" else "preparation_failed")
    assert not core.record_provider_entry(ticket, request) and core._record(ticket).snapshot is None
    assert not core._record(ticket).initial.writes[0].history_required
    if case == "replay":
        drive(core, lambda: core.inspect(ticket).retired)
        assert core.inspect(ticket).logical_outcome is L.TERMINAL_COMMITTED


def test_history_requirement_failure_redrives_before_marking_receipt_valid(monkeypatch):
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    classify = persistence.history_requirement

    def fail(*args):
        raise MemoryError("temporary requirement classification failure")

    monkeypatch.setattr(persistence, "history_requirement", fail)
    core.advance()
    run = core._record(ticket).initial.writes[0]
    assert run.result is not None and run.receipt is None and not run.ingested
    assert core.inspect(ticket).block is B.HANDOFF_FAILED
    monkeypatch.setattr(persistence, "history_requirement", classify)
    core.advance()
    assert run.history_required and run.history_received and run.ingested
    assert core.snapshot_for(ticket, request) is not None
    assert core.record_provider_entry(ticket, request)


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("difference", ["durability", "parent", "turn"])
@pytest.mark.parametrize("publication", ["available", "unavailable"])
def test_explicit_collection_adapter_is_compared_before_handoff(stores, monkeypatch, kind, difference, publication):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store, monotonic_clock=lambda: 100.0)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    original = attempt.result
    held, collected = contradictory_valid_results(original, kind, difference)
    with store._lock:
        attempt.result = held
    with attempt.future._condition:
        attempt.future._result = held
    aid = run.submission.attempt_id
    before = store.observe_turn_attempt(aid)
    collect = getattr(store, f"collect_{kind}_result")
    state = ["bad"]

    def unavailable(*args, **kwargs):
        raise RuntimeError("synthetic publication adapter unavailable")

    def adapter(*args, **kwargs):
        value = collect(*args, **kwargs)
        return collected if state[0] == "bad" else value

    if publication == "unavailable":
        monkeypatch.setattr(store, "read_turn_result", unavailable)
    monkeypatch.setattr(store, f"collect_{kind}_result", adapter)
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    assert store._turn_tracking[aid].evidence_mismatch
    assert store.observe_turn_attempt(aid) == before
    state[0] = "repaired"
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.logical_outcome is L.UNRESOLVED
    assert view.progress is P.BLOCKED and not view.retired and not run.ingested
    assert core.observe().unresolved_logical_tickets == 1
    assert core.next_retry_at() is None and not core.record_provider_entry(ticket, request)
    assert not view.initial_additional_retries and not view.terminal_additional_retries
    assert len(core._record(ticket).initial.writes) == 1
    assert len(core._record(ticket).terminal.writes) == (kind == "terminal")
    if kind == "initial":
        assert view.semantic is None and core.snapshot_for(ticket, request) is None


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_cached_result_redrive_validates_current_sources_before_semantics(monkeypatch, kind):
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    if kind == "terminal":
        ready(core, ticket, request)
        core.complete_final(ticket, request, "synthetic final", complete=True, exact_live=True)
    apply = core._apply_evidence
    fail = [True]

    def allocation_failure(record, operation, result):
        if operation is (O.INITIAL if kind == "initial" else O.TERMINAL) and fail[0]:
            raise MemoryError("synthetic ingestion allocation failure")
        return apply(record, operation, result)

    monkeypatch.setattr(core, "_apply_evidence", allocation_failure)
    core.advance()
    op = core._record(ticket).initial if kind == "initial" else core._record(ticket).terminal
    run = op.writes[0]
    assert run.result is not None and not run.ingested
    original = run.result
    current = store.runs[run.submission.attempt_id]
    bad = contradictory_valid_results(original, kind, "durability")[1]
    current["result"], current["future"]._result = bad, bad
    fail[0] = False
    core.advance()
    current["result"], current["future"]._result = original, original
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.logical_outcome is L.UNRESOLVED
    assert view.progress is P.BLOCKED and not run.ingested and not op.confirmed and not view.retired
    assert core.observe().unresolved_logical_tickets == 1
    assert not core.record_provider_entry(ticket, request) and core.next_retry_at() is None
    assert not view.initial_additional_retries and not view.terminal_additional_retries


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("corruption", ["attempt", "target", "payload", "logical_index", "tracking", "missing_tracking"])
@pytest.mark.parametrize("boundary", ["collection", "observation"])
def test_storage_owner_validation_latches_before_core_sees_repaired_source(
        stores, kind, corruption, boundary):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    aid = run.submission.attempt_id
    index = getattr(store, f"_{kind}_by_logical")
    tracking = store._turn_tracking[aid]
    original = attempt.result
    before = store.observe_turn_attempt(aid)
    changes = {"attempt": {"attempt_id": "0" * 32},
               "target": {"conversation_id": ConversationId("0" * 32)},
               "payload": {"user_utf8_bytes" if kind == "initial" else "assistant_utf8_bytes": 999}}
    with store._lock:
        if corruption == "logical_index":
            index[attempt.logical_identity] = "0" * 32
        elif corruption == "tracking":
            tracking.logical_identity = (attempt.logical_identity[0], "wrong")
        elif corruption == "missing_tracking":
            del store._turn_tracking[aid]
        else:
            attempt.result = replace(original, receipt=replace(original.receipt, **changes[corruption]))
    with pytest.raises(StorageEvidenceMismatch):
        if boundary == "collection":
            getattr(store, f"collect_{kind}_result")(aid, result_owner=run.result_owner)
        else:
            store.observe_turn_attempt(aid)
    # Repair before the lifecycle owner ever observes the corrupted value.
    with store._lock:
        index[attempt.logical_identity] = aid
        tracking.logical_identity = attempt.logical_identity
        store._turn_tracking[aid] = tracking
        attempt.result = original
    assert aid in store._turn_evidence_mismatches
    assert store.observe_turn_attempt(aid) == before
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.logical_outcome is L.UNRESOLVED
    assert not view.retired and not run.ingested and not core.record_provider_entry(ticket, request)
    assert core.next_retry_at() is None and core.observe().unresolved_logical_tickets == 1
    assert store.observe_turn_attempt(aid) == before


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_real_cached_result_remains_unacknowledged_until_redrive_validation(stores, monkeypatch, kind):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    aid = run.submission.attempt_id
    original = attempt.result
    before = store.observe_turn_attempt(aid)
    apply = core._apply_evidence

    def fail(*args):
        raise MemoryError("synthetic ingestion allocation failure")

    monkeypatch.setattr(core, "_apply_evidence", fail)
    core.advance()
    assert run.result is original and not run.ingested
    assert core.inspect(ticket).block is B.HANDOFF_FAILED
    assert store.observe_turn_attempt(aid) == before
    current = contradictory_valid_results(original, kind, "durability")[1]
    with store._lock:
        attempt.result = current
    with attempt.future._condition:
        attempt.future._result = current
    monkeypatch.setattr(core, "_apply_evidence", apply)
    core.advance()
    with store._lock:
        attempt.result = original
    with attempt.future._condition:
        attempt.future._result = original
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.logical_outcome is L.UNRESOLVED
    assert view.progress is P.BLOCKED and not view.retired and not run.ingested
    assert store._turn_tracking[aid].evidence_mismatch and store.observe_turn_attempt(aid) == before
    assert not core.record_provider_entry(ticket, request) and core.next_retry_at() is None
    assert core.observe().unresolved_logical_tickets == 1
    assert len(core._record(ticket).initial.writes) == 1
    assert len(core._record(ticket).terminal.writes) == (kind == "terminal")


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_matching_sources_are_ingested_before_storage_acknowledgement(stores, monkeypatch, kind):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    aid = run.submission.attempt_id
    apply = core._apply_evidence
    ingestions = []

    def ingest(record, operation, result):
        physical = store.observe_turn_attempt(aid)
        assert not physical.receipt_handed_off and not physical.retired
        if kind == "initial":
            assert run.history_received and not physical.history_handed_off
        ingestions.append(result)
        return apply(record, operation, result)

    monkeypatch.setattr(core, "_apply_evidence", ingest)
    core.advance()
    assert ingestions == [attempt.result] and store.observe_turn_attempt(aid).complete
    assert core.inspect(ticket).block is None
    if kind == "initial":
        assert core.snapshot_for(ticket, request) is not None
    else:
        assert core.inspect(ticket).logical_outcome is L.TERMINAL_COMMITTED


@pytest.mark.parametrize("corruption", ["none", "distinct", "provenance"])
def test_staged_history_adapter_contradiction_latches_before_any_handoff(stores, monkeypatch, corruption):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, "initial")
    aid = run.submission.attempt_id
    before = store.observe_turn_attempt(aid)
    collect = store.collect_initial_history_input

    def corrupt(*args, **kwargs):
        original = collect(*args, **kwargs)
        if corruption == "none":
            return None
        return replace(original, **({"attempt_id": "0" * 32} if corruption == "provenance" else {}))

    monkeypatch.setattr(store, "collect_initial_history_input", corrupt)
    core.advance()
    monkeypatch.setattr(store, "collect_initial_history_input", collect)
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH and not run.ingested and not run.history_received
    assert core.inspect(ticket).materialization is M.UNCONFIRMED and core.inspect(ticket).semantic is None
    assert store._turn_tracking[aid].evidence_mismatch and store.observe_turn_attempt(aid) == before
    assert not core.record_provider_entry(ticket, request) and core.next_retry_at() is None


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("boundary", ["cached", "reentrant"])
def test_cached_inspection_redrive_compares_current_publication_before_completion(monkeypatch, kind, boundary):
    initial = kind == "initial"
    source = FakeStore(initial=[(D.UNKNOWN, None)] if initial else (),
                       terminal=() if initial else [(D.UNKNOWN, None)])
    core = TurnPersistenceOwner(source)
    ticket, request = prepare(core)
    if not initial:
        ready(core, ticket, request)
        core.complete_final(ticket, request, "synthetic final", complete=True, exact_live=True)
    core.advance()
    source.close()
    core.advance()
    inspector = FakeStore()
    if initial:
        inspector.reconciliation_result = lambda command, attempt: storage._initial_result(
            command, inspector.owner_session_id, attempt, D.NOT_COMMITTED, IE.CONFIRMED,
            II.EXACT_PRIOR_COMMIT, IR.EXACT_REPLAY, WriteStage.PRECHECK, actual_store_id=source.store_id,
            parent=ParentObservation.LIVE, turn=TurnObservation.PENDING, seq=1)
    else:
        inspector.reconciliation_result = lambda command, attempt: storage._terminal_result(
            command, inspector.owner_session_id, attempt, D.NOT_COMMITTED, TE.CONFIRMED,
            TI.EXACT_PRIOR_COMMIT, TR.EXACT_REPLAY, WriteStage.PRECHECK, actual_store_id=source.store_id,
            parent=ParentObservation.LIVE, turn=TurnObservation.SUCCEEDED)
    operation = O.INITIAL if initial else O.TERMINAL
    core.request_reconciliation(ticket, operation, inspector)
    op = core._record(ticket).initial if initial else core._record(ticket).terminal
    reconciliation = op.reconciliations[0]
    future = reconciliation.future
    original = future.result()
    apply = core._apply_evidence

    def fail(*args):
        raise MemoryError("synthetic inspection ingestion allocation failure")

    if boundary == "cached":
        monkeypatch.setattr(core, "_apply_evidence", fail)
        core.advance()
        assert reconciliation.result is original and not reconciliation.ingested
    changes = {"initial_evidence" if initial else "terminal_evidence": IE.ABSENT_AT_OBSERVATION if initial else TE.ABSENT_AT_OBSERVATION,
               "interpretation": II.ABSENCE_CONFIRMED if initial else TI.ABSENCE_CONFIRMED,
               "reason": IR.ABSENCE_CONFIRMED if initial else TR.ABSENCE_CONFIRMED}
    if initial:
        changes.update(confirmed_turn_seq=None, history_upper_seq=None)
    absent = replace(original, receipt=replace(original.receipt, **changes),
                     observation=replace(original.observation, turn=TurnObservation.ABSENT))
    validate_turn_result(core._command(core._record(ticket), operation), absent, reconciliation=True)
    if boundary == "cached":
        future._result = absent
        monkeypatch.setattr(core, "_apply_evidence", apply)
    else:
        def reenter(record, operation, result):
            assert reconciliation.validated and not reconciliation.ingested
            future._result = absent
            return apply(record, operation, result)
        monkeypatch.setattr(core, "_apply_evidence", reenter)
    core.advance()
    future._result = original
    core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.logical_outcome is L.UNRESOLVED
    assert view.progress is P.BLOCKED and not op.confirmed and not reconciliation.ingested and not view.retired
    assert core.observe().unresolved_logical_tickets == 1 and core.next_retry_at() is None
    assert not core.record_provider_entry(ticket, request)
    assert not inspector.initial_commands and not inspector.terminal_commands
    with pytest.raises(ValueError):
        core.request_reconciliation(ticket, operation, inspector)


def test_remaining_publication_is_compared_after_retirement_with_private_work_pending():
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    core.complete_final(ticket, request, "synthetic final", complete=True, exact_live=True)
    store.private = True
    core.advance()
    run = core._record(ticket).terminal.writes[0]
    assert run.ingested and not run.complete and run.physical.retired
    original = run.result
    current = store.runs[run.submission.attempt_id]
    current["future"]._result = contradictory_valid_results(original, "terminal", "durability")[1]
    core.advance()
    current["future"]._result = original
    store.private = False
    core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.progress is P.BLOCKED and not view.retired
    assert core.observe().unresolved_logical_tickets == 1 and core.next_retry_at() is None
    assert len(store.initial_commands) == len(store.terminal_commands) == 1


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("tracking_present", [True, False])
@pytest.mark.parametrize("corruption", ["logical_index", "held_result"])
@pytest.mark.parametrize("generation_failure", [False, True])
def test_contradiction_latch_allocation_failure_cannot_downgrade_or_clear(
        stores, monkeypatch, kind, tracking_present, corruption, generation_failure):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    aid = run.submission.attempt_id
    tracking = store._turn_tracking[aid]
    index = getattr(store, f"_{kind}_by_logical")
    original = attempt.result
    before = store.observe_turn_attempt(aid)

    class FailingLatch(set):
        failures = 1

        def add(self, value):
            if self.failures:
                self.failures -= 1
                raise MemoryError("single-shot contradiction record allocation failure")
            return super().add(value)

    latch = FailingLatch()
    monkeypatch.setattr(store, "_turn_evidence_mismatches", latch)
    if generation_failure:
        class FailingGeneration(int):
            failures = 1

            def __add__(self, value):
                if self.failures:
                    self.failures -= 1
                    raise MemoryError("single-shot latch observation allocation failure")
                return int(self) + value

        store._obligation_generation = FailingGeneration(store._obligation_generation)
    with store._lock:
        if not tracking_present:
            del store._turn_tracking[aid]
        if corruption == "logical_index":
            index[attempt.logical_identity] = "0" * 32
        else:
            attempt.result = replace(original, receipt=replace(original.receipt, attempt_id="0" * 32))
    # The typed contradiction, rather than its failed auxiliary allocation,
    # must escape even when no tracking slot is currently registered.
    with pytest.raises(StorageEvidenceMismatch):
        store.observe_turn_attempt(aid)
    assert not latch.failures and aid not in latch and attempt.evidence_mismatch
    with store._lock:
        index[attempt.logical_identity] = aid
        attempt.result = original
        store._turn_tracking[aid] = tracking
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.progress is P.BLOCKED
    assert view.logical_outcome is L.UNRESOLVED and not view.retired and not run.ingested
    assert not core.record_provider_entry(ticket, request) and core.next_retry_at() is None
    assert core.observe().unresolved_logical_tickets == 1
    assert not view.initial_additional_retries and not view.terminal_additional_retries
    assert len(core._record(ticket).terminal.writes) == (kind == "terminal")
    assert store.observe_turn_attempt(aid) == before
    if kind == "initial":
        assert view.materialization is M.UNCONFIRMED and view.semantic is None
    with pytest.raises(RuntimeError):
        store.close()
    assert store.observe().physically_closed
    assert core.observe().unresolved_logical_tickets == 1


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("callback", ["contradiction", "source_replaced", "no_op", "generation", "duplicate", "mechanical", "publication", "publication_contradiction"])
def test_final_ingestion_freshness_survives_reentrancy(stores, monkeypatch, kind, callback):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    aid = run.submission.attempt_id
    original = attempt.result
    if callback in ("publication", "publication_contradiction"):
        # A temporarily unavailable adapter publication can legitimately join
        # the already validated canonical held/publication sources later.
        run.submission = type(run.submission)(aid, Future())
    apply = core._apply_evidence
    calls = []

    def reenter(record, operation, result):
        # At this entry point all sources and required history were validated
        # and a token captured, but no semantic ingestion has occurred.
        assert run.validation is not None and not run.ingested
        assert not (record.initial if kind == "initial" else record.terminal).confirmed
        calls.append(operation)
        if len(calls) == 1:
            if callback == "contradiction":
                index = getattr(store, f"_{kind}_by_logical")
                with store._lock:
                    index[attempt.logical_identity] = "0" * 32
                with pytest.raises(StorageEvidenceMismatch):
                    store.observe_turn_attempt(aid)
                with store._lock:
                    index[attempt.logical_identity] = aid
            elif callback == "source_replaced":
                current = replace(original)  # equal content, a different source
                with store._lock:
                    attempt.result = current
                with attempt.future._condition:
                    attempt.future._result = current
            elif callback == "generation":
                with store._lock:
                    store._advance_obligation_generation_locked()
            elif callback == "duplicate":
                core.advance()
                core.advance()
            elif callback == "no_op":
                core.inspect(ticket)
                store.observe_turn_attempt(aid)
            elif callback == "publication":
                run.submission.future.set_result(original)
            elif callback == "publication_contradiction":
                run.submission.future.set_result(contradictory_valid_results(original, kind, "durability")[1])
            else:
                raise MemoryError("single-shot pre-ingestion mechanical failure")
        return apply(record, operation, result)

    monkeypatch.setattr(core, "_apply_evidence", reenter)
    core.advance()
    if callback in ("contradiction", "source_replaced", "publication_contradiction"):
        with store._lock:
            attempt.result = original
        with attempt.future._condition:
            attempt.future._result = original
        with run.submission.future._condition:
            run.submission.future._result = original
        for _ in range(3):
            core.advance()
        view = core.inspect(ticket)
        assert not run.ingested and not (core._record(ticket).initial if kind == "initial" else core._record(ticket).terminal).confirmed
        assert view.logical_outcome is L.UNRESOLVED and view.block is B.EVIDENCE_MISMATCH
        assert view.progress is P.BLOCKED and not view.retired
        assert core.observe().unresolved_logical_tickets == 1
        assert not core.record_provider_entry(ticket, request) and core.next_retry_at() is None
        assert not store.observe_turn_attempt(aid).receipt_handed_off
        assert len(core._record(ticket).terminal.writes) == (kind == "terminal")
        if kind == "initial":
            assert view.materialization is M.UNCONFIRMED and view.semantic is None
    else:
        if callback == "mechanical":
            assert not run.ingested and core.inspect(ticket).block is B.HANDOFF_FAILED
        drive(core, lambda: run.complete)
        assert run.ingested and core.inspect(ticket).block is None
        if kind == "initial":
            assert core.snapshot_for(ticket, request) is not None
        else:
            assert core.inspect(ticket).logical_outcome is L.TERMINAL_COMMITTED


def latch_repaired_tracking_contradiction(store, run):
    aid = run.submission.attempt_id if run.submission is not None else run.receipt.attempt_id
    tracking = store._turn_tracking[aid]
    original = tracking.logical_identity
    with store._lock:
        tracking.logical_identity = (original[0], "wrong")
    with pytest.raises(StorageEvidenceMismatch):
        store.check_turn_evidence(aid, original, result_owner=run.result_owner)
    with store._lock:
        tracking.logical_identity = original


@pytest.mark.parametrize("boundary", ["provider_entry", "success_claim"])
def test_reentrant_observer_or_claim_clock_cannot_use_repaired_contradiction(stores, monkeypatch, boundary):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    drive(core, lambda: core._record(ticket).initial.writes[0].complete)
    run = core._record(ticket).initial.writes[0]
    if boundary == "provider_entry":
        observe = store.observe

        def reenter():
            value = observe()
            latch_repaired_tracking_contradiction(store, run)
            return value

        monkeypatch.setattr(store, "observe", reenter)
        assert not core.record_provider_entry(ticket, request)
        monkeypatch.setattr(store, "observe", observe)
    else:
        assert core.record_provider_entry(ticket, request)

        def clock():
            latch_repaired_tracking_contradiction(store, run)
            return 200

        core._utc = clock
        with pytest.raises(StorageEvidenceMismatch):
            core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.semantic is None
    assert view.logical_outcome is L.UNRESOLVED and not view.retired
    assert not core._record(ticket).terminal.writes and core.observe().unresolved_logical_tickets == 1


@pytest.mark.parametrize("callback", ["contradiction", "cancel"])
def test_snapshot_builder_reentrancy_checks_freshness_and_preserves_winner(stores, monkeypatch, callback):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, _ = pending_managed_write(store, core, "initial")
    build = persistence.build_recent_pairs_context

    def reenter(**kwargs):
        snapshot = build(**kwargs)
        if callback == "contradiction":
            latch_repaired_tracking_contradiction(store, run)
        else:
            core.cancel(ticket)
        return snapshot

    monkeypatch.setattr(persistence, "build_recent_pairs_context", reenter)
    core.advance()
    assert core._record(ticket).snapshot is None and not core.record_provider_entry(ticket, request)
    if callback == "contradiction":
        assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
        assert core.inspect(ticket).semantic is None and not core._record(ticket).terminal.writes
        assert not store.observe_turn_attempt(run.submission.attempt_id).history_handed_off
    else:
        drive(core, lambda: core.inspect(ticket).retired)
        assert core.inspect(ticket).semantic.state is TurnState.CANCELLED
        assert core.inspect(ticket).semantic.context_sha256 is None


@pytest.mark.parametrize("boundary", ["retry_gate", "unsaved_handoff"])
def test_post_callback_retry_and_nonmaterialization_recheck_persistent_evidence(stores, monkeypatch, boundary):
    def hook(event):
        if event == "before_initial_insert":
            error = sqlite3.OperationalError("synthetic BUSY")
            error.sqlite_errorcode = 261
            raise error

    make, _ = stores
    store = make(hook=hook)
    core = TurnPersistenceOwner(store, monotonic_clock=lambda: 0.0)
    ticket, _ = prepare(core)
    drive(core, lambda: core.next_retry_at() is not None)
    run = core._record(ticket).initial.writes[0]
    assert run.complete
    if boundary == "retry_gate":
        observe = store.observe

        def reenter():
            value = observe()
            latch_repaired_tracking_contradiction(store, run)
            return value

        monkeypatch.setattr(store, "observe", reenter)
        core.advance()
        monkeypatch.setattr(store, "observe", observe)
    else:
        core.stop_saving(ticket)

        class Recipient(NonMaterializedDataOwner):
            def accept(self, data):
                receipt = super().accept(data)
                latch_repaired_tracking_contradiction(store, run)
                return receipt

        recipient = Recipient()
        assert not core.resolve_not_materialized(ticket, recipient)
        assert recipient.retained(ticket).initial_command.user_text == "synthetic user"
    core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.logical_outcome is L.UNRESOLVED and not view.retired
    assert view.materialization is M.UNCONFIRMED and not view.initial_additional_retries
    assert len(core._record(ticket).initial.writes) == 1 and core.next_retry_at() is None
    assert core.observe().unresolved_logical_tickets == 1


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("tracking_state", ["present", "missing", "partial"])
@pytest.mark.parametrize("corruption", ["logical_index", "receipt", "publication", "required_evidence"])
def test_detected_contradiction_survives_exception_construction_failure(
        stores, monkeypatch, kind, tracking_state, corruption):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    aid = run.submission.attempt_id
    tracking = store._turn_tracking[aid]
    original = attempt.result
    index = getattr(store, f"_{kind}_by_logical")
    before = store.observe_turn_attempt(aid)
    old_new = StorageEvidenceMismatch.__new__
    failures = []

    def fail_new(cls, *args, **kwargs):
        failures.append(True)
        raise MemoryError("single-shot typed contradiction allocation failure")

    with store._lock:
        if tracking_state == "missing":
            del store._turn_tracking[aid]
        elif tracking_state == "partial":
            tracking.logical_identity = (attempt.logical_identity[0], "wrong")
        if corruption == "logical_index":
            index[attempt.logical_identity] = "0" * 32
        elif corruption == "receipt":
            attempt.result = replace(original, receipt=replace(original.receipt, attempt_id="0" * 32))
        elif corruption == "publication":
            attempt.future._result = contradictory_valid_results(original, kind, "durability")[1]
        else:
            attempt.result = (replace(original, history_input=None) if kind == "initial" else
                              replace(original, observation=replace(original.observation, turn=TurnObservation.PENDING)))
    monkeypatch.setattr(StorageEvidenceMismatch, "__new__", staticmethod(fail_new))
    with pytest.raises(MemoryError, match="typed contradiction"):
        getattr(store, f"collect_{kind}_result")(aid, result_owner=run.result_owner, handoff=False)
    monkeypatch.setattr(StorageEvidenceMismatch, "__new__", old_new)
    assert failures == [True]
    # Repair before the lifecycle sees the corrupt values. The accepted exact
    # attempt must own the contradiction even without tracking storage.
    with store._lock:
        index[attempt.logical_identity] = aid
        tracking.logical_identity = attempt.logical_identity
        store._turn_tracking[aid] = tracking
        attempt.result = original
        attempt.future._result = original
    assert attempt.evidence_mismatch or tracking.evidence_mismatch
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.progress is P.BLOCKED
    assert view.logical_outcome is L.UNRESOLVED and not view.retired and not run.ingested
    assert not core.record_provider_entry(ticket, request) and core.next_retry_at() is None
    assert not view.initial_additional_retries and not view.terminal_additional_retries
    assert len(core._record(ticket).terminal.writes) == (kind == "terminal")
    assert core.observe().unresolved_logical_tickets == 1
    assert store.observe_turn_attempt(aid) == before
    if kind == "initial":
        assert view.materialization is M.UNCONFIRMED and view.semantic is None
    with pytest.raises(RuntimeError):
        store.close()
    assert store.observe().physically_closed


def _final_accessor_probe(kind, accessor, boundary):
    # An isolated process bounds the old Future.done() -> storage observation
    # deadlock without hanging pytest or fixture teardown.
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as root:
        store = ConversationStore(app_root=Path(root) / "PuellaPartner")
        assert store.start().result(10).ready
        store.create_conversation(CreateConversationCommand(store.store_id, CID, "character", 100)).future.result(10)
        core = TurnPersistenceOwner(store)
        ticket, request, run, attempt = pending_managed_write(store, core, kind)
        aid = run.submission.attempt_id
        original_class = type(attempt.future)
        original_accessor = getattr(original_class, accessor)
        active = False
        calls = []

        def reenter(self, *args, **kwargs):
            if active:
                calls.append(accessor)
                store.observe_turn_attempt(aid)
                core.inspect(ticket)
            return original_accessor(self, *args, **kwargs)

        attempt.future.__class__ = type("NestedObservationFuture", (original_class,), {accessor: reenter})
        ingestion = store.turn_result_ingestion
        validate = store.validate_turn_result_sources

        @contextmanager
        def final_scope(*args, **kwargs):
            nonlocal active
            active = True
            try:
                with ingestion(*args, **kwargs):
                    yield
            finally:
                active = False

        def validation_scope(*args, **kwargs):
            nonlocal active
            active = True
            try:
                return validate(*args, **kwargs)
            finally:
                active = False

        if boundary == "final":
            store.turn_result_ingestion = final_scope
        else:
            store.validate_turn_result_sources = validation_scope
        core.advance()
        assert calls == []  # custom accessors are outside the ingestion API
        assert run.ingested and run.complete
        view = core.inspect(ticket)
        assert view.block is None
        if kind == "initial":
            assert core.snapshot_for(ticket, request) is not None
            core.cancel(ticket)
            drive(core, lambda: core.inspect(ticket).retired)
        else:
            assert view.logical_outcome is L.TERMINAL_COMMITTED and view.retired
        store.close()
        assert store.observe().physically_closed


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("accessor", ["done", "cancelled", "exception", "result", "_Future__get_result"])
@pytest.mark.parametrize("boundary", ["token_capture", "final"])
def test_final_freshness_never_calls_reentrant_future_accessors(kind, accessor, boundary):
    code = ("import runpy, sys; "
            "runpy.run_path(sys.argv[1])['_final_accessor_probe'](sys.argv[2], sys.argv[3], sys.argv[4])")
    result = subprocess.run([sys.executable, "-c", code, str(Path(__file__).resolve()), kind, accessor, boundary],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_owner_records_positive_storage_latch_when_typed_error_allocation_fails(stores, monkeypatch, kind):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    aid = run.submission.attempt_id
    index = getattr(store, f"_{kind}_by_logical")
    old_new = StorageEvidenceMismatch.__new__
    failures = []

    def fail_new(cls, *args, **kwargs):
        if not failures:
            failures.append(True)
            raise MemoryError("single-shot typed contradiction allocation failure")
        return old_new(cls, *args, **kwargs)

    with store._lock:
        index[attempt.logical_identity] = "0" * 32
    monkeypatch.setattr(StorageEvidenceMismatch, "__new__", staticmethod(fail_new))
    core.advance()
    assert failures == [True] and attempt.evidence_mismatch
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    with store._lock:
        index[attempt.logical_identity] = aid
    monkeypatch.setattr(StorageEvidenceMismatch, "__new__", old_new)
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.logical_outcome is L.UNRESOLVED
    assert not run.ingested and not view.retired and not core.record_provider_entry(ticket, request)


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_partial_admission_owner_retains_contradiction_without_registry_slots(stores, monkeypatch, kind):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    aid = run.submission.attempt_id
    attempts = getattr(store, f"_{kind}_attempts")
    tracking = store._turn_tracking[aid]
    admission = storage._WriteAdmission(aid, attempt, attempts, getattr(store, f"_{kind}_by_logical"),
                                       (), store._thread.commands, accepted=True)
    old_new = StorageEvidenceMismatch.__new__

    def fail_new(cls, *args, **kwargs):
        raise MemoryError("partial admission contradiction allocation failure")

    with store._lock:
        store._write_admissions[aid] = admission
        del attempts[aid]
        del store._turn_tracking[aid]
    monkeypatch.setattr(StorageEvidenceMismatch, "__new__", staticmethod(fail_new))
    with pytest.raises(MemoryError, match="partial admission"):
        store.observe_turn_attempt(aid)
    monkeypatch.setattr(StorageEvidenceMismatch, "__new__", old_new)
    assert attempt.evidence_mismatch and store.turn_evidence_mismatch(aid)
    with store._lock:
        attempts[aid] = attempt
        store._turn_tracking[aid] = tracking
        del store._write_admissions[aid]
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    assert not run.ingested and not core.record_provider_entry(ticket, request)


@pytest.mark.parametrize("kind,boundary", [
    (kind, boundary) for kind in ("initial", "terminal")
    for boundary in ("read", "staged_read", "future", "collection", "sources", "ingestion",
                     "acknowledgement", "retirement", "evidence", "observation", "history")
    if kind == "initial" or boundary != "history"
])
@pytest.mark.parametrize("registration", ["admission_only", "registry_only", "admission_and_tracking"])
@pytest.mark.parametrize("allocation_failure", [False, True])
def test_partial_registration_contradiction_latches_before_typed_error_and_survives_repair(
        stores, monkeypatch, kind, boundary, registration, allocation_failure):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    aid = run.submission.attempt_id
    attempts = getattr(store, f"_{kind}_attempts")
    index = getattr(store, f"_{kind}_by_logical")
    tracking = store._turn_tracking[aid]
    before = store.observe_turn_attempt(aid)
    semantic = core.inspect(ticket).semantic
    validation = store.validate_turn_result_sources(aid, (attempt.result,), result_owner=run.result_owner,
                                                     submission=run.submission)
    admission = storage._WriteAdmission(aid, attempt, attempts, index, (), store._thread.commands, accepted=True)
    failures = []
    old_new = StorageEvidenceMismatch.__new__

    def fail_new(cls, *args, **kwargs):
        if not failures:
            assert attempt.evidence_mismatch
            failures.append(True)
            raise MemoryError("single-shot partial registration typed error allocation failure")
        return old_new(cls, *args, **kwargs)

    with store._lock:
        if registration != "registry_only":
            store._write_admissions[aid] = admission
            del attempts[aid]
        if registration != "admission_and_tracking":
            del store._turn_tracking[aid]
        # An absent normal registry is legal while admission owns the attempt.
        # The contradictory logical reservation must still be checked there.
        index[attempt.logical_identity] = "0" * 32
    if allocation_failure:
        monkeypatch.setattr(StorageEvidenceMismatch, "__new__", staticmethod(fail_new))
    try:
        with pytest.raises(MemoryError if allocation_failure else StorageEvidenceMismatch):
            if boundary in ("read", "staged_read"):
                store.read_turn_result(run.submission, result_owner=run.result_owner,
                                       handoff=boundary == "read")
            elif boundary == "future":
                attempt.future.result(0, result_owner=run.result_owner)
            elif boundary == "collection":
                getattr(store, f"collect_{kind}_result")(aid, result_owner=run.result_owner)
            elif boundary == "sources":
                store.validate_turn_result_sources(aid, (attempt.result,), result_owner=run.result_owner)
            elif boundary == "ingestion":
                with store.turn_result_ingestion(run.submission, attempt.result, validation,
                                                result_owner=run.result_owner):
                    pytest.fail("contradictory attempt reached ingestion")
            elif boundary == "acknowledgement":
                store.acknowledge_turn_result(run.submission, attempt.result, result_owner=run.result_owner)
            elif boundary == "retirement":
                with store._lock:
                    getattr(store, f"_retire_{kind}_locked")(aid)
            elif boundary == "evidence":
                store.check_turn_evidence(aid, attempt.logical_identity, result_owner=run.result_owner)
            elif boundary == "observation":
                store.observe_turn_attempt(aid)
            else:
                store.collect_initial_history_input(aid, result_owner=run.result_owner)
    finally:
        monkeypatch.setattr(StorageEvidenceMismatch, "__new__", old_new)
        # Repair before the lifecycle observes the damaged registrations.
        with store._lock:
            attempts[aid] = attempt
            store._turn_tracking[aid] = tracking
            index[attempt.logical_identity] = aid
            store._write_admissions.pop(aid, None)
    assert failures == ([True] if allocation_failure else [])
    assert attempt.evidence_mismatch and store.turn_evidence_mismatch(aid)
    assert store.observe_turn_attempt(aid) == before
    for _ in range(3):
        core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.progress is P.BLOCKED
    assert view.logical_outcome is L.UNRESOLVED and not view.retired and not run.ingested
    assert view.semantic is semantic and not core.record_provider_entry(ticket, request)
    assert not view.initial_additional_retries and not view.terminal_additional_retries
    assert len(core._record(ticket).initial.writes) == 1
    assert len(core._record(ticket).terminal.writes) == (kind == "terminal")
    assert core.next_retry_at() is None and core.observe().unresolved_logical_tickets == 1
    if kind == "initial":
        assert view.materialization is M.UNCONFIRMED and core.snapshot_for(ticket, request) is None
    with pytest.raises(RuntimeError):
        store.close()
    assert store.observe().physically_closed and core.observe().unresolved_logical_tickets == 1


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("registration", ["normal", "partial", "admission_only"])
def test_healthy_partial_admission_keeps_exact_owner_and_recovers_without_mismatch(stores, kind, registration):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    ticket, request, run, attempt = pending_managed_write(store, core, kind)
    aid = run.submission.attempt_id
    attempts = getattr(store, f"_{kind}_attempts")
    admission = storage._WriteAdmission(aid, attempt, attempts, getattr(store, f"_{kind}_by_logical"),
                                       (), store._thread.commands, accepted=True)
    with store._lock:
        if registration != "normal":
            store._write_admissions[aid] = admission
        if registration == "admission_only":
            del attempts[aid]
    try:
        store.check_turn_evidence(aid, attempt.logical_identity, result_owner=run.result_owner)
        physical = store.observe_turn_attempt(aid)
        assert physical.admission_pending == (registration != "normal")
        assert not physical.retired and not physical.complete
        assert store.read_turn_result(run.submission, result_owner=run.result_owner, handoff=False) is attempt.result
        assert getattr(store, f"collect_{kind}_result")(aid, result_owner=run.result_owner,
                                                      handoff=False) is attempt.result
        if kind == "initial":
            assert store.collect_initial_history_input(aid, result_owner=run.result_owner,
                                                      handoff=False) is attempt.result.history_input
        assert not store.turn_evidence_mismatch(aid)
    finally:
        with store._lock:
            attempts[aid] = attempt
            store._write_admissions.pop(aid, None)
    if kind == "initial":
        ready(core, ticket, request)
        core.complete_final(ticket, request, "synthetic final", complete=True, exact_live=True)
    drive(core, lambda: core.inspect(ticket).retired)
    view = core.inspect(ticket)
    assert view.block is None and view.logical_outcome is L.TERMINAL_COMMITTED
    assert not store.turn_evidence_mismatch(aid)


@pytest.mark.parametrize("boundary", ["receipt", "agreement", "history", "logical_commit", "snapshot"])
def test_lifecycle_owned_contradiction_survives_typed_error_allocation_failure(monkeypatch, boundary):
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    record = core._record(ticket)
    run = record.initial.writes[0]
    result = store.runs[run.submission.attempt_id]["result"]
    old_new = StorageEvidenceMismatch.__new__

    def fail_new(cls, *args, **kwargs):
        raise MemoryError("lifecycle contradiction allocation failure")

    monkeypatch.setattr(StorageEvidenceMismatch, "__new__", staticmethod(fail_new))
    with pytest.raises(MemoryError, match="lifecycle contradiction"):
        if boundary == "receipt":
            core._validate_result(record, O.INITIAL,
                                  replace(result, receipt=replace(result.receipt, character_id="wrong")), run)
        elif boundary == "agreement":
            validate_turn_result_agreement(result, replace(result, history_input=None), mismatch_state=record)
        elif boundary == "history":
            validate_initial_history(record.data.initial_command, result, None, mismatch_state=record)
        elif boundary == "logical_commit":
            record.confirmed_seq = 2
            core._ingest_evidence(record, O.INITIAL, result)
        else:
            run.result, run.receipt = result, result.receipt
            record.raw_history = result.history_input
            build = persistence.build_recent_pairs_context

            def wrong_binding(**kwargs):
                return replace(build(**kwargs), character_id="wrong")

            monkeypatch.setattr(persistence, "build_recent_pairs_context", wrong_binding)
            core._build_snapshot(record, run)
    monkeypatch.setattr(StorageEvidenceMismatch, "__new__", old_new)
    assert record.evidence_mismatch
    record.confirmed_seq = None
    core.advance()
    view = core.inspect(ticket)
    assert view.block is B.EVIDENCE_MISMATCH and view.materialization is M.UNCONFIRMED
    assert view.logical_outcome is L.UNRESOLVED and not view.retired and not run.ingested
    assert not core.record_provider_entry(ticket, request) and not store.terminal_commands


def test_mechanical_evidence_failure_during_success_claim_is_not_a_contradiction(monkeypatch):
    store = FakeStore()
    core = TurnPersistenceOwner(store)
    ticket, request = prepare(core)
    ready(core, ticket, request)
    original = store.check_turn_evidence
    calls = []

    def fail_on_final_check(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise MemoryError("mechanical final evidence read failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "check_turn_evidence", fail_on_final_check)
    with pytest.raises(RuntimeError, match="temporarily unavailable"):
        core.complete_final(ticket, request, "synthetic final", complete=True, exact_live=True)
    record = core._record(ticket)
    assert record.semantic is None and not record.evidence_mismatch
    assert core.inspect(ticket).block is B.HANDOFF_FAILED
    monkeypatch.setattr(store, "check_turn_evidence", original)
    core.complete_final(ticket, request, "synthetic final", complete=True, exact_live=True)
    drive(core, lambda: core.inspect(ticket).retired)
    assert core.inspect(ticket).block is None


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("callback_failure", [False, True])
def test_acquired_inspection_survives_cancelled_delivery_and_failed_ingestion(
        stores, monkeypatch, kind, callback_failure):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    acquired, release = Event(), Event()
    exacts, submitted, ingestions, close_errors = [], [], [], []
    inspect = getattr(storage, f"_inspect_{kind}")
    complete = getattr(storage._StorageThread, f"_complete_{kind}_inspection")
    put = inspector._thread.commands.put
    apply = core._apply_evidence
    unavailable = [True]
    image = (source._app_root / "conversations/conversations.sqlite3").read_bytes()

    def count_inspection(*args, **kwargs):
        result = inspect(*args, **kwargs)
        exacts.append(result)
        return result

    def hold_helper(future, result, submission=None):
        assert submission.pending_result is result
        acquired.set()
        assert release.wait(10)
        return complete(future, result, submission)

    def count_put(job, *args, **kwargs):
        if type(job) in (storage._InspectInitialJob, storage._InspectTerminalJob):
            submitted.append(job)
        return put(job, *args, **kwargs)

    def fail_ingestion(record, operation, result):
        if unavailable[0]:
            raise MemoryError("synthetic unavailable canonical consumer")
        apply(record, operation, result)
        ingestions.append(result)

    class CallbackFailure(BaseException):
        pass

    def cancel_callback(future):
        assert future.cancelled()
        raise CallbackFailure("synthetic cancelled-channel callback failure")

    def close_inspector():
        try:
            inspector.close()
        except BaseException as exc:
            close_errors.append(exc)

    monkeypatch.setattr(storage, f"_inspect_{kind}", count_inspection)
    monkeypatch.setattr(storage._StorageThread, f"_complete_{kind}_inspection", staticmethod(hold_helper))
    monkeypatch.setattr(inspector._thread.commands, "put", count_put)
    monkeypatch.setattr(core, "_apply_evidence", fail_ingestion)
    core.request_reconciliation(ticket, operation, inspector)
    reconciliation = op.reconciliations[0]
    slot, future = reconciliation.submission_owner, reconciliation.future
    closer = None
    try:
        assert acquired.wait(10)
        exact = exacts[0]
        assert exact.receipt.reason.value == "EXACT_REPLAY" and slot.pending_result is exact
        if callback_failure:
            future.add_done_callback(cancel_callback)
            with pytest.raises(CallbackFailure):
                future.cancel()
        else:
            assert future.cancel()
        core.shutdown()
        closer = Thread(target=close_inspector)
        closer.start()
        for _ in range(3):
            core.advance()
            core.request_reconciliation(ticket, operation, inspector)
            assert reconciliation.result is slot.pending_result is exact
            assert not reconciliation.complete and not reconciliation.ingested and not op.confirmed
            assert len(submitted) == len(exacts) == 1 and op.reconciliations == [reconciliation]
            observation = core.observe()
            assert observation.pending_handoffs and observation.unresolved_logical_tickets == 1
            assert observation.retry_or_reconciliation_pending and not observation.settled
    finally:
        release.set()
        if closer is not None:
            closer.join(10)
            assert not closer.is_alive() and not close_errors
    # Physical close cannot silently retire acquired evidence or its obligation.
    assert inspector.observe().physically_closed and slot.pending_result is exact
    for _ in range(3):
        core.advance()
        core.request_reconciliation(ticket, operation, inspector)
        assert slot.pending_result is reconciliation.result is exact and not reconciliation.complete
    unavailable[0] = False
    drive(core, lambda: reconciliation.complete)
    for _ in range(3):
        core.advance()
    assert ingestions == [exact] and reconciliation.result is exact and op.confirmed
    assert reconciliation.ingested and slot.pending_result is None and future.cancelled()
    assert len(exacts) == len(submitted) == len(op.writes) == 1 and op.additional_retries == 0
    assert prior.receipt.attempt_durability is D.UNKNOWN
    assert (source._app_root / "conversations/conversations.sqlite3").read_bytes() == image
    assert not core.record_provider_entry(ticket, request)
    assert core.observe().settled is (kind == "terminal")


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_inspection_cancelled_before_acquisition_allows_new_read_only_obligation(stores, monkeypatch, kind):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    submitted, inspected = [], []
    put = inspector._thread.commands.put
    inspect = getattr(storage, f"_inspect_{kind}")

    def cancel_first(job, *args, **kwargs):
        result = put(job, *args, **kwargs)
        if type(job) in (storage._InspectInitialJob, storage._InspectTerminalJob):
            submitted.append(job)
            if len(submitted) == 1:
                assert job.future.cancel()  # queue boundary still holds store lock
        return result

    def count_inspection(*args, **kwargs):
        result = inspect(*args, **kwargs)
        inspected.append(result)
        return result

    monkeypatch.setattr(inspector._thread.commands, "put", cancel_first)
    monkeypatch.setattr(storage, f"_inspect_{kind}", count_inspection)
    core.request_reconciliation(ticket, operation, inspector)
    lost = op.reconciliations[0]
    drive(core, lambda: lost.complete)
    assert lost.result is lost.submission_owner.pending_result is None
    assert not lost.ingested and not op.confirmed and not inspected and op.reconciliation_required
    core.request_reconciliation(ticket, operation, inspector)
    recovered = op.reconciliations[1]
    drive(core, lambda: recovered.complete)
    assert recovered.result is inspected[0] and recovered.ingested and op.confirmed
    assert len(submitted) == 2 and len(inspected) == len(op.writes) == 1
    assert prior.receipt.attempt_durability is D.UNKNOWN and op.additional_retries == 0


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("failure_count", [1, 3])
def test_closed_inspection_failure_before_result_acquisition_redrives_same_slot(stores, monkeypatch, kind, failure_count):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    inspector.close()
    result_factory = getattr(storage, f"_{kind}_result")
    failures, acquired = [failure_count], []

    def fail_before_acquisition(*args, **kwargs):
        if failures[0]:
            failures[0] -= 1
            raise MemoryError("synthetic blocked-result acquisition failure")
        result = result_factory(*args, **kwargs)
        acquired.append(result)
        return result

    monkeypatch.setattr(storage, f"_{kind}_result", fail_before_acquisition)
    core.request_reconciliation(ticket, operation, inspector)
    reconciliation = op.reconciliations[0]
    slot = reconciliation.submission_owner
    for _ in range(failure_count - 1):
        assert slot.future is slot.pending_result is None
        assert not slot.accepted and not slot.acceptance_uncertain and not reconciliation.complete
        core.advance()
    assert failures == [0] and not acquired
    drive(core, lambda: reconciliation.complete)
    assert op.reconciliations == [reconciliation] and reconciliation.submission_owner is slot
    assert acquired == [reconciliation.result] and reconciliation.ingested
    assert reconciliation.result.receipt.reason.value == "RECOVERY_BLOCKED" and not op.confirmed
    assert op.reconciliation_required and len(op.writes) == 1 and op.additional_retries == 0
    assert prior.receipt.attempt_durability is D.UNKNOWN and not core.observe().settled


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("failure", ["none", "publication", "cancellation", "callback", "ingestion", "acknowledgement"])
def test_storage_admission_rejection_is_owned_until_validated_ingestion(stores, monkeypatch, kind, failure):
    make, _ = stores
    source = make()
    core = TurnPersistenceOwner(source)
    operation = O.INITIAL if kind == "initial" else O.TERMINAL
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        core.cancel(ticket)
    write = getattr(source, f"write_{kind}_turn")
    calls, publications, ingestions = [], [], []
    future_type = storage._InitialFuture if kind == "initial" else storage._TerminalFuture
    publish = future_type.set_result
    apply, acknowledge = core._apply_evidence, source.acknowledge_turn_result
    unavailable = [True]
    staging = [kind == "terminal"]

    class CallbackFailure(BaseException):
        pass

    def fail_callback(future):
        raise CallbackFailure("synthetic rejection callback failure")

    def fail_publication(future, result):
        if result.receipt.reason.value == "ADMISSION_CLOSED":
            publications.append(result)
            if failure == "publication":
                raise MemoryError("synthetic rejection publication failure")
            if failure == "cancellation":
                assert future.cancel()
            if failure == "callback":
                future.add_done_callback(fail_callback)
        return publish(future, result)

    def close_before_actual_write(command, **kwargs):
        assert source.observe().write_admission_open
        calls.append(command)
        source.close()
        return write(command, **kwargs)

    def ingest(record, current_operation, result):
        if current_operation is operation:
            physical = source.observe_turn_attempt(result.receipt.attempt_id)
            assert not physical.receipt_handed_off and not physical.retired
            if staging[0] or (failure == "ingestion" and unavailable[0]):
                raise MemoryError("synthetic rejection ingestion failure")
        apply(record, current_operation, result)
        ingestions.append(result)

    def ack(submission, result, **kwargs):
        if failure == "acknowledgement" and unavailable[0]:
            raise MemoryError("synthetic rejection acknowledgement failure")
        return acknowledge(submission, result, **kwargs)

    monkeypatch.setattr(source, f"write_{kind}_turn", close_before_actual_write)
    monkeypatch.setattr(future_type, "set_result", fail_publication)
    monkeypatch.setattr(core, "_apply_evidence", ingest)
    monkeypatch.setattr(source, "acknowledge_turn_result", ack)
    if kind == "initial":
        ticket, request = prepare(core)
    else:
        core.advance()
    op = core._op(core._record(ticket), operation)
    run = op.writes[0]
    aid = run.submission.attempt_id
    exact = publications[0]
    holder = getattr(source, f"_{kind}_attempts")[aid]
    staging[0] = False
    assert holder.admission_rejected and holder.result is exact
    assert aid not in getattr(source, f"_{kind}_by_logical").values()
    for _ in range(3):
        core.advance()
        assert core.inspect(ticket).block is not B.EVIDENCE_MISMATCH
        assert core.inspect(ticket).logical_outcome is L.UNRESOLVED and not core.inspect(ticket).retired
    if failure in ("ingestion", "acknowledgement"):
        assert holder.result is exact and not run.complete and source.observe().pending_handoffs
        assert run.ingested is (failure == "acknowledgement")
    unavailable[0] = False
    drive(core, lambda: run.complete)
    assert ingestions == [exact] and run.ingested and run.receipt is exact.receipt
    assert run.receipt.attempt_durability is D.NOT_COMMITTED and run.receipt.stage is WriteStage.ADMISSION
    assert run.receipt.reason.value == "ADMISSION_CLOSED" and run.receipt.failure is None
    assert len(calls) == len(publications) == len(op.writes) == 1 and op.additional_retries == 0
    assert core.next_retry_at() is None and source.observe_turn_attempt(aid).complete
    assert core.observe().unresolved_logical_tickets == 1 and not core.observe().settled
    assert not core.record_provider_entry(ticket, request)


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_accepted_attempt_retired_before_ingestion_remains_contradictory(stores, kind):
    make, _ = stores
    source = make()
    core = TurnPersistenceOwner(source)
    ticket, request, run, holder = pending_managed_write(source, core, kind)
    assert not holder.admission_rejected
    result = getattr(source, f"collect_{kind}_result")(run.submission.attempt_id, result_owner=run.result_owner)
    if kind == "initial":
        source.collect_initial_history_input(run.submission.attempt_id, result_owner=run.result_owner)
    assert source.observe_turn_attempt(result.receipt.attempt_id).retired and not run.ingested
    for _ in range(3):
        core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
    assert not core.inspect(ticket).retired and not run.ingested and not core.observe().settled


@pytest.mark.parametrize("handoff_complete", [False, True])
def test_admission_rejected_initial_requires_explicit_unsaved_data_owner(stores, monkeypatch, handoff_complete):
    make, _ = stores
    source = make()
    core = TurnPersistenceOwner(source)
    write = source.write_initial_turn

    def close_before_write(command, **kwargs):
        source.close()
        return write(command, **kwargs)

    monkeypatch.setattr(source, "write_initial_turn", close_before_write)
    ticket, _ = prepare(core)
    run = core._record(ticket).initial.writes[0]
    drive(core, lambda: run.complete)
    recipient = NonMaterializedDataOwner()
    data = core._record(ticket).data
    assert not core.resolve_not_materialized(ticket, recipient)  # continuation policy missing
    core.stop_saving(ticket)
    if not handoff_complete:
        monkeypatch.setattr(recipient, "accept", lambda data: None)
    assert core.resolve_not_materialized(ticket, recipient) is handoff_complete
    view = core.inspect(ticket)
    assert view.logical_outcome is (L.NOT_MATERIALIZED if handoff_complete else L.UNRESOLVED)
    assert view.materialization is (M.PROVEN_ABSENT if handoff_complete else M.UNCONFIRMED)
    assert view.retired is handoff_complete and view.block is not B.EVIDENCE_MISMATCH
    if handoff_complete:
        assert recipient.retained(ticket) is data
    else:
        assert core._record(ticket).data is data
    core.shutdown()
    assert core.observe().pending_private_retention == 1 and not core.observe().settled


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_unaccepted_duplicate_receipt_cannot_release_accepted_reservation(stores, kind):
    make, _ = stores
    source = make()
    core = TurnPersistenceOwner(source)
    ticket, request, run, accepted = pending_managed_write(source, core, kind)
    token = object()
    rejected = getattr(source, f"write_{kind}_turn")(accepted.command, result_owner=token)
    before = source.observe_turn_attempt(rejected.attempt_id)
    with pytest.raises(ResultCollectionDenied):
        rejected.future.result(0)
    assert source.observe_turn_attempt(rejected.attempt_id) == before
    result = source.read_turn_result(rejected, result_owner=token, handoff=False)
    assert result.receipt.reason.value == "DUPLICATE_UNRESOLVED"
    assert result.receipt.attempt_durability is D.NOT_COMMITTED
    assert getattr(source, f"_{kind}_by_logical")[accepted.logical_identity] == run.submission.attempt_id
    source.acknowledge_turn_result(rejected, result, result_owner=token)
    assert source.observe_turn_attempt(rejected.attempt_id).complete
    assert getattr(source, f"_{kind}_by_logical")[accepted.logical_identity] == run.submission.attempt_id
    core.advance()
    assert run.ingested and core.inspect(ticket).block is None


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_accepted_holder_cannot_claim_unaccepted_classification(stores, kind):
    make, _ = stores
    source = make()
    core = TurnPersistenceOwner(source)
    ticket, request, run, holder = pending_managed_write(source, core, kind)
    holder.admission_rejected = True
    core.advance()
    holder.admission_rejected = False
    core.advance()
    assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH and not run.ingested
    assert source.turn_evidence_mismatch(run.submission.attempt_id) and not core.inspect(ticket).retired


@pytest.mark.parametrize("kind", ["initial", "terminal"])
def test_standalone_binding_rejection_handoff_does_not_relax_core_validation(stores, kind):
    make, _ = stores
    source = make()
    core = TurnPersistenceOwner(source)
    ticket, request, run, accepted = pending_managed_write(source, core, kind)
    command = replace(accepted.command, expected_store_id="0" * 32)
    rejected = getattr(source, f"write_{kind}_turn")(command)
    result = rejected.future.result(0)
    assert result.receipt.reason.value == "STORE_ID_MISMATCH"
    assert result.receipt.actual_store_id == source.store_id and result.receipt.stage is WriteStage.ADMISSION
    assert result.observation.parent is ParentObservation.NOT_OBSERVED
    assert result.observation.turn is TurnObservation.NOT_OBSERVED
    validate_turn_receipt(command, result.receipt, source.owner_session_id, rejected.attempt_id,
                          admission_rejected=True)
    with pytest.raises(StorageEvidenceMismatch):
        validate_turn_receipt(command, result.receipt, source.owner_session_id, rejected.attempt_id)
    with pytest.raises(StorageEvidenceMismatch):
        validate_turn_result(command, result)
    with pytest.raises(StorageEvidenceMismatch):
        validate_turn_receipt(command, replace(result.receipt, stage=WriteStage.COMMIT_CONFIRMED),
                              source.owner_session_id, rejected.attempt_id, admission_rejected=True)
    with pytest.raises(StorageEvidenceMismatch):
        validate_turn_result(command, replace(result, receipt=replace(result.receipt, actual_store_id=command.expected_store_id)))
    assert source.observe_turn_attempt(rejected.attempt_id).complete
    assert getattr(source, f"_{kind}_by_logical")[accepted.logical_identity] == run.submission.attempt_id
    core.advance()
    assert run.ingested and core.inspect(ticket).block is None


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("boundary", ["cached", "final"])
def test_cancelled_inspection_slot_is_revalidated_before_ingestion(stores, monkeypatch, kind, boundary):
    source, core, ticket, request, operation, op, prior, inspector = settled_unknown_reconciliation(stores, monkeypatch, kind)
    acquired, release = Event(), Event()
    complete = getattr(storage._StorageThread, f"_complete_{kind}_inspection")
    apply = core._apply_evidence

    def hold_helper(future, result, submission=None):
        acquired.set()
        assert release.wait(10)
        return complete(future, result, submission)

    def unavailable(*args):
        raise MemoryError("synthetic held ingestion")

    monkeypatch.setattr(storage._StorageThread, f"_complete_{kind}_inspection", staticmethod(hold_helper))
    core.request_reconciliation(ticket, operation, inspector)
    reconciliation = op.reconciliations[0]
    slot, future = reconciliation.submission_owner, reconciliation.future
    try:
        assert acquired.wait(10) and future.cancel()
        exact = slot.pending_result
        changes = dict(interpretation=II.ABSENCE_CONFIRMED if kind == "initial" else TI.ABSENCE_CONFIRMED,
                       reason=IR.ABSENCE_CONFIRMED if kind == "initial" else TR.ABSENCE_CONFIRMED)
        changes["initial_evidence" if kind == "initial" else "terminal_evidence"] = (
            IE.ABSENT_AT_OBSERVATION if kind == "initial" else TE.ABSENT_AT_OBSERVATION)
        if kind == "initial":
            changes.update(confirmed_turn_seq=None, history_upper_seq=None)
        absent = replace(exact, receipt=replace(exact.receipt, **changes),
                         observation=replace(exact.observation, turn=TurnObservation.ABSENT))
        validate_turn_result(core._command(core._record(ticket), operation), absent, reconciliation=True)
        if boundary == "cached":
            monkeypatch.setattr(core, "_apply_evidence", unavailable)
            core.advance()
            assert reconciliation.result is exact and not reconciliation.ingested
            slot.pending_result = absent
            monkeypatch.setattr(core, "_apply_evidence", apply)
        else:
            def replace_at_final(record, operation, result):
                slot.pending_result = absent
                return apply(record, operation, result)
            monkeypatch.setattr(core, "_apply_evidence", replace_at_final)
        core.advance()
        slot.pending_result = exact
        monkeypatch.setattr(core, "_apply_evidence", apply)
        for _ in range(3):
            core.advance()
        assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH
        assert not reconciliation.ingested and not reconciliation.complete and not op.confirmed
        assert slot.pending_result is reconciliation.result is exact and not core.observe().settled
    finally:
        release.set()
    inspector.close()


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("outcome", ["replay", "busy", "locked", "commit"])
@pytest.mark.parametrize("failure", ["single", "repeated", "publication", "callback", "cancel_close"])
def test_normal_write_acquisition_survives_retention_entry_failure(
        stores, monkeypatch, kind, outcome, failure):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    operation = O.INITIAL if kind == "initial" else O.TERMINAL
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    entered, release = Event(), Event()
    acquired, helper_values, ownership, ingestions, acknowledgements = [], [], [], [], []
    executions, submissions, publications, callbacks = [], [], [], []
    seeding = [False]
    helper_failures = 3 if failure == "repeated" else 1
    execute = getattr(storage, f"_execute_{kind}")
    retain = getattr(storage._StorageThread, f"_retain_{kind}_result")
    submit = getattr(store, f"write_{kind}_turn")
    apply = core._apply_evidence
    acknowledge = store.acknowledge_turn_result
    ingestion_faults, acknowledgement_faults = [2 if failure == "repeated" else 0], [2 if failure == "repeated" else 0]

    def hook(event):
        if outcome in ("busy", "locked") and event == f"before_{kind}_{'insert' if kind == 'initial' else 'update'}":
            error = sqlite3.OperationalError("synthetic numeric failure")
            error.sqlite_errorcode = 261 if outcome == "busy" else 262
            raise error

    def capture_execution(*args, **kwargs):
        value = execute(*args, **kwargs)
        if not seeding[0]:
            executions.append(args[1])
            acquired.append(value[0])
        return value

    def fail_retention(self, owner, aid, result):
        if seeding[0]:
            return retain(self, owner, aid, result)
        helper_values.append(result)
        # Check reachability at helper entry, before the helper can hold it.
        ownership.append(getattr(self._active_job.progress, "acquired_result", None))
        if len(helper_values) == 1:
            entered.set()
            assert release.wait(10)
        if len(helper_values) <= helper_failures:
            raise MemoryError("synthetic retention entry failure")
        return retain(self, owner, aid, result)

    def capture_submission(command, **kwargs):
        if outcome == "replay":
            # A separate, normally admitted/collected write establishes real
            # durable replay evidence without manufacturing a storage result.
            seeding[0] = True
            try:
                seed = submit(command)
                original = seed.future.result(10)
                if kind == "initial":
                    store.collect_initial_history_input(seed.attempt_id)
                store.read_context_history(CID, before_turn_seq=1).result(10)
                assert original.receipt.attempt_durability is D.COMMITTED
            finally:
                seeding[0] = False
        value = submit(command, **kwargs)
        submissions.append(value)
        return value

    def capture_ingestion(record, op, result):
        if op is operation:
            if ingestion_faults[0]:
                ingestion_faults[0] -= 1
                raise MemoryError("synthetic ingestion failure")
            ingestions.append(result)
        return apply(record, op, result)

    def fail_acknowledgement(submission, result, **kwargs):
        if submission is submissions[0]:
            acknowledgements.append(result)
            if acknowledgement_faults[0]:
                acknowledgement_faults[0] -= 1
                raise MemoryError("synthetic acknowledgement failure")
        return acknowledge(submission, result, **kwargs)

    class CallbackFailure(BaseException):
        pass

    def fail_callback(future):
        callbacks.append(None if future.cancelled() else Future.result(future, 0))
        raise CallbackFailure("synthetic delivery callback failure")

    monkeypatch.setattr(store, "_hook", hook)
    monkeypatch.setattr(storage, f"_execute_{kind}", capture_execution)
    monkeypatch.setattr(storage._StorageThread, f"_retain_{kind}_result", fail_retention)
    monkeypatch.setattr(store, f"write_{kind}_turn", capture_submission)
    monkeypatch.setattr(core, "_apply_evidence", capture_ingestion)
    monkeypatch.setattr(store, "acknowledge_turn_result", fail_acknowledgement)
    if kind == "initial":
        ticket, request = prepare(core)
    else:
        core.advance()
    submission, = submissions
    op = core._record(ticket).initial if kind == "initial" else core._record(ticket).terminal
    run, = op.writes
    thread = store._thread
    close_errors = []
    close_thread = None
    try:
        assert entered.wait(10)
        exact, = acquired
        if failure in ("publication", "repeated"):
            def fail_publication(result):
                publications.append(result)
                raise MemoryError("synthetic publication failure")
            monkeypatch.setattr(submission.future, "set_result", fail_publication)
        elif failure in ("callback", "cancel_close"):
            submission.future.add_done_callback(fail_callback)
        if failure == "cancel_close":
            with pytest.raises(CallbackFailure):
                submission.future.cancel()
            core.shutdown()
            core.advance()
            assert core.observe().unresolved_logical_tickets == 1
            assert not core.inspect(ticket).retired and not run.ingested

            def close_during_acquisition():
                try:
                    store.close()
                except RuntimeError as error:
                    close_errors.append(error)

            close_thread = Thread(target=close_during_acquisition)
            close_thread.start()
    finally:
        release.set()
    if close_thread is not None:
        close_thread.join(10)
        assert not close_thread.is_alive()
        assert len(close_errors) == 1 and "result delivery pending" in str(close_errors[0])
    assert store._settlement_attempt.wait(10)
    # Repeated helper failures keep the exact active job across explicit close
    # redrives; neither SQLite execution nor acquisition is repeated.
    for _ in range(helper_failures):
        if store._physical_closed:
            break
        assert thread._active_job.progress.acquired_result is exact
        assert core.observe().unresolved_logical_tickets == 1
        with pytest.raises(RuntimeError, match="storage (physical close failed|result delivery pending)"):
            store.close()
    assert thread.wait(10_000)
    with pytest.raises(RuntimeError, match="result delivery pending"):
        store.close()
    assert store.observe().physically_closed
    assert len(acquired) == len(executions) == len(submissions) == 1
    held = getattr(store, f"collect_{kind}_result")(submission.attempt_id, result_owner=run.result_owner, handoff=False)
    assert held is exact and not store.observe_turn_attempt(submission.attempt_id).retired
    assert all(value is exact for value in ownership)
    assert all(value is exact for value in helper_values)
    assert exact.receipt.reason is (IR if kind == "initial" else TR).__members__[
        "EXACT_REPLAY" if outcome == "replay" else "NEW_COMMIT" if outcome == "commit" else "SQLITE_PROVEN_NONCOMMIT"]
    assert exact.receipt.attempt_durability is (D.COMMITTED if outcome == "commit" else D.NOT_COMMITTED)
    if outcome in ("busy", "locked"):
        assert exact.receipt.failure == facts(C.BUSY if outcome == "busy" else C.LOCKED)
    if publications:
        assert publications == [exact] and not submission.future.done()
    if callbacks:
        assert callbacks == ([None] if failure == "cancel_close" else [exact])
    # A failed consumer/acknowledgement can redrive the same held result even
    # after physical close, without ingesting it twice or downgrading evidence.
    drive(core, lambda: run.complete)
    for _ in range(4):
        core.advance()
    assert ingestions == [exact] and run.receipt is exact.receipt and run.ingested
    assert all(value is exact for value in acknowledgements)
    assert store.observe_turn_attempt(submission.attempt_id).complete
    assert not op.reconciliation_required and op.additional_retries == 0
    assert core.next_retry_at() is None  # the incident closed the write gate
    if kind == "terminal" and outcome in ("commit", "replay"):
        assert core.inspect(ticket).retired and core.inspect(ticket).logical_outcome is L.TERMINAL_COMMITTED
    else:
        assert not core.inspect(ticket).retired and core.observe().unresolved_logical_tickets == 1
    assert len(acquired) == len(executions) == len(submissions) == 1
    store.close()


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("retry_index", [1, 2])
@pytest.mark.parametrize("outcome", ["busy", "commit"])
def test_normal_write_retry_acquisition_preserves_evidence_and_budget(
        stores, monkeypatch, kind, retry_index, outcome):
    make, _ = stores
    store = make()
    now = [0.0]
    core = TurnPersistenceOwner(store, monotonic_clock=lambda: now[0])
    operation = O.INITIAL if kind == "initial" else O.TERMINAL
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    acquired, ingested, helper_values = [], [], []
    execute = getattr(storage, f"_execute_{kind}")
    retain = getattr(storage._StorageThread, f"_retain_{kind}_result")
    apply = core._apply_evidence
    helper_fault = [True]

    def hook(event):
        if event == f"before_{kind}_{'insert' if kind == 'initial' else 'update'}":
            if outcome == "busy" or len(acquired) < retry_index:
                error = sqlite3.OperationalError("synthetic numeric BUSY")
                error.sqlite_errorcode = 261
                raise error

    def capture_execution(*args, **kwargs):
        value = execute(*args, **kwargs)
        acquired.append(value[0])
        return value

    def fail_retry_retention(self, owner, aid, result):
        if len(acquired) == retry_index + 1:
            assert self._active_job.progress.acquired_result is result
            helper_values.append(result)
            if helper_fault[0]:
                helper_fault[0] = False
                raise MemoryError("single retry retention entry failure")
        return retain(self, owner, aid, result)

    def capture_ingestion(record, op, result):
        if op is operation:
            ingested.append(result)
        return apply(record, op, result)

    monkeypatch.setattr(store, "_hook", hook)
    monkeypatch.setattr(storage, f"_execute_{kind}", capture_execution)
    monkeypatch.setattr(storage._StorageThread, f"_retain_{kind}_result", fail_retry_retention)
    monkeypatch.setattr(core, "_apply_evidence", capture_ingestion)
    if kind == "initial":
        ticket, request = prepare(core)
    op = core._record(ticket).initial if kind == "initial" else core._record(ticket).terminal
    for deadline in (0.1, 0.6)[:retry_index]:
        drive(core, lambda: core.next_retry_at() is not None)
        assert core.next_retry_at() == pytest.approx(deadline)
        now[0] = deadline - 0.001
        core.advance()
        assert len(op.writes) == op.additional_retries + 1
        now[0] = deadline
        core.advance()
    assert store._settlement_attempt.wait(10)
    with pytest.raises(RuntimeError, match="result delivery pending"):
        store.close()
    drive(core, lambda: all(run.complete for run in op.writes))
    for _ in range(4):
        core.advance()
    exact = acquired[-1]
    assert len(acquired) == len(op.writes) == retry_index + 1
    assert len(ingested) == len(acquired) and all(left is right for left, right in zip(ingested, acquired))
    assert helper_values == [exact, exact] and not helper_fault[0]
    assert op.additional_retries == retry_index and not op.reconciliation_required
    assert op.writes[-1].receipt is exact.receipt
    assert all(value.receipt.failure == facts(C.BUSY) for value in acquired[:-1])
    assert exact.receipt.attempt_durability is (D.NOT_COMMITTED if outcome == "busy" else D.COMMITTED)
    if outcome == "busy":
        assert exact.receipt.failure == facts(C.BUSY) and not op.confirmed
    else:
        assert op.confirmed
    assert core.next_retry_at() is None and not store.observe().write_admission_open
    store.close()


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("boundary", ["execution_entry", "result_allocation"])
def test_normal_write_failure_before_acquisition_uses_only_reserved_fallback(
        stores, monkeypatch, kind, boundary):
    make, _ = stores
    store = make()
    core = TurnPersistenceOwner(store)
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        core.complete_final(ticket, request, "answer", complete=True, exact_live=True)
    entered, release = Event(), Event()
    execute = getattr(storage, f"_execute_{kind}")
    retain = getattr(storage._StorageThread, f"_retain_{kind}_result")
    returned, fallbacks, retained = [], [], []

    def hook(event):
        if event == f"before_{kind}_{'insert' if kind == 'initial' else 'update'}":
            error = sqlite3.OperationalError("synthetic numeric BUSY")
            error.sqlite_errorcode = 261
            raise error

    def fail_before_acquisition(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        if boundary == "execution_entry":
            raise MemoryError("synthetic execution failure before result")
        value = execute(*args, **kwargs)
        returned.append(value[0])
        return value

    def fail_result_allocation(*args, **kwargs):
        raise MemoryError("synthetic canonical result allocation failure")

    def capture_fallback(self, owner, aid, result):
        fallbacks.append(self._active_job.fallback)
        retained.append(result)
        return retain(self, owner, aid, result)

    monkeypatch.setattr(store, "_hook", hook)
    monkeypatch.setattr(storage, f"_execute_{kind}", fail_before_acquisition)
    monkeypatch.setattr(storage._StorageThread, f"_retain_{kind}_result", capture_fallback)
    if kind == "initial":
        ticket, request = prepare(core)
    else:
        core.advance()
    op = core._record(ticket).initial if kind == "initial" else core._record(ticket).terminal
    try:
        assert entered.wait(10)
        if boundary == "result_allocation":
            # Admission has already reserved a fallback. Fail only the actual
            # result constructor inside execution, after proven rollback.
            monkeypatch.setattr(storage, f"_{kind}_result", fail_result_allocation)
    finally:
        release.set()
    assert store._settlement_attempt.wait(10)
    with pytest.raises(RuntimeError, match="result delivery pending"):
        store.close()
    drive(core, lambda: op.writes[0].complete)
    exact, = retained
    assert returned == [] and fallbacks == [exact]
    assert exact.receipt.attempt_durability is D.NOT_COMMITTED
    assert exact.receipt.reason is (IR.RECOVERY_BLOCKED if kind == "initial" else TR.RECOVERY_BLOCKED)
    assert exact.receipt.failure is None  # no acquired BUSY facts are invented
    assert exact.receipt.stage is (WriteStage.PRECHECK if boundary == "execution_entry" else WriteStage.TRANSACTION_ACTIVE)
    assert op.writes[0].receipt is exact.receipt and not op.reconciliation_required
    assert len(op.writes) == 1 and op.additional_retries == 0 and core.next_retry_at() is None
    store.close()


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("boundary", ["tracking", "receipt", "command", "multiple", "receipt_after"])
@pytest.mark.parametrize("redrive", ["close", "advance_shutdown"])
def test_unknown_partial_retention_redrives_exact_result_and_missing_registrations(
        stores, monkeypatch, kind, boundary, redrive):
    armed = [False]
    uncertain_commit(monkeypatch, armed)
    connect = storage._connect
    resource_closes, owner_releases = [], []

    class Connection:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def close(self):
            self.inner.close()
            resource_closes.append(QThread.currentThread())

    release_owner = storage._ExclusiveOwner.release

    def release_exclusive(owner):
        release_owner(owner)
        owner_releases.append(QThread.currentThread())

    # Observe actual cleanup while registration is still failing, rather than
    # treating the logical/result barrier as proof of SQLite settlement.
    from PySide6.QtCore import QThread
    monkeypatch.setattr(storage, "_connect", lambda *a, **kw: Connection(connect(*a, **kw)))
    monkeypatch.setattr(storage._ExclusiveOwner, "release", release_exclusive)
    make, owners = stores
    source = make()
    core = TurnPersistenceOwner(source)
    operation = O.INITIAL if kind == "initial" else O.TERMINAL
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        core.complete_final(ticket, request, "synthetic final", complete=True, exact_live=True)
    closed_before, released_before = len(resource_closes), len(owner_releases)
    fault = [True]
    calls = {"tracking": 0, "receipt": 0, "command": 0}
    successes = {"tracking": [], "receipt": [], "command": []}
    entered, proceed = Event(), Event()
    exact_results, jobs, fallback_calls = [], [], []
    execute = getattr(storage, f"_execute_{kind}")
    track = source._track_turn_result_locked
    fallback = getattr(storage, f"_{kind}_fallback")

    def capture_execution(*args, **kwargs):
        result, incident = execute(*args, **kwargs)
        exact_results.append(result)
        jobs.append(source._thread._active_job)
        entered.set()
        assert proceed.wait(10)
        return result, incident

    def should_fail(step):
        calls[step] += 1
        if not fault[0]:
            return False
        if boundary == "multiple":
            return step == "command" or calls[step] <= 2
        if boundary == "receipt_after":
            return step == "receipt" or step == "command"
        return step == boundary

    def tracking(aid, result):
        if should_fail("tracking"):
            raise MemoryError("synthetic tracking registration failure")
        track(aid, result)
        successes["tracking"].append(result)

    class RegistrationMap(dict):
        def __init__(self, step, original):
            super().__init__(original)
            self.step = step

        def __setitem__(self, aid, value):
            if value is None:  # Admission reserves empty slots before execution.
                return super().__setitem__(aid, value)
            failing = should_fail(self.step)
            if failing and not (boundary == "receipt_after" and self.step == "receipt"):
                raise MemoryError("synthetic UNKNOWN registration failure")
            super().__setitem__(aid, value)
            successes[self.step].append(value)
            if failing:
                raise MemoryError("synthetic failure after successful registration")

    def capture_fallback(*args, **kwargs):
        fallback_calls.append(args)
        return fallback(*args, **kwargs)

    monkeypatch.setattr(storage, f"_execute_{kind}", capture_execution)
    monkeypatch.setattr(storage, f"_{kind}_fallback", capture_fallback)
    monkeypatch.setattr(source, "_track_turn_result_locked", tracking)
    for step, suffix in (("receipt", "receipts"), ("command", "commands")):
        name = f"_unknown_{kind}_{suffix}"
        monkeypatch.setattr(source, name, RegistrationMap(step, getattr(source, name)))
    armed[0] = True
    if kind == "initial":
        ticket, request = prepare(core)
    else:
        core.advance()
    op = core._op(core._record(ticket), operation)
    run, = op.writes
    submission = run.submission
    aid = submission.attempt_id
    thread = source._thread
    try:
        assert entered.wait(10)
        exact, = exact_results
        assert exact.receipt.attempt_durability is D.UNKNOWN
        if redrive == "advance_shutdown":
            assert submission.future.cancel()
            core.shutdown()
    finally:
        proceed.set()
    try:
        assert source._settlement_attempt.wait(10)
        # Exercise repeated failure after partial success at multiple boundaries.
        for _ in range(4):
            with pytest.raises(RuntimeError, match="physical close failed"):
                source.close()
        attempt = getattr(source, f"_{kind}_attempts")[aid]
        assert attempt.result is exact and jobs[0].progress.acquired_result is exact
        assert thread._active_job is jobs[0] and not attempt.retention_complete
        assert not attempt.receipt_handed_off if kind == "initial" else not attempt.handed_off
        assert not source.observe_turn_attempt(aid).retired and not run.ingested
        assert not source.turn_evidence_mismatch(aid) and not fallback_calls
        assert source.observe().pending_physical_work and source.observe().pending_handoffs
        assert core.observe().unresolved_logical_tickets == 1 and not core.observe().settled
        # Physical close and exclusive release already ran on the owner thread;
        # the retained active job and unresolved barrier still prevent safe exit.
        assert len(resource_closes) == closed_before + 1
        assert len(owner_releases) == released_before + 1
        assert resource_closes[-1] is thread and owner_releases[-1] is thread
        if kind == "initial":
            private = source._private_initial_history[aid]
            assert private.physical_settled and not private.result_handed_off
            assert private.raw_history is not None or private.history is not None
        with pytest.raises(RuntimeError, match="retention is incomplete"):
            getattr(source, f"collect_{kind}_result")(aid, result_owner=run.result_owner)
        for _ in range(3):
            core.advance()

            assert core.inspect(ticket).block is not B.EVIDENCE_MISMATCH
            assert not run.ingested and not run.complete
        fault[0] = False
        if redrive == "close":
            with pytest.raises(RuntimeError, match="result delivery pending"):
                source.close()
            completed = (dict(calls), dict(successes))
            for _ in range(3):
                thread._fail_unexecuted(source, jobs[0])
            assert completed == (calls, successes)
            assert not source._turn_tracking[aid].receipt_handed_off
        drive(core, lambda: attempt.retention_complete and source._turn_tracking[aid].receipt_handed_off)
        source.close()
        drive(core, lambda: run.complete)
        assert attempt.retention_complete and attempt.tracking_retained
        assert attempt.result is exact and run.receipt is exact.receipt
        assert source.observe_turn_attempt(aid).complete
        assert successes == {"tracking": [exact], "receipt": [exact.receipt], "command": [jobs[0].command]}
        assert len(exact_results) == len(op.writes) == 1 and op.additional_retries == 0
        assert not fallback_calls and not source.turn_evidence_mismatch(aid)
        # Duplicate finalizer/advance calls cannot register or hand off again.
        snapshot = (dict(calls), dict(successes), source._turn_tracking[aid].receipt_handed_off)
        for _ in range(3):
            thread._fail_unexecuted(source, jobs[0])
            core.advance()
        assert snapshot == (calls, successes, source._turn_tracking[aid].receipt_handed_off)
        inspector = ConversationStore(app_root=source._app_root)
        owners.append(inspector)
        if kind == "initial":
            assert not inspector.start_initial_inspection(source, exact.receipt).result(10).ready
        else:
            assert inspector.start().result(10).ready
        database = source._app_root / "conversations/conversations.sqlite3"
        image = database.read_bytes()
        core.request_reconciliation(ticket, operation, inspector)
        drive(core, lambda: op.reconciliations[0].complete)
        assert op.confirmed and core.inspect(ticket).block is not B.EVIDENCE_MISMATCH
        assert database.read_bytes() == image and run.receipt is exact.receipt
        assert exact.receipt.attempt_durability is D.UNKNOWN and len(op.writes) == 1
    finally:
        fault[0] = False
        # Ensure a failed assertion never strands the synthetic storage QThread.
        if not source._physical_closed:
            try:
                source.close()
            except RuntimeError:
                pass
        for _ in range(3):
            core.advance()


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("delivery_failure", [False, True])
def test_unaccepted_rejection_partial_tracking_is_redriven_before_ingestion(
        stores, monkeypatch, kind, delivery_failure):
    make, _ = stores
    source = make()
    core = TurnPersistenceOwner(source)
    operation = O.INITIAL if kind == "initial" else O.TERMINAL
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        core.cancel(ticket)
    write = getattr(source, f"write_{kind}_turn")
    track = source._track_turn_result_locked
    fault, acquired, tracked, submitted = [True], [], [], []
    deliver = getattr(source, f"_deliver_{kind}_result")
    delivery_fault = [delivery_failure]

    def fail_delivery_entry(aid):
        if delivery_fault[0]:
            delivery_fault[0] = False
            raise MemoryError("synthetic rejection delivery-helper entry failure")
        return deliver(aid)

    def close_before_write(command, **kwargs):
        source.close()
        submission = write(command, **kwargs)
        submitted.append(submission)
        return submission

    def fail_tracking(aid, result):
        acquired.append(result)
        if fault[0]:
            raise MemoryError("synthetic rejection tracking registration failure")
        track(aid, result)
        tracked.append(result)

    monkeypatch.setattr(source, f"write_{kind}_turn", close_before_write)
    monkeypatch.setattr(source, "_track_turn_result_locked", fail_tracking)
    monkeypatch.setattr(source, f"_deliver_{kind}_result", fail_delivery_entry)
    if kind == "initial":
        ticket, request = prepare(core)
    else:
        core.advance()
    op = core._op(core._record(ticket), operation)
    run, = op.writes
    submission, = submitted
    exact = acquired[0]
    attempt = getattr(source, f"_{kind}_attempts")[submission.attempt_id]
    try:
        for _ in range(3):
            core.advance()
            assert attempt.result is exact and not attempt.retention_complete
            assert not run.ingested and not run.complete and not submission.future.done()
            assert core.inspect(ticket).block is not B.EVIDENCE_MISMATCH
            assert not source.observe_turn_attempt(submission.attempt_id).retired
        assert source.observe().physically_closed and source.observe().pending_handoffs
        assert attempt.admission_rejected and not getattr(source, f"_{kind}_by_logical")
        fault[0] = False
        drive(core, lambda: run.complete)
        assert attempt.retention_complete and tracked == [exact]
        assert all(value is exact for value in acquired)
        assert run.receipt is exact.receipt
        if delivery_failure:
            assert not submission.future.done()
        else:
            assert Future.result(submission.future, 0) is exact
        assert exact.receipt.reason.value == "ADMISSION_CLOSED"
        for _ in range(3):
            source.recover_turn_result_retention(submission, result_owner=run.result_owner)
            core.advance()
        assert tracked == [exact] and len(submitted) == len(op.writes) == 1
        assert not source.turn_evidence_mismatch(submission.attempt_id)
    finally:
        fault[0] = False
        core.advance()


def test_create_unknown_partial_retention_keeps_exact_receipt_until_registration(stores, monkeypatch):
    armed = [False]
    uncertain_commit(monkeypatch, armed)
    make, owners = stores
    source = make()
    fault, receipts, registered = [True], [], []
    execute = storage._execute_create

    def acquire(*args, **kwargs):
        receipt, incident = execute(*args, **kwargs)
        receipts.append(receipt)
        return receipt, incident

    class ReceiptMap(dict):
        def __setitem__(self, aid, receipt):
            if receipt is not None:
                if fault[0]:
                    raise MemoryError("synthetic create UNKNOWN registration failure")
                registered.append(receipt)
            super().__setitem__(aid, receipt)

    monkeypatch.setattr(storage, "_execute_create", acquire)
    monkeypatch.setattr(source, "_unknown_receipts", ReceiptMap(source._unknown_receipts))
    armed[0] = True
    command = CreateConversationCommand(source.store_id, ConversationId("b" * 32), "character", 101)
    submission = source.create_conversation(command)
    try:
        assert source._settlement_attempt.wait(10)
        attempt = source._create_attempts[submission.attempt_id]
        exact, = receipts
        for _ in range(3):
            with pytest.raises(RuntimeError, match="physical close failed"):
                source.close()
            assert attempt.receipt is exact and not attempt.retention_complete
            assert not attempt.handed_off and not submission.future.done()
        with pytest.raises(RuntimeError, match="retention is incomplete"):
            source.collect_create_result(submission.attempt_id)
        fault[0] = False
        with pytest.raises(RuntimeError, match="result delivery pending"):
            source.close()
        assert source.collect_create_result(submission.attempt_id) is exact
        source.close()
        assert attempt.retention_complete and registered == [exact] and receipts == [exact]
        assert exact.attempt_durability is D.UNKNOWN
        inspector = ConversationStore(app_root=source._app_root)
        owners.append(inspector)
        assert inspector.start().result(10).ready
        observed = inspector.reconcile_unknown_create(command, source, exact).result(10)
        assert observed.create_evidence is storage.CreateEvidence.CONFIRMED
        assert exact.attempt_durability is D.UNKNOWN
    finally:
        fault[0] = False
        if not source._physical_closed:
            try:
                source.close()
            except RuntimeError:
                pass
        for aid in source.pending_create_results():
            source.collect_create_result(aid)
        source.close()


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("boundary", ["tracking_after", "command_after"])
def test_unknown_retention_preserves_registration_that_succeeded_before_exception(
        stores, monkeypatch, kind, boundary):
    armed = [False]
    uncertain_commit(monkeypatch, armed)
    make, _ = stores
    source = make()
    core = TurnPersistenceOwner(source)
    operation = O.INITIAL if kind == "initial" else O.TERMINAL
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        core.cancel(ticket)
    tracked, commands, acquired, holders = [], [], [], []
    track, execute = source._track_turn_result_locked, getattr(storage, f"_execute_{kind}")

    def tracking(aid, result):
        track(aid, result)
        tracked.append(result)
        if boundary == "tracking_after":
            raise MemoryError("synthetic failure after tracking settled")

    class Commands(dict):
        def __setitem__(self, aid, command):
            super().__setitem__(aid, command)
            if command is not None:
                commands.append(command)
                if boundary == "command_after":
                    raise MemoryError("synthetic failure after command registration settled")

    def acquire(*args, **kwargs):
        result, incident = execute(*args, **kwargs)
        acquired.append(result)
        holders.append(getattr(source, f"_{kind}_attempts")[result.receipt.attempt_id])
        return result, incident

    monkeypatch.setattr(source, "_track_turn_result_locked", tracking)
    registry = f"_unknown_{kind}_commands"
    monkeypatch.setattr(source, registry, Commands(getattr(source, registry)))
    monkeypatch.setattr(storage, f"_execute_{kind}", acquire)
    armed[0] = True
    if kind == "initial":
        ticket, request = prepare(core)
    else:
        core.advance()
    op = core._op(core._record(ticket), operation)
    run, = op.writes
    drive(core, lambda: run.receipt is not None)
    source.close()
    drive(core, lambda: run.complete)
    exact, = acquired
    holder, = holders
    assert holder.retention_complete and holder.tracking_retained and holder.result is exact
    assert tracked == [exact] and commands == [holder.command]
    assert run.receipt is exact.receipt and exact.receipt.attempt_durability is D.UNKNOWN
    assert not source.turn_evidence_mismatch(exact.receipt.attempt_id) and op.additional_retries == 0
    for _ in range(3):
        core.advance()
    assert tracked == [exact] and commands == [holder.command] and len(op.writes) == 1


@pytest.mark.parametrize("kind", ["initial", "terminal"])
@pytest.mark.parametrize("evidence", ["receipts", "commands"])
def test_conflicting_partial_retention_evidence_remains_persistent_mismatch(stores, monkeypatch, kind, evidence):
    armed = [False]
    uncertain_commit(monkeypatch, armed)
    make, _ = stores
    source = make()
    core = TurnPersistenceOwner(source)
    operation = O.INITIAL if kind == "initial" else O.TERMINAL
    if kind == "terminal":
        ticket, request = prepare(core)
        ready(core, ticket, request)
        core.cancel(ticket)
    entered, proceed = Event(), Event()
    acquired = []
    execute = getattr(storage, f"_execute_{kind}")

    def acquire(*args, **kwargs):
        result, incident = execute(*args, **kwargs)
        acquired.append(result)
        entered.set()
        assert proceed.wait(10)
        return result, incident

    monkeypatch.setattr(storage, f"_execute_{kind}", acquire)
    armed[0] = True
    if kind == "initial":
        ticket, request = prepare(core)
    else:
        core.advance()
    op = core._op(core._record(ticket), operation)
    run, = op.writes
    aid = run.submission.attempt_id
    registry = getattr(source, f"_unknown_{kind}_{evidence}")
    try:
        assert entered.wait(10)
        exact, = acquired
        attempt = getattr(source, f"_{kind}_attempts")[aid]
        expected = exact.receipt if evidence == "receipts" else attempt.command
        conflicting = (replace(expected, owner_session_id="f" * 32) if evidence == "receipts"
                       else replace(expected, character_id="conflicting character"))
        with source._lock:
            registry[aid] = conflicting
    finally:
        proceed.set()
    try:
        assert source._settlement_attempt.wait(10)
        assert source.turn_evidence_mismatch(aid) and not attempt.retention_complete
        core.advance()
        assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH and not run.ingested
        with pytest.raises(RuntimeError, match="physical close failed") as failure:
            source.close()
        assert isinstance(failure.value.__cause__, StorageEvidenceMismatch)
        with source._lock:
            registry[aid] = expected
        with pytest.raises(RuntimeError, match="result delivery pending"):
            source.close()
        for _ in range(3):
            core.advance()
        assert source.observe().physically_closed and attempt.result is exact
        assert core.inspect(ticket).block is B.EVIDENCE_MISMATCH and not run.ingested
        assert source.turn_evidence_mismatch(aid) and not source.observe_turn_attempt(aid).retired
    finally:
        with source._lock:
            registry[aid] = expected
        try:
            source.close()
        except RuntimeError:
            pass
