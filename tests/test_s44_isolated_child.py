"""The pre-runtime S44 bootstrap must work with site-packages disabled."""

import os
from pathlib import Path
import subprocess
import sys

from app.normal.irodori_launch import canonical
from app.s11 import managed_reference_gate
from test_s38_reference_gui import reference_plan
from test_s44_managed_reference_once import _approval, _fixture_registration


def test_s44_child_loads_fixture_proof_without_qt_or_model_configuration(reference_plan, tmp_path):
    plan = managed_reference_gate.ManagedReferenceGuiPlan(**vars(reference_plan))
    session = managed_reference_gate.ManagedReferenceSession(plan, live=True)
    session.initialize(_approval(plan))
    session.create_layout()
    _fixture_registration(plan)
    repo = Path(__file__).resolve().parents[1]
    probe = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from app.s11 import managed_reference_gate as managed
from app.s11.entry import child_session
managed.invocation_root = lambda: Path(sys.argv[2])
managed.ManagedReferenceGuiPlan.verify_pins = lambda value: value.verify_reference()
session = child_session(sys.stdin.buffer)
assert type(session) is managed.ManagedReferenceSession
assert not any(name in sys.modules for name in ('PySide6', 'torch', 'silentcipher', 'irodori_tts'))
"""
    environment = {"SYSTEMROOT": os.environ["SYSTEMROOT"], "TEMP": str(tmp_path), "TMP": str(tmp_path)}
    result = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", probe, str(repo), plan.root],
                            input=canonical(session.proof) + b"\n", capture_output=True,
                            timeout=10, env=environment)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
