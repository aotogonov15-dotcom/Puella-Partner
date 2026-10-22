"""Dummy source / Mock Windows user / Mock full pin. No real registration."""
from dataclasses import asdict, replace
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from threading import Lock
import traceback
from unittest.mock import Mock
from types import SimpleNamespace

import pytest

from app.models.model_capacity import CAPACITY, CapacityRejected
from app.smoke import credential_enrollment as enrollment
from app.smoke import live_execution as live
from app.smoke import scoped_activation as scoped
from app.smoke import windows_user_credential as user
from app.smoke.live_admission import AdmissionClock
from app.smoke.budget import RequestBudget
from app.smoke.authority import KIND
from app.smoke.trial import TrialPaths
from app.smoke.responses_transport import ResponsesTransportError
from test_bounded_responses_transport import no_network_or_credentials
from test_credential_enrollment import inputs, VALUE
from test_approved_configuration import candidate_scope
from test_offline_identity_pin import proposal


SID = "S-1-5-21-100-200-300-1001"  # Synthetic only; never an OS observation.


def stamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def fixed_clock(value="2026-10-22T12:00:00Z"):
    return AdmissionClock(wall=lambda: stamp(value), steady=lambda: 100)


def mock_scope():
    pin, record, selection = inputs()
    return pin, enrollment.prepare_credential_scope(pin, record, selection, VALUE)


def owned_source(callback=None):
    pin, record, selection = inputs()
    registry = Mock(HKEY_CURRENT_USER=1, KEY_QUERY_VALUE=2, REG_SZ=1)
    registry.QueryValueEx.return_value = (VALUE, 1)
    owner = {}
    def acquire(proof, lease):
        assert proof is None and owner["lease"] is lease
        return callback(lease, registry) if callback else user._query_user_value(lease, registry)
    source = live.ScopedCredentialAdapter(selection, acquire, source_id=scoped.WINDOWS_USER_SOURCE)
    lease = source._enrollment_lease(enrollment.enrollment_proposal(pin, record, selection))
    owner["lease"] = lease  # Existing caller custody before any source invocation.
    bind_caller(pin, record, source, owner)
    return pin, record, source, lease, owner, registry


def bind_caller(pin, record, source, state):
    """Real transport/attempt checks with an explicitly substituted Mock grant load."""
    from app.models.character_profile import CharacterProfile
    from app.smoke.live_admission import AcceptedAdmissionRequest, ProductAdmissionObservation
    from app.smoke.responses_transport import AcceptedResponsesRequest
    from test_bounded_responses_transport import snapshot
    scope = enrollment.enrollment_proposal(pin, record, source.selection)
    contract = scope.contract_for("store", "smoke-test", "c" * 32)
    paths = TrialPaths.__new__(TrialPaths)
    paths.root, paths.identity, paths.contract = scope.root, scope.trial_id, {}
    budget = RequestBudget(paths)
    budget.inspect_trial = Mock(return_value=[])
    grant = live.OfflineExecutionAuthorization(contract,
        live.LedgerIdentity("mock", (1,), (2,), (3,), (4,), "0" * 64, "1" * 64))
    caller = live.PreparedLiveExecutionTransport(contract, grant, budget, source,
        lambda _: ProductAdmissionObservation(True, True, True, True, True), clock=fixed_clock())
    caller._execution_gate.issuer.load_offline = Mock(return_value=grant)
    snap = replace(snapshot(contract.binding), instructions=CharacterProfile(**TrialPaths.character()).build_instructions())
    wire = AcceptedResponsesRequest(contract.binding, snap)
    request = AcceptedAdmissionRequest(contract, wire)
    state.update(identity=object(), entered=False, cancelled=lambda: False, snapshot=snap, request=request, caller=caller)
    state["lease"]._enrollment_owner = (id(caller), state["identity"])
    caller._pending_attempts[id(state)] = state
    caller._attempt.set(state)
    caller._wire_request.set(wire)
    return caller


def prepare(fixture, **kwargs):
    pin, record, source, lease, state, _ = fixture
    return enrollment.prepare_owned_credential_scope(pin, record, source, lease,
        caller=state["caller"], request=state["request"], attempt=state,
        approved_windows_user=SID, observed_windows_user=kwargs.pop("observed_windows_user", SID),
        clock=kwargs.pop("clock", fixed_clock()), **kwargs)


