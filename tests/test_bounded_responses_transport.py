"""Real SDK serialization over an in-memory HTTP Mock; no real authorization."""

from dataclasses import FrozenInstanceError, replace
from datetime import datetime
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.models.chat_context import HistoricalPair
from app.models.chat_context_v2 import ChatContextSnapshotV2
from app.models.chat_execution import ResponseCompleteness
from app.models.conversation import ConversationId, TurnId
from app.models.model_capacity import CAPACITY, CapacityClock, CapacityRejected
from app.smoke.authority import OfflineAuthority
from app.smoke.responses_transport import (
    AcceptedResponsesRequest, ENDPOINT, PreparedResponsesTransport,
    ResponsesTransportError, ResponsesWirePlan, TransportFailure, TrialTransportBinding,
)
from app.smoke.trial import BoundedTrialService, LONG_TEXT, TrialPaths


@pytest.fixture(autouse=True)
def no_network_or_credentials(monkeypatch):
    import socket
    def forbidden(*args, **kwargs):
        pytest.fail("external network or credential lookup attempted")
    for name in ("create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket.socket, "sendto", forbidden)
    getenv = os.environ.get
    def guarded(name, *args):
        if name in {"OPENAI_API_KEY", "OPENAI_ADMIN_KEY", "OPENAI_WEBHOOK_SECRET"}:
            forbidden()
        return getenv(name, *args)
    monkeypatch.setattr(os.environ, "get", guarded)


@pytest.fixture
def paths(tmp_path):
    return TrialPaths(tmp_path / "transport", trial_id=uuid4().hex,
                      model="gpt-5-mini", max_output_tokens=4096).initialize()


def binding(paths):
    registration = OfflineAuthority(paths).registration()
    return TrialTransportBinding(paths.identity, str(paths.root), registration["store_id"],
        registration["character_id"], registration["conversation_id"], ResponsesWirePlan(4096, 30.0))


def snapshot(bound, number=1):
    pairs = tuple(HistoricalPair(TurnId(f"{n:032x}"), n, f" synthetic {n}\r\n", f"answer {n}")
                  for n in range(1, number))
    return ChatContextSnapshotV2(ConversationId(bound.conversation_id), bound.character_id,
        TurnId(f"{number:032x}"), number, "  current\u00a0 ", LONG_TEXT, pairs, 0, number - 1)


def sse(status="completed", *, delta="provisional", final="canonical final", details=None):
    response = dict(id="resp_offline", object="response", created_at=0, model="gpt-5-mini",
                    error=None, incomplete_details=details, output=[
                        dict(id="msg_offline", type="message", role="assistant", status="completed",
                             content=[dict(type="output_text", text=final, annotations=[])])])
    if status is not None:
        response["status"] = status
    events = [dict(type="response.created", sequence_number=0,
                   response=dict(response, output=[], status="in_progress")),
              dict(type="response.output_item.added", sequence_number=1, output_index=0,
                   item=dict(id="msg_offline", type="message", role="assistant", status="in_progress", content=[])),
              dict(type="response.content_part.added", sequence_number=2, item_id="msg_offline",
                   output_index=0, content_index=0, part=dict(type="output_text", text="", annotations=[])),
              dict(type="response.output_text.delta", sequence_number=3,
                   item_id="msg_offline", output_index=0, content_index=0, delta=delta),
              dict(type="response." + (status if status in {"completed", "incomplete", "failed"} else "completed"),
                   sequence_number=4, response=response)]
    return "".join("data: " + json.dumps(e) + "\n\n" for e in events).encode()


class OfflineSdkProbe(BoundedTrialService):
    """Test-only substitution. Never exported by an app/CLI or real issuer."""
    def __init__(self, paths, handler):
        super().__init__(paths)
        self.store = SimpleNamespace(store_id=self.transport_binding.store_id)
        self.handler = handler
        self.closed_clients = []

    def _acquire_client(self):
        from openai import OpenAI
        wire = self.transport_binding.wire
        mock = httpx.MockTransport(self.handler)
        assert type(mock) is httpx.MockTransport
        http = httpx.Client(transport=mock, **wire.http_options())
        client = OpenAI(api_key="dummy-offline-only", admin_api_key="", organization="", project="",
                        webhook_secret="", http_client=http, **wire.sdk_options())
        assert client.max_retries == 0 and http.follow_redirects is False
        self.closed_clients.append(client)
        return client, True


def test_sdk_exact_wire_long_instructions_history_and_fourth_rejected(paths, monkeypatch):
    calls, deltas = [], []
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v9/")
    monkeypatch.setenv("HTTPS_PROXY", "https://example.invalid:1")
    def handler(request):
        calls.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse())
    provider = OfflineSdkProbe(paths, handler)
    bound = provider.transport_binding
    for number in (1, 2, 3):
        result = provider.stream_snapshot_with_metrics(snapshot(bound, number), on_delta=deltas.append)
        assert result.reply == "canonical final" and result.completeness is ResponseCompleteness.COMPLETE
    with pytest.raises(Exception):
        provider.stream_snapshot_with_metrics(snapshot(bound, 4))
    assert len(calls) == len(provider.budget.inspect_trial()) == 3
    assert deltas == ["provisional"] * 3
    for number, request in enumerate(calls, 1):
        assert str(request.url) == ENDPOINT and request.method == "POST"
        assert request.headers["authorization"] == "Bearer dummy-offline-only"
        assert request.extensions["timeout"] == dict(connect=30.0, read=30.0, write=30.0, pool=30.0)
        data = json.loads(request.content)
        assert data == dict(model="gpt-5-mini", instructions=LONG_TEXT,
            input=[item for n in range(1, number) for item in
                   ({"role": "user", "content": f" synthetic {n}\r\n"},
                    {"role": "assistant", "content": f"answer {n}"})]
                   + [{"role": "user", "content": "  current\u00a0 "}],
            reasoning={"effort": "minimal"}, truncation="disabled", store=False,
            max_output_tokens=4096, stream=True)
        assert data["instructions"].count(LONG_TEXT) == 1 and len(data["instructions"]) == 50000
    assert all(client.is_closed() for client in provider.closed_clients)


