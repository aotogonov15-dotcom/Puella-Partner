"""No real key lookup, grants, client or network: dummy values + Mock accessor."""
from dataclasses import asdict, FrozenInstanceError, replace
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import traceback
from unittest.mock import Mock

import pytest

from app.models.character_profile import CharacterProfile
from app.models.model_capacity import CAPACITY
from app.smoke import scoped_activation as scoped
from app.smoke import windows_user_credential as user_source
from app.smoke.live_admission import CredentialSelection, DummyCredentialSource
from app.smoke.live_execution import SelectedCredentialLease
from app.smoke.responses_transport import ResponsesTransportError
from app.smoke.trial import LONG_TEXT, TrialPaths
from test_bounded_live_admission import accepted
from test_bounded_live_execution import ExecutionSdkProbe, response
from test_bounded_responses_transport import no_network_or_credentials, paths, snapshot
from test_scoped_activation import proposal


def candidate_scope():
    return replace(proposal(), wire=scoped.APPROVED_CONFIGURATION.wire,
        instructions_sha256=sha256(CharacterProfile(**TrialPaths.character()).build_instructions().encode()).hexdigest())


def test_agreed_candidate_is_immutable_complete_and_does_not_fill_real_identities():
    config = scoped.APPROVED_CONFIGURATION
    assert (config.provider, config.api, config.request_format) == ("OpenAI", "responses", "text-only-responses")
    assert (config.wire.model, config.wire.endpoint, config.wire.max_output_tokens,
            config.wire.timeout_seconds) == ("gpt-5-mini", "https://api.openai.com/v1/responses", 4096, 60)
    assert (config.wire.reasoning_effort, config.wire.truncation,
            config.wire.store, config.wire.sdk_retry) == ("minimal", "disabled", False, 0)
    assert config.wire.capacity_revision == CAPACITY.revision
    assert config.wire.capacity_expires_at == CAPACITY.expires_at
    assert CAPACITY.output_reservation == 32768
    assert (config.max_requests, config.character_characters, config.restart_after_sends) == (3, 50000, 2)
    assert config.conversation == "same-registered-conversation"
    assert config.restart == "normal-appclose-then-distinct-pid"
    assert config.speech == "fake-tts-fake-media" and config.planning_budget_usd == 1
    assert config.project_display_name == "Default project"
    assert config.credential_source == scoped.WINDOWS_USER_SOURCE
    assert scoped._APPROVED_SCOPE is None
    for name in ("trial_id", "root", "authorization_id", "credentials", "credential_sha256", "not_before", "expires_at"):
        assert not hasattr(config, name)
    with pytest.raises(FrozenInstanceError):
        config.max_requests = 4
    scope = candidate_scope()
    config.validate_scope(scope)
    c = scope.contract_for("d" * 32, "smoke-test", "e" * 32)
    scope.validate_contract(c)
    request = accepted(c)
    request = replace(request, wire_request=replace(request.wire_request,
        snapshot=replace(request.wire_request.snapshot,
                         instructions=CharacterProfile(**TrialPaths.character()).build_instructions())))
    from app.smoke.live_admission import AdmissionClock
    now = datetime.fromisoformat("2026-10-21T09:00:00+09:00").timestamp()
    request.validate(AdmissionClock(wall=lambda: now, steady=lambda: 100))
    assert request.wire_request.create_kwargs()["max_output_tokens"] == 4096
    assert LONG_TEXT in request.wire_request.create_kwargs()["instructions"]
    assert request.wire_request.binding.wire == config.wire
    assert c.binding.wire.sdk_options()["timeout"] == 60


@pytest.mark.parametrize("field", ["timeout", "cap", "model", "endpoint", "revision", "source", "instructions"])
def test_eventual_scope_must_match_agreed_candidate(field):
    record = asdict(candidate_scope())
    if field in {"timeout", "cap", "model", "endpoint"}:
        name, value = dict(timeout=("timeout_seconds", 30), cap=("max_output_tokens", 2048),
                           model=("model", "other"), endpoint=("endpoint", "https://example.invalid"))[field]
        record["wire"][name] = value
    else:
        name, value = dict(revision=("configuration_revision", "other"),
                           source=("credential_source", "process-environment:OPENAI_API_KEY"),
                           instructions=("instructions_sha256", "0" * 64))[field]
        record[name] = value
    with pytest.raises(ResponsesTransportError):
        scoped.APPROVED_CONFIGURATION.validate_scope(scoped.ScopedTrialConditions.from_record(record))


