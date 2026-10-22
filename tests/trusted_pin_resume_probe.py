"""Separate PID: explicit Mock registry observations, no production CLI loader."""
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import sys
from pytest import MonkeyPatch

from app.smoke.live_execution import ExecutionIssuer
from app.smoke.scoped_activation import ScopedTrialConditions
from trusted_pin_mock import install_mock_authority, mock_execution

if __name__ == "__main__":
    source = Path(sys.argv[1])
    record = json.loads(source.read_text(encoding="utf-8"))
    scope = ScopedTrialConditions.from_record(record["scope"])
    with MonkeyPatch.context() as patch:
        f = install_mock_authority(patch, Path(scope.root), scope, rows=record["rows"], issued_at=record["issued_at"])
        loaded, issuer, grant = ExecutionIssuer.resume_offline(f.paths, clock=f.clock)
        assert loaded == scope and len(f.rows) == 2
        before = len(f.rows)
        from app.models.character_profile import CharacterProfile
        from app.smoke.trial import TrialPaths
        from app.services.openai_chat_service import OpenAIChatServiceError
        from test_bounded_responses_transport import snapshot
        provider = mock_execution(loaded, issuer, grant, f)
        instructions = CharacterProfile(**TrialPaths.character()).build_instructions()
        snap = replace(snapshot(grant.contract.binding, 3), instructions=instructions)
        provider.stream_snapshot_with_metrics(snap)
        assert provider.clients[0].calls[0]["instructions"].encode() == instructions.encode()
        assert len(provider.clients[0].calls[0]["input"]) == 5
        provider.clients[0].close.assert_called_once()
        assert provider.observe_client_cleanup()[0] == 0
        try:
            provider.stream_snapshot_with_metrics(replace(snapshot(grant.contract.binding, 4), instructions=instructions))
        except OpenAIChatServiceError:
            pass
        else:
            raise AssertionError("fourth Mock send accepted")
        f.forbidden.assert_not_called()
        print(json.dumps(dict(pid=os.getpid(), spent=before, spent_after=len(f.rows), history=2, fourth_refused=True, scope=asdict(loaded),
            issued_at=grant.issued_at, real_api_authorized=grant.real_api_authorized, issuance=0)))
