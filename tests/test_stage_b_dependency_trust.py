"""外部read-only依存だけのhardlink許可。モデル/native NVMLは実行しない。"""

import ctypes
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.smoke import stage_b_dependencies as trust
from app.smoke.paths import IsolationError, check_path
from app.smoke.stage_b import LoadPlan, PINS
from app.smoke import stage_b_assets as assets
from test_stage_b_preparation import CUDA, UPSTREAM, FFMPEG, cache, paths


@pytest.fixture
def pinned(tmp_path):
    file = tmp_path / "reviewed-long-dependency-name.dll"
    file.write_bytes(b"synthetic pinned read-only dependency")
    os.link(file, tmp_path / "other-name.dll")
    return file, file.stat().st_size, hashlib.sha256(file.read_bytes()).hexdigest()


def test_pinned_hardlink_exact_identity_and_read_only_handle(pinned):
    file, size, digest = pinned
    evidence = trust._check_pin(file, size, digest)
    assert evidence["links"] == 2 and evidence["read_only"]
    assert trust._check_pin(file, size, digest, expected_identity=evidence["identity"]) == evidence
    with trust._opened(file):
        with pytest.raises(OSError):
            file.with_name("other-name.dll").open("wb")
    # The generic write-target validator must still reject the very same file.
    with pytest.raises(IsolationError, match="hardlink"):
        check_path(file)


@pytest.mark.parametrize("damage", ["size", "hash", "identity", "during", "reopen", "unknown"])
def test_dependency_evidence_fails_closed(pinned, monkeypatch, damage):
    file, size, digest = pinned
    options = {}
    if damage == "size":
        size += 1
    elif damage == "hash":
        digest = "0" * 64
    elif damage == "identity":
        options["expected_identity"] = [0, "0" * 32]
    else:
        snapshot = trust._snapshot
        calls = []
        def changed(*args):
            calls.append(1)
            if damage == "unknown":
                raise IsolationError("dependency identity unknown")
            value = snapshot(*args)
            if len(calls) == (2 if damage == "during" else 3):
                return (value[0], "0" * 32, *value[2:])
            return value
        monkeypatch.setattr(trust, "_snapshot", changed)
    with pytest.raises(IsolationError):
        trust._check_pin(file, size, digest, **options)


def test_catalogue_is_not_an_arbitrary_hardlink_exception(pinned):
    file, size, digest = pinned
    plan = SimpleNamespace(python=str(file.parent / "Scripts" / "python.exe"),
                           upstream=str(file.parent), ffmpeg=str(file.parent))
    pins = {"upstream": {file.name: [size, digest]}}
    assert trust.check_dependency(plan, pins, "upstream", file.name)["links"] == 2
    for group, name in [("unknown", file.name), ("upstream", "other-name.dll")]:
        with pytest.raises(IsolationError, match="unlisted"):
            trust.check_dependency(plan, pins, group, name)
    for name in ("../escape", str(file)):
        with pytest.raises(IsolationError, match="catalogue"):
            trust.check_dependency(plan, {"upstream": {name: [size, digest]}}, "upstream", name)


def test_junction_dependency_is_refused(pinned, tmp_path):
    file, size, digest = pinned
    alias = tmp_path / "junction-alias"
    child = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(alias), str(tmp_path)],
                           capture_output=True, timeout=10)
    assert child.returncode == 0
    # Junction is a test-root entry. Never enumerate/follow it or recursively delete it.
    try:
        with pytest.raises(IsolationError, match="reparse"):
            trust._check_pin(alias / file.name, size, digest)
    finally:
        alias.rmdir()


def test_short_file_alias_refused(pinned):
    file, size, digest = pinned
    kernel = ctypes.WinDLL("kernel32")
    kernel.GetShortPathNameW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
    kernel.GetShortPathNameW.restype = ctypes.c_uint
    buffer = ctypes.create_unicode_buffer(32768)
    assert kernel.GetShortPathNameW(str(file), buffer, len(buffer))
    short = Path(buffer.value)
    if short == file:
        # Filesystem can disable 8.3 creation. Canonical mismatch still must fail closed.
        pytest.skip("8.3 name not created by this volume")
    with pytest.raises(IsolationError, match="canonical|8.3"):
        trust._check_pin(short, size, digest)


@pytest.mark.parametrize("target", ["asset", "notice", "settings", "budget", "cache", "diagnostic"])
def test_write_targets_keep_hardlink_refusal(paths, tmp_path, target):
    files = dict(asset=assets.hub(paths) / assets.catalogue(True)[0].relative,
                 notice=assets.notice_root(paths) / "irodori-LICENSE.txt",
                 settings=paths.settings, budget=paths.budget,
                 cache=paths.cache / "write-cache", diagnostic=paths.logs / "probe.json")
    file = files[target]
    if not file.exists():
        file.write_bytes(b"synthetic")
    os.link(file, tmp_path / "external-write-alias")
    with pytest.raises(IsolationError, match="hardlink"):
        paths.validate()
    with pytest.raises(IsolationError, match="hardlink"):
        paths.inside(file)
    if target in {"asset", "notice"}:
        with pytest.raises(IsolationError, match="hardlink"):
            assets.validate_assets(paths, synthetic=True)


