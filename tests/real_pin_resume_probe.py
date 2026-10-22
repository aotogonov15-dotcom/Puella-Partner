"""Test-only second PID: synthetic real-kind Mock registry, Fake provider only."""
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import sys

from pytest import MonkeyPatch

from app.models.character_profile import CharacterProfile
from app.services.openai_chat_service import OpenAIChatServiceError
from app.smoke import live_execution as live
from app.smoke.scoped_activation import ScopedTrialConditions
from app.smoke.trial import TrialPaths
from test_bounded_responses_transport import snapshot
from test_real_registration_pin import mock_real_boundary
from trusted_pin_mock import install_mock_authority, mock_execution


if __name__ == "__main__":
    data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    scope = ScopedTrialConditions.from_record(data["scope"])
    with MonkeyPatch.context() as patch:
        mock_real_boundary(patch, scope)
        f = install_mock_authority(patch, Path(scope.root), scope, rows=data["rows"],
            issued_at=data["issued_at"], real_domain=True)
        loaded, issuer, grant = live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
        assert loaded == scope and len(f.rows) == 2
        provider = mock_execution(loaded, issuer, grant, f)
        instructions = CharacterProfile(**TrialPaths.character()).build_instructions()
        provider.stream_snapshot_with_metrics(replace(snapshot(grant.contract.binding, 3), instructions=instructions))
        assert provider.clients[0].calls[0]["instructions"].encode("utf-8") == instructions.encode("utf-8")
        assert len(provider.clients[0].calls[0]["input"]) == 5
        provider.clients[0].close.assert_called_once()
        try:
            provider.stream_snapshot_with_metrics(replace(snapshot(grant.contract.binding, 4), instructions=instructions))
        except OpenAIChatServiceError:
            pass
        else:
            raise AssertionError("fourth Mock send accepted")
        provider.close_admission()
        assert provider.observe_client_cleanup()[0] == 0 and len(f.rows) == 3
        f.forbidden.assert_not_called()
        print(json.dumps(dict(pid=os.getpid(), spent_before=2, spent_after=3, history_pairs=2,
            fourth_refused=True, cleanup_pending=provider.observe_client_cleanup()[0], scope=asdict(loaded),
            issued_at=grant.issued_at, issuance=0, sdk=0)))
