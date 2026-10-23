"""既存の隔離Python子の中でpathだけを供給する。認可/owner/試行markerは既存のまま。"""

import os
from pathlib import Path
import runpy
import sys


def launcher_environment():
    from app.smoke.windows_user_paths import windows_user_directories
    home, local = windows_user_directories()
    return dict(SystemRoot=r"C:\Windows", WINDIR=r"C:\Windows", PATH=r"C:\Windows\System32",
                USERPROFILE=str(home), LOCALAPPDATA=str(local))


def main(arguments):
    if not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode:
        raise RuntimeError("isolated no-site no-bytecode child required")
    if len(arguments) != 1 or arguments[0] not in {"initialize", "issue", "first", "resume"}:
        raise ValueError("exact trial phase required")
    repo = Path(__file__).absolute().parents[1]
    sys.path.insert(0, str(repo))
    sys.path.append(str(repo / ".venv/Lib/site-packages"))
    from app.smoke.scoped_activation import require_scoped_operation
    # Sealed before OS observation. The original driver rechecks its own guards.
    require_scoped_operation("resume" if arguments[0] == "first" else arguments[0])
    environment = launcher_environment()
    os.environ.clear()
    os.environ.update(environment)
    driver = repo / "outputs/first-real-llm-trial-20261023-stage-c/activation-review/run_scoped_trial.py"
    sys.argv = [str(driver), *arguments]
    runpy.run_path(str(driver), run_name="__main__")
    return 0


if __name__ == "__main__":
    try:
        code = main(sys.argv[1:])
    except Exception:
        # No raw native/path/candidate/credential diagnostics leave the child.
        sys.stderr.write("Scoped trial refused; Real API Not Authorized.\n")
        code = 2
    raise SystemExit(code)