def test_owned_mock_acquisition_hands_off_only_complete_scope_and_releases_once(capsys, caplog):
    fixture = owned_source()
    pin, record, source, lease, owner, registry = fixture
    before = json.dumps(record, sort_keys=True)
    scope = prepare(fixture)
    pin.validate_scope(scope)
    scope.verify_credential(source.selection, VALUE)
    assert scope.credential_sha256 == sha256(VALUE.encode()).hexdigest()
    assert owner["lease"] is lease and lease._source_resource is lease._value is None
    assert lease._enrollment_source is None and scoped._APPROVED_SCOPE is None
    assert json.dumps(record, sort_keys=True) == before and "credential_sha256" not in record
    registry.CloseKey.assert_called_once()
    with pytest.raises(ResponsesTransportError):
        prepare(fixture)
    registry.QueryValueEx.assert_called_once()
    captured = capsys.readouterr()
    assert not captured.out and not captured.err and not caplog.text


@pytest.mark.parametrize("fault", ["user", "missing_user", "project", "credential", "trial", "source", "borrowed_lease", "digest", "expired"])
def test_mismatch_refuses_before_getter_or_digest(fault, monkeypatch):
    fixture = owned_source()
    pin, record, source, lease, _, registry = fixture
    options = {}
    if fault in {"user", "missing_user"}:
        options["observed_windows_user"] = SID + "0" if fault == "user" else None
    elif fault == "project":
        source.selection = replace(source.selection, project_id="proj_SYNTHETIC_other")
    elif fault == "credential":
        source.selection = replace(source.selection, key_selection_id="other")
    elif fault == "trial":
        record["trial_id"] = "f" * 32
    elif fault == "source":
        source.source_id = "process-environment:OPENAI_API_KEY"
    elif fault == "borrowed_lease":
        lease._enrollment_source = object()
    elif fault == "digest":
        record["credential_sha256"] = "0" * 64
    else:
        options["clock"] = fixed_clock("2026-10-23T00:00:00Z")
    hashing = Mock(side_effect=AssertionError("metadata must reject before hashing"))
    monkeypatch.setattr(enrollment, "sha256", hashing)
    with pytest.raises(ResponsesTransportError):
        prepare(fixture, **options)
    registry.OpenKey.assert_not_called()
    hashing.assert_not_called()
    lease.release()


@pytest.mark.parametrize("fault", ["query", "interrupt", "close", "close_return_loss", "unclosed", "reentrant", "rotation_during_read", "metadata_during_read", "hash"])
def test_acquisition_failure_retains_exact_lease_and_never_reacquires(fault, monkeypatch, capsys, caplog):
    def acquire(lease, registry):
        if fault in {"query", "interrupt"}:
            registry.QueryValueEx.side_effect = RuntimeError(VALUE) if fault == "query" else KeyboardInterrupt(VALUE)
        if fault == "close":
            registry.CloseKey.side_effect = RuntimeError(VALUE)
        elif fault == "close_return_loss":
            def lost(_):
                registry.synthetic_closed = True
                raise RuntimeError(VALUE)
            registry.CloseKey.side_effect = lost
        if fault == "unclosed":
            lease._retain_source_resource(registry.OpenKey(), registry.CloseKey)
            return VALUE
        value = user._query_user_value(lease, registry)
        if fault == "reentrant":
            lease.release()
        elif fault == "rotation_during_read":
            fixture[2].selection = replace(fixture[2].selection, key_selection_id="other")
        elif fault == "metadata_during_read":
            fixture[1]["trial_id"] = "f" * 32
        return value
    fixture = owned_source(acquire)
    _, _, _, lease, owner, registry = fixture
    if fault == "hash":
        monkeypatch.setattr(enrollment, "sha256", Mock(side_effect=SystemExit(VALUE)))
    for _ in range(2):
        with pytest.raises(ResponsesTransportError) as caught:
            prepare(fixture)
        assert VALUE not in "".join(traceback.format_exception(caught.value))
    assert registry.OpenKey.call_count == 1 and owner["lease"] is lease
    if fault in {"close", "close_return_loss"}:
        assert lease._source_resource is not None
        with pytest.raises(ResponsesTransportError):
            lease.release()
        assert registry.CloseKey.call_count == 1
        if fault == "close_return_loss":
            assert registry.synthetic_closed is True
    else:
        lease.release()
        assert lease._source_resource is None
    captured = capsys.readouterr()
    assert not captured.out and not captured.err and not caplog.text


