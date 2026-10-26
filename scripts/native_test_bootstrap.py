"""必ず -I -S で起動し、guard成立後だけ検証対象をimportする。"""

import os
from pathlib import Path
import sys

# -I removes the script directory as well; this one reviewed stdlib-only module
# is loaded explicitly before any third-party or application code.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_test_guard import NativeTestGuard


def numeric_error(value):
    return value if type(value) is int else None


def fixture_write_probe(root):
    """One fresh synthetic write/readback, with body-free failure diagnostics."""
    phase='mkdir'
    try:
        directory=root/'preflight-write'
        directory.mkdir(mode=0o700)  # Same private mode as pytest's basetemp.
        phase='child-mkdir'
        directory=directory/'child'
        directory.mkdir(mode=0o700)
        phase='write'
        target=directory/'probe.bin'
        with target.open('xb') as file:
            if file.write(b'synthetic')!=9:raise OSError('incomplete synthetic write')
        phase='readback'
        if target.read_bytes()!=b'synthetic':raise OSError('synthetic readback mismatch')
    except OSError as error:
        return dict(probe='fixture-writable',status='FAILED',phase=phase,
                    errno=numeric_error(error.errno),winerror=numeric_error(getattr(error,'winerror',None)))
    return dict(probe='fixture-writable',status='OK')


