"""-I -B -S fake child。明示HFのcache照会だけ許可し、モデルimportは禁止。"""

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


def install_guard(root, read_roots):
    """Python auditの補助境界。native全syscall/TOCTOUの隔離ではない。"""
    def inside(value, roots):
        path = Path(os.path.abspath(os.fsdecode(value)))
        return any(path == base or path.is_relative_to(base) for base in roots)

    def audit(event, args):
        if event == "import" and str(args[0]).split(".")[0] in {
                "torch", "torchaudio", "torchcodec", "transformers", "silentcipher", "irodori_tts"}:
            raise PermissionError("native/model imports disabled")
        if event == "open" and not isinstance(args[0], int):
            writing = bool(args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            if not inside(args[0], [root] if writing else read_roots):
                raise PermissionError("file boundary refused")
        elif event in {"os.listdir", "os.scandir"} and args[0] is not None and not isinstance(args[0], int):
            if not inside(args[0], read_roots):
                raise PermissionError("directory boundary refused")
        elif event in {"os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.utime", "os.rename", "os.link", "os.symlink", "os.truncate"}:
            for index in ((0, 1) if event in {"os.rename", "os.link", "os.symlink"} else (0,)):
                if not inside(args[index], [root]):
                    raise PermissionError("mutation boundary refused")
        elif (event.startswith(("socket.", "winreg.", "os.exec", "os.spawn"))
              or event in {"subprocess.Popen", "os.system", "os.startfile", "os.posix_spawn"}):
            raise PermissionError("network/process/registry disabled")
    sys.addaudithook(audit)


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        return 2
    # This fixed repository source path is the only additional Python search path.
    repo = Path(__file__).absolute().parents[2]
    sys.path.insert(0, str(repo))
    from app.smoke.stage_b import FakeLoader, LoadPlan, load_only
    config, result_name, scenario = sys.argv[1:]
    if re.fullmatch(r"[0-9a-f]{32}\.json", result_name) is None or scenario not in {
            "success", "failure", "hang", "abnormal"}:
        return 2
    # Only the parent's dedicated config is read. No .env/user configuration.
    plan = LoadPlan(**json.loads(Path(config).read_text(encoding="utf-8")))
    paths = child_paths(plan.root)
    if Path(config) != paths.root / "stage-b-plan.json" or Path.cwd() != paths.cwd:
        return 2
    expected = plan.environment(paths)
    if (any(os.environ.get(key) != value for key, value in expected.items())
            or {k.upper() for k in os.environ} - {k.upper() for k in expected}):
        return 2
    install_guard(paths.root, [paths.root, repo / "app" / "smoke", Path(sys.base_prefix),
                              Path(plan.python).parent.parent, Path(plan.upstream), Path(plan.ffmpeg)])
    # -S bypasses site and every .pth. Only this explicitly selected installation
    # supplies the pure cache lookup; no model/tokenizer package is imported.
    sys.path.insert(0, str(Path(plan.python).parent.parent / "Lib" / "site-packages"))
    loader = FakeLoader(scenario)
    report = dict(status="failed", watermark="disabled", silentcipher_checkpoint_loaded=False,
                  real_model_load=False, synthetic=plan.synthetic, loaded=[], closed=[], offline_files=0)
    try:
        from huggingface_hub import try_to_load_from_cache
        from app.smoke.stage_b_assets import catalogue, hub
        for asset in catalogue(plan.synthetic):
            expected_file = hub(paths) / asset.relative
            for revision in (asset.revision, "main"):
                found = try_to_load_from_cache(asset.repo, asset.filename, cache_dir=str(hub(paths)), revision=revision)
                if not isinstance(found, str) or Path(found) != expected_file:
                    raise ValueError("offline resolution refused")
            report["offline_files"] += 1
        load_only(plan, loader, _child_paths=paths)
        report["status"] = "ok"
    except Exception:
        pass  # Never serialize exception messages, paths, input, or environment values.
    report.update(loaded=loader.loaded, closed=loader.closed)
    with paths.inside(paths.logs / result_name).open("x", encoding="utf-8") as file:
        json.dump(report, file)
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit(2) from None
