"""新しい一送信scope。合成pin、Mock登録、隔離SQLiteのみ。"""

from contextlib import nullcontext
from dataclasses import asdict, replace
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services.openai_chat_service import OpenAIChatServiceError
from app.smoke import scoped_activation as scoped, live_execution as live
from app.smoke.authority import OfflineAuthority
from app.smoke.budget import RequestBudget
from app.smoke.offline_identity_pin import OfflineIdentityPin
from app.smoke.local_identity_candidate import LocalIdentityCandidate
from app.smoke.responses_transport import ResponsesTransportError
from app.smoke.trial import TrialPaths
from test_credential_enrollment_wiring import mock_scope, fixed_clock
from test_live_scoped_activation import source_policy
from test_product_composition import product
from trusted_pin_mock import install_mock_authority


def one_scope():
    pin, old = mock_scope()
    return pin, replace(old, configuration_revision=scoped.NORMAL_GUI_CONFIGURATION.revision, max_requests=1)


def test_one_send_configuration_is_separate_and_candidate_never_authorizes():
    pin, scope = one_scope()
    assert scoped.APPROVED_CONFIGURATION.max_requests == 3
    assert scoped.NORMAL_GUI_CONFIGURATION.max_requests == 1
    assert scoped.NORMAL_GUI_CONFIGURATION.planning_budget_usd == 1
    assert scoped.configuration_for_scope(scope) is scoped.NORMAL_GUI_CONFIGURATION
    assert scoped.ScopedTrialConditions.from_record(asdict(scope)) == scope
    pin.validate_scope(scope)
    assert pin.real_api_authorized is False
    assert scope.contract_for("store", "smoke-test", "conversation").binding.max_requests == 1
    assert scoped._APPROVED_SCOPE is None and scoped._APPROVED_OPERATIONS == frozenset()
    for change in (dict(max_requests=3), dict(configuration_revision=scoped.APPROVED_CONFIGURATION.revision)):
        with pytest.raises(ResponsesTransportError):
            pin.validate_scope(replace(scope, **change))
    with pytest.raises(Exception):
        OfflineIdentityPin(LocalIdentityCandidate("proj_OTHER_SYNTHETIC")).validate_scope(scope)


def test_normal_gui_one_send_exhaustion_keeps_real_label_draft_and_close_owner(product):
    from test_normal_chat_integration import sealed_service
    from test_product_composition import select, send, rows, wait_for
    service = sealed_service()
    bound = replace(service.contract.binding, max_requests=1)
    service._admission_contract = replace(service.contract, binding=bound)
    service._transport_binding = bound
    service._known_consumed = 1  # Synthetic durable-consumption observation.
    env = product(provider=service)
    select(env)
    assert service.provider_label in env.window.windowTitle()
    assert "Fake / Offline" not in env.window.windowTitle()
    draft = "synthetic unsent second"
    intent = send(env, draft)
    assert intent.receipt.accepted is None
    assert env.window.message_input.text() == draft and rows(env) == []
    assert env.p.adapter.pending_worker_count() == 0
    assert service._credential_source.mock_calls == []
    env.window.message_input.clear()  # Explicit withdrawal of this synthetic draft.
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    assert env.quit_calls == [True] and env.store.observe().physically_closed


@pytest.mark.parametrize("limit", [True, 0, 2, 4, -1, 1.0, "1"])
def test_unsupported_limits_refuse_before_paths(tmp_path, limit):
    _, scope = one_scope()
    with pytest.raises(ResponsesTransportError):
        replace(scope, max_requests=limit)
    with pytest.raises(ResponsesTransportError):
        replace(scope.contract_for("store", "smoke-test", "conversation").binding, max_requests=limit)
    with pytest.raises(Exception):
        TrialPaths(tmp_path / "absent", trial_id=scope.trial_id, model="gpt-5-mini",
                   max_output_tokens=4096, max_requests=limit)
    assert not (tmp_path / "absent").exists()


def test_one_send_registry_restore_load_and_exact_binding(tmp_path, monkeypatch):
    _, scope = one_scope()
    scope = replace(scope, root=str(tmp_path / "root"))
    source_policy(monkeypatch, scope)
    install_mock_authority(monkeypatch, tmp_path / "root", scope, real_domain=True)
    locator = live.PreparedRealTrialPaths(scope.root, trial_id=scope.trial_id, model="gpt-5-mini",
                                         max_output_tokens=4096, max_requests=1)
    restored, paths, registration = live.ExecutionIssuer._restore_scope(
        locator, real=True, registered=True, clock=fixed_clock(), operation="issue")
    assert restored == scope and paths.contract["max_requests"] == 1
    contract = scope.contract_for(*(registration[k] for k in ("store_id", "character_id", "conversation_id")))
    issuer = live.ExecutionIssuer(RequestBudget(paths), clock=fixed_clock())
    grant = issuer.load_real(contract)  # Mock preexisting grant only, no issuance/source.
    assert grant.contract.binding.max_requests == 1
    assert issuer.load_real(contract) == grant
    assert scoped.registered_scoped_paths().contract["max_requests"] == 1
    with pytest.raises(ResponsesTransportError):
        issuer.load_real(replace(contract, binding=replace(contract.binding, max_requests=3)))
    with pytest.raises(ResponsesTransportError):
        live.ExecutionIssuer._restore_scope(live.PreparedRealTrialPaths(scope.root, trial_id=scope.trial_id,
            model="gpt-5-mini", max_output_tokens=4096), real=True, registered=True, clock=fixed_clock())


