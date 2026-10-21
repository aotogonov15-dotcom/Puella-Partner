"""合成IDだけを使う。ローカル候補は認可・credential・通信に接続しない。"""

import ast
from dataclasses import asdict
import getpass
import inspect
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock
import warnings

import pytest

from app.smoke import local_identity_candidate as local
from app.smoke import scoped_activation as scoped
from app.smoke import live_execution as live
from app.smoke.budget import RequestBudget
from app.smoke.responses_transport import ResponsesTransportError
from scripts import live_trial_identity_candidate as cli


DUMMY = "proj_SYNTHETIC_local_only"


@pytest.fixture
def repo(tmp_path):
    result = local._git(tmp_path, "init", "--quiet")
    assert result.returncode == 0
    (tmp_path / ".gitignore").write_text("outputs/\n", encoding="utf-8")
    return tmp_path


def test_roundtrip_is_exact_ignored_and_has_no_runtime_identity(repo, capsys):
    candidate = local.LocalIdentityCandidate(DUMMY)
    local.write_candidate(repo, candidate)
    assert local.read_candidate(repo) == candidate
    assert DUMMY not in repr(candidate)
    record = json.loads((repo / local.RELATIVE_PATH).read_bytes())
    assert record["state"] == "unapproved-candidate"
    assert record["agreed_configuration"] == json.loads(local._bytes(asdict(scoped.APPROVED_CONFIGURATION)))
    assert record["pending"] == candidate.record()["pending"]
    assert record["provisional_validity"] == {"state": "pending-user-approval", "max_hours_after_issuance": 24}
    assert local._git(repo, "check-ignore", "--quiet", "--", local.RELATIVE_PATH).returncode == 0
    assert local.RELATIVE_PATH.encode() not in local._git(repo, "ls-files", "--others", "--exclude-standard").stdout
    assert not capsys.readouterr().out


@pytest.mark.parametrize("value", [None, "", "Default project", "proj_", "proj_abc\n", " proj_abc",
                                   "proj_あ", "sk-synthetic-only", "proj_" + "a" * 129, 1, True])
def test_invalid_input_is_rejected_without_value_or_chain(value):
    with pytest.raises(local.CandidateError) as caught:
        local.LocalIdentityCandidate(value)
    assert str(caught.value) == str(local.CandidateError())


@pytest.mark.parametrize("change", ["missing", "project", "schema", "state", "wire", "source", "expiry",
                                    "window", "credential", "extra", "boolean", "duplicate", "encoding", "oversize"])
def test_missing_invalid_or_altered_candidate_is_refused(repo, change):
    path = repo / local.RELATIVE_PATH
    path.parent.mkdir(parents=True)
    record = local.LocalIdentityCandidate(DUMMY).record()
    if change == "missing":
        with pytest.raises(local.CandidateError):
            local.read_candidate(repo)
        return
    if change == "project":
        record["project_id"] = "Default project"
    elif change == "schema":
        record["schema_revision"] = "other"
    elif change == "state":
        record["state"] = "approved"
    elif change == "wire":
        record["agreed_configuration"]["wire"]["max_output_tokens"] = 4097
    elif change == "source":
        record["agreed_configuration"]["credential_source"] = "process-environment:OPENAI_API_KEY"
    elif change == "expiry":
        record["agreed_configuration"]["wire"]["capacity_expires_at"] = "2027-01-01T00:00:00Z"
    elif change == "window":
        record["provisional_validity"]["state"] = "approved"
    elif change == "credential":
        record["pending"]["credential_digest"] = "0" * 64
    elif change == "extra":
        record["real_api_authorized"] = True
    elif change == "boolean":
        record["agreed_configuration"]["wire"]["store"] = 0  # False != JSON 0.
    raw = local._bytes(record)
    if change == "duplicate":
        raw = raw.replace(b'{', b'{"project_id":"proj_OTHER",', 1)
    elif change == "encoding":
        raw = b"\xff" + raw
    elif change == "oversize":
        raw = b" " * (local.MAX_BYTES + 1)
    path.write_bytes(raw)
    with pytest.raises(local.CandidateError):
        local.read_candidate(repo)
    assert path.read_bytes() == raw  # Check never repairs anything.


def test_existing_file_and_publication_failure_are_never_repaired(repo, monkeypatch):
    candidate = local.LocalIdentityCandidate(DUMMY)
    def failed_sync(*_):
        raise OSError(DUMMY)
    monkeypatch.setattr(local.os, "fsync", failed_sync)
    with pytest.raises(local.CandidateError):
        local.write_candidate(repo, candidate)
    path = repo / local.RELATIVE_PATH
    existing = path.read_bytes()
    with pytest.raises(local.CandidateError):
        local.write_candidate(repo, local.LocalIdentityCandidate("proj_OTHER"))
    assert path.read_bytes() == existing


