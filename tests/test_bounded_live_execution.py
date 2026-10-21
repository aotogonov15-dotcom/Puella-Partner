"""Real seals stay shut; shared issuance/handoff is exercised as offline only."""

from dataclasses import replace
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.services.openai_chat_service import OpenAIChatServiceCancelled, OpenAIChatServiceError
from app.smoke.authority import OfflineAuthority
from app.smoke.budget import RequestBudget
from app.smoke.live_admission import AdmissionClock, DummyCredentialSource, OfflineRehearsalAuthorization
from app.models.model_capacity import CapacityRejected
from app.smoke.live_execution import (
    ExecutionGate, ExecutionIssuer, OfflineExecutionAuthorization,
    PreparedLiveExecutionTransport, PreparedRealTrialPaths, ProductExecutionObserver,
    RealExecutionAuthorization, SelectedCredentialLease,
)
from app.smoke.responses_transport import ResponsesTransportError
from app.smoke.trial import LONG_TEXT
from app.smoke.paths import IsolationError
from test_bounded_live_admission import READY, SELECTION, accepted, contract
from test_bounded_responses_transport import binding, no_network_or_credentials, paths, snapshot, sse


class ExecutionSdkProbe(PreparedLiveExecutionTransport):
    """Explicit test-source override: fixed Dummy + in-memory HTTP Mock only."""
    def __init__(self, paths, handler, *, issue=True, wire=None):
        self.paths, self.budget = paths, RequestBudget(paths)
        bound = binding(paths)
        self.conditions = contract(replace(bound, wire=wire) if wire is not None else bound)
        self.source = DummyCredentialSource(SELECTION)
        self.observation = READY
        self.handler = handler
        self.leases, self.closed_clients, self.evidence = [], [], []
        self._budget_blocked = False
        from app.smoke.fakes import FakeClient
        self._probe_client = FakeClient()
        auth = ExecutionIssuer(self.budget).issue_offline(self.conditions) if issue else None
        super().__init__(self.conditions, auth, self.budget, self.source, lambda _: self.observation)
        self._client = self._probe_client

    def _acquire_client(self):
        try:
            client, owned = self._acquire_execution(mock_transport=httpx.MockTransport(self.handler))
        except BaseException:
            state = self._attempt.get()
            if "lease" in state:
                self.leases.append(state["lease"])
            raise
        state = self._attempt.get()
        self.leases.append(state["lease"])
        self.evidence.append(state["proof"])
        self.closed_clients.append(client)
        return client, owned


def response(_):
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse())


def test_real_seals_before_source_properties_client_or_writes(paths, monkeypatch):
    import openai
    calls = []
    def forbidden(*args, **kwargs):
        calls.append(True)
        pytest.fail("real SDK or credential/owner callback")
    class Hostile:
        def __getattribute__(self, name):
            forbidden()
    monkeypatch.setattr(openai, "OpenAI", forbidden)
    c = contract(binding(paths))
    issuer = ExecutionIssuer(RequestBudget(paths))
    pseudo = issuer.issue_offline(c)
    forged = RealExecutionAuthorization(c, pseudo.ledger)
    for auth in (None, c, pseudo, forged, OfflineRehearsalAuthorization(c),
                 OfflineAuthority(paths).registration(), {"real_api_authorized": True}, Hostile()):
        provider = PreparedLiveExecutionTransport(c, auth, RequestBudget(paths), Hostile(), forbidden)
        provider._client = SimpleNamespace(responses=SimpleNamespace(stream=forbidden))
        for call, error_type in ((lambda: provider.check_real_authorization(auth, Hostile()), ResponsesTransportError),
                     (provider._acquire_client, ResponsesTransportError), (provider._create_client, ResponsesTransportError),
                     (lambda: provider.stream_snapshot_with_metrics(snapshot(c.binding)), OpenAIChatServiceError),
                     (lambda: provider.generate_reply("synthetic"), OpenAIChatServiceError)):
            # Following the first definitive refusal, UI preflight may reject
            # earlier via its existing base error; SDK/credential counts stay 0.
            with pytest.raises(error_type):
                call()
    for call in (lambda: issuer.issue_real(Hostile()), lambda: issuer.load_real(Hostile())):
        with pytest.raises(ResponsesTransportError):
            call()
    real_paths = PreparedRealTrialPaths(paths.root.parent / "sealed", trial_id=uuid4().hex,
                                        model="gpt-5-mini", max_output_tokens=2048)
    with pytest.raises(ResponsesTransportError):
        real_paths.initialize()
    assert not real_paths.root.exists() and not real_paths.authority().directory.exists()
    assert calls == [] and issuer.budget.inspect_trial() == []


