"""固定cacheとfake-only診断。実モデル/torch/API/音声は実行しない。"""

from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import subprocess
import sys
import shutil

import pytest

from app.smoke.paths import IsolationError, SmokePaths
from app.smoke import stage_b_assets as assets
from app.smoke.stage_b import FakeLoader, LoadPlan, load_only, real_loader
from app.smoke.stage_b_process import DiagnosticJob, FakeLoadRun, _DiagnosticProcess


CUDA = Path(r"C:\onseiAi\Irodori-TTS-cuda-demo\Scripts\python.exe")
UPSTREAM = Path(r"C:\onseiAi\Irodori-TTS")
FFMPEG = Path(r"C:\onseiAi\Puella-Smoke\dependencies\ffmpeg\btbn-n8.1.3-18-20261015-lgpl-shared\extracted\ffmpeg-n8.1.3-18-g46d899d7a0-win64-lgpl-shared-8.1\bin")


@pytest.fixture
def cache(tmp_path):
    root = tmp_path / "s"
    for asset in assets.PUBLIC_ASSETS:
        file = root / asset.relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(assets.fixture_bytes(asset))
    return root


@pytest.fixture
def paths(tmp_path, cache):
    paths = SmokePaths(tmp_path / "r").prepare()
    assets.prepare_assets(paths, cache, synthetic=True)
    return paths


@pytest.fixture
def plan(paths):
    if os.name != "nt" or not CUDA.is_file() or not FFMPEG.is_dir() or not UPSTREAM.is_dir():
        pytest.skip("pinned Windows Stage A installation not present")
    return LoadPlan(str(paths.root), str(CUDA), str(UPSTREAM), str(FFMPEG), "cuda:0", "bf16", "disabled", True)


def test_copy_is_independent(paths, cache):
    before = [(p, p.stat().st_size, p.stat().st_mtime_ns) for p in cache.rglob("*") if p.is_file()]
    resolved = assets.validate_assets(paths, synthetic=True)
    assert set(resolved) == {"base", "codec", "tokenizer"}
    for asset in assets.catalogue(True):
        source, target = cache / asset.relative, assets.hub(paths) / asset.relative
        assert not source.samefile(target) and target.stat().st_nlink == 1
        assert target.read_bytes() == source.read_bytes()
    assert before == [(p, p.stat().st_size, p.stat().st_mtime_ns) for p, *_ in before]
    assert assets.prepare_assets(SmokePaths(paths.root).prepare(), cache, synthetic=True) == resolved
    # Existing unrelated/private/Sony entries are never scanned or copied.
    extra = cache / "models--sony--silentcipher" / "snapshots" / "ignored"
    extra.mkdir(parents=True)
    (extra / "enc_c.ckpt").write_bytes(b"synthetic excluded checkpoint")
    assert assets.prepare_assets(paths, cache, synthetic=True) == resolved
    assert not (assets.hub(paths) / "models--sony--silentcipher").exists()


@pytest.mark.parametrize("damage", ["missing", "bytes", "revision", "manifest", "sony", "extra"])
def test_cache_fail_closed(paths, damage):
    target = assets.hub(paths) / assets.catalogue(True)[0].relative
    if damage == "missing":
        target.unlink()
    elif damage == "bytes":
        target.write_bytes(b"corrupt")
    elif damage == "revision":
        (assets.hub(paths) / assets.catalogue(True)[0].relative.parts[0] / "refs" / "main").write_text("main")
    elif damage == "manifest":
        (paths.root / assets.MARKER).write_text("{}")
    elif damage == "sony":
        (assets.hub(paths) / "models--sony--silentcipher").mkdir()
    else:
        (target.parent / "adapter_model.safetensors").write_bytes(b"synthetic")
    with pytest.raises((IsolationError, OSError)):
        assets.validate_assets(paths, synthetic=True)


