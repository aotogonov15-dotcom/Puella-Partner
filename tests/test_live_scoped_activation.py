"""Scoped source policy + existing Registry; synthetic identities, no live IO."""

from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from app.models.character_profile import CharacterProfile
from app.smoke import live_execution as live, scoped_activation as scoped
from app.smoke import live_admission
from app.smoke.budget import RequestBudget
from app.smoke.responses_transport import ResponsesTransportError
from app.smoke.trial import TrialPaths
from app.services.openai_chat_service import OpenAIChatServiceError, OpenAIChatServiceCancelled
from scripts import bounded_trial_initialize as bootstrapper
from test_bounded_responses_transport import no_network_or_credentials, snapshot
from test_credential_enrollment_wiring import mock_scope, fixed_clock
from test_input_app_close import compose, close, pump
from trusted_pin_mock import install_mock_authority, mock_execution


def source_policy(patch, scope, operations=("initialize", "issue", "resume")):
    """Private test source substitutions, never production configuration."""
    from app.smoke import offline_identity_pin
    pin, _ = mock_scope()
    patch.setattr(scoped, "_APPROVED_SCOPE", scope)
    patch.setattr(scoped, "_APPROVED_OPERATIONS", frozenset(operations))
    patch.setattr(offline_identity_pin, "read_offline_pin", Mock(return_value=pin))
    patch.setattr(live_admission, "AdmissionClock", fixed_clock)
    patch.setattr(live, "AdmissionClock", fixed_clock)
    return pin


def registry_fixture(patch, tmp_path, rows=None):
    _, scope = mock_scope()
    scope = replace(scope, root=str(tmp_path / "root"))
    source_policy(patch, scope)
    f = install_mock_authority(patch, Path(scope.root), scope, rows=rows, real_domain=True)
    return scope, f


@pytest.mark.parametrize("operation", ["initialize", "issue", "resume"])
def test_each_operation_requires_its_own_source_permission(monkeypatch, operation):
    _, scope = mock_scope()
    source_policy(monkeypatch, scope, (operation,))
    assert scoped.require_scoped_operation(operation) == scope
    for other in {"initialize", "issue", "resume", "unknown"} - {operation}:
        with pytest.raises(ResponsesTransportError):
            scoped.require_scoped_operation(other)
    issuance = live._require_real_issuance
    entry = live._require_real_entry
    assert (issuance if operation != "resume" else entry)(operation) == scope
    with pytest.raises(ResponsesTransportError):
        (entry if operation == "issue" else issuance)("resume" if operation != "resume" else "initialize")


@pytest.mark.parametrize("policy", [None, True, {"resume"}, ("resume",), frozenset({"all"}), frozenset()])
def test_invalid_or_empty_policy_refuses_before_pin_or_inputs(monkeypatch, policy):
    forbidden = Mock(side_effect=AssertionError("unapproved source observed"))
    monkeypatch.setattr(scoped, "_APPROVED_OPERATIONS", policy)
    monkeypatch.setattr(scoped, "require_scoped_conditions", forbidden)
    for call in (live._require_real_issuance, live._require_real_entry,
                 scoped.registered_scoped_paths,
                 lambda: scoped.scoped_runtime_guard("resume")):
        with pytest.raises(ResponsesTransportError):
            call()
    forbidden.assert_not_called()


def test_registration_refuses_noncanonical_root_before_credential_acquisition(monkeypatch):
    from app.smoke.credential_enrollment import prepare_credential_scope
    from test_credential_enrollment import inputs, VALUE
    pin, record, selection = inputs()
    record["root"] = "relative-synthetic-only"
    scope = prepare_credential_scope(pin, record, selection, VALUE)
    source_policy(monkeypatch, scope)
    source = live.ScopedCredentialAdapter(selection, Mock(), source_id=scope.credential_source)
    with pytest.raises(ResponsesTransportError):
        live.PreparedLiveExecutionTransport.credential_registration_caller(pin, record, source, clock=fixed_clock())
    source._acquire_value.assert_not_called()


