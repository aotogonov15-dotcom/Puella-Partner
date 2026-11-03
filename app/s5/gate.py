"""An explicit trusted-operator handoff; no CLI/env/file can open this gate.

The operator must receive separate user approval before entering approved_run.
This is a local workflow boundary, not a cryptographic authorization service.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
import re
import shutil
import subprocess
from threading import Lock

from app.llm.responses import LLMFailure
from app.s4.plan import TrialPlan

PLAN_SHA256 = "6b05ed0cb9761268cfd6d8fbfffc19115f8d93391fd95fa29f5dd4e8eb8bcdef"
_state_lock = Lock()
_active = None
_spent = False


@dataclass(frozen=True)
class ApprovedRun:
    execution_sha: str
    plan_sha256: str
    sandbox: str
    approved_on: date
    project_and_key_confirmed: bool
    price_and_model_confirmed: bool
    token_estimate_accepted: bool


def repository_state():
    root = Path(__file__).resolve().parents[2]
    git = shutil.which("git")
    if git is None:
        raise LLMFailure("not_authorized")
    # Do not pass inherited credential/proxy environment to the Git subprocess.
    environment = {"SYSTEMROOT": "C:/Windows", "PATH": "C:/Windows/System32",
                   "GIT_OPTIONAL_LOCKS": "0"}
    def read(*args):
        result = subprocess.run([git, "-C", str(root), *args], env=environment,
                                capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            raise LLMFailure("not_authorized")
        return result.stdout.strip()
    return read("rev-parse", "HEAD"), not bool(read("status", "--porcelain=v1", "--untracked-files=all"))


def validate_approval(record, *, state_reader=repository_state, today=None):
    current = date.today() if today is None else today
    plan = TrialPlan()
    plan.validate(current)
    if (type(record) is not ApprovedRun or type(current) is not date
            or type(record.execution_sha) is not str
            or re.fullmatch("[0-9a-f]{40}", record.execution_sha) is None
            or record.plan_sha256 != PLAN_SHA256 or plan.fingerprint != PLAN_SHA256
            or type(record.approved_on) is not date or record.approved_on != current
            or record.project_and_key_confirmed is not True
            or record.price_and_model_confirmed is not True
            or record.token_estimate_accepted is not True
            or type(record.sandbox) is not str):
        raise LLMFailure("not_authorized")
    target = Path(record.sandbox)
    # Exact, fresh absolute target. Reparse/symlink ancestors must not redirect it.
    if (not target.is_absolute() or str(target) != record.sandbox or target.exists()
            or not target.parent.is_dir() or target.resolve() != target):
        raise LLMFailure("not_authorized")
    for ancestor in (target.parent, *target.parents):
        info = ancestor.stat()
        if ancestor.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
            raise LLMFailure("not_authorized")
    try:
        commit, clean = state_reader()
    except Exception:
        raise LLMFailure("not_authorized") from None
    if commit != record.execution_sha or clean is not True:
        raise LLMFailure("not_authorized")
    return record


class _Session:
    def __init__(self, record, *, live, state_reader=repository_state):
        self.record, self.live, self.state_reader = record, live, state_reader
        self.started = False
        self.closed = False
        self._lock = Lock()

    def start(self):
        with self._lock:
            if self.started or self.closed:
                raise LLMFailure("not_authorized")
            validate_approval(self.record, state_reader=self.state_reader)
            self.started = True

    def require(self):
        if not self.started or self.closed or date.today() != self.record.approved_on:
            raise LLMFailure("not_authorized")

    def close(self):
        self.closed = True


@contextmanager
def approved_run(record):
    """Gate activation: call ONLY after explicit approval of this exact record.

    Never called by the normal CLI or during this preparation Task.
    One invocation per process; a failed/uncertain attempt is not refundable.
    """
    global _active, _spent
    validate_approval(record)
    with _state_lock:
        if _active is not None or _spent:
            raise LLMFailure("not_authorized")
        _spent = True
        session = _Session(record, live=True)
        _active = session
    try:
        yield
    finally:
        session.close()
        with _state_lock:
            _active = None


def current_session():
    with _state_lock:
        session = _active
    if session is None or not session.live:
        raise LLMFailure("not_authorized")
    return session
