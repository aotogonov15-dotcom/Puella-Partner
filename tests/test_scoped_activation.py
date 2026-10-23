"""No real pin/grant/credential/client/network. Synthetic scope + shared Mock only."""

from dataclasses import asdict, FrozenInstanceError, replace
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

from app.smoke import scoped_activation as scoped
from app.smoke.live_execution import SelectedCredentialLease, ScopedCredentialAdapter
from app.smoke.live_admission import CredentialSelection
from app.smoke.responses_transport import ResponsesTransportError, ResponsesWirePlan
from app.smoke.trial import LONG_TEXT
from test_bounded_responses_transport import no_network_or_credentials, paths, binding
from test_bounded_live_admission import accepted, contract
from test_bounded_live_execution import ExecutionSdkProbe, response


def proposal(root="C:/unapproved-synthetic-only/trial"):
    return scoped.ScopedTrialConditions(
        trial_id="a" * 32, root=root, authorization_id="candidate:" + "b" * 32,
        instructions_sha256=sha256(LONG_TEXT.encode()).hexdigest(),
        credentials=CredentialSelection("synthetic-project", "synthetic-key-id"),
        credential_sha256=sha256(b"synthetic-selected-value").hexdigest(),
        conditions_revision="synthetic-scope-r1", not_before="2026-10-20T00:00:00Z",
        expires_at="2026-10-22T00:00:00Z",
        wire=ResponsesWirePlan(2048, 17.5, model="gpt-5-mini",
            endpoint="https://api.openai.com/v1/responses",
            capacity_revision="gpt-5-mini-text-responses-20261020-r1",
            capacity_expires_at="2026-11-19T00:00:00Z", reasoning_effort="minimal",
            truncation="disabled", store=False, sdk_retry=0),
        api="responses", request_format="text-only-responses", max_requests=3,
        configuration_revision=scoped.APPROVED_CONFIGURATION.revision,
        credential_source=scoped.WINDOWS_USER_SOURCE,
        windows_user_identity="S-1-5-21-100-200-300-1001")


def test_explicit_complete_conditions_and_request_without_mock_defaults():
    scope = proposal()
    record = asdict(scope)
    assert scoped.ScopedTrialConditions.from_record(record) == scope
    for field in record:
        with pytest.raises(ResponsesTransportError):
            scoped.ScopedTrialConditions.from_record({k: v for k, v in record.items() if k != field})
    for field in record["wire"]:
        altered = {**record, "wire": {k: v for k, v in record["wire"].items() if k != field}}
        with pytest.raises(ResponsesTransportError):
            scoped.ScopedTrialConditions.from_record(altered)
    with pytest.raises(FrozenInstanceError):
        scope.root = "other"
    c = scope.contract_for("d" * 32, "smoke-test", "e" * 32)
    request = accepted(c)
    wire = request.wire_request.create_kwargs()
    assert wire["instructions"] == LONG_TEXT and len(wire["instructions"]) == 50000
    assert wire["model"] == scope.wire.model and wire["max_output_tokens"] == 2048
    assert scope.wire.sdk_options()["timeout"] == 17.5
    assert scope.wire.sdk_options()["max_retries"] == 0 and wire["store"] is False
    assert c.binding.max_requests == 3
    for changed in (
        replace(c, authorization_id="candidate:" + "c" * 32),
        replace(c, binding=replace(c.binding, root="other")),
        replace(c, binding=replace(c.binding, trial_id="c" * 32)),
        replace(c, binding=replace(c.binding, wire=replace(c.binding.wire, timeout_seconds=30))),
        replace(c, binding=replace(c.binding, wire=replace(c.binding.wire, max_output_tokens=4096))),
        replace(c, credentials=CredentialSelection("other-project", "synthetic-key-id")),
        replace(c, credentials=CredentialSelection("synthetic-project", "other-key")),
        replace(c, conditions_revision="other"),
        replace(c, instructions_sha256="0" * 64),
        replace(c, expires_at="2026-10-23T00:00:00Z"),
    ):
        with pytest.raises(ResponsesTransportError):
            scope.validate_contract(changed)


def test_unapproved_scope_never_inspects_source_or_creates_domain(tmp_path, monkeypatch):
    import openai
    import httpx
    calls = []
    def forbidden(*args, **kwargs):
        calls.append(True)
        pytest.fail("credential/client callback")
    class Hostile:
        def __getattribute__(self, name):
            forbidden()
    monkeypatch.setattr(openai, "OpenAI", forbidden)
    monkeypatch.setattr(httpx, "HTTPTransport", forbidden)
    monkeypatch.setenv("PUELLA_REAL_API_AUTHORIZED", "1")
    monkeypatch.setenv("PUELLA_TRIAL_ROOT", str(tmp_path / "unapproved"))
    for call in (scoped.scoped_paths, scoped.initialize_scoped_trial, scoped.issue_scoped_trial,
                 lambda: scoped.compose_scoped_trial(Hostile(), Hostile()),
                 lambda: scoped.require_scoped_paths(Hostile()),
                 lambda: scoped.require_scoped_contract(Hostile()),
                 lambda: ScopedCredentialAdapter(proposal().credentials, forbidden).acquire(Hostile())):
        with pytest.raises(ResponsesTransportError):
            call()
    from scripts.scoped_live_trial import main
    for operation in ("initialize", "issue", "resume"):
        with pytest.raises(SystemExit) as result:
            main([operation])
        assert result.value.code == 2
    assert calls == [] and not (tmp_path / "unapproved").exists()
    assert scoped._APPROVED_SCOPE is None


