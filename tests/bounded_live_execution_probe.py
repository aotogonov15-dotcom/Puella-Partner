"""Real Qt owners + new shared execution wiring, fixed dummy/HTTP Mock only."""

import json
from pathlib import Path
import sys

import httpx

import app.smoke.trial as trial
import bounded_trial_probe as probe
from app.smoke.live_execution import ExecutionGate, ExecutionIssuer, PreparedLiveExecutionTransport
from app.smoke.scoped_activation import _compose_execution
from app.smoke.paths import load_catalogue
from test_bounded_live_admission import contract
from test_bounded_live_execution import ExecutionSdkProbe
from test_bounded_responses_transport import sse


def run(mode, root, trial_id, *, wire=None):
    holders, histories, expected = [], [], []

    def factory(paths):
        def handler(request):
            provider = holders[0]
            body = json.loads(request.content)
            assert body["instructions"].encode() == expected[0].encode()
            assert len(trial.LONG_TEXT) == 50000 and trial.LONG_TEXT in body["instructions"]
            assert str(request.url) == provider.contract.binding.wire.endpoint
            assert body["model"] == "gpt-5-mini" and body["max_output_tokens"] == 4096
            assert body["store"] is False and body["truncation"] == "disabled"
            assert provider.closed_clients[-1].timeout == provider.contract.binding.wire.timeout_seconds
            assert request.headers["openai-project"] == provider.contract.credentials.project_id
            assert len(provider.budget.inspect_trial()) == provider.evidence[-1].slot
            assert provider.leases[-1].released is False
            provider._probe_client.calls.append(body)
            histories.append((len(body["input"]) - 1) // 2)
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                content=sse(delta="これは発声しない未完成delta。", final="合成の完成応答です。"))
        provider = ExecutionSdkProbe(paths, handler, issue=False, wire=wire)
        holders.append(provider)
        return provider

    def observed(app, paths):
        paths.reopen()
        provider = factory(paths)
        expected.append(load_catalogue(paths)[0][0][0].build_instructions())
        provider.conditions = contract(provider.transport_binding, expected[0])
        provider._admission_contract = provider.conditions
        issuer = ExecutionIssuer(provider.budget)
        auth = (issuer.load_offline(provider.conditions) if mode == "resume"
                else issuer.issue_offline(provider.conditions))
        provider._execution_gate = ExecutionGate(auth, provider.budget, clock=provider.admission_clock)
        graph = _compose_execution(app, paths, provider)
        if mode == "execution-denied":
            def denied():
                return PreparedLiveExecutionTransport._acquire_client(provider)
            provider._acquire_client = denied
        return graph

    trial.compose_trial = observed
    product_mode = "authority-denied" if mode == "execution-denied" else mode
    probe.run(product_mode, root, trial_id)
    provider = holders[0]
    assert all(c.is_closed() for c in provider.closed_clients)
    assert all(lease.released for lease in provider.leases)
    facts = json.loads((root / "diagnostics" / f"bounded-{product_mode}.json").read_text())
    facts.update(offline_execution=True, sdk_mock=True, exact_product_observer=True,
                 wire_timeout_seconds=provider.contract.binding.wire.timeout_seconds,
                 request_history=histories, leases_released=len(provider.leases), clients_closed=len(provider.closed_clients))
    with (root / "diagnostics" / f"execution-{mode}.json").open("x", encoding="utf-8") as file:
        json.dump(facts, file)
    print(json.dumps(facts))


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