@pytest.mark.parametrize("status,details,expected", [
    ("incomplete", None, TransportFailure.PROVIDER),
    ("failed", None, TransportFailure.PROVIDER),
    (None, None, ResponseCompleteness.INVALID),
    ("completed", {"reason": "max_output_tokens"}, ResponseCompleteness.INVALID),
    ("completed", None, ResponseCompleteness.COMPLETE),
])
def test_sdk_final_status_not_delta_success(paths, status, details, expected):
    calls = []
    def handler(request):
        calls.append(True)
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=sse(status, details=details))
    provider = OfflineSdkProbe(paths, handler)
    if isinstance(expected, TransportFailure):
        # SDK 2.52.0 get_final_response requires response.completed. Actual
        # incomplete/failed events therefore raise a typed failure, never a
        # delta-derived success. Do not weaken this to an arbitrary exception.
        with pytest.raises(ResponsesTransportError) as captured:
            provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
        assert captured.value.reason is expected
    else:
        result = provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
        assert result.completeness is expected
    assert len(calls) == len(provider.budget.inspect_trial()) == 1
    assert all(c.is_closed() for c in provider.closed_clients)


@pytest.mark.parametrize("fault,reason", [
    ("timeout", TransportFailure.TIMEOUT), (401, TransportFailure.AUTHENTICATION),
    (403, TransportFailure.AUTHENTICATION), (400, TransportFailure.CAPACITY),
    (429, TransportFailure.PROVIDER), (500, TransportFailure.PROVIDER),
    ("connection", TransportFailure.CONNECTION), (307, TransportFailure.PROVIDER),
])
def test_sdk_failure_typed_no_retry_or_redirect_and_duplicate_denied(paths, fault, reason):
    calls = []
    def handler(request):
        calls.append(True)
        if fault == "timeout":
            raise httpx.ReadTimeout("dummy message must not escape", request=request)
        if fault == "connection":
            raise httpx.ConnectError("dummy message must not escape", request=request)
        return httpx.Response(fault, headers={"location": "https://example.invalid/redirect",
                                             "x-should-retry": "true"},
            json={"error": {"message": "dummy message must not escape", "type": "invalid_request_error",
                            "code": "context_length_exceeded" if fault == 400 else "synthetic"}})
    provider = OfflineSdkProbe(paths, handler)
    snap = snapshot(provider.transport_binding)
    with pytest.raises(ResponsesTransportError) as captured:
        provider.stream_snapshot_with_metrics(snap)
    assert captured.value.reason is reason and captured.value.__suppress_context__
    assert "dummy message" not in str(captured.value)
    with pytest.raises(Exception):
        provider.stream_snapshot_with_metrics(snap)
    assert len(calls) == len(provider.budget.inspect_trial()) == 1
    assert all(c.is_closed() for c in provider.closed_clients)


