"""-I -B -S child。既定Fake。明示real planだけがnative bindingへ進む。"""

import json
import os
from pathlib import Path
import re
import sys
from types import SimpleNamespace


def child_paths(root):
    # Parent performs full SmokePaths admission BEFORE replacing HOME/LOCALAPPDATA.
    # Repeating that constructor here would mistake the isolated HOME for a real
    # production ancestor. Map only the admitted root; never prepare/adopt a root.
    from app.smoke.paths import SmokePaths, IsolationError, _canonical_directory, normalized_absolute
    root = normalized_absolute(root)
    if _canonical_directory(root) != root:
        raise IsolationError("child root identity changed")
    paths = SimpleNamespace(root=root)
    for name, relative in dict(app="PuellaPartner", settings="settings.ini", characters="characters",
            voices="voices", assets="assets", wav="wav", cache="cache", temp="tmp", cwd="worker",
            logs="diagnostics", budget="request-budget.sqlite3").items():
        setattr(paths, name, root / relative)
    paths.validate = lambda: SmokePaths.validate(paths)
    paths.inside = lambda value: SmokePaths.inside(paths, value)
    paths.environment = lambda: SmokePaths.environment(paths)
    paths.validate()
    marker = json.loads((root / SmokePaths.MARKER).read_text(encoding="utf-8"))
    if (set(marker) != {"format", "id"} or marker["format"] != "puella-isolated-smoke-v1"
            or re.fullmatch(r"[0-9a-f]{32}", marker["id"]) is None or not paths.budget.is_file()):
        raise IsolationError("child prepared root unavailable")
    return paths


