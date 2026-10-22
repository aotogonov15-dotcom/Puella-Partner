"""Trusted Mock registry source -> exact grant load; no Fake registration."""
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock
from contextlib import contextmanager
import sqlite3

import pytest

from app.smoke import live_execution as live
from app.smoke import scoped_activation as scoped
from app.smoke.budget import RequestBudget
from app.smoke.responses_transport import ResponsesTransportError
from test_bounded_responses_transport import no_network_or_credentials
from test_credential_enrollment_wiring import mock_scope, fixed_clock
from trusted_pin_mock import install_mock_authority, mock_execution, ORIGINAL_ISSUE
from test_input_app_close import compose, close, pump


def seeded(tmp_path, monkeypatch, *, issued_at="2026-10-22T01:00:00Z"):
    _, scope = mock_scope()
    root = tmp_path / "root"
    scope = replace(scope, root=str(root))
    rows = [(n, f"mock-request-{n}", "c" * 32, "store") for n in (1, 2)]
    return scope, install_mock_authority(monkeypatch, root, scope, rows=rows, issued_at=issued_at)


def test_real_registry_anchor_is_sealed_before_record_or_registry_observation():
    class Hostile:
        def __getattribute__(self, name):
            raise AssertionError("sealed path inspected input")
    authority = object.__new__(live.PreparedRealAuthority)
    with pytest.raises(ResponsesTransportError):
        authority.bind_execution(Hostile(), Hostile())


def test_registry_supplies_full_mock_pin_without_caller_candidate_or_reissuance(tmp_path, monkeypatch):
    scope, f = seeded(tmp_path, monkeypatch)
    before = f.paths.contract.copy(), f.target.read_bytes(), f.file.read_bytes(), f.rows[:]
    loaded, issuer, grant = live.ExecutionIssuer.resume_offline(f.paths, clock=f.clock)
    assert loaded == scope and grant == f.grant and grant.issued_at == "2026-10-22T01:00:00Z"
    assert grant.real_api_authorized is False and scoped._APPROVED_SCOPE is None
    assert issuer.budget.paths.contract["scoped_conditions"] == asdict(scope)
    assert issuer.load_offline(grant.contract) == grant and len(f.rows) == 2
    assert before == (f.paths.contract, f.target.read_bytes(), f.file.read_bytes(), f.rows)
    f.forbidden.assert_not_called()


@pytest.mark.parametrize("issued_at", [None, "2026-10-22T01:00:00Z"])
def test_registration_record_validation_preserves_legacy_and_timestamp_formats(tmp_path, monkeypatch, issued_at):
    scope, f = seeded(tmp_path, monkeypatch, issued_at=issued_at)
    f.paths.contract["scoped_conditions"] = asdict(scope)
    live.validate_execution_record(f.paths.authority(), f.registration)
    issuer = live.ExecutionIssuer(RequestBudget(f.paths), clock=f.clock)
    assert issuer.load_offline(f.grant.contract) == f.grant
    data = json.loads(f.target.read_bytes())
    assert ("issued_at" in data) == (issued_at is not None)
    f.forbidden.assert_not_called()


def test_arbitrary_settings_or_candidate_cannot_replace_unknown_registry(tmp_path, monkeypatch):
    scope, f = seeded(tmp_path, monkeypatch)
    monkeypatch.setenv("PUELLA_TRIAL_PIN", json.dumps(asdict(scope)))
    (tmp_path / "candidate.json").write_text(json.dumps(asdict(scope)), encoding="utf-8")
    f.registry.execute.return_value.fetchone.side_effect = lambda: None
    with pytest.raises(ResponsesTransportError):
        live.ExecutionIssuer.resume_offline(f.paths, clock=f.clock)
    assert scoped._APPROVED_SCOPE is None
    f.forbidden.assert_not_called()


