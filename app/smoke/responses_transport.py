"""Bounded Responses wire preparation. Real authorization is deliberately absent.

Bindings below are requirements, never credentials or grants. No client/factory,
endpoint override, environment flag or authorization issuer is exposed. Offline
tests override the client boundary in test code with an HTTP Mock only.
"""

from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from math import isfinite
import re

from app.models.chat_context_v2 import ChatContextSnapshotV2
from app.models.model_capacity import CAPACITY, CAPACITY_CLOCK, CapacityReason
from app.services.openai_chat_service import (
    OpenAIChatService, OpenAIChatServiceCancelled, OpenAIChatServiceError,
)


ENDPOINT = "https://api.openai.com/v1/responses"


class TransportFailure(str, Enum):
    NOT_AUTHORIZED = "real_api_not_authorized"
    CONFIGURATION = "wire_configuration_mismatch"
    TIMEOUT = "timeout"
    AUTHENTICATION = "authentication_rejected"
    CAPACITY = "provider_capacity_rejected"
    CONNECTION = "connection_failed"
    PROVIDER = "provider_failed"


class ResponsesTransportError(OpenAIChatServiceError):
    def __init__(self, reason, *, timing=None):
        self.reason = reason
        super().__init__(reason.value, timing=timing,
                         capacity_reason=CapacityReason.PROVIDER if reason is TransportFailure.CAPACITY else None)


@dataclass(frozen=True, slots=True)
class ResponsesWirePlan:
    # No default wire cap or timeout: a future approval must supply both.
    max_output_tokens: int
    timeout_seconds: float
    model: str = CAPACITY.model
    endpoint: str = ENDPOINT
    capacity_revision: str = CAPACITY.revision
    capacity_expires_at: str = CAPACITY.expires_at
    reasoning_effort: str = "minimal"
    truncation: str = "disabled"
    store: bool = False
    sdk_retry: int = 0

    def __post_init__(self):
        if (self.model != CAPACITY.model or self.endpoint != ENDPOINT
                or self.capacity_revision != CAPACITY.revision
                or self.capacity_expires_at != CAPACITY.expires_at
                or self.reasoning_effort != "minimal" or self.truncation != "disabled"
                or self.store is not False or type(self.sdk_retry) is not int or self.sdk_retry != 0
                or type(self.max_output_tokens) is not int
                or not 16 <= self.max_output_tokens <= CAPACITY.output_reservation
                or type(self.timeout_seconds) not in (int, float)
                or not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0):
            raise ResponsesTransportError(TransportFailure.CONFIGURATION)

    def validate(self, clock=CAPACITY_CLOCK):
        self.__post_init__()
        clock.validate(CAPACITY, model=self.model)

    def sdk_options(self):
        """Credential-free constructor arguments, not a client or permission."""
        self.__post_init__()
        return dict(base_url="https://api.openai.com/v1/", max_retries=0,
                    timeout=self.timeout_seconds)

    def http_options(self):
        self.__post_init__()
        return dict(trust_env=False, follow_redirects=False, timeout=self.timeout_seconds)


@dataclass(frozen=True, slots=True)
class TrialTransportBinding:
    """Conditions a separate future real authority must authenticate and fix.

    Constructing/copying this value confers no permission. The offline authority
    cannot issue a real grant. No real authority storage format is introduced.
    """
    trial_id: str
    root: str
    store_id: str
    character_id: str
    conversation_id: str
    wire: ResponsesWirePlan
    max_requests: int = 3

    def __post_init__(self):
        if (type(self.trial_id) is not str or re.fullmatch("[0-9a-f]{32}", self.trial_id) is None
                or any(type(v) is not str or not v for v in
                       (self.root, self.store_id, self.character_id, self.conversation_id))
                or type(self.wire) is not ResponsesWirePlan
                or type(self.max_requests) is not int or self.max_requests not in (1, 3)):
            raise ResponsesTransportError(TransportFailure.CONFIGURATION)


