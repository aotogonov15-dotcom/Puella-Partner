"""Run the exact modelled S50 operator in two separate Qt processes."""

import os
from pathlib import Path
import subprocess
import sys
from time import monotonic

import pytest

from app.s11 import gate
from app.s11.s50_daily_voice_ledger import S50DailyVoiceLedger
from scripts import s50_daily_voice_pilot as runner
from s50_daily_voice_operator_probe import modelled_scope
from test_s40_reference_audio import make_wav


@pytest.mark.parametrize("stop_case", ("confirmed", "early", "no_start_ack", "missing_progress", "natural_end",
                                       "record_error"))
def test_s50_processes_verify_stop_before_resuming_same_main(tmp_path, monkeypatch, stop_case):
    root = tmp_path / "pilot"
    evidence = root / "evidence"
    evidence.mkdir(parents=True)
    _, scope, digest = modelled_scope(root, make_wav(tmp_path / "test-reference.wav"))
    monkeypatch.setattr(runner, "RUN_ROOT", root)
    monkeypatch.setattr(runner, "EVIDENCE", evidence)
    monkeypatch.setattr(runner, "SCOPE_SHA256", digest)
    deadline = monotonic() + 300
    supervisor = S50DailyVoiceLedger(root, digest)
    probe = Path(__file__).with_name("s50_daily_voice_operator_probe.py")
    receipts, pids = [], []
    allowed = ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "COMPUTERNAME", "PROGRAMFILES", "PROGRAMW6432")
    environment = {name: os.environ[name] for name in allowed if name in os.environ}
    environment.update(QT_QPA_PLATFORM="offscreen", PUELLA_S50_MODELLED_ROOT=str(root),
                       PUELLA_S50_MODELLED_DEADLINE=str(deadline), PUELLA_S50_MODELLED_STOP=stop_case)
    for launch in (1, 2):
        supervisor.begin_launch(launch, deadline=deadline)
        environment["PUELLA_S50_MODELLED_LAUNCH"] = str(launch)
        process = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                  "--tb=short", str(probe)], cwd=probe.parent.parent, env=environment,
                                 capture_output=True, encoding="utf-8", errors="replace", timeout=40)
        assert process.returncode == 0, process.stdout + process.stderr
        if stop_case != "confirmed":
            assert launch == 1 and supervisor.counts() == runner.COUNTS[0]
            assert not (evidence / "gui-closed-1.json").exists()
            assert (evidence / "ledger/fault.json").is_file()
            return
        receipt = gate.decode(gate.read_bounded(evidence / f"gui-closed-{launch}.json"))
        runner._verify_store(scope, "s1-akari", receipt, receipts[0] if receipts else None)
        supervisor.verify_finished(launch)
        receipts.append(receipt)
        pids.append(gate.decode(gate.read_bounded(evidence / f"modelled-process-{launch}.json"))["pid"])

    first, second = receipts
    assert len(set(pids + [os.getpid()])) == 3
    assert first["store_id"] == second["store_id"] and first["conversation_id"] == second["conversation_id"]
    assert first["fixture_posts"] == 2 and second["fixture_posts"] == 3
    assert set(first["usage_hashes"].items()) < set(second["usage_hashes"].items())
    playbacks = first["playbacks"] + second["playbacks"]
    assert [item["terminal"] for item in playbacks] == ["cancelled", "cancelled", "completed"]
    assert len({item["generation"] for item in playbacks}) == 3
    assert supervisor.counts() == dict(gui_launches=2, mock_posts=5, native_launches=3,
        reference_preparations=3, synth_attempts=3, playback_attempts=3)