@pytest.mark.parametrize("fault", ["missing", "incomplete", "corrupt", "tampered_copy", "project", "credential",
    "digest", "trial", "root", "authorization", "store", "conversation", "character", "capacity", "expired",
    "pending", "grant_missing", "grant_tampered", "real_kind", "ledger", "no_issued_at", "issued_before",
    "issued_expiry", "issued_shift", "anchor_missing", "anchor_changed", "candidate", "registry_unknown", "caller_scope"])
def test_resume_refuses_partial_tampered_foreign_or_untrusted_sources(tmp_path, monkeypatch, fault):
    scope, f = seeded(tmp_path, monkeypatch, issued_at=None if fault == "no_issued_at" else "2026-10-22T01:00:00Z")
    source = f.preparation["contract"]["scoped_conditions"]
    if fault == "missing":
        del f.preparation["contract"]["scoped_conditions"]
    elif fault == "incomplete":
        del source["credential_sha256"]
    elif fault == "corrupt":
        f.registry.execute.return_value.fetchone.side_effect = lambda: ("{broken",)
    elif fault == "tampered_copy":
        f.file.write_bytes(b"{}")
    elif fault in {"project", "credential"}:
        source["credentials"]["project_id" if fault == "project" else "key_selection_id"] = "other"
    elif fault == "digest":
        source["credential_sha256"] = "0" * 64
    elif fault in {"trial", "root", "authorization"}:
        source[dict(trial="trial_id", root="root", authorization="authorization_id")[fault]] = dict(
            trial="f" * 32, root="C:/synthetic-other", authorization="candidate:" + "f" * 32)[fault]
    elif fault in {"store", "conversation", "character"}:
        f.registration[fault + "_id"] = "f" * 32
    elif fault == "capacity":
        source["wire"]["capacity_revision"] = "other"
    elif fault == "expired":
        f.clock = fixed_clock(scope.expires_at)
    elif fault == "pending":
        f.target.with_suffix(".pending").write_bytes(b"partial")
    elif fault == "grant_missing":
        f.target.unlink()
    elif fault == "grant_tampered":
        f.target.write_bytes(b"{}")
    elif fault in {"real_kind", "issued_before", "issued_expiry", "issued_shift"}:
        data = json.loads(f.target.read_bytes())
        if fault == "real_kind":
            data.update(kind="real-execution-grant-v1", real_api_authorized=True)
        else:
            data["issued_at"] = dict(issued_before="2026-10-21T00:00:00Z", issued_expiry=scope.expires_at,
                                     issued_shift="2026-10-22T02:00:00Z")[fault]
        f.target.write_bytes(RequestBudget._bytes(data))
    elif fault == "anchor_missing":
        del f.preparation["execution_authorization"]
    elif fault == "anchor_changed":
        f.preparation["execution_authorization"] = {}
    elif fault == "ledger":
        monkeypatch.setattr(live.LedgerIdentity, "capture", Mock(return_value=replace(f.ledger, directory="other")))
    elif fault == "candidate":
        f.preparation["contract"]["scoped_conditions"] = {"project_id": "proj_SYNTHETIC"}
    elif fault == "registry_unknown":
        f.registry.execute.return_value.fetchone.side_effect = lambda: None
    elif fault == "caller_scope":
        f.paths.contract["scoped_conditions"] = asdict(scope)
    if fault in {"project", "credential", "digest"}:
        f.file.write_bytes(RequestBudget._bytes({k: v for k, v in f.preparation.items() if k != "execution_authorization"}))
        monkeypatch.setattr(live.LedgerIdentity, "capture", Mock(return_value=replace(f.ledger, registration_sha256="f" * 64)))
    with pytest.raises(ResponsesTransportError):
        live.ExecutionIssuer.resume_offline(f.paths, clock=f.clock)
    assert len(f.rows) == 2 and scoped._APPROVED_SCOPE is None
    f.forbidden.assert_not_called()


