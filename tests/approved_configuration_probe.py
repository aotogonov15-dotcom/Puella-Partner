"""Approved 4096/60 candidate on Fake authority and HTTP Mock only."""
from pathlib import Path
import sys

from app.smoke.scoped_activation import APPROVED_CONFIGURATION
from bounded_live_execution_probe import run


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]), sys.argv[3], wire=APPROVED_CONFIGURATION.wire)
