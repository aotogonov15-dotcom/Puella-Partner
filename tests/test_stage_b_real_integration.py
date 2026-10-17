"""実選択経路は実行しない。設定、実bindingのFake配線、固定Codec sourceを検証。"""

import ast
from contextlib import nullcontext
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import zipfile

import pytest

from app.smoke.paths import IsolationError
from app.smoke.stage_b import LoadPlan
from app.smoke.stage_b_measurements import EVENTS, Measurements, UNKNOWN, read_measurements
from app.smoke.stage_b_real import CodecObservation, bind_component_api, validate_codec_archive, inference_dtype_mover
from app.smoke.stage_b_process import FakeLoadRun
from test_stage_b_preparation import cache, paths, plan, UPSTREAM  # shared synthetic-only fixtures


def test_default_and_explicit_real_configuration(tmp_path):
    base = LoadPlan("r", "p", "u", "f", "cuda:0", "bf16", "disabled")
    assert base.backend == "fake" and not base.acknowledge_gpu_compute
    base.validate_selection()
    nvml = tmp_path / "nvml.dll"
    nvml.write_bytes(b"synthetic DLL, never loaded")
    selected = replace(base, backend="real", acknowledge_gpu_compute=True, nvml=str(nvml))
    selected.validate_selection()  # No imports, CUDA initialization or native call.
    for change in ({"acknowledge_gpu_compute": False}, {"synthetic": True}, {"nvml": None},
                   {"nvml": "nvml.dll"}, {"backend": "automatic"}):
        with pytest.raises(IsolationError):
            replace(selected, **change).validate_selection()
    with pytest.raises(IsolationError):
        replace(base, acknowledge_gpu_compute=True).validate_selection()
    assert "torch" not in sys.modules and "silentcipher" not in sys.modules


def test_cli_defaults_fake_and_no_environment_optin(monkeypatch, capsys):
    from scripts import stage_b_load_only as cli
    seen = []
    class Spy:
        def run(self, selected, **kwargs):
            seen.append(selected)
            selected.validate_selection()
            return {"status": "ok"}
    monkeypatch.setattr(cli, "FakeLoadRun", Spy)
    monkeypatch.setenv("PUELLA_STAGE_B_REAL_LOAD", "1")
    args = ["--root", "r", "--python", "p", "--upstream", "u", "--ffmpeg", "f",
            "--device", "cuda:0", "--dtype", "bf16", "--watermark", "disabled"]
    assert cli.main(args) == 0
    assert seen[0].backend == "fake"
    assert "ok" in capsys.readouterr().out


@pytest.mark.parametrize("scenario", ["success", "failure", "hang", "abnormal"])
def test_fake_measurement_journal_and_exact_return(plan, scenario):
    run = FakeLoadRun()
    result = run.run(plan, scenario=scenario, timeout=1 if scenario == "hang" else 25)
    names = [r["event"] for r in result["measurements"]]
    assert result["physical_return"] and run.process is run.job is None
    assert names[-1] == "physical_return"
    if scenario == "success":
        assert names == list(EVENTS[:17]) + ["physical_return"]
        assert result["child_report"] and result["status"] == "ok"
    elif scenario == "failure":
        assert names[-4:] == ["before_cleanup", "after_cleanup", "failure", "physical_return"]
        assert result["failure_kind"] == "load_exception"
    elif scenario == "abnormal":
        assert result["failure_kind"] == "UNKNOWN" and result["native_exit"] == 93
    else:
        assert result["failure_kind"] == "timeout" and result["status"] == "timeout"
    assert all(v == UNKNOWN for row in result["measurements"] for key in
        ("gpu_bytes", "torch_bytes") for v in row[key].values())
    assert "torch" not in sys.modules


def test_allocator_and_gpu_values_remain_separate(tmp_path):
    journal = tmp_path / "measurements.jsonl"
    calls = []
    def metric(name, value):
        def read(device):
            calls.append((name, device))
            return value
        return read
    recorder = Measurements(device="cuda:0", mode="fake", journal=journal,
        gpu=SimpleNamespace(read=lambda: dict(total=600, used=400, free=200)))
    recorder.torch = SimpleNamespace(cuda=SimpleNamespace(is_initialized=lambda: False))
    recorder("before_cuda_init")
    assert not calls and all(v == UNKNOWN for v in recorder.records[0]["torch_bytes"].values())
    recorder.torch = SimpleNamespace(cuda=SimpleNamespace(is_initialized=lambda: True,
        memory_allocated=metric("allocated", 10), memory_reserved=metric("reserved", 20),
        max_memory_allocated=metric("peak_allocated", 30), max_memory_reserved=metric("peak_reserved", 40)))
    recorder("ready")
    row = read_measurements(journal)[-1]
    assert row["gpu_bytes"] == dict(total=600, used=400, free=200)
    assert row["torch_bytes"] == dict(allocated=10, reserved=20, peak_allocated=30, peak_reserved=40)
    assert len(calls) == 4 and row["device_mapping"] == UNKNOWN
    with journal.open("a") as file:
        file.write('{"incomplete":')
    assert len(read_measurements(journal)) == 2