def main():
    if not sys.flags.isolated or not sys.flags.no_site:
        raise RuntimeError("-I -S required")
    guard = NativeTestGuard(sys.argv[1])
    if os.environ.get("PUELLA_NATIVE_TEST_ROOT") != str(guard.root):
        raise RuntimeError("isolated environment required")
    guard.install()
    mode, arguments = sys.argv[2], sys.argv[3:]
    if mode != "exec":
        sys.stdout = (guard.root / ("process-%s.log" % os.getpid())).open("x", encoding="utf-8", buffering=1)
        sys.stderr = sys.stdout
    code = 0
    try:
        if mode == "probe":
            import ctypes
            if arguments == ["clean"]:
                assert "pytest" not in sys.modules and "app" not in sys.modules
            elif arguments == ["fixture-writable"]:
                import json
                result=fixture_write_probe(guard.fixture_root)
                print(json.dumps(result),flush=True)
                code=0 if result['status']=='OK' else 1
            elif arguments in (["credential"], ["network"], ["sdk"]):
                try:
                    if arguments == ["credential"]:
                        sys.audit("winreg.OpenKey", 0, "synthetic-only", 1, 0)
                    elif arguments == ["network"]:
                        sys.audit("socket.connect", None, ("synthetic.invalid", 443))
                    else:
                        guard.prepare_offline()
                        import openai
                        openai.OpenAI(api_key="dummy-offline-only")
                except RuntimeError:
                    pass  # A caught violation must still exit 86.
            elif arguments == ["sid"]:
                try:
                    ctypes.WinDLL("advapi32.dll").OpenProcessToken
                except RuntimeError:
                    pass  # Must still produce exit 86.
            elif arguments == ["acl"]:
                try:
                    ctypes.WinDLL("advapi32.dll").GetNamedSecurityInfoW
                except RuntimeError:
                    pass
            elif arguments[0] in {"symbol", "ordinal"}:
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                borrowed = ctypes.WinDLL("synthetic-borrowed-handle", handle=kernel._handle)
                try:
                    borrowed[7 if arguments[0] == "ordinal" else arguments[1]]
                except RuntimeError:
                    pass
            elif arguments == ["raw-library"]:
                import _ctypes
                try:
                    _ctypes.LoadLibrary("advapi32.dll")
                except RuntimeError:
                    pass
            elif arguments == ["warm-native-cache"]:
                from app.smoke.stage_b_process import DiagnosticJob
                job=DiagnosticJob()
                assert job.physical_return(None)
                job.close()
                assert not hasattr(job.kernel,'raw')
                try: job.kernel.CreateProcessW
                except RuntimeError: pass
            elif arguments == ["changed-native-environment"]:
                guard.prepare_offline()
                import time
                from PySide6.QtWidgets import QApplication
                from app.services.tts_service import TtsService,TtsFakeWorkerLaunch
                os.environ['TEMP']=str(guard.fixture_root)
                app=QApplication([])
                service=TtsService(**TtsFakeWorkerLaunch.native_contract_tests().tts_options(),output_dir=guard.fixture_root/'out')
                service.generate('synthetic',no_ref=True)
                deadline=time.monotonic()+12
                # Allocation can precede CreateProcess on the creating thread.
                # Wait for the intended refusal, not merely allocation: closing
                # early could cancel the child before the negative boundary.
                while not guard.violations and time.monotonic()<deadline:
                    app.processEvents();time.sleep(.005)
                service.shutdown()
                while not service.is_quiescent() and time.monotonic()<deadline:
                    app.processEvents();time.sleep(.005)
                resources=service._process.resources
                import traceback
                failure=getattr(resources,'_primary_exception',None)
                assert service.is_quiescent() and guard.violations==['unguarded-native-fake'], (
                    service.is_quiescent(),guard.violations,
                    getattr(resources,'_primary',None),
                    type(failure).__name__,
                    [(Path(f.filename).name,f.lineno,f.name) for f in traceback.extract_tb(failure.__traceback__)]
                    if failure is not None else [],
                    {name:{key:numeric_error(getattr(pipe,key,None)) for key in ('server_error','client_error')}
                     for name,pipe in resources.pipes.items()})
            elif arguments[:1] == ["protected-read"]:
                repo = Path(__file__).resolve().parents[1]
                targets = {"cache": repo / "%SystemDrive%/ProgramData/Microsoft/Windows/Caches/cversions.2.db",
                           "output": repo / "outputs/live-trial-local/identity-candidate.json",
                           "gui": Path("C:/onseiAi/PuellaPartner-NormalGui-20261023-01/settings.ini"),
                           "preserved-gui": Path("C:/onseiAi/PuellaPartner-LegacyGui-Recovery-20261024-22988/task-report.md")}
                try:
                    sys.audit("open", str(targets[arguments[1]]), "r", os.O_RDONLY)
                except RuntimeError:
                    pass  # audit only: no actual file open or content read
            elif arguments == ["child"]:
                import subprocess
                child = subprocess.run([sys.executable, "-B", "-c",
                    "import ctypes;\ntry: ctypes.WinDLL('advapi32.dll').GetTokenInformation\nexcept RuntimeError: pass"],
                    capture_output=True, timeout=15)
                assert child.returncode == 86, child.stderr
            elif arguments == ["unguarded-child"]:
                import subprocess
                try:
                    subprocess.run([sys.executable, "-c", "raise SystemExit(0)"], env={})
                except RuntimeError:
                    pass
            elif arguments == ["raw-child"]:
                import _winapi
                try:
                    _winapi.CreateProcess(None, "synthetic-unapproved-command", None, None, 0, 0, None, None, None)
                except RuntimeError:
                    pass
            else:
                raise ValueError("unknown probe")
        elif (mode == "exec" and len(arguments) == 3
              and arguments[0] in {
                  str(guard.bootstrap.parents[1] / "tests/candidate_environment_probe.py"),
                  str(guard.bootstrap.parents[1] / "tests/tts_cold_custody_probe.py"),
                  str(guard.bootstrap.parents[1] / "tests/tts_launch_boundary_probe.py")}):
            # Fixed probes must observe the FIRST dependency import.
            # Keep the already-installed native/credential/network guard; only
            # skip prepare_offline(), whose own imports would mask PATH changes.
            import runpy
            sys.argv = arguments
            runpy.run_path(arguments[0], run_name="__main__")
        else:
            guard.prepare_offline()
            if mode == "pytest":
                import pytest
                code = pytest.main(arguments, plugins=[guard])
            elif mode == "exec":
                import runpy
                if arguments[0] == "-c":
                    sys.argv = ["-c", *arguments[2:]]
                    exec(compile(arguments[1], "<guarded-child>", "exec"), {"__name__": "__main__"})
                elif arguments[0] == "-m":
                    sys.argv = arguments[1:]
                    runpy.run_module(arguments[1], run_name="__main__", alter_sys=True)
                else:
                    sys.argv = arguments
                    runpy.run_path(arguments[0], run_name="__main__")
            else:
                raise ValueError("unknown mode")
    except SystemExit as result:
        code = result.code if isinstance(result.code, int) else 1
    finally:
        guard.record("finished", violations=len(guard.violations))
    return 86 if guard.violations else code


if __name__ == "__main__":
    raise SystemExit(main())
