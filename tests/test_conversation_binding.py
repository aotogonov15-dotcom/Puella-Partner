"""製品 binding: synthetic input、fake completion、一時 SQLite のみ。"""

from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import FrozenInstanceError, replace
import sqlite3
from threading import Event, Lock, Thread
from types import SimpleNamespace

import pytest

from app.main_window import MainWindow
from app.models.conversation import Conversation, ConversationId, ConversationState, TurnState
from app.models.conversation_binding import ConversationRead
from app.models.conversation_create import CreateConversationCommand
from app.models.chat_submission import ChatSubmission
from app.services.activation_owned_chat import ActivationOwnedChatRequest, ActivationOwnedChatRequestRegistry
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.app_close_coordinator import AppCloseCoordinator, AppCloseState
from app.services.conversation_binding import ConversationBindingOwner, ConversationLoadState as L
from app.services.conversation_store import ConversationReadSubmission, ConversationStore, StorageClosedError, StoragePhase
from app.services.persistence_chat_execution import ChatExecutionFence
from app.services.turn_persistence import PersistenceAdmissionClosed

from test_chat_activation_ownership import make_active, make_plan, ManualExecutionRunner, NeverRunChatService, submit
from test_persistence_chat_execution import setup, drive
from test_app_close_coordinator import ManualScheduler, RecordingApplication, FakeOwner, FakeTtsService


A, B = ConversationId("a" * 32), ConversationId("b" * 32)


class ReadStore:
    def __init__(self):
        self.store_id, self.owner_session_id = "e" * 32, "f" * 32
        self.phase = StoragePhase.READY
        self._lock = Lock()
        self.reads = []

    @contextmanager
    def conversation_binding_guard(self, store_id, owner_session_id, *, existing=False):
        with self._lock:
            yield (self.phase is StoragePhase.READY and self.store_id == store_id
                   and self.owner_session_id == owner_session_id)

    def read_conversation(self, cid):
        if self.phase is not StoragePhase.READY:
            raise StorageClosedError("synthetic closed")
        submission = ConversationReadSubmission(self.store_id, self.owner_session_id,
                                                f"{len(self.reads) + 1:032x}", cid, Future())
        self.reads.append(submission)
        return submission

    def complete(self, index=-1, *, character_id="character", state=ConversationState.LIVE, **changes):
        submission = self.reads[index]
        result = ConversationRead(submission.store_id, submission.owner_session_id,
                                  submission.read_id, submission.conversation_id,
                                  Conversation(submission.conversation_id, character_id, state), 1)
        submission.future.set_result(replace(result, **changes))


def environment(store=None):
    store = store or ReadStore()
    coordinator = CharacterActivationCoordinator()
    activation = make_active(coordinator, "character")
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    owner = ConversationBindingOwner(store, registry)
    return SimpleNamespace(store=store, coordinator=coordinator, activation=activation,
                           registry=registry, owner=owner)


def selected(env, cid=A):
    load = env.owner.open(cid, character_id="character")
    if isinstance(env.store, ReadStore):
        env.store.complete()
    else:
        load._submission.future.result(5)
    env.owner.advance()
    assert load.state is L.READY
    return env.owner.selection


def accepted(env, selection, request_id="reusable-id"):
    return env.registry.accept(env.activation, request_id=request_id, conversation_selection=selection)


def test_exact_immutable_binding_and_duplicate_collection():
    env = environment()
    selection = selected(env)
    request = accepted(env, selection)
    binding = env.owner.bind(request, selection)
    assert env.owner.bind(request, selection) is binding
    env.owner.advance()
    assert env.owner.selection is selection and env.owner.is_current(binding)
    assert binding.request is request and binding.request.activation is env.activation
    assert binding.conversation.conversation_id == A
    assert binding.store is env.store and binding.store_id == env.store.store_id
    assert binding.owner_session_id == env.store.owner_session_id
    with pytest.raises(FrozenInstanceError):
        binding.selection = selected(env, B)
    with pytest.raises(FrozenInstanceError):
        selection.revision = 8
    assert binding.conversation.conversation_id == A and not env.owner.is_current(binding)


