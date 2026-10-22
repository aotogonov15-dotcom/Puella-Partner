"""取得済み値・所有済みleaseから未認可scopeを準備する。登録・pin設定はしない。

実credentialを渡す操作は別途承認・review済みの取得経路を必要とする。
実getterは引き続きsealで拒否。CLI、issuer、永続化、cleanup ownerを追加しない。
"""

from dataclasses import asdict, fields
from hashlib import sha256

from app.smoke.live_admission import CredentialSelection
from app.smoke.offline_identity_pin import OfflineIdentityPin
from app.smoke.responses_transport import ResponsesTransportError, TransportFailure
from app.smoke.scoped_activation import ScopedTrialConditions


def prepare_credential_scope(pin, record, selection, value):
    """Return a complete *proposal*, never install or publish it.

    record supplies every existing scope field except credential_sha256. There
    are no defaults and an existing digest cannot be overwritten. selection is
    the independently selected source metadata; value stays in caller memory.
    Tests use synthetic values only. No callback or credential source is invoked.
    """
    try:
        if (type(pin) is not OfflineIdentityPin
                or type(record) is not dict
                or set(record) != {f.name for f in fields(ScopedTrialConditions)} - {"credential_sha256"}
                or type(selection) is not CredentialSelection
                or type(record["credentials"]) is not dict
                or record["credentials"] != asdict(selection)
                or type(value) is not str or not value):
            raise ValueError()
        pin.__post_init__()
        selection.__post_init__()
        scope = ScopedTrialConditions.from_record({
            **record, "credential_sha256": sha256(value.encode("utf-8")).hexdigest(),
        })
        pin.validate_scope(scope)
        return scope
    except BaseException:
        # Do not expose source values, identity, codec errors or display chains.
        # Failure/interruption publishes nothing and never repairs/retries.
        raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED) from None


def enrollment_proposal(pin, record, selection):
    """Validate all metadata before acquisition, without computing any digest."""
    try:
        if (type(pin) is not OfflineIdentityPin or type(record) is not dict
                or set(record) != {f.name for f in fields(ScopedTrialConditions)} - {"credential_sha256"}
                or type(selection) is not CredentialSelection
                or record["credentials"] != asdict(selection)):
            raise ValueError()
        proposal = ScopedTrialConditions.from_record({**record, "credential_sha256": "0" * 64})
        pin.validate_scope(proposal)
        return proposal  # Placeholder only, never an enrolled credential.
    except BaseException:
        raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED) from None


def prepare_owned_credential_scope(pin, record, source, lease, *,
                                   approved_windows_user, observed_windows_user, clock=None,
                                   caller=None, request=None, attempt=None):
    """Offline wiring: independently observed SID + selected source + exact lease.

    The existing caller owns lease BEFORE this call and retains it on every
    failure, including unknown close. No issuer or registration is invoked.
    User metadata is a comparison, not permission. Real acquisition is sealed.
    Tests supply Mock observations and Dummy callbacks only.
    """
    from app.smoke.live_execution import (
        PreparedLiveExecutionTransport, ScopedCredentialAdapter, SelectedCredentialLease,
    )
    from app.smoke.live_admission import AdmissionClock
    from app.smoke.scoped_activation import WINDOWS_USER_SOURCE
    claimed = False
    try:
        if (type(caller) is not PreparedLiveExecutionTransport
                or type(source) is not ScopedCredentialAdapter
                or type(lease) is not SelectedCredentialLease
                or source.source_id != WINDOWS_USER_SOURCE
                or type(approved_windows_user) is not str or type(observed_windows_user) is not str):
            raise ValueError()
        proposal = enrollment_proposal(pin, record, source.selection)
        if not (approved_windows_user == observed_windows_user == proposal.windows_user_identity):
            raise ValueError()  # Caller metadata cannot replace the independent source pin.
        # The pending-attempt registry, invocation cursor and product observer
        # are the owner evidence. Matching lease metadata alone is insufficient.
        caller._begin_credential_enrollment(request, attempt, source, lease, proposal)
        claimed = True
        admission_clock = clock if clock is not None else AdmissionClock()
        contract = proposal.contract_for("unregistered", "smoke-test", "unregistered")
        admission_clock.validate(contract)
        if (lease._enrollment_source is not source
                or lease._scope != proposal or lease.selection != source.selection
                or lease._value is not None or not callable(lease._populate)
                or lease._source_resource is not None):
            raise ValueError()
        # Consume the existing deferred callback once, without comparing a new
        # value to the placeholder digest. Never treat a proposal as a spend.
        lease._populate_once()
        caller._check_enrollment_owner(request, attempt, source, lease, proposal)
        if (lease._source_resource is not None or source.source_id != WINDOWS_USER_SOURCE
                or source.selection != proposal.credentials
                or enrollment_proposal(pin, record, source.selection) != proposal):
            raise ValueError()  # No result before source-close acknowledgement.
        scope = prepare_credential_scope(pin, record, source.selection, lease._value)
        admission_clock.validate(contract)
        caller._check_enrollment_owner(request, attempt, source, lease, proposal)
        if not caller._release_attempt_lease(attempt):
            raise ValueError()  # Unknown release remains with the same attempt.
        admission_clock.validate(contract)
        caller._check_enrollment_owner(request, attempt, source, lease, proposal, complete=True)
        return scope
    except BaseException:
        raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED) from None
    finally:
        if claimed:
            caller._end_credential_enrollment(attempt)
