"""Live admission *conditions*, with no live issuer, credentials or client path.

The only executable admission below is a distinctly typed offline rehearsal.
It spends existing Fake slots, never real slots. Product readiness observations
are supplied by the existing owner, not recreated or inferred from the ledger.
"""

from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
import re
from time import monotonic, time
from typing import Protocol

from app.models.model_capacity import CAPACITY, CapacityClock
from app.smoke.authority import OfflineAuthority
from app.smoke.budget import RequestBudget
from app.smoke.responses_transport import (
    AcceptedResponsesRequest, PreparedResponsesTransport, ResponsesTransportError,
    TransportFailure, TrialTransportBinding,
)


def _reject():
    raise ResponsesTransportError(TransportFailure.CONFIGURATION)


def _utc(value):
    try:
        if type(value) is not str or not value.endswith("Z"):
            _reject()
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
        return parsed.timestamp()
    except (ValueError, OverflowError):
        _reject()


@dataclass(frozen=True, slots=True)
class CredentialSelection:
    """Nonsecret approved project and key-selection identity, never a key value."""
    project_id: str
    key_selection_id: str

    def __post_init__(self):
        if any(type(v) is not str or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", v) is None
               or v.startswith("sk-") for v in (self.project_id, self.key_selection_id)):
            _reject()


@dataclass(frozen=True, slots=True)
class LiveAdmissionContract:
    """Immutable proposed approval conditions. Constructing one grants nothing.

    No serialization/issuer for real authorizations exists. An eventual issuer
    must authenticate these fields and independently bind durable consumption.
    """
    authorization_id: str
    binding: TrialTransportBinding
    instructions_sha256: str
    credentials: CredentialSelection
    conditions_revision: str
    not_before: str
    expires_at: str
    request_format: str = field(init=False, default="text-only-responses")

    def __post_init__(self):
        if (type(self.binding) is not TrialTransportBinding
                or type(self.credentials) is not CredentialSelection
                or type(self.authorization_id) is not str
                or re.fullmatch(r"candidate:[0-9a-f]{32}", self.authorization_id) is None
                or type(self.instructions_sha256) is not str
                or re.fullmatch(r"[0-9a-f]{64}", self.instructions_sha256) is None
                or type(self.conditions_revision) is not str or not self.conditions_revision
                or not _utc(self.not_before) < _utc(self.expires_at)
                or _utc(self.expires_at) > _utc(self.binding.wire.capacity_expires_at)):
            _reject()
        self.binding.wire.__post_init__()


class AdmissionClock:
    """Reuse capacity clock's rollback/skew latch for the approval window too."""
    def __init__(self, wall=time, steady=monotonic):
        def observed_wall():
            self._now = wall()
            return self._now
        self.capacity = CapacityClock(wall=observed_wall, steady=steady)

    def validate(self, contract):
        self.capacity.validate(CAPACITY, model=contract.binding.wire.model)
        if not _utc(contract.not_before) <= self._now < _utc(contract.expires_at):
            raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED)


@dataclass(frozen=True, slots=True)
class AcceptedAdmissionRequest:
    contract: LiveAdmissionContract
    wire_request: AcceptedResponsesRequest = field(repr=False)

    def validate(self, clock):
        if (type(self.contract) is not LiveAdmissionContract
                or type(self.wire_request) is not AcceptedResponsesRequest
                or self.wire_request.binding != self.contract.binding
                or self.wire_request.snapshot.persona_sha256 != self.contract.instructions_sha256):
            _reject()
        self.contract.__post_init__()
        clock.validate(self.contract)
        self.wire_request.validate(clock.capacity)
        # Same frozen wire cap at acceptance, capacity evaluation and SDK send.
        # The stricter existing product reservation remains independently valid.
        wire = self.contract.binding.wire
        if self.wire_request.snapshot.used_units + CAPACITY.estimation_margin + wire.max_output_tokens > CAPACITY.context_window:
            _reject()

    @property
    def request_id(self):
        snapshot = self.wire_request.snapshot
        return sha256((snapshot.conversation_id.value + ":" + snapshot.turn_id.value).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class OfflineRehearsalAuthorization:
    """Test-only kind; never accepted as a real API authorization."""
    contract: LiveAdmissionContract
    kind: str = field(init=False, default="offline-admission-rehearsal-v1")
    real_api_authorized: bool = field(init=False, default=False)


@dataclass(frozen=True, slots=True)
class ProductAdmissionObservation:
    """Existing owner facts at entry; this value confers no product authority."""
    ready: bool
    initial_committed: bool
    recovery_clear: bool
    appclose_open: bool
    request_current: bool

    def validate(self):
        if any(v is not True for v in (self.ready, self.initial_committed, self.recovery_clear,
                                       self.appclose_open, self.request_current)):
            raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED)