def test_same_character_switch_stale_load_and_request_generation_reuse():
    env = environment()
    stale = env.owner.open(A, character_id="character")
    current = env.owner.open(B, character_id="character")
    env.store.complete(1)
    env.owner.advance()
    selection_b = env.owner.selection
    request_b = accepted(env, selection_b)
    binding_b = env.owner.bind(request_b, selection_b)
    env.store.complete(0)
    env.owner.advance()
    assert stale.state is L.STALE and current.state is L.READY
    assert env.owner.selection is selection_b and env.owner.is_current(binding_b)
    assert binding_b.conversation.conversation_id == B
    env.registry.release(request_b)
    request_next = accepted(env, selection_b)
    binding_next = env.owner.bind(request_next, selection_b)
    assert request_next.request_id == request_b.request_id and request_next is not request_b
    assert binding_next.fence is not binding_b.fence
    env.owner.cancel(binding_b)  # late cancel cannot affect the new generation
    assert env.owner.is_current(binding_next)
    with pytest.raises(ValueError):
        env.owner.bind(request_b, selection_b)


@pytest.mark.parametrize("already_bound", [False, True])
def test_old_accepted_request_cannot_bind_new_selection(already_bound):
    env = environment()
    selection_a = selected(env)
    request = accepted(env, selection_a)
    old_binding = env.owner.bind(request, selection_a) if already_bound else None
    selection_b = selected(env, B)
    with pytest.raises(ValueError):
        env.owner.bind(request, selection_b)
    with pytest.raises(ValueError):
        env.owner.bind(request, selection_a)
    if old_binding:
        assert old_binding.fence._revoked
        assert old_binding.conversation.conversation_id == A


def test_selection_read_is_inert_and_plain_or_forged_request_is_rejected():
    env = environment()
    selection = selected(env)
    plain = env.registry.accept(env.activation, request_id="plain")
    forged = ActivationOwnedChatRequest("forged", env.activation)
    for request in (plain, forged):
        with pytest.raises(ValueError):
            env.owner.bind(request, selection)
    request = accepted(env, selection)
    with pytest.raises(ValueError):
        env.owner.bind(request, replace(selection))
    other = environment(env.store)
    with pytest.raises(ValueError):
        other.owner.bind(request, selection)
    assert env.owner.observe().live_bindings == 0


def test_orphan_namespace_selection_never_grants_active_character_authority():
    env = environment()
    load = env.owner.open(A, character_id="orphan")
    env.store.complete(character_id="orphan")
    env.owner.advance()
    assert load.state is L.READY
    selection = env.owner.selection
    request = accepted(env, selection)
    with pytest.raises(ValueError):
        env.owner.bind(request, selection)
    assert env.owner.observe().live_bindings == 0


@pytest.mark.parametrize("field,value", [
    ("store_id", "0" * 32), ("owner_session_id", "0" * 32), ("read_id", "0" * 32),
    ("conversation_id", B), ("revision", 0), ("revision", True), ("revision", "1"),
    ("revision", 2**63),
    ("conversation", Conversation(B, "character", ConversationState.LIVE)),
])
def test_conflicting_load_identity_never_selects(field, value):
    env = environment()
    load = env.owner.open(A, character_id="character")
    env.store.complete(**{field: value})
    env.owner.advance()
    assert load.state is L.FAILED and env.owner.selection is None
    assert env.owner.observe().pending_loads == 0


@pytest.mark.parametrize("outcome", ["absent", "deleted", "different", "case"])
def test_only_verified_live_exact_character_selectable(outcome):
    env = environment()
    load = env.owner.open(A, character_id="character")
    if outcome == "absent":
        env.store.complete(conversation=None, revision=None)
    elif outcome == "deleted":
        env.store.complete(state=ConversationState.DELETED)
    else:
        env.store.complete(character_id="Character" if outcome == "case" else "other")
    env.owner.advance()
    assert load.state is {"absent": L.ABSENT, "deleted": L.DELETED,
                          "different": L.OWNER_MISMATCH, "case": L.OWNER_MISMATCH}[outcome]
    assert env.owner.selection is None


