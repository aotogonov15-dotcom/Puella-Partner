"""Approved configuration candidate, without permission to issue or send.

The real identity pin remains empty. Neither this candidate nor the Windows
User source adapter can open either of the live_execution source seals.
"""

from dataclasses import asdict, dataclass, field, fields
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
import re

from app.models.model_capacity import CAPACITY
from app.smoke.live_admission import CredentialSelection, LiveAdmissionContract
from app.smoke.responses_transport import (
    ResponsesTransportError, ResponsesWirePlan, TransportFailure, TrialTransportBinding,
)


def _deny():
    raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED)


WINDOWS_USER_SOURCE = "windows-user-environment:OPENAI_API_KEY"


@dataclass(frozen=True, slots=True)
class ApprovedTrialConfiguration:
    """User-agreed plan, never an authorization or a completed identity pin."""
    revision: str = field(init=False, default="approved-trial-configuration-20261021-r1")
    provider: str = field(init=False, default="OpenAI")
    api: str = field(init=False, default="responses")
    request_format: str = field(init=False, default="text-only-responses")
    wire: ResponsesWirePlan = field(init=False, default_factory=lambda: ResponsesWirePlan(4096, 60.0))
    max_requests: int = field(init=False, default=3)
    character_characters: int = field(init=False, default=50_000)
    conversation: str = field(init=False, default="same-registered-conversation")
    restart_after_sends: int = field(init=False, default=2)
    restart: str = field(init=False, default="normal-appclose-then-distinct-pid")
    speech: str = field(init=False, default="fake-tts-fake-media")
    planning_budget_usd: int = field(init=False, default=1)
    project_display_name: str = field(init=False, default="Default project")
    credential_source: str = field(init=False, default=WINDOWS_USER_SOURCE)

    def validate_scope(self, scope):
        # Compare the eventual real pin with the agreed candidate. All actual
        # identities/digest/window still have to be supplied independently.
        from app.models.character_profile import CharacterProfile
        from app.smoke.trial import TrialPaths
        instructions = CharacterProfile(**TrialPaths.character()).build_instructions()
        if (type(scope) is not ScopedTrialConditions
                or scope.configuration_revision != self.revision
                or scope.credential_source != self.credential_source
                or scope.wire != self.wire or scope.api != self.api
                or scope.request_format != self.request_format
                or scope.max_requests != self.max_requests
                or scope.instructions_sha256 != sha256(instructions.encode("utf-8")).hexdigest()):
            _deny()


APPROVED_CONFIGURATION = ApprovedTrialConfiguration()


@dataclass(frozen=True, slots=True)
class NormalGuiTrialConfiguration(ApprovedTrialConfiguration):
    """Narrower new trial; never an amendment or refill of a legacy grant."""
    revision: str = field(init=False, default="normal-gui-one-send-20261023-r1")
    max_requests: int = field(init=False, default=1)
    restart_after_sends: int = field(init=False, default=1)


NORMAL_GUI_CONFIGURATION = NormalGuiTrialConfiguration()


def configuration_for_scope(scope):
    for configuration in (APPROVED_CONFIGURATION, NORMAL_GUI_CONFIGURATION):
        if scope.configuration_revision == configuration.revision:
            return configuration
    _deny()


