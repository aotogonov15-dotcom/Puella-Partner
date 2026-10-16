"""Stage B 専用の明示load-only計画。製品Runtimeを構築しない。"""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import time

from app.smoke.paths import IsolationError, SmokePaths, _canonical_directory, normalized_absolute
from app.smoke.stage_b_assets import hub, validate_assets
from app.smoke.stage_b_dependencies import check_dependency, check_nvml, dependency_path
from app.smoke.stage_b_diagnostics import best_effort


PINS = json.loads(Path(__file__).with_name("stage_b_pins.json").read_text(encoding="utf-8"))
STAGES = ("base", "tokenizer", "codec")


@dataclass(frozen=True)
class LoadPlan:
    root: str
    python: str
    upstream: str
    ffmpeg: str
    device: str
    dtype: str
    watermark: str  # Deliberately no default: omission must fail closed.
    synthetic: bool = False
    backend: str = "fake"
    acknowledge_gpu_compute: bool = False
    nvml: str | None = None

    def validate_selection(self):
        if self.backend not in {"fake", "real"} or type(self.acknowledge_gpu_compute) is not bool:
            raise IsolationError("invalid load backend selection")
        if self.backend == "real":
            if self.synthetic or not self.acknowledge_gpu_compute or not self.nvml:
                raise IsolationError("real load requires public assets, explicit GPU acknowledgement and NVML")
            native = dependency_path(self.nvml)
            if str(native) != self.nvml or native.name.lower() != "nvml.dll":
                raise IsolationError("explicit canonical NVML DLL required")
        elif self.acknowledge_gpu_compute or self.nvml is not None:
            raise IsolationError("real options require explicit real backend")

    def validate(self, *, _child_paths=None):
        self.validate_selection()
        if (self.watermark != "disabled" or self.dtype not in {"bf16", "fp32"}
                or re.fullmatch(r"cuda:[0-9]+", self.device) is None):
            raise IsolationError("explicit device/dtype and disabled watermark required")
        dependencies = {}
        if self.backend == "real":
            dependencies["nvml"] = check_nvml(self.nvml, PINS["nvml"])
        paths = SmokePaths(self.root).prepare() if _child_paths is None else _child_paths
        if Path(self.root) != paths.root:
            raise IsolationError("Stage B requires the canonical dedicated root")
        for name, base in (("python", Path(self.python).parent.parent),
                           ("upstream", Path(self.upstream)), ("ffmpeg", Path(self.ffmpeg))):
            base = _canonical_directory(normalized_absolute(base))
            if (base == paths.root or base.is_relative_to(paths.root) or paths.root.is_relative_to(base)):
                raise IsolationError("read-only dependency overlaps dedicated root")
            for relative, (size, sha256) in PINS[name].items():
                dependencies[name + "/" + relative] = check_dependency(self, PINS, name, relative)
        executable = dependency_path(self.python)
        if executable.name.lower() != "python.exe" or executable.parent.name.lower() != "scripts":
            raise IsolationError("explicit CUDA venv Python required")
        # A different executable beside the pinned one must not be launched.
        if not executable.samefile(executable.parent.parent / "Scripts" / "python.exe"):
            raise IsolationError("interpreter identity mismatch")
        paths._stage_b_assets = validate_assets(paths, synthetic=self.synthetic)
        if self.backend == "real":
            for relative, (size, sha256) in PINS["real_upstream"].items():
                dependencies["real_upstream/" + relative] = check_dependency(self, PINS, "real_upstream", relative)
            for relative, (size, sha256) in PINS["real_site"].items():
                dependencies["real_site/" + relative] = check_dependency(self, PINS, "real_site", relative)
            from app.smoke.stage_b_real import validate_codec_archive
            validate_codec_archive(paths._stage_b_assets["codec"][0])
        paths._stage_b_dependencies = dependencies
        return paths

    def preflight(self):
        """モデルimport/Native binder/process生成へ接続しない独立admission。"""
        paths = self.validate()
        return dict(status="preflight_ok", backend=self.backend, real_model_load=False,
            cuda_initialized=False, silentcipher_checkpoint_loaded=False, watermark="disabled",
            assets=sum(map(len, paths._stage_b_assets.values())),
            dependency_files=len(paths._stage_b_dependencies),
            hardlinked_dependency_files=sum(d["links"] > 1 for d in paths._stage_b_dependencies.values()))

    def environment(self, paths):
        environment = paths.environment()
        system = Path(environment["SystemRoot"])
        environment.update(
            PATH=str(Path(self.ffmpeg)) + os.pathsep + str(system / "System32"),
            ProgramFiles=str(system.anchor + "Program Files"),
            ComSpec=str(system / "System32" / "cmd.exe"),
            # One physical snapshot tree serves both libraries. No user-cache fallback.
            TRANSFORMERS_CACHE=str(hub(paths)),
            HF_HUB_DISABLE_IMPLICIT_TOKEN="1", HF_HUB_DISABLE_XET="1",
            PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
            CUDA_CACHE_DISABLE="1", NUMBA_DISABLE_JIT="1", WANDB_MODE="disabled",
        )
        for key, tail in (("TORCHINDUCTOR_CACHE_DIR", "inductor"),
                          ("TORCHINDUCTOR_AUTOGRAD_CACHE_DIR", "autograd"),
                          ("XDG_CONFIG_HOME", "xdg-config"), ("XDG_DATA_HOME", "xdg-data"),
                          ("XDG_STATE_HOME", "xdg-state")):
            directory = paths.inside(paths.cache / tail)
            directory.mkdir(parents=True, exist_ok=True)
            environment[key] = str(directory)
        return environment


