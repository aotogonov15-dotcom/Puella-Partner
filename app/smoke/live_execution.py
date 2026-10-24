"""Sealed live execution preparation, exercised only with offline grants/HTTP Mock.

The two real permission functions are source seals, not configuration switches.
Their source operation policy and complete pin remain empty until separately
approved activation. Existing Registry/grant/owner checks remain mandatory.
No CLI live flag or new execution owner lives here.
"""

from contextvars import ContextVar
from contextlib import contextmanager, nullcontext, ExitStack
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from threading import Lock
from time import monotonic
from typing import Protocol

from app.services.openai_chat_service import OpenAIChatServiceCancelled, OpenAIChatServiceError

from app.smoke.authority import AUTHORITY_ROOT, KIND, OfflineAuthority, identity
from app.smoke.budget import RequestBudget
from app.smoke.live_admission import (
    AcceptedAdmissionRequest, AdmissionClock, CredentialSelection,
    DummyCredentialSource, LiveAdmissionContract, OfflineConsumptionEvidence,
    PreparedLiveAdmissionTransport, ProductAdmissionObservation,
    _utc,
)
from app.smoke.responses_transport import (
    ResponsesTransportError, TransportFailure, ResponsesWirePlan, TrialTransportBinding,
)
from app.smoke.trial import TrialPaths
from app.smoke.windows_user_paths import windows_user_directories


REAL_LEDGER_KIND = "puella-sealed-real-trial-v1"
_SCOPED_CALLER = ContextVar("scoped_real_caller", default=None)  # Cursor, never an owner.


def _deny():
    raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED)


def _require_real_issuance(operation="issue"):
    if type(operation) is not str or operation not in ("initialize", "issue"):
        _deny()
    from app.smoke.scoped_activation import require_scoped_operation
    return require_scoped_operation(operation)


def _require_real_entry(operation="resume"):
    if type(operation) is not str:
        _deny()
    if operation == "credential":
        from app.smoke.scoped_activation import _APPROVED_OPERATIONS
        if type(_APPROVED_OPERATIONS) is not frozenset:
            _deny()
        operation = "initialize" if "initialize" in _APPROVED_OPERATIONS else "resume"
    if operation not in ("initialize", "resume"):
        _deny()
    from app.smoke.scoped_activation import require_scoped_operation
    return require_scoped_operation(operation)


class PreparedRealAuthority(OfflineAuthority):
    """Same registry/locks/publication, separate inert real-preparation domain.

    Registration itself still has real_api_authorized=False. Only a separately
    issued real grant could activate these slots, and issuance is sealed.
    The offline authority can neither read nor issue this record kind.
    """
    kind = REAL_LEDGER_KIND

    def _create_directory(self):
        self.paths._create_private_directory(self.directory)

    def begin(self):
        _require_real_issuance("initialize")
        from app.smoke.scoped_activation import require_scoped_paths
        require_scoped_paths(self.paths)
        return super().begin()

    def reserve(self, *args):
        _require_real_entry()
        from app.smoke.scoped_activation import require_scoped_paths
        require_scoped_paths(self.paths)
        return super().reserve(*args)

    def bind_execution(self, record, registry):
        _require_real_issuance()
        from app.smoke.scoped_activation import require_scoped_paths
        require_scoped_paths(self.paths)
        return super().bind_execution(record, registry)


class PreparedRealTrialPaths(TrialPaths):
    """Scoped source composition only; initialize is sealed before any writes."""
    @contextmanager
    def _initialization_directories(self):
        _require_real_issuance("initialize")
        from app.smoke.scoped_activation import require_scoped_paths
        from app.services.emergency_files import WindowsPrivacy
        scope = require_scoped_paths(self)
        if getattr(self, "_private_creation", None) is not None or self.root.exists():
            _deny()
        privacy = WindowsPrivacy(strict_release=True)
        if privacy.sid != scope.windows_user_identity:
            _deny()
        try:
            with ExitStack() as stack:
                self._private_creation = privacy, stack
                yield
        finally:
            self._private_creation = None

    def _create_private_directory(self, path):
        _require_real_issuance("initialize")
        from app.smoke.paths import check_path, _canonical_directory
        custody = getattr(self, "_private_creation", None)
        if custody is None or path not in (self.root, self.authority().directory):
            _deny()
        check_path(path)
        if _canonical_directory(path) != path:
            _deny()
        privacy, stack = custody
        stack.enter_context(privacy.fresh_directory(path))

    def _create_root(self):
        self._create_private_directory(self.root)

    def _protected_user_directories(self):
        # Worker/cache environment may already be isolated. Always protect the
        # OS user directories, never those cache aliases or a CLI/env override.
        return windows_user_directories()

    def __init__(self, *args, scope=None, **kwargs):
        if scope is not None:
            kwargs.setdefault("max_requests", scope.max_requests)
        super().__init__(*args, **kwargs)
        self.scope = scope
        self.contract.update(authorization_id="real-prepared:" + self.identity,
                             transport="sealed-real-responses-v1")
        if scope is not None:
            from app.smoke.scoped_activation import ScopedTrialConditions
            if (type(scope) is not ScopedTrialConditions or scope.trial_id != self.identity
                    or scope.root != str(self.root) or scope.wire.model != self.contract["model"]
                    or scope.wire.max_output_tokens != self.contract["max_output_tokens"]
                    or scope.max_requests != self.contract["max_requests"]):
                _deny()
            self.contract["scoped_conditions"] = asdict(scope)

    def authority(self):
        return PreparedRealAuthority(self)


@dataclass(frozen=True, slots=True)
class LedgerIdentity:
    directory: str
    registry_identity: tuple
    directory_identity: tuple
    external_budget_identity: tuple
    root_budget_identity: tuple
    registration_sha256: str
    genesis_sha256: str

    @classmethod
    def capture(cls, authority):
        return cls(str(authority.directory), tuple(identity(AUTHORITY_ROOT / "registry.sqlite3")),
                   tuple(identity(authority.directory)), tuple(identity(authority.external.budget)),
                   tuple(identity(authority.paths.budget)),
                   sha256(authority.registered.read_bytes()).hexdigest(),
                   sha256((authority.external.quota / "0000.json").read_bytes()).hexdigest())


@dataclass(frozen=True, slots=True)
class OfflineExecutionAuthorization:
    contract: LiveAdmissionContract
    ledger: LedgerIdentity
    issued_at: str | None = None
    kind: str = field(init=False, default="offline-execution-rehearsal-v1")
    real_api_authorized: bool = field(init=False, default=False)


@dataclass(frozen=True, slots=True)
class RealExecutionAuthorization:
    """Data alone is no authority: sealed verification + durable record required."""
    contract: LiveAdmissionContract
    ledger: LedgerIdentity
    issued_at: str | None = None
    kind: str = field(init=False, default="real-execution-grant-v1")
    real_api_authorized: bool = field(init=False, default=True)