@dataclass(frozen=True, slots=True)
class ScopedTrialConditions:
    """Explicit proposal, never approval. Fresh Store IDs come from registration.

    credential_sha256 must eventually be enrolled from an independently approved
    source/project/key association. A self-declared project name is not evidence.
    No actual credential digest is supplied or enrolled by this preparation.
    """
    trial_id: str
    root: str
    authorization_id: str
    instructions_sha256: str
    credentials: CredentialSelection
    credential_sha256: str
    conditions_revision: str
    not_before: str
    expires_at: str
    wire: ResponsesWirePlan
    api: str
    request_format: str
    max_requests: int
    configuration_revision: str
    credential_source: str
    windows_user_identity: str = field(repr=False)

    def __post_init__(self):
        if (type(self.wire) is not ResponsesWirePlan
                or type(self.credentials) is not CredentialSelection
                or self.api != "responses" or self.request_format != "text-only-responses"
                or type(self.max_requests) is not int or self.max_requests not in (1, 3)
                or type(self.configuration_revision) is not str or not self.configuration_revision
                or type(self.credential_source) is not str or not self.credential_source
                or type(self.windows_user_identity) is not str
                or len(self.windows_user_identity) > 184
                or re.fullmatch(r"S-1-(?:0|[1-9][0-9]{0,14})(?:-(?:0|[1-9][0-9]{0,9})){1,15}",
                                self.windows_user_identity) is None
                or int(self.windows_user_identity.split("-")[2]) > 0xffffffffffff
                or any(int(part) > 0xffffffff for part in self.windows_user_identity.split("-")[3:])
                or type(self.credential_sha256) is not str
                or re.fullmatch(r"[0-9a-f]{64}", self.credential_sha256) is None):
            _deny()
        self.credentials.__post_init__()
        # Reuse the existing structural/expiry/wire checks, without IO or grants.
        self.contract_for("unregistered", "smoke-test", "unregistered")

    @classmethod
    def from_record(cls, record):
        """Strict parsing: omitted wire fields never inherit Mock/default values."""
        if type(record) is not dict or set(record) != {f.name for f in fields(cls)}:
            _deny()
        wire, credentials = record["wire"], record["credentials"]
        if (type(wire) is not dict or set(wire) != {f.name for f in fields(ResponsesWirePlan)}
                or type(credentials) is not dict
                or set(credentials) != {f.name for f in fields(CredentialSelection)}):
            _deny()
        return cls(**{**record, "wire": ResponsesWirePlan(**wire),
                      "credentials": CredentialSelection(**credentials)})

    def contract_for(self, store_id, character_id, conversation_id):
        return LiveAdmissionContract(self.authorization_id,
            TrialTransportBinding(self.trial_id, self.root, store_id, character_id, conversation_id, self.wire,
                                  max_requests=self.max_requests),
            self.instructions_sha256, self.credentials, self.conditions_revision, self.not_before, self.expires_at)

    def validate_contract(self, contract):
        if type(contract) is not LiveAdmissionContract:
            _deny()
        bound = contract.binding
        if (bound.character_id != "smoke-test"
                or contract != self.contract_for(bound.store_id, bound.character_id, bound.conversation_id)):
            _deny()
        contract.__post_init__()

    def verify_credential(self, selection, value):
        if (type(selection) is not CredentialSelection or selection != self.credentials
                or type(value) is not str or not value):
            _deny()
        try:
            digest = sha256(value.encode("utf-8")).hexdigest()
        except UnicodeError:
            raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED) from None
        if not compare_digest(digest, self.credential_sha256):
            _deny()


# Must only change in a separately approved/reviewed activation source diff.
# Neither a candidate object nor a serialized copy can set this pin.
_APPROVED_SCOPE: ScopedTrialConditions | None = None

# A separately reviewed source activation must name each permitted operation.
# This is an additional restriction on the existing pin, never a grant/issuer.
# No setter, CLI, environment or persisted candidate populates either value.
_APPROVED_OPERATIONS: frozenset[str] = frozenset()


def require_scoped_operation(operation):
    if (type(_APPROVED_OPERATIONS) is not frozenset
            or not _APPROVED_OPERATIONS <= {"initialize", "issue", "resume"}
            or type(operation) is not str or operation not in _APPROVED_OPERATIONS):
        _deny()  # Independent of candidate, registry, Fake grant and caller data.
    scope = require_scoped_conditions()
    configuration_for_scope(scope).validate_scope(scope)
    from app.smoke.live_admission import AdmissionClock
    AdmissionClock().validate(scope.contract_for("unregistered", "smoke-test", "unregistered"))
    return scope


def require_scoped_conditions():
    if type(_APPROVED_SCOPE) is not ScopedTrialConditions:
        _deny()  # Before inspecting arguments, source properties or any filesystem.
    _APPROVED_SCOPE.__post_init__()
    # This read is an additional restriction on an independently source-pinned
    # complete scope, never a candidate loader that can populate/approve it.
    # Keep the import local: the offline helper reuses these contract types.
    from app.smoke.local_identity_candidate import CandidateError
    from app.smoke.offline_identity_pin import OfflinePinError, read_offline_pin
    try:
        read_offline_pin(Path(__file__).resolve().parents[2]).validate_scope(_APPROVED_SCOPE)
    except (CandidateError, OfflinePinError):
        raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED) from None
    return _APPROVED_SCOPE


