"""Stage B 専用のload-only計画とfake pipeline。製品Runtimeを構築しない。"""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import time

from app.smoke.paths import IsolationError, SmokePaths, _canonical_directory, normalized_absolute
from app.smoke.stage_b_assets import check_file, hub, validate_assets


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

    def validate(self, *, _child_paths=None):
        if (self.watermark != "disabled" or self.dtype not in {"bf16", "fp32"}
                or re.fullmatch(r"cuda:[0-9]+", self.device) is None):
            raise IsolationError("explicit device/dtype and disabled watermark required")
        paths = SmokePaths(self.root).prepare() if _child_paths is None else _child_paths
        if Path(self.root) != paths.root:
            raise IsolationError("Stage B requires the canonical dedicated root")
        for name, base in (("python", Path(self.python).parent.parent),
                           ("upstream", Path(self.upstream)), ("ffmpeg", Path(self.ffmpeg))):
            base = _canonical_directory(normalized_absolute(base))
            if (base == paths.root or base.is_relative_to(paths.root) or paths.root.is_relative_to(base)):
                raise IsolationError("read-only dependency overlaps dedicated root")
            for relative, (size, sha256) in PINS[name].items():
                check_file(base / relative, size, sha256)
        executable = normalized_absolute(self.python)
        if executable.name.lower() != "python.exe" or executable.parent.name.lower() != "scripts":
            raise IsolationError("explicit CUDA venv Python required")
        # A different executable beside the pinned one must not be launched.
        if not executable.samefile(executable.parent.parent / "Scripts" / "python.exe"):
            raise IsolationError("interpreter identity mismatch")
        paths._stage_b_assets = validate_assets(paths, synthetic=self.synthetic)
        return paths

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
class FakeLoader:
    scenario: str = "success"
    loaded: list = field(default_factory=list)
    closed: list = field(default_factory=list)

    def load(self, slot, files, *, device, dtype):
        # No input text, reference audio, Runtime, LoRA or watermarker API exists here.
        slot.resource = object()
        self.loaded.append(slot.stage)
        if self.scenario == "failure" and slot.stage == "codec":
            raise RuntimeError("synthetic load failure")
        if self.scenario == "hang" and slot.stage == "base":
            while True:
                time.sleep(0.05)
        if self.scenario == "abnormal" and slot.stage == "base":
            os._exit(93)

    def close(self, slot):
        slot.resource = None
        self.closed.append(slot.stage)


def load_only(plan, loader, *, _child_paths=None):
    """明示注入backendで3段だけ実行。cleanupは成功/例外/return loss共通。"""
    paths = plan.validate(_child_paths=_child_paths)
    assets = paths._stage_b_assets
    slots = [LoadSlot(stage) for stage in STAGES]
    try:
        for slot in slots:
            loader.load(slot, assets[slot.stage], device=plan.device, dtype=plan.dtype)
        return dict(watermark="disabled", silentcipher_checkpoint_loaded=False,
                    stages=list(STAGES), synthetic=plan.synthetic)
    finally:
        # Every slot is registered before entry. A partial loader can publish its
        # allocation here before an exception; the same exact slot is recovered.
        failed = False
        for slot in reversed(slots):
            if slot.resource is not None:
                try:
                    loader.close(slot)
                except Exception:
                    failed = True
        if failed:
            raise IsolationError("load resource cleanup failed") from None


def real_loader():
    # No flag/environment variable can enable real loading in this revision.
    raise IsolationError("real model load disabled pending review and separate approval")
