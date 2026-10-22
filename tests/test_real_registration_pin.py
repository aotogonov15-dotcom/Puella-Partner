"""Sealed registration/bootstrap and real-kind load over explicit Mock authority.

No actual User source, fixed authority, Fake registration or SDK is used.
"""
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import json
import os
import subprocess
import sys

import pytest

from app.smoke import live_execution as live, scoped_activation as scoped
from app.smoke.budget import RequestBudget
from app.smoke.responses_transport import ResponsesTransportError
from app.smoke.trial import TrialPaths
from test_bounded_responses_transport import no_network_or_credentials
from test_credential_enrollment import inputs, VALUE
from test_credential_enrollment_wiring import fixed_clock, mock_scope, SID
from test_input_app_close import compose, close, pump
from trusted_pin_mock import install_mock_authority, mock_execution


def mock_real_boundary(monkeypatch, scope=None):
    # These substitutions exist only in tests, never configuration/CLI switches.
    monkeypatch.setattr(live, "_require_real_issuance", Mock())
    monkeypatch.setattr(live, "_require_real_entry", Mock())
    if scope is not None:
        monkeypatch.setattr(scoped, "require_scoped_conditions", Mock(return_value=scope))


def registration_fixture(monkeypatch, tmp_path, callback=None):
    from app.smoke.credential_enrollment import enrollment_proposal, prepare_credential_scope
    from app.models.model_capacity import CapacityClock
    pin, record, selection = inputs()
    record["root"] = str(tmp_path / "root")
    # Independent, complete Mock source pin exists before this caller is made.
    mock_real_boundary(monkeypatch, prepare_credential_scope(pin, record, selection, VALUE))
    monkeypatch.setattr("app.smoke.trial.CAPACITY_CLOCK", CapacityClock(
        wall=lambda: 1792670400.0, steady=lambda: 100))
    holder, acquired = {}, []
    def acquire(proof, lease):
        caller = holder["caller"]
        state = caller._attempt.get()
        assert proof is None and caller._execution_gate is None
        assert caller._pending_attempts[id(state)] is state and state["lease"] is lease
        assert state["request"] is caller._registration_proposal
        assert lease._enrollment_owner == (id(caller), state["identity"])
        acquired.append(lease)
        return callback(caller, state, lease) if callback else VALUE
    source = live.ScopedCredentialAdapter(selection, acquire, source_id=scoped.WINDOWS_USER_SOURCE)
    caller = live.PreparedLiveExecutionTransport.credential_registration_caller(
        pin, record, source, clock=fixed_clock())
    holder["caller"] = caller
    assert caller._registration_proposal == enrollment_proposal(pin, record, selection)
    registered, initializations = {}, []
    def initialize(paths):
        initializations.append(paths)
        registered.update(kind=live.REAL_LEDGER_KIND, real_api_authorized=False,
            store_id="store", conversation_id="c" * 32, character_id="smoke-test", contract=paths.contract)
        return paths
    bootstrap = Mock(side_effect=initialize)
    monkeypatch.setattr(live.PreparedRealTrialPaths, "initialize", lambda paths: bootstrap(paths))
    monkeypatch.setattr(live.PreparedRealTrialPaths, "authority", lambda _: SimpleNamespace(
        registration=lambda: registered))
    return SimpleNamespace(pin=pin, record=record, caller=caller, acquired=acquired,
        source=source, bootstrap=bootstrap, registered=registered, initializations=initializations)


def bootstrap(f):
    return scoped.initialize_scoped_trial(caller=f.caller, pin=f.pin, record=f.record,
        approved_windows_user=SID, observed_windows_user=SID)


def test_new_real_entries_refuse_before_any_input_observation():
    class Hostile:
        def __getattribute__(self, name):
            raise AssertionError("sealed code observed input")
    for call in (
        lambda: live.ExecutionIssuer.resume_real(Hostile()),
        lambda: live.PreparedLiveExecutionTransport.credential_registration_caller(Hostile(), Hostile(), Hostile()),
        lambda: live.PreparedLiveExecutionTransport.bootstrap_credential_registration(
            Hostile(), Hostile(), Hostile(), approved_windows_user=Hostile(), observed_windows_user=Hostile()),
    ):
        with pytest.raises(ResponsesTransportError):
            call()
    assert scoped._APPROVED_SCOPE is None


