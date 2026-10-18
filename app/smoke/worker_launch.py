"""import前のworker環境を構築する。実workerの起動許可は提供しない。"""

from dataclasses import dataclass
from pathlib import Path
import sys

from app.smoke.paths import IsolationError, normalized_absolute
from app.services.tts_service import TtsFakeWorkerLaunch


@dataclass(frozen=True)
class WorkerLaunch:
    python: Path
    arguments: tuple[str, ...]
    cwd: Path
    environment: dict[str, str]
    fake_worker_launch: TtsFakeWorkerLaunch | None = None

    def tts_options(self):
        return dict(tts_root=self.cwd, python_executable=self.python,
                    worker_arguments=list(self.arguments), worker_cwd=self.cwd,
                    worker_environment=self.environment,
                    fake_worker_launch=self.fake_worker_launch)


def worker_launch(paths, *, upstream=None, python=None, fake=True):
    """Real用は明示IRODORI値必須。plan作成だけで外部Pythonを実行しない。"""
    paths.validate()
    environment = paths.environment()
    bootstrap = Path(__file__).with_name("worker_bootstrap.py").resolve()
    if fake:
        executable = Path(sys.executable)
        arguments = ("-I", "-B", "-S", str(bootstrap), "--fake", str(paths.root))
    else:
        if not upstream or not python:
            raise IsolationError("explicit IRODORI_TTS_ROOT and IRODORI_TTS_PYTHON required")
        source, executable = normalized_absolute(upstream), normalized_absolute(python)
        if not (source / "irodori_tts" / "local_worker.py").is_file() or not executable.is_file():
            raise IsolationError("explicit worker source/interpreter unavailable")
        # SilentCipher 1.0.4 defaults ../Models/... relative to CWD. With
        # cwd=root/worker that lookup stays at root/Models; no upstream CWD.
        paths.inside(paths.cwd / ".." / "Models")
        environment.update(IRODORI_TTS_ROOT=str(source), IRODORI_TTS_PYTHON=str(executable))
        arguments = ("-I", "-B", str(bootstrap), "--real-disabled", str(paths.root), str(source))
    admission = TtsFakeWorkerLaunch.isolated_smoke(paths.root, environment) if fake else None
    return WorkerLaunch(executable, arguments, paths.cwd, environment, admission)
