"""実API/torchを使わない隔離path・durable cap・製品process回帰。"""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from app.services.openai_chat_service import OpenAIChatService, OpenAIChatServiceError
from app.smoke.budget import RequestBudget
from app.smoke.paths import IsolationError, SmokePaths, load_catalogue

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def paths(tmp_path):
    return SmokePaths(tmp_path / "run").prepare()


def consumed(paths):
    with sqlite3.connect(paths.budget) as connection:
        return connection.execute("SELECT sum(consumed) FROM slots").fetchone()[0]


def protected_metadata():
    """本文/valueを読まず、既定file領域とHKCU application keyのmetadataを比較。"""
    files = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        for name in ("PuellaPartner", "PuellaPartnerEmergency", ".PuellaPartner.conversations.intent.v1",
                     "PuellaPartner.product-settings-v1.lock"):
            base = Path(local) / name
            candidates = [base, *base.rglob("*")] if base.is_dir() else [base]
            for path in candidates:
                try:
                    info = path.stat()
                    files.append((str(path), info.st_size, info.st_mtime_ns, info.st_ino))
                except FileNotFoundError:
                    files.append((str(path), None))
    registry = []
    if os.name == "nt":
        import winreg
        def visit(name):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, name, 0, winreg.KEY_READ) as key:
                    info = winreg.QueryInfoKey(key)
                    registry.append((name, info))
                    for index in range(info[0]):
                        visit(name + "\\" + winreg.EnumKey(key, index))
            except FileNotFoundError:
                registry.append((name, None))
        visit("Software\\PuellaPartner")
    return sorted(files), registry


@pytest.mark.parametrize("value", ["", "relative", "C:relative", "C:\\", "C:\\a\\..\\b", "\\\\server\\share\\run", "C:\\safe\\NUL", str(ROOT)])
def test_dangerous_root_refused(value):
    with pytest.raises((IsolationError, OSError)):
        SmokePaths(value)


def test_no_adoption_or_budget_reset(tmp_path, paths):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "user.sqlite3").write_bytes(b"not imported")
    with pytest.raises((IsolationError, OSError)):
        SmokePaths(foreign).prepare()
    RequestBudget(paths).reserve()
    assert consumed(SmokePaths(paths.root).prepare()) == 1
    paths.budget.unlink()
    with pytest.raises(IsolationError):
        SmokePaths(paths.root).prepare()
    with pytest.raises(OpenAIChatServiceError):
        RequestBudget(paths).reserve()


def test_hardlink_refused(paths, tmp_path):
    source = tmp_path / "private.dat"
    source.write_bytes(b"synthetic")
    os.link(source, paths.assets / "alias")
    with pytest.raises(IsolationError, match="hardlink"):
        paths.validate()


@pytest.mark.skipif(os.name != "nt", reason="Windows junction")
def test_junction_refused(paths, tmp_path):
    destination = tmp_path / "outside"
    destination.mkdir()
    junction = paths.root / "alias"
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(destination)], capture_output=True)
    assert result.returncode == 0
    try:
        with pytest.raises(IsolationError, match="reparse"):
            paths.validate()
        with pytest.raises(IsolationError):
            SmokePaths(junction / "run")
    finally:
        junction.rmdir()  # Remove only this known junction, never its target.


@pytest.mark.parametrize("asset", ["../../outside.wav", "C:\\private\\ref.wav", "https://example.invalid/ref.wav"])
def test_voice_escape_refused(paths, asset):
    path = paths.voices / "smoke-voice.json"
    data = json.loads(path.read_text())
    data["neutral"]["reference_audio"] = asset
    path.write_text(json.dumps(data))
    with pytest.raises(Exception):
        load_catalogue(paths)


def test_catalogue_has_no_default_lookup(paths, monkeypatch):
    import app.main as main
    monkeypatch.setattr(main, "_character_catalogue", lambda *_: pytest.fail("default catalogue lookup"))
    catalogue, loader = load_catalogue(paths)
    assert [p.character_id for p in catalogue[0]] == ["smoke-test"]
    resolved = loader.load_resolved("smoke-voice")
    assert resolved.neutral.reference_audio.is_relative_to(paths.assets)