def test_registration_without_grant_owns_lease_and_bootstraps_once(tmp_path, monkeypatch):
    f = registration_fixture(monkeypatch, tmp_path)
    forbidden = Mock(side_effect=AssertionError("registration must not issue, spend or construct SDK"))
    monkeypatch.setattr(live.ExecutionIssuer, "_issue", forbidden)
    monkeypatch.setattr(RequestBudget, "reserve_trial", forbidden)
    result = bootstrap(f)
    result.scope.verify_credential(f.source.selection, VALUE)
    assert f.caller._execution_gate is None and len(f.acquired) == 1
    assert f.acquired[0]._value is None and f.caller.observe_client_cleanup()[0] == 0
    assert not f.caller.accepts_new_requests and f.caller._registration_started
    with pytest.raises(ResponsesTransportError):
        bootstrap(f)
    with pytest.raises(ResponsesTransportError):
        f.caller.stream_snapshot_with_metrics(object())
    with pytest.raises(ResponsesTransportError):
        f.caller._acquire_client()
    f.bootstrap.assert_called_once()
    forbidden.assert_not_called()


def test_registration_factory_needs_independent_complete_source_pin(monkeypatch):
    pin, record, selection = inputs()
    source = live.ScopedCredentialAdapter(selection, Mock(), source_id=scoped.WINDOWS_USER_SOURCE)
    mock_real_boundary(monkeypatch)  # Both seals substituted, source pin still None.
    with pytest.raises(ResponsesTransportError):
        live.PreparedLiveExecutionTransport.credential_registration_caller(pin, record, source, clock=fixed_clock())
    source._acquire_value.assert_not_called()
    with pytest.raises(ResponsesTransportError):
        scoped.initialize_scoped_trial()  # The legacy no-caller shortcut stays closed.


def test_registered_dummy_value_must_match_independent_source_digest(tmp_path, monkeypatch):
    f = registration_fixture(monkeypatch, tmp_path, lambda *_: "different-synthetic-value")
    with pytest.raises(ResponsesTransportError):
        bootstrap(f)
    assert len(f.acquired) == 1 and f.acquired[0]._value is None
    f.bootstrap.assert_not_called()


@pytest.mark.parametrize("change", ["trial", "authorization", "project", "credential", "user", "expired"])
def test_registration_mismatch_never_acquires_or_bootstraps(tmp_path, monkeypatch, change):
    f = registration_fixture(monkeypatch, tmp_path)
    if change in {"project", "credential"}:
        key = "project_id" if change == "project" else "key_selection_id"
        f.source.selection = replace(f.source.selection, **{key: "other"})
    elif change == "trial":
        f.record["trial_id"] = "f" * 32
    elif change == "authorization":
        f.record["authorization_id"] = "candidate:" + "f" * 32
    elif change == "expired":
        f.caller.admission_clock = fixed_clock(f.caller.contract.expires_at)
    with pytest.raises(ResponsesTransportError):
        if change == "user":
            f.caller.bootstrap_credential_registration(f.pin, f.record,
                approved_windows_user=SID, observed_windows_user=SID + "0")
        else:
            bootstrap(f)
    assert not f.acquired
    f.bootstrap.assert_not_called()


@pytest.mark.parametrize("change", ["attempt", "request", "lease", "retired", "cleanup", "close", "source"])
def test_registration_owner_change_during_acquisition_refuses_publication(tmp_path, monkeypatch, change):
    def callback(caller, state, lease):
        if change == "attempt":
            caller._attempt.set(dict(state))
        elif change == "request":
            state["request"] = replace(state["request"])
        elif change == "lease":
            lease._enrollment_owner = (id(caller), object())
        elif change == "retired":
            caller._pending_attempts.pop(id(state))
        elif change == "cleanup":
            caller._finish_client_attempt(state)
            assert state["enrollment_cleanup_requested"]
        elif change == "close":
            caller.close_admission()
        else:
            caller._credential_source = live.ScopedCredentialAdapter(lease.selection, lambda *_: VALUE)
        return VALUE
    f = registration_fixture(monkeypatch, tmp_path, callback)
    with pytest.raises(ResponsesTransportError):
        bootstrap(f)
    f.bootstrap.assert_not_called()
    assert len(f.acquired) == 1


