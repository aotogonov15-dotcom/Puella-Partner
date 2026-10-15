"""Windowsの実体path回帰。実保護領域はconstructorだけ、書込みは合成領域だけ。"""

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.smoke.paths import IsolationError, SmokePaths


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows path identity")
REPO = Path(__file__).resolve().parents[1]


def short_path(path):
    function = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
    function.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
    function.restype = ctypes.c_uint32
    buffer = ctypes.create_unicode_buffer(32768)
    length = function(str(path), buffer, len(buffer))
    assert 0 < length < len(buffer), ctypes.get_last_error()
    alias = Path(buffer.value)
    if alias == path:
        pytest.skip("8.3 aliases are unavailable on this volume")
    assert alias.samefile(path)
    return alias


@pytest.mark.parametrize("name", ["Puella-Partner", "Irodori-TTS", "Irodori-TTS-cuda-demo"])
@pytest.mark.parametrize("short", [False, True], ids=["normal", "8dot3"])
@pytest.mark.parametrize("tail", ["", "review-no-create", "review-no-create/deeper"])
def test_real_protected_roots_read_only(name, short, tail):
    protected = REPO.parent / name
    if not protected.is_dir():
        pytest.skip("protected installation not present")
    path = (short_path(protected) if short else protected) / tail
    existed = path.exists()
    with pytest.raises(IsolationError):
        SmokePaths(path)  # Never prepare or write to a real protected installation.
    assert path.exists() == existed


@pytest.mark.parametrize("tail", ["run", "missing/another/run"])
@pytest.mark.parametrize("short_protected", [False, True])
def test_synthetic_protected_alias_never_initializes(tmp_path, monkeypatch, tail, short_protected):
    protected = tmp_path / "synthetic-protected-upstream-longname"
    protected.mkdir()
    existing = protected / "existing-ancestor-longname"
    existing.mkdir()
    monkeypatch.setenv("IRODORI_TTS_ROOT", str(short_path(protected) if short_protected else protected))
    candidate = short_path(existing) / tail
    with pytest.raises(IsolationError):
        SmokePaths(candidate).prepare()
    assert list(protected.rglob("*")) == [existing]


@pytest.mark.parametrize("name", ["PuellaPartner", "PuellaPartnerEmergency"])
def test_production_alias_and_ancestor_refused(tmp_path, monkeypatch, name):
    local = tmp_path / "synthetic-local-app-data-longname"
    local.mkdir()
    production = local / name
    production.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(short_path(local)))
    for path in (production, short_path(production) / "missing" / "run", short_path(local)):
        with pytest.raises(IsolationError):
            SmokePaths(path)
    assert list(local.iterdir()) == [production]


@pytest.mark.parametrize("short_protected", [False, True])
def test_missing_protected_root_uses_existing_ancestor_identity(tmp_path, monkeypatch, short_protected):
    parent = tmp_path / "synthetic-protected-parent-longname"
    parent.mkdir()
    alias = short_path(parent)
    protected = (alias if short_protected else parent) / "missing-upstream"
    monkeypatch.setenv("IRODORI_TTS_ROOT", str(protected))
    candidate = (parent if short_protected else alias) / "missing-upstream" / "missing" / "run"
    with pytest.raises(IsolationError):
        SmokePaths(candidate).prepare()
    assert not list(parent.iterdir())


def test_non_protected_alias_is_canonical_and_restartable(tmp_path):
    parent = tmp_path / "synthetic-safe-parent-longname"
    parent.mkdir()
    paths = SmokePaths(short_path(parent) / "missing" / "run").prepare()
    assert paths.root == parent / "missing" / "run"
    resumed = SmokePaths(short_path(paths.root)).prepare()
    assert resumed.root == paths.root and resumed.identity == paths.identity
    assert paths.budget.is_file() and (paths.root / paths.MARKER).is_file()


