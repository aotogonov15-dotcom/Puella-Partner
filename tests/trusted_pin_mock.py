"""Explicit test-only authority observations; no fixed registry/slot creation."""
from contextlib import contextmanager
from dataclasses import asdict
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from app.smoke import live_execution as live
from app.smoke.authority import KIND, OfflineAuthority, NEW_STORE
from app.smoke.budget import RequestBudget
from app.smoke.trial import TrialPaths
from test_credential_enrollment_wiring import fixed_clock
from app.models.model_capacity import CapacityClock

ORIGINAL_ISSUE = live.ExecutionIssuer._issue


def install_mock_authority(monkeypatch, root, scope, *, rows=None, issued_at="2026-10-22T01:00:00Z", real_domain=False):
    """Registry is the Mock trust source; root/CLI supplies no complete scope.

    Actual preparation(), _conditions(), _load() and record canonical checks
    run. OS/Store/SQLite lock observations are explicit Mock substitutions.
    """
    monkeypatch.setattr("app.smoke.trial.CAPACITY_CLOCK", CapacityClock(
        wall=lambda: 1792670400.0, steady=lambda: 100))  # 2026-10-22T12:00:00Z
    path_type = live.PreparedRealTrialPaths if real_domain else TrialPaths
    paths = path_type(root, trial_id=scope.trial_id, model=scope.wire.model, max_output_tokens=4096,
                      max_requests=scope.max_requests)
    contract = {**paths.contract, "scoped_conditions": asdict(scope)}
    kind = live.REAL_LEDGER_KIND if real_domain else KIND
    preparation = dict(kind=kind, state="PREPARING", contract=contract,
                       parent_identity=[1, 2], new_store=NEW_STORE)
    root.parent.mkdir(parents=True, exist_ok=True)
    file = root.parent / "mock-preparing.json"
    if not file.exists():
        file.write_bytes(RequestBudget._bytes(preparation))
    else:
        assert file.read_bytes() == RequestBudget._bytes(preparation)
    ledger = live.LedgerIdentity("mock-authority", (1,), (2,), (3,), (4,), "0" * 64, "1" * 64)
    c = scope.contract_for("store", "smoke-test", "c" * 32)
    grant_type = live.RealExecutionAuthorization if real_domain else live.OfflineExecutionAuthorization
    grant = grant_type(c, ledger, issued_at)
    target = root.parent / "execution-authorization.json"
    if not target.exists():
        target.write_bytes(RequestBudget._bytes(live.ExecutionIssuer._record(grant)))
    else:
        assert target.read_bytes() == RequestBudget._bytes(live.ExecutionIssuer._record(grant))
    preparation["execution_authorization"] = live.ExecutionIssuer._record(grant)
    registration = dict(kind=kind, real_api_authorized=False, store_id="store",
                        character_id="smoke-test", conversation_id="c" * 32)
    rows = list(rows or [])
    registry = Mock()
    registry.execute.return_value.fetchone.side_effect = lambda: (RequestBudget._bytes(preparation).decode(),)
    def execute(sql, arguments):
        if sql.startswith("SELECT"):
            return registry.execute.return_value
        assert sql.startswith("UPDATE trials SET preparation=")
        matched = arguments[3] == RequestBudget._bytes(preparation).decode()
        if matched:
            preparation.clear()
            preparation.update(json.loads(arguments[0]))
        return SimpleNamespace(rowcount=1 if matched else 0)
    registry.execute.side_effect = execute
    authorities = []
    @contextmanager
    def registry_lock():
        yield registry
    def authority_for(p):
        a = live.PreparedRealAuthority(p) if real_domain else OfflineAuthority(p)
        a.directory = root.parent
        a.preparing = file
        a.registry = registry_lock
        def registered(connection=None):
            a.preparation(registry)
            return registration
        a.registration = registered
        @contextmanager
        def locked(*, commit_registry=False):
            yield None, None, registered(), rows, None, registry
            if commit_registry:
                expected = a.execution_anchor(registry)
                registry.commit()
                assert expected is not None and a.execution_anchor(registry) == expected
        a.locked = locked
        authorities.append(a)
        return a
    monkeypatch.setattr(path_type, "authority", authority_for)
    monkeypatch.setattr("app.smoke.authority.identity", lambda _: [1, 2])
    monkeypatch.setattr(live.LedgerIdentity, "capture", Mock(return_value=ledger))
    forbidden = Mock(side_effect=AssertionError("no issuance, registration or slot publication"))
    monkeypatch.setattr(live.ExecutionIssuer, "_issue", forbidden)
    monkeypatch.setattr(RequestBudget, "reserve_trial", forbidden)
    monkeypatch.setattr(RequestBudget, "_publish", forbidden)
    return SimpleNamespace(paths=paths, preparation=preparation, registration=registration, rows=rows,
        target=target, file=file, ledger=ledger, grant=grant, forbidden=forbidden, registry=registry,
        authorities=authorities, clock=fixed_clock())


def mock_execution(scope, issuer, grant, fixture):
    """Actual gate/transport over a Mock budget API and Fake provider, no SDK.

    Slot publication here is a test observation, never authority.begin or a
    durable-authority claim. Real budget durability has separate saved evidence.
    """
    from app.smoke.fakes import FakeClient
    from app.smoke.live_admission import AcceptedAdmissionRequest, DummyCredentialSource, DummyCredentialLease
    from app.smoke.live_execution import PreparedLiveExecutionTransport, ProductAdmissionObservation
    from app.smoke.responses_transport import ResponsesTransportError, TransportFailure
    budget = issuer.budget
    budget.inspect_trial = Mock(side_effect=lambda: fixture.rows[:])
    def reserve(request, conversation, store):
        if ((conversation, store) != ("c" * 32, "store") or len(fixture.rows) >= 3
                or any(row[1] == request for row in fixture.rows)):
            raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED)
        slot = len(fixture.rows) + 1
        fixture.rows.append((slot, request, conversation, store))
        budget.paths.quota.mkdir(parents=True, exist_ok=True)
        (budget.paths.quota / f"{slot:04}.json").write_bytes(RequestBudget._bytes(dict(slot=slot, request=request)))
        return slot
    budget.reserve_trial = Mock(side_effect=reserve)
    class MockExecution(PreparedLiveExecutionTransport):
        def _acquire_client(self):
            state = self._attempt.get()
            state["entered"] = True
            request = AcceptedAdmissionRequest(self.contract, self._wire_request.get())
            proof = self._execution_gate.consume(request, self._observe(request), self._credential_source.selection)
            state["proof"], state["lease"] = proof, DummyCredentialLease()
            self._known_consumed = proof.slot
            self._validate_entry()
            client = FakeClient()
            client.close = Mock()
            state.update(client=client, client_ready=True)
            self.clients.append(client)
            return client, True
    source = DummyCredentialSource(scope.credentials)
    if type(grant) is live.RealExecutionAuthorization:
        # Synthetic registry/grant fixture only. FakeClient never asks for an
        # SDK key; production seals are substituted explicitly by each test.
        source = live.ScopedCredentialAdapter(scope.credentials, lambda *_: "dummy-offline-only",
                                               source_id=scope.credential_source)
    provider = MockExecution(grant.contract, grant, budget, source,
        lambda _: ProductAdmissionObservation(True, True, True, True, True), clock=fixture.clock)
    provider.clients = []
    # This subclass constructs FakeClient + DummyCredentialLease, never an SDK
    # or native IO. Keep its explicit offline seam separate from the exact-type
    # production scoped entry guard (tested with the real transport elsewhere).
    provider._before_send = provider._validate_entry
    return provider
