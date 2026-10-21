"""新規合成IDだけ。実候補をfixture/ログ/認可へコピーしない。"""

from dataclasses import asdict, FrozenInstanceError, replace
import inspect
from unittest.mock import Mock

import pytest

from app.smoke import local_identity_candidate as local
from app.smoke import offline_identity_pin as offline
from app.smoke import scoped_activation as scoped
from app.smoke import live_execution as live
from app.smoke.budget import RequestBudget
from app.smoke.live_admission import CredentialSelection, PreparedLiveAdmissionTransport
from app.smoke.responses_transport import ResponsesTransportError
from test_approved_configuration import candidate_scope
from test_local_identity_candidate import repo


PROJECT = "proj_SYNTHETIC_offline_pin_20261022"


def proposal():
    return replace(candidate_scope(),
        credentials=CredentialSelection(PROJECT, "synthetic-offline-selection"),
        conditions_revision=offline.PIN_REVISION,
        not_before="2026-10-22T00:00:00Z", expires_at="2026-10-23T00:00:00Z")


def test_read_pin_is_immutable_memory_only_and_does_not_complete_real_identities(repo, capsys):
    local.write_candidate(repo, local.LocalIdentityCandidate(PROJECT))
    path = local.candidate_path(repo)
    before, info = path.read_bytes(), path.stat()
    pin = offline.read_offline_pin(repo)
    assert pin.candidate == local.read_candidate(repo)
    assert PROJECT not in repr(pin)
    assert pin.configuration is scoped.APPROVED_CONFIGURATION
    assert pin.candidate_schema_revision == local.SCHEMA_REVISION
    assert pin.max_hours_after_issuance == 24 and pin.real_api_authorized is False
    assert pin.state == "offline-pinned-unissued"
    for name in ("credentials", "credential_sha256", "trial_id", "authorization_id", "root",
                 "store_id", "conversation_id", "not_before", "expires_at"):
        assert not hasattr(pin, name)
    with pytest.raises(FrozenInstanceError):
        pin.max_hours_after_issuance = 48
    with pytest.raises(FrozenInstanceError):
        pin.candidate.project_id = "proj_OTHER"
    assert path.read_bytes() == before
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (info.st_ino, info.st_mtime_ns)
    assert list((repo / "outputs").rglob("*")) == [path.parent, path]
    assert not capsys.readouterr().out


@pytest.mark.parametrize("hours_end", ["2026-10-22T00:00:01Z", "2026-10-23T00:00:00Z"])
def test_separate_complete_proposal_can_match_without_issuing_or_starting_window(hours_end):
    pin = offline.OfflineIdentityPin(local.LocalIdentityCandidate(PROJECT))
    scope = replace(proposal(), expires_at=hours_end)
    contract = scope.contract_for("synthetic-store", "smoke-test", "synthetic-conversation")
    pin.validate_scope(scope)
    pin.validate_contract(scope, contract)
    assert pin.real_api_authorized is False and scoped._APPROVED_SCOPE is None


@pytest.mark.parametrize("field", ["project", "wire", "source", "revision", "conditions", "instructions", "window"])
def test_scope_mismatch_is_rejected_without_echoing_identity(field):
    pin = offline.OfflineIdentityPin(local.LocalIdentityCandidate(PROJECT))
    change = dict(
        project={"credentials": CredentialSelection("proj_OTHER_synthetic", "synthetic-offline-selection")},
        wire={"wire": replace(scoped.APPROVED_CONFIGURATION.wire, max_output_tokens=2048)},
        source={"credential_source": "process-environment:OPENAI_API_KEY"},
        revision={"configuration_revision": "other"},
        conditions={"conditions_revision": "other"},
        instructions={"instructions_sha256": "0" * 64},
        window={"expires_at": "2026-10-23T00:00:00.000001Z"},
    )[field]
    with pytest.raises((offline.OfflinePinError, ResponsesTransportError)) as caught:
        pin.validate_scope(replace(proposal(), **change))
    assert PROJECT not in str(caught.value) and "proj_OTHER" not in str(caught.value)


@pytest.mark.parametrize("change", ["project", "trial", "expiry", "revision"])
def test_contract_mismatch_reuses_exact_existing_scope_check(change):
    pin, scope = offline.OfflineIdentityPin(local.LocalIdentityCandidate(PROJECT)), proposal()
    contract = scope.contract_for("synthetic-store", "smoke-test", "synthetic-conversation")
    if change == "project":
        contract = replace(contract, credentials=CredentialSelection("proj_OTHER_synthetic", "synthetic-offline-selection"))
    elif change == "trial":
        # Pairing a separately supplied scope with a mismatched trial binding.
        contract = replace(contract, binding=replace(contract.binding, trial_id="f" * 32))
    elif change == "expiry":
        contract = replace(contract, expires_at="2026-10-22T23:00:00Z")
    else:
        contract = replace(contract, conditions_revision="other")
    with pytest.raises(ResponsesTransportError):
        pin.validate_contract(scope, contract)


