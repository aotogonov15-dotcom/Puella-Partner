"""Guarded synthetic child: actual pin/seal code, Mock registry, Fake client."""
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import sys

from pytest import MonkeyPatch

from app.models.character_profile import CharacterProfile
from app.services.openai_chat_service import OpenAIChatServiceError
from app.smoke import live_execution as live, scoped_activation as scoped
from app.smoke.responses_transport import ResponsesTransportError
from app.smoke.trial import TrialPaths
from scripts.bounded_trial_initialize import bootstrap_paths
from test_bounded_responses_transport import snapshot
from test_live_scoped_activation import source_policy
from trusted_pin_mock import install_mock_authority, mock_execution


def main():
    data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    scope = scoped.ScopedTrialConditions.from_record(data["scope"])
    mode = sys.argv[2]
    with MonkeyPatch.context() as patch:
        source_policy(patch, scope)
        f = install_mock_authority(patch, Path(scope.root), scope,
            rows=data["rows"], issued_at=data["issued_at"], real_domain=True)
        if mode == "bootstrap":
            del f.preparation["execution_authorization"]
            hooks = []
            patch.setattr(sys, "addaudithook", hooks.append)  # Native guard is already installed.
            patch.setattr("app.smoke.windows_user_credential._read_windows_user_identity",
                          lambda operation: scope.windows_user_identity)
            paths = bootstrap_paths(scope.root, scope.trial_id, scope.wire.max_output_tokens)
            assert len(hooks) == 1 and paths.scope == scope
            f.forbidden.assert_not_called()
            print(json.dumps(dict(pid=os.getpid(), scope=asdict(paths.scope))))
            return 0
        if mode == "refuse":
            f.preparation["contract"]["scoped_conditions"]["credential_sha256"] = "f" * 64
            try:
                live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
            except ResponsesTransportError:
                f.forbidden.assert_not_called()
                print(json.dumps(dict(pid=os.getpid(), refused=True, before=len(f.rows))))
                return 2
            raise AssertionError("changed pin accepted")
        loaded, issuer, grant = live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
        assert len(f.rows) == 2
        provider = mock_execution(loaded, issuer, grant, f)
        instructions = CharacterProfile(**TrialPaths.character()).build_instructions()
        provider.stream_snapshot_with_metrics(replace(snapshot(grant.contract.binding, 3), instructions=instructions))
        assert len(provider.clients[0].calls[0]["input"]) == 5
        assert provider.clients[0].calls[0]["instructions"] == instructions and len(TrialPaths.character()["detailed_prompt"]) == 50_000
        try:
            provider.stream_snapshot_with_metrics(replace(snapshot(grant.contract.binding, 4), instructions=instructions))
        except OpenAIChatServiceError:
            pass
        else:
            raise AssertionError("fourth send accepted")
        provider.close_admission()
        assert provider.observe_client_cleanup()[0] == 0 and len(f.rows) == 3
        provider.clients[0].close.assert_called_once()
        f.forbidden.assert_not_called()
        print(json.dumps(dict(pid=os.getpid(), scope=asdict(loaded), issued_at=grant.issued_at,
            before=2, after=3, fourth_refused=True, history_pairs=2, cleanup_pending=0)))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