def test_real_path_proposal_captures_full_conditions_but_cannot_initialize(tmp_path):
    from app.smoke.live_execution import PreparedRealTrialPaths
    scope = replace(proposal(), root=str(tmp_path / "sealed"), trial_id=uuid4().hex)
    paths = PreparedRealTrialPaths(scope.root, trial_id=scope.trial_id, model=scope.wire.model,
        max_output_tokens=scope.wire.max_output_tokens, scope=scope)
    assert paths.contract["scoped_conditions"] == asdict(scope)
    assert paths.contract["authorization_id"] == "real-prepared:" + scope.trial_id
    assert paths.contract["real_api_authorized"] is False
    with pytest.raises(ResponsesTransportError):
        paths.initialize()
    assert not paths.root.exists() and not paths.authority().directory.exists()


def test_fixed_wire_api_capacity_and_three_slots_cannot_be_relaxed():
    record = asdict(proposal())
    for field, value in dict(model="other", endpoint="https://example.invalid/responses",
        max_output_tokens=32769, timeout_seconds=0, sdk_retry=1, store=True,
        capacity_revision="old", capacity_expires_at="2027-01-01T00:00:00Z",
        reasoning_effort="high", truncation="auto").items():
        with pytest.raises(ResponsesTransportError):
            scoped.ScopedTrialConditions.from_record({**record, "wire": {**record["wire"], field: value}})
    for field, value in dict(api="chat", request_format="chat", max_requests=4,
                             expires_at="2027-01-01T00:00:00Z").items():
        with pytest.raises(ResponsesTransportError):
            scoped.ScopedTrialConditions.from_record({**record, field: value})


def test_dedicated_launcher_is_sealed_in_distinct_processes():
    repo = Path(__file__).resolve().parents[1]
    for args in (("initialize",), ("issue",), ("resume",), ("resume", "--live"),
                 ("resume", "--root", "C:/unapproved-synthetic-only/trial")):
        child = subprocess.run([sys.executable, "-B", "-m", "scripts.scoped_live_trial", *args],
                               cwd=repo, capture_output=True, timeout=10)
        assert child.returncode == 2
        assert child.stdout == b""
        if len(args) == 1:
            assert b"Real API Not Authorized" in child.stderr


def test_trial_delegates_observer_binding_and_failure_custody_to_product_factory(monkeypatch):
    from types import SimpleNamespace
    import scripts.isolated_smoke as smoke
    import app.smoke.live_execution as live
    calls = []
    graph = (object(),)
    def composed(*args, **options):
        calls.append(options["trial_service"])
        return graph
    monkeypatch.setattr(smoke, "compose_smoke", composed)
    monkeypatch.setattr(live, "ProductExecutionObserver", lambda *_: pytest.fail("second observer attachment"))
    service = SimpleNamespace(contract=proposal().contract_for("d" * 32, "smoke-test", "e" * 32))
    assert scoped._compose_execution(object(), object(), service) is graph
    assert calls == [service]
    def failed(*_args, **_options):
        raise RuntimeError("synthetic product factory failure")
    monkeypatch.setattr(smoke, "compose_smoke", failed)
    with pytest.raises(RuntimeError):
        scoped._compose_execution(object(), object(), service)


@pytest.mark.parametrize("value", ["synthetic-selected-value", "wrong-synthetic-value", None])
def test_digest_checks_actual_value_and_lease_is_owned_before_callback(value):
    scope, attempts, calls = proposal(), {}, []
    def populate():
        assert attempts["lease"] is lease
        calls.append(True)
        if value is None:
            raise RuntimeError("synthetic acquisition failure")
        return value
    lease = SelectedCredentialLease._deferred(scope, populate)
    attempts["lease"] = lease
    assert calls == []  # Source callback waits for exact attempt ownership.
    if value == "synthetic-selected-value":
        assert lease.for_sdk() == value
    else:
        with pytest.raises((ResponsesTransportError, RuntimeError)):
            lease.for_sdk()
    assert calls == [True]
    if value:
        assert value not in repr(lease)
    if value != "synthetic-selected-value":
        with pytest.raises(ResponsesTransportError):
            lease.for_sdk()
    assert calls == [True]  # UNKNOWN is not a new acquisition.
    lease.release()
    with pytest.raises(ResponsesTransportError):
        lease.for_sdk()
    with pytest.raises(ResponsesTransportError):
        scope.verify_credential(CredentialSelection("wrong-project", "synthetic-key-id"), "synthetic-selected-value")


