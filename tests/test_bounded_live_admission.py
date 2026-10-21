"""Offline admission rehearsals. Only this test module can attach an SDK Mock."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime
from hashlib import sha256
import json
from types import SimpleNamespace

import httpx
import pytest

from app.models.model_capacity import CAPACITY, CapacityRejected
from app.services.openai_chat_service import OpenAIChatServiceCancelled
from app.smoke.budget import RequestBudget
from app.smoke.live_admission import (
    AcceptedAdmissionRequest, AdmissionClock, CredentialSelection, DummyCredentialLease,
    DummyCredentialSource, LiveAdmissionContract, OfflineAdmissionGate,
    OfflineRehearsalAuthorization, PreparedLiveAdmissionTransport, ProductAdmissionObservation,
)
from app.smoke.responses_transport import AcceptedResponsesRequest, ResponsesTransportError
from app.smoke.trial import LONG_TEXT
from test_bounded_responses_transport import (
    OfflineSdkProbe, binding, no_network_or_credentials, paths, snapshot, sse,
)


READY = ProductAdmissionObservation(True, True, True, True, True)
SELECTION = CredentialSelection("project-offline", "key-selection-offline")


def contract(bound, instructions=LONG_TEXT):
    return LiveAdmissionContract("candidate:" + bound.trial_id, bound,
        sha256(instructions.encode()).hexdigest(), SELECTION, "offline-rehearsal-r1",
        "2026-10-20T00:00:00Z", CAPACITY.expires_at)


def accepted(c, number=1):
    return AcceptedAdmissionRequest(c, AcceptedResponsesRequest(c.binding, snapshot(c.binding, number)))


def gate(paths, c=None, **kwargs):
    c = c or contract(binding(paths))
    return OfflineAdmissionGate(OfflineRehearsalAuthorization(c), RequestBudget(paths), **kwargs)


class AdmissionSdkProbe(OfflineSdkProbe):
    """Explicit source substitution in tests, with spend before dummy/client."""
    def __init__(self, paths, handler, *, conditions=None):
        super().__init__(paths, handler)
        self.conditions = conditions or contract(self.transport_binding)
        self.gate = OfflineAdmissionGate(OfflineRehearsalAuthorization(self.conditions), self.budget)
        self.source = DummyCredentialSource(self.conditions.credentials)
        self.leases, self.evidence = [], []
        self.observation = READY
        self._before_send = self._check_spent

    def _acquire_client(self):
        wire_request = self._wire_request.get()
        request = AcceptedAdmissionRequest(self.conditions, wire_request)
        proof, lease = self.gate.acquire_dummy(request, self.observation, self.source)
        self.evidence.append(proof)
        self.leases.append(lease)
        from openai import OpenAI
        wire = self.transport_binding.wire
        mock = httpx.MockTransport(self.handler)
        assert type(mock) is httpx.MockTransport
        http = httpx.Client(transport=mock, **wire.http_options())
        try:
            client = OpenAI(api_key=lease.for_http_mock(), admin_api_key="", organization="",
                project=self.conditions.credentials.project_id, webhook_secret="",
                http_client=http, **wire.sdk_options())
        except BaseException:
            http.close()
            raise
        self.closed_clients.append(client)
        return client, True

    def _check_spent(self):
        assert self.evidence[-1].request.wire_request is self._wire_request.get()
        self.gate.validate_consumed(self.evidence[-1], self.observation, self.source.selection)

    def stream_snapshot_with_metrics(self, snapshot, **kwargs):
        try:
            return super().stream_snapshot_with_metrics(snapshot, **kwargs)
        finally:
            for lease in self.leases:
                lease.release()


def test_real_client_and_credential_callbacks_always_zero(paths, monkeypatch):
    import openai
    from app.smoke.authority import OfflineAuthority
    def forbidden(*args, **kwargs):
        pytest.fail("real client or credential acquisition reached")
    monkeypatch.setattr(openai, "OpenAI", forbidden)
    c = contract(binding(paths))
    provider = PreparedLiveAdmissionTransport(c)
    provider._client = SimpleNamespace(responses=SimpleNamespace(stream=forbidden))
    for authorization in (None, c, OfflineRehearsalAuthorization(c),
                          OfflineAuthority(paths).registration(), {"real_api_authorized": True}):
        with pytest.raises(ResponsesTransportError):
            provider.check_real_authorization(authorization, forbidden)
    for call in (provider._acquire_client, provider._create_client,
                 lambda: provider.stream_snapshot_with_metrics(snapshot(c.binding)),
                 lambda: provider.generate_reply("synthetic")):
        with pytest.raises(ResponsesTransportError):
            call()
    assert RequestBudget(paths).inspect_trial() == []
    with pytest.raises(AttributeError):
        provider.contract = c
    with pytest.raises(ResponsesTransportError):
        OfflineAdmissionGate(OfflineAuthority(paths).registration(), RequestBudget(paths))


@pytest.mark.parametrize("field,value", [("ready", False), ("initial_committed", False),
    ("recovery_clear", False), ("appclose_open", False), ("request_current", False), ("ready", 1)])
def test_product_gates_before_dummy_client_or_spend(paths, field, value):
    provider = AdmissionSdkProbe(paths, lambda _: pytest.fail("HTTP entry"))
    provider.observation = replace(READY, **{field: value})
    with pytest.raises(ResponsesTransportError):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
    assert provider.leases == provider.closed_clients == []
    assert provider.budget.inspect_trial() == []


@pytest.mark.parametrize("change", ["store", "root", "trial", "conversation", "character",
                                  "wire_cap", "timeout", "instructions", "revision", "credentials"])
def test_accepted_contract_cannot_be_retargeted(paths, change):
    original = contract(binding(paths))
    request = accepted(original)
    if change in {"store", "root", "trial", "conversation", "character"}:
        field = dict(store="store_id", root="root", trial="trial_id", conversation="conversation_id",
                     character="character_id")[change]
        modified = replace(original, binding=replace(original.binding, **{field: "e" * 32}))
    elif change in {"wire_cap", "timeout"}:
        field, value = ("max_output_tokens", 8192) if change == "wire_cap" else ("timeout_seconds", 15)
        modified = replace(original, binding=replace(original.binding,
            wire=replace(original.binding.wire, **{field: value})))
    else:
        field, value = dict(instructions=("instructions_sha256", "a" * 64),
            revision=("conditions_revision", "unapproved"),
            credentials=("credentials", CredentialSelection("foreign-project", "foreign-selection")))[change]
        modified = replace(original, **{field: value})
    # Valid conditions copied into another pseudo grant cannot rewrite accepted input.
    with pytest.raises(ResponsesTransportError):
        gate(paths, modified).acquire_dummy(request, READY, DummyCredentialSource(SELECTION))
    assert RequestBudget(paths).inspect_trial() == []
    with pytest.raises(FrozenInstanceError):
        request.contract.binding.wire.timeout_seconds = 15
    assert request.wire_request.create_kwargs()["max_output_tokens"] == 4096


@pytest.mark.parametrize("field,value", [("store_id", "e" * 32), ("root", "e" * 32),
    ("trial_id", "e" * 32), ("conversation_id", "e" * 32), ("character_id", "foreign")])
def test_matching_pseudo_grant_still_requires_registered_identity(paths, field, value):
    c = contract(replace(binding(paths), **{field: value}))
    with pytest.raises(ResponsesTransportError):
        gate(paths, c).inspect(accepted(c), READY, SELECTION)
    assert RequestBudget(paths).inspect_trial() == []


@pytest.mark.parametrize("when", ["expired", "not_yet", "capacity_expired", "rollback", "nan"])
def test_expiry_and_clock_anomalies_before_dummy(paths, when):
    c = contract(binding(paths))
    start = datetime.fromisoformat(c.not_before.replace("Z", "+00:00")).timestamp()
    end = datetime.fromisoformat(c.expires_at.replace("Z", "+00:00")).timestamp()
    now = [start + 3600]
    clock = AdmissionClock(wall=lambda: now[0], steady=lambda: 1)
    g = gate(paths, c, clock=clock)
    if when == "expired":
        g.authorization = OfflineRehearsalAuthorization(replace(c, expires_at="2026-10-20T00:30:00Z"))
        request = accepted(g.authorization.contract)
    else:
        now[0] = {"not_yet": start - 1, "capacity_expired": end, "rollback": now[0] - 1,
                  "nan": float("nan")}[when]
        request = accepted(c)
    with pytest.raises((ResponsesTransportError, CapacityRejected)):
        g.acquire_dummy(request, READY, DummyCredentialSource(SELECTION))
    assert g.budget.inspect_trial() == []


def test_three_mock_sends_share_frozen_wire_and_release_leases(paths):
    calls = []
    def handler(request):
        proof = provider.evidence[-1]
        assert len(provider.budget.inspect_trial()) == proof.slot == len(calls) + 1
        assert proof.real_api_authorized is False
        assert proof.quota_sha256 == sha256((paths.quota / f"{proof.slot:04}.json").read_bytes()).hexdigest()
        calls.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse())
    provider = AdmissionSdkProbe(paths, handler)
    for number in (1, 2, 3):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding, number))
    with pytest.raises(Exception):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding, 4))
    assert len(calls) == len(provider.leases) == 3
    assert [len(c["input"]) for c in calls] == [1, 3, 5]
    assert all(c["instructions"] == LONG_TEXT and len(c["instructions"]) == 50000
               and c["max_output_tokens"] == provider.conditions.binding.wire.max_output_tokens for c in calls)
    assert all(lease.released and "dummy-offline-only" not in repr(lease) for lease in provider.leases)
    assert all(client.is_closed() for client in provider.closed_clients)
    from app.smoke.authority import OfflineAuthority
    for root in (paths.root, OfflineAuthority(paths).directory):
        assert all(b"dummy-offline-only" not in p.read_bytes() for p in root.rglob("*") if p.is_file())


@pytest.mark.parametrize("fault", ["auth", "timeout", "stop_race", "appclose_race", "interruption"])
def test_failures_release_dummy_and_never_retry_or_leak(paths, fault):
    calls, stopped = [], False
    def handler(request):
        nonlocal stopped
        calls.append(True)
        if fault == "auth":
            return httpx.Response(401, json={"error": {"message": "dummy-secret-must-not-escape"}})
        if fault in {"stop_race", "appclose_race"}:
            stopped = True
            if fault == "appclose_race":
                provider.close_admission()
        if fault == "interruption":
            raise httpx.ConnectError("dummy-secret-must-not-escape", request=request)
        raise httpx.ReadTimeout("dummy-secret-must-not-escape", request=request)
    provider = AdmissionSdkProbe(paths, handler)
    snap = snapshot(provider.transport_binding)
    with pytest.raises((ResponsesTransportError, OpenAIChatServiceCancelled)) as captured:
        provider.stream_snapshot_with_metrics(snap, is_cancelled=lambda: stopped)
    import traceback
    assert "dummy-secret" not in "".join(traceback.format_exception(captured.value))
    with pytest.raises(Exception):
        provider.stream_snapshot_with_metrics(snap)
    assert len(calls) == len(provider.budget.inspect_trial()) == len(provider.leases) == 1
    assert provider.leases[0].released and all(c.is_closed() for c in provider.closed_clients)


def test_unapproved_callback_and_project_selection_never_acquired(paths):
    g = gate(paths)
    request = accepted(g.authorization.contract)
    def forbidden(*args):
        pytest.fail("credential callback invoked")
    with pytest.raises(ResponsesTransportError):
        g.acquire_dummy(request, READY, forbidden)
    with pytest.raises(ResponsesTransportError):
        g.acquire_dummy(request, READY, DummyCredentialSource(CredentialSelection("foreign", "foreign")))
    assert g.budget.inspect_trial() == []
    lease = DummyCredentialLease()
    lease.release()
    lease.release()
    with pytest.raises(ResponsesTransportError):
        lease.for_http_mock()


@pytest.mark.parametrize("fault", ["return_loss", "unknown", "expired_after_spend"])
def test_consumption_uncertainty_or_expiry_never_acquires_dummy(paths, fault, monkeypatch):
    provider = AdmissionSdkProbe(paths, lambda _: pytest.fail("HTTP entry"))
    if fault == "unknown":
        def broken(path, value):
            path.with_suffix(".pending").write_bytes(b"partial")
            raise OSError("synthetic UNKNOWN")
        monkeypatch.setattr(provider.budget, "_publish", broken)
    else:
        reserve = provider.budget.reserve_trial
        if fault == "expired_after_spend":
            c = replace(provider.conditions, expires_at="2026-10-21T01:00:00Z")
            provider.conditions = c
            provider.gate.authorization = OfflineRehearsalAuthorization(c)
            now = [datetime.fromisoformat("2026-10-21T00:59:59+00:00").timestamp()]
            tick = [1]
            provider.gate.clock = AdmissionClock(wall=lambda: now[0], steady=lambda: tick[0])
        def lost(*args):
            slot = reserve(*args)
            if fault == "return_loss":
                raise OSError("synthetic return loss after durable spend")
            now[0] += 2
            tick[0] += 2
            return slot
        monkeypatch.setattr(provider.budget, "reserve_trial", lost)
    snap = snapshot(provider.transport_binding)
    with pytest.raises(Exception):
        provider.stream_snapshot_with_metrics(snap)
    assert provider.leases == provider.closed_clients == []
    with pytest.raises(Exception):
        provider.stream_snapshot_with_metrics(snap)
    if fault != "unknown":
        assert len(provider.budget.inspect_trial()) == 1
    else:
        with pytest.raises(Exception):
            provider.budget.inspect_trial()


def test_plan_environment_and_pseudo_flag_cannot_open_real_client(paths, monkeypatch):
    c = contract(binding(paths))
    provider = PreparedLiveAdmissionTransport(c)
    for name, value in {"PUELLA_REAL_API_AUTHORIZED": "1", "OPENAI_BASE_URL": "https://example.invalid",
                        "OPENAI_MODEL": "foreign", "PUELLA_TRIAL_TIMEOUT": "15"}.items():
        monkeypatch.setenv(name, value)
    pseudo = OfflineRehearsalAuthorization(c)
    with pytest.raises(FrozenInstanceError):
        pseudo.real_api_authorized = True
    with pytest.raises(ResponsesTransportError):
        provider.check_real_authorization(pseudo)
    assert accepted(c).wire_request.create_kwargs()["max_output_tokens"] == 4096
    assert provider.contract.binding.wire.timeout_seconds == 30
    assert RequestBudget(paths).inspect_trial() == []


@pytest.mark.parametrize("when", ["before", "expiry"])
def test_authorization_window_independent_of_capacity_window(paths, when):
    c = replace(contract(binding(paths)), not_before="2026-10-21T02:00:00Z",
                expires_at="2026-10-21T03:00:00Z")
    now = datetime.fromisoformat(("2026-10-21T01:00:00+00:00" if when == "before"
                                 else "2026-10-21T03:00:00+00:00")).timestamp()
    g = gate(paths, c, clock=AdmissionClock(wall=lambda: now, steady=lambda: 1))
    with pytest.raises(ResponsesTransportError):
        g.acquire_dummy(accepted(c), READY, DummyCredentialSource(SELECTION))
    assert g.budget.inspect_trial() == []


def test_admission_sdk_mock_product_history_in_distinct_pids(paths):
    from pathlib import Path
    import subprocess
    import sys
    repo = Path(__file__).resolve().parents[1]
    reports = []
    for mode in ("first", "resume"):
        child = subprocess.run([sys.executable, "-B", str(repo / "tests/bounded_live_admission_probe.py"),
            mode, str(paths.root), paths.identity], cwd=repo, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=45)
        assert child.returncode == 0, (mode, child.returncode, child.stdout[-1000:], child.stderr[-2000:])
        reports.append(json.loads(child.stdout.strip().splitlines()[-1]))
    first, resumed = reports
    assert first["pid"] != resumed["pid"]
    assert first["store"] == resumed["store"] and first["conversation"] == resumed["conversation"]
    assert first["request_history"] == [0, 1] and resumed["request_history"] == [2]
    assert first["voices"] == first["leases_released"] == first["clients_closed"] == 2
    assert resumed["voices"] == resumed["leases_released"] == resumed["clients_closed"] == 1
    assert resumed["draft_preserved"]
    assert all(r["normal_appclose"] and r["physical_return"] and r["final_only"] and r["stop"] for r in reports)
    assert len(RequestBudget(paths).inspect_trial()) == 3


def test_real_authorization_denial_preserves_accepted_terminal_and_draft(paths):
    from pathlib import Path
    import subprocess
    import sys
    repo = Path(__file__).resolve().parents[1]
    child = subprocess.run([sys.executable, "-B", str(repo / "tests/bounded_live_admission_probe.py"),
        "admission-denied", str(paths.root), paths.identity], cwd=repo, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=45)
    assert child.returncode == 0, (child.returncode, child.stdout[-1000:], child.stderr[-2000:])
    facts = json.loads(child.stdout.strip().splitlines()[-1])
    assert facts["accepted_terminal_preserved"] and facts["draft_preserved"]
    assert facts["normal_appclose"] and facts["physical_return"]
    assert facts["voices"] == facts["leases_released"] == facts["clients_closed"] == 0
    assert RequestBudget(paths).inspect_trial() == []


@pytest.mark.parametrize("changed", ["expiry", "appclose", "selection", "proof"])
def test_change_after_dummy_handoff_stops_before_http_without_refund(paths, changed):
    provider = AdmissionSdkProbe(paths, lambda _: pytest.fail("HTTP entry"))
    now = [datetime.fromisoformat("2026-10-21T00:59:59+00:00").timestamp()]
    tick = [1]
    provider.conditions = replace(provider.conditions, expires_at="2026-10-21T01:00:00Z")
    provider.gate.authorization = OfflineRehearsalAuthorization(provider.conditions)
    provider.gate.clock = AdmissionClock(wall=lambda: now[0], steady=lambda: tick[0])
    acquire = provider._acquire_client
    def changed_after_acquire():
        result = acquire()
        if changed == "expiry":
            now[0] += 2
            tick[0] += 2
        elif changed == "appclose":
            provider.observation = replace(READY, appclose_open=False)
        elif changed == "selection":
            provider.source.selection = CredentialSelection("foreign", "foreign")
        else:
            provider.evidence[-1] = replace(provider.evidence[-1], quota_sha256="a" * 64)
        return result
    provider._acquire_client = changed_after_acquire
    with pytest.raises(ResponsesTransportError):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
    assert len(provider.budget.inspect_trial()) == len(provider.leases) == 1
    assert provider.leases[0].released and all(c.is_closed() for c in provider.closed_clients)
