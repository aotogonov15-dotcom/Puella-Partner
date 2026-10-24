"""Synthetic-only preparation dependencies; no process, native identity or live helper run."""
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.pin_preparation_guard import (
    CANDIDATE, GIT, GIT_READS, PreparationAudit, PreparationDenied,
    PreparationPhase as Phase, PreparationProgress, T0State,
)


@pytest.fixture
def policy(tmp_path):
    repo = tmp_path / "synthetic-repo"
    out = repo / "outputs" / "preparation"
    out.mkdir(parents=True)
    return PreparationAudit(str(repo), str(out))


@pytest.mark.parametrize("read", GIT_READS)
@pytest.mark.parametrize("representation", ("argv", "windows-command-line"))
def test_only_exact_git_reads_allowed(policy, read, representation):
    command = [GIT, "-C", policy.repo, *read]
    argv = subprocess.list2cmdline(command) if representation == "windows-command-line" else command
    # Windows audits executable=None for a normal absolute-argv Popen call.
    for executable in (None, GIT):
        policy("subprocess.Popen", (executable, argv, None, policy.git_environment()))


@pytest.mark.parametrize("tail", [
    ["status"], ["config", "safe.directory", "*"], ["fetch"], ["push"], ["checkout", "main"],
    ["rev-parse", "HEAD", "--git-dir"], ["rev-parse", "--show-toplevel", "--"],
    ["check-ignore", "-v", "--", CANDIDATE + ".other"],
    ["ls-files", "--error-unmatch", "--", CANDIDATE, "other"],
])
def test_git_write_extra_argument_and_other_target_refused(policy, tail):
    command = [GIT, "-C", policy.repo, *tail]
    for argv in (command, subprocess.list2cmdline(command)):
        with pytest.raises(PreparationDenied):
            policy("subprocess.Popen", (None, argv, None, policy.git_environment()))


def test_git_environment_refusal_has_only_fixed_diagnostic(policy):
    records,publish=memory_publisher()
    progress=PreparationProgress(publish)
    progress.enter(Phase.CANDIDATE)
    env=policy.git_environment()
    env['PATH']='synthetic-secret-never-published;'+env['PATH']
    with pytest.raises(PreparationDenied) as caught:
        policy('subprocess.Popen',(None,[GIT,'-C',policy.repo,'rev-parse','--show-toplevel'],None,env))
    facts=progress.failure_facts(caught.value)
    assert facts['refusal']=='GIT_ENVIRONMENT_MISMATCH'
    assert facts['t0_state']=='NOT_STARTED_CONFIRMED' and facts['no_retry']
    assert 'synthetic-secret-never-published' not in json.dumps(facts)
    assert set(vars(caught.value))=={'git_environment_mismatch'}
    assert progress.failure_facts(ValueError('synthetic-secret-never-published'))['refusal']=='UNCLASSIFIED'


@pytest.mark.parametrize("change", ["executable", "repo", "cwd", "inherited-env", "extra-env", "path", "shell-suffix"])
def test_spawn_identity_and_environment_are_exact(policy, change):
    executable, argv, cwd, env = GIT, [GIT, "-C", policy.repo, "rev-parse", "HEAD"], None, policy.git_environment()
    if change == "executable": executable = r"C:\Windows\System32\cmd.exe"
    if change == "repo": argv[2] = str(Path(policy.repo).parent)
    if change == "cwd": cwd = str(Path(policy.repo).parent)
    if change == "inherited-env": env = None
    if change == "extra-env": env["GIT_CONFIG_COUNT"] = "1"
    if change == "path": env["PATH"] += ";unapproved"
    if change == "shell-suffix": argv = subprocess.list2cmdline(argv) + " & echo unapproved"
    with pytest.raises(PreparationDenied):
        policy("subprocess.Popen", (executable, argv, cwd, env))