@dataclass(frozen=True, slots=True)
class OfflineConsumptionEvidence:
    """Receipt of Fake consumption, never an executable grant or retry token."""
    request: AcceptedAdmissionRequest = field(repr=False)
    ledger_authorization_id: str
    slot: int
    quota_sha256: str
    real_api_authorized: bool = field(init=False, default=False)


class CredentialLease(Protocol):
    """Future client owner must release after client/stream close on every exit.

    Python/SDK copies cannot promise zeroization. No real implementation exists.
    Do not log this object or keep it in request/Store/Settings/ledger metadata.
    """
    def release(self) -> None: ...


class DummyCredentialLease:
    __slots__ = ("_value", "released")

    def __init__(self):
        self._value = "dummy-offline-only"
        self.released = False

    def __repr__(self):
        return "<DummyCredentialLease redacted>"

    def for_http_mock(self):
        if self.released:
            _reject()
        return self._value

    def release(self):
        self._value = None
        self.released = True


class DummyCredentialSource:
    """Fixed dummy only: no callback, env, file, credential manager or SDK IO."""
    def __init__(self, selection):
        if type(selection) is not CredentialSelection:
            _reject()
        self.selection = selection

    def acquire(self, evidence):
        if (type(evidence) is not OfflineConsumptionEvidence
                or evidence.real_api_authorized is not False
                or evidence.request.contract.credentials != self.selection):
            _reject()
        return DummyCredentialLease()