def test_environment_allowlist_and_bootstrap(paths, monkeypatch):
    from app.smoke.worker_launch import worker_launch
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-must-not-cross-boundary")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic")
    monkeypatch.setenv("PYTHONPATH", "C:\\private")
    launch = worker_launch(paths)
    assert "OPENAI_API_KEY" not in launch.environment and "AWS_SECRET_ACCESS_KEY" not in launch.environment
    assert "PYTHONPATH" not in launch.environment
    for key in ("HF_HOME", "TORCH_HOME", "NUMBA_CACHE_DIR", "TMP", "TEMP", "LOCALAPPDATA"):
        assert Path(launch.environment[key]).is_relative_to(paths.root)
    child = subprocess.run([str(launch.python), *launch.arguments], cwd=launch.cwd,
        env=launch.environment, input='{"id":"probe","type":"isolation_probe"}\n{"id":"stop","type":"shutdown"}\n',
        text=True, capture_output=True, timeout=10)
    assert child.returncode == 0, child.stderr
    probe, stopped = map(json.loads, child.stdout.splitlines())
    assert stopped["ok"] and probe["bytecode_disabled"] and not probe["torch_imported"]
    assert Path(probe["cwd"]) == paths.cwd
    assert "OPENAI_API_KEY" not in probe["environment_keys"]
    assert "AWS_SECRET_ACCESS_KEY" not in probe["environment_keys"]
    assert all(Path(value).is_relative_to(paths.root) for value in probe["cache"].values())
    assert not list(paths.root.rglob("*.pyc"))
    with pytest.raises(IsolationError):
        worker_launch(paths, fake=False)


def test_real_worker_plan_prepares_explicit_source_but_never_imports(paths):
    from app.smoke.worker_launch import worker_launch
    source = paths.root / "synthetic-upstream"
    package = source / "irodori_tts"
    package.mkdir(parents=True)
    marker = paths.root / "forbidden-import"
    (package / "local_worker.py").write_text("raise AssertionError('must never import')")
    plan = worker_launch(paths, fake=False, upstream=source, python=sys.executable)
    assert plan.environment["IRODORI_TTS_ROOT"] == str(source)
    assert plan.environment["IRODORI_TTS_PYTHON"] == str(Path(sys.executable))
    child = subprocess.run([str(plan.python), *plan.arguments], cwd=plan.cwd,
                           env=plan.environment, capture_output=True, text=True, timeout=10)
    assert child.returncode != 0 and "real TTS disabled" in child.stderr
    assert "must never import" not in child.stderr and not marker.exists()


def test_cap_threads_and_restart(paths):
    def attempt(_):
        try:
            RequestBudget(SmokePaths(paths.root).prepare()).reserve()
            return True
        except OpenAIChatServiceError:
            return False
    with ThreadPoolExecutor(max_workers=8) as executor:
        assert sum(executor.map(attempt, range(12))) == 3
    assert consumed(paths) == 3
    for _ in range(3):
        with pytest.raises(OpenAIChatServiceError, match="3"):
            RequestBudget(SmokePaths(paths.root).prepare()).reserve()