@pytest.mark.parametrize("event,args", [
    ("winreg.OpenKey", ()), ("socket.connect", ()), ("socket.getaddrinfo", ()),
    ("socket.sendto", ()), ("os.system", ()), ("os.startfile", ()),
    ("import", ("openai",)), ("import", ("httpx",)), ("import", ("torch",)),
])
def test_credential_network_sdk_and_gpu_still_refused(policy, event, args):
    with pytest.raises(PreparationDenied):
        policy(event, args)


def test_write_boundary_and_unrecognized_spawn_fail_closed(policy):
    policy("open", (str(Path(policy.output) / "synthetic.json"), "x", os.O_CREAT | os.O_WRONLY))
    with pytest.raises(PreparationDenied):
        policy("open", (str(Path(policy.repo) / "outside.json"), "w", os.O_WRONLY))
    for argv in (["git", "status"], "git status", [GIT, object()], None):
        with pytest.raises(PreparationDenied):
            policy("subprocess.Popen", (None, argv, None, policy.git_environment()))


def candidate_fixture(policy, monkeypatch, *, broken=False):
    from app.smoke import local_identity_candidate as candidate
    model = candidate.LocalIdentityCandidate("proj_SYNTHETIC_PIN_CORRECTION")
    path = Path(policy.repo) / CANDIDATE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(candidate._bytes(model.record()))
    for name, value in policy.git_environment().items():
        monkeypatch.setenv(name, value)
    observed = []

    def fake_run(command, *, env, capture_output, timeout):
        # Model CPython's Windows audit event before any hypothetical process.
        event = (None, subprocess.list2cmdline(command), None, env)
        if broken:
            raise PreparationDenied()  # Previous helper's unconditional Popen denial.
        policy("subprocess.Popen", event)
        assert capture_output is True and timeout == 10
        observed.append(tuple(command))
        tail = tuple(command[3:])
        if tail == ("rev-parse", "--show-toplevel"):
            return SimpleNamespace(returncode=0, stdout=os.fsencode(policy.repo) + b"\n")
        if tail == ("check-ignore", "-v", "--", CANDIDATE):
            return SimpleNamespace(returncode=0, stdout=b".gitignore:1:outputs/\t" + CANDIDATE.encode() + b"\r\n")
        if tail == ("ls-files", "--error-unmatch", "--", CANDIDATE):
            return SimpleNamespace(returncode=1, stdout=b"")
        raise AssertionError("unexpected command")

    monkeypatch.setattr(candidate.subprocess, "run", fake_run)
    return candidate, model, observed


def test_original_reader_dependency_reproduced_without_real_process(policy, monkeypatch):
    candidate, _, _ = candidate_fixture(policy, monkeypatch, broken=True)
    clock = Mock()
    with pytest.raises(PreparationDenied):
        candidate.read_candidate(policy.repo)
        clock()  # Future helper places candidate read before any T0 clock call.
    clock.assert_not_called()


def memory_publisher():
    records = {}
    def publish(name, record):
        assert name not in records
        records[name] = dict(record)
    return records, publish