class OfflineAdmissionGate:
    """Inspect -> durable Fake spend -> dummy handoff. Never constructs clients.

    Repeat/return-loss/UNKNOWN uses RequestBudget's existing fail-closed rules.
    There is no path that accepts a real authorization or a real key source.
    """
    def __init__(self, authorization, budget, *, clock=None):
        if (type(authorization) is not OfflineRehearsalAuthorization
                or type(authorization.contract) is not LiveAdmissionContract
                or type(budget) is not RequestBudget):
            _reject()
        self.authorization = authorization
        self.budget = budget
        self.clock = clock if clock is not None else AdmissionClock()

    def inspect(self, request, observation, selection):
        auth = self.authorization
        # 1. Kind, conditions and window, before Store/ledger or secret access.
        if (type(auth) is not OfflineRehearsalAuthorization
                or auth.kind != "offline-admission-rehearsal-v1"
                or auth.real_api_authorized is not False
                or type(request) is not AcceptedAdmissionRequest or request.contract != auth.contract):
            _reject()
        auth.contract.__post_init__()
        self.clock.validate(auth.contract)
        # 2. Canonical filesystem + registered Store/Conversation/Character.
        p, bound = self.budget.paths, auth.contract.binding
        registered = OfflineAuthority(p).registration()
        if (str(p.root) != bound.root or p.identity != bound.trial_id
                or any(registered[k] != getattr(bound, k) for k in
                       ("store_id", "conversation_id", "character_id"))):
            _reject()
        # 3. Frozen wire/model/capacity and synthetic instructions.
        if (p.contract["model"] != bound.wire.model
                or p.contract["endpoint"] != bound.wire.endpoint
                or p.contract["max_output_tokens"] != bound.wire.max_output_tokens):
            _reject()
        request.validate(self.clock)
        # 4/5. Available durable generation and exact Turn duplication.
        rows = self.budget.inspect_trial()
        if len(rows) >= bound.max_requests or any(row[1] == request.request_id for row in rows):
            raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED)
        # 6. Product gates remain owned by Startup/Execution/Stop/AppClose.
        if type(observation) is not ProductAdmissionObservation:
            _reject()
        observation.validate()
        # 7. Nonsecret selection eligibility, before acquisition.
        if type(selection) is not CredentialSelection or selection != auth.contract.credentials:
            _reject()

    def consume(self, request, observation, selection):
        self.inspect(request, observation, selection)
        bound = request.contract.binding
        slot = self.budget.reserve_trial(request.request_id, bound.conversation_id, bound.store_id)
        # reserve_trial already verified both durable copies under serialization.
        # Additional read failure is also fail-closed; no refund/replay exists.
        raw = (self.budget.paths.quota / f"{slot:04}.json").read_bytes()
        request.validate(self.clock)  # Expiry while spending never reaches secrets.
        return OfflineConsumptionEvidence(request, "offline-fake:" + bound.trial_id,
                                          slot, sha256(raw).hexdigest())

    def acquire_dummy(self, request, observation, source):
        if type(source) is not DummyCredentialSource:
            _reject()
        evidence = self.consume(request, observation, source.selection)
        return evidence, source.acquire(evidence)

    def validate_consumed(self, evidence, observation, selection):
        """Read-only recheck before Mock entry; never an execution/retry permit."""
        if (type(evidence) is not OfflineConsumptionEvidence
                or evidence.real_api_authorized is not False
                or type(self.authorization) is not OfflineRehearsalAuthorization
                or self.authorization.real_api_authorized is not False
                or evidence.request.contract != self.authorization.contract):
            _reject()
        request = evidence.request
        request.validate(self.clock)
        bound = request.contract.binding
        if (evidence.ledger_authorization_id != "offline-fake:" + bound.trial_id
                or str(self.budget.paths.root) != bound.root
                or self.budget.paths.identity != bound.trial_id):
            _reject()
        rows = self.budget.inspect_trial()  # Includes registration + generation checks.
        exact = (evidence.slot, request.request_id, bound.conversation_id, bound.store_id)
        if exact not in rows:
            _reject()
        raw = (self.budget.paths.quota / f"{evidence.slot:04}.json").read_bytes()
        if sha256(raw).hexdigest() != evidence.quota_sha256:
            _reject()
        if type(observation) is not ProductAdmissionObservation:
            _reject()
        observation.validate()
        if type(selection) is not CredentialSelection or selection != request.contract.credentials:
            _reject()


class PreparedLiveAdmissionTransport(PreparedResponsesTransport):
    """Reviewable connection point, with inherited unconditional client denial.

    Neither a candidate contract nor rehearsal/Fake records unlock this class.
    Real issuer verification, owner observations, atomic spend, scoped secret
    handoff and real SDK construction require subsequent reviewed source work.
    """
    def __init__(self, contract, *, clock=None):
        if type(contract) is not LiveAdmissionContract:
            _reject()
        self._admission_contract = contract
        self.admission_clock = clock if clock is not None else AdmissionClock()
        super().__init__(contract.binding, capacity_clock=self.admission_clock.capacity)

    @property
    def contract(self):
        return self._admission_contract

    def check_real_authorization(self, authorization, credential_source=None):
        # Deliberately no accepted live grant type, bool switch or issuer.
        # Never call even a supplied credential callback or inspect key presence.
        raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED)

    def stream_snapshot_with_metrics(self, snapshot, **kwargs):
        accepted = AcceptedAdmissionRequest(self.contract, AcceptedResponsesRequest(self.transport_binding, snapshot))
        accepted.validate(self.admission_clock)
        return super().stream_snapshot_with_metrics(snapshot, **kwargs)