@pytest.mark.parametrize("unsafe", ["not-ignored", "tracked", "path-guard"])
def test_unsafe_destination_is_refused_before_input_or_write(repo, monkeypatch, unsafe):
    path = repo / local.RELATIVE_PATH
    if unsafe == "not-ignored":
        (repo / ".gitignore").write_text("", encoding="utf-8")
    else:
        path.parent.mkdir(parents=True)
        path.write_bytes(b"synthetic-existing")
        if unsafe == "tracked":
            assert local._git(repo, "add", "-f", "--", local.RELATIVE_PATH).returncode == 0
        else:
            # Exercise fail-closed propagation without requiring native link/ACL
            # permissions. Actual alias detection belongs to existing check_path.
            monkeypatch.setattr(local, "check_path", Mock(side_effect=ValueError("synthetic alias")))
    prompt = Mock(side_effect=AssertionError("input should not run"))
    monkeypatch.setattr(cli, "REPO_ROOT", repo)
    monkeypatch.setattr(getpass, "getpass", prompt)
    assert cli.main(["create"]) == 2
    prompt.assert_not_called()
    if path.exists():
        assert path.read_bytes() == b"synthetic-existing"


def test_user_cli_hidden_mock_input_then_check_prints_no_value(repo, monkeypatch, capsys):
    monkeypatch.setattr(cli, "REPO_ROOT", repo)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    prompt = Mock(return_value=DUMMY)
    monkeypatch.setattr(getpass, "getpass", prompt)
    assert cli.main(["create"]) == 0
    assert cli.main(["check"]) == 0
    assert local.read_candidate(repo).project_id == DUMMY
    assert cli.main(["create"]) == 2
    prompt.assert_called_once()
    output = capsys.readouterr()
    assert DUMMY not in output.out + output.err
    assert "UNAPPROVED" in output.out


@pytest.mark.parametrize("fault", ["redirected", "echo-fallback", "invalid", "cancel", "extra-arg"])
def test_cli_errors_never_echo_input_and_do_not_fall_back(repo, monkeypatch, capsys, fault):
    monkeypatch.setattr(cli, "REPO_ROOT", repo)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: fault != "redirected")
    def prompt(*_):
        if fault == "echo-fallback":
            warnings.warn(DUMMY, getpass.GetPassWarning)
            pytest.fail("echo fallback must not execute")
        if fault == "cancel":
            raise KeyboardInterrupt(DUMMY)
        return "sk-synthetic-only"
    monkeypatch.setattr(getpass, "getpass", prompt)
    assert cli.main(["create", DUMMY] if fault == "extra-arg" else ["create"]) == 2
    output = capsys.readouterr()
    assert DUMMY not in output.out + output.err and "sk-synthetic-only" not in output.out + output.err
    assert not (repo / local.RELATIVE_PATH).exists()


def test_coherent_candidate_copy_is_still_unapproved_and_never_a_real_grant(repo, monkeypatch):
    import httpx
    import openai
    from app.smoke import windows_user_credential as user
    from app.smoke.live_admission import PreparedLiveAdmissionTransport
    from test_bounded_live_admission import contract
    from test_scoped_activation import proposal
    local.write_candidate(repo, local.LocalIdentityCandidate(DUMMY))
    candidate = local.read_candidate(repo)
    # A valid-looking Project replacement cannot establish authenticity. No
    # second trusted store/signature is introduced for this unapproved candidate.
    (repo / local.RELATIVE_PATH).write_bytes(local._bytes(local.LocalIdentityCandidate("proj_OTHER").record()))
    copied = local.read_candidate(repo)
    callbacks = Mock(side_effect=AssertionError("real boundary entered"))
    registry = Mock()
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(user, "_read_windows_user_value", callbacks)
    monkeypatch.setattr(openai, "OpenAI", callbacks)
    monkeypatch.setattr(httpx, "HTTPTransport", callbacks)
    issuer = live.ExecutionIssuer(RequestBudget(object()))
    transport = PreparedLiveAdmissionTransport(contract(proposal().contract_for("s", "smoke-test", "c").binding))
    for value in (candidate, copied, candidate.record(), asdict(candidate)):
        for operation in (lambda: scoped.ScopedTrialConditions.from_record(value),
                          lambda: issuer.issue_real(value), lambda: issuer.load_real(value),
                          lambda: transport.check_real_authorization(value, callbacks)):
            with pytest.raises(ResponsesTransportError):
                operation()
    assert scoped._APPROVED_SCOPE is None
    callbacks.assert_not_called()
    assert registry.mock_calls == []


def test_both_source_seals_still_unconditionally_deny_and_actual_path_is_ignored():
    for function in (live._require_real_entry, live._require_real_issuance):
        node = ast.parse(inspect.getsource(function)).body[0]
        assert len(node.body) == 1 and ast.unparse(node.body[0]) == "_deny()"
        with pytest.raises(ResponsesTransportError):
            function()
    assert scoped._APPROVED_SCOPE is None
    assert local.candidate_path(cli.REPO_ROOT) == cli.REPO_ROOT / local.RELATIVE_PATH


def test_candidate_git_subprocess_uses_no_inherited_credentials(monkeypatch):
    invoke = Mock(return_value=object())
    monkeypatch.setattr(subprocess, "run", invoke)
    local._git(Path("."), "status")
    assert set(invoke.call_args.kwargs["env"]) <= {"SystemRoot", "WINDIR", "PATH"}