def test_window_cannot_exceed_capacity_expiry_or_be_empty():
    pin = offline.OfflineIdentityPin(local.LocalIdentityCandidate(PROJECT))
    pin.validate_scope(replace(proposal(), not_before="2026-11-18T00:00:00Z",
                               expires_at="2026-11-19T00:00:00Z"))
    for change in ({"not_before": "2026-11-18T00:00:01Z", "expires_at": "2026-11-19T00:00:01Z"},
                   {"expires_at": "2026-10-22T00:00:00Z"}):
        with pytest.raises(ResponsesTransportError):
            pin.validate_scope(replace(proposal(), **change))


@pytest.mark.parametrize("length", [128, 129, 133])
def test_project_must_fit_existing_credential_selection_without_repair(length):
    candidate = local.LocalIdentityCandidate("proj_" + "x" * (length - 5))
    if length == 128:
        offline.OfflineIdentityPin(candidate)
    else:
        with pytest.raises(offline.OfflinePinError):
            offline.OfflineIdentityPin(candidate)


@pytest.mark.parametrize("fault", ["missing", "corrupt", "guard", "changed"])
def test_reader_failure_never_creates_repairs_or_overwrites(repo, monkeypatch, fault):
    path = repo / local.RELATIVE_PATH
    if fault != "missing":
        local.write_candidate(repo, local.LocalIdentityCandidate(PROJECT))
        if fault == "corrupt":
            path.write_bytes(b"partial")
        elif fault == "changed":
            record = local.LocalIdentityCandidate(PROJECT).record()
            record["agreed_configuration"]["max_requests"] = 4
            path.write_bytes(local._bytes(record))
        else:
            monkeypatch.setattr(local, "check_path", Mock(side_effect=ValueError("alias")))
    before = path.read_bytes() if path.exists() else None
    with pytest.raises(local.CandidateError):
        offline.read_offline_pin(repo)
    assert (path.read_bytes() if path.exists() else None) == before


def test_pin_copy_and_coherent_project_edit_never_become_authority(repo, monkeypatch):
    import httpx
    import openai
    from app.smoke import windows_user_credential as user
    local.write_candidate(repo, local.LocalIdentityCandidate(PROJECT))
    original = offline.read_offline_pin(repo)
    path = repo / local.RELATIVE_PATH
    path.write_bytes(local._bytes(local.LocalIdentityCandidate("proj_OTHER_synthetic").record()))
    changed = offline.read_offline_pin(repo)
    with pytest.raises(offline.OfflinePinError):
        changed.validate_scope(proposal())
    boundaries = Mock(side_effect=AssertionError("forbidden real boundary"))
    for module, name in ((openai, "OpenAI"), (httpx, "HTTPTransport"),
                         (user, "_read_windows_user_value"), (scoped, "sha256")):
        monkeypatch.setattr(module, name, boundaries)
    issuer = live.ExecutionIssuer(RequestBudget(object()))
    transport = PreparedLiveAdmissionTransport(proposal().contract_for("s", "smoke-test", "c"))
    for value in (original, changed, asdict(original), original.candidate, original.candidate.record()):
        for operation in (lambda: scoped.ScopedTrialConditions.from_record(value),
                          lambda: issuer.issue_real(value), lambda: issuer.load_real(value),
                          lambda: transport.check_real_authorization(value, boundaries)):
            with pytest.raises(ResponsesTransportError):
                operation()
    boundaries.assert_not_called()
    assert scoped._APPROVED_SCOPE is None


def test_validating_pin_does_not_verify_credentials_or_access_real_boundaries(monkeypatch):
    scope, pin = proposal(), offline.OfflineIdentityPin(local.LocalIdentityCandidate(PROJECT))
    boundary = Mock(side_effect=AssertionError("must remain offline"))
    monkeypatch.setattr(scoped.ScopedTrialConditions, "verify_credential", boundary)
    monkeypatch.setattr(live, "ExecutionIssuer", boundary)
    pin.validate_contract(scope, scope.contract_for("s", "smoke-test", "c"))
    boundary.assert_not_called()
    # No runtime module imports this offline helper, so comparison is never an
    # automatic candidate load or a replacement for the sealed source pin.
    for module in (live, scoped):
        assert "offline_identity_pin" not in inspect.getsource(module)


def test_incomplete_pin_and_records_cannot_be_a_complete_scope():
    pin = offline.OfflineIdentityPin(local.LocalIdentityCandidate(PROJECT))
    for value in (pin, pin.candidate, asdict(pin), pin.candidate.record(), None):
        with pytest.raises(offline.OfflinePinError):
            pin.validate_scope(value)