class ExecutionIssuer:
    """One-shot publication in the existing fixed authority, never a service.

    Real methods deny before inspecting arguments/records. Offline methods run
    the same publication algorithm but can only produce the false/offline kind.
    A lost publication return is not permission to issue again or reset slots.
    """
    def __init__(self, budget, *, clock=None):
        if type(budget) is not RequestBudget:
            _deny()
        self.budget = budget
        self.clock = clock if clock is not None else AdmissionClock()

    def issue_real(self, contract):
        _require_real_issuance()
        from app.smoke.scoped_activation import require_scoped_contract
        require_scoped_contract(contract)
        return self._issue(contract, RealExecutionAuthorization)

    def load_real(self, contract):
        _require_real_entry()
        from app.smoke.scoped_activation import require_scoped_contract
        require_scoped_contract(contract)
        return self._load(contract, RealExecutionAuthorization)

    def issue_offline(self, contract):
        return self._issue(contract, OfflineExecutionAuthorization)

    def load_offline(self, contract):
        return self._load(contract, OfflineExecutionAuthorization)

    @classmethod
    def resume_offline(cls, paths, *, clock=None):
        return cls._resume(paths, OfflineExecutionAuthorization, clock=clock)

    @classmethod
    def resume_real(cls, paths, *, clock=None):
        _require_real_entry()  # Before locator, registry or source observations.
        return cls._resume(paths, RealExecutionAuthorization, clock=clock)

    @classmethod
    def _restore_scope(cls, paths, *, real, registered, clock=None, operation="resume"):
        """Restore the full pin from the same Registry row, without issuing.

        Bootstrap needs PREPARING before Store creation. Issue/resume additionally
        need exact registration. The independent source pin is never populated
        from this record, a marker, CLI or environment. No caller pin is adopted.
        """
        if real:
            (_require_real_issuance if operation == "issue" else _require_real_entry)(operation)
        from app.smoke.scoped_activation import configuration_for_scope, ScopedTrialConditions
        from app.smoke.offline_identity_pin import PIN_REVISION
        try:
            path_type = PreparedRealTrialPaths if real else TrialPaths
            if type(paths) is not path_type or "scoped_conditions" in paths.contract:
                _deny()
            authority = paths.authority()
            with authority.registry() as registry:
                row = registry.execute("SELECT preparation FROM trials WHERE trial_id=? AND root=?",
                                       (paths.identity, str(paths.root))).fetchone()
                if row is None:
                    _deny()
                preparation = json.loads(row[0])
                if not registered and "execution_authorization" in preparation:
                    _deny()  # Bootstrap cannot adopt an already-issued execution.
                record = preparation["contract"]
                scope = ScopedTrialConditions.from_record(record["scoped_conditions"])
                configuration_for_scope(scope).validate_scope(scope)
                start = datetime.fromisoformat(scope.not_before.replace("Z", "+00:00"))
                end = datetime.fromisoformat(scope.expires_at.replace("Z", "+00:00"))
                if (scope.conditions_revision != PIN_REVISION or end - start > timedelta(hours=24)
                        or scope.trial_id != paths.identity or scope.root != str(paths.root)
                        or record != {**paths.contract, "scoped_conditions": asdict(scope)}):
                    _deny()
                options = dict(scope=scope) if path_type is PreparedRealTrialPaths else {}
                verified_paths = path_type(paths.root, trial_id=paths.identity,
                    model=scope.wire.model, max_output_tokens=scope.wire.max_output_tokens,
                    max_requests=scope.max_requests, **options)
                verified_paths.contract["scoped_conditions"] = asdict(scope)
                verified_authority = verified_paths.authority()
                verified_authority.preparation(registry)
                if real:
                    from app.smoke.scoped_activation import require_scoped_paths
                    require_scoped_paths(verified_paths)  # Complete independent source match.
                registration = verified_authority.registration(registry) if registered else None
            check_clock = clock if clock is not None else AdmissionClock()
            check_clock.validate(scope.contract_for("unregistered", "smoke-test", "unregistered"))
            return scope, verified_paths, registration
        except BaseException:
            raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED) from None

    @classmethod
    def _resume(cls, paths, grant_type, *, clock=None):
        if grant_type is RealExecutionAuthorization:
            _require_real_entry()
        elif grant_type is not OfflineExecutionAuthorization:
            _deny()
        try:
            scope, verified_paths, registration = cls._restore_scope(paths,
                real=grant_type is RealExecutionAuthorization, registered=True, clock=clock)
            contract = scope.contract_for(*(registration[k] for k in
                ("store_id", "character_id", "conversation_id")))
            issuer = cls(RequestBudget(verified_paths), clock=clock)
            # Real load retains its independent seals/source-pin checks. The
            # registry supplies the complete pin; it cannot open either seal.
            grant = (issuer.load_real(contract) if grant_type is RealExecutionAuthorization
                     else issuer.load_offline(contract))
            if grant.issued_at is None:
                _deny()  # A legacy record cannot invent its original issuance time.
            scope.validate_contract(grant.contract)
            issuer.clock.validate(contract)  # loading/observation may have reached expiry
            return scope, issuer, grant
        except BaseException:
            raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED) from None

    def _authority(self, grant_type):
        paths = self.budget.paths
        if grant_type is RealExecutionAuthorization:
            from app.smoke.scoped_activation import require_scoped_paths
            require_scoped_paths(paths)
            if type(paths) is not PreparedRealTrialPaths:
                _deny()
        elif grant_type is not OfflineExecutionAuthorization or type(paths) is not TrialPaths:
            _deny()
        return paths.authority()

    def _conditions(self, contract, authority, registration):
        if type(contract) is not LiveAdmissionContract:
            _deny()
        contract.__post_init__()
        self.clock.validate(contract)
        if type(self.budget.paths) is PreparedRealTrialPaths:
            from app.smoke.scoped_activation import require_scoped_contract
            require_scoped_contract(contract)
        bound, paths = contract.binding, self.budget.paths
        expected_kind = REAL_LEDGER_KIND if type(paths) is PreparedRealTrialPaths else KIND
        if (registration["kind"] != expected_kind or registration["real_api_authorized"] is not False
                or str(paths.root) != bound.root or paths.identity != bound.trial_id
                or any(registration[k] != getattr(bound, k) for k in
                       ("store_id", "conversation_id", "character_id"))
                or paths.contract["model"] != bound.wire.model
                or paths.contract["endpoint"] != bound.wire.endpoint
                or paths.contract["max_output_tokens"] != bound.wire.max_output_tokens
                or paths.contract["max_requests"] != bound.max_requests):
            _deny()

    @staticmethod
    def _record(grant):
        data = asdict(grant)
        if grant.issued_at is None:
            data.pop("issued_at")  # Preserve legacy record bytes; never migrate on load.
        elif not _utc(grant.contract.not_before) <= _utc(grant.issued_at) < _utc(grant.contract.expires_at):
            _deny()
        data["authorization_id"] = ("real-api:" if type(grant) is RealExecutionAuthorization
                                     else "offline-execution:") + grant.contract.binding.trial_id
        return data

    def _issue(self, contract, grant_type):
        if grant_type is RealExecutionAuthorization:
            _require_real_issuance()
        authority = self._authority(grant_type)
        scoped = "scoped_conditions" in self.budget.paths.contract
        with authority.locked(commit_registry=True) if scoped else authority.locked() as (_, __, registration, rows, ___, registry):
            self._conditions(contract, authority, registration)
            target = authority.directory / "execution-authorization.json"
            if rows or target.exists() or target.with_suffix(".pending").exists():
                _deny()  # Never reissue, refund, complete partial publication or adopt.
            issued_at = datetime.fromtimestamp(self.clock._now, timezone.utc).isoformat().replace("+00:00", "Z")
            grant = grant_type(contract, LedgerIdentity.capture(authority), issued_at)
            RequestBudget._publish(target, self._record(grant))
            if scoped:
                authority.bind_execution(self._record(grant), registry)
            self.clock.validate(contract)
            if (target.read_bytes() != RequestBudget._bytes(self._record(grant))
                    or grant.ledger != LedgerIdentity.capture(authority)):
                _deny()
            return grant

    def _load(self, contract, grant_type):
        if grant_type is RealExecutionAuthorization:
            _require_real_entry()
        authority = self._authority(grant_type)
        with authority.locked() as (_, __, registration, ___, ____, registry):
            self._conditions(contract, authority, registration)
            target = authority.directory / "execution-authorization.json"
            if target.with_suffix(".pending").exists():
                _deny()
            raw = target.read_bytes()
            grant = grant_type(contract, LedgerIdentity.capture(authority), json.loads(raw).get("issued_at"))
            if raw != RequestBudget._bytes(self._record(grant)):
                _deny()
            if ("scoped_conditions" in self.budget.paths.contract
                    and RequestBudget._bytes(authority.execution_anchor(registry)) != raw):
                _deny()
            self.clock.validate(contract)
            return grant


