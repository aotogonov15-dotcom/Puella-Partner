"""製品の明示 open と accepted exact request の保存先 binding。

SQL/create/provider/retry/Session/TTS は所有しない。load は通知 payload から
取り込まず、自身が捕捉した exact storage Future を advance() で回収する。
lock order: selection owner → fence → registry → storage → exact admission。
adapter はこの owner lock を provider-entry 内で取得せず、捕捉した fence を使う。
"""

from __future__ import annotations

from concurrent.futures import Future
from dataclasses import dataclass, field
from enum import Enum
from threading import RLock

from app.models.conversation import Conversation, ConversationId, ConversationState
from app.models.conversation_binding import ConversationRead
from app.models.persistence import StopCause
from app.services.activation_owned_chat import ActivationOwnedChatRequest, ActivationOwnedChatRequestRegistry
from app.services.conversation_store import ConversationReadSubmission, ConversationStore
from app.services.persistence_chat_execution import ChatExecutionFence


class ConversationLoadState(str, Enum):
    LOADING = "loading"
    READY = "ready"
    ABSENT = "absent"
    DELETED = "deleted"
    OWNER_MISMATCH = "owner_mismatch"
    FAILED = "failed"
    STALE = "stale"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True, eq=False)
class ConversationLoad:
    """Canonical operation handle; only its owner mutates private progress."""
    conversation_id: ConversationId
    character_id: str
    generation: int
    _owner: ConversationBindingOwner = field(repr=False)
    _submission: ConversationReadSubmission | None = field(default=None, repr=False)
    _state: ConversationLoadState = field(default=ConversationLoadState.LOADING, repr=False)

    @property
    def state(self) -> ConversationLoadState:
        return self._state


@dataclass(frozen=True, slots=True, eq=False)
class ConversationSelection:
    """Verified read target, inert until an exact live request is bound."""
    conversation: Conversation
    store_id: str
    owner_session_id: str
    read_id: str
    revision: int
    generation: int
    _owner: ConversationBindingOwner = field(repr=False)


@dataclass(frozen=True, slots=True, eq=False)
class ConversationRequestBinding:
    """Immutable saving target; revocation never changes historical identity."""
    request: ActivationOwnedChatRequest = field(repr=False)
    selection: ConversationSelection
    fence: ChatExecutionFence = field(repr=False)
    store: ConversationStore = field(repr=False)
    registry: ActivationOwnedChatRequestRegistry = field(repr=False)

    @property
    def conversation(self) -> Conversation:
        return self.selection.conversation

    @property
    def store_id(self) -> str:
        return self.selection.store_id

    @property
    def owner_session_id(self) -> str:
        return self.selection.owner_session_id


@dataclass(frozen=True, slots=True)
class ConversationBindingObservation:
    new_admission_closed: bool
    pending_loads: int
    live_bindings: int
    obligation_generation: int

    @property
    def settled(self) -> bool:
        # Storage physical return and adapter/request retirement are separate.
        return self.new_admission_closed and not self.pending_loads and not self.live_bindings


@dataclass(frozen=True, slots=True)
class BindingNavigationState:
    generation: int
    load: ConversationLoad | None = field(repr=False)
    selection: ConversationSelection | None = field(repr=False)
    shutdown: bool