@pytest.mark.parametrize("fault", ["none", "incomplete", "expired", "candidate", "wire", "window"])
def test_source_permission_alone_never_approves_missing_or_invalid_pin(monkeypatch, fault):
    from app.smoke import offline_identity_pin
    _, scope = mock_scope()
    source_policy(monkeypatch, scope)
    if fault == "none":
        monkeypatch.setattr(scoped, "_APPROVED_SCOPE", None)
    elif fault == "incomplete":
        monkeypatch.setattr(scoped, "_APPROVED_SCOPE", asdict(scope))
    elif fault == "expired":
        monkeypatch.setattr(live_admission, "AdmissionClock", lambda: fixed_clock(scope.expires_at))
    elif fault == "candidate":
        monkeypatch.setattr(offline_identity_pin, "read_offline_pin", Mock(side_effect=offline_identity_pin.OfflinePinError()))
    else:
        changed = (replace(scope, wire=replace(scope.wire, timeout_seconds=30)) if fault == "wire"
                   else replace(scope, not_before="2026-10-20T01:00:00Z"))
        monkeypatch.setattr(scoped, "_APPROVED_SCOPE", changed)
    for operation in ("initialize", "issue", "resume"):
        with pytest.raises(ResponsesTransportError):
            scoped.require_scoped_operation(operation)


def test_issue_and_resume_read_same_complete_registry_pin_without_reissuing(tmp_path, monkeypatch):
    scope, f = registry_fixture(monkeypatch, tmp_path, [(n, str(n), "c" * 32, "store") for n in (1, 2)])
    before = f.target.read_bytes(), f.file.read_bytes(), f.rows[:]
    paths = scoped.registered_scoped_paths()
    restored, issuer, grant = live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
    assert paths.scope == restored == scope and grant == f.grant
    assert grant.issued_at == "2026-10-22T01:00:00Z" and issuer.load_real(grant.contract) == grant
    assert before == (f.target.read_bytes(), f.file.read_bytes(), f.rows)
    f.forbidden.assert_not_called()


@pytest.mark.parametrize("field", ["trial_id", "authorization_id", "root", "credentials",
    "credential_sha256", "windows_user_identity", "wire", "not_before", "expires_at",
    "configuration_revision", "conditions_revision", "max_requests", "api", "request_format",
    "instructions_sha256", "credential_source"])
def test_registry_pin_missing_or_changed_fields_cannot_be_completed_from_source(tmp_path, monkeypatch, field):
    scope, f = registry_fixture(monkeypatch, tmp_path)
    del f.preparation["contract"]["scoped_conditions"][field]
    with pytest.raises(ResponsesTransportError):
        live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
    assert scoped._APPROVED_SCOPE == scope and not f.rows
    f.forbidden.assert_not_called()


@pytest.mark.parametrize("fault", ["digest", "user", "project", "key", "root", "store", "anchor", "kind"])
def test_registry_identity_changes_are_refused_by_original_source_and_grant(tmp_path, monkeypatch, fault):
    scope, f = registry_fixture(monkeypatch, tmp_path)
    record = f.preparation["contract"]["scoped_conditions"]
    if fault == "digest":
        record["credential_sha256"] = "f" * 64
    elif fault == "user":
        record["windows_user_identity"] += "0"
    elif fault in {"project", "key"}:
        record["credentials"]["project_id" if fault == "project" else "key_selection_id"] = "other"
    elif fault == "root":
        record["root"] = str(tmp_path / "other")
    elif fault == "store":
        f.registration["store_id"] = "other"
    elif fault == "anchor":
        del f.preparation["execution_authorization"]
    else:
        f.preparation["kind"] = "puella-offline-fake-authority-v1"
    with pytest.raises(ResponsesTransportError):
        live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
    assert scoped._APPROVED_SCOPE == scope and not f.rows
    f.forbidden.assert_not_called()


def test_bootstrap_uses_registry_not_marker_metadata_and_cannot_adopt_grant(tmp_path, monkeypatch):
    scope, f = registry_fixture(monkeypatch, tmp_path)
    root = Path(scope.root)
    root.mkdir()
    (root / TrialPaths.TRIAL_MARKER).write_text(json.dumps({**f.paths.contract,
        "scoped_conditions": {"project": "untrusted-marker"}}), encoding="utf-8")
    hooks = []
    monkeypatch.setattr(sys, "addaudithook", hooks.append)
    monkeypatch.setattr("app.smoke.windows_user_credential._read_windows_user_identity",
                        Mock(return_value=scope.windows_user_identity))
    with pytest.raises(ResponsesTransportError):
        bootstrapper.bootstrap_paths(str(root), scope.trial_id, 4096)
    del f.preparation["execution_authorization"]
    paths = bootstrapper.bootstrap_paths(str(root), scope.trial_id, 4096)
    assert paths.scope == scope and paths.contract["scoped_conditions"] == asdict(scope)
    assert len(hooks) == 2 and not f.rows
    f.forbidden.assert_not_called()


