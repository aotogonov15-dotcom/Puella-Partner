"""Launcher回復。合成Known Folderだけを使い、実initializeは呼ばない。"""

import os
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from app.models.model_capacity import CAPACITY
from app.smoke import live_execution as live
from app.smoke.paths import IsolationError
from app.smoke import windows_user_paths as user_paths
from app.smoke.responses_transport import ResponsesTransportError
from scripts import scoped_trial_bootstrap as bootstrap


pytestmark = pytest.mark.skipif(
    not sys.flags.isolated or not sys.flags.no_site or "native_test_guard" not in sys.modules,
    reason="run through scripts/run_native_isolated_tests.py before any OS folder observation")


def locator(root):
    return live.PreparedRealTrialPaths(root, trial_id="a" * 32, model=CAPACITY.model,
                                     max_output_tokens=4096)


def test_real_locator_starts_without_inherited_home(tmp_path, monkeypatch):
    home, local = tmp_path / "profile", tmp_path / "local"
    # This seam represents OS-returned paths, never a production environment override.
    monkeypatch.setattr(live, "windows_user_directories", lambda: (home, local), raising=False)
    for name in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    paths = locator(tmp_path / "trial")
    assert paths.root == tmp_path / "trial"
    assert not paths.root.exists()  # Constructor only; no initialization/publication.


def test_legacy_cleared_environment_cannot_resolve_windows_home(monkeypatch):
    import ntpath
    for name in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.delenv(name, raising=False)
    assert ntpath.expanduser("~") == "~"
    with pytest.raises(RuntimeError):
        Path.home()


@pytest.fixture
def folders(tmp_path, monkeypatch):
    values = {0x28: str(tmp_path / "profile"), 0x1C: str(tmp_path / "local")}
    monkeypatch.setattr(user_paths, "_special_folder", lambda code: values[code])
    return values


@pytest.mark.parametrize("field", [0x28, 0x1C])
@pytest.mark.parametrize("bad", [None, "", "relative", r"C:\a\..\b", r"\\host\share\path",
                                r"C:\a\NUL", r"C:\a\path."])
def test_missing_or_malformed_os_home_fails_closed(tmp_path, folders, field, bad):
    folders[field] = bad
    with pytest.raises(IsolationError):
        locator(tmp_path / "trial")
    assert not (tmp_path / "trial").exists()


def test_os_failure_has_no_environment_fallback(tmp_path, monkeypatch):
    def unavailable(_):
        raise OSError("synthetic OS query failure")
    monkeypatch.setattr(user_paths, "_special_folder", unavailable)
    with pytest.raises(OSError):
        locator(tmp_path / "trial")
    assert not (tmp_path / "trial").exists()


@pytest.mark.parametrize("place", ["profile", "ancestor", "data", "emergency", "repo", "upstream"])
def test_forged_environment_cannot_hide_protected_roots(tmp_path, folders, monkeypatch, place):
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "PUELLA_PROTECTED_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "forged"))
    repo = Path(__file__).absolute().parents[1]
    root = dict(profile=Path(folders[0x28]), ancestor=tmp_path,
                data=Path(folders[0x1C]) / "PuellaPartner" / "trial",
                emergency=Path(folders[0x1C]) / "PuellaPartnerEmergency" / "trial",
                repo=repo / "outputs" / "forged-trial",
                upstream=repo.parent / "Irodori-TTS" / "forged-trial")[place]
    with pytest.raises(IsolationError):
        locator(root)


@pytest.mark.parametrize("relation", ["same", "local-ancestor"])
def test_inconsistent_os_home_and_local_refused(tmp_path, folders, relation):
    folders[0x1C] = folders[0x28] if relation == "same" else str(tmp_path)
    with pytest.raises(IsolationError):
        locator(tmp_path / "trial")


