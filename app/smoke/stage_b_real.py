"""明示real childだけのbinding。import時はstdlibのみ、upstreamは変更しない。"""

import ast
from contextlib import ExitStack
from importlib import import_module
from pathlib import Path
import sys
from types import SimpleNamespace
import zipfile

from app.smoke.paths import IsolationError
from app.smoke.stage_b_components import ComponentLoader, checkpoint_config
from app.smoke.stage_b_diagnostics import best_effort
from app.smoke.stage_b_tokenizer import LocalFastTokenizer


def validate_codec_archive(path):
    # Pinned public weights are a state-dict archive, not a torch.package with
    # embedded executable Python. No pickle or tensor is executed by this check.
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if (not names or len(names) != len(set(names)) or any(
                not n.startswith("weights/") or ".." in Path(n).parts or
                not (n in {"weights/data.pkl", "weights/.format_version", "weights/.storage_alignment",
                           "weights/byteorder", "weights/version", "weights/.data/serialization_id"}
                     or (n.startswith("weights/data/") and n[13:].isdigit())) for n in names)):
            raise IsolationError("codec executable package or unknown archive refused")


def inference_dtype_mover(source, torch):
    """固定sourceの既存helperだけ再利用し、Runtime moduleをimportしない。

    Module.to(dtype) would also cast complex RoPE buffers. Upstream intentionally
    casts only floating-point values, preserving those complex buffers.
    """
    tree = ast.parse(source.read_text(encoding="utf-8"))
    functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_move_inference_module"]
    if len(functions) != 1 or functions[0].decorator_list:
        raise IsolationError("inference dtype helper unavailable")
    tree.body = ast.parse("from __future__ import annotations").body + functions
    namespace = {"torch": torch}
    exec(compile(tree, str(source), "exec"), namespace)
    helper = namespace["_move_inference_module"]
    return lambda module, *, device, dtype: helper(module, device=torch.device(device), dtype=dtype)


class CodecObservation:
    """固定upstream frameのline観測。関数/tensor/戻り値を書き換えない。"""
    def __init__(self, codec, observe, source):
        self.codec, self.observe = codec, observe
        self.code = codec.load.__func__.__code__
        tree = ast.parse(source.read_text(encoding="utf-8"))
        function = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "load")
        dummy = [n for n in function.body if isinstance(n, ast.Assign) and
                 any(isinstance(t, ast.Name) and t.id == "dummy" for t in n.targets)]
        returns = [n for n in function.body if isinstance(n, ast.Return)]
        if len(dummy) != 1 or len(returns) != 1 or Path(self.code.co_filename).resolve() != source.resolve():
            raise IsolationError("codec observation boundary mismatch")
        self.before, self.after = dummy[0].lineno, returns[0].lineno

    def load(self, **kwargs):
        if sys.gettrace() is not None:
            raise IsolationError("codec trace already active")
        seen = []
        def trace(frame, event, arg):
            if frame.f_code is not self.code:
                return None
            if event == "line" and frame.f_lineno in (self.before, self.after):
                name = "before_codec_dummy_encode" if frame.f_lineno == self.before else "after_codec_dummy_encode"
                # A multi-line `return cls(...)` emits its first line again
                # after evaluating arguments. It is the same boundary.
                if name not in seen:
                    seen.append(name)
                    self.observe(name)
            return trace
        try:
            sys.settrace(trace)
            result = self.codec.load(**kwargs)
        finally:
            sys.settrace(None)
        if seen != ["before_codec_dummy_encode", "after_codec_dummy_encode"]:
            raise IsolationError("codec dummy observations incomplete")
        return result


def bind_component_api(upstream, torch, observe, *, importer=import_module):
    """実bindingと同じ配線をFake moduleでも検証できる。Runtimeはimportしない。"""
    modules = {}
    diagnostics = getattr(observe, "diagnostics", None)
    for name in ("config", "model", "tokenizer", "codec"):
        if diagnostics is not None:
            best_effort(diagnostics.enter, "component_binding", "irodori_tts." + name)
        module = importer("irodori_tts." + name)
        if Path(module.__file__).resolve() != upstream / "irodori_tts" / (name + ".py"):
            raise IsolationError("upstream module identity mismatch")
        modules[name] = module
    # Import the installed package now. Failure propagates; upstream's ../dacvae
    # ImportError fallback is never adopted. The guard also excludes that clone.
    if diagnostics is not None:
        best_effort(diagnostics.enter, "component_binding", "dacvae")
    dacvae = importer("dacvae")
    if not Path(dacvae.__file__).resolve().is_relative_to(Path(sys.path[0]).resolve()):
        raise IsolationError("installed codec package required")
    codec = CodecObservation(modules["codec"].DACVAECodec, observe, upstream / "irodori_tts" / "codec.py")
    if diagnostics is not None:
        best_effort(diagnostics.enter, "component_binding", "safetensors.torch")
    return SimpleNamespace(ModelConfig=modules["config"].ModelConfig,
        Model=modules["model"].TextToLatentRFDiT,
        Tokenizer=LocalFastTokenizer(modules["tokenizer"].PretrainedTextTokenizer, importer=importer),
        Codec=codec, load_weights=importer("safetensors.torch").load_file,
        dtypes={"bf16": torch.bfloat16, "fp32": torch.float32}, read_config=checkpoint_config,
        move_dtype=inference_dtype_mover(upstream / "irodori_tts" / "inference_runtime.py", torch))


def bind_real_loader(plan, measurements):
    # Entry is deliberately only used by real_loader after isolated admission.
    import os
    stack = ExitStack()
    diagnostics = getattr(measurements, "diagnostics", None)
    def enter(boundary, dependency=None):
        if diagnostics is not None:
            best_effort(diagnostics.enter, boundary, dependency)
    try:
        enter("dll_scope", "ffmpeg")
        stack.enter_context(os.add_dll_directory(plan.ffmpeg))
        enter("dependency_import", "torch")
        torch = import_module("torch")
        measurements.torch = torch
        measurements("before_cuda_init")
        enter("cuda_init", "torch")
        torch.cuda.init()
        enter("cuda_device", "torch")
        torch.cuda.set_device(plan.device)
        measurements("after_cuda_init")
        enter("codec_binding", "torchcodec._core.ops")
        core = import_module("torchcodec._core.ops")
        if core.ffmpeg_major_version != 8:
            raise IsolationError("Stage A FFmpeg 8 binding required")
        # -S disables .pth including editable installs. Only these explicit roots
        # participate. Keep site-packages first for the installed DACVAE check.
        sys.path.insert(1, plan.upstream)
        api = bind_component_api(Path(plan.upstream), torch, measurements)
        loader = ComponentLoader(api, watermark=plan.watermark, observe=measurements)
        return loader, stack
    except BaseException as error:
        # Preserve the import/load failure before any fallible scope disposal.
        try:
            if diagnostics is not None:
                best_effort(diagnostics.on_failure, error)
                best_effort(diagnostics.remember, error)
        finally:
            try:
                stack.close()
            except BaseException as cleanup_error:
                # This outcome is independent of diagnostic detail generation.
                measurements.binder_cleanup_failed = True
                if diagnostics is not None:
                    best_effort(diagnostics.cleanup_failure, "binder_cleanup", cleanup_error)
                    best_effort(diagnostics.on_progress)
        raise