def require_scoped_contract(contract):
    scope = require_scoped_conditions()
    scope.validate_contract(contract)
    return scope


def require_scoped_paths(paths):
    scope = require_scoped_conditions()
    from app.smoke.live_execution import PreparedRealTrialPaths
    if (type(paths) is not PreparedRealTrialPaths or paths.scope != scope
            or paths.identity != scope.trial_id or str(paths.root) != scope.root
            or paths.contract.get("scoped_conditions") != asdict(scope)):
        _deny()
    return scope


def scoped_paths():
    """Select only the source-pinned real domain. Does not initialize or issue."""
    scope = require_scoped_conditions()
    from app.smoke.live_execution import PreparedRealTrialPaths
    paths = PreparedRealTrialPaths(scope.root, trial_id=scope.trial_id, model=scope.wire.model,
                                  max_output_tokens=scope.wire.max_output_tokens, scope=scope)
    require_scoped_paths(paths)
    return paths


def initialize_scoped_trial(*, caller=None, pin=None, record=None,
                            approved_windows_user=None, observed_windows_user=None):
    from app.smoke.live_execution import PreparedLiveExecutionTransport, _require_real_issuance
    _require_real_issuance("initialize")  # Before paths, registry, slots or Store creation.
    if type(caller) is not PreparedLiveExecutionTransport or caller._registration_proposal is None:
        _deny()
    return caller.bootstrap_credential_registration(pin, record,
        approved_windows_user=approved_windows_user, observed_windows_user=observed_windows_user)


def scoped_registration_inputs():
    """Sealed source selection; return the existing caller for explicit custody.

    The candidate only restricts the independently complete source scope. No
    identity, digest, time window or grant is discovered or approved here.
    """
    from app.smoke.live_execution import PreparedLiveExecutionTransport, _require_real_issuance
    _require_real_issuance("initialize")
    scope = require_scoped_conditions()
    from app.smoke.offline_identity_pin import read_offline_pin
    from app.smoke.windows_user_credential import windows_user_enrollment_source
    pin = read_offline_pin(Path(__file__).resolve().parents[2])
    record = asdict(scope)
    del record["credential_sha256"]
    source = windows_user_enrollment_source(scope.credentials)
    caller = PreparedLiveExecutionTransport.credential_registration_caller(pin, record, source)
    return caller, pin, record


def scoped_contract(paths):
    scope = require_scoped_paths(paths)
    registration = paths.authority().registration()
    contract = scope.contract_for(*(registration[k] for k in
        ("store_id", "character_id", "conversation_id")))
    from app.smoke.offline_identity_pin import read_offline_pin
    pin = read_offline_pin(Path(__file__).resolve().parents[2])
    validate_resume_pin(pin, scope, paths.contract["scoped_conditions"], contract)
    return contract


def validate_resume_pin(offline_pin, source_scope, registered_record, contract, *, clock=None):
    """Compare an independently supplied full pin; never load it from a record.

    Registered data/candidate cannot supply missing source fields or authority.
    Store/Conversation are subsequently authenticated by the existing issuer's
    exact durable grant/ledger load. This comparison issues/spends nothing.
    """
    from app.smoke.live_admission import AdmissionClock
    from app.smoke.offline_identity_pin import OfflineIdentityPin
    try:
        if (type(offline_pin) is not OfflineIdentityPin
                or type(source_scope) is not ScopedTrialConditions
                or ScopedTrialConditions.from_record(registered_record) != source_scope):
            _deny()
        offline_pin.validate_contract(source_scope, contract)
        (clock if clock is not None else AdmissionClock()).validate(contract)
        return source_scope
    except BaseException:
        raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED) from None


def issue_scoped_trial():
    """One-shot issuance is separate from bootstrap and from restart/load."""
    from app.smoke.budget import RequestBudget
    from app.smoke.live_execution import ExecutionIssuer, _require_real_issuance
    _require_real_issuance()
    paths = registered_scoped_paths().reopen()
    return ExecutionIssuer(RequestBudget(paths)).issue_real(scoped_contract(paths))