def test_original_issue_time_is_recorded_once_and_load_preserves_it(tmp_path, monkeypatch):
    scope, f = seeded(tmp_path, monkeypatch)
    f.target.unlink()
    del f.preparation["execution_authorization"]
    issuer = live.ExecutionIssuer(RequestBudget(f.paths), clock=f.clock)
    f.paths.contract["scoped_conditions"] = asdict(scope)
    f.rows.clear()
    monkeypatch.setattr(RequestBudget, "_publish", lambda p, record: p.write_bytes(RequestBudget._bytes(record)))
    grant = ORIGINAL_ISSUE(issuer, f.grant.contract, live.OfflineExecutionAuthorization)
    assert grant.issued_at == "2026-10-22T12:00:00Z"
    issuer.clock = fixed_clock("2026-10-22T13:00:00Z")
    assert issuer.load_offline(grant.contract) == grant


def test_registry_pin_connects_to_exact_caller_without_a_second_owner(tmp_path, monkeypatch):
    from test_credential_enrollment_wiring import owned_source, bind_caller, prepare
    from app.smoke.credential_enrollment import enrollment_proposal
    scope, f = seeded(tmp_path, monkeypatch)
    loaded, issuer, grant = live.ExecutionIssuer.resume_offline(f.paths, clock=f.clock)
    fixture = owned_source()
    record, state = fixture[1], fixture[4]
    record.clear()
    record.update(asdict(loaded))
    del record["credential_sha256"]
    lease = fixture[2]._enrollment_lease(enrollment_proposal(fixture[0], record, fixture[2].selection))
    state["lease"] = lease
    caller = bind_caller(fixture[0], record, fixture[2], state)
    caller._execution_gate = live.ExecutionGate(grant, issuer.budget, clock=f.clock)
    result = prepare((*fixture[:3], lease, state, fixture[5]))
    assert result == loaded and caller.observe_client_cleanup()[0] == 1
    caller._finish_client_attempt(state)
    assert caller.observe_client_cleanup()[0] == 0 and len(f.rows) == 2
    f.forbidden.assert_not_called()


@pytest.mark.parametrize("fault", ["partial", "return_loss"])
def test_mock_issuance_loss_never_resets_time_or_reissues(tmp_path, monkeypatch, fault):
    scope, f = seeded(tmp_path, monkeypatch)
    f.target.unlink()
    del f.preparation["execution_authorization"]
    f.paths.contract["scoped_conditions"] = asdict(scope)
    f.rows.clear()
    issuer = live.ExecutionIssuer(RequestBudget(f.paths), clock=f.clock)
    calls = []
    def publish(path, record):
        calls.append(True)
        if fault == "partial":
            path.with_suffix(".pending").write_bytes(b"partial")
        else:
            path.write_bytes(RequestBudget._bytes(record))
        raise OSError("synthetic publication return loss")
    monkeypatch.setattr(RequestBudget, "_publish", publish)
    with pytest.raises(OSError):
        ORIGINAL_ISSUE(issuer, f.grant.contract, live.OfflineExecutionAuthorization)
    with pytest.raises(ResponsesTransportError):
        ORIGINAL_ISSUE(issuer, f.grant.contract, live.OfflineExecutionAuthorization)
    assert calls == [True]
    with pytest.raises(ResponsesTransportError):
        issuer.load_offline(f.grant.contract)  # Unanchored publication is never adopted.


