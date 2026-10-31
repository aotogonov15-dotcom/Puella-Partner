"""-I -B -S child。既定Fake。明示real planだけがnative bindingへ進む。"""

import json
import os
from dataclasses import asdict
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


def install_guard(root, read_roots, *, real=False, model_files=(), product_policy=None, local_trial_policy=None, connection_policy=None):
    """Python auditの補助境界。native全syscall/TOCTOUの隔離ではない。"""
    from app.smoke.stage_b_diagnostics import GuardRefusal
    if connection_policy is not None:
        from app.smoke.personal_local_connection_entry import PersonalLocalConnectionPolicy
        if (product_policy is not None or local_trial_policy is not None or not real
                or type(connection_policy) is not PersonalLocalConnectionPolicy or not connection_policy.authorized()):
            raise GuardRefusal('import','import','module',source='guard_installation')
    if local_trial_policy is not None:
        from app.smoke.personal_local_trial_entry import PersonalLocalTrialPolicy
        if product_policy is not None or not real or type(local_trial_policy) is not PersonalLocalTrialPolicy or not local_trial_policy.authorized():
            raise GuardRefusal('import', 'import', 'module', source='guard_installation')
    if product_policy is not None:
        from app.smoke.tts_entry_policy import ProductReadPolicy
        if (not real or type(product_policy) is not ProductReadPolicy
                or not product_policy.authorized()):
            raise GuardRefusal('import', 'import', 'module', source='guard_installation')
    if local_trial_policy is not None:
        product_policy = local_trial_policy  # Separate exact-type admission; old source gate above is unchanged.
    if connection_policy is not None:
        product_policy = connection_policy
        local_trial_policy = connection_policy  # Same audit hooks, separately admitted exact contract.
    temporary_policy = local_trial_policy is not None and (connection_policy is None or connection_policy.runtime.scope == 'synthetic')
    if real:
        from app.smoke.stage_b_imports import mask_openai_availability
    windows = os.name == "nt"
    null_token = os.devnull if windows and os.devnull == "nul" else None

    def device_path(value):
        if not windows:
            return False
        raw = os.fsdecode(value).replace("/", "\\")
        return raw.startswith("\\\\") or any(re.fullmatch(
            r"(?i)(con|conin\$|conout\$|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])",
            part.split(".", 1)[0].split(":", 1)[0].rstrip(" ")) for part in raw.split("\\"))

    def inside(value, roots):
        if device_path(value):
            return False
        path = Path(os.path.abspath(os.fsdecode(value)))
        return any(path == base or path.is_relative_to(base) for base in roots)

    forbidden = {"silentcipher", "openai", "irodori_tts.voice_engine", "irodori_tts.inference_runtime",
                 "irodori_tts.watermark"}
    if product_policy is not None:
        forbidden = {'openai'}  # Only the exact source-gated, pinned product profile.
    if not real:
        forbidden.update({"torch", "torchaudio", "torchcodec", "transformers", "irodori_tts"})

    def denied(name):
        return (any(name == item or name.startswith(item + ".") for item in forbidden)
                or local_trial_policy is not None and not local_trial_policy.allows_module(name))

    class ImportBoundary:
        stage_b_real = real
        def find_spec(self, fullname, path=None, target=None):
            if temporary_policy and not local_trial_policy.active:return None
            if denied(fullname):
                raise GuardRefusal("import", "import", "module", module=fullname, source="meta_path")
            if product_policy is not None and any(product_policy.in_scratch(p) for p in (sys.path if path is None else path) if p):
                raise GuardRefusal('import','import','module',module=fullname,source='meta_path')

    for name in sys.modules:
        if denied(name):
            raise GuardRefusal("import", "import", "module", module=name, source="guard_installation")
    sys.meta_path.insert(0, ImportBoundary())
    readonly = [root / "cache" / "hf" / "hub", root / "licenses"]
    model_files = set(model_files)
    # Observed dill 0.4.0 FileIO/TextIO/_pyio type discovery on Windows.
    # Compare the ORIGINAL audit path, before abspath/normalization. Only the
    # exact os.devnull token is exempt; no alias, suffix or device namespace.
    null_flags = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    null_reads = null_flags | os.O_RDONLY
    null_updates = null_flags | os.O_RDWR
    null_writes = null_flags | os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    null_opens = {(mode, flags) for mode, flags in (
        ("r", null_reads), ("r+", null_updates), ("w", null_writes),
        (None, null_reads), (None, null_updates), (None, null_writes))}

    def audit(event, args):
        # Only the synthetic scope is temporary. On return the outer
        # NativeTestGuard still owns all test effects and final evidence writes.
        if temporary_policy and not local_trial_policy.active:return
        if event == "import" and denied(str(args[0])):
            raise GuardRefusal("import", "import", "module", module=args[0], source="audit")
        if event == 'import' and product_policy is not None and args[1] is not None:
            # CPython extension loads expose the resolved filename here, but
            # need not emit a Python open event. Do not infer coverage from
            # import names, search-root membership or a suffix allowlist.
            if not product_policy.allows_native(args[1]):
                raise GuardRefusal('import','file_boundary','file',source='audit')
        if event == "open" and not isinstance(args[0], int):
            if null_token is not None and type(args[0]) is str and args[0] == null_token:
                if (args[1] is None or type(args[1]) is str) and type(args[2]) is int and (args[1], args[2]) in null_opens:
                    return
                raise GuardRefusal("open", "devnull_mode", "os.devnull", source="audit")
            if device_path(args[0]):
                raise GuardRefusal("open", "device_path", "device_path", source="audit")
            writing = bool(args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            reading = not bool(args[2] & os.O_WRONLY) or bool(args[2] & os.O_RDWR)
            if not inside(args[0], [root] if writing else read_roots):
                raise GuardRefusal("open", "file_boundary", "file", source="audit")
            path = Path(os.path.abspath(os.fsdecode(args[0])))
            if product_policy is not None and not product_policy.allows_open(path,reading=reading,writing=writing):
                raise GuardRefusal('open', 'file_boundary', 'file', source='audit')
            if (product_policy is None and "silentcipher" in str(path).lower()) or (real and not writing and
                    path.suffix.lower() in {".pth", ".pt", ".bin", ".ckpt", ".safetensors"} and path not in model_files):
                raise GuardRefusal("open", "checkpoint", "file", source="audit")
            if writing and inside(path, readonly):
                raise GuardRefusal("open", "asset_mutation", "file", source="audit")
        elif event in {"os.listdir", "os.scandir"} and args[0] is not None and not isinstance(args[0], int):
            if (not inside(args[0], read_roots) or product_policy is not None
                    and not product_policy.allows_directory(Path(os.path.abspath(os.fsdecode(args[0]))))):
                raise GuardRefusal(event, "directory_boundary", "directory", source="audit")
        elif event in {"os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.utime", "os.rename", "os.link", "os.symlink", "os.truncate"}:
            for index in ((0, 1) if event in {"os.rename", "os.link", "os.symlink"} else (0,)):
                if not inside(args[index], [root]) or inside(args[index], readonly):
                    raise GuardRefusal(event, "mutation_boundary", "file", source="audit")
                if product_policy is not None and not product_policy.allows_write(Path(os.path.abspath(os.fsdecode(args[index])))):
                    raise GuardRefusal(event, 'asset_mutation', 'file', source='audit')
        elif (event.startswith(("socket.", "winreg.", "os.exec", "os.spawn"))
              or event in {"subprocess.Popen", "os.system", "os.startfile", "os.posix_spawn"}):
            category = "network" if event.startswith("socket.") else "registry" if event.startswith("winreg.") else "process"
            raise GuardRefusal(category, "external_effect", "external", source="audit")
        elif event=='ctypes.dlopen' and product_policy is not None:
            if not product_policy.allows_ctypes_load(args[0]):
                raise GuardRefusal('open','file_boundary','file',source='audit')
        elif event in {'ctypes.dlsym', 'ctypes.dlsym/handle'} and product_policy is not None:
            # Resolving an exact pinned library must not become permission to
            # invoke a second ambient loader through ctypes. Already-cached
            # pointers/native extension syscalls remain separate review gates.
            symbol = args[1]
            blocked = {'loadlibrarya', 'loadlibraryw', 'loadlibraryexa', 'loadlibraryexw',
                       'loadpackagedlibrary', 'getprocaddress', 'ldrloaddll', 'ldrgetprocedureaddress',
                       'setdlldirectorya', 'setdlldirectoryw', 'adddlldirectory', 'removedlldirectory',
                       'setdefaultdlldirectories'}
            if connection_policy is not None:
                blocked |= {'createprocessa','createprocessw','createprocessasuserw','createprocesswithtokenw',
                    'winexec','shellexecutea','shellexecutew','system','_wsystem',
                    'connect','wsaconnect','send','sendto','wsasend','wsasendto'}
            if type(symbol) is not str or symbol.lower() in blocked:
                raise GuardRefusal('open','file_boundary','file',source='audit')
        elif event in {'os.putenv', 'os.unsetenv'} and product_policy is not None:
            raise GuardRefusal('open','file_boundary','file',source='audit')
        elif event=='os.add_dll_directory' and product_policy is not None:
            if not product_policy.allows_dll_directory(args[0]):
                raise GuardRefusal('open','directory_boundary','directory',source='audit')
    sys.addaudithook(audit)
    if real:
        mask_openai_availability()


def failure_kind(error, torch=None):
    # Check the actual class without consulting an exception's __class__ property.
    cls = type(error)
    if torch is not None and issubclass(cls, torch.cuda.OutOfMemoryError):
        return "cuda_oom"
    return "dependency" if issubclass(cls, (ImportError, OSError)) else "load_exception"


def write_report(paths, name, report, code):
    report["python_exit"] = code
    report["run_id"] = name.removesuffix(".json")
    target = paths.inside(paths.logs / name)
    pending = paths.inside(paths.logs / (name + ".pending"))
    created = False
    try:
        with pending.open("x", encoding="utf-8") as file:
            created = True
            json.dump(report, file)
        os.replace(pending, target)
    except BaseException:
        # Only remove this attempt's own pending file. Serialization/open/replace
        # failure must leave the previous witness intact and permit fallback.
        if created:
            try:
                paths.inside(pending).unlink()
            except BaseException:
                pass
        raise
    return code


def publish_safely(build, fallback, publish, code):
    """構築からpublicationまでを保護。帰還値は公開を試みたrecordの種類。"""
    try:
        publish(build(), code)
        return "primary"
    except BaseException:
        pass
    try:
        publish(fallback(), 1 if code == 0 else code)
        return "fallback"
    except BaseException:
        return "unavailable"  # Neither report is success/physical-return evidence.


def diagnose_load(plan, paths, measurements, make_loader, publish, *, offline_files=6):
    """子の診断経路を合成APIでも検証。cleanup前の原因を同じrunへ保持する。"""
    from app.smoke.stage_b import LoadProgress, load_only
    from app.smoke.stage_b_diagnostics import DIAGNOSTICS_VERSION, FailureDiagnostics, best_effort, unavailable_diagnostic
    progress = LoadProgress()
    diagnostics = FailureDiagnostics()
    measurements.diagnostics = diagnostics
    measurements.binder_cleanup_failed = False
    resources = SimpleNamespace(loader=None, native_scope=None, gpu=None, diagnostics=diagnostics)
    report = dict(status="running", watermark="disabled", silentcipher_checkpoint_loaded=False,
                  real_model_load=False if plan.backend == "fake" else "UNKNOWN",
                  synthetic=plan.synthetic, offline_files=offline_files, failure_kind=None,
                  measurements_valid=True, scope_cleanup_status="not_started")
    construction_unavailable = False

    def remember(error):
        if report["failure_kind"] is not None:
            return
        report["status"] = "failed"
        # Classification precedes all optional diagnostic property reads.
        if issubclass(type(error), SystemExit):
            report["failure_kind"] = "python_exit"
            try:
                code = error.code
            except BaseException:
                code = None
            report["python_exit"] = code if type(code) is int and 0 < code < 256 else 2
        elif issubclass(type(error), Exception):
            report["failure_kind"] = failure_kind(error, measurements.torch)
        else:
            report["failure_kind"] = "UNKNOWN"
        best_effort(diagnostics.remember, error)
        checkpoint()  # 元原因をcleanup開始前に同じrunへ保存する。

    def build_report():
        if construction_unavailable:
            raise ValueError("report observation unavailable")
        return dict(report, **asdict(progress), measurements_valid=measurements.valid,
            failure_diagnostics=diagnostics.report(),
            report_status=dict(record="primary", operation_status=report["status"]))

    def fallback_report():
        # Only owned workflow facts and fixed enums/scalars. Do not inspect any
        # exception, retry a property, or invoke asdict/diagnostics.report here.
        return dict(report, status="failed", failure_kind=report["failure_kind"] or "diagnostic_failure",
            attempted=progress.attempted.copy(), loaded=progress.loaded.copy(), failure_stage=progress.failure_stage,
            cleanup_required=progress.cleanup_required.copy(), cleanup_attempted=progress.cleanup_attempted.copy(),
            closed=progress.closed.copy(), cleanup_failed=progress.cleanup_failed.copy(), cleanup_status=progress.cleanup_status,
            measurements_valid=False, failure_diagnostics=dict(version=DIAGNOSTICS_VERSION, primary=unavailable_diagnostic(), cleanup=[]),
            report_status=dict(record="fallback", operation_status=report["status"]))

    def checkpoint():
        publish_safely(build_report, fallback_report, publish, None)

    diagnostics.on_failure, diagnostics.on_progress = remember, checkpoint
    try:
        make_loader(resources)
        best_effort(diagnostics.enter, "load_validation")
        load_only(plan, resources.loader, _child_paths=paths, observe=measurements, progress=progress,
                  on_failure=remember, on_progress=checkpoint, diagnostics=diagnostics)
        report["real_model_load"] = plan.backend == "real"
        report["status"] = "ok"
    except BaseException as error:
        if progress.cleanup_failed and report["failure_kind"] is None:
            report.update(status="failed", failure_kind="cleanup_failure")
        else:
            remember(error)
        best_effort(measurements, "failure")
    finally:
        report["scope_cleanup_status"] = "pending"
        checkpoint()
        failed = measurements.binder_cleanup_failed
        for boundary, scope in (("native_scope_cleanup", resources.native_scope), ("gpu_cleanup", resources.gpu)):
            if scope is not None:
                try:
                    scope.close()
                except BaseException as error:
                    failed = True
                    best_effort(diagnostics.cleanup_failure, boundary, error)
                    checkpoint()
        report["scope_cleanup_status"] = "failed" if failed else "complete"
        if failed:
            report.update(status="failed", failure_kind=report["failure_kind"] or "cleanup_failure")
    try:
        if not measurements.valid:
            report.update(status="failed", failure_kind=report["failure_kind"] or "measurement_failure")
    except BaseException:
        construction_unavailable = True
    code = report.get("python_exit", 0 if report["status"] == "ok" else 1)
    publication = publish_safely(build_report, fallback_report, publish, code)
    return 1 if code == 0 and publication != "primary" else code


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        return 2
    # This fixed repository source path is the only additional Python search path.
    repo = Path(__file__).absolute().parents[2]
    sys.path.insert(0, str(repo))
    from app.smoke.stage_b import FakeLoader, LoadPlan, real_loader
    config, result_name, scenario = sys.argv[1:]
    if re.fullmatch(r"[0-9a-f]{32}\.json", result_name) is None or scenario not in {
            "success", "failure", "hang", "abnormal", "exit2", "native_exception"}:
        return 2
    # Establish a safe report destination independently of mutable plan fields.
    # A refusal before this admission has no Python witness: parent uses UNKNOWN.
    paths = child_paths(Path(config).parent)
    if Path(config).name not in {"stage-b-real-plan.json", "stage-b-plan.json"} or Path.cwd() != paths.cwd:
        return 2
    from app.smoke.stage_b_diagnostics import DIAGNOSTICS_VERSION, FailureDiagnostics
    preflight_diagnostics = FailureDiagnostics()
    preflight_diagnostics.enter("preflight")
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
        preflight_diagnostics.enter("offline_resolution", "huggingface_hub")
        from huggingface_hub import try_to_load_from_cache
        offline_files = 0
        for asset in catalogue(plan.synthetic):
            expected_file = hub(paths) / asset.relative
            for revision in (asset.revision, "main"):
                found = try_to_load_from_cache(asset.repo, asset.filename, cache_dir=str(hub(paths)), revision=revision)
                if not isinstance(found, str) or Path(found) != expected_file:
                    raise ValueError("offline resolution refused")
            offline_files += 1
    except Exception as error:
        preflight_diagnostics.remember(error)
        from app.smoke.stage_b_diagnostics import unavailable_diagnostic
        def refusal(diagnostic, record):
            return dict(status="refused", failure_kind="preflight_refused", watermark="disabled",
                silentcipher_checkpoint_loaded=False, real_model_load=False, failure_diagnostics=diagnostic,
                report_status=dict(record=record, operation_status="refused"))
        publish_safely(lambda: refusal(preflight_diagnostics.report(), "primary"),
            lambda: refusal(dict(version=DIAGNOSTICS_VERSION, primary=unavailable_diagnostic(), cleanup=[]), "fallback"),
            lambda report, code: write_report(paths, result_name, report, code), 2)
        return 2
    from app.smoke.stage_b_measurements import Measurements, NvmlReader
    measurements = Measurements(device=plan.device, mode=plan.backend,
        journal=paths.inside(paths.logs / (result_name + ".metrics.jsonl")), dtype=plan.dtype)
    def make_loader(resources):
        if plan.backend == "real":
            try:
                resources.gpu = NvmlReader(plan.nvml, int(plan.device.split(":")[1]))
                measurements.gpu = resources.gpu
            except Exception:
                pass  # Missing NVML observations remain UNKNOWN, never inferred.
            resources.loader, resources.native_scope = real_loader(plan, paths=paths, measurements=measurements)
        else:
            measurements("before_cuda_init")
            measurements("after_cuda_init")
            resources.loader = FakeLoader(scenario, observe=measurements)
    return diagnose_load(plan, paths, measurements, make_loader,
                         lambda report, code: write_report(paths, result_name, report, code), offline_files=offline_files)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit(2) from None