def test_missing_real_identity_fields_cannot_inherit_candidate_defaults():
    record = asdict(candidate_scope())
    for name in record:
        with pytest.raises(ResponsesTransportError):
            scoped.ScopedTrialConditions.from_record({k: v for k, v in record.items() if k != name})
    for name in ("project_id", "key_selection_id"):
        with pytest.raises(ResponsesTransportError):
            scoped.ScopedTrialConditions.from_record({**record, "credentials": {**record["credentials"], name: ""}})


def test_even_matching_candidate_pin_cannot_open_seals_or_access_user_key(monkeypatch, tmp_path):
    import openai
    import httpx
    from app.smoke import live_execution as live
    from scripts.scoped_live_trial import main, selected_credential_source
    calls = Mock(side_effect=AssertionError("forbidden real entry"))
    monkeypatch.setattr(scoped, "_APPROVED_SCOPE", candidate_scope())  # Data-only synthetic pin; no grant.
    monkeypatch.setattr(user_source, "_read_windows_user_value", calls)
    monkeypatch.setattr(openai, "OpenAI", calls)
    monkeypatch.setattr(httpx, "HTTPTransport", calls)
    monkeypatch.setenv("PUELLA_REAL_API_AUTHORIZED", "1")
    monkeypatch.setenv("PUELLA_TRIAL_TIMEOUT", "60")
    # Old proposals lack the offline revision/24h/registered-candidate match.
    # A complete-looking synthetic source object no longer skips that check.
    monkeypatch.setattr(scoped, "__file__", str(tmp_path / "app/smoke/scoped_activation.py"))
    # Model this fixture's missing independent candidate without launching an
    # unguarded Git process or reading the actual protected candidate.
    from app.smoke import offline_identity_pin as pinning
    missing = Mock(side_effect=pinning.OfflinePinError())
    monkeypatch.setattr(pinning, "read_offline_pin", missing)
    with pytest.raises(ResponsesTransportError):
        scoped.require_scoped_conditions()
    for call in (live._require_real_entry, live._require_real_issuance,
                 scoped.initialize_scoped_trial, scoped.issue_scoped_trial, selected_credential_source):
        with pytest.raises(ResponsesTransportError):
            call()
    for operation in ("initialize", "issue", "resume"):
        with pytest.raises(SystemExit) as result:
            main([operation])
        assert result.value.code == 2
    calls.assert_not_called()
    missing.assert_called_once_with(tmp_path)


def test_actual_user_accessor_direct_entry_is_sealed_before_registry_import(monkeypatch):
    registry = Mock()
    monkeypatch.setitem(sys.modules, "winreg", registry)
    with pytest.raises(ResponsesTransportError):
        user_source._read_windows_user_value(object())
    assert registry.mock_calls == []


