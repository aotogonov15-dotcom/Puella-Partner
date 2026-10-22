"""Dedicated synthetic process; full pin comes from test source, never the file."""
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock, patch
from pytest import MonkeyPatch

from app.smoke import live_execution as live
from app.smoke import scoped_activation as scoped
from app.smoke.responses_transport import ResponsesTransportError
from test_credential_enrollment_wiring import mock_scope, fixed_clock, mock_issuer


if __name__ == "__main__":
    pin, independent_scope = mock_scope()  # Explicit Mock trusted-source substitution.
    record = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    contract = independent_scope.contract_for("store", "smoke-test", "conversation")
    assert scoped.validate_resume_pin(pin, independent_scope, record, contract,
                                     clock=fixed_clock()) == independent_scope
    with MonkeyPatch.context() as monkeypatch:
        issuer, original_contract, mock_rows, _, forbidden = mock_issuer(independent_scope, monkeypatch)
        loaded = issuer.load_offline(contract)
        assert loaded.contract == original_contract and not loaded.real_api_authorized
        assert len(mock_rows) == 2
        forbidden.assert_not_called()
    for absent in (None, pin, record):
        try:
            scoped.validate_resume_pin(pin, absent, record, contract, clock=fixed_clock())
        except ResponsesTransportError:
            pass
        else:
            raise AssertionError("local record became independent source pin")
    calls = Mock(side_effect=AssertionError("no issuance or slots"))
    with patch.object(live.ExecutionIssuer, "_issue", calls), patch.object(live.PreparedRealAuthority, "reserve", calls):
        for seal in (live._require_real_issuance, live._require_real_entry):
            try:
                seal()
            except ResponsesTransportError:
                pass
            else:
                raise AssertionError("source seal opened")
    calls.assert_not_called()
    assert scoped._APPROVED_SCOPE is None
    print(json.dumps(dict(pid=os.getpid(), not_before=independent_scope.not_before,
        expires_at=independent_scope.expires_at, capacity_revision=independent_scope.wire.capacity_revision,
        source_pin_required=True, sealed=True, zero_issuance=True, mock_spent=len(mock_rows),
        loaded_same_contract=loaded.contract == contract)))