def test_missing_source_no_copy(tmp_path, cache):
    paths = SmokePaths(tmp_path / "r").prepare()
    (cache / assets.PUBLIC_ASSETS[-1].relative).unlink()
    with pytest.raises(IsolationError):
        assets.prepare_assets(paths, cache, synthetic=True)
    assert not assets.hub(paths).exists()


def test_notices_preserved_and_bound(paths):
    root = assets.notice_root(paths)
    bundle = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    assert {(a['role'], a['repo'], a['revision']) for a in bundle['assets']} == {
        (a.role, a.repo, a.revision) for a in assets.PUBLIC_ASSETS}
    assert {a['role']: a['declared_license'] for a in bundle['assets']} == {
        'base': 'MIT', 'codec': 'MIT', 'tokenizer': 'Apache-2.0'}
    for item in bundle['files']:
        source, target = assets.NOTICE_SOURCE / item['filename'], root / item['filename']
        assert target.read_bytes() == source.read_bytes()
        assert target.stat().st_nlink == 1 and not target.samefile(source)
    assert 'Copyright (c) 2026 Aratako' in (root / 'irodori-LICENSE.txt').read_text()
    assert 'Copyright 2023 LLM-jp' in (root / 'tokenizer-upstream-LICENSE.txt').read_text()
    assert 'Copyright (c) Meta Platforms' in (root / 'dacvae-copyright-source.txt').read_text()


@pytest.mark.parametrize('damage', ['missing', 'modified', 'revision', 'manifest', 'extra', 'hardlink'])
def test_notice_damage_refuses_copy_and_reuse(paths, cache, tmp_path, damage):
    root = assets.notice_root(paths)
    file = root / 'irodori-LICENSE.txt'
    if damage == 'missing':
        file.unlink()
    elif damage == 'modified':
        data = file.read_bytes()
        file.write_bytes(data.replace(b'Aratako', b'XXXXXXX'))  # same size, hash must detect it.
    elif damage == 'revision':
        file = root / 'manifest.json'
        file.write_bytes(file.read_bytes().replace(assets.PUBLIC_ASSETS[0].revision.encode(), b'0'*40))
    elif damage == 'manifest':
        (paths.root / assets.MARKER).write_text('{}')
    elif damage == 'extra':
        (root / 'foreign.txt').write_text('unrecognized')
    else:
        os.link(file, tmp_path / 'notice-alias')
    for check in (lambda: assets.validate_assets(paths, synthetic=True),
                  lambda: assets.prepare_assets(paths, cache, synthetic=True)):
        with pytest.raises((IsolationError, OSError)):
            check()


@pytest.mark.parametrize('damage', ['missing', 'modified', 'revision'])
def test_source_notice_refused_before_any_copy(tmp_path, cache, monkeypatch, damage):
    source = tmp_path / 'notice-source'
    shutil.copytree(assets.NOTICE_SOURCE, source)
    monkeypatch.setattr(assets, 'NOTICE_SOURCE', source)
    file = source / ('manifest.json' if damage == 'revision' else 'tokenizer-upstream-LICENSE.txt')
    if damage == 'missing':
        file.unlink()
    else:
        data = file.read_bytes()
        file.write_bytes((b'0' if data[:1] != b'0' else b'1') + data[1:])
    paths = SmokePaths(tmp_path / 'r').prepare()
    with pytest.raises((IsolationError, OSError)):
        assets.prepare_assets(paths, cache, synthetic=True)
    assert not assets.hub(paths).exists() and not (paths.root / 'licenses').exists()


def test_v1_cache_never_migrated_in_place(paths, cache):
    marker = paths.root / assets.MARKER
    marker.rename(paths.root / '.stage-b-assets-v1.json')
    before = {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in paths.root.rglob('*') if p.is_file()}
    with pytest.raises(IsolationError, match='new dedicated root'):
        assets.prepare_assets(paths, cache, synthetic=True)
    assert before == {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in before}
    assert not marker.exists()