def test_one_shot_issuance_exact_published_ledger_and_reload(paths):
    issuer, c = ExecutionIssuer(RequestBudget(paths)), contract(binding(paths))
    grant = issuer.issue_offline(c)
    record = OfflineAuthority(paths).directory / "execution-authorization.json"
    data = json.loads(record.read_bytes())
    assert data["authorization_id"] == "offline-execution:" + paths.identity
    assert data["real_api_authorized"] is False and type(grant) is OfflineExecutionAuthorization
    assert grant.ledger.registration_sha256 == sha256(OfflineAuthority(paths).registered.read_bytes()).hexdigest()
    assert issuer.load_offline(c) == grant
    with pytest.raises((ResponsesTransportError, IsolationError)):
        issuer.issue_offline(c)
    with pytest.raises(ResponsesTransportError):
        ExecutionGate(RealExecutionAuthorization(c, grant.ledger), issuer.budget).consume(accepted(c), READY, SELECTION)


@pytest.mark.parametrize("field", ["store_id", "root", "trial_id", "conversation_id", "character_id",
                                  "wire_cap", "timeout", "project", "revision", "instructions", "expiry"])
def test_published_conditions_cannot_be_retargeted(paths, field):
    issuer, c = ExecutionIssuer(RequestBudget(paths)), contract(binding(paths))
    grant = issuer.issue_offline(c)
    if field in {"store_id", "root", "trial_id", "conversation_id", "character_id"}:
        altered = replace(c, binding=replace(c.binding, **{field: "e" * 32}))
    elif field in {"wire_cap", "timeout"}:
        attr, value = ("max_output_tokens", 2048) if field == "wire_cap" else ("timeout_seconds", 7)
        altered = replace(c, binding=replace(c.binding, wire=replace(c.binding.wire, **{attr: value})))
    elif field == "project":
        altered = replace(c, credentials=replace(SELECTION, project_id="other-project"))
    else:
        attr, value = dict(revision=("conditions_revision", "other"), instructions=("instructions_sha256", "a" * 64),
                           expiry=("expires_at", "2026-10-20T00:01:00Z"))[field]
        altered = replace(c, **{attr: value})
    with pytest.raises(Exception):
        ExecutionGate(replace(grant, contract=altered), issuer.budget).consume(accepted(altered), READY, altered.credentials)
    assert issuer.budget.inspect_trial() == []


@pytest.mark.parametrize("fault", ["partial", "return_loss"])
def test_authorization_publication_unknown_never_reissues(paths, monkeypatch, fault):
    issuer, c = ExecutionIssuer(RequestBudget(paths)), contract(binding(paths))
    publish = RequestBudget._publish
    def broken(path, value):
        if fault == "partial":
            path.with_suffix(".pending").write_bytes(b"partial")
        else:
            publish(path, value)
        raise OSError("synthetic publication return loss")
    with monkeypatch.context() as patch:
        patch.setattr(RequestBudget, "_publish", broken)
        with pytest.raises(OSError):
            issuer.issue_offline(c)
    with pytest.raises((ResponsesTransportError, IsolationError)):
        issuer.issue_offline(c)
    if fault == "return_loss":
        assert issuer.load_offline(c).real_api_authorized is False
    else:
        with pytest.raises((ResponsesTransportError, IsolationError)):
            issuer.load_offline(c)
    if fault == "partial":
        with pytest.raises(IsolationError):
            issuer.budget.inspect_trial()
    else:
        assert issuer.budget.inspect_trial() == []


