"""Input admission: synthetic bodies, actual binding/core/adapter, no live API/TTS."""

from contextlib import contextmanager
from dataclasses import replace
from threading import RLock, Thread
from time import monotonic
import sqlite3

import pytest

from app.models.chat_submission import ChatSubmission
from app.models.conversation import ConversationId, TurnState
from app.models.persistence import LogicalOutcome, StopCause
from app.models.conversation_create import AttemptDurability
from app.services.conversation_binding import ConversationBindingOwner
from app.services.conversation_store import StoragePhase
from app.services.input_admission import (
    InputAdmissionOwner, InputDisposition as D, InputEditorBuffer, InputPhase as P,
    InputReason as R, NonMaterializedInputOwner,
)
from app.services.persistence_chat_execution import PreparationPhase
from app.services.turn_persistence import PreparationAcceptance, PersistenceAdmissionClosed

from test_conversation_binding import ReadStore
from test_persistence_chat_execution import GuardedStore, setup, sqlite_store
from test_turn_persistence import AcknowledgingFuture


class AdmissionStore(GuardedStore):
    def __init__(self, *, hold_initial=False, hold_terminal=False, **kwargs):
        super().__init__(**kwargs)
        self.phase = StoragePhase.READY
        self._lock = RLock()
        self.reads = []
        self.hold_initial, self.hold_terminal = hold_initial, hold_terminal
        self.held = []

    read_conversation = ReadStore.read_conversation
    complete = ReadStore.complete

    @contextmanager
    def conversation_binding_guard(self, store_id, owner_session_id, *, existing=False):
        with self._lock:
            yield (self.open and self.phase is StoragePhase.READY and self.store_id == store_id
                   and self.owner_session_id == owner_session_id)

    def _submit(self, command, initial):
        submission = super()._submit(command, initial)
        if self.hold_initial if initial else self.hold_terminal:
            run = self.runs[submission.attempt_id]
            future = AcknowledgingFuture(lambda: run.update(receipt=True))
            run["future"] = future
            self.held.append((future, run["result"]))
            return replace(submission, future=future)
        return submission

    def release_saves(self):
        self.hold_initial = self.hold_terminal = False
        held, self.held = self.held, []
        for future, result in held:
            future.set_result(result)
        self.generation += 1

    def collect_initial_result(self, attempt_id, **kwargs):
        if not self.runs[attempt_id]["future"].done():
            raise RuntimeError("synthetic storage receipt not published")
        return super().collect_initial_result(attempt_id, **kwargs)

    collect_terminal_result = collect_initial_result

    def observe_turn_attempt(self, attempt_id):
        observation = super().observe_turn_attempt(attempt_id)
        if not self.runs[attempt_id]["future"].done():
            return replace(observation, physically_settled=False, retired=False)
        return observation


def environment(store=None, *, provider=None, unsaved_owner=None):
    env = setup(store or AdmissionStore(), provider=provider)
    env.registry.release(env.request)
    env.activation = env.request.activation
    env.binding = ConversationBindingOwner(env.store, env.registry)
    env.input = InputAdmissionOwner(env.binding, env.adapter, unsaved_owner=unsaved_owner)
    env.next_submission = 1
    select(env)
    return env


def select(env, cid=ConversationId("a" * 32)):
    load = env.binding.open(cid, character_id="character")
    if isinstance(env.store, AdmissionStore):
        env.store.complete()
    else:
        load._submission.future.result(5)
    env.binding.advance()
    env.selection = env.binding.selection
    return env.selection


def intent(env, text="synthetic input", revision=1, **changes):
    submission = ChatSubmission(env.next_submission, text, revision)
    env.next_submission += 1
    return env.input.capture(replace(submission, **changes), env.activation, env.selection)


def send(env, text="synthetic input", **kwargs):
    captured = intent(env, text, **kwargs)
    return env.input.submit(captured)


def advance(env, count=8):
    for _ in range(count):
        env.input.advance()


def started(env):
    first = send(env, "first input")
    advance(env)
    assert first.accepted.execution is not None and len(env.pool.jobs) == 1
    return first.accepted


def draft_editor(env):
    env.input.acknowledge(send(env, "synthetic predecessor"))
    env.input.advance()
    editor = InputEditorBuffer()
    editor.edit("synthetic draft")
    original = editor.capture(env.input, env.activation, env.selection)
    assert env.input.submit(original).disposition is D.DRAFT
    env.store.release_saves()
    advance(env)
    return editor, original


def test_formal_ack_only_clears_exact_current_editor_value(qapp):
    env = environment()
    editor = InputEditorBuffer()
    editor.edit("  synthetic unchanged body  ")
    captured = editor.capture(env.input, env.activation, env.selection)
    receipt = env.input.submit(captured)
    assert receipt.disposition is D.ACCEPTED and receipt.accepted.phase is P.READY_TO_PREPARE
    assert editor.text == captured.submission.user_text and not env.store.initial_commands
    assert env.input.submit(captured) is receipt
    assert env.input.observe().pending_acknowledgements == 1
    assert not editor.acknowledge(replace(receipt))
    assert editor.acknowledge(receipt) and editor.text == ""
    assert not editor.acknowledge(receipt)
    assert env.input.observe().pending_acknowledgements == 0
    advance(env)
    assert len(env.store.initial_commands) == 1
    assert env.store.initial_commands[0].user_text == "  synthetic unchanged body  "
    assert receipt.accepted.execution.submission is captured.submission


