"""Distinct PID shared execution probe; fixed dummy and HTTP Mock only."""
import json
import os
from pathlib import Path
import sys
import time

from app.services.openai_chat_service import OpenAIChatServiceError
from app.smoke.live_admission import DummyCredentialSource
from app.smoke.live_execution import ExecutionGate, ExecutionIssuer
from app.smoke.trial import TrialPaths
from test_bounded_live_execution import ExecutionSdkProbe, response
from test_bounded_responses_transport import snapshot

root, trial_id, number, mode = sys.argv[1:]
stage = "reopen"
try:
    paths = TrialPaths(root, trial_id=trial_id, model="gpt-5-mini", max_output_tokens=4096).reopen()
    stage = "constructor"
    provider = ExecutionSdkProbe(paths, response, issue=False)
    stage = "load"
    provider._execution_gate = ExecutionGate(ExecutionIssuer(provider.budget).load_offline(provider.conditions), provider.budget)
    if mode == "wait":
        def waiting(self, proof):
            with (paths.logs / "execution-before-secret.json").open("x") as file:
                json.dump(dict(pid=os.getpid(), slot=proof.slot), file)
            time.sleep(40)
            raise AssertionError("parent did not terminate probe")
        DummyCredentialSource.acquire = waiting
    stage = "stream"
    provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding, int(number)))
except OpenAIChatServiceError:
    print(json.dumps(dict(pid=os.getpid(), stage=stage, refused=True)), flush=True)
    sys.exit(7)
assert len(provider.leases) == 1 and provider.leases[0].released
assert provider.closed_clients[0].is_closed()
print(json.dumps(dict(pid=os.getpid(), stage="closed", refused=False)), flush=True)
os._exit(32)