@pytest.mark.parametrize("fault", ["none", "missing", "empty", "kind", "open", "query", "close"])
def test_exact_windows_user_accessor_uses_only_mock_hkcu_and_closes(fault, monkeypatch):
    """No actual winreg API executes, including existence checks."""
    dummy = "synthetic-windows-user-value"
    handle = Mock()
    registry = SimpleNamespace(HKEY_CURRENT_USER=object(), KEY_QUERY_VALUE=1, REG_SZ=1,
        OpenKey=Mock(return_value=handle), QueryValueEx=Mock(return_value=(dummy, 1)), CloseKey=Mock())
    if fault == "missing":
        registry.QueryValueEx.side_effect = FileNotFoundError(dummy)
    elif fault == "query":
        registry.QueryValueEx.side_effect = PermissionError(dummy)
    elif fault == "open":
        registry.OpenKey.side_effect = OSError(dummy)
    elif fault == "close":
        registry.CloseKey.side_effect = OSError(dummy)
    elif fault == "empty":
        registry.QueryValueEx.return_value = ("", 1)
    elif fault == "kind":
        registry.QueryValueEx.return_value = (dummy, 2)  # No REG_EXPAND_SZ expansion.
    lease = SelectedCredentialLease._deferred(candidate_scope(), None)
    if fault == "none":
        assert user_source._query_user_value(lease, registry) == dummy
    else:
        with pytest.raises(ResponsesTransportError) as caught:
            user_source._query_user_value(lease, registry)
        assert dummy not in "".join(traceback.format_exception(caught.value))
    registry.OpenKey.assert_called_once_with(registry.HKEY_CURRENT_USER, "Environment", 0, 1)
    if fault != "open":
        registry.QueryValueEx.assert_called_once_with(handle, "OPENAI_API_KEY")
    if fault == "close":
        assert lease._source_resource[0] is handle
        with pytest.raises(ResponsesTransportError):
            lease.release()
    else:
        lease.release()
        assert lease._source_resource is None
    assert registry.CloseKey.call_count == (0 if fault == "open" else 1)
    if fault != "open":
        registry.CloseKey.assert_called_once_with(handle)
    assert dummy not in repr(registry.OpenKey.call_args)


@pytest.mark.parametrize("value", ["synthetic-selected-value", "other-synthetic-value", "", None])
def test_dummy_digest_and_identity_are_independent_of_project_display_name(value):
    scope = candidate_scope()
    for selection in (scope.credentials, CredentialSelection("other-project", scope.credentials.key_selection_id),
                      CredentialSelection(scope.credentials.project_id, "other-credential")):
        if selection == scope.credentials and value == "synthetic-selected-value":
            scope.verify_credential(selection, value)
        else:
            with pytest.raises(ResponsesTransportError):
                scope.verify_credential(selection, value)
    changed = replace(scope, trial_id="c" * 32)
    with pytest.raises(ResponsesTransportError):
        scope.validate_contract(changed.contract_for("d" * 32, "smoke-test", "e" * 32))
    with pytest.raises(ResponsesTransportError):
        replace(scope, credential_sha256="0" * 64).verify_credential(scope.credentials, "synthetic-selected-value")
    lease = SelectedCredentialLease._deferred(scope, lambda: value)
    lease.selection = CredentialSelection("other-project", scope.credentials.key_selection_id)
    with pytest.raises(ResponsesTransportError):
        lease.for_sdk()
    lease.release()


def test_malformed_dummy_secret_is_redacted_and_cannot_be_reacquired():
    scope, calls = candidate_scope(), []
    secret = "synthetic-sensitive-prefix" + "\ud800"
    def populate():
        calls.append(True)
        return secret
    lease = SelectedCredentialLease._deferred(scope, populate)
    for _ in range(2):
        with pytest.raises(ResponsesTransportError) as caught:
            lease.for_sdk()
        assert "synthetic-sensitive-prefix" not in "".join(traceback.format_exception(caught.value))
    assert calls == [True]
    lease.release()


def test_accessor_cancellation_stays_cancelled_without_secret_chain():
    from app.services.openai_chat_service import OpenAIChatServiceCancelled
    scope, calls = candidate_scope(), []
    def populate():
        calls.append(True)
        raise OpenAIChatServiceCancelled() from RuntimeError("synthetic-sensitive-prefix")
    lease = SelectedCredentialLease._deferred(scope, populate)
    with pytest.raises(OpenAIChatServiceCancelled) as caught:
        lease.for_sdk()
    assert "synthetic-sensitive-prefix" not in "".join(traceback.format_exception(caught.value))
    with pytest.raises(ResponsesTransportError):
        lease.for_sdk()
    assert calls == [True]
    lease.release()