class ConversationBindingOwner:
    def __init__(self, store: ConversationStore, registry: ActivationOwnedChatRequestRegistry) -> None:
        self._store, self._registry = store, registry
        self._lock = RLock()
        self._generation = 0
        self._obligation_generation = 0
        self._shutdown = False
        self._load: ConversationLoad | None = None
        self._selection: ConversationSelection | None = None
        self._pending: set[ConversationLoad] = set()
        self._active: set[ConversationRequestBinding] = set()

    @property
    def store(self) -> ConversationStore:
        return self._store

    @property
    def registry(self) -> ActivationOwnedChatRequestRegistry:
        return self._registry

    @property
    def navigation_identity(self) -> BindingNavigationState:
        """Read-only current load/selection generation; never execution authority."""
        with self._lock:
            return BindingNavigationState(self._generation, self._load, self._selection, self._shutdown)

    @property
    def selection(self) -> ConversationSelection | None:
        with self._lock:
            selection = self._selection
            if selection is not None:
                with self.store.conversation_binding_guard(selection.store_id, selection.owner_session_id, existing=True) as ready:
                    if not ready:
                        return None
            return selection

    def _navigation_matches_locked(self, expected):
        return (type(expected) is BindingNavigationState and type(expected.generation) is int
                and expected.generation == self._generation and expected.load is self._load
                and expected.selection is self._selection and expected.shutdown is self._shutdown)

    def _invalidate_locked(self, cause: StopCause = StopCause.CONVERSATION_SWITCHED) -> None:
        if type(cause) is not StopCause:
            raise TypeError("selection stop cause must be typed")
        self._generation += 1
        self._obligation_generation += 1
        self._selection = None
        if self._load is not None and self._load._state is ConversationLoadState.LOADING:
            object.__setattr__(self._load, "_state", ConversationLoadState.STALE)
        for binding in self._active:
            binding.fence.revoke(cause=cause, shutdown=self._shutdown)
        self._active.clear()

    def open(self, conversation_id: ConversationId, *, character_id: str,
             expected: BindingNavigationState | None = None) -> ConversationLoad:
        """Explicit open only; create receipts are never a selection shortcut."""
        if type(conversation_id) is not ConversationId or not isinstance(character_id, str) or not character_id:
            raise ValueError("exact ConversationId and nonempty CharacterId required")
        with self._lock:
            if expected is not None and not self._navigation_matches_locked(expected):
                raise ValueError("Conversation binding changed before open commit")
            if self._shutdown:
                raise ValueError("Conversation binding admission is closed")
            self._invalidate_locked()
            load = ConversationLoad(conversation_id, character_id, self._generation, self)
            self._load = load
            self._pending.add(load)
            try:
                object.__setattr__(load, "_submission", self.store.read_conversation(conversation_id))
            except Exception:
                # A read has no business mutation/receipt obligation. Any job
                # accepted before return loss still belongs to storage's barrier.
                object.__setattr__(load, "_state", ConversationLoadState.FAILED)
                self._pending.remove(load)
                raise
            return load

    def advance(self) -> None:
        """Nonblocking collection; stale/duplicate notifications cannot project."""
        with self._lock:
            for binding in tuple(self._active):
                with binding.fence._lock, self.registry._lock:
                    if not self.registry._is_authoritative_locked(binding.request):
                        binding.fence.revoke(cause=StopCause.ACTIVATION_REVOKED)
                        self._active.remove(binding)
                        self._obligation_generation += 1
            for load in tuple(self._pending):
                submission = load._submission
                if submission is None or not Future.done(submission.future):
                    continue
                try:
                    result = Future.result(submission.future)
                    valid = self._valid_read(load, submission, result)
                except Exception:
                    valid = False
                    result = None
                self._pending.remove(load)
                self._obligation_generation += 1
                object.__setattr__(load, "_submission", None)
                if (self._shutdown or self._load is not load or load.generation != self._generation
                        or load._state is not ConversationLoadState.LOADING):
                    continue  # receipt collection is independent of presentation
                if not valid:
                    object.__setattr__(load, "_state", ConversationLoadState.FAILED)
                    continue
                with self.store.conversation_binding_guard(result.store_id, result.owner_session_id) as ready:
                    if not ready:
                        object.__setattr__(load, "_state", ConversationLoadState.FAILED)
                    elif result.conversation is None:
                        object.__setattr__(load, "_state", ConversationLoadState.ABSENT)
                    elif result.conversation.state is ConversationState.DELETED:
                        object.__setattr__(load, "_state", ConversationLoadState.DELETED)
                    elif result.conversation.character_id != load.character_id:
                        object.__setattr__(load, "_state", ConversationLoadState.OWNER_MISMATCH)
                    else:
                        self._selection = ConversationSelection(
                            result.conversation, result.store_id, result.owner_session_id,
                            result.read_id, result.revision, load.generation, self)
                        object.__setattr__(load, "_state", ConversationLoadState.READY)

    @staticmethod
    def _valid_read(load, submission, result) -> bool:
        return (type(submission) is ConversationReadSubmission and type(result) is ConversationRead
                and all(type(value) is str and len(value) == 32
                        and all(character in "0123456789abcdef" for character in value)
                        for value in (result.store_id, result.owner_session_id, result.read_id))
                and result.store_id == submission.store_id
                and result.owner_session_id == submission.owner_session_id
                and result.read_id == submission.read_id
                and result.conversation_id == submission.conversation_id == load.conversation_id
                and ((result.conversation is None and result.revision is None)
                     or (type(result.conversation) is Conversation
                         and result.conversation.conversation_id == load.conversation_id
                         and type(result.revision) is int and 0 < result.revision <= 2**63 - 1)))

    def bind(self, request: ActivationOwnedChatRequest,
             selection: ConversationSelection) -> ConversationRequestBinding:
        """One binding per exact accepted request, including across owner lifetimes."""
        if (type(request) is not ActivationOwnedChatRequest or type(selection) is not ConversationSelection
                or request._conversation_selection is not selection):
            raise ValueError("exact accepted request and selection required")
        # Coordinator observations may reenter open/cancel/shutdown. Revalidate
        # the exact captured selection after that callback-capable boundary.
        if not self.registry.is_authoritative(request):
            raise ValueError("request is not authoritative")
        with self._lock:
            previous = request._conversation_binding
            if previous is not None:
                if (type(previous) is not ConversationRequestBinding or previous.selection is not selection
                        or not self._current_locked(previous)):
                    raise ValueError("request cannot be rebound")
                return previous
            with self.registry._lock:
                with self.store.conversation_binding_guard(selection.store_id, selection.owner_session_id) as ready:
                    with request.admission._scoped_start_guard(request.activation_id) as admitted:
                        if (not ready or not admitted or not self._selected_locked(selection)
                                or selection.conversation.character_id != request.character_id
                                or not self.registry._is_authoritative_locked(request)):
                            raise ValueError("READY/LIVE/exact request binding required")
                        binding = ConversationRequestBinding(request, selection,
                                                             ChatExecutionFence(coordination_lock=self._lock),
                                                             self.store, self.registry)
                        self._active.add(binding)
                        self._obligation_generation += 1
                        object.__setattr__(request, "_conversation_binding", binding)
                        return binding

    def _selected_locked(self, selection) -> bool:
        return (not self._shutdown and self._selection is selection and selection._owner is self
                and selection.generation == self._generation
                and selection.conversation.state is ConversationState.LIVE)

    def _current_locked(self, binding) -> bool:
        with binding.fence._lock, self.registry._lock:
            with self.store.conversation_binding_guard(binding.store_id, binding.owner_session_id, existing=True) as ready:
                with binding.request.admission._scoped_start_guard(binding.request.activation_id) as admitted:
                    return (ready and admitted and self._selected_locked(binding.selection)
                            and binding.store is self.store and binding.registry is self.registry
                            and binding.request._conversation_binding is binding
                            and binding in self._active and not binding.fence._revoked
                            and self.registry._is_authoritative_locked(binding.request))

    def is_current(self, binding: ConversationRequestBinding) -> bool:
        if type(binding) is not ConversationRequestBinding or binding.selection._owner is not self:
            return False
        if not self.registry.is_authoritative(binding.request):
            return False
        with self._lock:
            return self._current_locked(binding)

    def cancel(self, binding: ConversationRequestBinding) -> None:
        with self._lock:
            if (type(binding) is not ConversationRequestBinding or binding.selection._owner is not self
                    or binding.request._conversation_binding is not binding):
                raise ValueError("not the exact owned binding")
            binding.fence.revoke(cause=StopCause.USER_CANCELLED)
            if binding in self._active:
                self._obligation_generation += 1
            self._active.discard(binding)

    def cancel_load(self, load: ConversationLoad) -> None:
        with self._lock:
            if load._owner is not self:
                raise ValueError("not the exact load")
            if self._load is load and load._state is ConversationLoadState.LOADING:
                self._invalidate_locked()
                object.__setattr__(load, "_state", ConversationLoadState.CANCELLED)
            # Never cancel/drop an accepted storage Future or infer its return.

    def clear(self, cause: StopCause = StopCause.CHARACTER_SWITCHED, *,
              expected: BindingNavigationState | None = None) -> BindingNavigationState:
        with self._lock:
            if expected is not None and not self._navigation_matches_locked(expected):
                raise ValueError("Conversation binding changed before clear commit")
            self._invalidate_locked(cause)
            self._load = None
            return self.navigation_identity  # own invalidation, before caller callbacks

    def begin_shutdown(self) -> None:
        with self._lock:
            if not self._shutdown:
                self._shutdown = True
                self._invalidate_locked()

    def observe(self) -> ConversationBindingObservation:
        with self._lock:
            return ConversationBindingObservation(self._shutdown, len(self._pending),
                                                  len(self._active), self._obligation_generation)