def validate_execution_record(authority, registration, *, registry=None):
    """Structural read only, without nested registry locks or expiry side effects.

    Viewing/terminal cleanup is not authorized by this record and must not start
    depending on its live time window. The execution gate checks time separately.
    """
    from app.smoke.paths import IsolationError
    try:
        target = authority.directory / "execution-authorization.json"
        if target.with_suffix(".pending").exists():
            _deny()
        raw = target.read_bytes()
        data = json.loads(raw)
        c = data["contract"]
        b = c["binding"]
        bound = TrialTransportBinding(**{k: v for k, v in b.items() if k != "wire"},
                                      wire=ResponsesWirePlan(**b["wire"]))
        contract = LiveAdmissionContract(**{k: v for k, v in c.items() if k not in
            {"binding", "credentials", "request_format"}}, binding=bound, credentials=CredentialSelection(**c["credentials"]))
        paths = authority.paths
        grant_type = OfflineExecutionAuthorization if authority.kind == KIND else RealExecutionAuthorization
        grant = grant_type(contract, LedgerIdentity.capture(authority), data.get("issued_at"))
        if (raw != RequestBudget._bytes(ExecutionIssuer._record(grant))
                or bound.root != str(paths.root) or bound.trial_id != paths.identity
                or any(registration[k] != getattr(bound, k) for k in
                       ("store_id", "conversation_id", "character_id"))
                or paths.contract["max_output_tokens"] != bound.wire.max_output_tokens
                or paths.contract["max_requests"] != bound.max_requests):
            _deny()
        if ("scoped_conditions" in paths.contract
                and authority.execution_anchor(registry) != data):
            _deny()
    except Exception:
        raise IsolationError("execution issuance evidence unknown or changed") from None


@dataclass(frozen=True, slots=True)
class ExecutionSpend:
    authorization: object
    request: AcceptedAdmissionRequest = field(repr=False)
    slot: int
    quota_sha256: str


class ExecutionGate:
    """Grant -> exact request/owners -> durable spend -> credential eligibility."""
    def __init__(self, authorization, budget, *, clock=None):
        self.authorization = authorization
        self.issuer = ExecutionIssuer(budget, clock=clock)

    def _validate(self, request, observation, selection):
        auth = self.authorization
        if type(auth) is RealExecutionAuthorization:
            _require_real_entry()
            verified = self.issuer.load_real(auth.contract)
        elif type(auth) is OfflineExecutionAuthorization:
            verified = self.issuer.load_offline(auth.contract)
        else:
            _deny()
        if (auth != verified or type(request) is not AcceptedAdmissionRequest
                or request.contract != auth.contract
                or type(selection) is not CredentialSelection or selection != auth.contract.credentials
                or type(observation) is not ProductAdmissionObservation):
            _deny()
        request.validate(self.issuer.clock)
        observation.validate()

    def consume(self, request, observation, selection):
        self._validate(request, observation, selection)
        budget, bound = self.issuer.budget, request.contract.binding
        slot = budget.reserve_trial(request.request_id, bound.conversation_id, bound.store_id)
        proof = ExecutionSpend(self.authorization, request, slot,
            sha256((budget.paths.quota / f"{slot:04}.json").read_bytes()).hexdigest())
        self.validate_spent(proof, observation, selection)
        return proof

    def validate_spent(self, proof, observation, selection):
        if type(proof) is not ExecutionSpend or proof.authorization != self.authorization:
            _deny()
        self._validate(proof.request, observation, selection)
        bound, budget = proof.request.contract.binding, self.issuer.budget
        rows = budget.inspect_trial()
        if ((proof.slot, proof.request.request_id, bound.conversation_id, bound.store_id) not in rows
                or sha256((budget.paths.quota / f"{proof.slot:04}.json").read_bytes()).hexdigest() != proof.quota_sha256):
            _deny()


class SelectedCredentialSource(Protocol):
    """Selected source metadata is distinct from the acquired secret value.

    Selection is nonsecret metadata. acquire returns a short-lived selected
    lease only after validation AND durable spend. Never log either object.
    """
    selection: CredentialSelection

    def acquire(self, proof: ExecutionSpend): ...