def test_shared_sdk_connection_spends_before_dummy_and_closes(paths):
    calls = []
    def handler(request):
        assert len(provider.budget.inspect_trial()) == len(calls) + 1
        calls.append(request)
        return response(request)
    provider = ExecutionSdkProbe(paths, handler)
    for n in (1, 2, 3):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding, n))
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding, 4))
    assert len(calls) == len(provider.leases) == 3
    assert [len(json.loads(r.content)["input"]) for r in calls] == [1, 3, 5]
    assert all(c.is_closed() for c in provider.closed_clients) and all(l.released for l in provider.leases)
    for request in calls:
        data = json.loads(request.content)
        assert data["instructions"] == LONG_TEXT and len(data["instructions"]) == 50000
        assert data["max_output_tokens"] == 4096 and data["model"] == "gpt-5-mini"
        assert request.headers["openai-project"] == SELECTION.project_id
        assert str(request.url) == provider.contract.binding.wire.endpoint
    for root in (paths.root, OfflineAuthority(paths).directory):
        assert all(b"dummy-offline-only" not in p.read_bytes() for p in root.rglob("*") if p.is_file())


@pytest.mark.parametrize("change", ["real_flag", "real_kind", "authorization_id", "ledger", "unknown"])
def test_changed_published_authorization_stops_existing_and_new_entry(paths, change):
    provider = ExecutionSdkProbe(paths, lambda _: pytest.fail("HTTP entry"))
    target = OfflineAuthority(paths).directory / "execution-authorization.json"
    record = json.loads(target.read_bytes())
    if change == "real_flag":
        record["real_api_authorized"] = True
    elif change == "real_kind":
        record["kind"] = "real-execution-grant-v1"
    elif change == "authorization_id":
        record["authorization_id"] = "real-api:" + paths.identity
    elif change == "ledger":
        record["ledger"]["directory_identity"][1] += 1
    else:
        record["unknown"] = "synthetic"
    target.write_bytes(RequestBudget._bytes(record))  # Only this run's new fault fixture.
    with pytest.raises(IsolationError):
        provider.budget.inspect_trial()
    with pytest.raises(IsolationError):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
    assert provider.leases == provider.closed_clients == []


@pytest.mark.parametrize("mock", [None, "not-a-mock"])
def test_dummy_cannot_be_connected_to_real_http(paths, mock):
    provider = ExecutionSdkProbe(paths, lambda _: pytest.fail("HTTP entry"))
    provider._acquire_client = lambda: provider._acquire_execution(mock_transport=mock)
    with pytest.raises(ResponsesTransportError):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
    assert provider.budget.inspect_trial() == [] and provider.leases == provider.closed_clients == []


@pytest.mark.parametrize("fault", ["constructor", "credential", "after_lease_stop", "after_lease_close",
                                  "selection", "source_reentry", "http", "entry_exception"])
def test_scoped_handoff_failures_close_and_release_without_retry(paths, monkeypatch, fault):
    import openai
    import traceback
    calls, stopped, acquired = [], [False], []
    def handler(request):
        calls.append(True)
        raise httpx.ReadTimeout("dummy-secret-must-not-escape", request=request)
    provider = ExecutionSdkProbe(paths, handler)
    original = DummyCredentialSource.acquire
    def acquire(source, proof):
        if fault == "credential":
            raise RuntimeError("dummy-secret-must-not-escape")
        lease = original(source, proof)
        acquired.append(lease)
        if fault == "after_lease_stop":
            stopped[0] = True
        elif fault == "after_lease_close":
            provider.close_admission()
        elif fault == "selection":
            source.selection = replace(SELECTION, project_id="foreign")
        elif fault == "source_reentry":
            with pytest.raises(OpenAIChatServiceError):
                provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
        return lease
    monkeypatch.setattr(DummyCredentialSource, "acquire", acquire)
    if fault == "constructor":
        def broken(**kwargs):
            acquired.append(kwargs["http_client"])
            raise RuntimeError("dummy-secret-must-not-escape")
        monkeypatch.setattr(openai, "OpenAI", broken)
    elif fault == "http":
        def broken(**kwargs):
            raise RuntimeError("dummy-secret-must-not-escape")
        monkeypatch.setattr(httpx, "Client", broken)
    with pytest.raises((ResponsesTransportError, OpenAIChatServiceCancelled)) as captured:
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding), is_cancelled=lambda: stopped[0])
    assert "dummy-secret-must-not-escape" not in "".join(traceback.format_exception(captured.value))
    assert all(l.released for l in acquired if hasattr(l, "released"))
    assert all(c.is_closed() for c in provider.closed_clients)
    assert all(h.is_closed for h in acquired if hasattr(h, "is_closed"))
    assert len(provider.budget.inspect_trial()) == 1
    assert len(calls) == (1 if fault in {"source_reentry", "entry_exception"} else 0)