@dataclass(frozen=True, slots=True)
class AcceptedResponsesRequest:
    binding: TrialTransportBinding
    snapshot: ChatContextSnapshotV2 = field(repr=False)

    def validate(self, clock=CAPACITY_CLOCK):
        if (type(self.binding) is not TrialTransportBinding
                or type(self.snapshot) is not ChatContextSnapshotV2
                or self.snapshot.character_id != self.binding.character_id
                or self.snapshot.conversation_id.value != self.binding.conversation_id):
            raise ResponsesTransportError(TransportFailure.CONFIGURATION)
        self.binding.wire.validate(clock)
        CAPACITY.check_cost(self.snapshot.used_units)

    def create_kwargs(self, clock=CAPACITY_CLOCK):
        self.validate(clock)
        snapshot, wire = self.snapshot, self.binding.wire
        messages = []
        for pair in snapshot.historical_pairs:
            messages.extend(({"role": "user", "content": pair.user_text},
                             {"role": "assistant", "content": pair.assistant_text}))
        messages.append({"role": "user", "content": snapshot.current_user_text})
        return dict(model=wire.model, instructions=snapshot.instructions, input=messages,
                    reasoning={"effort": wire.reasoning_effort}, truncation=wire.truncation,
                    max_output_tokens=wire.max_output_tokens, store=False)


class PreparedResponsesTransport(OpenAIChatService):
    """Prepared wire adapter with a permanently closed real-client boundary.

    Future work must implement/review real authorization AND credential handoff
    before replacing either denial. Fake ledger receipts are not accepted here.
    This class creates no thread, callback owner, socket or SDK client.
    """
    def __init__(self, binding, *, capacity_clock=CAPACITY_CLOCK):
        if type(binding) is not TrialTransportBinding:
            raise ResponsesTransportError(TransportFailure.CONFIGURATION)
        binding.wire.validate(capacity_clock)
        self._transport_binding = binding
        self._wire_request = ContextVar("bounded_responses_request", default=None)
        super().__init__(model_name=binding.wire.model, reasoning_effort="minimal", store=False,
                         max_output_tokens=CAPACITY.output_reservation,
                         timeout=binding.wire.timeout_seconds, capacity_clock=capacity_clock)

    @property
    def transport_binding(self):
        return self._transport_binding

    def _acquire_client(self):
        # Even assigning a real _client cannot bypass the missing authority.
        raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED)

    def validate_provider_admission(self):
        # Content preflight confers no real authority. The existing exact
        # snapshot/attempt/lease/source gates still guard actual client entry.
        pass

    def validate_product_configuration(self):
        # This transport's existing _acquire_client boundary owns authorization.
        pass

    def _create_client(self):
        raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED)

    def stream_snapshot_with_metrics(self, snapshot, **kwargs):
        accepted = AcceptedResponsesRequest(self._transport_binding, snapshot)
        accepted.validate(self.capacity_clock)
        token = self._wire_request.set(accepted)
        try:
            return super().stream_snapshot_with_metrics(snapshot, **kwargs)
        finally:
            self._wire_request.reset(token)

    def _build_snapshot_create_kwargs(self, snapshot):
        accepted = self._wire_request.get()
        if accepted is None or accepted.snapshot is not snapshot:
            raise ResponsesTransportError(TransportFailure.CONFIGURATION)
        self.validate_capacity()
        return accepted.create_kwargs(self.capacity_clock)

    def _build_response_create_kwargs(self, *args):
        raise ResponsesTransportError(TransportFailure.CONFIGURATION)

    def _stream_with_metrics(self, *args, **kwargs):
        try:
            return super()._stream_with_metrics(*args, **kwargs)
        except OpenAIChatServiceCancelled as error:
            # A transport failure racing Stop/AppClose can carry an SDK cause.
            # Preserve cancellation/timing without exposing that message chain.
            raise OpenAIChatServiceCancelled(timing=error.timing) from None
        except ResponsesTransportError:
            raise
        except OpenAIChatServiceError as error:
            # SDK failures are translated without retaining provider messages,
            # request bodies or credentials in a user-facing exception chain.
            cause = error.__cause__
            if cause is None:
                raise
            from openai import (APIConnectionError, APITimeoutError,
                                AuthenticationError, PermissionDeniedError)
            if isinstance(cause, (APITimeoutError, TimeoutError)):
                reason = TransportFailure.TIMEOUT
            elif isinstance(cause, (AuthenticationError, PermissionDeniedError, PermissionError)):
                reason = TransportFailure.AUTHENTICATION
            elif error.capacity_reason is CapacityReason.PROVIDER:
                reason = TransportFailure.CAPACITY
            elif isinstance(cause, APIConnectionError):
                reason = TransportFailure.CONNECTION
            else:
                reason = TransportFailure.PROVIDER
            raise ResponsesTransportError(reason, timing=error.timing) from None