@pytest.mark.parametrize("phase", [phase for phase in StoragePhase if phase is not StoragePhase.READY])
def test_non_ready_store_fails_closed_at_load_and_binding(phase):
    env = environment()
    selection = selected(env)
    request = accepted(env, selection)
    env.store.phase = phase
    with pytest.raises(ValueError):
        env.owner.bind(request, selection)
    assert env.owner.selection is None
    with pytest.raises(StorageClosedError):
        env.owner.open(B, character_id="character")


@pytest.mark.parametrize("identity", ["store_id", "owner_session_id"])
def test_store_identity_change_after_read_prevents_binding(identity):
    env = environment()
    selection = selected(env)
    request = accepted(env, selection)
    setattr(env.store, identity, "0" * 32)
    with pytest.raises(ValueError):
        env.owner.bind(request, selection)


def test_reentrant_coordinator_check_cannot_substitute_selection(monkeypatch):
    env = environment()
    selection = selected(env)
    request = accepted(env, selection)
    original = env.registry.is_authoritative
    def check(request):
        env.owner.open(B, character_id="character")
        return original(request)
    monkeypatch.setattr(env.registry, "is_authoritative", check)
    with pytest.raises(ValueError):
        env.owner.bind(request, selection)
    assert env.owner.observe().live_bindings == 0


def test_concurrent_binding_completion_after_switch_is_rejected(monkeypatch):
    env = environment()
    selection = selected(env)
    request = accepted(env, selection)
    reached, resume = Event(), Event()
    original = env.registry.is_authoritative
    def check(request):
        reached.set()
        assert resume.wait(5)
        return original(request)
    monkeypatch.setattr(env.registry, "is_authoritative", check)
    failures = []
    def bind():
        try:
            env.owner.bind(request, selection)
        except ValueError as error:
            failures.append(type(error))
    thread = Thread(target=bind)
    thread.start()
    try:
        assert reached.wait(5)
        selection_b = selected(env, B)
    finally:
        resume.set()
        thread.join(5)
    assert not thread.is_alive() and failures == [ValueError]
    assert env.owner.selection is selection_b and request._conversation_binding is None


def test_registry_accept_callback_reentry_is_outside_registry_lock(monkeypatch):
    env = environment()
    selection = selected(env)
    original = env.coordinator.can_start_work
    def check(activation):
        assert not env.registry._lock._is_owned()
        env.owner.open(B, character_id="character")
        return original(activation)
    monkeypatch.setattr(env.coordinator, "can_start_work", check)
    request = accepted(env, selection)
    with pytest.raises(ValueError):
        env.owner.bind(request, selection)
    assert request._conversation_selection is selection


def test_registry_accept_rechecks_admission_after_shutdown_callback(monkeypatch):
    env = environment()
    selection = selected(env)
    def check(activation):
        env.coordinator.begin_shutdown()
        return True  # a stale coordinator observation cannot authorize commit
    monkeypatch.setattr(env.coordinator, "can_start_work", check)
    assert accepted(env, selection) is None


@pytest.mark.parametrize("action", ["cancel", "shutdown", "clear"])
def test_pending_load_retained_after_cancel_shutdown_clear(action):
    env = environment()
    load = env.owner.open(A, character_id="character")
    before = env.owner.observe()
    {"cancel": lambda: env.owner.cancel_load(load), "shutdown": env.owner.begin_shutdown,
     "clear": env.owner.clear}[action]()
    assert env.owner.observe().pending_loads == 1
    assert not env.store.reads[0].future.cancelled()
    assert env.owner.observe().obligation_generation > before.obligation_generation
    env.store.complete()
    env.owner.advance()
    env.owner.advance()
    assert env.owner.selection is None and env.owner.observe().pending_loads == 0
    if action == "shutdown":
        assert env.owner.observe().settled
        with pytest.raises(ValueError):
            env.owner.open(B, character_id="character")