@pytest.mark.parametrize("field", ["ready", "initial_committed", "recovery_clear", "appclose_open", "request_current"])
def test_owner_denial_before_secret_and_spend(paths, field):
    provider = ExecutionSdkProbe(paths, lambda _: pytest.fail("HTTP entry"))
    provider.observation = replace(READY, **{field: False})
    with pytest.raises(ResponsesTransportError):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
    assert provider.budget.inspect_trial() == [] and provider.leases == provider.closed_clients == []


@pytest.mark.parametrize("field", ["appclose_open", "recovery_clear"])
def test_owner_change_during_final_ledger_readback_stops_http(paths, monkeypatch, field):
    calls = []
    provider = ExecutionSdkProbe(paths, lambda request: (calls.append(True), response(request))[1])
    original, checks = provider._execution_gate.validate_spent, []
    def changed(*args):
        original(*args)
        checks.append(True)
        if len(checks) == 5:  # Final before_send, after constructor + lease.
            provider.observation = replace(READY, **{field: False})
    monkeypatch.setattr(provider._execution_gate, "validate_spent", changed)
    with pytest.raises(ResponsesTransportError):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
    assert len(checks) == 5 and calls == []
    assert len(provider.budget.inspect_trial()) == 1
    assert provider.leases[0].released and provider.closed_clients[0].is_closed()


@pytest.mark.parametrize("boundary", [2, 5])
def test_expiry_during_ledger_readback_prevents_secret_or_http(paths, monkeypatch, boundary):
    calls = []
    provider = ExecutionSdkProbe(paths, lambda request: (calls.append(True), response(request))[1], issue=False)
    c = replace(provider.conditions, expires_at="2026-10-21T01:00:00Z")
    now = [datetime.fromisoformat("2026-10-21T00:59:59+00:00").timestamp()]
    tick = [1]
    clock = AdmissionClock(wall=lambda: now[0], steady=lambda: tick[0])
    auth = ExecutionIssuer(provider.budget, clock=clock).issue_offline(c)
    provider._admission_contract, provider.admission_clock = c, clock
    provider.capacity_clock = clock.capacity
    provider._execution_gate = ExecutionGate(auth, provider.budget, clock=clock)
    original, checks = provider._execution_gate.validate_spent, []
    def changed(*args):
        original(*args)
        checks.append(True)
        if len(checks) == boundary:
            now[0] += 2
            tick[0] += 2
    monkeypatch.setattr(provider._execution_gate, "validate_spent", changed)
    with pytest.raises((ResponsesTransportError, CapacityRejected)):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
    assert len(checks) == boundary and calls == []
    assert len(provider.budget.inspect_trial()) == 1
    if boundary == 2:
        assert provider.leases == provider.closed_clients == []
    else:
        assert provider.leases[0].released and provider.closed_clients[0].is_closed()


@pytest.mark.parametrize("fault", ["return_loss", "unknown"])
def test_quota_unknown_before_secret_never_retries(paths, monkeypatch, fault):
    provider = ExecutionSdkProbe(paths, lambda _: pytest.fail("HTTP entry"))
    reserve = provider.budget.reserve_trial
    if fault == "return_loss":
        def lost(*args):
            reserve(*args)
            raise RuntimeError("synthetic spend return loss")
        monkeypatch.setattr(provider.budget, "reserve_trial", lost)
    else:
        def broken(path, value):
            path.with_suffix(".pending").write_bytes(b"partial")
            raise RuntimeError("synthetic UNKNOWN")
        monkeypatch.setattr(provider.budget, "_publish", broken)
    for _ in range(2):
        with pytest.raises(Exception):
            provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
    assert provider.leases == provider.closed_clients == []


def test_selected_lease_redacts_and_releases_reference():
    lease = SelectedCredentialLease(SELECTION, "synthetic-dummy-value")
    assert "synthetic-dummy-value" not in repr(lease)
    assert lease.for_sdk() == "synthetic-dummy-value"
    lease.release()
    lease.release()
    with pytest.raises(ResponsesTransportError):
        lease.for_sdk()


