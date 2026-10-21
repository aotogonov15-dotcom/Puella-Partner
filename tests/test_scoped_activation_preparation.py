"""合成source slotと隔離候補だけ。二つのsealは一度も解除しない。"""

import ast
from dataclasses import asdict, replace
import inspect
import sys
from unittest.mock import Mock

import pytest

from app.smoke import local_identity_candidate as local
from app.smoke import offline_identity_pin as offline
from app.smoke import scoped_activation as scoped
from app.smoke import live_execution as live
from app.smoke import windows_user_credential as user
from app.smoke.budget import RequestBudget
from app.smoke.live_admission import CredentialSelection
from app.smoke.responses_transport import ResponsesTransportError
from test_local_identity_candidate import repo
from test_offline_identity_pin import PROJECT, proposal


@pytest.fixture
def pinned(repo, monkeypatch):
    local.write_candidate(repo, local.LocalIdentityCandidate(PROJECT))
    scope = proposal()
    # Test-only synthetic source substitution; production source slot stays None.
    monkeypatch.setattr(scoped, "_APPROVED_SCOPE", scope)
    monkeypatch.setattr(scoped, "__file__", str(repo / "app/smoke/scoped_activation.py"))
    return repo, scope


def test_source_validation_reuses_guarded_reader_and_exact_contract(pinned, monkeypatch, capsys):
    repo, scope = pinned
    path = local.candidate_path(repo)
    before, info = path.read_bytes(), path.stat()
    reader = Mock(wraps=offline.read_offline_pin)
    monkeypatch.setattr(offline, "read_offline_pin", reader)
    contract = scope.contract_for("synthetic-store", "smoke-test", "synthetic-conversation")
    assert scoped.require_scoped_contract(contract) == scope
    reader.assert_called_once_with(repo)
    assert path.read_bytes() == before
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (info.st_ino, info.st_mtime_ns)
    captured = capsys.readouterr()
    assert not captured.out and not captured.err


@pytest.mark.parametrize("fault", ["project", "credential", "trial", "wire", "instructions"])
def test_matching_candidate_cannot_retarget_immutable_request(pinned, fault):
    _, scope = pinned
    contract = scope.contract_for("synthetic-store", "smoke-test", "synthetic-conversation")
    if fault in {"project", "credential"}:
        values = dict(project_id=scope.credentials.project_id, key_selection_id=scope.credentials.key_selection_id)
        values["project_id" if fault == "project" else "key_selection_id"] = "synthetic-other"
        contract = replace(contract, credentials=CredentialSelection(**values))
    elif fault == "trial":
        contract = replace(contract, binding=replace(contract.binding, trial_id="f" * 32))
    elif fault == "wire":
        contract = replace(contract, binding=replace(contract.binding,
            wire=replace(contract.binding.wire, max_output_tokens=2048)))
    else:
        contract = replace(contract, instructions_sha256="0" * 64)
    with pytest.raises(ResponsesTransportError):
        scoped.require_scoped_contract(contract)


@pytest.mark.parametrize("fault", ["project", "revision", "window", "missing", "corrupt", "guard"])
def test_source_scope_now_requires_offline_identity_comparison(pinned, monkeypatch, fault):
    repo, scope = pinned
    path = local.candidate_path(repo)
    if fault == "project":
        monkeypatch.setattr(scoped, "_APPROVED_SCOPE", replace(scope,
            credentials=CredentialSelection("proj_OTHER_synthetic", scope.credentials.key_selection_id)))
    elif fault == "revision":
        monkeypatch.setattr(scoped, "_APPROVED_SCOPE", replace(scope, conditions_revision="other"))
    elif fault == "window":
        monkeypatch.setattr(scoped, "_APPROVED_SCOPE", replace(scope, expires_at="2026-10-23T00:00:00.000001Z"))
    elif fault == "missing":
        path.unlink()  # Synthetic test candidate only.
    elif fault == "corrupt":
        path.write_bytes(b"partial-synthetic-only")
    else:
        monkeypatch.setattr(local, "check_path", Mock(side_effect=ValueError("alias")))
    before = path.read_bytes() if path.exists() else None
    with pytest.raises(ResponsesTransportError) as caught:
        scoped.require_scoped_conditions()
    assert caught.value.__suppress_context__ and PROJECT not in str(caught.value)
    assert (path.read_bytes() if path.exists() else None) == before