class SelectedCredentialLease:
    __slots__ = ("selection", "_value", "_populate", "_scope", "_source_resource", "_enrollment_source", "_enrollment_owner", "_execution_owner")

    def __init__(self, selection, value):
        if type(selection) is not CredentialSelection or type(value) is not str or not value:
            _deny()
        self.selection, self._value = selection, value
        self._populate = self._scope = None
        self._source_resource = None
        self._enrollment_source = None
        self._enrollment_owner = None
        self._execution_owner = None

    @classmethod
    def _deferred(cls, scope, populate):
        lease = cls.__new__(cls)
        lease.selection, lease._value = scope.credentials, None
        lease._scope, lease._populate = scope, populate
        lease._source_resource = None
        lease._enrollment_source = None
        lease._enrollment_owner = None
        lease._execution_owner = None
        return lease

    def __repr__(self):
        return "<SelectedCredentialLease redacted>"

    def _populate_once(self):
        """Shared acquisition only; the caller separately checks digest/purpose."""
        if self._populate is not None:
            scope = self._scope
            populate, self._populate = self._populate, None  # Never retry acquisition.
            try:
                value = populate()
            except OpenAIChatServiceCancelled as error:
                raise OpenAIChatServiceCancelled(timing=error.timing) from None
            except BaseException:
                # Accessor exceptions can contain the secret. Never retry or
                # expose their message through even direct lease use.
                raise ResponsesTransportError(TransportFailure.CONFIGURATION) from None
            if self._scope is not scope:
                _deny()  # A reentrant release must never resurrect the value.
            self._value = value

    def for_sdk(self):
        self._populate_once()
        if self._scope is not None:
            self._scope.verify_credential(self.selection, self._value)
        if self._value is None:
            _deny()
        return self._value

    def release(self):
        self._close_source_resource()
        self._value = None  # Reference release, not a claim of string zeroization.
        self._populate = self._scope = None
        self._enrollment_source = None

    def _retain_source_resource(self, resource, close):
        # The transport already owns this exact lease. Source handles therefore
        # use its existing attempt/AppClose custody, without another owner.
        if self._source_resource is not None or not callable(close):
            _deny()
        self._source_resource = [resource, close, False]

    def _close_source_resource(self):
        held = self._source_resource
        if held is None:
            return
        if held[2]:
            _deny()  # Unknown close is never retried or inferred from disposal.
        held[2] = True
        try:
            held[1](held[0])
        except BaseException:
            raise ResponsesTransportError(TransportFailure.CONFIGURATION) from None
        self._source_resource = None


class ScopedCredentialAdapter:
    """Source-selected adapter. It does not itself grant acquisition permission.

    The callback takes (proof, owned lease) and returns only in memory.
    Acquisition is deferred until the exact lease belongs to the transport attempt, so a
    mismatch/exception cannot orphan its lease or replace cleanup ownership.
    """
    def __init__(self, selection, acquire_value, *, source_id=None):
        if type(selection) is not CredentialSelection or not callable(acquire_value):
            _deny()
        self.selection, self._acquire_value = selection, acquire_value
        self.source_id = source_id

    def __repr__(self):
        return "<ScopedCredentialAdapter redacted>"

    def _enrollment_lease(self, proposal):
        """Unapproved preparation seam. Caller must retain before populating.

        proposal is structural metadata with a placeholder digest. It is never
        a grant/spend proof; None explicitly distinguishes enrollment callbacks.
        Actual Windows access remains independently sealed in the accessor.
        """
        lease = SelectedCredentialLease._deferred(proposal, None)
        lease._enrollment_source = self
        lease._populate = lambda: self._acquire_value(None, lease)
        return lease

    def acquire(self, proof):
        _require_real_entry()  # Even direct callback use is sealed.
        from app.smoke.scoped_activation import require_scoped_contract
        if (type(proof) is not ExecutionSpend
                or type(proof.authorization) is not RealExecutionAuthorization
                or proof.authorization.contract != proof.request.contract):
            _deny()
        scope = require_scoped_contract(proof.request.contract)
        if self.selection != scope.credentials or self.source_id != scope.credential_source:
            _deny()
        lease = SelectedCredentialLease._deferred(scope, None)
        lease._populate = lambda: self._acquire_value(proof, lease)
        return lease


class ProductExecutionObserver:
    """Read existing adapter/core/Store facts for the exact invoked snapshot.

    No new READY state, entry commitment, SQL, dispatch or lifetime ownership.
    Lock order follows the adapter's existing adapter -> registry/core/Store
    observation path. A current request and its immutable snapshot must coexist.
    """
    def __init__(self, adapter):
        from app.services.persistence_chat_execution import PersistenceChatExecutionAdapter
        if type(adapter) is not PersistenceChatExecutionAdapter:
            _deny()
        self.adapter = adapter

    def __call__(self, accepted):
        from app.models.persistence import Materialization
        adapter = self.adapter
        with adapter._lock:
            matches = [e for e in adapter._executions.values()
                       if e.snapshot is accepted.wire_request.snapshot]
            if len(matches) != 1:
                _deny()
            execution = matches[0]
            ticket = execution.ticket
            if ticket is None or ticket.store_id != accepted.contract.binding.store_id:
                _deny()
            current = adapter._live(execution)
            initial = adapter.owner.inspect(ticket)
            store = adapter.owner._store.observe()
            return ProductAdmissionObservation(
                ready=store.write_admission_open,
                initial_committed=(initial.materialization is Materialization.CONFIRMED
                    and execution.entry_evidence_confirmed and execution.control.provider_entry_committed),
                recovery_clear=store.write_admission_open,
                appclose_open=not adapter._shutdown,
                request_current=current,
            )

    @contextmanager
    def _scoped_entry_guard(self, accepted, prepare):
        """Compose the existing owner locks around a pure IO-entry leaf.

        Same order as adapter allocation/provider entry. Clock/cancellation
        callbacks finish before the non-reentrant Store guard; no source,
        ledger, SDK or IO call is permitted inside that guard.
        """
        from app.models.persistence import Materialization
        adapter = self.adapter
        # Use the raw observation lock: releasing it must not drive callbacks
        # between the final leaf and the audit event's return to its caller.
        with adapter._observation_lock:
            matches = [e for e in adapter._executions.values()
                       if e.snapshot is accepted.wire_request.snapshot]
            if len(matches) != 1:
                _deny()
            execution = matches[0]
            with (execution.fence._lock, adapter.registry._lock, execution.control._state_lock,
                  adapter._gate._state_lock, adapter.owner._lock):
                record = adapter.owner._record(execution.ticket)
                deadline = prepare()  # May synchronously invalidate any owner.
                with record.store.provider_entry_guard(execution.ticket.store_id, (), mismatch_state=record) as ready:
                    with execution.request.admission._scoped_start_guard(execution.request.activation_id) as admitted:
                        def current():
                            return (ready and admitted and adapter._executions.get(execution.request) is execution
                                and execution.snapshot is accepted.wire_request.snapshot
                                and execution.ticket.store_id == accepted.contract.binding.store_id
                                and adapter._live_leaf(execution) and not adapter._gate._closed
                                and record.request_owner is execution.request and record.snapshot is execution.snapshot
                                and record.materialization is Materialization.CONFIRMED and record.initial.confirmed
                                and record.semantic is None and not record.retired and not adapter.owner._shutdown
                                and record.block is None and not record.evidence_mismatch
                                and execution.entry_evidence_confirmed and execution.control._provider_entry_committed
                                and execution.request.admission.is_open)
                        yield current, deadline