@pytest.mark.parametrize("completion", ["cancelled_future", "failed_future"])
def test_failed_or_cancelled_storage_completion_is_collected(completion):
    env = environment()
    load = env.owner.open(A, character_id="character")
    future = env.store.reads[0].future
    if completion == "cancelled_future":
        future.cancel()
    else:
        future.set_exception(RuntimeError("synthetic failure"))
    env.owner.advance()
    assert load.state is L.FAILED and env.owner.selection is None
    assert env.owner.observe().pending_loads == 0


def test_cancel_and_shutdown_revoke_binding_without_changing_destination():
    env = environment()
    selection = selected(env)
    binding = env.owner.bind(accepted(env, selection), selection)
    env.owner.cancel(binding)
    env.owner.cancel(binding)
    assert not env.owner.is_current(binding) and binding.fence._revoked
    assert binding.conversation.conversation_id == A
    with pytest.raises(ValueError):
        env.owner.bind(binding.request, selection)
    binding2 = env.owner.bind(accepted(env, selection, "second"), selection)
    env.owner.begin_shutdown()
    assert binding2.fence._shutdown and not env.owner.is_current(binding2)
    assert env.owner.observe().settled


def test_activation_revocation_does_not_revive_old_exact_request():
    env = environment()
    selection = selected(env)
    binding = env.owner.bind(accepted(env, selection), selection)
    new_activation = env.coordinator.reactivate(make_plan("character")).attempt
    assert env.coordinator.commit(new_activation).outcome.value == "committed"
    assert new_activation.activation_id != binding.request.activation_id
    assert not env.owner.is_current(binding)
    with pytest.raises(ValueError):
        env.owner.bind(binding.request, selection)
    env.registry.release(binding.request)
    env.owner.advance()
    assert env.owner.observe().live_bindings == 0


@pytest.fixture
def live_store(tmp_path, qapp):
    store = ConversationStore(app_root=tmp_path / "PuellaPartner")
    assert store.start().result(5).ready
    for cid in (A, B):
        store.create_conversation(CreateConversationCommand(store.store_id, cid, "character", 100)).future.result(5)
    yield store
    store.close()


def test_real_store_read_identity_absence_and_no_mutation(live_store):
    env = environment(live_store)
    selection = selected(env)
    with sqlite3.connect(live_store._app_root / "conversations/conversations.sqlite3") as db:
        before = db.execute("SELECT * FROM conversations ORDER BY conversation_id").fetchall()
    assert selection.conversation.conversation_id == A and selection.revision == 1
    assert selection.store_id == live_store.store_id
    selected(env, B)
    load = env.owner.open(ConversationId("c" * 32), character_id="character")
    load._submission.future.result(5)
    env.owner.advance()
    assert load.state is L.ABSENT
    with sqlite3.connect(live_store._app_root / "conversations/conversations.sqlite3") as db:
        assert before == db.execute("SELECT * FROM conversations ORDER BY conversation_id").fetchall()
        assert db.execute("SELECT count(*) FROM turns").fetchone() == (0,)


def test_real_pending_read_shutdown_requires_collection_and_storage_return(tmp_path, qapp):
    reached, resume, close_started = Event(), Event(), Event()
    def hook(event):
        if event == "before_conversation_read":
            reached.set()
            assert resume.wait(5)
        elif event == "closing_admitted":
            close_started.set()
    store = ConversationStore(app_root=tmp_path / "PuellaPartner", _test_hook=hook)
    assert store.start().result(5).ready
    env = environment(store)
    close_thread = None
    try:
        load = env.owner.open(A, character_id="character")
        assert reached.wait(5)
        env.owner.begin_shutdown()
        env.owner.advance()
        assert not env.owner.observe().settled
        assert store.observe().pending_physical_work > 0
        close_thread = Thread(target=store.close)
        close_thread.start()
        assert close_started.wait(5)
        assert close_thread.is_alive() and not store.observe().physically_closed
        resume.set()
        close_thread.join(5)
        assert not close_thread.is_alive() and store.observe().physically_closed
        env.owner.advance()
        assert env.owner.observe().settled and load.state is L.STALE
    finally:
        resume.set()
        if close_thread is not None:
            close_thread.join(5)
        store.close()