@pytest.mark.parametrize("value", [None, "candidate", "pin", "record", "scope_record"])
def test_incomplete_source_slot_never_reads_candidate_or_boundaries(monkeypatch, value):
    pin = offline.OfflineIdentityPin(local.LocalIdentityCandidate(PROJECT))
    selected = dict(candidate=pin.candidate, pin=pin, record=asdict(pin), scope_record=asdict(proposal())).get(value)
    monkeypatch.setattr(scoped, "_APPROVED_SCOPE", selected)
    boundary = Mock(side_effect=AssertionError("unapproved boundary"))
    monkeypatch.setattr(offline, "read_offline_pin", boundary)
    monkeypatch.setattr(user, "_read_windows_user_value", boundary)
    with pytest.raises(ResponsesTransportError):
        scoped.require_scoped_contract(object())
    boundary.assert_not_called()


@pytest.mark.parametrize("digest", ["", None, "not-a-digest"])
def test_structurally_invalid_digest_rejects_before_candidate_read(monkeypatch, digest):
    scope = proposal()
    object.__setattr__(scope, "credential_sha256", digest)  # Corrupt synthetic object only.
    monkeypatch.setattr(scoped, "_APPROVED_SCOPE", scope)
    reader = Mock(side_effect=AssertionError("incomplete pin must not read"))
    monkeypatch.setattr(offline, "read_offline_pin", reader)
    with pytest.raises(ResponsesTransportError):
        scoped.require_scoped_conditions()
    reader.assert_not_called()


def test_fully_matching_synthetic_pin_still_cannot_issue_acquire_or_construct(pinned, monkeypatch):
    import httpx
    import openai
    from scripts.scoped_live_trial import main, selected_credential_source
    _, scope = pinned
    contract = scope.contract_for("synthetic-store", "smoke-test", "synthetic-conversation")
    assert scoped.require_scoped_contract(contract) == scope
    direct_user_getter = user._read_windows_user_value
    boundary = Mock(side_effect=AssertionError("forbidden real boundary"))
    for module, name in ((offline, "read_offline_pin"), (user, "_read_windows_user_value"),
                         (user, "_query_user_value"), (scoped.ScopedTrialConditions, "verify_credential"),
                         (openai, "OpenAI"), (httpx, "HTTPTransport"),
                         (live.ExecutionIssuer, "_issue"), (live.ExecutionIssuer, "_load"),
                         (live.PreparedRealAuthority, "reserve")):
        monkeypatch.setattr(module, name, boundary)
    registry = Mock()
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setenv("PUELLA_REAL_API_AUTHORIZED", "1")
    monkeypatch.setenv("PUELLA_TRIAL_ROOT", scope.root)
    issuer = live.ExecutionIssuer(RequestBudget(object()))
    source = live.ScopedCredentialAdapter(scope.credentials, boundary, source_id=scoped.WINDOWS_USER_SOURCE)
    for operation in (scoped.initialize_scoped_trial, scoped.issue_scoped_trial,
                      lambda: scoped.compose_scoped_trial(object(), source),
                      lambda: issuer.issue_real(contract), lambda: issuer.load_real(contract),
                      selected_credential_source, lambda: source.acquire(object()),
                      lambda: direct_user_getter(object())):
        with pytest.raises(ResponsesTransportError):
            operation()
    for operation in ("initialize", "issue", "resume"):
        with pytest.raises(SystemExit) as caught:
            main([operation])
        assert caught.value.code == 2
    for seal in (live._require_real_issuance, live._require_real_entry):
        body = ast.parse(inspect.getsource(seal)).body[0].body
        assert len(body) == 1 and ast.unparse(body[0]) == "_deny()"
    boundary.assert_not_called()
    assert registry.mock_calls == []
