"""未承認のローカル候補だけを保存する。認可・台帳・credential getterに接続しない。"""

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
import subprocess
import stat

from app.smoke.paths import check_path
from app.smoke.scoped_activation import APPROVED_CONFIGURATION


RELATIVE_PATH = "outputs/live-trial-local/identity-candidate.json"
SCHEMA_REVISION = "live-trial-identity-candidate-20261021-r1"
MAX_BYTES = 16_384


class CandidateError(ValueError):
    """値・パス・内部例外を表示しない、候補専用の失敗。"""

    def __init__(self):
        super().__init__("Local identity candidate unavailable or invalid; no authorization issued.")


@dataclass(frozen=True, slots=True)
class LocalIdentityCandidate:
    project_id: str = field(repr=False)

    def __post_init__(self):
        # Conservative local syntax only; no assertion of provider existence,
        # key association, entitlement or validity. Never trim/repair input.
        if (type(self.project_id) is not str
                or re.fullmatch(r"proj_[A-Za-z0-9_-]{1,128}", self.project_id) is None):
            raise CandidateError()

    def record(self):
        self.__post_init__()
        return dict(
            schema_revision=SCHEMA_REVISION,
            state="unapproved-candidate",
            project_id=self.project_id,
            agreed_configuration=asdict(APPROVED_CONFIGURATION),
            pending=dict(credential_identity="unset", credential_digest="not-collected",
                         trial_id="unset", authorization_id="not-issued", real_root="unset",
                         store_id="unset", conversation_id="unset", execution_window="unset"),
            provisional_validity=dict(state="pending-user-approval", max_hours_after_issuance=24),
        )


def _bytes(record):
    return (json.dumps(record, sort_keys=True, ensure_ascii=True, indent=2) + "\n").encode("utf-8")


def _unique_object(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise CandidateError()
        record[key] = value
    return record


def _decode(raw):
    try:
        if len(raw) > MAX_BYTES:
            raise CandidateError()
        record = json.loads(raw, object_pairs_hook=_unique_object)
        if type(record) is not dict:
            raise CandidateError()
        candidate = LocalIdentityCandidate(record.get("project_id"))
        # Exact fields, types, fixed conditions and states, and canonical bytes.
        # No missing fields/default filling, JSON bool/int coercion or extras.
        if raw != _bytes(candidate.record()):
            raise CandidateError()
        return candidate
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise CandidateError() from None


def _git(root, *args):
    # Git needs no credential or inherited application environment.
    # The scoped launcher/bootstrap deliberately removes Git from PATH. Keep
    # the same checks through the existing Windows installation, without a
    # configurable executable, inherited PATH extension or weaker fallback.
    executable = "git"
    if os.name == "nt":
        binary = Path("C:/Program Files/Git/cmd/git.exe")
        check_path(binary.parent)
        info = binary.lstat()
        # Installed Git executables can legitimately be hardlinked. The
        # private-data single-link rule still applies to every candidate/root/
        # authority artifact; here require a regular, non-reparse executable.
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise CandidateError()
        executable = str(binary)
    # Qt may prepend DLL directories to this process's PATH during import.
    # Git uses a separate fixed environment, matching the preparation guard;
    # never forward those additions or change Qt's own process environment.
    env = (dict(SystemRoot=r"C:\Windows", WINDIR=r"C:\Windows", PATH=r"C:\Windows\System32")
           if os.name == "nt" else
           {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "PATH") if key in os.environ})
    return subprocess.run([executable, "-C", str(root), *args], env=env, capture_output=True, timeout=10)


def candidate_path(repo_root):
    """Only the fixed repository-local destination, ignored by its .gitignore."""
    try:
        root = Path(repo_root).absolute()
        path = root / RELATIVE_PATH
        check_path(path)
        actual = _git(root, "rev-parse", "--show-toplevel")
        ignored = _git(root, "check-ignore", "-v", "--", RELATIVE_PATH)
        tracked = _git(root, "ls-files", "--error-unmatch", "--", RELATIVE_PATH)
        if (actual.returncode != 0 or Path(os.fsdecode(actual.stdout).strip()) != root
                or ignored.returncode != 0
                or re.fullmatch(rb"\.gitignore:[0-9]+:outputs/\t" + RELATIVE_PATH.encode() + rb"\r?\n",
                                ignored.stdout) is None
                or tracked.returncode != 1):
            raise CandidateError()
        return path
    except (OSError, ValueError, subprocess.SubprocessError):
        raise CandidateError() from None


def read_candidate(repo_root):
    try:
        path = candidate_path(repo_root)
        with path.open("rb") as file:
            return _decode(file.read(MAX_BYTES + 1))
    except (OSError, ValueError):
        raise CandidateError() from None


def write_candidate(repo_root, candidate):
    """Exclusive creation + exact readback. Failure never repairs or overwrites."""
    try:
        if type(candidate) is not LocalIdentityCandidate:
            raise CandidateError()
        raw = _bytes(candidate.record())
        path = candidate_path(repo_root)
        if path.exists():
            raise CandidateError()
        path.parent.mkdir(parents=True, exist_ok=True)
        check_path(path)
        with path.open("xb") as file:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
        if read_candidate(repo_root) != candidate:
            raise CandidateError()
    except (OSError, ValueError, TypeError):
        # Partial publication is UNKNOWN; keep it for the user. Never auto-delete,
        # overwrite, repair a ledger, issue a grant or retry a real operation.
        raise CandidateError() from None