@pytest.mark.parametrize("edit", ["new revision", "same"])
def test_late_ack_preserves_reentrant_revision_even_if_text_equals_original(qapp, edit):
    env = environment()
    editor = InputEditorBuffer()
    editor.edit("same")
    captured = editor.capture(env.input, env.activation, env.selection)
    receipt = env.input.submit(captured)
    editor.edit(edit)
    assert not editor.acknowledge(receipt) and editor.text == edit
    assert env.input.acknowledge(receipt)  # acceptance is acknowledged, current editor stays owned


@pytest.mark.parametrize("text,reason", [("", R.INVALID), (" \t\n", R.INVALID),
    ("\ud800", R.INVALID), ("あ" * 5462, R.OVERSIZE), ("x" * 16385, R.OVERSIZE)],
    ids=["empty", "whitespace", "invalid-utf8", "multibyte-oversize", "ascii-oversize"])
def test_invalid_input_never_supersedes_existing_request_or_clears_editor(qapp, text, reason):
    env = environment()
    first = started(env)
    editor = InputEditorBuffer()
    editor.edit(text)
    receipt = env.input.submit(editor.capture(env.input, env.activation, env.selection))
    assert receipt.disposition is D.REJECTED and receipt.reason is reason
    assert not editor.acknowledge(receipt) and editor.text == text
    assert first.stop_cause is None and not first.binding.fence._revoked
    assert len(env.store.initial_commands) == 1 and env.input.draft is None


@pytest.mark.parametrize("changes", [dict(submission_id=True), dict(submission_id=0),
    dict(input_revision=-1), dict(input_revision=True)])
def test_invalid_input_identity_is_rejected_before_any_registry_admission(qapp, changes):
    env = environment()
    captured = intent(env, **changes)
    assert env.input.submit(captured).reason is R.INVALID
    assert env.registry.requests_for_activation(env.activation.activation_id) == ()


@pytest.mark.parametrize("change", ["phase", "session", "activation", "loading"])
def test_not_ready_retains_input_without_supersession(qapp, change):
    env = environment()
    first = started(env)
    captured = intent(env)
    if change == "phase":
        env.store.phase = StoragePhase.INSPECTION
    elif change == "session":
        env.store.owner_session_id = "0" * 32
    elif change == "activation":
        env.activation.admission.close(env.activation.activation_id)
    else:
        env.binding.open(ConversationId("b" * 32), character_id="character")
    receipt = env.input.submit(captured)
    assert receipt.disposition is D.REJECTED and receipt.reason is R.NOT_READY
    assert first.stop_cause is None and env.input.draft is None
    assert receipt.intent.submission.user_text == "synthetic input"


def test_initial_wait_latest_draft_no_request_or_auto_send_after_commit(qapp):
    env = environment(AdmissionStore(hold_initial=True))
    first = send(env, "first input").accepted
    env.input.advance()
    assert first.execution.ticket is not None and first.execution.worker is None
    b = send(env, "draft B")
    c = send(env, "draft C")
    assert b.disposition is c.disposition is D.DRAFT
    assert b.accepted is c.accepted is None and env.input.draft is c.intent
    assert env.input.held is None and len(env.store.initial_commands) == 1
    assert env.core.inspect(first.execution.ticket).semantic.reason_code == "superseded"
    assert not env.pool.jobs and not env.provider.calls
    env.store.hold_initial = False
    env.store.release_saves()
    advance(env)
    assert first.execution.retired and not env.pool.jobs
    assert len(env.store.initial_commands) == 1 and len(env.store.terminal_commands) == 1
    assert env.input.submit(c.intent) is c  # duplicate notification is not an explicit new send
    result = env.input.resubmit_draft(c.intent)
    assert result.disposition is D.ACCEPTED
    advance(env)
    assert len(env.store.initial_commands) == 2


def test_terminal_success_wait_keeps_original_winner_and_draft_without_auto_send(qapp):
    env = environment(AdmissionStore(hold_terminal=True))
    first = started(env)
    env.pool.run()
    winner = env.core.inspect(first.execution.ticket).semantic
    assert winner.state is TurnState.SUCCEEDED
    draft = send(env, "success successor")
    assert draft.disposition is D.DRAFT and env.input.held is None
    assert env.core.inspect(first.execution.ticket).semantic is winner
    env.store.release_saves()
    advance(env)
    assert env.input.draft is draft.intent and len(env.store.initial_commands) == 1
    assert env.core.inspect(first.execution.ticket).logical_outcome is LogicalOutcome.TERMINAL_COMMITTED


def test_provider_interrupt_held_exact_identity_waits_outside_storage_queue(qapp):
    env = environment(AdmissionStore(hold_terminal=True))
    first = started(env)
    receipts = []
    env.provider.hook = lambda: receipts.append(send(env, "held B"))
    env.pool.run()
    held = receipts[0].accepted
    assert receipts[0].disposition is D.ACCEPTED and env.input.held is held
    assert held.phase is P.WAIT_PREDECESSOR_STORAGE and held.execution is None
    assert held.request is not first.request and held.binding.selection is first.binding.selection
    assert held.request.activation is env.activation and held.binding.fence is not first.binding.fence
    assert len(env.store.initial_commands) == 1 and not env.pool.jobs
    advance(env)
    assert held.execution is None and held.phase is P.WAIT_PREDECESSOR_STORAGE
    env.store.release_saves()
    advance(env)
    assert held.execution.ticket is not None and len(env.store.initial_commands) == 2
    assert held.execution.fence is held.binding.fence
    assert held.execution.conversation is held.binding.conversation
    assert held.execution.submission is held.intent.submission


