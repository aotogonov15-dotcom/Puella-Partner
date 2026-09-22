"""Immutable product-activation ownership for chat/LLM requests."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.models.character_activation import ActivationId, ExactActivationAdmission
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
    activation_id: ActivationId = field(init=False)
    character_id: str = field(init=False)
    display_name: str = field(init=False)
    instructions: str = field(init=False, repr=False)
    admission: ExactActivationAdmission = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.request_id.strip():
            raise ValueError("chat request_id must not be empty")
        object.__setattr__(self, "activation_id", self.activation.activation_id)
        object.__setattr__(self, "character_id", self.activation.plan.character_id)
        object.__setattr__(self, "display_name", self.activation.plan.display_name)
        object.__setattr__(self, "instructions", self.activation.plan.instructions)
        object.__setattr__(self, "admission", self.activation.admission)


class ActivationOwnedChatRequestRegistry:
    """Correlate live chat requests with exact C-C1 activation authority."""

    def __init__(self, coordinator: CharacterActivationCoordinator) -> None:
        self._coordinator = coordinator
        self._requests: dict[str, ActivationOwnedChatRequest] = {}

    def can_accept(self, activation: ActivationAttempt | None) -> bool:
        """Return whether new work may be accepted for this exact activation."""

        return activation is not None and self._coordinator.can_start_work(activation)

    def accept(
        self,
        activation: ActivationAttempt,
        *,
        request_id: str,
    ) -> ActivationOwnedChatRequest | None:
        """Capture immutable activation ownership at request acceptance time."""

        if not self.can_accept(activation):
            return None
        if request_id in self._requests:
            raise ValueError("chat request_id is already live")
        request = ActivationOwnedChatRequest(request_id, activation)
        self._requests[request_id] = request
        return request

    def is_authoritative(self, request: ActivationOwnedChatRequest) -> bool:
        """Validate exact request registration and its captured activation."""

        return (
            self._requests.get(request.request_id) is request
            and request.activation_id == request.activation.activation_id
            and request.character_id == request.activation.plan.character_id
            and self._coordinator.can_start_work(request.activation)
        )

    def release(self, request: ActivationOwnedChatRequest) -> bool:
        """Release only the exact request's local ownership record."""

        if self._requests.get(request.request_id) is not request:
            return False
        del self._requests[request.request_id]
        return True

    def requests_for_activation(
        self,
        activation_id: ActivationId,
    ) -> tuple[ActivationOwnedChatRequest, ...]:
        """Return a stable snapshot of requests owned by one activation."""

        return tuple(
            request
            for request in self._requests.values()
            if request.activation_id == activation_id
        )