def test_parent_bootstrap_pid_resume_pid_share_scope_window_and_two_plus_one(tmp_path, monkeypatch, compose):
    scope, f = registry_fixture(monkeypatch, tmp_path)
    root = Path(scope.root)
    root.mkdir()
    (root / TrialPaths.TRIAL_MARKER).write_bytes(RequestBudget._bytes(f.paths.contract))
    record = tmp_path / "synthetic-registry-observation.json"
    def child(mode):
        record.write_text(json.dumps(dict(scope=asdict(scope), rows=f.rows, issued_at=f.grant.issued_at)), encoding="utf-8")
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("live_scoped_activation_probe.py")),
            str(record), mode], capture_output=True, text=True, encoding="utf-8", timeout=20)
        assert result.returncode == (2 if mode == "refuse" else 0), result.stderr
        return json.loads(result.stdout.strip().splitlines()[-1])
    boot = child("bootstrap")
    assert boot["scope"] == asdict(scope) and boot["pid"] != os.getpid()
    loaded, issuer, grant = live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
    provider = mock_execution(loaded, issuer, grant, f)
    instructions = CharacterProfile(**TrialPaths.character()).build_instructions()
    for number in (1, 2):
        provider.stream_snapshot_with_metrics(replace(snapshot(grant.contract.binding, number), instructions=instructions))
    h = compose()
    h.env.adapter.service = provider
    close(h)
    pump(h, lambda: h.app.quit_calls == 1)
    assert h.participant.observe().settled and provider.observe_client_cleanup()[0] == 0
    resumed = child("resume")
    assert resumed["scope"] == asdict(scope) and resumed["issued_at"] == grant.issued_at
    assert len({os.getpid(), boot["pid"], resumed["pid"]}) == 3
    assert resumed["before"] == 2 and resumed["after"] == 3 and resumed["fourth_refused"]
    assert resumed["history_pairs"] == 2 and resumed["cleanup_pending"] == 0
    refused = child("refuse")
    assert refused["refused"] and refused["before"] == 2
    assert len(f.rows) == 2  # Mock child observations are not durable publication.
    f.forbidden.assert_not_called()


@pytest.mark.parametrize("operation", ["initialize", "issue", "resume"])
def test_guard_denies_io_without_exact_caller_even_with_synthetic_source_policy(monkeypatch, operation):
    _, scope = mock_scope()
    source_policy(monkeypatch, scope)
    hooks = []
    monkeypatch.setattr(sys, "addaudithook", hooks.append)
    scoped.scoped_runtime_guard(operation)
    for event, arguments in (("socket.getaddrinfo", ("api.openai.com", 443, 0, 0, 0)),
            ("socket.connect", (None, ("127.0.0.1", 443))),
            ("socket.sendto", (None, ("127.0.0.1", 443))), ("winreg.OpenKey", (0, "Environment", 1, 0)),
            ("import", ("torch",))):
        with pytest.raises(ResponsesTransportError):
            hooks[0](event, arguments)
    hooks[0]("open", ())  # Existing filesystem/Store/cleanup paths stay independent.


def test_registration_guard_uses_exact_owned_lease_and_refuses_network(tmp_path, monkeypatch):
    from test_real_registration_pin import registration_fixture, bootstrap
    hooks, checked = [], []
    def acquire(caller, state, lease):
        assert live._SCOPED_CALLER.get() is caller
        hooks[0]("winreg.OpenKey", (0x80000001, "Environment", 1))  # Synthetic audit arguments.
        checked.append(lease)
        with pytest.raises(ResponsesTransportError):
            hooks[0]("socket.getaddrinfo", ("api.openai.com", 443))
        lease._enrollment_owner = (id(caller), object())
        with pytest.raises(ResponsesTransportError):
            hooks[0]("winreg.QueryValue", ())
        from test_credential_enrollment import VALUE
        return VALUE
    f = registration_fixture(monkeypatch, tmp_path, acquire)
    source_policy(monkeypatch, f.caller._registration_scope)
    monkeypatch.setattr(sys, "addaudithook", hooks.append)
    scoped.scoped_runtime_guard("initialize")
    with pytest.raises(ResponsesTransportError):
        bootstrap(f)
    assert checked == f.acquired and len(checked) == 1
    f.bootstrap.assert_not_called()
    assert live._SCOPED_CALLER.get() is None and f.caller.observe_client_cleanup()[0] == 0