@pytest.mark.parametrize("corruption", ["owner", "store", "deleted", "domain"])
def test_real_read_validates_current_row_and_store(live_store, corruption):
    with sqlite3.connect(live_store._app_root / "conversations/conversations.sqlite3") as db:
        if corruption == "owner":
            pass  # ownership is immutable; open using a different expected namespace
        elif corruption == "store":
            db.execute("UPDATE store_meta SET store_id=?", ("0" * 32,))
        elif corruption == "deleted":
            db.execute("UPDATE conversations SET state='DELETED', title=NULL, deleted_at_us=101, delete_op_id=? WHERE conversation_id=?",
                       ("d" * 32, A.value))
        else:
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("UPDATE conversations SET revision=0 WHERE conversation_id=?", (A.value,))
    env = environment(live_store)
    load = env.owner.open(A, character_id="other" if corruption == "owner" else "character")
    if corruption in ("store", "domain"):
        with pytest.raises(Exception):
            load._submission.future.result(5)
    else:
        load._submission.future.result(5)
    env.owner.advance()
    assert env.owner.selection is None
    assert load.state is {"owner": L.OWNER_MISMATCH, "deleted": L.DELETED}.get(corruption, L.FAILED)


def binding_adapter(store):
    env = setup(store)
    env.registry.release(env.request)
    env.owner = ConversationBindingOwner(store, env.registry)
    selection = selected(env)
    env.request = env.registry.accept(env.request.activation, request_id="product-request",
                                      conversation_selection=selection)
    env.binding = env.owner.bind(env.request, selection)
    return env


@pytest.mark.parametrize("boundary", ["before_entry", "entry_reentrant", "during_provider", "after_success", "shutdown"])
def test_bound_adapter_never_saves_to_replacement_conversation(live_store, qapp, boundary):
    env = binding_adapter(live_store)
    execution = env.adapter.prepare_bound(env.binding, ChatSubmission(1, "synthetic input", 0),
                                         predecessor_resolved=True)
    drive(env, lambda: bool(env.pool.jobs))
    if boundary == "before_entry":
        selected(env, B)
    elif boundary == "entry_reentrant":
        provider = env.provider
        class ReentrantProvider(type(provider)):
            @property
            def accepts_new_requests(self):
                env.owner.open(B, character_id="character")
                return True
        env.adapter.service = env.provider = execution.worker.service = ReentrantProvider()
    elif boundary == "during_provider":
        env.provider.hook = lambda: env.owner.open(B, character_id="character")
    elif boundary == "shutdown":
        env.owner.begin_shutdown()
    env.pool.run()
    if boundary == "after_success":
        selected(env, B)
    drive(env, lambda: execution.retired)
    env.owner.advance()
    with sqlite3.connect(live_store._app_root / "conversations/conversations.sqlite3") as db:
        rows = db.execute("SELECT conversation_id, status, reason_code FROM turns").fetchall()
        expected = ("SUCCEEDED", None) if boundary == "after_success" else (
            ("INTERRUPTED", "app_shutdown") if boundary == "shutdown" else ("CANCELLED", "conversation_switched"))
        assert rows == [(A.value, *expected)]
    assert execution.conversation is env.binding.conversation and execution.fence is env.binding.fence
    assert len(env.provider.calls) == (1 if boundary in ("during_provider", "after_success") else 0)


def test_adapter_rejects_replacement_fence_target_and_store(live_store, qapp, tmp_path):
    env = binding_adapter(live_store)
    submission = ChatSubmission(1, "synthetic input", 0)
    for conversation, fence in ((Conversation(B, "character", ConversationState.LIVE), env.binding.fence),
                                (env.binding.conversation, ChatExecutionFence())):
        with pytest.raises(ValueError):
            env.adapter.prepare(env.request, submission, conversation, predecessor_resolved=True, fence=fence)
    other = ConversationStore(app_root=tmp_path / "other" / "PuellaPartner")
    other._app_root.parent.mkdir()
    assert other.start().result(5).ready
    try:
        other_env = setup(other)
        other_env.adapter.registry = env.registry
        with pytest.raises(ValueError):
            other_env.adapter.prepare_bound(env.binding, submission, predecessor_resolved=True)
    finally:
        other.close()
    env.owner.cancel(env.binding)
    with pytest.raises(PersistenceAdmissionClosed):
        env.adapter.prepare(env.request, submission, env.binding.conversation,
                            predecessor_resolved=True, fence=env.binding.fence)
    with pytest.raises(PersistenceAdmissionClosed):
        env.adapter.prepare_bound(env.binding, submission, predecessor_resolved=True)


