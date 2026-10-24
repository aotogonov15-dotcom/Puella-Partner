"""Nonexecuting pin-helper guard and observations; neither grants nor resumes a trial."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import os
from pathlib import Path
import subprocess


GIT = r"C:\Program Files\Git\cmd\git.exe"
CANDIDATE = "outputs/live-trial-local/identity-candidate.json"
GIT_READS = (
    ("rev-parse", "HEAD"),
    ("rev-parse", "--show-toplevel"),
    ("check-ignore", "-v", "--", CANDIDATE),
    ("ls-files", "--error-unmatch", "--", CANDIDATE),
)


class PreparationDenied(RuntimeError):
    def __init__(self, *, git_environment_mismatch=False):
        super().__init__("Pin preparation boundary refused.")
        # Fixed boolean only; never retain argv, paths, environment or values.
        self.git_environment_mismatch = git_environment_mismatch is True


@dataclass(frozen=True, slots=True)
class PreparationAudit:
    """Caller supplies source-fixed paths; no command, executable or env overrides."""
    repo: str
    output: str

    def __post_init__(self):
        if (type(self.repo) is not str or type(self.output) is not str
                or not Path(self.repo).is_absolute() or not Path(self.output).is_absolute()
                or os.path.abspath(self.repo) != self.repo
                or os.path.abspath(self.output) != self.output
                or not Path(self.output).is_relative_to(Path(self.repo) / "outputs")):
            raise PreparationDenied()

    @staticmethod
    def git_environment():
        return dict(SystemRoot=r"C:\Windows", WINDIR=r"C:\Windows", PATH=r"C:\Windows\System32")

    def allows_git(self, arguments):
        if type(arguments) is not tuple or len(arguments) != 4:
            return False
        executable, argv, cwd, env = arguments
        if (executable is not None and (type(executable) is not str or executable != GIT)
                or cwd is not None and (type(cwd) is not str or cwd != self.repo)
                or type(env) is not dict
                or any(type(k) is not str or type(v) is not str for k, v in env.items())
                or env != self.git_environment()):
            return False
        commands = [(GIT, "-C", self.repo, *read) for read in GIT_READS]
        # Windows CPython audits the canonical command line, often with
        # executable=None. Only these absolute-executable strings are accepted;
        # no shell parsing, PATH lookup, quoting repair or prefix matching.
        if type(argv) is str:
            return argv in {subprocess.list2cmdline(command) for command in commands}
        if type(argv) in (list, tuple) and all(type(part) is str for part in argv):
            return tuple(argv) in commands
        return False

    def __call__(self, event, args):
        if event == "subprocess.Popen":
            if not self.allows_git(args):
                raise PreparationDenied(git_environment_mismatch=(
                    type(args) is tuple and len(args) == 4
                    and type(args[3]) is dict and args[3] != self.git_environment()))
            return
        if event.startswith("winreg.") or event in {
                "socket.connect", "socket.connect_ex", "socket.getaddrinfo", "socket.sendto",
                "os.system", "os.startfile"}:
            raise PreparationDenied()
        if event == "import" and args[0].split(".")[0] in {
                "openai", "httpx", "torch", "irodori_tts", "torchaudio", "silentcipher"}:
            raise PreparationDenied()
        if event == "open":
            path, mode, flags = args
            writing = (isinstance(mode, str) and any(c in mode for c in "wax+")
                       or isinstance(flags, int) and flags & (
                           os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            if writing:
                if (not isinstance(path, (str, os.PathLike))
                        or not Path(os.path.abspath(path)).is_relative_to(Path(self.output))):
                    raise PreparationDenied()


class T0State(str, Enum):
    NOT_STARTED = "NOT_STARTED_CONFIRMED"
    STARTED = "STARTED_CONFIRMED"
    UNKNOWN = "UNKNOWN"


class PreparationPhase(str, Enum):
    GIT = "GIT_PREFLIGHT"
    DEPENDENCIES = "DEPENDENCY_IMPORTS"
    PRIVACY = "PRIVATE_DIRECTORY"
    METADATA = "TRUSTED_METADATA"
    FRESH_TRIAL = "FRESH_TRIAL"
    SOURCE = "SEALED_SOURCE"
    PROVENANCE = "INDEPENDENT_PROVENANCE"
    CHARACTER = "SYNTHETIC_CHARACTER"
    CANDIDATE = "CANDIDATE_READER"
    T0_GENERATION = "T0_GENERATION_ENTERED"
    T0_OBSERVED = "T0_OBSERVED"
    SCOPE = "SCOPE_VALIDATION"
    ARTIFACTS = "ARTIFACT_PUBLICATION"
    FINISHED = "FINISHED"


@dataclass(frozen=True, slots=True)
class PreparationWindow:
    not_before: str
    expires_at: str


class PreparationProgress:
    """Same-frame diagnostics only. Records are never loaded as approval or a pin.

    There is no implicit clock read, retry, recovery, authority or window loader.
    Missing history cannot establish what a previous process did in memory.
    """
    def __init__(self, publish):
        self._publish = publish
        self._clock_entered = False
        self._window_observed = False
        self._publication_confirmed = False
        self._seen = set()
        self.phase = None

    @property
    def t0_state(self):
        if not self._publication_confirmed:
            return T0State.UNKNOWN
        if not self._clock_entered:
            return T0State.NOT_STARTED
        return T0State.STARTED if self._window_observed else T0State.UNKNOWN

    def enter(self, phase):
        if type(phase) is not PreparationPhase or phase in self._seen:
            raise PreparationDenied()
        self._seen.add(phase)
        self.phase = phase
        self._publication_confirmed = False
        self._publish("pin-progress-" + phase.value.lower() + ".json",
                      dict(phase=phase.value, observation_only=True))
        self._publication_confirmed = True

    def capture_window(self, clock, capacity_expires_at):
        if self._clock_entered:
            raise PreparationDenied()
        # Latch UNKNOWN before either publication or the fallible clock call.
        # Even a lost pre-call diagnostic return is never permission to retry.
        self._clock_entered = True
        self.enter(PreparationPhase.T0_GENERATION)
        now = clock()
        if type(now) is not datetime or now.utcoffset() != timedelta(0):
            raise PreparationDenied()
        start = now.replace(microsecond=0)
        end = min(start + timedelta(hours=2),
                  datetime.fromisoformat(capacity_expires_at.replace("Z", "+00:00")))
        if end <= start:
            raise PreparationDenied()
        window = PreparationWindow(start.isoformat().replace("+00:00", "Z"),
                                   end.isoformat().replace("+00:00", "Z"))
        self.phase = PreparationPhase.T0_OBSERVED
        self._seen.add(self.phase)
        self._publication_confirmed = False
        self._publish("pin-progress-t0_observed.json", dict(phase=self.phase.value,
            not_before=window.not_before, expires_at=window.expires_at, observation_only=True))
        self._publication_confirmed = True
        self._window_observed = True
        return window

    def failure_facts(self, error=None):
        return dict(state="PIN_PREPARATION_STOPPED", phase=self.phase.value if self.phase else "UNKNOWN",
                    t0_state=self.t0_state.value, observation_only=True,
                    refusal=("GIT_ENVIRONMENT_MISMATCH" if type(error) is PreparationDenied
                             and error.git_environment_mismatch else
                             "BOUNDARY_REFUSED" if type(error) is PreparationDenied else "UNCLASSIFIED"),
                    no_retry=True, real_api_authorized=False)