def test_cap_independent_processes_and_crash(paths):
    code = """
import sys
from app.smoke.paths import SmokePaths
from app.smoke.budget import RequestBudget
from app.services.openai_chat_service import OpenAIChatServiceError
import os, time
from pathlib import Path
root = Path(sys.argv[1])
(root / ('ready-' + str(os.getpid()))).touch()
deadline = time.monotonic() + 20
while not (root / 'go').exists():
    assert time.monotonic() < deadline
    time.sleep(.01)
try:
    RequestBudget(SmokePaths(sys.argv[1]).prepare()).reserve()
except OpenAIChatServiceError:
    sys.exit(7)
os._exit(0)  # Lost result after durable reservation; never refunded.
"""
    children = [subprocess.Popen([sys.executable, "-B", "-c", code, str(paths.root)], cwd=ROOT,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(12)]
    deadline = time.monotonic() + 20
    while len(list(paths.root.glob("ready-*"))) != 12:
        assert time.monotonic() < deadline
        time.sleep(.01)
    (paths.root / "go").touch()
    outputs = [child.communicate(timeout=20) for child in children]
    assert sorted(child.returncode for child in children) == [0] * 3 + [7] * 9, outputs
    assert consumed(paths) == 3


def test_cap_commit_return_loss_is_retained(paths):
    code = """
import os, sqlite3, sys
from app.smoke.paths import SmokePaths
from app.smoke.budget import RequestBudget
paths = SmokePaths(sys.argv[1]).prepare()
connect = sqlite3.connect
class LostReturn(sqlite3.Connection):
    def commit(self):
        super().commit()
        os._exit(32)  # Actual commit succeeded; caller never receives success.
sqlite3.connect = lambda *args, **kwargs: connect(*args, **kwargs, factory=LostReturn)
RequestBudget(paths).reserve()
raise AssertionError('commit return reached')
"""
    result = subprocess.run([sys.executable, "-B", "-c", code, str(paths.root)], cwd=ROOT,
                            capture_output=True, timeout=20)
    assert result.returncode == 32, (result.stdout, result.stderr)
    assert consumed(paths) == 1
    for _ in range(2):
        RequestBudget(SmokePaths(paths.root).prepare()).reserve()
    with pytest.raises(OpenAIChatServiceError):
        RequestBudget(SmokePaths(paths.root).prepare()).reserve()
    assert consumed(paths) == 3


def test_fake_transport_controls_and_unknown_consumes_slot(paths, capsys):
    from app.smoke.fakes import FakeClient
    client = FakeClient()
    def unknown(**_):
        raise TimeoutError("synthetic unknown result")
    client.stream = unknown
    service = OpenAIChatService(client=client, model_name="gpt-5-mini", store=False,
        max_output_tokens=32768, before_send=RequestBudget(paths).reserve)
    with pytest.raises(OpenAIChatServiceError):
        service.stream_reply_with_metrics("synthetic")
    assert consumed(paths) == 1
    client = FakeClient()
    service = OpenAIChatService(client=client, model_name="gpt-5-mini", store=False,
        max_output_tokens=32768, before_send=RequestBudget(paths).reserve)
    service.generate_reply("synthetic")
    service.stream_reply_with_metrics("synthetic")
    with pytest.raises(OpenAIChatServiceError, match="3"):
        service.stream_reply_with_metrics("synthetic")
    assert len(client.calls) == 2
    assert all(call["store"] is False and call["max_output_tokens"] == 32768 for call in client.calls)
    assert all(option["max_retries"] == 0 for option in client.options)
    output = capsys.readouterr()
    assert "synthetic" not in output.out + output.err


def test_cli_requires_explicit_valid_arguments(tmp_path):
    from scripts.isolated_smoke import main
    path = tmp_path / "never-created"
    for args in ([], ["--root", str(path), "--fake", "--model", "gpt-5-mini", "--max-output-tokens", "0"],
                 ["--root", "relative", "--fake", "--model", "gpt-5-mini", "--max-output-tokens", "128"]):
        with pytest.raises(SystemExit) as result:
            main(args)
        assert result.value.code == 2
    assert not path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows Storage ownership")
def test_fake_product_multi_process(paths):
    before = protected_metadata()
    reports = []
    for mode in ("first", "resume", "again"):
        result = subprocess.run([sys.executable, "-B", str(ROOT / "tests/isolated_smoke_probe.py"), mode, str(paths.root)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=35)
        assert result.returncode == 0, (mode, result.returncode, result.stdout, result.stderr[-4000:])
        reports.append(json.loads(result.stdout.strip().splitlines()[-1]))
    first, resumed, again = reports
    assert first["conversation"] == resumed["conversation"] == again["conversation"]
    assert first["calls"] == 2 and resumed["calls"] == 1
    assert resumed["restored_history"] and consumed(paths) == 3
    assert [row[0] for row in resumed["turns"]] == ["SUCCEEDED"] * 3 + ["FAILED"]
    assert all(row[1] == first["conversation"] for row in resumed["turns"])
    assert all(report["gui_ticks"] > 5 and report["cleanup_owner_thread"]
               and report["settings_ini"] and report["settings_returned"] for report in reports)
    assert protected_metadata() == before


@pytest.mark.parametrize("stage", ["sessions", "startup", "show", "exec"])
def test_launcher_factory_failure_cleanup(paths, stage):
    code = r'''
import os, sys
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from app.smoke.paths import SmokePaths
from scripts.isolated_smoke import configure_environment, compose_smoke, run_smoke
paths = SmokePaths(sys.argv[1]).prepare()
configure_environment(paths)
from PySide6.QtCore import QThread, QProcess
from PySide6.QtWidgets import QApplication
from app.services.character_session_manager import CharacterSessionManager
from app.services.persistent_startup import PersistentStartup
app = QApplication([])
stage = sys.argv[2]
if stage in ("sessions", "startup"):
    target = CharacterSessionManager if stage == "sessions" else PersistentStartup
    initialize = target.__init__
    def fail(self, *args, **kwargs):
        initialize(self, *args, **kwargs)
        raise ValueError("synthetic factory failure")
    target.__init__ = fail
else:
    from app.main_window import MainWindow
    def fail(*args):
        raise ValueError("synthetic launch failure")
    if stage == "show":
        MainWindow.show = fail
    else:
        app.exec = fail
try:
    entry = compose_smoke if stage in ("sessions", "startup") else run_smoke
    entry(app, paths, model="gpt-5-mini", max_output_tokens=32768)
except ValueError:
    pass
else:
    raise AssertionError("fault not reached")
assert not any(t.isRunning() for t in app.findChildren(QThread))
assert not any(p.state() != QProcess.ProcessState.NotRunning for p in app.findChildren(QProcess))
from app.services.conversation_store import _active_stores
assert not _active_stores
if stage in ("sessions", "startup"):
    assert not paths.app.exists()  # No Storage start before full graph handoff.
from threading import enumerate as live_threads
assert not any(t.name == "PuellaUserSettings" for t in live_threads())
print("cleanup passed")
'''
    result = subprocess.run([sys.executable, "-B", "-c", code, str(paths.root), stage], cwd=ROOT,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