@pytest.mark.parametrize("status,value", [(0, "synthetic"), (1, "synthetic"), (-1, "synthetic"), (0, "")])
def test_native_folder_query_is_system_only_noncreating_and_fail_closed(monkeypatch, status, value):
    import ctypes
    query = Mock(side_effect=lambda hwnd, code, token, flag, buffer:
                 (setattr(buffer, "value", value), status)[1])
    library = Mock(SHGetFolderPathW=query)
    loader = Mock(return_value=library)
    monkeypatch.setattr(ctypes, "WinDLL", loader)
    if status or not value:
        with pytest.raises(IsolationError):
            user_paths._query_folder(0x28)
    else:
        assert user_paths._query_folder(0x28) == value
    loader.assert_called_once_with("shell32.dll", use_last_error=True, winmode=0x800)
    args = query.call_args.args
    assert args[:4] == (None, 0x4028, None, 0)  # current user, DONT_VERIFY, current path


def test_cache_environment_cannot_replace_real_protection(tmp_path, folders, monkeypatch):
    paths = locator(tmp_path / "trial")
    # Existing environment() redirects caches; no need to prepare/register a root.
    paths.root.mkdir()
    environment = paths.environment()
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA"):
        monkeypatch.setenv(name, environment[name])
    assert locator(paths.root).root == paths.root
    with pytest.raises(IsolationError):
        locator(Path(folders[0x1C]) / "PuellaPartner" / "trial")


