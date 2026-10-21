"""User-operated, hidden local input only. No project/key argument or real action."""

import getpass
from pathlib import Path
import sys
import warnings

from app.smoke.local_identity_candidate import (
    CandidateError, LocalIdentityCandidate, candidate_path, read_candidate, write_candidate,
)


REPO_ROOT = Path(__file__).resolve().parents[1]


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    # A parser error must not echo an accidentally supplied ID/key argument.
    if args not in (["create"], ["check"]):
        print("Usage: python -B -m scripts.live_trial_identity_candidate {create|check}", file=sys.stderr)
        return 2
    try:
        if args == ["create"]:
            path = candidate_path(REPO_ROOT)
            if path.exists() or not sys.stdin.isatty():
                raise CandidateError()
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                project = getpass.getpass("Project ID (hidden local input; never enter an API key): ")
            write_candidate(REPO_ROOT, LocalIdentityCandidate(project))
        else:
            read_candidate(REPO_ROOT)
        print("Candidate present; syntax/conditions valid; UNAPPROVED; no authorization issued.")
        return 0
    except (Exception, KeyboardInterrupt):
        # Never print input, repr, traceback, exception chain or file contents.
        print("Candidate operation refused or incomplete; no authorization issued. No automatic repair.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