def test_real_boundaries_stay_sealed_before_callbacks_even_with_complete_mock_pin(monkeypatch):
    pin, scope = mock_scope()
    forbidden = Mock(side_effect=AssertionError("real boundary"))
    monkeypatch.setattr(user, "_query_user_value", forbidden)
    monkeypatch.setattr(live.ExecutionIssuer, "_issue", forbidden)
    monkeypatch.setattr(live.ExecutionIssuer, "_load", forbidden)
    for operation in (lambda: user.windows_user_enrollment_source(scope.credentials),
                      lambda: user._read_windows_user_value(object()),
                      live._require_real_issuance, live._require_real_entry):
        with pytest.raises(ResponsesTransportError):
            operation()
    assert scoped._APPROVED_SCOPE is None
    forbidden.assert_not_called()


@pytest.mark.parametrize("fault", ["expiry_during_read", "rollback_during_read", "release_return_loss"])
def test_no_result_when_time_or_release_becomes_unknown(fault, monkeypatch):
    values = [stamp("2026-10-22T23:59:59Z"), 100]
    clock = AdmissionClock(wall=lambda: values[0], steady=lambda: values[1])
    def read(lease, registry):
        value = user._query_user_value(lease, registry)
        if fault == "expiry_during_read":
            values[:] = [stamp("2026-10-23T00:00:00Z"), 101]
        elif fault == "rollback_during_read":
            values[:] = [values[0] - 1, 101]
        return value
    fixture = owned_source(read)
    lease = fixture[3]
    if fault == "release_return_loss":
        release = live.SelectedCredentialLease.release
        def lost(held):
            release(held)
            raise OSError(VALUE)
        monkeypatch.setattr(live.SelectedCredentialLease, "release", lost)
    with pytest.raises(ResponsesTransportError) as caught:
        prepare(fixture, clock=clock)
    assert VALUE not in "".join(traceback.format_exception(caught.value))
    assert fixture[4]["lease"] is lease and scoped._APPROVED_SCOPE is None
    fixture[5].QueryValueEx.assert_called_once()


def test_prepared_scope_handoff_uses_existing_real_paths_but_registration_is_sealed(tmp_path, monkeypatch):
    from app.models import model_capacity
    monkeypatch.setattr("app.smoke.trial.CAPACITY_CLOCK", model_capacity.CapacityClock(
        wall=lambda: stamp("2026-10-22T12:00:00Z"), steady=lambda: 100))
    _, scope = mock_scope()
    root = tmp_path / "never-initialized"
    scope = replace(scope, root=str(root))
    paths = live.PreparedRealTrialPaths(scope.root, trial_id=scope.trial_id,
        model=scope.wire.model, max_output_tokens=scope.wire.max_output_tokens, scope=scope)
    assert paths.contract["scoped_conditions"] == asdict(scope)
    with pytest.raises(ResponsesTransportError):
        paths.initialize()
    assert not root.exists()  # No Store, registration, real slots or authority IO.


@pytest.mark.parametrize("fault", ["query", "close"])
def test_existing_attempt_custody_keeps_enrollment_lease_until_source_cleanup(fault):
    def read(lease, registry):
        if fault == "query":
            registry.QueryValueEx.side_effect = RuntimeError(VALUE)
        else:
            registry.CloseKey.side_effect = RuntimeError(VALUE)
        return user._query_user_value(lease, registry)
    fixture = owned_source(read)
    lease, state, registry = fixture[3:]
    service = object.__new__(live.PreparedLiveExecutionTransport)
    service._attempt_lock = Lock()
    service._pending_attempts = {id(state): state}
    service._cleanup_generation = 0
    service._accepts_new_requests = True
    with pytest.raises(ResponsesTransportError):
        prepare(fixture)
    assert state["lease"] is lease  # Same holder from before getter invocation.
    service._finish_client_attempt(state)
    if fault == "query":
        assert service.observe_client_cleanup()[0] == 0 and state == {}
    else:
        assert service.observe_client_cleanup()[0] == 1 and state["lease"] is lease
        assert not service.accepts_new_requests and lease._source_resource is not None
        service._finish_client_attempt(state)
    registry.CloseKey.assert_called_once()  # Unknown close is never replayed.


@pytest.mark.parametrize("zone", [timezone.utc, timezone(timedelta(hours=9))], ids=["UTC", "JST"])
@pytest.mark.parametrize("offset,allowed", [(-0.001, True), (0, False), (0.001, False)])
def test_expiry_before_at_after_with_utc_jst(zone, offset, allowed):
    scope = candidate_scope()  # The original P2 expiry, 2026-10-22 09:00 JST.
    moment = datetime.fromtimestamp(stamp(scope.expires_at) + offset, zone)
    clock = AdmissionClock(wall=lambda: moment.timestamp(), steady=lambda: 100)
    contract = scope.contract_for("store", "smoke-test", "conversation")
    if allowed:
        clock.validate(contract)
    else:
        with pytest.raises(ResponsesTransportError):
            clock.validate(contract)