def test_measurement_failure_cannot_interrupt_cleanup(tmp_path):
    recorder = Measurements(device="cuda:0", mode="fake", journal=tmp_path / "missing" / "journal")
    recorder("before_cleanup")
    assert not recorder.valid and recorder.records[0]["event"] == "before_cleanup"


def test_missing_measurements_cannot_report_success(plan, monkeypatch):
    monkeypatch.setattr("app.smoke.stage_b_measurements.read_measurements", lambda _: [])
    result = FakeLoadRun().run(plan)
    assert result["status"] == "failed" and result["physical_return"] and result["child_report"]
    assert not result["measurements_complete"]


def test_typed_oom_and_dependency_diagnostics_without_torch():
    from app.smoke.stage_b_child import failure_kind
    class FakeOOM(Exception):
        pass
    fake_torch = SimpleNamespace(cuda=SimpleNamespace(OutOfMemoryError=FakeOOM))
    assert failure_kind(FakeOOM("synthetic-secret"), fake_torch) == "cuda_oom"
    assert failure_kind(OSError("synthetic-secret")) == "dependency"
    assert failure_kind(RuntimeError("synthetic-secret")) == "load_exception"


def test_real_loader_refuses_unguarded_parent():
    from app.smoke.stage_b import real_loader
    selected = LoadPlan("r", "p", "u", "f", "cuda:0", "bf16", "disabled", backend="real")
    with pytest.raises(IsolationError, match="guarded isolated"):
        real_loader(selected, paths=SimpleNamespace(cwd=Path.cwd()), measurements=object())


@pytest.mark.parametrize("entry", ["weights/code/evil.py", "weights/.data/extern_modules", "../evil", "other/data.pkl"])
def test_codec_archive_rejects_executable_packages(tmp_path, entry):
    path = tmp_path / "weights.pth"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(entry, b"synthetic")
    with pytest.raises(IsolationError):
        validate_codec_archive(path)


@pytest.mark.parametrize("real", [False, True])
def test_import_and_checkpoint_boundary_in_cold_process(tmp_path, real):
    root = tmp_path / "root"
    root.mkdir()
    checkpoint = root / "allowed.pth"
    checkpoint.write_bytes(b"synthetic")
    forbidden = root / "enc_c.ckpt"
    forbidden.write_bytes(b"synthetic excluded checkpoint")
    script = """
import pathlib,sys,json,importlib
sys.path.insert(0,sys.argv[1])
from app.smoke.stage_b_child import install_guard
root=pathlib.Path(sys.argv[2])
if sys.argv[3]=='True':
 import types
 package=types.ModuleType('irodori_tts')
 package.__path__=[]
 sys.modules['irodori_tts']=package
install_guard(root,[root,pathlib.Path(sys.base_prefix)],real=sys.argv[3]=='True',model_files=[root/'allowed.pth'])
blocked=[]
for name in ['silentcipher','irodori_tts.voice_engine','irodori_tts.inference_runtime','irodori_tts.watermark','openai']:
 try: importlib.import_module(name)
 except PermissionError: blocked.append(name)
if sys.argv[3]=='True':
 try: (root/'enc_c.ckpt').read_bytes()
 except PermissionError: blocked.append('checkpoint')
 assert (root/'allowed.pth').read_bytes()==b'synthetic'
print(json.dumps(blocked))
"""
    child = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", script,
        str(Path(__file__).absolute().parents[1]), str(root), str(real)], capture_output=True, text=True, timeout=15)
    assert child.returncode == 0, child.stderr
    assert json.loads(child.stdout) == ["silentcipher", "irodori_tts.voice_engine", "irodori_tts.inference_runtime",
        "irodori_tts.watermark", "openai"] + (["checkpoint"] if real else [])