@pytest.mark.parametrize("fault", ["none", "commit_return_loss", "readback"])
def test_existing_registry_anchor_commit_follows_budget_close_and_is_never_rebound(tmp_path, monkeypatch, fault):
    from app.smoke.authority import OfflineAuthority
    from app.smoke.paths import IsolationError
    scope, f = seeded(tmp_path, monkeypatch)
    base = {k: v for k, v in f.preparation.items() if k != "execution_authorization"}
    f.paths.contract["scoped_conditions"] = asdict(scope)
    events = []
    connection = sqlite3.connect(":memory:")  # Mock registry; no fixed/new Fake registration.
    connection.execute("CREATE TABLE trials (trial_id TEXT, root TEXT, preparation TEXT)")
    connection.execute("INSERT INTO trials VALUES (?,?,?)",
        (scope.trial_id, scope.root, RequestBudget._bytes(base).decode()))
    connection.commit()
    class Registry:
        def execute(self, *args):
            return connection.execute(*args)
        def commit(self):
            events.append("registry.commit")
            connection.commit()
            if fault == "commit_return_loss":
                raise OSError("synthetic registry COMMIT return loss")
            if fault == "readback":
                connection.execute("UPDATE trials SET preparation=?", (RequestBudget._bytes(base).decode(),))
                connection.commit()
    registry = Registry()
    @contextmanager
    def registry_lock():
        connection.execute("BEGIN IMMEDIATE")
        yield registry
    authority = f.paths.authority()
    authority.registry = registry_lock
    authority.registration = lambda _: f.registration
    def budget_connection(*args, **kwargs):
        result = Mock()
        result.close.side_effect = lambda: events.append("budget.close")
        return result
    monkeypatch.setattr(sqlite3, "connect", budget_connection)
    monkeypatch.setattr(RequestBudget, "_trial_rows", lambda *_: ([], "genesis"))
    def bind():
        with OfflineAuthority.locked(authority, commit_registry=True) as (*_, current):
            authority.bind_execution(live.ExecutionIssuer._record(f.grant), current)
            assert connection.in_transaction
            assert not events
    try:
        if fault == "none":
            bind()
        else:
            with pytest.raises((OSError, IsolationError)):
                bind()
        assert events == ["budget.close", "budget.close", "registry.commit"]
        if fault != "readback":
            assert RequestBudget._bytes(authority.execution_anchor(registry)) == RequestBudget._bytes(live.ExecutionIssuer._record(f.grant))
            with pytest.raises(IsolationError):
                authority.bind_execution(live.ExecutionIssuer._record(f.grant), registry)
    finally:
        connection.close()


def test_distinct_pid_loads_registry_pin_and_existing_two_spends(tmp_path, monkeypatch, compose):
    from app.models.character_profile import CharacterProfile
    from app.smoke.trial import TrialPaths, LONG_TEXT
    from test_bounded_responses_transport import snapshot
    _, template = mock_scope()
    scope = replace(template, root=str(tmp_path / "root"))
    f = install_mock_authority(monkeypatch, Path(scope.root), scope, rows=[])
    first, issuer, grant = live.ExecutionIssuer.resume_offline(f.paths, clock=f.clock)
    provider = mock_execution(first, issuer, grant, f)
    instructions = CharacterProfile(**TrialPaths.character()).build_instructions()
    assert len(LONG_TEXT) == 50_000
    for number in (1, 2):
        snap = replace(snapshot(grant.contract.binding, number), instructions=instructions)
        provider.stream_snapshot_with_metrics(snap)
    for number, client in enumerate(provider.clients, 1):
        assert client.calls[0]["instructions"].encode() == instructions.encode()
        assert len(client.calls[0]["input"]) == number * 2 - 1
        client.close.assert_called_once()
    h = compose()
    h.env.adapter.service = provider
    close(h)
    pump(h, lambda: h.app.quit_calls == 1)
    assert h.participant.observe().settled and provider.observe_client_cleanup()[0] == 0
    data = tmp_path / "mock-authority-source.json"
    data.write_text(json.dumps(dict(scope=asdict(scope), rows=f.rows, issued_at=f.grant.issued_at)), encoding="utf-8")
    child = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("trusted_pin_resume_probe.py")), str(data)],
        capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert child.returncode == 0, child.stderr
    result = json.loads(child.stdout.strip().splitlines()[-1])
    assert result["pid"] != os.getpid() and result["spent"] == 2
    assert result["spent_after"] == 3 and result["history"] == 2 and result["fourth_refused"]
    assert result["scope"] == asdict(first) and result["issued_at"] == grant.issued_at
    assert result["real_api_authorized"] is False and result["issuance"] == 0
    f.forbidden.assert_not_called()