def test_real_reader_and_scope_validation_with_synthetic_identity(policy, monkeypatch):
    candidate, model, commands = candidate_fixture(policy, monkeypatch)
    from app.smoke.offline_identity_pin import read_offline_pin
    from app.smoke.scoped_activation import ScopedTrialConditions, CredentialSelection
    from app.smoke.responses_transport import ResponsesWirePlan
    from scripts.prepare_gui_response_recovery import INSTRUCTIONS_SHA256
    records, publish = memory_publisher()
    progress = PreparationProgress(publish)
    progress.enter(Phase.CANDIDATE)
    pin = read_offline_pin(Path(policy.repo))
    assert pin.candidate == model
    assert len(commands) == 3
    assert progress.t0_state is T0State.NOT_STARTED
    clock = Mock(return_value=datetime(2026, 10, 24, 0, 0, tzinfo=timezone.utc))
    window = progress.capture_window(clock, "2026-11-19T00:00:00Z")
    scope = ScopedTrialConditions("a"*32, str(Path(policy.repo).parent/"synthetic-trial"),
        "candidate:"+"a"*32, INSTRUCTIONS_SHA256,
        CredentialSelection(model.project_id, "synthetic-key"), "e"*64,
        "live-trial-offline-identity-pin-20261022-r1", window.not_before, window.expires_at,
        ResponsesWirePlan(4096,60.0), "responses", "text-only-responses", 1,
        "normal-gui-one-send-20261023-r1", "windows-user-environment:OPENAI_API_KEY",
        "S-1-5-21-111-222-333-1001")
    progress.enter(Phase.SCOPE)
    pin.validate_scope(scope)
    progress.enter(Phase.ARTIFACTS)
    destination = Path(policy.output)/"synthetic-pin.json"
    destination.write_text(json.dumps(asdict(scope)),encoding="utf-8")
    assert json.loads(destination.read_text())["not_before"] == window.not_before
    assert progress.t0_state is T0State.STARTED
    assert records["pin-progress-t0_observed.json"]["observation_only"] is True
    assert scope.max_requests == 1
    clock.assert_called_once_with()


def test_pre_clock_failure_is_confirmed_only_in_this_observed_frame():
    records, publish = memory_publisher()
    progress = PreparationProgress(publish)
    assert progress.t0_state is T0State.UNKNOWN  # No historical observation is supplied.
    progress.enter(Phase.CANDIDATE)
    assert progress.failure_facts()["t0_state"] == T0State.NOT_STARTED.value
    assert "not_before" not in next(iter(records.values()))


@pytest.mark.parametrize("failure", ["pre-call-publication", "clock", "window-publication", "lost-window-return"])
def test_unknown_window_never_retries_or_releases_a_second_clock(failure):
    records = {}
    def publish(name, record):
        if failure == "pre-call-publication" or (failure == "window-publication" and name.endswith("t0_observed.json")):
            raise OSError("synthetic publication failure")
        records[name] = dict(record)
        if failure == "lost-window-return" and name.endswith("t0_observed.json"):
            raise OSError("synthetic return loss")
    clock = Mock(side_effect=RuntimeError("synthetic clock failure")) if failure == "clock" else Mock(return_value=datetime(2026,10,24,tzinfo=timezone.utc))
    progress = PreparationProgress(publish)
    with pytest.raises((OSError, RuntimeError)):
        progress.capture_window(clock,"2026-11-19T00:00:00Z")
    before = clock.call_count
    assert progress.t0_state is T0State.UNKNOWN
    with pytest.raises(PreparationDenied):
        progress.capture_window(clock,"2026-11-19T00:00:00Z")
    assert clock.call_count == before <= 1
    assert progress.failure_facts()["no_retry"] is True


def test_observed_window_is_bounded_and_retained_after_later_failure():
    records,publish=memory_publisher()
    clock=Mock(return_value=datetime(2026,11,18,23,0,tzinfo=timezone.utc))
    progress=PreparationProgress(publish)
    window=progress.capture_window(clock,"2026-11-19T00:00:00Z")
    assert window.not_before=="2026-11-18T23:00:00Z"
    assert window.expires_at=="2026-11-19T00:00:00Z"
    progress.enter(Phase.SCOPE)
    assert progress.failure_facts()["t0_state"]==T0State.STARTED.value
    with pytest.raises(PreparationDenied):
        progress.capture_window(clock,"2026-11-19T00:00:00Z")
    assert records["pin-progress-t0_observed.json"]["not_before"]==window.not_before
    clock.assert_called_once_with()


@pytest.mark.parametrize("now", [datetime(2026,10,24),datetime(2026,11,19,tzinfo=timezone.utc)])
def test_invalid_or_expired_mock_clock_fails_closed(now):
    _,publish=memory_publisher()
    progress=PreparationProgress(publish)
    with pytest.raises(PreparationDenied):
        progress.capture_window(Mock(return_value=now),"2026-11-19T00:00:00Z")
    assert progress.t0_state is T0State.UNKNOWN
