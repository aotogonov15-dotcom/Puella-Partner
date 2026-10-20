"""Immutable product-activation ownership for chat/LLM requests."""

from __future__ import annotations

from dataclasses import dataclass, field
from contextlib import nullcontext
from threading import RLock
from typing import Callable

from app.models.character_activation import ActivationId, ExactActivationAdmission
from app.models.model_capacity import CAPACITY, ModelCapacity
from app.services.character_activation_coordinator import (
    ActivationAttempt,
    CharacterActivationCoordinator,
)


@dataclass(frozen=True, slots=True, eq=False)
class ActivationOwnedChatSubmission:
    """Pre-request submission authority captured before any history render."""

    submission_id: int
    user_text: str
    input_revision: int
    activation: ActivationAttempt = field(repr=False)
    activation_id: ActivationId = field(init=False)
    character_id: str = field(init=False)
    capacity: ModelCapacity = CAPACITY
    _accepted: bool = field(init=False, default=False, repr=False)

    @property
    def accepted(self):
        return self._accepted

    def __post_init__(self) -> None:
        if self.submission_id < 1:
            raise ValueError("chat submission_id must be positive")
        if not self.user_text.strip():
            raise ValueError("chat submission user_text must not be empty")
        if self.input_revision < 0:
            raise ValueError("chat submission input_revision must not be negative")
        object.__setattr__(self, "activation_id", self.activation.activation_id)
        object.__setattr__(self, "character_id", self.activation.plan.character_id)


@dataclass(frozen=True, slots=True, eq=False)
class ActivationOwnedChatRequest:
    """Exact request identity and the activation that permanently owns it."""

    request_id: str
    activation: ActivationAttempt = field(repr=False)
    capacity: ModelCapacity = CAPACITY
    activation_id: ActivationId = field(init=False)
    character_id: str = field(init=False)
    display_name: str = field(init=False)
    instructions: str = field(init=False, repr=False)
    admission: ExactActivationAdmission = field(init=False, repr=False)
    _owning_registry: ActivationOwnedChatRequestRegistry | None = field(
        init=False, default=None, repr=False
    )
    _conversation_binding: object | None = field(init=False, default=None, repr=False)
    _conversation_selection: object | None = field(init=False, default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.request_id.strip():
            raise ValueError("chat request_id must not be empty")
        object.__setattr__(self, "activation_id", self.activation.activation_id)
        object.__setattr__(self, "character_id", self.activation.plan.character_id)
        object.__setattr__(self, "display_name", self.activation.plan.display_name)
        object.__setattr__(self, "instructions", self.activation.plan.instructions)
        object.__setattr__(self, "admission", self.activation.admission)

    def conversation_speech_current(self) -> bool:
        """A bound Conversation fence can revoke, never grant Speech authority."""
        binding = self._conversation_binding
        if binding is None:
            return self._conversation_selection is None
        # Pure monotonic veto, also used under downstream Speech/TTS gates.
        # Do not introduce a reverse gate -> Conversation lock edge here.
        # The final Speech begin commit holds fence -> registry -> G -> A.
        return (binding.request is self and binding.selection is self._conversation_selection
                and not binding.fence._revoked)


class ActivationOwnedChatRequestRegistry:
    """Correlate live chat requests with exact C-C1 activation authority."""

    def __init__(self, coordinator: CharacterActivationCoordinator) -> None:
        self._coordinator = coordinator
        self._requests: dict[str, ActivationOwnedChatRequest] = {}
        self._lock = RLock()

    def can_accept(self, activation: ActivationAttempt | None) -> bool:
        """Return whether new work may be accepted for this exact activation."""

        return activation is not None and self._coordinator.can_start_work(activation)

    def accept(
        self,
        activation: ActivationAttempt,
        *,
        request_id: str,
        conversation_selection: object | None = None,
    ) -> ActivationOwnedChatRequest | None:
        """Capture immutable activation ownership at request acceptance time."""

        # Callback-capable coordinator observation precedes the pure R/A
        # commit. Product selection/fence owners acquire R after their lock.
        if not self.can_accept(activation):
            return None
        with self._lock, activation.admission._scoped_start_guard(activation.activation_id) as admitted:
            if not admitted:
                return None
            if request_id in self._requests:
                raise ValueError("chat request_id is already live")
            request = ActivationOwnedChatRequest(request_id, activation)
            object.__setattr__(request, "_owning_registry", self)
            object.__setattr__(request, "_conversation_selection", conversation_selection)
            self._requests[request_id] = request
            return request

    def is_authoritative(self, request: ActivationOwnedChatRequest) -> bool:
        """Validate exact request registration and its captured activation."""

        if not self._coordinator.can_start_work(request.activation):
            return False
        with self._lock:
            return self._is_authoritative_locked(request)

    def _is_authoritative_locked(self, request: ActivationOwnedChatRequest) -> bool:
        # Pure identity inspection. Final Speech commit calls this under R;
        # coordinator callbacks must have run before R/G/A protection.
        return (
            request._owning_registry is self
            and request.activation_id == request.activation.activation_id
            and request.character_id == request.activation.plan.character_id
            and request.admission is request.activation.admission
            and self._requests.get(request.request_id) is request
        )

    def commit_if_authoritative(
        self,
        request: ActivationOwnedChatRequest,
        prepare: Callable[[], bool],
        commit: Callable[[], bool],
        expected_readiness_revision: int | None = None,
    ) -> bool:
        """Serialize a Speech start commit with exact Chat release.

        ``prepare`` may re-enter application code. The registry check follows
        it. ``commit`` must only perform pure local state changes and must not
        invoke external callbacks.
        """

        if not prepare():
            return False
        if not self._coordinator.can_start_work(request.activation):
            return False
        binding = request._conversation_binding
        with (binding.fence._lock if binding is not None else nullcontext()), self._lock:
            if not self._is_authoritative_locked(request):
                return False
            if not request.conversation_speech_current():
                return False
            gate = getattr(self._coordinator, "speech_start_gate", None)
            if gate is None:
                # Isolated Speech fixtures without a product coordinator.
                with request.admission._scoped_start_guard(
                    request.activation_id
                ) as open_admission:
                    return bool(
                        open_admission
                        and not request.activation.voice_authority._closed
                        and request.conversation_speech_current()
                        and commit()
                    )
            with gate.lock:
                with request.admission._scoped_start_guard(
                    request.activation_id
                ) as open_admission:
                    if not open_admission or not request.conversation_speech_current() or not gate.allows_start_locked(
                        request.activation, expected_readiness_revision
                    ):
                        return False
                    return commit()

    def release(self, request: ActivationOwnedChatRequest) -> bool:
        """Release only the exact request's local ownership record."""

        with self._lock:
            if self._requests.get(request.request_id) is not request:
                return False
            del self._requests[request.request_id]
            return True

    def requests_for_activation(
        self,
        activation_id: ActivationId,
    ) -> tuple[ActivationOwnedChatRequest, ...]:
        """Return a stable snapshot of requests owned by one activation."""

        with self._lock:
            return tuple(
                request
                for request in self._requests.values()
                if request.activation_id == activation_id
            )