def registered_scoped_paths(*, operation="issue"):
    """Existing Registry supplies the full pin, source pin independently limits it."""
    from app.smoke.live_execution import ExecutionIssuer, PreparedRealTrialPaths, _require_real_issuance, _require_real_entry
    (_require_real_issuance if operation == "issue" else _require_real_entry)(operation)
    scope = require_scoped_conditions()
    locator = PreparedRealTrialPaths(scope.root, trial_id=scope.trial_id,
        model=scope.wire.model, max_output_tokens=scope.wire.max_output_tokens, max_requests=scope.max_requests)
    _, paths, _ = ExecutionIssuer._restore_scope(locator, real=True, registered=True, operation=operation)
    return paths


def scoped_runtime_guard(operation):
    """Dedicated launcher audit boundary; no generic online/offline switch.

    Registration can only query the selected User source in its owned attempt.
    Issue/bootstrap never communicate. Resume requires the current real caller,
    its exact spent request and current product owners at every network event.
    This Python audit boundary is not an OS sandbox or endpoint TLS verifier.
    """
    import sys
    from app.smoke.live_execution import _SCOPED_CALLER, PreparedLiveExecutionTransport
    scope = require_scoped_operation(operation)

    def audit(event, arguments):
        network = event in {"socket.connect", "socket.connect_ex", "socket.getaddrinfo", "socket.sendto"}
        registry = event.startswith("winreg.")
        if event == "winreg.OpenKey/result":
            # CPython emits this AFTER native open, BEFORE returning its HKEY.
            # Never veto that handoff: the fixed getter must retain the handle
            # in its existing lease before a fallible/time-sensitive recheck.
            return
        if event == "import" and arguments[0].split(".")[0] in {
                "torch", "irodori_tts", "torchaudio", "silentcipher"}:
            _deny()
        if not network and not registry:
            return
        if require_scoped_operation(operation) != scope:
            _deny()
        caller = _SCOPED_CALLER.get()
        if type(caller) is not PreparedLiveExecutionTransport:
            _deny()
        if network:
            if operation != "resume" or event == "socket.sendto":
                _deny()
            if event == "socket.getaddrinfo":
                if arguments[0] not in ("api.openai.com", b"api.openai.com") or arguments[1] not in (443, "443"):
                    _deny()
            elif len(arguments[1]) not in (2, 4) or arguments[1][1] != 443:
                _deny()
            caller._validate_scoped_io()
        else:
            if operation == "issue":
                _deny()
            lease = caller._validate_scoped_io(credential=True)
            from app.smoke.windows_user_credential import _validate_registry_event
            _validate_registry_event(event, arguments, lease)

    sys.addaudithook(audit)
    return scope


def _compose_execution(app, paths, service):
    """Shared existing composition; the provider entry remains independently sealed."""
    from scripts.isolated_smoke import compose_smoke
    return compose_smoke(app, paths, model=service.contract.binding.wire.model,
        max_output_tokens=CAPACITY.output_reservation, trial_service=service)


def compose_scoped_trial(app, credential_source):
    """Dedicated process restart: exact source pin -> registered root -> load only.

    No automatic issuance, generic OpenAI path, source selection or retry. The
    dedicated process must configure paths.environment() before Qt composition.
    """
    from app.smoke.budget import RequestBudget
    from app.smoke.live_execution import (
        ExecutionIssuer, PreparedLiveExecutionTransport, PreparedRealTrialPaths,
        ScopedCredentialAdapter, _require_real_entry,
    )
    _require_real_entry()
    source_scope = require_scoped_conditions()
    locator = PreparedRealTrialPaths(source_scope.root, trial_id=source_scope.trial_id,
        model=source_scope.wire.model, max_output_tokens=source_scope.wire.max_output_tokens,
        max_requests=source_scope.max_requests)
    scope, issuer, authorization = ExecutionIssuer.resume_real(locator)
    if scope != source_scope:
        _deny()
    paths = issuer.budget.paths.reopen()
    contract = authorization.contract
    if (type(credential_source) is not ScopedCredentialAdapter
            or credential_source.selection != contract.credentials
            or credential_source.source_id != require_scoped_conditions().credential_source):
        _deny()
    service = PreparedLiveExecutionTransport(contract, authorization, RequestBudget(paths), credential_source, _deny)
    return _compose_execution(app, paths, service)