def test_reentrant_release_cannot_resurrect_a_deferred_secret():
    scope, calls = proposal(), []
    def populate():
        calls.append(True)
        lease.release()
        return "synthetic-selected-value"
    lease = SelectedCredentialLease._deferred(scope, populate)
    for _ in range(2):
        with pytest.raises(ResponsesTransportError):
            lease.for_sdk()
    assert calls == [True] and lease._value is None


def test_registered_fake_cannot_be_selected_as_real_scope(paths):
    from app.smoke.budget import RequestBudget
    from app.smoke.live_execution import ExecutionIssuer, ExecutionGate
    from test_bounded_live_admission import READY, SELECTION
    c = contract(binding(paths))
    issuer = ExecutionIssuer(RequestBudget(paths))
    fake = issuer.issue_offline(c)
    with pytest.raises(ResponsesTransportError):
        scoped.require_scoped_paths(paths)
    with pytest.raises(ResponsesTransportError):
        issuer.issue_real(c)
    for field in ("store_id", "conversation_id", "character_id"):
        changed = replace(c, binding=replace(c.binding, **{field: "other"}))
        with pytest.raises(Exception):
            ExecutionGate(replace(fake, contract=changed), issuer.budget).consume(accepted(changed), READY, SELECTION)
    assert issuer.budget.inspect_trial() == []


@pytest.mark.parametrize("fault", ["none", "mismatch", "acquisition", "constructor", "close", "stop", "appclose"])
def test_selected_lease_uses_existing_mock_attempt_and_cleanup(paths, monkeypatch, fault):
    """Test-source substitution only; no real adapter/grant/seal is enabled."""
    import openai
    from app.smoke.live_admission import DummyCredentialSource
    from app.services.openai_chat_service import OpenAIChatServiceError, OpenAIChatServiceCancelled
    from test_bounded_responses_transport import snapshot
    scope, callbacks, clients, network, closes = proposal(), [], [], [], []
    cancelled = [False]
    provider = ExecutionSdkProbe(paths, lambda request: (network.append(True), response(request))[1])
    original = openai.OpenAI

    def populate():
        assert provider._attempt.get()["lease"] is lease
        assert provider._attempt.get()["proof"].slot == 1
        callbacks.append(True)
        if fault == "acquisition":
            raise RuntimeError("synthetic acquisition failed")
        if fault == "stop":
            cancelled[0] = True
        if fault == "appclose":
            provider.close_admission()
        return "wrong-synthetic-value" if fault == "mismatch" else "synthetic-selected-value"

    lease = SelectedCredentialLease._deferred(scope, populate)
    # Existing Fake branch permits only the exact Dummy source + HTTP Mock.
    monkeypatch.setattr(DummyCredentialSource, "acquire", lambda *_: lease)
    monkeypatch.setattr(SelectedCredentialLease, "for_http_mock", SelectedCredentialLease.for_sdk, raising=False)

    def construct(**options):
        clients.append(True)
        assert options["api_key"] == "synthetic-selected-value"
        real_close = options["http_client"].close
        closes.append(real_close)
        if fault == "close":
            def failed_close():
                real_close()
                raise RuntimeError("synthetic close return loss")
            options["http_client"].close = failed_close
        if fault == "constructor":
            raise RuntimeError("synthetic partial constructor")
        return original(**options)

    monkeypatch.setattr(openai, "OpenAI", construct)
    try:
        if fault in {"mismatch", "acquisition", "constructor", "stop", "appclose"}:
            with pytest.raises((ResponsesTransportError, OpenAIChatServiceCancelled)):
                provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding), is_cancelled=lambda: cancelled[0])
        else:
            provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
        assert callbacks == [True] and len(provider.budget.inspect_trial()) == 1
        assert len(clients) == (0 if fault in {"mismatch", "acquisition", "stop", "appclose"} else 1)
        assert len(network) == (1 if fault in {"none", "close"} else 0)
        if fault == "close":
            state, = provider._pending_attempts.values()
            assert state["lease"] is lease and state["proof"].slot == 1
            assert lease.for_sdk() == "synthetic-selected-value"
            with pytest.raises(OpenAIChatServiceError):
                provider.admit_content("synthetic", "held draft")
            provider._finish_client_attempt(state)
            assert provider.observe_client_cleanup()[0] == 1 and callbacks == [True]
        else:
            assert provider.observe_client_cleanup()[0] == 0
            with pytest.raises(ResponsesTransportError):
                lease.for_sdk()
    finally:
        for close in closes:
            close()  # Test-only physical cleanup, never a product completion receipt.