class PreparedLiveExecutionTransport(PreparedLiveAdmissionTransport):
    """Sealed real adapter on the existing OpenAIChatService execution stack.

    No extra worker or lifetime owner. This service retains exact attempts and
    leases until owned resource cleanup is confirmed. Only a test source
    override may call _acquire_execution with a fixed Dummy source + HTTP Mock.
    """
    provider_label = "OpenAI / Real (bounded trial)"

    def __init__(self, contract, authorization, budget, credential_source, observe, *, clock=None):
        super().__init__(contract, clock=clock)
        self._execution_gate = ExecutionGate(authorization, budget, clock=self.admission_clock)
        self._credential_source = credential_source
        self._observe = observe
        self._attempt = ContextVar("bounded_execution_attempt", default=None)
        self._before_send = self._validate_provider_entry
        # Same monotonic UI preflight as BoundedTrialService. Filesystem/SQL work
        # stays in construction/worker entry, never the UI's send preflight.
        self._budget_lock = Lock()
        self._known_consumed = len(budget.inspect_trial())
        self._budget_blocked = False
        self._registration_proposal = None
        self._initialize_attempt_custody()

    def _initialize_attempt_custody(self):
        # ContextVar is only the invocation cursor. This existing service owns
        # exact attempts beyond worker return, including failed construction.
        self._attempt_lock = Lock()
        self._pending_attempts = {}
        self._cleanup_generation = 0

    def bind_product_execution(self, adapter):
        """Attach the existing exact observer; no grant, source or new owner."""
        observer = ProductExecutionObserver(adapter)
        if adapter.service is not self:
            _deny()
        if isinstance(self._observe, ProductExecutionObserver):
            if self._observe.adapter is not adapter:
                _deny()
            return
        self._observe = observer

    def close_admission(self):
        # Same final lock as IO entry and cleanup. No owner lock is acquired
        # here: AppClose may already hold the adapter/owner coordination locks.
        with self._attempt_lock:
            self._accepts_new_requests = False

    def _validate_provider_entry(self):
        if type(self._execution_gate.authorization) is RealExecutionAuthorization:
            self._validate_scoped_io()
        else:
            self._validate_entry()

    @classmethod
    def credential_registration_caller(cls, pin, record, credential_source, *, clock=None):
        """Sealed, registration-only use of this existing resource owner.

        No Store, execution grant, budget or accepted Turn exists yet. The
        immutable proposal is the registration request, never provider authority.
        Retain the returned caller before invoking bootstrap, including on error.
        Real user observation/source approval still require a reviewed source diff.
        """
        _require_real_issuance("initialize")
        from app.smoke.credential_enrollment import enrollment_proposal
        from app.smoke.scoped_activation import configuration_for_scope, WINDOWS_USER_SOURCE, require_scoped_conditions
        if (cls is not PreparedLiveExecutionTransport or type(credential_source) is not ScopedCredentialAdapter
                or credential_source.source_id != WINDOWS_USER_SOURCE):
            _deny()
        proposal = enrollment_proposal(pin, record, credential_source.selection)
        configuration_for_scope(proposal).validate_scope(proposal)
        approved_scope = require_scoped_conditions()
        if replace(approved_scope, credential_sha256="0" * 64) != proposal:
            _deny()  # Caller metadata is never the registration approval source.
        # Validate canonical/protected root before a registration credential can
        # be acquired. This constructs metadata only; no root/Store is created.
        try:
            PreparedRealTrialPaths(approved_scope.root, trial_id=approved_scope.trial_id,
                model=approved_scope.wire.model, max_output_tokens=approved_scope.wire.max_output_tokens,
                scope=approved_scope)
        except Exception:
            _deny()
        caller = cls.__new__(cls)
        PreparedLiveAdmissionTransport.__init__(caller,
            proposal.contract_for("unregistered", "smoke-test", "unregistered"), clock=clock)
        caller._execution_gate = None
        caller._credential_source, caller._observe = credential_source, None
        caller._attempt = ContextVar("bounded_registration_attempt", default=None)
        caller._before_send = caller._validate_provider_entry
        caller._budget_lock = Lock()
        caller._known_consumed, caller._budget_blocked = 0, True
        caller._registration_proposal = proposal
        caller._registration_scope = approved_scope
        caller._registration_started = False
        caller._initialize_attempt_custody()
        return caller

    def bootstrap_credential_registration(self, pin, record, *, approved_windows_user, observed_windows_user):
        """Prepare the owned lease, then use the existing fresh Store bootstrap.

        Registration never issues an execution grant. The one-shot latch remains
        after exception/COMMIT UNKNOWN/return loss; another PID is excluded by
        existing authority.begin. No adoption, repair, retry or slot refund.
        """
        _require_real_issuance("initialize")
        from app.smoke.credential_enrollment import enrollment_proposal
        proposal = self._registration_proposal
        source, contract = self._credential_source, self.contract
        if (type(self) is not PreparedLiveExecutionTransport or proposal is None
                or enrollment_proposal(pin, record, self._credential_source.selection) != proposal):
            _deny()
        with self._attempt_lock:
            if self._registration_started or self._pending_attempts or not self._accepts_new_requests:
                _deny()
            self._registration_started = True
            state = dict(identity=object(), entered=False, snapshot=None, cancelled=lambda: False,
                         request=proposal, registration_active=True)
            self._pending_attempts[id(state)] = state
            self._cleanup_generation += 1
        def exact():
            if (not self._accepts_new_requests or self._registration_proposal is not proposal
                    or self._credential_source is not source or source.selection != proposal.credentials
                    or self.contract is not contract or self._execution_gate is not None
                    or self._attempt.get() is not state or self._pending_attempts.get(id(state)) is not state
                    or len(self._pending_attempts) != 1 or state.get("request") is not proposal
                    or not state.get("registration_active") or state.get("enrollment_cleanup_requested")
                    or not state.get("enrollment_complete") or not state.get("release_confirmed")
                    or state.get("release_unknown")):
                _deny()
        token = self._attempt.set(state)
        caller_token = _SCOPED_CALLER.set(self)
        try:
            scope = self.prepare_credential_enrollment(pin, record,
                approved_windows_user=approved_windows_user, observed_windows_user=observed_windows_user)
            if scope != self._registration_scope:
                _deny()  # Newly acquired value must match the independent source pin.
            self.admission_clock.validate(self.contract)
            with self._attempt_lock:
                exact()
            paths = PreparedRealTrialPaths(scope.root, trial_id=scope.trial_id,
                model=scope.wire.model, max_output_tokens=scope.wire.max_output_tokens, scope=scope)
            paths.initialize()  # Existing exclusive publication and bootstrap owners only.
            registration = paths.authority().registration()
            bound = scope.contract_for(*(registration[k] for k in
                ("store_id", "character_id", "conversation_id")))
            scope.validate_contract(bound)
            self.admission_clock.validate(bound)
            if (registration["kind"] != REAL_LEDGER_KIND or registration["real_api_authorized"] is not False
                    or registration["contract"] != paths.contract):
                _deny()
            with self._attempt_lock:
                exact()
                state["registration_complete"] = True
            return paths
        except BaseException:
            raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED) from None
        finally:
            with self._attempt_lock:
                state["registration_active"] = False
                self._cleanup_generation += 1
            self.close_admission()
            try:
                self._finish_client_attempt(state)
            finally:
                self._attempt.reset(token)
                _SCOPED_CALLER.reset(caller_token)

    def admit_content(self, instructions, user):
        if not self.accepts_new_requests:
            raise OpenAIChatServiceError("前の処理の終了を確認できません。入力を保持します。")
        result = super().admit_content(instructions, user)
        with self._budget_lock:
            if self._budget_blocked or self._known_consumed >= self.contract.binding.max_requests:
                raise OpenAIChatServiceError("Trial送信枠がありません。入力を保持します。")
        return result

    def check_real_authorization(self, authorization, credential_source=None):
        _require_real_entry()
        if (type(authorization) is not RealExecutionAuthorization
                or authorization != self._execution_gate.authorization
                or authorization.contract != self.contract):
            _deny()
        return self._execution_gate.issuer.load_real(authorization.contract)

    def _acquire_client(self):
        if self._registration_proposal is not None:
            _deny()  # Registration never becomes an execution service.
        try:
            _require_real_entry()  # Before source properties, owner callbacks or SDK.
        except ResponsesTransportError:
            with self._budget_lock:
                self._budget_blocked = True
            raise  # Accepted terminal duties remain with their existing owner.
        return self._acquire_execution()

    def _create_client(self):
        _deny()  # No generic/unscoped client path, even after future activation.

    def prepare_credential_enrollment(self, pin, record, *, approved_windows_user, observed_windows_user):
        """Offline enrollment caller: retain the lease in the existing exact attempt.

        Execution callers require the verified grant and current product request.
        A sealed registration caller instead owns its exact immutable proposal;
        it cannot execute a Turn. Both use the same attempt/lease cleanup owner.
        """
        from app.smoke.credential_enrollment import enrollment_proposal, prepare_owned_credential_scope
        state, wire = self._attempt.get(), self._wire_request.get()
        source = self._credential_source
        if type(source) is not ScopedCredentialAdapter:
            _deny()
        proposal = enrollment_proposal(pin, record, source.selection)
        registration = self._registration_proposal
        with self._attempt_lock:
            if (state is None or self._pending_attempts.get(id(state)) is not state
                    or state.get("lease") is not None or state.get("enrollment_started")
                    or state.get("cleanup_started")
                    or (registration is None and (wire is None or wire.snapshot is not state.get("snapshot")))
                    or (registration is not None and (proposal != registration
                        or state.get("request") is not registration or not state.get("registration_active")))):
                _deny()
            request = registration if registration is not None else AcceptedAdmissionRequest(self.contract, wire)
            lease = source._enrollment_lease(proposal)
            lease._enrollment_owner = (id(self), state["identity"])
            state["request"], state["lease"] = request, lease
        return prepare_owned_credential_scope(pin, record, source, lease,
            caller=self, request=request, attempt=state,
            approved_windows_user=approved_windows_user, observed_windows_user=observed_windows_user,
            clock=self.admission_clock)

    def _check_enrollment_owner(self, request, state, source, lease, proposal, *, complete=False):
        registration = self._registration_proposal
        def exact():
            if (not self._accepts_new_requests
                    or self._pending_attempts.get(id(state)) is not state or len(self._pending_attempts) != 1
                    or self._attempt.get() is not state or state.get("request") is not request
                    or state.get("lease") is not lease or not state.get("enrollment_active")
                    or lease._enrollment_owner != (id(self), state.get("identity"))
                    or state.get("entered") or state.get("cleanup_started")
                    or state.get("enrollment_cleanup_requested") or state.get("release_unknown")
                    or (not complete and state.get("release_started"))
                    or (complete and not (state.get("release_started") and state.get("release_confirmed")))
                    or source is not self._credential_source
                    or source.selection != self.contract.credentials
                    or self.transport_binding != self.contract.binding):
                _deny()
            if registration is not None:
                if (request is not registration or proposal != registration
                        or not state.get("registration_active") or self._execution_gate is not None
                        or self._wire_request.get() is not None):
                    _deny()
            elif (request.wire_request is not self._wire_request.get()
                    or request.wire_request.snapshot is not state.get("snapshot")
                    or request.contract != self.contract):
                _deny()
        with self._attempt_lock:
            exact()
        self._raise_if_cancelled(state["cancelled"])
        proposal.validate_contract(self.contract)
        if registration is None:
            self._execution_gate._validate(request, self._observe(request), source.selection)
            self._observe(request).validate()  # Refresh owner facts after ledger IO.
            request.validate(self.admission_clock)
        else:
            from app.smoke.scoped_activation import require_scoped_conditions
            if require_scoped_conditions() != self._registration_scope:
                _deny()
            self.admission_clock.validate(self.contract)
        self._raise_if_cancelled(state["cancelled"])
        with self._attempt_lock:
            exact()
            if complete:
                # Completion and cleanup are ordered by this existing lock.
                # No callback or fallible source work follows this publication.
                state["enrollment_active"] = False
                state["enrollment_complete"] = True
                self._cleanup_generation += 1

    def _begin_credential_enrollment(self, request, state, source, lease, proposal):
        with self._attempt_lock:
            if (type(state) is not dict or self._pending_attempts.get(id(state)) is not state
                    or state.get("enrollment_started")):
                _deny()
            # Latch before any fallible callback/observation; failure is not a retry permit.
            state["enrollment_started"] = state["enrollment_active"] = True
            self._cleanup_generation += 1
        try:
            self._check_enrollment_owner(request, state, source, lease, proposal)
        except BaseException:
            self._end_credential_enrollment(state)
            raise

    def _end_credential_enrollment(self, state):
        with self._attempt_lock:
            if self._pending_attempts.get(id(state)) is state and state.get("enrollment_active"):
                state["enrollment_active"] = False
                self._cleanup_generation += 1

    def _acquire_execution(self, *, mock_transport=None):
        import httpx
        state = self._attempt.get()
        request = AcceptedAdmissionRequest(self.contract, self._wire_request.get())
        auth, source = self._execution_gate.authorization, self._credential_source
        # Validate authority before looking at even the credential selection.
        if type(auth) is RealExecutionAuthorization:
            _require_real_entry()
            from app.smoke.scoped_activation import require_scoped_contract
            scope = require_scoped_contract(self.contract)
            self._execution_gate.issuer.load_real(self.contract)
            if (mock_transport is not None or type(self._observe) is not ProductExecutionObserver
                    or type(source) is not ScopedCredentialAdapter
                    or source.source_id != scope.credential_source):
                _deny()
        elif (type(auth) is not OfflineExecutionAuthorization
                or type(mock_transport) is not httpx.MockTransport
                or type(source) is not DummyCredentialSource):
            _deny()
        if state is None or state["entered"] or state.get("enrollment_started"):
            _deny()
        state["entered"] = True  # Reentry cannot replace or lose the original lease.
        selection = source.selection
        try:
            proof = self._execution_gate.consume(request, self._observe(request), selection)
        except BaseException:
            # No attempt to infer a refund from a failed/unknown return. Existing
            # accepted terminal duties continue; new drafts stay unaccepted.
            with self._budget_lock:
                self._budget_blocked = True
            raise
        with self._budget_lock:
            self._known_consumed = max(self._known_consumed, proof.slot)
        state["proof"] = proof
        self._validate_entry()
        try:
            if type(auth) is OfflineExecutionAuthorization:
                lease = source.acquire(OfflineConsumptionEvidence(request,
                    "offline-fake:" + request.contract.binding.trial_id, proof.slot, proof.quota_sha256))
                state["lease"] = lease
                key = lease.for_http_mock()
            else:
                lease = source.acquire(proof)
                state["lease"] = lease
                if type(lease) is not SelectedCredentialLease or lease.selection != selection:
                    _deny()
                lease._execution_owner = (id(self), state["identity"])
                key = lease.for_sdk()
            self._validate_provider_entry()  # Includes final pin/owner commit for real entry.
            wire = self.contract.binding.wire
            from openai import OpenAI
            # Retain each object BEFORE __init__ can acquire resources or
            # synchronously reenter AppClose. Explicit transport ownership also
            # covers HTTP construction failing before it publishes _transport.
            transport = mock_transport
            if transport is None:
                self._validate_provider_entry()
                transport = self._construct_owned(state, "transport", httpx.HTTPTransport, trust_env=False)
            else:
                state["transport"] = transport
            self._validate_provider_entry()
            http = self._construct_owned(state, "http", httpx.Client,
                                         transport=transport, **wire.http_options())
            self._validate_provider_entry()
            client = self._construct_owned(state, "client", OpenAI, api_key=key, admin_api_key="", organization="",
                project=selection.project_id, webhook_secret="", http_client=http, **wire.sdk_options())
            self._validate_entry()  # Constructor may synchronously reenter owners.
            return client, True
        except BaseException as error:
            # Constructor exceptions can contain a secret. Cleanup below has no
            # provider message in logs/traceback; cancellation type is preserved.
            self._cleanup_client_attempt(state)
            if isinstance(error, OpenAIChatServiceCancelled):
                raise OpenAIChatServiceCancelled(timing=error.timing) from None
            raise ResponsesTransportError(TransportFailure.CONFIGURATION) from None
        finally:
            key = None

    @staticmethod
    def _construct_owned(state, name, factory, **options):
        if isinstance(factory, type):
            resource = factory.__new__(factory)
            state[name] = resource
            factory.__init__(resource, **options)
        else:
            # Offline fault probes may replace an SDK constructor with a
            # function. Its supplied HTTP/transport already belongs to state.
            resource = factory(**options)
            state[name] = resource
        state[name + "_ready"] = True
        return resource

    def observe_client_cleanup(self):
        with self._attempt_lock:
            return len(self._pending_attempts), self._cleanup_generation

    def _close_client(self, client):
        state = self._attempt.get()
        if state is None or state.get("client") is not client:
            self.close_admission()
            return
        self._cleanup_client_attempt(state)

    def _cleanup_client_attempt(self, state):
        with self._attempt_lock:
            if (self._pending_attempts.get(id(state)) is not state
                    or state.get("cleanup_started")):
                return  # duplicate/reentrant notification is not another close
            if state.get("enrollment_active") or state.get("registration_active"):
                if not state.get("enrollment_cleanup_requested"):
                    state["enrollment_cleanup_requested"] = True
                    self._cleanup_generation += 1
                return  # The acquisition frame still owns the exact lease.
            state["cleanup_started"] = True
            self._cleanup_generation += 1
        try:
            if state.get("client_ready"):
                state["client"].close()
            elif state.get("http_ready"):
                state["http"].close()
            elif "transport" in state:
                state["transport"].close()
            # A normal synchronous close return is required. is_closed is set
            # BEFORE transport.close by httpx and cannot prove physical cleanup.
            state["client_cleanup_confirmed"] = True
        except BaseException:
            # Keep exact objects/lease/proof. Do not mask provider success, its
            # durable terminal, cancellation or an already-decided Stop winner.
            self.close_admission()
        finally:
            with self._attempt_lock:
                self._cleanup_generation += 1

    def _release_attempt_lease(self, state):
        """Share one release and its retained outcome with enrollment/cleanup.

        A started call is not completion evidence. Reentry only observes the
        same attempt; an exception/return loss is never repaired by re-release.
        """
        with self._attempt_lock:
            if self._pending_attempts.get(id(state)) is not state:
                return False
            if state.get("release_started"):
                return bool(state.get("release_confirmed"))
            lease = state.get("lease")
            state["release_started"] = True
            self._cleanup_generation += 1
        try:
            if lease is not None:
                lease.release()
        except BaseException:
            with self._attempt_lock:
                state["release_unknown"] = True
                self._cleanup_generation += 1
            self.close_admission()
            return False
        with self._attempt_lock:
            state["release_confirmed"] = True  # Normal return of this exact call only.
            self._cleanup_generation += 1
        return True

    def _finish_client_attempt(self, state):
        self._cleanup_client_attempt(state)
        if not state.get("client_cleanup_confirmed"):
            return
        if not self._release_attempt_lease(state):
            return
        with self._attempt_lock:
            if (self._pending_attempts.get(id(state)) is not state
                    or state.get("enrollment_active")):
                return
            self._pending_attempts.pop(id(state))
            self._cleanup_generation += 1
            state.clear()

    def _validate_entry(self):
        self._raise_if_admission_closed()
        state = self._attempt.get()
        if state is None or "proof" not in state:
            _deny()
        def exact():
            if (self._pending_attempts.get(id(state)) is not state or len(self._pending_attempts) != 1
                    or self._attempt.get() is not state or not state.get("entered")
                    or state.get("cleanup_started") or state.get("release_started")
                    or state.get("enrollment_started")
                    or state["proof"].request.wire_request.snapshot is not state.get("snapshot")):
                _deny()
        with self._attempt_lock:
            exact()
        self._raise_if_cancelled(state["cancelled"])
        request = state["proof"].request
        if (request.contract != self.contract or request.wire_request is not self._wire_request.get()
                or self.transport_binding != self.contract.binding):
            _deny()
        if type(self._execution_gate.authorization) is RealExecutionAuthorization:
            from app.smoke.scoped_activation import require_scoped_contract
            scope = require_scoped_contract(request.contract)
            if (type(self._credential_source) is not ScopedCredentialAdapter
                    or self._credential_source.source_id != scope.credential_source):
                _deny()
        self._execution_gate.validate_spent(state["proof"], self._observe(request), self._credential_source.selection)
        # Ledger locking/readback can take time. Never reuse owner facts from
        # before that work as the final credential/client/network entry check.
        self._observe(request).validate()
        request.validate(self.admission_clock)
        if self._credential_source.selection != request.contract.credentials:
            _deny()
        # Observation/selection boundaries may synchronously trigger Stop/close.
        self._raise_if_admission_closed()
        self._raise_if_cancelled(state["cancelled"])
        with self._attempt_lock:
            exact()

    def _validate_scoped_io(self, *, credential=False):
        """Use the existing exact attempt and lease, never the cursor alone."""
        if type(self) is not PreparedLiveExecutionTransport or _SCOPED_CALLER.get() is not self:
            _deny()
        state = self._attempt.get()
        if state is None:
            _deny()
        proof, observer, credential_source = state.get("proof"), self._observe, self._credential_source
        lease = state.get("lease")
        if (type(self._credential_source) is not ScopedCredentialAdapter
                or type(lease) is not SelectedCredentialLease or lease._scope is None
                or lease.selection != self.contract.credentials
                or self._credential_source.source_id != lease._scope.credential_source):
            _deny()
        if self._registration_proposal is not None:
            if not credential:
                _deny()  # Registration has neither grant nor provider authority.
            self._check_enrollment_owner(state.get("request"), state, self._credential_source,
                                         lease, self._registration_proposal)
            operation, request = "initialize", state.get("request")
            _require_real_entry(operation)
            from app.smoke.scoped_activation import require_scoped_conditions
            scope = require_scoped_conditions()
            if scope != self._registration_scope:
                _deny()
        else:
            if (type(self._execution_gate.authorization) is not RealExecutionAuthorization
                    or type(self._observe) is not ProductExecutionObserver):
                _deny()
            from app.smoke.scoped_activation import require_scoped_conditions
            if lease._scope != require_scoped_conditions():
                _deny()
            if lease._execution_owner != (id(self), state.get("identity")):
                _deny()
            self._validate_entry()
            operation, request = "resume", proof.request
            _require_real_entry()
            scope = require_scoped_conditions()
            if lease._scope != scope:
                _deny()
        self._commit_scoped_io(state, lease, request, scope, operation, proof, observer, credential_source)
        return lease

    def _commit_scoped_io(self, state, lease, request, scope, operation, proof, observer, credential_source):
        from app.smoke import scoped_activation as source

        def prepare():
            # Conservative deadline includes validation and all subsequent lock
            # waits. The final leaf reads only the builtin monotonic clock.
            started = monotonic()
            if operation == "resume":
                request.validate(self.admission_clock)
            else:
                self.admission_clock.validate(self.contract)
            self._raise_if_cancelled(state["cancelled"])
            return started + min(_utc(self.contract.expires_at),
                _utc(self.contract.binding.wire.capacity_expires_at)) - self.admission_clock._now

        guard = (observer._scoped_entry_guard(request, prepare) if operation == "resume"
                 else nullcontext((lambda: True, prepare())))
        with guard as (owner_current, deadline):
            # Product locks -> Store -> admission -> attempt. No callback or IO
            # follows these checks before publication. close_admission/cleanup
            # use this same attempt lock; Stop/revoke use the outer owner locks.
            with self._attempt_lock:
                if (not owner_current() or not self._accepts_new_requests or monotonic() >= deadline
                        or source._APPROVED_SCOPE != scope
                        or type(source._APPROVED_OPERATIONS) is not frozenset
                        or not source._APPROVED_OPERATIONS <= {"initialize", "issue", "resume"}
                        or operation not in source._APPROVED_OPERATIONS
                        or self._pending_attempts.get(id(state)) is not state or len(self._pending_attempts) != 1
                        or _SCOPED_CALLER.get() is not self or self._attempt.get() is not state
                        or state.get("lease") is not lease or type(lease) is not SelectedCredentialLease
                        or state.get("cleanup_started") or state.get("release_started")
                        or state.get("release_unknown") or state.get("enrollment_cleanup_requested")
                        or self._credential_source is not credential_source or self._observe is not observer
                        or type(self._credential_source) is not ScopedCredentialAdapter
                        or self._credential_source.source_id != scope.credential_source
                        or self._credential_source.selection != self.contract.credentials
                        or lease.selection != self.contract.credentials or self.transport_binding != self.contract.binding):
                    _deny()
                if operation == "resume":
                    if (not state.get("entered") or state.get("enrollment_started")
                            or state.get("proof") is not proof or proof.request is not request
                            or state["proof"].authorization != self._execution_gate.authorization
                            or type(self._execution_gate.authorization) is not RealExecutionAuthorization
                            or request.contract != self.contract or request.wire_request is not self._wire_request.get()
                            or request.wire_request.snapshot is not state.get("snapshot") or lease._scope != scope
                            or lease._execution_owner != (id(self), state.get("identity"))):
                        _deny()
                elif (state.get("request") is not request or request is not self._registration_proposal
                        or not state.get("registration_active") or not state.get("enrollment_active")
                        or state.get("entered") or self._execution_gate is not None or self._wire_request.get() is not None
                        or lease._scope != self._registration_proposal
                        or lease._enrollment_owner != (id(self), state.get("identity"))):
                    _deny()
                # Linearization point: this IO belongs to the already retained
                # exact attempt. Later Stop/close cannot erase its cleanup duty.
                # This count is evidence only, never a reusable IO permit.
                state["io_entries"] = state.get("io_entries", 0) + 1
                self._cleanup_generation += 1

    def stream_snapshot_with_metrics(self, snapshot, **kwargs):
        if self._registration_proposal is not None:
            _deny()
        state = dict(identity=object(), entered=False, snapshot=snapshot,
                     cancelled=kwargs.get("is_cancelled") or (lambda: False))
        with self._attempt_lock:
            if self._pending_attempts:
                raise OpenAIChatServiceError("前の処理の終了を確認できません。入力を保持します。")
            self._pending_attempts[id(state)] = state
            self._cleanup_generation += 1
        token = self._attempt.set(state)
        caller_token = _SCOPED_CALLER.set(self)
        try:
            return super().stream_snapshot_with_metrics(snapshot, **kwargs)
        finally:
            try:
                self._finish_client_attempt(state)
            finally:
                # Reset only the frame cursor, never the unresolved owner.
                self._attempt.reset(token)
                _SCOPED_CALLER.reset(caller_token)