def test_fake_cli_launch_with_non_protected_short_ancestor(tmp_path):
    parent = tmp_path / "synthetic-safe-launcher-longname"
    parent.mkdir()
    candidate = short_path(parent) / "missing" / "run"
    code = r'''
import os, sys
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
from PySide6.QtCore import QTimer, QThread, QProcess
import scripts.isolated_smoke as launcher
compose = launcher.compose_smoke
observed = []
def compose_and_close(app, paths, **kwargs):
    result = compose(app, paths, **kwargs)
    window, close, *_ = result
    observed.append(window.product_composition)
    timer = QTimer(app)
    def finish():
        startup = window.persistent_startup
        if startup._routed and startup.settings is not None and not startup._jobs:
            assert startup.settings_worker.ini_path == paths.settings
            timer.stop()
            close.request_close()  # Formal AppClose; never app.quit as success.
    timer.timeout.connect(finish)
    timer.start(5)
    QTimer.singleShot(15000, app, lambda: os._exit(93))
    return result
launcher.compose_smoke = compose_and_close
assert launcher.main(['--root',sys.argv[1],'--fake','--model','synthetic-model','--max-output-tokens','37']) == 0
assert len(observed) == 1 and observed[0].qt_disposed
from PySide6.QtWidgets import QApplication
app = QApplication.instance()
assert not any(t.isRunning() for t in app.findChildren(QThread))
assert not any(p.state() != QProcess.ProcessState.NotRunning for p in app.findChildren(QProcess))
print('launcher passed')
'''
    result = subprocess.run([sys.executable, "-B", "-c", code, str(candidate)], cwd=REPO,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    root = parent / "missing" / "run"
    events = [json.loads(row)["event"] for row in (root / "diagnostics" / "launches.jsonl").read_text().splitlines()]
    assert events == ["fake_start", "fake_end"]


@pytest.mark.parametrize("value", [
    r"\\?\C:\safe\run", r"\\.\C:\safe\run", r"\\server\share\run",
    "C:\\safe\\trailing.", "C:\\safe\\trailing ", r"C:\safe\run:ads",
    r"C:\safe\CON.txt", r"C:\safe\..\run", r"C:\safe\.\run", "C:\\safe\\run\\",
])
def test_windows_ambiguous_inputs_still_refused(value):
    with pytest.raises((IsolationError, OSError)):
        SmokePaths(value)


def test_protected_mixed_case_still_refused():
    with pytest.raises(IsolationError):
        SmokePaths(str(short_path(REPO)).swapcase() + "\\missing\\run")


@pytest.mark.parametrize("failure", ["open", "attributes", "identity", "zero_identity", "final", "truncated", "nonlocal", "reparse", "ambiguous_final"])
def test_native_identity_failures_refuse_before_writes(tmp_path, monkeypatch, failure):
    import app.smoke.paths as module
    native = module._kernel32
    original_info = native.GetFileInformationByHandleEx
    original_final = native.GetFinalPathNameByHandleW
    original_close = native.CloseHandle
    closed = []

    def info(handle, kind, destination, size):
        if (failure == "attributes" and kind == 9) or (failure == "identity" and kind == 18):
            return 0
        result = original_info(handle, kind, destination, size)
        if failure == "zero_identity" and kind == 18:
            ctypes.memset(destination, 0, size)
        if failure == "reparse" and kind == 9:
            ctypes.cast(destination, ctypes.POINTER(module._FileAttributeTagInfo)).contents.attributes |= 0x400
        return result

    def final(handle, buffer, size, flags):
        assert flags == 0  # Never fallback to FILE_NAME_OPENED (which can retain 8.3 names).
        if failure == "final":
            return 0
        if failure == "truncated":
            return size + 1
        if failure == "nonlocal":
            buffer.value = r"\\?\UNC\server\share\directory"
            return len(buffer.value)
        result = original_final(handle, buffer, size, flags)
        if failure == "ambiguous_final":
            buffer.value += "."
            return len(buffer.value)
        return result

    def close(handle):
        closed.append(handle)
        return original_close(handle)

    monkeypatch.setattr(native, "GetFileInformationByHandleEx", info)
    monkeypatch.setattr(native, "GetFinalPathNameByHandleW", final)
    monkeypatch.setattr(native, "CloseHandle", close)
    if failure == "open":
        monkeypatch.setattr(native, "CreateFileW", lambda *_: ctypes.c_void_p(-1).value)
    root = tmp_path / "must-not-create"
    with pytest.raises(IsolationError):
        SmokePaths(root).prepare()
    assert not root.exists()
    assert len(closed) == (0 if failure == "open" else 1)


@pytest.mark.parametrize("failure", ["protected_denied", "ancestor_denied", "identity_changed"])
def test_identity_uncertainty_is_not_treated_as_missing(tmp_path, monkeypatch, failure):
    import app.smoke.paths as module
    original = module._windows_directory
    lstat = Path.lstat
    seen = 0

    def directory(path):
        nonlocal seen
        if failure == "protected_denied" and path == REPO:
            raise PermissionError("synthetic protected identity denial")
        canonical, identity = original(path)
        seen += 1
        if failure == "identity_changed" and seen == 2:
            identity = (identity[0] + 1, identity[1])
        return canonical, identity

    def denied(path, *args, **kwargs):
        if failure == "ancestor_denied" and path == tmp_path:
            raise PermissionError("synthetic ancestor denial")
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(module, "_windows_directory", directory)
    monkeypatch.setattr(Path, "lstat", denied)
    root = tmp_path / "must-not-create"
    with pytest.raises((IsolationError, OSError)):
        SmokePaths(root).prepare()
    assert not root.exists()


def test_pre_use_junction_swap_refused(tmp_path):
    parent = tmp_path / "safe-parent"
    parent.mkdir()
    target = tmp_path / "synthetic-protected-target"
    target.mkdir()
    paths = SmokePaths(parent / "run")
    parent.rmdir()
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(parent), str(target)], capture_output=True)
    assert result.returncode == 0
    try:
        with pytest.raises(IsolationError, match="reparse"):
            paths.prepare()
        assert not list(target.iterdir())
    finally:
        parent.rmdir()  # Remove this known junction only.


def test_symlink_refused(tmp_path):
    target = tmp_path / "synthetic-target"
    target.mkdir()
    alias = tmp_path / "symbolic-alias"
    try:
        alias.symlink_to(target, target_is_directory=True)
    except OSError as error:
        if error.winerror == 1314:
            pytest.skip("Windows symlink privilege unavailable (WinError 1314)")
        raise
    try:
        with pytest.raises(IsolationError, match="reparse"):
            SmokePaths(alias / "missing" / "run").prepare()
        assert not list(target.iterdir())
    finally:
        alias.unlink()