@pytest.mark.parametrize("fault", ["none", "mismatch", "exception", "constructor", "close", "source_close"])
def test_mock_user_accessor_runs_only_inside_owned_spent_lease(paths, monkeypatch, fault):
    import openai
    scope, calls, network, clients, closes = candidate_scope(), [], [], [], []
    provider = ExecutionSdkProbe(paths, lambda r: (network.append(True), response(r))[1],
                                 wire=scoped.APPROVED_CONFIGURATION.wire)
    scope = replace(scope, credentials=provider.conditions.credentials)
    def accessor(owned_lease):
        state = provider._attempt.get()
        assert state["lease"] is owned_lease is lease and state["proof"].slot == 1
        assert len(provider.budget.inspect_trial()) == 1
        calls.append(True)
        if fault == "source_close":
            def broken_close(_):
                raise OSError("synthetic-selected-value")
            lease._retain_source_resource(object(), broken_close)
            lease._close_source_resource()
        if fault == "exception":
            raise OSError("synthetic-selected-value")
        return "wrong-synthetic-value" if fault == "mismatch" else "synthetic-selected-value"
    # Test-source substitution: Fake grant, exact Dummy source, HTTP Mock. Never
    # open a seal, enroll a real digest, or invoke an actual registry accessor.
    monkeypatch.setattr(user_source, "_read_windows_user_value", accessor)
    lease = SelectedCredentialLease._deferred(scope, lambda: user_source._read_windows_user_value(lease))
    monkeypatch.setattr(DummyCredentialSource, "acquire", lambda *_: lease)
    monkeypatch.setattr(SelectedCredentialLease, "for_http_mock", SelectedCredentialLease.for_sdk, raising=False)
    original = openai.OpenAI
    def constructor(**options):
        clients.append(True)
        assert options["api_key"] == "synthetic-selected-value" and options["timeout"] == 60
        close = options["http_client"].close
        closes.append(close)
        if fault == "constructor":
            raise RuntimeError("synthetic-selected-value")
        if fault == "close":
            def broken():
                close()
                raise OSError("synthetic-selected-value")
            options["http_client"].close = broken
        return original(**options)
    monkeypatch.setattr(openai, "OpenAI", constructor)
    try:
        if fault in {"mismatch", "exception", "constructor", "source_close"}:
            with pytest.raises(ResponsesTransportError) as caught:
                provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
            assert "synthetic-selected-value" not in "".join(traceback.format_exception(caught.value))
        else:
            provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
        assert calls == [True]
        assert len(clients) == (0 if fault in {"mismatch", "exception", "source_close"} else 1)
        assert len(network) == (1 if fault in {"none", "close"} else 0)
        if fault in {"close", "source_close"}:
            state, = provider._pending_attempts.values()
            assert state["lease"] is lease and state["proof"].slot == 1
            assert provider.observe_client_cleanup()[0] == 1
        else:
            assert provider.observe_client_cleanup()[0] == 0
            with pytest.raises(ResponsesTransportError):
                lease.for_sdk()
    finally:
        for close in closes:
            close()  # Test cleanup does not complete the product's lost receipt.


@pytest.mark.parametrize("mode", ["conversation", "denied"])
def test_approved_candidate_distinct_pid_fake_product_e2e(paths, mode):
    repo = Path(__file__).resolve().parents[1]
    reports = []
    for step in (("first", "resume") if mode == "conversation" else ("execution-denied",)):
        child = subprocess.run([sys.executable, "-B", str(repo / "tests/approved_configuration_probe.py"),
            step, str(paths.root), paths.identity], cwd=repo, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=45)
        assert child.returncode == 0, (step, child.returncode, child.stdout[-1000:], child.stderr[-2500:])
        reports.append(json.loads(child.stdout.strip().splitlines()[-1]))
    if mode == "conversation":
        first, resumed = reports
        assert first["pid"] != resumed["pid"]
        assert first["store"] == resumed["store"] and first["conversation"] == resumed["conversation"]
        assert first["request_history"] == [0, 1] and resumed["request_history"] == [2]
        assert first["voices"] == first["clients_closed"] == first["leases_released"] == 2
        assert resumed["voices"] == resumed["clients_closed"] == resumed["leases_released"] == 1
        assert resumed["draft_preserved"] and all(r["final_only"] and r["stop"] for r in reports)
    else:
        assert reports[0]["accepted_terminal_preserved"] and reports[0]["draft_preserved"]
        assert reports[0]["clients_closed"] == reports[0]["leases_released"] == reports[0]["voices"] == 0
    assert all(r["wire_timeout_seconds"] == 60 and r["normal_appclose"] and r["physical_return"] for r in reports)