def test_sony_ignored_on_first_copy(tmp_path, cache):
    sony = cache / "models--sony--silentcipher" / "snapshots" / "synthetic" / "enc_c.ckpt"
    sony.parent.mkdir(parents=True)
    sony.write_bytes(b"synthetic excluded checkpoint")
    before = sony.stat().st_mtime_ns
    paths = SmokePaths(tmp_path / "r").prepare()
    assets.prepare_assets(paths, cache, synthetic=True)
    assert not (assets.hub(paths) / "models--sony--silentcipher").exists()
    assert sony.read_bytes() == b"synthetic excluded checkpoint" and sony.stat().st_mtime_ns == before


def test_child_guard_blocks_fallback(tmp_path, cache):
    root = tmp_path / "guard"
    root.mkdir()
    script = """
import json,pathlib,sys,socket,subprocess
sys.path.insert(0,sys.argv[1])
from app.smoke.stage_b_child import install_guard
root=pathlib.Path(sys.argv[2])
install_guard(root,[root,pathlib.Path(sys.argv[1])/'app'/'smoke',pathlib.Path(sys.base_prefix)])
denied=[]
for name,call in [('sony',lambda:__import__('silentcipher')),('torch',lambda:__import__('torch')),
 ('socket',lambda:socket.socket()),('fallback',lambda:open(sys.argv[3],'rb')),
 ('process',lambda:subprocess.run([sys.executable,'-c','pass']))]:
 try: call()
 except PermissionError: denied.append(name)
print(json.dumps(denied))
"""
    child = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", script,
        str(Path(__file__).absolute().parents[1]), str(root), str(cache / assets.PUBLIC_ASSETS[0].relative)],
        capture_output=True, text=True, timeout=15)
    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout) == ["sony", "torch", "socket", "fallback", "process"]


def test_partial_no_repair(tmp_path, cache):
    paths = SmokePaths(tmp_path / "r").prepare()
    assets.hub(paths).mkdir(parents=True)
    file = assets.hub(paths) / "partial"
    file.write_bytes(b"synthetic")
    with pytest.raises(IsolationError, match="partial"):
        assets.prepare_assets(paths, cache, synthetic=True)
    assert file.read_bytes() == b"synthetic"


def test_hardlink_no_adoption(paths, tmp_path):
    file = paths.root / assets.MARKER
    os.link(file, tmp_path / "alias.json")
    with pytest.raises(IsolationError, match="hardlink"):
        assets.validate_assets(paths, synthetic=True)


def test_capacity_and_long_path(tmp_path, cache, monkeypatch):
    paths = SmokePaths(tmp_path / "r").prepare()
    from collections import namedtuple
    disk = namedtuple("Disk", "total used free")
    monkeypatch.setattr(assets.shutil, "disk_usage", lambda _: disk(100, 100, 0))
    with pytest.raises(IsolationError, match="space"):
        assets.prepare_assets(paths, cache, synthetic=True)
    if os.name == "nt":
        with pytest.raises(IsolationError, match="shorter"):
            assets._short_enough(Path("C:/" + "a" * 250))


def test_no_implicit_watermark_or_real_loader():
    with pytest.raises(TypeError):
        LoadPlan("r", "p", "u", "f", "cuda:0", "bf16")
    with pytest.raises(IsolationError, match="disabled"):
        real_loader()


@pytest.mark.parametrize("change", [dict(watermark="enabled"), dict(watermark=None),
    dict(device="cuda"), dict(dtype="auto"), dict(python="python.exe")])
def test_explicit_plan_required(plan, change):
    with pytest.raises((IsolationError, OSError)):
        replace(plan, **change).validate()


