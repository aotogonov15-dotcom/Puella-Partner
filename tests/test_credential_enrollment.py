"""合成値だけ。実User値・候補・台帳・SDK・認可を一度も使用しない。"""

from dataclasses import asdict, fields, replace
from hashlib import sha256
import traceback
from unittest.mock import Mock

import pytest

from app.smoke import credential_enrollment as enrollment
from app.smoke import live_execution as live
from app.smoke import scoped_activation as scoped
from app.smoke import windows_user_credential as user
from app.smoke.live_admission import CredentialSelection
from app.smoke.local_identity_candidate import LocalIdentityCandidate
from app.smoke.offline_identity_pin import OfflineIdentityPin
from app.smoke.responses_transport import ResponsesTransportError
from test_offline_identity_pin import PROJECT, proposal


VALUE = "synthetic-enrollment-secret-only"


def inputs():
    scope = proposal()
    record = asdict(scope)
    del record["credential_sha256"]
    return OfflineIdentityPin(LocalIdentityCandidate(PROJECT)), record, scope.credentials


def test_preparation_returns_existing_immutable_contract_without_installing_or_writing(monkeypatch, capsys, caplog):
    pin, record, selection = inputs()
    before = repr(record)
    boundary = Mock(side_effect=AssertionError("no real boundary"))
    monkeypatch.setattr(user, "_read_windows_user_value", boundary)
    monkeypatch.setattr(user, "_query_user_value", boundary)
    monkeypatch.setattr(live.ExecutionIssuer, "_issue", boundary)
    monkeypatch.setattr(live.PreparedRealAuthority, "reserve", boundary)
    scope = enrollment.prepare_credential_scope(pin, record, selection, VALUE)
    assert type(scope) is scoped.ScopedTrialConditions
    assert scope.credential_sha256 == sha256(VALUE.encode()).hexdigest()
    scope.verify_credential(selection, VALUE)
    pin.validate_contract(scope, scope.contract_for("synthetic-store", "smoke-test", "synthetic-conversation"))
    assert repr(record) == before and "credential_sha256" not in record
    assert scoped._APPROVED_SCOPE is None and pin.real_api_authorized is False
    with pytest.raises(ResponsesTransportError):
        scoped.require_scoped_conditions()
    boundary.assert_not_called()
    captured = capsys.readouterr()
    assert not captured.out and not captured.err and not caplog.text


@pytest.mark.parametrize("field", [f.name for f in fields(scoped.ScopedTrialConditions)])
def test_missing_metadata_or_existing_digest_never_yields_a_partial_or_overwritten_scope(field):
    pin, record, selection = inputs()
    if field == "credential_sha256":
        record[field] = "0" * 64  # Refuse overwrite, even with structurally valid digest.
    else:
        del record[field]
    before = repr(record)
    with pytest.raises(ResponsesTransportError):
        enrollment.prepare_credential_scope(pin, record, selection, VALUE)
    assert repr(record) == before and scoped._APPROVED_SCOPE is None


@pytest.mark.parametrize("fault", ["project", "credential", "source", "wire", "window", "revision", "extra", "pin"])
def test_wrong_project_selection_or_incomplete_pins_are_refused(fault):
    pin, record, selection = inputs()
    if fault in {"project", "credential"}:
        selection = replace(selection, **{"project_id" if fault == "project" else "key_selection_id": "synthetic-other"})
    elif fault == "source":
        record["credential_source"] = "process-environment:OPENAI_API_KEY"
    elif fault == "wire":
        record["wire"]["max_output_tokens"] = 2048
    elif fault == "window":
        record["expires_at"] = "2026-10-23T00:00:00.000001Z"
    elif fault == "revision":
        record["conditions_revision"] = "unapproved"
    elif fault == "extra":
        record["real_api_authorized"] = True
    else:
        pin = asdict(pin)
    with pytest.raises(ResponsesTransportError):
        enrollment.prepare_credential_scope(pin, record, selection, VALUE)


def test_consistent_other_project_cannot_replace_independent_pin():
    pin, record, _ = inputs()
    selection = CredentialSelection("proj_SYNTHETIC_other", "synthetic-offline-selection")
    record["credentials"] = asdict(selection)
    with pytest.raises(ResponsesTransportError):
        enrollment.prepare_credential_scope(pin, record, selection, VALUE)


@pytest.mark.parametrize("value", [None, "", b"synthetic", "synthetic-secret-\ud800"])
def test_missing_or_unencodable_secret_has_only_static_error(value, capsys, caplog):
    pin, record, selection = inputs()
    with pytest.raises(ResponsesTransportError) as caught:
        enrollment.prepare_credential_scope(pin, record, selection, value)
    displayed = "".join(traceback.format_exception(caught.value))
    assert "synthetic-secret" not in displayed and PROJECT not in displayed
    assert caught.value.__suppress_context__
    assert not capsys.readouterr().out and not caplog.text