def test_main_window_explicit_open_accept_bind_and_shutdown_load_barrier(qapp):
    env = environment()
    runner = ManualExecutionRunner()
    window = MainWindow(chat_service=NeverRunChatService(), thread_pool=runner,
                        activation_coordinator=env.coordinator, chat_activation=env.activation,
                        conversation_store=env.store)
    try:
        worker = submit(window, "synthetic legacy input")
        load = window.open_conversation(A, character_id="character")
        assert worker.is_stop_requested()
        env.store.complete()
        window._advance_conversation_binding()
        owner = window.conversation_binding
        binding = window.accept_conversation_request(owner.selection, request_id="product")
        assert binding.request.activation is env.activation
        assert window.chat_activation is env.activation  # same-character Conversation has no Session/TTS switch
        assert len(runner.workers) == 1  # binding neither saves nor dispatches
        late = window.open_conversation(B, character_id="character")
        assert binding.fence._revoked and load.state is L.READY
        window.close_admission()
        assert owner.observe().new_admission_closed and owner.observe().pending_loads == 1
        env.store.complete()
        window._advance_conversation_binding()
        assert owner.observe().settled and owner.selection is None and late.state is L.STALE
    finally:
        window._conversation_load_timer.stop()
        window.authorize_final_close()
        window.close()


def test_default_window_sending_remains_legacy(qapp, monkeypatch):
    from app.services.persistence_chat_execution import PersistenceChatExecutionAdapter
    from app.services.turn_persistence import TurnPersistenceOwner
    def forbidden(*args, **kwargs):
        raise AssertionError("default sending must not prepare persistence or load/create Conversations")
    monkeypatch.setattr(PersistenceChatExecutionAdapter, "prepare_bound", forbidden)
    monkeypatch.setattr(TurnPersistenceOwner, "prepare", forbidden)
    monkeypatch.setattr(ConversationStore, "read_conversation", forbidden)
    monkeypatch.setattr(ConversationStore, "create_conversation", forbidden)
    env = environment()
    runner = ManualExecutionRunner()
    window = MainWindow(chat_service=NeverRunChatService(), thread_pool=runner,
                        activation_coordinator=env.coordinator, chat_activation=env.activation)
    try:
        worker = submit(window, "synthetic input")
        assert window.conversation_binding is None and worker.context_snapshot is None
        assert worker.user_text == "synthetic input" and runner.workers == [worker]
        assert window._current_chat_record().ownership._conversation_binding is None
    finally:
        window.stop_all_chat_workers()
        window.authorize_final_close()
        window.close()


def test_appclose_waits_for_window_load_collection_before_quit(qapp):
    env = environment()
    window = MainWindow(chat_service=NeverRunChatService(), thread_pool=ManualExecutionRunner(),
                        activation_coordinator=env.coordinator, chat_activation=env.activation,
                        conversation_store=env.store)
    scheduler, app, order = ManualScheduler(), RecordingApplication(), []
    coordinator = AppCloseCoordinator(
        app, window, audio_player=FakeOwner("player", "accepts_new_playback", order),
        tts_service=FakeTtsService(order), schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later, parent=app)
    try:
        window.open_conversation(A, character_id="character")
        coordinator.request_close()
        scheduler.run_all()
        assert not window.chat_quiescent and app.quit_calls == 0
        assert "chat" in coordinator.blocking_owners
        env.store.complete()
        window._advance_conversation_binding()
        scheduler.run_all()
        assert window.chat_quiescent and app.quit_calls == 1
        assert coordinator.state is AppCloseState.QUIT_REQUESTED
        assert window.conversation_binding.selection is None
    finally:
        window._conversation_load_timer.stop()
        window.authorize_final_close()
        window.close()