def test_shared_execution_six_pid_competition_keeps_three_slots(paths):
    repo = Path(__file__).resolve().parents[1]
    ExecutionIssuer(RequestBudget(paths)).issue_offline(contract(binding(paths)))
    children = [subprocess.Popen([sys.executable, "-B", str(repo / "tests/bounded_live_execution_spend_probe.py"),
        str(paths.root), paths.identity, str(n), "send"], cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for n in range(1, 7)]
    reports = []
    try:
        for child in children:
            stdout, stderr = child.communicate(timeout=45)
            reports.append(dict(pid=child.pid, code=child.returncode,
                                stdout=stdout.decode(errors="replace"), stderr=stderr.decode(errors="replace")))
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.communicate()
    with (paths.logs / "execution-competition.json").open("x") as file:
        json.dump(reports, file)
    assert all(r["code"] in {7, 32} for r in reports), reports
    rows = RequestBudget(paths).inspect_trial()
    # A lock timeout may safely reject before or after durable consumption.
    # It need not deliver every available slot; it must never create a fourth.
    assert len(rows) == len({row[1] for row in rows}) <= 3
    assert sum(r["code"] == 32 for r in reports) <= len(rows)


def test_kill_after_spend_before_secret_has_no_refund(paths):
    import time
    repo = Path(__file__).resolve().parents[1]
    ExecutionIssuer(RequestBudget(paths)).issue_offline(contract(binding(paths)))
    args = [sys.executable, "-B", str(repo / "tests/bounded_live_execution_spend_probe.py"),
            str(paths.root), paths.identity, "1"]
    child = subprocess.Popen(args + ["wait"], cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 25
        while not (paths.logs / "execution-before-secret.json").exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        assert (paths.logs / "execution-before-secret.json").is_file()
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=10)
    replay = subprocess.run(args + ["send"], cwd=repo, capture_output=True, timeout=30)
    assert replay.returncode == 7, replay.stderr[-2000:]
    assert len(RequestBudget(paths).inspect_trial()) == 1


def test_registry_lock_failure_is_typed_before_secret_without_retry(paths, monkeypatch):
    import sqlite3
    provider = ExecutionSdkProbe(paths, lambda _: pytest.fail("HTTP entry"))
    connect, attempts = sqlite3.connect, []
    class Busy:
        def __init__(self, inner):
            self.inner = inner
        def execute(self, sql, *args):
            if sql == "BEGIN IMMEDIATE":
                attempts.append(True)
                raise sqlite3.OperationalError("synthetic database is locked")
            return self.inner.execute(sql, *args)
        def close(self):
            self.inner.close()
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *args, **kwargs: Busy(connect(*args, **kwargs)))
        with pytest.raises(OpenAIChatServiceError):
            provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
    assert attempts == [True] and provider.leases == provider.closed_clients == []
    assert provider.budget.inspect_trial() == []


@pytest.mark.parametrize("mode", ["conversation", "denied"])
def test_execution_product_distinct_pid_e2e(paths, mode):
    repo = Path(__file__).resolve().parents[1]
    reports = []
    for step in (("first", "resume") if mode == "conversation" else ("execution-denied",)):
        child = subprocess.run([sys.executable, "-B", str(repo / "tests/bounded_live_execution_probe.py"),
            step, str(paths.root), paths.identity], cwd=repo, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=45)
        assert child.returncode == 0, (step, child.returncode, child.stdout[-1000:], child.stderr[-2500:])
        reports.append(json.loads(child.stdout.strip().splitlines()[-1]))
    if mode == "conversation":
        first, resumed = reports
        assert first["pid"] != resumed["pid"]
        assert first["store"] == resumed["store"] and first["conversation"] == resumed["conversation"]
        assert first["request_history"] == [0, 1] and resumed["request_history"] == [2]
        assert first["voices"] == first["leases_released"] == first["clients_closed"] == 2
        assert resumed["voices"] == resumed["leases_released"] == resumed["clients_closed"] == 1
        assert resumed["draft_preserved"] and all(r["final_only"] and r["stop"] for r in reports)
    else:
        assert reports[0]["accepted_terminal_preserved"] and reports[0]["draft_preserved"]
        assert reports[0]["voices"] == reports[0]["leases_released"] == reports[0]["clients_closed"] == 0
    assert all(r["normal_appclose"] and r["physical_return"] for r in reports)