@pytest.mark.parametrize("fault", [RuntimeError(VALUE), KeyboardInterrupt(VALUE), SystemExit(VALUE)])
def test_interruption_exposes_no_secret_and_publishes_no_partial_result(monkeypatch, fault, capsys, caplog):
    pin, record, selection = inputs()
    before = repr(record)
    monkeypatch.setattr(enrollment, "sha256", Mock(side_effect=fault))
    with pytest.raises(ResponsesTransportError) as caught:
        enrollment.prepare_credential_scope(pin, record, selection, VALUE)
    assert VALUE not in "".join(traceback.format_exception(caught.value))
    assert repr(record) == before and scoped._APPROVED_SCOPE is None
    captured = capsys.readouterr()
    assert not captured.out and not captured.err and not caplog.text


@pytest.mark.parametrize("fault", ["rotation", "missing", "tampered", "project", "credential", "trial", "authorization", "expiry"])
def test_prepared_identity_still_requires_original_digest_and_exact_contract(fault):
    pin, record, selection = inputs()
    scope = enrollment.prepare_credential_scope(pin, record, selection, VALUE)
    contract = scope.contract_for("synthetic-store", "smoke-test", "synthetic-conversation")
    with pytest.raises(ResponsesTransportError):
        if fault in {"rotation", "missing"}:
            scope.verify_credential(selection, None if fault == "missing" else VALUE + "-rotated")
        elif fault == "tampered":
            replace(scope, credential_sha256="0" * 64).verify_credential(selection, VALUE)
        else:
            if fault in {"project", "credential"}:
                contract = replace(contract, credentials=replace(selection,
                    **{"project_id" if fault == "project" else "key_selection_id": "synthetic-other"}))
            elif fault == "trial":
                contract = replace(contract, binding=replace(contract.binding, trial_id="f" * 32))
            elif fault == "authorization":
                contract = replace(contract, authorization_id="candidate:" + "f" * 32)
            else:
                contract = replace(contract, expires_at="2026-10-22T12:00:00Z")
            scope.validate_contract(contract)


def test_enrollment_proposal_cannot_enable_real_source_issuer_or_entry():
    pin, record, selection = inputs()
    scope = enrollment.prepare_credential_scope(pin, record, selection, VALUE)
    calls = Mock(side_effect=AssertionError("credential callback before authorization"))
    source = live.ScopedCredentialAdapter(selection, calls, source_id=scoped.WINDOWS_USER_SOURCE)
    for operation in (lambda: source.acquire(scope), user.windows_user_credential_source,
                      lambda: user._read_windows_user_value(scope), scoped.initialize_scoped_trial,
                      live._require_real_issuance, live._require_real_entry):
        with pytest.raises(ResponsesTransportError):
            operation()
    calls.assert_not_called()


@pytest.mark.parametrize("fault", ["exception", "interrupt", "close"])
def test_existing_lease_owns_mock_user_acquisition_failure_without_second_owner(fault, capsys, caplog):
    """No real accessor: directly exercise the existing Mock registry seam."""
    pin, record, selection = inputs()
    scope = enrollment.prepare_credential_scope(pin, record, selection, VALUE)
    registry = Mock(HKEY_CURRENT_USER=1, KEY_QUERY_VALUE=2, REG_SZ=1)
    registry.QueryValueEx.return_value = (VALUE, registry.REG_SZ)
    if fault in {"exception", "interrupt"}:
        registry.QueryValueEx.side_effect = RuntimeError(VALUE) if fault == "exception" else KeyboardInterrupt(VALUE)
    else:
        registry.CloseKey.side_effect = RuntimeError(VALUE)
    lease = live.SelectedCredentialLease._deferred(scope, None)
    # Same exact lease is already retained before the source callback.
    attempt = {"lease": lease}
    def acquire():
        assert attempt["lease"] is lease
        return user._query_user_value(lease, registry)
    lease._populate = acquire
    with pytest.raises(ResponsesTransportError) as caught:
        lease.for_sdk()
    assert VALUE not in "".join(traceback.format_exception(caught.value))
    assert lease._source_resource is not None and attempt["lease"] is lease
    assert registry.QueryValueEx.call_count == 1
    if fault == "close":
        with pytest.raises(ResponsesTransportError):
            lease.release()
        assert lease._source_resource is not None and registry.CloseKey.call_count == 1
    else:
        lease.release()
        assert lease._source_resource is None and registry.CloseKey.call_count == 1
    with pytest.raises(ResponsesTransportError):
        lease.for_sdk()
    assert registry.QueryValueEx.call_count == 1
    captured = capsys.readouterr()
    assert not captured.out and not captured.err and not caplog.text