@pytest.mark.parametrize("wall_delta,steady_delta", [(-1, 1), (1, -1), (10, 1), (float("nan"), 1), (float("inf"), 1), (None, 1)])
def test_invalid_or_reversing_clock_latches(wall_delta, steady_delta):
    values = [stamp("2026-10-22T12:00:00Z"), 100]
    clock = AdmissionClock(wall=lambda: values[0], steady=lambda: values[1])
    contract = proposal().contract_for("store", "smoke-test", "conversation")
    clock.validate(contract)
    values[:] = [None if wall_delta is None else values[0] + wall_delta, 100 + steady_delta]
    with pytest.raises(CapacityRejected):
        clock.validate(contract)
    values[:] = [stamp("2026-10-22T12:00:01Z"), 101]
    with pytest.raises(CapacityRejected):
        clock.validate(contract)


@pytest.mark.parametrize("start,end", [("2026-10-22T00:00:00Z", "2026-10-23T00:00:00Z"),
                                      ("2026-11-18T12:00:00Z", CAPACITY.expires_at)])
def test_window_uses_earlier_of_24_hours_and_capacity(start, end):
    pin, scope = mock_scope()
    scope = replace(scope, not_before=start, expires_at=end)
    assert stamp(end) <= min(stamp(start) + 86400, stamp(CAPACITY.expires_at))
    contract = scope.contract_for("store", "smoke-test", "conversation")
    scoped.validate_resume_pin(pin, scope, asdict(scope), contract,
        clock=AdmissionClock(wall=lambda: stamp(end) - 0.001, steady=lambda: 100))
    with pytest.raises(ResponsesTransportError):
        scoped.validate_resume_pin(pin, scope, asdict(scope), contract,
            clock=AdmissionClock(wall=lambda: stamp(end), steady=lambda: 100))
    with pytest.raises((ResponsesTransportError, ValueError)):
        too_late = datetime.fromtimestamp(stamp(end) + 0.001, timezone.utc).isoformat().replace("+00:00", "Z")
        pin.validate_scope(replace(scope, expires_at=too_late))


@pytest.mark.parametrize("fault", ["missing_pin", "partial_pin", "project", "credential", "trial", "root", "authorization", "expiry", "character", "revision", "digest", "missing_field"])
def test_resume_requires_independent_complete_pin_and_exact_contract(fault):
    pin, scope = mock_scope()
    record = asdict(scope)
    contract = scope.contract_for("store", "smoke-test", "conversation")
    if fault == "missing_pin":
        scope = None
    elif fault == "partial_pin":
        scope = pin
    elif fault in {"project", "credential"}:
        record["credentials"]["project_id" if fault == "project" else "key_selection_id"] = "other"
    elif fault == "character":
        contract = replace(contract, binding=replace(contract.binding, **{fault + "_id": "other"}))
    elif fault == "trial":
        record["trial_id"] = "f" * 32
    elif fault == "root":
        record["root"] = "C:/other-synthetic-root"
    elif fault == "authorization":
        record["authorization_id"] = "candidate:" + "f" * 32
    elif fault == "expiry":
        record["expires_at"] = "2026-10-22T23:00:00Z"
    elif fault == "revision":
        record["wire"]["capacity_revision"] = "other"
    elif fault == "digest":
        record["credential_sha256"] = "0" * 64
    else:
        del record["not_before"]
    with pytest.raises(ResponsesTransportError):
        scoped.validate_resume_pin(pin, scope, record, contract, clock=fixed_clock())


def mock_issuer(scope, monkeypatch):
    """Existing _load/_conditions with in-memory authority/file observations.

    No registration/issuance/publication, fixed ledger access or new authority.
    It proves the wiring calls load and preserves a Mock two-spend observation;
    real durable/root rollback behavior is separate saved regression evidence.
    """
    contract = scope.contract_for("store", "smoke-test", "conversation")
    paths = TrialPaths.__new__(TrialPaths)
    paths.root, paths.identity = scope.root, scope.trial_id
    paths.contract = dict(model=scope.wire.model, endpoint=scope.wire.endpoint,
                          max_output_tokens=4096, max_requests=3)
    ledger = live.LedgerIdentity("synthetic-directory", (1,), (2,), (3,), (4,), "0" * 64, "1" * 64)
    grant = live.OfflineExecutionAuthorization(contract, ledger)
    target = Mock()
    target.with_suffix.return_value.exists.return_value = False
    target.read_bytes.return_value = RequestBudget._bytes(live.ExecutionIssuer._record(grant))
    directory = Mock()
    directory.__truediv__ = Mock(return_value=target)
    rows = [(1, "synthetic-request-1", "conversation", "store"),
            (2, "synthetic-request-2", "conversation", "store")]
    registration = dict(kind=KIND, real_api_authorized=False, store_id="store",
                        character_id="smoke-test", conversation_id="conversation")
    authority = SimpleNamespace(directory=directory, locked=Mock(return_value=
        nullcontext((None, None, registration, rows, None, None))))
    issuer = live.ExecutionIssuer(RequestBudget(paths), clock=fixed_clock())
    monkeypatch.setattr(issuer, "_authority", Mock(return_value=authority))
    monkeypatch.setattr(live.LedgerIdentity, "capture", Mock(return_value=ledger))
    forbidden = Mock(side_effect=AssertionError("resume must not issue or reserve"))
    monkeypatch.setattr(issuer, "_issue", forbidden)
    monkeypatch.setattr(RequestBudget, "reserve_trial", forbidden)
    return issuer, contract, rows, target, forbidden