def test_no_runtime_configuration_or_fake_record_populates_source_policy(monkeypatch):
    from scripts.scoped_live_trial import main
    assert scoped._APPROVED_SCOPE is None and scoped._APPROVED_OPERATIONS == frozenset()
    monkeypatch.setattr(os, "environ", {name: "synthetic-untrusted-only" for name in (
        "PUELLA_REAL_API_AUTHORIZED", "PUELLA_APPROVED_OPERATIONS", "OPENAI_API_KEY", "OPENAI_BASE_URL")})
    forbidden = Mock(side_effect=AssertionError("unapproved IO or registry access"))
    monkeypatch.setattr(scoped, "require_scoped_conditions", forbidden)
    for operation in ("initialize", "issue", "resume"):
        with pytest.raises(SystemExit) as error:
            main([operation])
        assert error.value.code == 2
    forbidden.assert_not_called()


@pytest.mark.parametrize("fault", [None, "request", "attempt", "lease", "cleanup", "close", "owners", "source"])
def test_guard_requires_real_grant_exact_spend_lease_and_current_product_owners(tmp_path, monkeypatch, fault):
    from hashlib import sha256
    from app.smoke.responses_transport import AcceptedResponsesRequest
    from app.smoke.live_admission import AcceptedAdmissionRequest, ProductAdmissionObservation
    scope, f = registry_fixture(monkeypatch, tmp_path)
    loaded, issuer, grant = live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
    budget = issuer.budget
    budget.inspect_trial = Mock(side_effect=lambda: f.rows[:])
    observer = live.ProductExecutionObserver.__new__(live.ProductExecutionObserver)
    monkeypatch.setattr(live.ProductExecutionObserver, "__call__", lambda *_: ProductAdmissionObservation(
        True, True, True, fault != "owners", True))
    from contextlib import contextmanager
    @contextmanager
    def synthetic_guard(_, request, prepare):
        yield lambda: fault != "owners", prepare()
    monkeypatch.setattr(live.ProductExecutionObserver, "_scoped_entry_guard", synthetic_guard)
    source = live.ScopedCredentialAdapter(scope.credentials, Mock(), source_id=scope.credential_source)
    caller = live.PreparedLiveExecutionTransport(grant.contract, grant, budget, source, observer, clock=f.clock)
    snap = replace(snapshot(grant.contract.binding),
        instructions=CharacterProfile(**TrialPaths.character()).build_instructions())
    wire = AcceptedResponsesRequest(grant.contract.binding, snap)
    request = AcceptedAdmissionRequest(grant.contract, wire)
    f.rows.append((1, request.request_id, "c" * 32, "store"))
    issuer.budget.paths.quota.mkdir(parents=True)
    quota = issuer.budget.paths.quota / "0001.json"
    quota.write_bytes(b"synthetic durable-spend observation")
    lease = live.SelectedCredentialLease._deferred(scope, None)
    state = dict(identity=object(), entered=True, snapshot=snap, cancelled=lambda: False, lease=lease,
        proof=live.ExecutionSpend(grant, request, 1, sha256(quota.read_bytes()).hexdigest()))
    lease._execution_owner = (id(caller), state["identity"])
    caller._pending_attempts[id(state)] = state
    attempt = caller._attempt.set(state)
    cursor = live._SCOPED_CALLER.set(caller)
    bound_wire = caller._wire_request.set(wire)
    hooks = []
    monkeypatch.setattr(sys, "addaudithook", hooks.append)
    scoped.scoped_runtime_guard("resume")
    if fault == "request":
        caller._wire_request.set(replace(wire))
    elif fault == "attempt":
        caller._pending_attempts.clear()
    elif fault == "lease":
        lease._execution_owner = (id(caller), object())
    elif fault == "cleanup":
        state["cleanup_started"] = True
    elif fault == "close":
        caller.close_admission()
    elif fault == "source":
        source.source_id = "other"
    try:
        if fault is None:
            hooks[0]("socket.getaddrinfo", ("api.openai.com", 443))
            hooks[0]("socket.connect", (None, ("127.0.0.1", 443)))
            for arguments in (("other.invalid", 443), ("api.openai.com", 80)):
                with pytest.raises(ResponsesTransportError):
                    hooks[0]("socket.getaddrinfo", arguments)
            for event, arguments in (("socket.connect", (None, ("127.0.0.1", 80))),
                    ("socket.sendto", (None, ("127.0.0.1", 443)))):
                with pytest.raises(ResponsesTransportError):
                    hooks[0](event, arguments)
        else:
            with pytest.raises((ResponsesTransportError, OpenAIChatServiceError, OpenAIChatServiceCancelled)):
                hooks[0]("socket.getaddrinfo", ("api.openai.com", 443))
        source._acquire_value.assert_not_called()
        assert len(f.rows) == 1
    finally:
        caller._wire_request.reset(bound_wire)
        caller._attempt.reset(attempt)
        live._SCOPED_CALLER.reset(cursor)


