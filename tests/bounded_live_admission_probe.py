"""Test-only product hookup: rehearsal admission -> dummy lease -> HTTP Mock."""

import json
from pathlib import Path
import sys

import httpx

import app.smoke.trial as trial
import bounded_trial_probe as probe
from app.smoke.live_admission import OfflineRehearsalAuthorization, PreparedLiveAdmissionTransport
from test_bounded_live_admission import AdmissionSdkProbe, contract
from test_bounded_responses_transport import sse


def run(mode, root, trial_id):
    compose = trial.compose_trial
    holders, histories = [], []

    def factory(paths):
        def handler(request):
            provider = holders[0]
            body = json.loads(request.content)
            assert str(request.url) == provider.conditions.binding.wire.endpoint
            assert body["instructions"].encode() == expected[0].encode()
            assert len(trial.LONG_TEXT) == 50000 and trial.LONG_TEXT in body["instructions"]
            assert body["model"] == "gpt-5-mini" and body["max_output_tokens"] == 4096
            assert body["store"] is False and body["truncation"] == "disabled"
            assert request.headers["openai-project"] == provider.conditions.credentials.project_id
            assert request.extensions["timeout"] == dict(connect=30., read=30., write=30., pool=30.)
            assert len(provider.budget.inspect_trial()) == provider.evidence[-1].slot
            assert provider.leases[-1].released is False
            provider._client.calls.append(body)  # Existing ownership probe observes these calls.
            histories.append((len(body["input"]) - 1) // 2)
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                content=sse(delta="これは発声しない未完成delta。", final="合成の完成応答です。"))
        provider = AdmissionSdkProbe(paths, handler)
        holders.append(provider)
        return provider

    expected = []
    trial.BoundedTrialService = factory  # Only this test process substitutes the client path.

    def observed(app, paths):
        graph = compose(app, paths)
        provider = holders[0]
        expected.append(graph[0].character_profiles[0].build_instructions())
        provider.conditions = contract(provider.transport_binding, expected[0])
        provider.gate.authorization = OfflineRehearsalAuthorization(provider.conditions)
        if mode == "admission-denied":
            def denied():
                # Test's definitive denial also closes its Fake Input preflight.
                # Existing owners still save the already accepted terminal.
                provider._budget_blocked = True
                closed = PreparedLiveAdmissionTransport(provider.conditions)
                closed.check_real_authorization(provider.gate.authorization, provider.source.acquire)
            provider._acquire_client = denied
        return graph

    trial.compose_trial = observed
    product_mode = "authority-denied" if mode == "admission-denied" else mode
    probe.run(product_mode, root, trial_id)
    provider = holders[0]
    assert all(c.is_closed() for c in provider.closed_clients)
    assert all(lease.released for lease in provider.leases)
    facts = json.loads((root / "diagnostics" / f"bounded-{product_mode}.json").read_text())
    if mode == "admission-denied":
        assert provider.leases == provider.closed_clients == provider.evidence == []
        assert provider.budget.inspect_trial() == []
    facts.update(admission_before_dummy_before_http=True, sdk_mock=True, request_history=histories,
                 leases_released=len(provider.leases), clients_closed=len(provider.closed_clients))
    with (root / "diagnostics" / f"admission-{mode}.json").open("x", encoding="utf-8") as file:
        json.dump(facts, file)
    print(json.dumps(facts))


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