def test_bootstrap_reentry_and_return_loss_never_reacquire_or_reissue(tmp_path, monkeypatch):
    f = registration_fixture(monkeypatch, tmp_path)
    original = f.bootstrap.side_effect
    def return_loss(paths):
        with pytest.raises(ResponsesTransportError):
            bootstrap(f)
        original(paths)
        raise OSError("synthetic bootstrap COMMIT return loss")
    f.bootstrap.side_effect = return_loss
    for _ in range(2):
        with pytest.raises(ResponsesTransportError):
            bootstrap(f)
    assert len(f.acquired) == f.bootstrap.call_count == 1
    assert f.registered and not f.caller.accepts_new_requests


@pytest.mark.parametrize("fault", ["partial", "character", "contract", "cleanup", "project", "request", "expired"])
def test_incomplete_registration_or_cleanup_during_bootstrap_is_not_success(tmp_path, monkeypatch, fault):
    f = registration_fixture(monkeypatch, tmp_path)
    original = f.bootstrap.side_effect
    def initialize(paths):
        original(paths)
        if fault == "partial":
            del f.registered["store_id"]
        elif fault == "character":
            f.registered["character_id"] = "other"
        elif fault == "contract":
            f.registered["contract"] = {}
        elif fault == "cleanup":
            state = f.caller._attempt.get()
            f.caller._finish_client_attempt(state)
            assert state["registration_active"] and state["enrollment_cleanup_requested"]
        elif fault == "project":
            f.source.selection = replace(f.source.selection, project_id="other")
        elif fault == "request":
            f.caller._registration_proposal = replace(f.caller._registration_proposal)
        else:
            f.caller.admission_clock = fixed_clock(f.caller.contract.expires_at)
    f.bootstrap.side_effect = initialize
    with pytest.raises(ResponsesTransportError):
        bootstrap(f)
    assert f.bootstrap.call_count == len(f.acquired) == 1 and not f.caller.accepts_new_requests


def test_fresh_store_bootstrap_uses_existing_owners_and_registration(tmp_path, monkeypatch, qapp):
    """Actual fresh Store/Settings/UTF-8 readback, with registry observations Mocked."""
    from scripts.bounded_trial_initialize import finish
    from app.smoke.authority import identity
    f = registration_fixture(monkeypatch, tmp_path)
    monkeypatch.setattr(live.PreparedRealTrialPaths, "initialize", TrialPaths.initialize)
    external = tmp_path / "mock-registry-observation"
    begins, prepared_paths = [], []
    def authority_for(paths):
        def begin():
            assert not begins  # Mock exclusive registration, never OfflineAuthority.begin.
            begins.append(paths)
            external.mkdir()
            (external / "mock-budget").write_bytes(b"inert Mock identity")
        def registered():
            data = json.loads((external / "registered.json").read_bytes())
            assert (paths.root / paths.REGISTRATION).read_bytes() == RequestBudget._bytes(data)
            paths.verify_registration(data)
            return data
        return SimpleNamespace(kind=live.REAL_LEDGER_KIND, begin=begin,
            directory=external, registered=external / "registered.json",
            external=SimpleNamespace(budget=external / "mock-budget"),
            preparation=lambda: None, registration=registered, inspect=lambda: [])
    monkeypatch.setattr(live.PreparedRealTrialPaths, "authority", authority_for)
    def child(command, **options):
        paths = begins[0]
        assert command[-3:] == [str(paths.root), paths.identity, "4096"]
        prepared_paths.append(paths)
        finish(paths)  # Same bootstrap function, explicit in-process Mock child.
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(subprocess, "run", child)
    result = bootstrap(f)
    registration = result.authority().registration()
    assert len(begins) == len(prepared_paths) == 1
    assert registration["binding"] == result.registration_snapshot(empty=True)
    assert registration["store_id"] != "unregistered" and len(registration["conversation_id"]) == 32
    assert identity(result.database) and f.caller.observe_client_cleanup()[0] == 0
    data = json.loads((result.characters / "smoke-test.json").read_text(encoding="utf-8"))
    assert data["detailed_prompt"].encode("utf-8") == TrialPaths.character()["detailed_prompt"].encode("utf-8")
    assert len(data["detailed_prompt"]) == 50_000