def test_missing_real_authority_rejects_before_sdk_credentials_or_ledger(paths, monkeypatch):
    import openai
    def forbidden(*args, **kwargs):
        pytest.fail("real SDK client boundary reached")
    monkeypatch.setattr(openai, "OpenAI", forbidden)
    grant = OfflineAuthority(paths).registration()
    provider = PreparedResponsesTransport(binding(paths))
    # Even a fabricated real-looking record or an assigned client cannot open it.
    provider._client = SimpleNamespace(responses=SimpleNamespace(stream=forbidden))
    grant["real_api_authorized"] = True
    for call in (provider._create_client, provider._acquire_client,
                 lambda: provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding)),
                 lambda: provider.generate_reply("synthetic")):
        with pytest.raises(ResponsesTransportError) as captured:
            call()
        assert captured.value.reason is TransportFailure.NOT_AUTHORIZED
    assert BoundedTrialService(paths).budget.inspect_trial() == []
    with pytest.raises(TypeError):
        PreparedResponsesTransport(binding(paths), authorization=grant)


@pytest.mark.parametrize("change", [dict(model="other"), dict(endpoint="https://example.invalid"),
    dict(store=True), dict(sdk_retry=1), dict(sdk_retry=False), dict(reasoning_effort="low"),
    dict(truncation="auto"), dict(max_output_tokens=32769), dict(max_output_tokens=True),
    dict(timeout_seconds=0), dict(timeout_seconds=float("inf")), dict(capacity_revision="unknown"),
    dict(capacity_expires_at="2099-01-01T00:00:00Z")])
def test_fixed_plan_rejects_overrides(change):
    with pytest.raises(ResponsesTransportError):
        replace(ResponsesWirePlan(4096, 30), **change)


def test_real_output_cap_and_timeout_have_no_implicit_defaults():
    with pytest.raises(TypeError):
        ResponsesWirePlan()
    with pytest.raises(TypeError):
        ResponsesWirePlan(max_output_tokens=4096)
    # A different explicitly supplied ceiling remains independent of the full
    # product reservation; this value alone is never an execution approval.
    assert ResponsesWirePlan(8192, 15).max_output_tokens == 8192
    assert CAPACITY.output_reservation == 32768


def test_accepted_cap_immutable_no_late_plan_read_and_expiry(paths):
    provider = BoundedTrialService(paths)
    provider.store = SimpleNamespace(store_id=provider.transport_binding.store_id)
    bound = provider.transport_binding
    accepted = AcceptedResponsesRequest(bound, snapshot(bound))
    with pytest.raises(FrozenInstanceError):
        bound.wire.max_output_tokens = 16384
    paths.contract["max_output_tokens"] = 8192
    assert accepted.create_kwargs()["max_output_tokens"] == 4096
    with pytest.raises(Exception):
        provider.stream_snapshot_with_metrics(accepted.snapshot)
    assert provider._client.calls == []
    paths.contract["max_output_tokens"] = 4096
    assert provider.budget.inspect_trial() == []
    end = datetime.fromisoformat(CAPACITY.expires_at.replace("Z", "+00:00")).timestamp()
    clock = CapacityClock(wall=lambda: end, steady=lambda: 1)
    with pytest.raises(CapacityRejected):
        accepted.create_kwargs(clock)
    with pytest.raises(ResponsesTransportError):
        AcceptedResponsesRequest(replace(bound, conversation_id="foreign"), accepted.snapshot).create_kwargs()


def test_sdk_lost_notification_and_cancellation_do_not_resend(paths):
    calls, cancelled = [], False
    def handler(request):
        calls.append(True)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse())
    provider = OfflineSdkProbe(paths, handler)
    snap = snapshot(provider.transport_binding)
    def lost(delta):
        raise RuntimeError("synthetic notification return loss")
    with pytest.raises(ResponsesTransportError):
        provider.stream_snapshot_with_metrics(snap, on_delta=lost)
    with pytest.raises(Exception):
        provider.stream_snapshot_with_metrics(snap)
    assert len(calls) == len(provider.budget.inspect_trial()) == 1
    from app.services.openai_chat_service import OpenAIChatServiceCancelled
    def stop(delta):
        nonlocal cancelled
        cancelled = True
    with pytest.raises(OpenAIChatServiceCancelled):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding, 2),
            on_delta=stop, is_cancelled=lambda: cancelled)
    assert len(calls) == len(provider.budget.inspect_trial()) == 2
    provider.close_admission()
    with pytest.raises(OpenAIChatServiceCancelled):
        provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding, 3))
    assert len(calls) == 2 and all(c.is_closed() for c in provider.closed_clients)