@pytest.mark.parametrize("fault", ["none", "store", "conversation", "partial", "missing", "tampered", "ledger", "expired"])
def test_complete_mock_pin_then_existing_load_preserves_two_spends_without_reissue(fault, monkeypatch):
    pin, scope = mock_scope()
    issuer, contract, rows, target, forbidden = mock_issuer(scope, monkeypatch)
    if fault in {"store", "conversation"}:
        contract = replace(contract, binding=replace(contract.binding, **{fault + "_id": "other"}))
    elif fault == "partial":
        target.with_suffix.return_value.exists.return_value = True
    elif fault == "missing":
        target.read_bytes.side_effect = FileNotFoundError()
    elif fault == "tampered":
        target.read_bytes.return_value = b"{}"
    elif fault == "ledger":
        monkeypatch.setattr(live.LedgerIdentity, "capture", Mock(side_effect=ValueError("unknown ledger")))
    elif fault == "expired":
        issuer.clock = fixed_clock(scope.expires_at)
    def load():
        scoped.validate_resume_pin(pin, scope, asdict(scope), contract, clock=issuer.clock)
        return issuer.load_offline(contract)
    before = rows[:]
    if fault == "none":
        loaded = load()
        assert loaded.contract == contract and loaded.real_api_authorized is False
    else:
        with pytest.raises((ResponsesTransportError, ValueError, OSError)):
            load()
    assert rows == before and len(rows) == 2
    forbidden.assert_not_called()


def test_existing_scoped_contract_uses_pin_comparison_before_issuer(monkeypatch):
    from app.smoke import offline_identity_pin as pinning
    pin, scope = mock_scope()
    paths = SimpleNamespace(contract={"scoped_conditions": asdict(scope)}, authority=lambda:
        SimpleNamespace(registration=lambda: dict(store_id="store", character_id="smoke-test", conversation_id="conversation")))
    monkeypatch.setattr(scoped, "require_scoped_paths", lambda _: scope)
    monkeypatch.setattr(pinning, "read_offline_pin", lambda _: pin)
    monkeypatch.setattr("app.smoke.live_admission.AdmissionClock", fixed_clock)
    assert scoped.scoped_contract(paths) == scope.contract_for("store", "smoke-test", "conversation")
    paths.contract["scoped_conditions"]["credential_sha256"] = "0" * 64
    with pytest.raises(ResponsesTransportError):
        scoped.scoped_contract(paths)


def test_distinct_pid_receives_mock_pin_independently_and_preserves_window(tmp_path):
    pin, scope = mock_scope()
    fixture = tmp_path / "synthetic-registered-scope.json"
    fixture.write_text(json.dumps(asdict(scope)), encoding="utf-8")
    reports = []
    probe = Path(__file__).with_name("credential_enrollment_probe.py")
    for _ in range(2):
        child = subprocess.run([sys.executable, "-B", str(probe), str(fixture)], capture_output=True,
            text=True, encoding="utf-8", timeout=15)
        assert child.returncode == 0, child.stderr
        reports.append(json.loads(child.stdout.strip().splitlines()[-1]))
    assert reports[0]["pid"] != reports[1]["pid"]
    for report in reports:
        assert report["not_before"] == scope.not_before and report["expires_at"] == scope.expires_at
        assert report["capacity_revision"] == CAPACITY.revision
        assert report["source_pin_required"] and report["sealed"] and report["zero_issuance"]
        assert report["mock_spent"] == 2 and report["loaded_same_contract"]
    assert fixture.read_text(encoding="utf-8") == json.dumps(asdict(scope))