def test_nvml_requires_system_placement_before_authentication(pinned, monkeypatch):
    file, size, digest = pinned
    monkeypatch.setattr(trust, "authenticode_publisher", lambda *_: pytest.fail("untrusted DLL authenticated"))
    with pytest.raises(IsolationError, match="placement"):
        trust.check_nvml(file, dict(size=size, sha256=digest, publisher="NVIDIA Corporation"))


def test_actual_hardlinked_dependencies_and_nvml_without_loading(monkeypatch):
    if not CUDA.is_file() or not (trust.system_directory() / "nvml.dll").is_file():
        pytest.skip("pinned Windows Stage A environment unavailable")
    plan = LoadPlan("unused", str(CUDA), str(UPSTREAM), str(FFMPEG), "cuda:0", "bf16", "disabled")
    for relative in PINS["real_site"]:
        evidence = trust.check_dependency(plan, PINS, "real_site", relative)
        assert evidence["links"] == 4
    nvml = trust.system_directory() / "nvml.dll"
    evidence = trust.check_nvml(nvml, PINS["nvml"])
    assert evidence["links"] == 2 and evidence["publisher"] == "NVIDIA Corporation"
    for key, value in [("size", 1), ("sha256", "0" * 64), ("publisher", "unexpected publisher")]:
        with pytest.raises(IsolationError):
            trust.check_nvml(nvml, dict(PINS["nvml"], **{key: value}))
    monkeypatch.setattr(trust, "authenticode_publisher", lambda *_: "untrusted publisher")
    with pytest.raises(IsolationError, match="publisher"):
        trust.check_nvml(nvml, PINS["nvml"])
    def refused(*_):
        raise IsolationError("offline Authenticode trust refused")
    monkeypatch.setattr(trust, "authenticode_publisher", refused)
    with pytest.raises(IsolationError, match="Authenticode"):
        trust.check_nvml(nvml, PINS["nvml"])
    assert "torch" not in sys.modules and "silentcipher" not in sys.modules


def test_actual_real_preflight_in_cold_process_without_model_gpu_or_nvml_load():
    root = Path(r"C:\onseiAi\Puella-Smoke\stage-b\notices-02")
    if not CUDA.is_file() or not root.is_dir():
        pytest.skip("prepared public Stage B environment unavailable")
    plan = LoadPlan(str(root), str(CUDA), str(UPSTREAM), str(FFMPEG), "cuda:0", "bf16", "disabled",
                    backend="real", acknowledge_gpu_compute=True, nvml=str(trust.system_directory() / "nvml.dll"))
    script = r'''
import sys,json,pathlib
sys.path.insert(0,sys.argv[1])
forbidden={'torch','torchaudio','torchcodec','transformers','irodori_tts','dacvae','silentcipher','openai'}
class Boundary:
 def find_spec(self,fullname,path=None,target=None):
  if fullname.split('.')[0] in forbidden: raise AssertionError('model import attempted')
sys.meta_path.insert(0,Boundary())
def audit(event,args):
 if event=='ctypes.dlopen' and args[0] is not None and pathlib.Path(str(args[0])).name.lower() not in {
    'kernel32','kernel32.dll','wintrust.dll','crypt32.dll'}:
  raise AssertionError('unapproved native library load attempted')
 if event.startswith(('socket.','winreg.','os.spawn','os.exec')) or event in {'subprocess.Popen','os.system'}:
  raise AssertionError('native process/network/registry attempted')
sys.addaudithook(audit)
from app.smoke.stage_b import LoadPlan
from app.smoke import stage_b_process,stage_b_real
def denied(*args,**kwargs): raise AssertionError('process/binder attempted')
stage_b_process.FakeLoadRun.run=denied
stage_b_real.bind_real_loader=denied
report=LoadPlan(**json.loads(sys.argv[2])).preflight()
assert not forbidden.intersection(sys.modules)
print(json.dumps(report))
'''
    child = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", script,
        str(Path(__file__).absolute().parents[1]), json.dumps(asdict(plan))],
        capture_output=True, text=True, timeout=90)
    assert child.returncode == 0, child.stderr
    report = json.loads(child.stdout)
    assert report == dict(status="preflight_ok", backend="real", real_model_load=False, cuda_initialized=False,
        silentcipher_checkpoint_loaded=False, watermark="disabled", assets=6,
        dependency_files=30, hardlinked_dependency_files=12)


def test_cli_preflight_has_no_process_or_binder(monkeypatch, capsys):
    from scripts import stage_b_load_only as cli
    monkeypatch.setattr(cli.FakeLoadRun, "run", lambda *_args, **_kwargs: pytest.fail("spawn"))
    monkeypatch.setattr(cli.LoadPlan, "preflight", lambda _: {"status": "preflight_ok"})
    args = ["--root", "r", "--python", "p", "--upstream", "u", "--ffmpeg", "f",
            "--device", "cuda:0", "--dtype", "bf16", "--watermark", "disabled", "--preflight-only"]
    assert cli.main(args) == 0 and "preflight_ok" in capsys.readouterr().out