@pytest.mark.parametrize("unknown", [False, True])
def test_registration_release_outcome_stays_in_existing_appclose_owner(tmp_path, monkeypatch, compose, unknown):
    f = registration_fixture(monkeypatch, tmp_path)
    release, calls = live.SelectedCredentialLease.release, []
    def observed(lease):
        state = f.caller._attempt.get()
        assert state["release_started"]
        calls.append(lease)
        release(lease)
        if unknown:
            raise OSError("synthetic release return loss")
    monkeypatch.setattr(live.SelectedCredentialLease, "release", observed)
    if unknown:
        with pytest.raises(ResponsesTransportError):
            bootstrap(f)
        state = next(iter(f.caller._pending_attempts.values()))
        assert state["release_unknown"] and state["lease"] is calls[0]
        for _ in range(3):
            f.caller._finish_client_attempt(state)
        f.bootstrap.assert_not_called()
    else:
        bootstrap(f)
    assert len(calls) == 1
    h = compose()
    h.env.adapter.service = f.caller
    close(h)
    pump(h)
    if unknown:
        assert h.env.adapter.observe_shutdown().pending_cleanup == 1 and not h.app.quit_calls
    else:
        pump(h, lambda: h.app.quit_calls == 1)
        assert h.participant.observe().settled


def real_resume_fixture(tmp_path, monkeypatch, rows=None):
    _, scope = mock_scope()
    scope = replace(scope, root=str(tmp_path / "root"))
    mock_real_boundary(monkeypatch, scope)
    f = install_mock_authority(monkeypatch, Path(scope.root), scope, rows=rows, real_domain=True)
    return scope, f


def test_real_kind_registry_pin_load_uses_same_grant_and_spends(tmp_path, monkeypatch):
    rows = [(n, f"mock-{n}", "c" * 32, "store") for n in (1, 2)]
    scope, f = real_resume_fixture(tmp_path, monkeypatch, rows)
    before = f.paths.contract.copy(), f.target.read_bytes(), f.rows[:]
    loaded, issuer, grant = live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
    assert loaded == scope and grant == f.grant and grant.issued_at == "2026-10-22T01:00:00Z"
    assert type(issuer.budget.paths) is live.PreparedRealTrialPaths
    assert issuer.budget.paths.scope == scope and issuer.load_real(grant.contract) == grant
    assert before == (f.paths.contract, f.target.read_bytes(), f.rows)
    f.forbidden.assert_not_called()


def test_real_kind_two_plus_one_across_pid_keeps_original_authorization(tmp_path, monkeypatch, compose):
    from app.models.character_profile import CharacterProfile
    from test_bounded_responses_transport import snapshot
    scope, f = real_resume_fixture(tmp_path, monkeypatch, [])
    loaded, issuer, grant = live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
    provider = mock_execution(loaded, issuer, grant, f)
    instructions = CharacterProfile(**TrialPaths.character()).build_instructions()
    for number in (1, 2):
        provider.stream_snapshot_with_metrics(replace(snapshot(grant.contract.binding, number), instructions=instructions))
    for number, client in enumerate(provider.clients, 1):
        assert client.calls[0]["instructions"].encode("utf-8") == instructions.encode("utf-8")
        assert len(client.calls[0]["input"]) == number * 2 - 1
        client.close.assert_called_once()
    h = compose()
    h.env.adapter.service = provider
    close(h)
    pump(h, lambda: h.app.quit_calls == 1)
    assert h.participant.observe().settled and provider.observe_client_cleanup()[0] == 0
    source = tmp_path / "mock-registry-source.json"
    source.write_text(json.dumps(dict(scope=asdict(scope), rows=f.rows, issued_at=grant.issued_at)), encoding="utf-8")
    child = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("real_pin_resume_probe.py")), str(source)],
        capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert child.returncode == 0, child.stderr
    facts = json.loads(child.stdout.strip().splitlines()[-1])
    assert facts["pid"] != os.getpid() and facts["spent_before"] == 2 and facts["spent_after"] == 3
    assert facts["history_pairs"] == 2 and facts["fourth_refused"] and facts["cleanup_pending"] == 0
    assert facts["scope"] == asdict(scope) and facts["issued_at"] == grant.issued_at
    assert facts["issuance"] == facts["sdk"] == 0
    f.forbidden.assert_not_called()