def test_guarded_child_has_only_required_paths_and_independent_os_protection(monkeypatch):
    # Production's five keys plus the two required test-guard routing values.
    environment = bootstrap.launcher_environment()
    assert set(environment) == {"SystemRoot", "WINDIR", "PATH", "USERPROFILE", "LOCALAPPDATA"}
    environment.update({name: os.environ[name] for name in
                        ("PUELLA_NATIVE_TEST_ROOT", "PUELLA_NATIVE_FIXTURE_ROOT")})
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-must-not-inherit")
    monkeypatch.setenv("HTTP_PROXY", "synthetic-must-not-inherit")
    monkeypatch.setenv("PYTHONPATH", "synthetic-must-not-inherit")
    code = """
import json, os
from pathlib import Path
from app.smoke.live_execution import PreparedRealTrialPaths
from app.smoke.paths import IsolationError
from app.models.model_capacity import CAPACITY
home = Path(os.environ['PUELLA_NATIVE_TEST_ROOT']) / 'home'
local = home.parent / 'local'
assert os.environ['USERPROFILE'] == str(home)
assert os.environ['LOCALAPPDATA'] == str(local)
for key in ('OPENAI_API_KEY', 'HTTP_PROXY', 'PYTHONPATH', 'HOME', 'HOMEDRIVE', 'HOMEPATH', 'APPDATA'):
    assert key not in os.environ
for key in ('USERPROFILE', 'LOCALAPPDATA'):
    os.environ[key] = str(home.parent / 'forged')
try:
    PreparedRealTrialPaths(local / 'PuellaPartner' / 'trial', trial_id='a'*32,
                          model=CAPACITY.model, max_output_tokens=4096)
except IsolationError:
    print(json.dumps({'protected': True}))
else:
    raise AssertionError('forged environment hid protection')
"""
    result = subprocess.run([sys.executable, "-B", "-c", code], env=environment,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == dict(protected=True)


def test_default_seals_still_deny_before_paths_candidate_registry_or_native(monkeypatch):
    from app.smoke import scoped_activation as scoped
    assert scoped._APPROVED_SCOPE is None
    assert scoped._APPROVED_OPERATIONS == frozenset()
    forbidden = Mock(side_effect=AssertionError("unapproved observation"))
    monkeypatch.setattr(live, "windows_user_directories", forbidden)
    monkeypatch.setattr(scoped, "require_scoped_conditions", forbidden)
    for operation in ("initialize", "issue", "resume"):
        with pytest.raises(ResponsesTransportError):
            scoped.require_scoped_operation(operation)
    forbidden.assert_not_called()


@pytest.mark.parametrize("phase", ["initialize", "issue", "first", "resume"])
def test_bootstrap_seal_denies_before_os_paths_or_driver(monkeypatch, phase):
    forbidden = Mock(side_effect=AssertionError("unapproved observation"))
    monkeypatch.setattr(bootstrap, "launcher_environment", forbidden)
    monkeypatch.setattr(bootstrap.runpy, "run_path", forbidden)
    with pytest.raises(ResponsesTransportError):
        bootstrap.main([phase])
    forbidden.assert_not_called()


@pytest.mark.parametrize("phase,operation", [("initialize", "initialize"), ("issue", "issue"),
                                           ("first", "resume"), ("resume", "resume")])
def test_bootstrap_supplies_only_os_paths_to_unchanged_driver(monkeypatch, phase, operation):
    from app.smoke import scoped_activation as scoped
    allowed = Mock()
    monkeypatch.setattr(scoped, "require_scoped_operation", allowed)
    environment = bootstrap.launcher_environment()
    monkeypatch.setattr(os, "environ", dict(HTTP_PROXY="synthetic", PYTHONPATH="synthetic"))
    seen = []
    def driver(path, *, run_name):
        assert path.endswith("/activation-review/run_scoped_trial.py") or path.endswith("\\activation-review\\run_scoped_trial.py")
        assert run_name == "__main__" and sys.argv[1:] == [phase]
        seen.append(dict(os.environ))
    monkeypatch.setattr(bootstrap.runpy, "run_path", driver)
    monkeypatch.setattr(sys, "argv", ["synthetic-bootstrap", phase])
    assert bootstrap.main([phase]) == 0
    allowed.assert_called_once_with(operation)
    assert seen == [environment]


@pytest.mark.parametrize("arguments", [[], ["unknown"], ["initialize", "extra"]])
def test_bootstrap_rejects_cli_substitution_before_observation(monkeypatch, arguments):
    forbidden = Mock(side_effect=AssertionError("unapproved observation"))
    monkeypatch.setattr(bootstrap, "launcher_environment", forbidden)
    with pytest.raises(ValueError):
        bootstrap.main(arguments)
    forbidden.assert_not_called()


@pytest.mark.parametrize("field", [0x28, 0x1C])
def test_bootstrap_missing_os_path_never_runs_driver_or_replaces_environment(monkeypatch, folders, field):
    from app.smoke import scoped_activation as scoped
    monkeypatch.setattr(scoped, "require_scoped_operation", Mock())
    folders[field] = ""
    before = dict(os.environ)
    forbidden = Mock(side_effect=AssertionError("driver must not run"))
    monkeypatch.setattr(bootstrap.runpy, "run_path", forbidden)
    with pytest.raises(IsolationError):
        bootstrap.main(["initialize"])
    assert dict(os.environ) == before
    forbidden.assert_not_called()


def test_fresh_guarded_bootstrap_starts_from_three_key_environment():
    # Keep the test routing keys only until the guard is installed. Production
    # starts with exactly the other three; main then publishes exactly five.
    keys = ("SystemRoot", "WINDIR", "PATH", "PUELLA_NATIVE_TEST_ROOT", "PUELLA_NATIVE_FIXTURE_ROOT")
    environment = {key: os.environ[key] for key in keys}
    code = """
import os, sys
from pathlib import Path
assert 'app.smoke.scoped_activation' not in sys.modules
assert not any(name in os.environ for name in ('HOME','USERPROFILE','LOCALAPPDATA','HOMEDRIVE','HOMEPATH'))
trial = Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT']) / 'bootstrap-constructor-only'
from scripts import scoped_trial_bootstrap as bootstrap
from app.smoke import scoped_activation as scoped
from app.smoke.live_execution import PreparedRealTrialPaths
from app.models.model_capacity import CAPACITY
seen = []
scoped.require_scoped_operation = lambda operation: seen.append(operation)
def fake_driver(path, *, run_name):
    assert set(os.environ) == {'SYSTEMROOT','WINDIR','PATH','USERPROFILE','LOCALAPPDATA'}
    assert run_name == '__main__'
    paths = PreparedRealTrialPaths(trial, trial_id='a'*32, model=CAPACITY.model, max_output_tokens=4096)
    assert paths.root == trial and not trial.exists()
bootstrap.runpy.run_path = fake_driver
assert bootstrap.main(['initialize']) == 0
assert seen == ['initialize']
print('synthetic-bootstrap-pass')
"""
    result = subprocess.run([sys.executable, "-B", "-c", code], env=environment,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "synthetic-bootstrap-pass"