def test_held_replacement_transfers_original_body_latest_draft_is_not_a_turn(qapp):
    env = environment(AdmissionStore(hold_terminal=True))
    first = started(env)
    receipts = []
    env.provider.hook = lambda: receipts.append(send(env, "held original B"))
    env.pool.run()
    held = receipts[0].accepted
    draft = send(env, "new draft C")
    assert draft.disposition is D.DRAFT and env.input.held is None
    assert held.phase is P.NOT_MATERIALIZED and held.live_terminal is TurnState.CANCELLED
    assert held.stop_cause is StopCause.SUPERSEDED and held.execution is None
    advance(env)
    assert held.data_receipt is not None and held._released
    data, = env.input.unsaved_owner.retained()
    assert data.submission is held.intent.submission and data.submission.user_text == "held original B"
    assert data.binding is held.binding and data.binding.request is held.request
    assert env.input.draft is draft.intent and len(env.store.initial_commands) == 1
    assert env.registry._is_authoritative_locked(first.request)  # materialized adapter owns release
    assert not env.registry._is_authoritative_locked(held.request)
    env.store.release_saves()
    advance(env)
    assert env.input.observe().pending_private_retention == 2  # recipient + latest draft
    assert len(env.store.initial_commands) == 1


def test_draft_update_after_dependency_resolution_does_not_promote(qapp):
    env = environment(AdmissionStore(hold_initial=True))
    send(env)
    env.input.advance()
    draft = send(env, "first draft")
    env.store.hold_initial = False
    env.store.release_saves()
    advance(env)
    updated = intent(env, "edited latest draft", revision=2)
    assert env.input.submit(updated, draft_only=True).disposition is D.DRAFT
    advance(env)
    assert len(env.store.initial_commands) == 1 and env.input.draft is updated
    with pytest.raises(ValueError):
        env.input.resubmit_draft(draft.intent)
    assert env.input.resubmit_draft(updated).disposition is D.ACCEPTED


@pytest.mark.parametrize("shutdown", [False, True])
def test_switch_or_shutdown_never_materializes_held_or_retargets_draft(qapp, shutdown):
    env = environment(AdmissionStore(hold_terminal=True))
    started(env)
    receipts = []
    env.provider.hook = lambda: receipts.append(send(env, "held old conversation"))
    env.pool.run()
    held = receipts[0].accepted
    old_selection = env.selection
    if shutdown:
        env.input.begin_shutdown()
    else:
        env.input.selection_changed()
        select(env, ConversationId("b" * 32))
    env.store.release_saves()
    advance(env)
    assert held.phase is P.NOT_MATERIALIZED and held.execution is None
    assert held.live_terminal is (TurnState.INTERRUPTED if shutdown else TurnState.CANCELLED)
    assert held.binding.selection is old_selection and held.data_receipt is not None
    assert len(env.store.initial_commands) == 1
    assert env.input.observe().pending_private_retention == 1
    if shutdown:
        assert send(env).reason is R.CLOSED and not env.input.observe().settled
        assert env.adapter.observe_shutdown().new_admission_closed


def test_stale_draft_requires_original_selection_not_current_conversation(qapp):
    env = environment(AdmissionStore(hold_initial=True))
    first = send(env).accepted
    env.input.advance()
    draft = send(env, "old draft")
    env.input.selection_changed()
    select(env, ConversationId("b" * 32))
    env.store.hold_initial = False
    env.store.release_saves()
    advance(env)
    assert env.input.resubmit_draft(draft.intent).disposition is D.REJECTED
    assert env.input.draft is draft.intent
    assert first.execution.conversation.conversation_id != env.selection.conversation.conversation_id
    assert len(env.store.initial_commands) == 1


def test_callback_reentry_of_same_and_other_intent_cannot_double_accept(qapp, monkeypatch):
    env = environment()
    captured = intent(env)
    other = intent(env, "nested other")
    replies = []
    real = env.registry.can_accept
    def reenter(activation):
        replies.extend((env.input.submit(captured), env.input.submit(other)))
        env.input.advance()
        return real(activation)
    monkeypatch.setattr(env.registry, "can_accept", reenter)
    receipt = env.input.submit(captured)
    assert receipt.disposition is D.ACCEPTED
    assert all(r.disposition is D.IN_PROGRESS for r in replies)
    assert other.receipt is None and env.input.draft is None
    assert env.registry.requests_for_activation(env.activation.activation_id) == (receipt.accepted.request,)


@pytest.mark.parametrize("point", ["accept", "bind"])
def test_shutdown_during_admission_preserves_input_and_never_supersedes(qapp, monkeypatch, point):
    env = environment()
    captured = intent(env)
    real = env.registry.can_accept if point == "accept" else env.registry.is_authoritative
    def close(argument):
        result = real(argument)
        env.input.begin_shutdown()
        return result
    monkeypatch.setattr(env.registry, "can_accept" if point == "accept" else "is_authoritative", close)
    receipt = env.input.submit(captured)
    assert receipt.disposition is D.REJECTED and env.input.held is None
    assert env.registry.requests_for_activation(env.activation.activation_id) == ()
    assert not env.store.initial_commands