def test_offline_registry_fixture_cannot_be_loaded_as_real_even_in_mock_boundary(tmp_path, monkeypatch):
    _, scope = mock_scope()
    scope = replace(scope, root=str(tmp_path / "root"))
    f = install_mock_authority(monkeypatch, Path(scope.root), scope, rows=[])
    mock_real_boundary(monkeypatch, scope)
    with pytest.raises(ResponsesTransportError):
        live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
    f.forbidden.assert_not_called()


@pytest.mark.parametrize("fault", ["scope", "project", "credential", "store", "conversation", "authorization",
    "expired", "pin_missing", "partial", "anchor", "fake_kind", "issued_shift", "revision", "ledger"])
def test_real_kind_resume_rejects_untrusted_or_changed_pin(tmp_path, monkeypatch, fault):
    scope, f = real_resume_fixture(tmp_path, monkeypatch, [(1, "mock", "c" * 32, "store")])
    if fault == "scope":
        f.paths.contract["scoped_conditions"] = asdict(scope)
    elif fault in {"project", "credential"}:
        key = "project_id" if fault == "project" else "key_selection_id"
        f.preparation["contract"]["scoped_conditions"]["credentials"][key] = "other"
    elif fault in {"store", "conversation"}:
        f.registration[fault + "_id"] = "f" * 32
    elif fault == "authorization":
        f.preparation["contract"]["scoped_conditions"]["authorization_id"] = "candidate:" + "f" * 32
    elif fault == "expired":
        f.clock = fixed_clock(scope.expires_at)
    elif fault == "pin_missing":
        del f.preparation["contract"]["scoped_conditions"]
    elif fault == "partial":
        f.target.with_suffix(".pending").write_bytes(b"partial")
    elif fault == "anchor":
        del f.preparation["execution_authorization"]
    elif fault in {"fake_kind", "issued_shift"}:
        data = json.loads(f.target.read_bytes())
        if fault == "fake_kind":
            data.update(kind="offline-execution-rehearsal-v1", real_api_authorized=False)
        else:
            data["issued_at"] = "2026-10-22T02:00:00Z"
        f.target.write_bytes(RequestBudget._bytes(data))
    elif fault == "revision":
        f.preparation["contract"]["scoped_conditions"]["wire"]["capacity_revision"] = "other"
    else:
        monkeypatch.setattr(live.LedgerIdentity, "capture", Mock(return_value=replace(f.ledger, directory="other")))
    with pytest.raises(ResponsesTransportError):
        live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
    assert len(f.rows) == 1
    f.forbidden.assert_not_called()


def test_compose_loads_registry_pin_before_attaching_execution(tmp_path, monkeypatch):
    scope, f = real_resume_fixture(tmp_path, monkeypatch, [])
    monkeypatch.setattr(live.PreparedRealTrialPaths, "reopen", lambda paths: paths)
    monkeypatch.setattr(RequestBudget, "inspect_trial", lambda _: f.rows[:])
    monkeypatch.setattr(live, "AdmissionClock", fixed_clock)
    service = []
    monkeypatch.setattr(scoped, "_compose_execution", lambda app, paths, provider: service.append(provider) or paths)
    source = live.ScopedCredentialAdapter(scope.credentials, Mock(), source_id=scope.credential_source)
    paths = scoped.compose_scoped_trial(object(), source)
    assert paths.scope == scope and service[0]._execution_gate.authorization == f.grant
    source._acquire_value.assert_not_called()
    f.forbidden.assert_not_called()