def test_one_send_offline_issuance_record_roundtrip_and_reissue_refusal(tmp_path, monkeypatch):
    from app.smoke.authority import KIND
    _, scope = one_scope()
    paths = TrialPaths(tmp_path / "root", trial_id=scope.trial_id, model="gpt-5-mini",
                       max_output_tokens=4096, max_requests=1)
    scope = replace(scope, root=str(paths.root))
    directory = tmp_path / "mock-authority"
    directory.mkdir()
    registration = dict(kind=KIND, real_api_authorized=False, store_id="store", character_id="smoke-test",
                        conversation_id="c" * 32)
    authority = SimpleNamespace(kind=KIND, paths=paths, directory=directory,
        locked=lambda: nullcontext((None, None, registration, [], None, None)))
    monkeypatch.setattr(paths, "authority", lambda: authority)
    ledger = live.LedgerIdentity("mock", (1,), (2,), (3,), (4,), "0" * 64, "1" * 64)
    monkeypatch.setattr(live.LedgerIdentity, "capture", lambda _: ledger)
    contract = scope.contract_for("store", "smoke-test", "c" * 32)
    issuer = live.ExecutionIssuer(RequestBudget(paths), clock=fixed_clock())
    grant = issuer.issue_offline(contract)
    assert grant.real_api_authorized is False and grant.contract.binding.max_requests == 1
    assert issuer.load_offline(contract) == grant
    live.validate_execution_record(authority, registration)
    with pytest.raises(ResponsesTransportError):
        issuer.issue_offline(contract)
    with pytest.raises(ResponsesTransportError):
        issuer.load_offline(replace(contract, binding=replace(contract.binding, max_requests=3)))


@pytest.mark.parametrize("limit", [1, 3])
@pytest.mark.parametrize("lost_return", [False, True])
def test_durable_limit_both_ledgers_reload_and_no_refund(tmp_path, limit, lost_return):
    def make(name):
        root = tmp_path / name
        root.mkdir()
        paths = SimpleNamespace(root=root, identity="b" * 32, contract={"max_requests": limit},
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
    for number in range(1, limit + 1):
        assert budget.reserve_trial(f"{number:064x}", "c" * 32, "d" * 32) == number
        for paths in (inner, outer):
            with sqlite3.connect(paths.budget) as connection:
                assert RequestBudget(paths)._trial_rows(connection)[0][-1][0] == number
                assert connection.execute("SELECT COUNT(*) FROM slots").fetchone() == (limit,)
        with pytest.raises(OpenAIChatServiceError):
            RequestBudget(inner).reserve_trial(f"{number:064x}", "c" * 32, "d" * 32)
    if lost_return:
        inner.budget.write_bytes(initial)  # Only this new synthetic fixture: rollback cannot refund.
    with pytest.raises(OpenAIChatServiceError):
        RequestBudget(inner).reserve_trial("f" * 64, "c" * 32, "d" * 32)
    with sqlite3.connect(outer.budget) as connection:
        assert len(RequestBudget(outer)._trial_rows(connection)[0]) == limit


@pytest.mark.parametrize("operation", ["initialize", "issue", "resume"])
def test_windows_gui_flag_cannot_open_any_closed_seal(monkeypatch, operation):
    from scripts import scoped_live_trial as launcher
    forbidden = Mock(side_effect=AssertionError("credential/identity/composition inspected"))
    monkeypatch.setattr(launcher, "selected_credential_source", forbidden)
    monkeypatch.setattr(scoped, "scoped_runtime_guard", forbidden)
    with pytest.raises(SystemExit) as result:
        launcher.main([operation, "--windows-gui"])
    assert result.value.code == 2
    forbidden.assert_not_called()


@pytest.mark.parametrize("visible", [False, True])
def test_launcher_selects_qt_platform_only_after_existing_guards(monkeypatch, visible):
    from scripts import scoped_live_trial as launcher
    from app.smoke import windows_user_credential
    import PySide6.QtWidgets as widgets
    calls = []
    monkeypatch.setattr(live, "_require_real_entry", lambda operation: calls.append(operation))
    monkeypatch.setattr(scoped, "scoped_runtime_guard", lambda operation: calls.append("guard:" + operation))
    paths = SimpleNamespace(scope=SimpleNamespace(windows_user_identity="synthetic-user"),
                            environment=lambda: {"TEMP": "synthetic-only"}, temp="synthetic-only")
    paths.reopen = lambda: paths
    monkeypatch.setattr(scoped, "registered_scoped_paths", lambda **_: paths)
    monkeypatch.setattr(windows_user_credential, "_read_windows_user_identity", lambda _: "synthetic-user")
    monkeypatch.setattr(launcher, "os", SimpleNamespace(environ={}))
    monkeypatch.setattr(launcher, "selected_credential_source", lambda: "dummy-source")
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", None)
    window = SimpleNamespace(show=lambda: calls.append("show"))
    monkeypatch.setattr(scoped, "compose_scoped_trial", lambda app, source: (window,))
    monkeypatch.setattr(widgets, "QApplication", lambda _: SimpleNamespace(exec=lambda: 0))
    assert launcher.main(["resume", *(["--windows-gui"] if visible else [])]) == 0
    assert launcher.os.environ["QT_QPA_PLATFORM"] == ("windows" if visible else "offscreen")
    assert calls == ["resume", "guard:resume", "show"]