def test_clean_env_and_dll(plan, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-secret-never-log")
    monkeypatch.setenv("HF_TOKEN", "synthetic-hf-secret")
    monkeypatch.setenv("HTTPS_PROXY", "synthetic-proxy")
    monkeypatch.setenv("PYTHONPATH", "synthetic-python-hook")
    paths = plan.validate()
    parent = dict(os.environ)
    environment = plan.environment(paths)
    assert dict(os.environ) == parent
    for key in ("OPENAI_API_KEY", "HF_TOKEN", "HTTPS_PROXY", "PYTHONPATH", "PYTHONHOME"):
        assert key not in environment
    assert environment["PATH"].split(os.pathsep) == [str(FFMPEG), str(Path(environment["SystemRoot"]) / "System32")]
    assert environment["ProgramFiles"] == r"C:\Program Files"
    assert environment["HF_HUB_OFFLINE"] == environment["TRANSFORMERS_OFFLINE"] == "1"
    assert environment["TRANSFORMERS_CACHE"] == environment["HF_HUB_CACHE"]
    for key in ("HOME", "USERPROFILE", "HF_HOME", "TORCH_HOME", "NUMBA_CACHE_DIR", "TEMP"):
        assert Path(environment[key]).is_relative_to(paths.root)


@pytest.mark.parametrize("scenario", ["success", "failure"])
def test_load_slots_cleanup(plan, scenario):
    loader = FakeLoader(scenario)
    if scenario == "failure":
        with pytest.raises(RuntimeError):
            load_only(plan, loader)
    else:
        result = load_only(plan, loader)
        assert result["watermark"] == "disabled" and not result["silentcipher_checkpoint_loaded"]
    assert loader.loaded == ["base", "tokenizer", "codec"]
    assert loader.closed == ["codec", "tokenizer", "base"]
    assert "silentcipher" not in sys.modules and "torch" not in sys.modules


def test_loader_return_loss(plan):
    class Loss(FakeLoader):
        def load(self, slot, *args, **kwargs):
            super().load(slot, *args, **kwargs)
            raise RuntimeError("synthetic exception body must not be logged")
    loader = Loss()
    with pytest.raises(RuntimeError):
        load_only(plan, loader)
    assert loader.loaded == loader.closed == ["base"]


def test_close_failure_visits_all_slots(plan):
    class Loss(FakeLoader):
        def close(self, slot):
            super().close(slot)
            if slot.stage == "codec":
                raise RuntimeError("synthetic-close-failure")
    loader = Loss()
    with pytest.raises(IsolationError, match="cleanup"):
        load_only(plan, loader)
    assert loader.closed == ["codec", "tokenizer", "base"]


@pytest.mark.parametrize("scenario,expected,code", [("success", "ok", 0), ("failure", "failed", 1),
    ("hang", "timeout", None), ("abnormal", "abnormal", 93)])
def test_native_fake_return(plan, scenario, expected, code):
    run = FakeLoadRun()
    report = run.run(plan, scenario=scenario, timeout=1 if scenario == "hang" else 20)
    assert report["status"] == expected, report
    assert report["physical_return"] and run.process is run.job is None
    assert report["watermark"] == "disabled" and not report["silentcipher_checkpoint_loaded"]
    if code is not None:
        assert report["native_exit"] == code
    assert report["child_report"] == (scenario == "success")
    # A completed failed attempt never resets assets or falls back. Same runner can retry.
    if scenario != "success":
        assert run.run(plan)["status"] == "ok"


def test_start_return_loss(plan, monkeypatch):
    original = _DiagnosticProcess.start
    def loss(process, *args, **kwargs):
        original(process, *args, **kwargs)
        raise RuntimeError("synthetic-secret-start-return-loss")
    run = FakeLoadRun()
    with monkeypatch.context() as patch:
        patch.setattr(_DiagnosticProcess, "start", loss)
        report = run.run(plan)
    assert report["status"] == "start_failed" and report["physical_return"]
    assert run.process is run.job is None
    assert "synthetic-secret" not in json.dumps(report)
    assert run.run(plan)["status"] == "ok"


def test_assignment_failure(plan, monkeypatch):
    def fail(*_):
        raise RuntimeError("synthetic-assignment-failure")
    run = FakeLoadRun()
    with monkeypatch.context() as patch:
        patch.setattr(DiagnosticJob, "assign_and_resume", fail)
        report = run.run(plan)
    assert report["physical_return"] and report["status"] == "start_failed"
    assert run.run(plan)["status"] == "ok"


def test_reentry_shutdown_late(plan):
    run = FakeLoadRun()
    def reenter(owner):
        with pytest.raises(IsolationError, match="active"):
            owner.run(plan)
        with pytest.raises(IsolationError, match="active"):
            owner.cleanup()
        owner.shutdown()
        owner.shutdown()
    report = run.run(plan, scenario="hang", _after_start=reenter)
    assert report["status"] == "shutdown" and report["physical_return"]
    run.shutdown()  # A late callback cannot open admission or mutate the returned result.
    assert report["status"] == "shutdown"
    with pytest.raises(IsolationError, match="shutdown"):
        run.run(plan)
    assert FakeLoadRun().run(plan)["status"] == "ok"


def test_after_start_exception(plan):
    def loss(_):
        raise RuntimeError("synthetic-secret-after-start")
    run = FakeLoadRun()
    report = run.run(plan, scenario="hang", _after_start=loss)
    assert report["status"] == "failed" and report["physical_return"]
    assert "synthetic-secret" not in json.dumps(report)
    assert run.run(plan)["status"] == "ok"


def test_cleanup_return_loss(plan, monkeypatch):
    original = DiagnosticJob.close
    def loss(job):
        original(job)
        raise RuntimeError("synthetic-close-return-loss")
    run = FakeLoadRun()
    with monkeypatch.context() as patch:
        patch.setattr(DiagnosticJob, "close", loss)
        with pytest.raises(RuntimeError):
            run.run(plan)
    assert run.process is not None and run.job is not None
    with pytest.raises(IsolationError, match="pending"):
        run.run(plan)
    run.cleanup()
    assert run.process is run.job is None
    assert run.run(plan)["status"] == "ok"


def test_same_root_other_process(plan):
    script = ("import json,sys; from app.smoke.stage_b import LoadPlan; "
              "from app.smoke.stage_b_process import FakeLoadRun; "
              "print(json.dumps(FakeLoadRun().run(LoadPlan(**json.loads(sys.argv[1])))))")
    for _ in range(2):
        child = subprocess.run([sys.executable, "-B", "-c", script, json.dumps(asdict(plan))],
            capture_output=True, text=True, timeout=30)
        assert child.returncode == 0, child.stderr
        report = json.loads(child.stdout)
        assert report["status"] == "ok" and report["physical_return"]


def test_cache_missing_before_spawn(plan, paths, monkeypatch):
    (assets.hub(paths) / assets.PUBLIC_ASSETS[0].relative).unlink()
    def no_spawn(*args, **kwargs):
        pytest.fail("must refuse before process allocation")
    monkeypatch.setattr(_DiagnosticProcess, "start", no_spawn)
    with pytest.raises(IsolationError):
        FakeLoadRun().run(plan)


def test_cli_keeps_cleanup_custody(monkeypatch, capsys):
    from scripts import stage_b_load_only as cli
    class Pending:
        def __init__(self):
            self.process = self.job = None
            self.closes = 0
            self.stopped = False
        def run(self, *args, **kwargs):
            self.process = self.job = object()
            raise RuntimeError("synthetic-secret-return-loss")
        def shutdown(self):
            self.stopped = True
        def cleanup(self):
            self.closes += 1
            if self.closes == 1:
                raise RuntimeError("synthetic-close-return-loss")
            self.process = self.job = None
    owner = Pending()
    monkeypatch.setattr(cli, "FakeLoadRun", lambda: owner)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    with pytest.raises(SystemExit) as error:
        cli.main(["--root", "r", "--python", "p", "--upstream", "u", "--ffmpeg", "f",
                  "--device", "cuda:0", "--dtype", "bf16", "--watermark", "disabled", "--fake"])
    assert error.value.code == 2 and owner.stopped and owner.closes == 2
    assert owner.process is owner.job is None
    captured = capsys.readouterr()
    assert "synthetic-secret" not in captured.err + captured.out