def test_fixed_upstream_codec_load_and_instrumentation_with_fake_compute(monkeypatch):
    source = UPSTREAM / "irodori_tts" / "codec.py"
    if not source.exists():
        pytest.skip("pinned upstream source unavailable")
    from app.smoke.stage_b import PINS
    from app.smoke.stage_b_assets import check_file
    check_file(source, *PINS["upstream"]["irodori_tts/codec.py"])
    tree = ast.parse(source.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DACVAECodec")
    cls.body = [n for n in cls.body if not isinstance(n, ast.FunctionDef) or
                n.name in {"load", "_configure_deterministic_decode"}]
    tree.body = ast.parse("from __future__ import annotations\nfrom dataclasses import dataclass").body + [cls]
    calls = []
    class Model:
        decoder = None
        sample_rate = 24000
        def eval(self):
            calls.append("eval")
            return self
        def to(self, *args, **kwargs):
            calls.append(("to", args, kwargs))
            return self
        def parameters(self):
            return iter([SimpleNamespace(dtype="fake-bf16")])
        def encode(self, value):
            assert value == "fake-dummy"
            calls.append("encode")
            return SimpleNamespace(shape=(1, 32, 2))
    def zeros(*args, **kwargs):
        calls.append(("dummy", args, kwargs))
        return "fake-dummy"
    fake_torch = SimpleNamespace(zeros=zeros, inference_mode=nullcontext, device=lambda x: x)
    monkeypatch.setitem(sys.modules, "dacvae", SimpleNamespace(DACVAE=SimpleNamespace(load=lambda p: Model())))
    namespace = dict(torch=fake_torch, Path=Path, sys=sys)
    exec(compile(tree, str(source), "exec"), namespace)
    events = []
    original = namespace["DACVAECodec"].load.__func__
    observed = CodecObservation(namespace["DACVAECodec"], events.append, source)
    result = observed.load(repo_id=str(source), device="cuda:0", dtype="fake-bf16",
        deterministic_encode=True, deterministic_decode=True)
    assert namespace["DACVAECodec"].load.__func__ is original and sys.gettrace() is None
    assert result.latent_dim == 32 and events == ["before_codec_dummy_encode", "after_codec_dummy_encode"]
    assert calls[-2:] == [("dummy", (1, 1, 2048), dict(device="cuda:0", dtype="fake-bf16")), "encode"]


def test_real_binding_imports_only_reviewed_low_level_modules(tmp_path, monkeypatch):
    root = tmp_path / "upstream"
    modules = {}
    for name, symbol in (("config", "ModelConfig"), ("model", "TextToLatentRFDiT"),
                         ("tokenizer", "PretrainedTextTokenizer"), ("codec", "DACVAECodec")):
        modules["irodori_tts." + name] = SimpleNamespace(__file__=str(root / "irodori_tts" / (name + ".py")), **{symbol: object()})
    modules["dacvae"] = SimpleNamespace(__file__=str(Path(sys.path[0]) / "dacvae" / "__init__.py"))
    modules["safetensors.torch"] = SimpleNamespace(load_file=object())
    seen = []
    def importer(name):
        seen.append(name)
        return modules[name]
    monkeypatch.setattr("app.smoke.stage_b_real.CodecObservation", lambda codec, observe, source: codec)
    monkeypatch.setattr("app.smoke.stage_b_real.inference_dtype_mover", lambda source, torch: object())
    api = bind_component_api(root, SimpleNamespace(bfloat16="bf16", float32="fp32"), lambda _: None, importer=importer)
    assert seen == ["irodori_tts.config", "irodori_tts.model", "irodori_tts.tokenizer", "irodori_tts.codec", "dacvae", "safetensors.torch"]
    from app.smoke.stage_b_tokenizer import LocalFastTokenizer
    assert isinstance(api.Tokenizer, LocalFastTokenizer)
    assert api.Tokenizer.wrapper is modules["irodori_tts.tokenizer"].PretrainedTextTokenizer
    assert api.load_weights is modules["safetensors.torch"].load_file


def test_upstream_dtype_helper_preserves_complex_buffers_without_tensor_compute():
    source = UPSTREAM / "irodori_tts" / "inference_runtime.py"
    if not source.exists():
        pytest.skip("pinned upstream source unavailable")
    from app.smoke.stage_b import PINS
    from app.smoke.stage_b_assets import check_file
    check_file(source, *PINS["real_upstream"]["irodori_tts/inference_runtime.py"])
    class Value:
        def __init__(self, floating, dtype, device="cpu"):
            self.floating, self.dtype, self.device = floating, dtype, device
            self.moves = []
        def is_floating_point(self):
            return self.floating
        def to(self, **kwargs):
            self.moves.append(kwargs)
            return self
    param = Value(True, "fp32")
    param.data, param.grad = param, None
    complex_buffer = Value(False, "complex64")
    float_buffer = Value(True, "fp32")
    class Model:
        _buffers = {"rope": complex_buffer, "float": float_buffer, "none": None}
        def to(self, **kwargs):
            return self
        def parameters(self):
            return [param]
        def modules(self):
            return [self]
    move = inference_dtype_mover(source, SimpleNamespace(no_grad=nullcontext, device=lambda d: d))
    move(Model(), device="cuda:0", dtype="bf16")
    assert param.moves == float_buffer.moves == [dict(device="cuda:0", dtype="bf16")]
    assert complex_buffer.moves == [dict(device="cuda:0")]
    assert "torch" not in sys.modules
