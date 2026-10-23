"""操作別templateは非実行データ。実pinは空、承認/発行経路を追加しない。"""

import ast
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from scripts.prepare_gui_response_recovery import candidate_sources, SOURCE, TRIAL_ID, TRIAL_ROOT, SCOPE, INSTRUCTIONS_SHA256
from app.models.character_profile import CharacterProfile
from app.smoke import scoped_activation as scoped
from app.smoke.trial import TrialPaths
from app.smoke.responses_transport import ResponsesTransportError
from test_normal_gui_real_prep import one_scope


def test_review_templates_touch_only_closed_source_pins_and_one_operation_each():
    source = (Path(__file__).resolve().parents[1] / SOURCE).read_text(encoding="utf-8")
    assert scoped._APPROVED_SCOPE is None and scoped._APPROVED_OPERATIONS == frozenset()
    candidates = candidate_sources(source)
    assert set(candidates) == {"initialize", "issue", "resume"}
    for operation, candidate in candidates.items():
        pins = {node.target.id: node.value for node in ast.parse(candidate).body
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)}
        assert ast.literal_eval(pins["_APPROVED_OPERATIONS"].args[0]) == {operation}
        assert ast.unparse(pins["_APPROVED_SCOPE"]) == ast.unparse(ast.parse(SCOPE, mode="eval").body)
    for active in (source.replace("= None", "= 'unexpected'", 1),
                   source.replace("= frozenset()", "= frozenset({'resume'})", 1)):
        with pytest.raises(ValueError):
            candidate_sources(active)


def test_template_mock_fill_validates_new_one_send_contract_without_real_metadata():
    pin, mock = one_scope()
    instructions = CharacterProfile(**TrialPaths.character()).build_instructions()
    digest = sha256(instructions.encode("utf-8")).hexdigest()
    assert digest == INSTRUCTIONS_SHA256
    mock = replace(mock, trial_id=TRIAL_ID, root=TRIAL_ROOT, authorization_id="candidate:" + TRIAL_ID,
        instructions_sha256=digest)
    scoped.NORMAL_GUI_CONFIGURATION.validate_scope(mock)
    pin.validate_scope(mock)
    values = {"<TRUSTED_PROJECT_ID>": mock.credentials.project_id,
        "<TRUSTED_KEY_SELECTION_ID>": mock.credentials.key_selection_id,
        "<TRUSTED_CREDENTIAL_SHA256>": mock.credential_sha256,
        "<APPROVED_T0_UTC>": mock.not_before,
        "<APPROVED_T0_PLUS_TWO_HOURS_UTC>": mock.expires_at,
        "<TRUSTED_WINDOWS_USER_SID>": mock.windows_user_identity}
    # Evaluate only the two reviewed immutable value constructors with synthetic literals.
    for placeholder, value in values.items():
        filled = SCOPE.replace(placeholder, value)
        if placeholder == "<TRUSTED_WINDOWS_USER_SID>":
            with pytest.raises(ResponsesTransportError):
                eval(filled, {"__builtins__": {}, "ScopedTrialConditions": scoped.ScopedTrialConditions,
                    "CredentialSelection": scoped.CredentialSelection, "ResponsesWirePlan": scoped.ResponsesWirePlan})
    filled = SCOPE
    for placeholder, value in values.items():
        filled = filled.replace(placeholder, value)
    parsed = eval(filled, {"__builtins__": {}, "ScopedTrialConditions": scoped.ScopedTrialConditions,
        "CredentialSelection": scoped.CredentialSelection, "ResponsesWirePlan": scoped.ResponsesWirePlan})
    assert parsed == mock and parsed.max_requests == 1
    assert parsed.trial_id != "50b74cb4da814185ae86c749c68d6ec5"
    assert scoped._APPROVED_SCOPE is None and scoped._APPROVED_OPERATIONS == frozenset()
    for operation in ("initialize", "issue", "resume"):
        with pytest.raises(ResponsesTransportError):
            scoped.require_scoped_operation(operation)