@pytest.mark.parametrize("event,arguments,held,allowed", [
    ("winreg.OpenKey", (0x80000001, "Environment", 1), None, True),
    ("winreg.OpenKey", (-2147483647, "Environment", 1), None, True),
    ("winreg.OpenKey", (0x80000002, "Environment", 1), None, False),
    ("winreg.OpenKey", (0x80000001, "Environment", 2), None, False),
    ("winreg.OpenKey", (0x80000001, "Other", 1), None, False),
    ("winreg.QueryValue", (123, None, "OPENAI_API_KEY"), [123, None, False], True),
    ("winreg.QueryValue", (124, None, "OPENAI_API_KEY"), [123, None, False], False),
    ("winreg.QueryValue", (123, None, "OTHER"), [123, None, False], False),
    ("winreg.QueryValue", (123, None, "OPENAI_API_KEY"), [123, None, True], False),
    ("winreg.QueryValue", (123, None, "OPENAI_API_KEY"), None, False),
    ("winreg.DeleteValue", (123, "OPENAI_API_KEY"), [123, None, False], False),
])
def test_registry_guard_only_permits_selected_read_and_owned_handle(event, arguments, held, allowed):
    from app.smoke.windows_user_credential import _validate_registry_event
    lease = live.SelectedCredentialLease(mock_scope()[1].credentials, "dummy-offline-only")
    lease._source_resource = held
    if allowed:
        _validate_registry_event(event, arguments, lease)
    else:
        with pytest.raises(ResponsesTransportError):
            _validate_registry_event(event, arguments, lease)


def test_durable_three_slots_readback_duplicate_and_root_rollback_are_unchanged(tmp_path):
    from contextlib import nullcontext
    from types import SimpleNamespace
    import sqlite3
    from app.smoke.authority import OfflineAuthority
    from app.smoke.paths import IsolationError
    def make(name):
        root = tmp_path / name
        root.mkdir()
        paths = SimpleNamespace(root=root, identity="b" * 32, contract={"max_requests": 3},
            budget=root / "request-budget.sqlite3", quota=root / "quota", validate_trial=lambda: None)
        RequestBudget.initialize(paths)
        RequestBudget.initialize_trial(paths)
        return paths
    inner, outer = make("root"), make("external")
    authority = OfflineAuthority.__new__(OfflineAuthority)
    authority.paths, authority.external = inner, outer
    authority.registry = lambda: nullcontext(Mock())
    authority.registration = Mock(return_value=dict(conversation_id="c" * 32, store_id="d" * 32))
    inner.authority = lambda: authority
    budget = RequestBudget(inner)
    initial = inner.budget.read_bytes()
    for number in (1, 2, 3):
        assert budget.reserve_trial(f"{number:064x}", "c" * 32, "d" * 32) == number
        # This observation is before any Fake provider may enter. Both copies
        # must be durable/readable through independently opened connections.
        for paths in (inner, outer):
            with sqlite3.connect(paths.budget) as connection:
                assert len(RequestBudget(paths)._trial_rows(connection)[0]) == number
        with pytest.raises(OpenAIChatServiceError):
            budget.reserve_trial(f"{number:064x}", "c" * 32, "d" * 32)
    with pytest.raises(OpenAIChatServiceError):
        budget.reserve_trial(f"{4:064x}", "c" * 32, "d" * 32)
    assert len(budget.inspect_trial()) == 3
    # Only newly created synthetic bytes are rolled back. No ACL/metadata copy.
    inner.budget.write_bytes(initial)
    for path in inner.quota.glob("000[123].json"):
        path.unlink()
    with pytest.raises(IsolationError):
        budget.inspect_trial()
    with pytest.raises(OpenAIChatServiceError):
        budget.reserve_trial(f"{4:064x}", "c" * 32, "d" * 32)
    with sqlite3.connect(outer.budget) as connection:
        assert len(RequestBudget(outer)._trial_rows(connection)[0]) == 3