def test_prepare_return_loss_recovers_exact_execution_without_duplicate_turn(qapp, monkeypatch):
    env = environment()
    accepted = send(env).accepted
    real = env.adapter.prepare_bound
    def lost(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("synthetic return loss")
    monkeypatch.setattr(env.adapter, "prepare_bound", lost)
    advance(env)
    assert accepted.execution is env.adapter.execution_for(accepted.request)
    assert accepted.phase is P.ADAPTER_OWNED and len(env.store.initial_commands) == 1
    assert len(env.pool.jobs) == 1


def test_shutdown_reenters_durable_prepare_preserves_late_initial_terminal_obligation(qapp):
    env = environment(AdmissionStore(hold_initial=True))
    accepted = send(env).accepted
    env.store.hook = lambda command: env.input.begin_shutdown()
    env.input.advance()
    assert accepted.execution.ticket is not None
    assert accepted.execution.fence._shutdown
    env.store.hook = None
    env.store.hold_initial = False
    env.store.release_saves()
    advance(env)
    decision = env.core.inspect(accepted.execution.ticket).semantic
    assert decision.state is TurnState.INTERRUPTED
    assert len(env.store.initial_commands) == len(env.store.terminal_commands) == 1
    assert not env.pool.jobs and not env.provider.calls
    assert env.input.unsaved_owner.retained() == ()  # materialized ticket data stays with core


class LostAcceptanceOwner(NonMaterializedInputOwner):
    def __init__(self):
        super().__init__()
        self.failures = 2
        self.hook = None

    def accept(self, data):
        receipt = super().accept(data)
        if self.hook:
            self.hook()
        if self.failures:
            self.failures -= 1
            raise RuntimeError("synthetic recipient return loss")
        return receipt


def test_unsaved_handoff_return_loss_reentry_release_failure_retains_exact_data(qapp, monkeypatch):
    recipient = LostAcceptanceOwner()
    env = environment(unsaved_owner=recipient)
    accepted = send(env, "unsaved exact input").accepted
    env.input.cancel(accepted)
    recipient.hook = lambda: (env.input.advance(), env.input.cancel(accepted))
    advance(env, 2)
    assert env.input.observe().pending_handoffs == 1
    assert len(recipient.retained()) == 1 and env.registry._is_authoritative_locked(accepted.request)
    real = env.registry.release
    def release_then_lose(request):
        real(request)
        raise RuntimeError("synthetic registry release return loss")
    monkeypatch.setattr(env.registry, "release", release_then_lose)
    advance(env, 1)
    assert env.input.observe().pending_handoffs == 1 and len(recipient.retained()) == 1
    monkeypatch.setattr(env.registry, "release", real)
    advance(env)
    assert env.input.observe().pending_handoffs == 0 and len(recipient.retained()) == 1
    assert accepted._released and not env.registry._is_authoritative_locked(accepted.request)
    env.input.begin_shutdown()
    assert not env.input.observe().settled


def test_cancel_during_preparation_check_proves_no_execution_and_handoffs_body(qapp, monkeypatch):
    env = environment()
    accepted = send(env).accepted
    real = env.binding.is_current
    calls = 0
    def reenter(binding):
        nonlocal calls
        calls += 1
        if calls == 2:  # prepare_bound check, after admission driver's check
            env.input.cancel(accepted)
        return real(binding)
    monkeypatch.setattr(env.binding, "is_current", reenter)
    advance(env)
    assert accepted.execution is None and accepted.phase is P.NOT_MATERIALIZED
    assert accepted.data_receipt is not None and accepted._released
    assert not env.store.initial_commands


def test_unknown_preparation_is_not_retried_or_assumed_nonmaterialized(qapp, monkeypatch):
    env = environment()
    accepted = send(env).accepted
    monkeypatch.setattr(env.adapter, "prepare_bound", lambda *a, **k: (_ for _ in ()).throw(RuntimeError()))
    advance(env)
    assert accepted.phase is P.PREPARATION_UNCERTAIN
    env.input.cancel(accepted)
    advance(env)
    assert env.input.observe().pending_preparations == 1
    assert accepted.unsaved is None and env.registry._is_authoritative_locked(accepted.request)
    assert not env.store.initial_commands


def test_observation_has_no_side_effects_and_wrong_thread_mutation_is_rejected(qapp):
    env = environment()
    accepted = send(env).accepted
    before = env.input.observe()
    assert env.input.observe() == before and not env.store.initial_commands
    errors = []
    def cross_thread():
        try:
            env.input.cancel(accepted)
        except RuntimeError as error:
            errors.append(error)
    thread = Thread(target=cross_thread)
    thread.start()
    thread.join(2)
    assert errors and accepted.stop_cause is None


def test_editor_explicit_new_attempt_after_readiness_rejection_keeps_same_revision(qapp):
    env = environment()
    editor = InputEditorBuffer()
    editor.edit("retained draft text")
    env.store.phase = StoragePhase.INSPECTION
    old = editor.capture(env.input, env.activation, env.selection)
    assert env.input.submit(old).disposition is D.REJECTED
    env.store.phase = StoragePhase.READY
    assert editor.capture(env.input, env.activation, env.selection) is old
    fresh = editor.capture(env.input, env.activation, env.selection, new_attempt=True)
    assert fresh is not old and fresh.submission is old.submission
    result = env.input.submit(fresh)
    assert editor.capture(env.input, env.activation, env.selection, new_attempt=True) is fresh
    assert editor.acknowledge(result)


@pytest.mark.parametrize("missing", ["activation", "selection", "both"])
def test_unbound_editor_retains_text_with_typed_not_ready_receipt(qapp, missing):
    env = environment()
    editor = InputEditorBuffer()
    editor.edit("unbound retained body")
    captured = editor.capture(env.input,
        None if missing in ("activation", "both") else env.activation,
        None if missing in ("selection", "both") else env.selection)
    result = env.input.submit(captured)
    assert result.disposition is D.REJECTED and result.reason is R.NOT_READY
    assert not editor.acknowledge(result) and editor.text == "unbound retained body"
    assert env.registry.requests_for_activation(env.activation.activation_id) == ()


def test_reentrant_shutdown_observation_keeps_active_input_frame_in_barrier(qapp, monkeypatch):
    env = environment()
    observations = []
    real = env.registry.can_accept
    def reenter(activation):
        env.input.begin_shutdown()
        observations.append(env.input.observe())
        return real(activation)
    monkeypatch.setattr(env.registry, "can_accept", reenter)
    assert send(env).disposition is D.REJECTED
    assert observations and all(o.pending_preparations and not o.settled for o in observations)
    advance(env)
    assert env.input.observe().settled


def test_admission_publication_return_loss_preserves_held_and_exact_ack(qapp, monkeypatch):
    env = environment()
    captured = intent(env)
    real = env.input._publish
    def lost(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("synthetic input publication return loss")
    monkeypatch.setattr(env.input, "_publish", lost)
    result = env.input.submit(captured)
    assert result is captured.receipt and result.disposition is D.ACCEPTED
    assert env.input.held is result.accepted and env.input.acknowledge(result)
    advance(env)
    assert len(env.store.initial_commands) == 1


def test_registry_accept_return_loss_and_rejected_candidate_release_retry(qapp, monkeypatch):
    env = environment()
    real_accept, real_release = env.registry.accept, env.registry.release
    def lost(*args, **kwargs):
        real_accept(*args, **kwargs)
        raise RuntimeError("synthetic registry accept return loss")
    monkeypatch.setattr(env.registry, "accept", lost)
    monkeypatch.setattr(env.registry, "release", lambda request: (_ for _ in ()).throw(RuntimeError()))
    result = send(env)
    assert result.disposition is D.REJECTED
    assert env.input.observe().pending_stops == 1 and env.input.held is None
    monkeypatch.setattr(env.registry, "release", real_release)
    advance(env)
    assert env.input.observe().pending_stops == 0
    assert env.registry.requests_for_activation(env.activation.activation_id) == ()
    assert not env.store.initial_commands


@pytest.mark.parametrize("cancel", [False, True])
def test_proven_unaccepted_preparation_redrives_same_execution_or_handoffs_on_cancel(qapp, monkeypatch, cancel):
    env = environment()
    real = env.core.prepare
    def reject(**kwargs):
        registration = kwargs["registration"]
        registration.owner = env.core
        registration.acceptance = PreparationAcceptance.UNACCEPTED
        raise PersistenceAdmissionClosed("synthetic proven rejection before core registration")
    monkeypatch.setattr(env.core, "prepare", reject)
    accepted = send(env).accepted
    env.input.advance()
    execution = accepted.execution
    assert execution.preparation_phase is PreparationPhase.UNACCEPTED
    assert env.input.observe().pending_preparations == 1
    if cancel:
        env.input.cancel(accepted)
    monkeypatch.setattr(env.core, "prepare", real)
    advance(env)
    assert accepted.execution is execution
    if cancel:
        assert accepted.phase is P.NOT_MATERIALIZED and accepted.data_receipt is not None
        assert execution.retired and not env.store.initial_commands
    else:
        assert execution.ticket is not None and len(env.store.initial_commands) == 1
        assert not env.adapter.retire_unprepared(execution, accepted.intent.submission)


def test_initial_unknown_keeps_draft_and_original_ticket_with_no_provider(qapp):
    env = environment(AdmissionStore(initial=[(AttemptDurability.UNKNOWN, None)]))
    first = send(env).accepted
    advance(env)
    draft = send(env, "unknown save draft")
    assert draft.disposition is D.DRAFT
    advance(env)
    assert env.input.draft is draft.intent and env.input.held is None
    assert env.core.inspect(first.execution.ticket).logical_outcome is LogicalOutcome.UNRESOLVED
    assert len(env.store.initial_commands) == 1 and not env.pool.jobs and not env.provider.calls


def test_reopen_same_conversation_still_waits_for_old_exact_storage_dependency(qapp):
    env = environment(AdmissionStore(hold_initial=True))
    first = send(env).accepted
    env.input.advance()
    old_selection = env.selection
    env.input.selection_changed()
    select(env, old_selection.conversation.conversation_id)
    assert env.selection is not old_selection
    result = send(env, "reopened target draft")
    assert result.disposition is D.DRAFT and first.binding.selection is old_selection
    assert len(env.store.initial_commands) == 1


def test_resubmit_return_loss_recoverable_on_original_draft_without_double_send(qapp, monkeypatch):
    env = environment(AdmissionStore(hold_initial=True))
    send(env)
    env.input.advance()
    draft = send(env, "explicit resend")
    env.store.release_saves()
    advance(env)
    real = env.input.submit
    def lost(captured):
        real(captured)
        raise RuntimeError("synthetic explicit resubmit return loss")
    monkeypatch.setattr(env.input, "submit", lost)
    with pytest.raises(RuntimeError):
        env.input.resubmit_draft(draft.intent)
    recovery = draft.intent.resubmission.receipt
    assert recovery.disposition is D.ACCEPTED
    monkeypatch.setattr(env.input, "submit", real)
    assert env.input.resubmit_draft(draft.intent) is recovery
    advance(env)
    assert len(env.store.initial_commands) == 2


@pytest.mark.parametrize("completed", [False, True], ids=["held", "retired"])
@pytest.mark.parametrize("new_attempt", [False, True], ids=["capture", "explicit-retry"])
@pytest.mark.parametrize("draft_resends", [0, 1], ids=["one-resend", "resend-chain"])
def test_editor_new_attempt_after_accepted_draft_resubmission_is_same_acceptance(
        qapp, completed, new_attempt, draft_resends):
    # Astra probe: no ack reaches the editor after explicit draft acceptance.
    env = environment(AdmissionStore(hold_initial=True))
    env.input.acknowledge(send(env, "synthetic predecessor"))
    env.input.advance()
    editor = InputEditorBuffer()
    editor.edit("synthetic draft")
    original = editor.capture(env.input, env.activation, env.selection)
    assert env.input.submit(original).disposition is D.DRAFT
    latest = original
    for _ in range(draft_resends):
        assert env.input.resubmit_draft(latest).disposition is D.DRAFT
        latest = latest.resubmission
    env.store.release_saves()
    advance(env)
    accepted = env.input.resubmit_draft(latest)
    assert accepted.disposition is D.ACCEPTED
    if completed:
        advance(env)
        env.pool.run()
        advance(env)
        assert accepted.accepted.execution.retired
    assert editor.text == original.submission.user_text
    retry = editor.capture(env.input, env.activation, env.selection, new_attempt=new_attempt)
    result = env.input.submit(retry)
    advance(env)
    if env.pool.jobs:
        env.pool.run()
        advance(env)
    assert retry is latest.resubmission and retry.submission is original.submission
    assert result is accepted and env.input.resubmit_draft(latest) is accepted
    assert env.input.resubmit_draft(original) is accepted
    assert len(env.store.initial_commands) == len(env.store.terminal_commands) == 2
    assert len(env.provider.calls) == 1
    assert env.input.observe().pending_acknowledgements == 1
    assert editor.acknowledge(accepted) and editor.text == ""
    assert env.input.observe().pending_acknowledgements == 0


def test_editor_retry_during_draft_resubmission_recovers_pending_intent(qapp, monkeypatch):
    env = environment(AdmissionStore(hold_initial=True))
    send(env)
    env.input.advance()
    editor = InputEditorBuffer()
    editor.edit("synthetic draft")
    original = editor.capture(env.input, env.activation, env.selection)
    assert env.input.submit(original).disposition is D.DRAFT
    env.store.release_saves()
    advance(env)
    real = env.registry.can_accept
    retries = []
    def reenter(activation):
        pending = editor.capture(env.input, env.activation, env.selection, new_attempt=True)
        retries.append((pending, env.input.submit(pending)))
        return real(activation)
    monkeypatch.setattr(env.registry, "can_accept", reenter)
    accepted = env.input.resubmit_draft(original)
    pending, in_progress = retries[0]
    assert pending is original.resubmission
    assert in_progress.disposition is D.IN_PROGRESS
    assert env.input.submit(pending) is accepted
    assert editor.acknowledge(accepted)
    advance(env)
    assert len(env.store.initial_commands) == 2


@pytest.mark.parametrize("point", ["can_accept", "accept", "bind", "publish"])
@pytest.mark.parametrize("lost_return", [False, True])
def test_editor_retry_and_reentrant_draft_resend_share_canonical_acceptance(
        qapp, monkeypatch, point, lost_return):
    # Astra re-review: the editor captures first, then the old draft reenters.
    env = environment(AdmissionStore(hold_initial=True))
    editor, original = draft_editor(env)
    retry = editor.capture(env.input, env.activation, env.selection, new_attempt=True)
    nested = []
    target = env.registry if point in ("can_accept", "accept") else (
        env.binding if point == "bind" else env.input)
    name = "_publish" if point == "publish" else point
    real = getattr(target, name)
    def reenter(*args, **kwargs):
        if not nested:
            nested.append(env.input.resubmit_draft(original))
        return real(*args, **kwargs)
    monkeypatch.setattr(target, name, reenter)
    if lost_return:
        publish = env.input._publish
        def publish_then_lose(*args, **kwargs):
            publish(*args, **kwargs)
            raise RuntimeError("synthetic publication return loss")
        monkeypatch.setattr(env.input, "_publish", publish_then_lose)
    accepted = env.input.submit(retry)
    assert accepted.disposition is D.ACCEPTED
    assert nested[0].disposition is D.IN_PROGRESS and nested[0].intent is retry
    advance(env)
    env.pool.run()
    advance(env)
    recovered = env.input.resubmit_draft(original)
    advance(env)
    if env.pool.jobs:
        env.pool.run()
        advance(env)
    assert recovered is accepted and recovered.intent is retry is original.resubmission
    assert editor.capture(env.input, env.activation, env.selection, new_attempt=True) is retry
    assert env.input.submit(retry) is accepted
    assert len(env.store.initial_commands) == len(env.store.terminal_commands) == 2
    assert len(env.provider.calls) == 1 and env.input.observe().pending_acknowledgements == 1
    assert editor.acknowledge(accepted) and not editor.text


@pytest.mark.parametrize("new_attempt", [False, True])
@pytest.mark.parametrize("lost_return", [False, True])
def test_pre_captured_editor_retry_recovers_later_accepted_draft_without_injection(
        qapp, monkeypatch, new_attempt, lost_return):
    # Astra re-review: an unsent editor retry must become the draft resend itself.
    env = environment(AdmissionStore(hold_initial=True))
    editor, original = draft_editor(env)
    pending = editor.capture(env.input, env.activation, env.selection, new_attempt=True)
    assert pending.receipt is None
    if lost_return:
        real = env.input.submit
        def submit_then_lose(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError("synthetic draft resend return loss")
        with monkeypatch.context() as fault:
            fault.setattr(env.input, "submit", submit_then_lose)
            with pytest.raises(RuntimeError):
                env.input.resubmit_draft(original)
        accepted = pending.receipt
    else:
        accepted = env.input.resubmit_draft(original)
    assert accepted.disposition is D.ACCEPTED
    advance(env)
    env.pool.run()
    advance(env)
    recovered_intent = editor.capture(env.input, env.activation, env.selection, new_attempt=new_attempt)
    recovered = env.input.submit(recovered_intent)
    advance(env)
    if env.pool.jobs:
        env.pool.run()
        advance(env)
    assert recovered_intent is pending is accepted.intent is original.resubmission
    assert recovered is accepted and env.input.resubmit_draft(original) is accepted
    assert len(env.store.initial_commands) == len(env.store.terminal_commands) == 2
    assert len(env.provider.calls) == 1 and env.input.observe().pending_acknowledgements == 1
    assert editor.acknowledge(accepted) and not editor.text


@pytest.mark.parametrize("first_path", ["editor", "draft"])
def test_shared_retry_capture_return_loss_recovers_through_the_other_path(qapp, monkeypatch, first_path):
    env = environment(AdmissionStore(hold_initial=True))
    editor, original = draft_editor(env)
    real = env.input._capture_retry
    def capture_then_lose(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("synthetic retry capture return loss")
    with monkeypatch.context() as fault:
        fault.setattr(env.input, "_capture_retry", capture_then_lose)
        with pytest.raises(RuntimeError):
            if first_path == "editor":
                editor.capture(env.input, env.activation, env.selection, new_attempt=True)
            else:
                env.input.resubmit_draft(original)
    pending = original.resubmission
    assert pending is not None and pending.receipt is None
    if first_path == "editor":
        accepted = env.input.resubmit_draft(original)
    else:
        retry = editor.capture(env.input, env.activation, env.selection, new_attempt=True)
        assert retry is pending
        accepted = env.input.submit(retry)
    assert accepted.intent is pending and env.input.resubmit_draft(original) is accepted
    advance(env)
    env.pool.run()
    advance(env)
    assert len(env.store.initial_commands) == 2 and len(env.provider.calls) == 1
    assert editor.acknowledge(accepted)


@pytest.mark.parametrize("change", ["new-text", "same-text-new-revision", "other-editor", "selection", "activation"])
def test_shared_draft_retry_does_not_merge_legitimate_new_input(qapp, change):
    env = environment(AdmissionStore(hold_initial=True))
    editor, original = draft_editor(env)
    retry = editor.capture(env.input, env.activation, env.selection, new_attempt=True)
    accepted = env.input.resubmit_draft(original)
    assert accepted.intent is retry
    advance(env)
    env.pool.run()
    advance(env)
    assert accepted.accepted.execution.retired
    if change == "other-editor":
        editor = InputEditorBuffer()
        editor.edit(original.submission.user_text)
    elif change == "selection":
        select(env)
    elif change == "activation":
        env.activation = env.coordinator.reactivate(env.activation.plan).attempt
    else:
        editor.edit("synthetic new text" if change == "new-text" else original.submission.user_text)
    fresh = editor.capture(env.input, env.activation, env.selection, new_attempt=True)
    assert fresh is not retry and fresh.submission is not original.submission
    if change == "other-editor":
        assert fresh.submission == original.submission  # equal numbers/text are separate editor input
    new_receipt = env.input.submit(fresh)
    assert new_receipt.disposition is D.ACCEPTED and new_receipt.accepted.request is not accepted.accepted.request
    assert not editor.acknowledge(accepted) and editor.text == fresh.submission.user_text
    assert env.input.resubmit_draft(original) is accepted
    advance(env)
    env.pool.run()
    advance(env)
    assert len(env.store.initial_commands) == 3 and len(env.provider.calls) == 2
    assert editor.acknowledge(new_receipt) and not editor.text


def test_rejected_editor_retry_is_linked_without_becoming_a_draft(qapp):
    env = environment()
    editor = InputEditorBuffer()
    editor.edit("synthetic rejected input")
    env.store.phase = StoragePhase.INSPECTION
    original = editor.capture(env.input, env.activation, env.selection)
    assert env.input.submit(original).disposition is D.REJECTED
    retry = editor.capture(env.input, env.activation, env.selection, new_attempt=True)
    assert original.resubmission is retry
    with pytest.raises(ValueError, match="exact owned draft"):
        env.input.resubmit_draft(original)
    env.store.phase = StoragePhase.READY
    accepted = env.input.submit(retry)
    assert accepted.disposition is D.ACCEPTED and editor.acknowledge(accepted)


@pytest.mark.parametrize("stop_return_loss", [False, True])
def test_publish_return_loss_still_supersedes_running_predecessor(qapp, monkeypatch, stop_return_loss):
    # Astra probe: publication succeeds, then its caller return is lost.
    env = environment(AdmissionStore(hold_terminal=True))
    first = started(env)
    real_publish, real_cancel = env.input._publish, env.adapter.cancel
    def lost(*args, **kwargs):
        real_publish(*args, **kwargs)
        raise RuntimeError("synthetic publication return loss")
    monkeypatch.setattr(env.input, "_publish", lost)
    if stop_return_loss:
        def cancel_then_lose(*args, **kwargs):
            real_cancel(*args, **kwargs)
            raise RuntimeError("synthetic stop return loss")
        monkeypatch.setattr(env.adapter, "cancel", cancel_then_lose)
    receipts = []
    env.provider.hook = lambda: receipts.append(send(env, "synthetic held"))
    env.pool.run()
    accepted = receipts[0]
    assert accepted.disposition is D.ACCEPTED and env.input.held is accepted.accepted
    assert env.input.submit(accepted.intent) is accepted
    assert first.stop_cause is StopCause.SUPERSEDED and first.binding.fence._revoked
    if stop_return_loss:
        assert env.input.observe().pending_stops == 1
    monkeypatch.setattr(env.adapter, "cancel", real_cancel)
    advance(env)
    decision = env.core.inspect(first.execution.ticket).semantic
    assert decision.state is TurnState.CANCELLED and decision.reason_code == "superseded"
    assert first._stop_delivered and env.input.observe().pending_stops == 0
    assert accepted.accepted.execution is None and len(env.store.initial_commands) == 1
    env.provider.hook = None
    env.store.release_saves()
    advance(env)
    assert len(env.store.initial_commands) == 2 and len(env.pool.jobs) == 1
    env.pool.run()
    advance(env)
    assert len(env.provider.calls) == 2
    assert env.core.inspect(first.execution.ticket).semantic is decision


def test_publish_return_loss_replacement_does_not_keep_old_held(qapp, monkeypatch):
    # Astra probe: C must stop/handoff held B even if C's draft return is lost.
    env = environment(AdmissionStore(hold_terminal=True))
    started(env)
    receipts = []
    env.provider.hook = lambda: receipts.append(send(env, "synthetic held"))
    env.pool.run()
    held = receipts[0].accepted
    real = env.input._publish
    def lost(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("synthetic publication return loss")
    monkeypatch.setattr(env.input, "_publish", lost)
    draft = send(env, "synthetic replacement")
    assert draft.disposition is D.DRAFT and env.input.submit(draft.intent) is draft
    assert env.input.held is None and held.stop_cause is StopCause.SUPERSEDED
    assert held.phase is P.NOT_MATERIALIZED and held.live_terminal is TurnState.CANCELLED
    assert held.unsaved is not None and env.input.observe().pending_handoffs == 1
    env.store.release_saves()
    advance(env)
    assert held.execution is None and held.data_receipt is not None and held._released
    data, = env.input.unsaved_owner.retained()
    assert data is held.unsaved and data.submission is held.intent.submission
    assert data.binding is held.binding and data.binding.request is held.request
    assert env.input.draft is draft.intent and len(env.store.initial_commands) == 1
    assert not env.pool.jobs and len(env.provider.calls) == 1
    assert not env.registry._is_authoritative_locked(held.request)


def test_draft_publish_return_loss_supersedes_initial_save_wait(qapp, monkeypatch):
    env = environment(AdmissionStore(hold_initial=True))
    first = send(env).accepted
    env.input.advance()
    real = env.input._publish
    def lost(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("synthetic draft publication return loss")
    monkeypatch.setattr(env.input, "_publish", lost)
    draft = send(env, "synthetic initial wait draft")
    assert draft.disposition is D.DRAFT and first.stop_cause is StopCause.SUPERSEDED
    env.store.release_saves()
    advance(env)
    decision = env.core.inspect(first.execution.ticket).semantic
    assert decision.state is TurnState.CANCELLED and decision.reason_code == "superseded"
    assert len(env.store.initial_commands) == len(env.store.terminal_commands) == 1
    assert not env.provider.calls and env.input.draft is draft.intent


def test_logical_storage_resolution_does_not_wait_for_worker_capacity_or_physical_return(qapp, monkeypatch):
    env = environment()
    first = started(env)
    handle = first.execution.handle
    monkeypatch.setattr(handle, "is_return_settled", lambda: False)
    env.pool.run()
    advance(env)
    assert env.core.inspect(first.execution.ticket).logical_outcome is LogicalOutcome.TERMINAL_COMMITTED
    assert not first.execution.retired  # runner/executor responsibility is independent
    result = send(env, "following storage resolution")
    assert result.disposition is D.ACCEPTED and result.accepted.phase is P.READY_TO_PREPARE
    assert first.execution in (r.execution for r in env.input._records)


def test_new_owner_rejects_adapter_with_untracked_preexisting_execution(qapp):
    env = environment()
    started(env)
    with pytest.raises(ValueError, match="fresh dedicated"):
        InputAdmissionOwner(env.binding, env.adapter)


def test_sqlite_explicit_draft_resend_includes_successful_predecessor_context(sqlite_store, qapp):
    env = environment(sqlite_store)
    first = send(env, "  original exact body  ").accepted
    deadline = monotonic() + 5
    while not env.pool.jobs and monotonic() < deadline:
        env.input.advance()
    assert env.pool.jobs
    env.pool.run()
    successor = send(env, "successor exact body")
    assert successor.disposition is D.DRAFT
    deadline = monotonic() + 5
    while not first.execution.retired and monotonic() < deadline:
        env.input.advance()
    assert first.execution.retired and env.input.draft is successor.intent
    accepted = env.input.resubmit_draft(successor.intent).accepted
    deadline = monotonic() + 5
    while not env.pool.jobs and monotonic() < deadline:
        env.input.advance()
    assert env.pool.jobs
    snapshot = accepted.execution.snapshot
    assert snapshot.current_user_text == "successor exact body"
    assert len(snapshot.historical_pairs) == 1
    assert snapshot.historical_pairs[0].user_text == "  original exact body  "
    env.pool.run()
    deadline = monotonic() + 5
    while not accepted.execution.retired and monotonic() < deadline:
        env.input.advance()
    assert accepted.execution.retired
    with sqlite3.connect(sqlite_store._app_root / "conversations/conversations.sqlite3") as db:
        assert db.execute("SELECT user_text, status FROM turns ORDER BY turn_seq").fetchall() == [
            ("  original exact body  ", "SUCCEEDED"), ("successor exact body", "SUCCEEDED")]