@dataclass
class LoadSlot:
    """呼出し前に公開する資源slot。loaderのreturn lossでも責任を保持する。"""
    stage: str
    resource: object = None


@dataclass
class LoadProgress:
    """成功prefixと部分構築の回収を区別する、本文なしの診断事実。"""
    attempted: list = field(default_factory=list)
    loaded: list = field(default_factory=list)
    failure_stage: str | None = None
    cleanup_required: list = field(default_factory=list)
    cleanup_attempted: list = field(default_factory=list)
    closed: list = field(default_factory=list)
    cleanup_failed: list = field(default_factory=list)
    cleanup_status: str = "not_started"


@dataclass
class FakeLoader:
    scenario: str = "success"
    loaded: list = field(default_factory=list)
    closed: list = field(default_factory=list)
    observe: object = lambda event: None

    def load(self, slot, files, *, device, dtype):
        # No input text, reference audio, Runtime, LoRA or watermarker API exists here.
        slot.resource = object()
        self.loaded.append(slot.stage)
        if slot.stage == "base":
            for event in ("before_base_transfer", "after_base_transfer", "before_dtype_conversion", "after_dtype_conversion"):
                self.observe(event)
        if self.scenario == "failure" and slot.stage == "codec":
            raise RuntimeError("synthetic load failure")
        if self.scenario == "hang" and slot.stage == "base":
            while True:
                time.sleep(0.05)
        if self.scenario == "abnormal" and slot.stage == "base":
            os._exit(93)
        if self.scenario == "exit2" and slot.stage == "base":
            raise SystemExit(2)
        if self.scenario == "native_exception" and slot.stage == "base":
            import ctypes
            kernel = ctypes.WinDLL("kernel32")
            kernel.SetErrorMode(0x8003)  # No WER/dialog; this isolated Fake tree only.
            kernel.RaiseFailFastException.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
            kernel.RaiseFailFastException.restype = None
            kernel.RaiseFailFastException(None, None, 0)
        if slot.stage == "codec":
            self.observe("before_codec_dummy_encode")
            self.observe("after_codec_dummy_encode")

    def close(self, slot):
        slot.resource = None
        self.closed.append(slot.stage)


def load_only(plan, loader, *, _child_paths=None, observe=lambda event: None,
              progress=None, on_failure=lambda error: None, on_progress=lambda: None, diagnostics=None):
    """明示注入backendで3段だけ実行。cleanupは成功/例外/return loss共通。"""
    paths = plan.validate(_child_paths=_child_paths)
    assets = paths._stage_b_assets
    slots = [LoadSlot(stage) for stage in STAGES]
    progress = LoadProgress() if progress is None else progress
    failure = None
    current_stage = None
    try:
        for slot in slots:
            current_stage = slot.stage
            if diagnostics is not None:
                best_effort(diagnostics.enter, slot.stage + "_load")
            observe("before_" + slot.stage + "_load")
            progress.attempted.append(slot.stage)
            best_effort(on_progress)
            loader.load(slot, assets[slot.stage], device=plan.device, dtype=plan.dtype)
            progress.loaded.append(slot.stage)
            observe("after_" + slot.stage + "_load")
        current_stage = None
        if diagnostics is not None:
            best_effort(diagnostics.enter, "ready")
        observe("ready")
        return dict(watermark="disabled", silentcipher_checkpoint_loaded=False,
                    stages=list(STAGES), synthetic=plan.synthetic)
    except BaseException as error:
        failure = error
        progress.failure_stage = current_stage
        best_effort(on_failure, error)
        raise
    finally:
        best_effort(observe, "before_cleanup")
        # Every slot is registered before entry. A partial loader can publish its
        # allocation here before an exception; the same exact slot is recovered.
        progress.cleanup_required = [slot.stage for slot in reversed(slots) if slot.resource is not None]
        progress.cleanup_status = "pending"
        best_effort(on_progress)
        for slot in reversed(slots):
            if slot.resource is not None:
                progress.cleanup_attempted.append(slot.stage)
                best_effort(on_progress)
                try:
                    loader.close(slot)
                    if slot.resource is not None:
                        raise IsolationError("load resource cleanup unconfirmed")
                    progress.closed.append(slot.stage)
                except BaseException as error:
                    progress.cleanup_failed.append(slot.stage)
                    if diagnostics is not None:
                        best_effort(diagnostics.cleanup_failure, slot.stage + "_cleanup", error)
                best_effort(on_progress)
        progress.cleanup_status = "failed" if progress.cleanup_failed else "complete"
        best_effort(on_progress)
        best_effort(observe, "after_cleanup")
        if progress.cleanup_failed and failure is None:
            raise IsolationError("load resource cleanup failed") from None


def real_loader(plan=None, *, paths=None, measurements=None):
    # Only the isolated child's explicit validated plan may bind native APIs.
    if plan is None or paths is None or measurements is None or plan.backend != "real":
        raise IsolationError("real model load disabled without explicit isolated selection")
    import sys
    if (not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode)
            or Path.cwd() != paths.cwd or not any(getattr(finder, "stage_b_real", False) for finder in sys.meta_path)):
        raise IsolationError("real loader requires the guarded isolated child")
    plan.validate(_child_paths=paths)
    from app.smoke.stage_b_real import bind_real_loader
    return bind_real_loader(plan, measurements)