@pytest.mark.parametrize("unknown_close", [False, True])
def test_open_result_handoff_retains_handle_before_revalidation_or_unknown_close(tmp_path, monkeypatch, unknown_close):
    from test_real_registration_pin import registration_fixture, bootstrap
    from app.smoke.windows_user_credential import _query_user_value
    hooks, closed = [], []
    registry = Mock(HKEY_CURRENT_USER=0x80000001, KEY_QUERY_VALUE=1, REG_SZ=1)
    def acquire(caller, state, lease):
        def opened(*_):
            hooks[0]("winreg.OpenKey", (0x80000001, "Environment", 1))
            caller.close_admission()  # Synthetic change during native open.
            hooks[0]("winreg.OpenKey/result", (123,))  # Must return the handle to its lease.
            return 123
        def query(*_):
            assert lease._source_resource[0] == 123
            hooks[0]("winreg.QueryValue", (123, None, "OPENAI_API_KEY"))
            raise AssertionError("closed caller must not query a value")
        def close_handle(handle):
            closed.append(handle)
            if unknown_close:
                raise OSError("synthetic handle close return loss")
        registry.OpenKey.side_effect, registry.QueryValueEx.side_effect = opened, query
        registry.CloseKey.side_effect = close_handle
        return _query_user_value(lease, registry)
    f = registration_fixture(monkeypatch, tmp_path, acquire)
    source_policy(monkeypatch, f.caller._registration_scope, ("initialize",))
    monkeypatch.setattr(sys, "addaudithook", hooks.append)
    scoped.scoped_runtime_guard("initialize")
    with pytest.raises(ResponsesTransportError):
        bootstrap(f)
    assert closed == [123] and len(f.acquired) == 1
    assert f.caller.observe_client_cleanup()[0] == int(unknown_close)
    if unknown_close:
        state = next(iter(f.caller._pending_attempts.values()))
        assert state["lease"] is f.acquired[0] and state["release_unknown"]
        for _ in range(2):
            f.caller._finish_client_attempt(state)
        assert closed == [123]
    f.bootstrap.assert_not_called()


def test_candidate_reader_keeps_git_checks_in_isolated_parent_and_child_environment(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.smoke import local_identity_candidate as local
    # New synthetic candidate only; no real candidate/Registry/git process.
    path = tmp_path / local.RELATIVE_PATH
    path.parent.mkdir(parents=True)
    candidate = local.LocalIdentityCandidate("proj_SYNTHETIC_isolated_reader")
    path.write_bytes(local._bytes(candidate.record()))
    windir = os.environ["SystemRoot"]
    monkeypatch.setattr(os, "environ", {"SystemRoot": windir, "PATH": str(Path(windir) / "System32")})
    parent_environment = dict(os.environ)
    calls = []
    def invoke(command, **options):
        assert command[0] == str(Path("C:/Program Files/Git/cmd/git.exe"))
        assert command[1:3] == ["-C", str(tmp_path)]
        assert options == dict(env={"SystemRoot": r"C:\Windows", "WINDIR": r"C:\Windows",
                                   "PATH": r"C:\Windows\System32"}, capture_output=True, timeout=10)
        calls.append(command[3:])
        answers = {
            ("rev-parse", "--show-toplevel"): (0, str(tmp_path).encode()),
            ("check-ignore", "-v", "--", local.RELATIVE_PATH): (0, b".gitignore:1:outputs/\t" + local.RELATIVE_PATH.encode() + b"\r\n"),
            ("ls-files", "--error-unmatch", "--", local.RELATIVE_PATH): (1, b""),
        }
        code, output = answers[tuple(command[3:])]
        return SimpleNamespace(returncode=code, stdout=output)
    monkeypatch.setattr(subprocess, "run", invoke)
    assert local.read_candidate(tmp_path) == candidate
    assert dict(os.environ) == parent_environment
    assert len(calls) == 3  # No Git check skipped by the isolated environment.


def test_missing_fixed_git_refuses_candidate_without_path_fallback(tmp_path, monkeypatch):
    from app.smoke import local_identity_candidate as local
    invoke = Mock(side_effect=FileNotFoundError("synthetic missing Git"))
    monkeypatch.setattr(subprocess, "run", invoke)
    with pytest.raises(local.CandidateError):
        local.read_candidate(tmp_path)
    invoke.assert_called_once()
    assert Path(invoke.call_args.args[0][0]).is_absolute()
