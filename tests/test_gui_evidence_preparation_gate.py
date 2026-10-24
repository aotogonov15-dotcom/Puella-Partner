"""Evidence作成前の本人確認gateだけを検証。Git子/native操作には到達しない。"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize("case", ["unfilled", "management_false", "management_trial", "operator_false",
                                  "operator_trial", "management_missing", "operator_missing", "valid"])
def test_human_records_refuse_before_git_and_native(case, monkeypatch, capsys):
    repo = Path(__file__).resolve().parents[1]
    source = (repo / "scripts/new_gui_evidence_preparation.py.in").read_text(encoding="utf-8")
    assert source.count("<NEW_EVIDENCE_APPROVAL_HEAD>") == 1
    header, body = source.split("\ntry:\n", 1)
    namespace = {}
    exec(compile(header, "synthetic-evidence-header", "exec"), namespace)
    trial = namespace["TRIAL"]
    management = dict(trial=trial, source="direct-human-confirmation-in-this-chat",
        checked_at_utc="2026-10-24T00:00:00Z", exact_project_key=True,
        key_active_responses_permission=True, exact_gpt_5_mini_eligible=True,
        windows_hkcu_project_unchanged=True)
    operator = dict(trial=trial, source="direct-human-confirmation-in-this-chat",
                    ready=True, received_at_utc="2026-10-24T00:00:00Z")
    if case == "management_false": management["key_active_responses_permission"] = False
    if case == "management_trial": management["trial"] = "0" * 32
    if case == "operator_false": operator["ready"] = False
    if case == "operator_trial": operator["trial"] = "0" * 32
    if case not in {"unfilled", "management_missing"}: namespace["CURRENT_MANAGEMENT"] = management
    if case not in {"unfilled", "operator_missing"}: namespace["OPERATOR_READY"] = operator
    # The template's clear-env and trace calls operate only on synthetic mappings.
    namespace["os"] = SimpleNamespace(environ={})
    namespace["sys"] = SimpleNamespace(flags=SimpleNamespace(isolated=True, no_site=True),
                                       dont_write_bytecode=True, settrace=Mock())
    git = Mock(side_effect=ValueError("synthetic stop before any child"))
    monkeypatch.setattr(namespace["subprocess"], "check_output", git)
    with pytest.raises(SystemExit) as result:
        exec(compile("try:\n" + body, "synthetic-evidence-body", "exec"), namespace)
    assert result.value.code == 2
    facts = json.loads(capsys.readouterr().out)
    assert facts["phase"] == "PREFLIGHT" and not facts["directory_used"]
    assert facts["credential_reads"] == facts["helper_runs"] == facts["t0_generated"] == 0
    assert git.call_count == (1 if case == "valid" else 0)
    if case == "valid":
        assert git.call_args.args[0][-2:] == ["rev-parse", "HEAD"]
        assert set(git.call_args.kwargs["env"]) == {"SystemRoot", "WINDIR", "PATH"}