def install_guard(root, read_roots, *, real=False, model_files=()):
    """Python auditの補助境界。native全syscall/TOCTOUの隔離ではない。"""
    def inside(value, roots):
        path = Path(os.path.abspath(os.fsdecode(value)))
        return any(path == base or path.is_relative_to(base) for base in roots)

    forbidden = {"silentcipher", "openai", "irodori_tts.voice_engine", "irodori_tts.inference_runtime",
                 "irodori_tts.watermark"}
    if not real:
        forbidden.update({"torch", "torchaudio", "torchcodec", "transformers", "irodori_tts"})

    def denied(name):
        return any(name == item or name.startswith(item + ".") for item in forbidden)

    class ImportBoundary:
        stage_b_real = real
        def find_spec(self, fullname, path=None, target=None):
            if denied(fullname):
                raise PermissionError("model/runtime import refused")

    if any(denied(name) for name in sys.modules):
        raise PermissionError("model/runtime already imported")
    sys.meta_path.insert(0, ImportBoundary())
    readonly = [root / "cache" / "hf" / "hub", root / "licenses"]
    model_files = set(model_files)

    def audit(event, args):
        if event == "import" and denied(str(args[0])):
            raise PermissionError("native/model imports disabled")
        if event == "open" and not isinstance(args[0], int):
            writing = bool(args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            if not inside(args[0], [root] if writing else read_roots):
                raise PermissionError("file boundary refused")
            path = Path(os.path.abspath(os.fsdecode(args[0])))
            if "silentcipher" in str(path).lower() or (real and not writing and
                    path.suffix.lower() in {".pth", ".pt", ".bin", ".ckpt", ".safetensors"} and path not in model_files):
                raise PermissionError("unprepared checkpoint refused")
            if writing and inside(path, readonly):
                raise PermissionError("asset mutation refused")
        elif event in {"os.listdir", "os.scandir"} and args[0] is not None and not isinstance(args[0], int):
            if not inside(args[0], read_roots):
                raise PermissionError("directory boundary refused")
        elif event in {"os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.utime", "os.rename", "os.link", "os.symlink", "os.truncate"}:
            for index in ((0, 1) if event in {"os.rename", "os.link", "os.symlink"} else (0,)):
                if not inside(args[index], [root]) or inside(args[index], readonly):
                    raise PermissionError("mutation boundary refused")
        elif (event.startswith(("socket.", "winreg.", "os.exec", "os.spawn"))
              or event in {"subprocess.Popen", "os.system", "os.startfile", "os.posix_spawn"}):
            raise PermissionError("network/process/registry disabled")
    sys.addaudithook(audit)


def failure_kind(error, torch=None):
    if torch is not None and isinstance(error, torch.cuda.OutOfMemoryError):
        return "cuda_oom"
    return "dependency" if isinstance(error, (ImportError, OSError)) else "load_exception"


def write_report(paths, name, report, code):
    report["python_exit"] = code
    with paths.inside(paths.logs / name).open("x", encoding="utf-8") as file:
        json.dump(report, file)
    return code


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        return 2
    # This fixed repository source path is the only additional Python search path.
    repo = Path(__file__).absolute().parents[2]
    sys.path.insert(0, str(repo))
    from app.smoke.stage_b import FakeLoader, LoadPlan, load_only, real_loader
    config, result_name, scenario = sys.argv[1:]
    if re.fullmatch(r"[0-9a-f]{32}\.json", result_name) is None or scenario not in {
            "success", "failure", "hang", "abnormal", "exit2", "native_exception"}:
        return 2
    # Establish a safe report destination independently of mutable plan fields.
    # A refusal before this admission has no Python witness: parent uses UNKNOWN.
    paths = child_paths(Path(config).parent)
    if Path(config).name not in {"stage-b-real-plan.json", "stage-b-plan.json"} or Path.cwd() != paths.cwd:
        return 2
    try:
        # Only the parent's dedicated config is read. No .env/user configuration.
        plan = LoadPlan(**json.loads(Path(config).read_text(encoding="utf-8")))
        plan.validate_selection()
        filename = "stage-b-real-plan.json" if plan.backend == "real" else "stage-b-plan.json"
        if Path(plan.root) != paths.root or Path(config) != paths.root / filename:
            raise ValueError("dedicated plan identity mismatch")
        if plan.backend == "real" and scenario != "success":
            raise ValueError("real fault scenario refused")
        expected = plan.environment(paths)
        if (any(os.environ.get(key) != value for key, value in expected.items())
                or {k.upper() for k in os.environ} - {k.upper() for k in expected}):
            raise ValueError("child environment refused")
        from app.smoke.stage_b_assets import catalogue, hub
        install_guard(paths.root, [paths.root, repo / "app" / "smoke", Path(sys.base_prefix),
                                  Path(plan.python).parent.parent, Path(plan.upstream), Path(plan.ffmpeg)],
                      real=plan.backend == "real", model_files=[hub(paths) / a.relative for a in catalogue(plan.synthetic)])
        # -S bypasses site and every .pth. Only the explicit site root is added.
        sys.path.insert(0, str(Path(plan.python).parent.parent / "Lib" / "site-packages"))
        plan.validate(_child_paths=paths)
        from huggingface_hub import try_to_load_from_cache
        offline_files = 0
        for asset in catalogue(plan.synthetic):
            expected_file = hub(paths) / asset.relative
            for revision in (asset.revision, "main"):
                found = try_to_load_from_cache(asset.repo, asset.filename, cache_dir=str(hub(paths)), revision=revision)
                if not isinstance(found, str) or Path(found) != expected_file:
                    raise ValueError("offline resolution refused")
            offline_files += 1
    except Exception:
        return write_report(paths, result_name, dict(status="refused", failure_kind="preflight_refused",
            watermark="disabled", silentcipher_checkpoint_loaded=False, real_model_load=False), 2)
    from app.smoke.stage_b_measurements import Measurements, NvmlReader
    measurements = Measurements(device=plan.device, mode=plan.backend,
        journal=paths.inside(paths.logs / (result_name + ".metrics.jsonl")), dtype=plan.dtype)
    loader, native_scope, gpu = None, None, None
    report = dict(status="failed", watermark="disabled", silentcipher_checkpoint_loaded=False,
                  real_model_load=False if plan.backend == "fake" else "UNKNOWN",
                  synthetic=plan.synthetic, loaded=[], closed=[], offline_files=offline_files,
                  failure_kind=None, measurements_valid=True)
    try:
        if plan.backend == "real":
            try:
                gpu = NvmlReader(plan.nvml, int(plan.device.split(":")[1]))
                measurements.gpu = gpu
            except Exception:
                pass  # Missing NVML observations remain UNKNOWN, never inferred.
            loader, native_scope = real_loader(plan, paths=paths, measurements=measurements)
        else:
            measurements("before_cuda_init")
            measurements("after_cuda_init")
            loader = FakeLoader(scenario, observe=measurements)
        load_only(plan, loader, _child_paths=paths, observe=measurements)
        report["real_model_load"] = plan.backend == "real"
        report["status"] = "ok"
    except Exception as error:
        report["failure_kind"] = failure_kind(error, measurements.torch)
        measurements("failure")
        # Never serialize exception messages, paths, input, or environment values.
    except SystemExit as error:
        report["failure_kind"] = "python_exit"
        report["python_exit"] = error.code if type(error.code) is int and 0 < error.code < 256 else 2
        measurements("failure")
    finally:
        if native_scope is not None:
            native_scope.close()
        if gpu is not None:
            gpu.close()
    if loader is not None:
        report.update(loaded=loader.loaded, closed=loader.closed)
    report["measurements_valid"] = measurements.valid
    if not measurements.valid:
        report["status"] = "failed"
        report["failure_kind"] = report["failure_kind"] or "measurement_failure"
    return write_report(paths, result_name, report,
        report.get("python_exit", 0 if report["status"] == "ok" else 1))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit(2) from None
