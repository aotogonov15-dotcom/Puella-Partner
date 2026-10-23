"""非秘密条件の一時的な固定・照合だけ。実認可の発行・登録・自動loadはしない。"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.smoke.local_identity_candidate import (
    LocalIdentityCandidate, SCHEMA_REVISION, read_candidate,
)
from app.smoke.scoped_activation import (
    APPROVED_CONFIGURATION, ApprovedTrialConfiguration, ScopedTrialConditions, configuration_for_scope,
)


PIN_REVISION = "live-trial-offline-identity-pin-20261022-r1"


class OfflinePinError(ValueError):
    def __init__(self):
        super().__init__("Offline identity conditions inconsistent; no authorization issued.")


@dataclass(frozen=True, slots=True)
class OfflineIdentityPin:
    """Memory-only, incomplete pin. Even successful comparison grants nothing.

    The existing ignored candidate is the only persisted Project ID. Its
    authenticity/key association is not established by syntax or readback.
    No credential identity/digest, trial identity or execution window is filled.
    """
    candidate: LocalIdentityCandidate = field(repr=False)
    revision: str = field(init=False, default=PIN_REVISION)
    candidate_schema_revision: str = field(init=False, default=SCHEMA_REVISION)
    configuration: ApprovedTrialConfiguration = field(init=False, default=APPROVED_CONFIGURATION)
    max_hours_after_issuance: int = field(init=False, default=24)
    state: str = field(init=False, default="offline-pinned-unissued")
    real_api_authorized: bool = field(init=False, default=False)

    def __post_init__(self):
        if type(self.candidate) is not LocalIdentityCandidate:
            raise OfflinePinError()
        self.candidate.__post_init__()
        # CredentialSelection accepts at most 128 total characters. The older
        # candidate syntax permits a longer suffix; do not repair or relax it.
        if len(self.candidate.project_id) > 128:
            raise OfflinePinError()

    def validate_scope(self, scope):
        """Pure comparison with a separately supplied complete proposal.

        No credential value/digest calculation, clock start, issuer or ledger IO.
        The issuer's existing AdmissionClock must independently require issuance
        inside this window; a window <=24h then cannot expire >24h after issue.
        """
        self.__post_init__()
        if type(scope) is not ScopedTrialConditions:
            raise OfflinePinError()
        scope.__post_init__()
        # Candidate is an unissued legacy baseline. Only a source-defined
        # configuration may narrow it to the new one-send trial.
        configuration_for_scope(scope).validate_scope(scope)
        if (scope.credentials.project_id != self.candidate.project_id
                or scope.conditions_revision != self.revision):
            raise OfflinePinError()
        start = datetime.fromisoformat(scope.not_before[:-1] + "+00:00")
        end = datetime.fromisoformat(scope.expires_at[:-1] + "+00:00")
        if end - start > timedelta(hours=self.max_hours_after_issuance):
            raise OfflinePinError()

    def validate_contract(self, scope, contract):
        """Reuse the exact scope/registration contract check, without granting."""
        self.validate_scope(scope)
        scope.validate_contract(contract)


def read_offline_pin(repo_root):
    """Explicit offline use only; retain the existing reader's fail-closed guards."""
    return OfflineIdentityPin(read_candidate(repo_root))
