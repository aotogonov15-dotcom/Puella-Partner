from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from threading import Barrier
from time import monotonic
from types import SimpleNamespace

import pytest

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from app.s11 import gate
from app.s11.s50_daily_voice_ledger import S50DailyVoiceLedger


SCOPE = "a" * 64
DEADLINE = 1200.0


@pytest.fixture
def trial(tmp_path):
    (tmp_path / "evidence").mkdir()
    clock = SimpleNamespace(now=100.0)

    def make():
        return S50DailyVoiceLedger(tmp_path, SCOPE, clock=lambda: clock.now)

    supervisor = make()
    assert supervisor.begin_launch(1, deadline=DEADLINE) == DEADLINE
    gui = make()
    assert gui.admit_gui(launch=1, deadline=DEADLINE) == DEADLINE
    return SimpleNamespace(directory=tmp_path / "evidence" / "ledger", clock=clock,
        make=make, supervisor=supervisor, gui=gui)


def _start(trial, launch, clip):
    lane = f"{clip:064x}"
    native = trial.make()
    trial.gui.reserve("native", clip, lane_sha256=lane)
    native.observe(launch, deadline=DEADLINE, next_clip=clip, lane_sha256=lane)
    return native


def _clip(trial, launch, clip):
    ident = f"{clip:064x}"
    native = _start(trial, launch, clip)
    trial.gui.reserve("prepare", clip, frame_sha256=ident)
    native.verify_preparation(clip, frame_sha256=ident)
    trial.gui.reserve("post", clip)
    trial.gui.reserve("generate", clip, frame_sha256=ident)
    native.verify_generation(clip, frame_sha256=ident)
    trial.gui.reserve("play", clip, playback_id=f"{clip:032x}", wav_sha256=ident)


def _day_one(trial):
    trial.gui.reserve("post", 1)
    _clip(trial, 1, 2)
    trial.gui.finish_launch()


def _launch_two(trial):
    trial.supervisor.verify_finished(1)
    trial.supervisor.begin_launch(2, deadline=DEADLINE)
    trial.gui = trial.make()
    trial.gui.admit_gui(launch=2, deadline=DEADLINE)


def test_two_separate_launches_and_native_processes_share_exactly_three_trials(tmp_path):
    (tmp_path / "evidence").mkdir()
    repo = Path(__file__).resolve().parents[1]
    deadline = monotonic() + 300
    supervisor = S50DailyVoiceLedger(tmp_path, SCOPE)
    native_code = """
import sys
from app.s11.s50_daily_voice_ledger import S50DailyVoiceLedger

root, scope, deadline, launch, clip = sys.argv[1:]
deadline, launch, clip = float(deadline), int(launch), int(clip)
native = S50DailyVoiceLedger(root, scope)
frame = f'{clip:064x}'
native.observe(launch, deadline=deadline, next_clip=clip, lane_sha256=frame)
print('ready', flush=True)
assert sys.stdin.readline().strip() == 'prepare'
native.verify_preparation(clip, frame_sha256=frame)
native.check_live(deadline=deadline)
print('prepared', flush=True)
assert sys.stdin.readline().strip() == 'generate'
native.verify_generation(clip, frame_sha256=frame)
"""
    gui_code = r"""
import subprocess
import sys
from app.s11.s50_daily_voice_ledger import S50DailyVoiceLedger

root, scope, deadline, launch, native_code = sys.argv[1:]
launch = int(launch)
gui = S50DailyVoiceLedger(root, scope)
gui.admit_gui(launch=launch, deadline=float(deadline))
for clip in ((1, 2) if launch == 1 else (3, 4, 5)):
    if clip in (1, 4):
        gui.reserve('post', clip)
        continue
    frame = f'{clip:064x}'
    gui.reserve('native', clip, lane_sha256=frame)
    with subprocess.Popen([sys.executable, '-B', '-c', native_code, root, scope, deadline, str(launch), str(clip)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as native:
        assert native.stdout.readline().strip() == 'ready'
        gui.reserve('prepare', clip, frame_sha256=frame)
        native.stdin.write('prepare\n')
        native.stdin.flush()
        assert native.stdout.readline().strip() == 'prepared'
        gui.reserve('post', clip)
        gui.reserve('generate', clip, frame_sha256=frame)
        native.communicate('generate\n', timeout=10)
        assert native.returncode == 0
    gui.reserve('play', clip, playback_id=f'{clip:032x}', wav_sha256=frame)
gui.finish_launch()
"""
    for launch, budget, posts in ((1, 1, 2), (2, 3, 5)):
        assert supervisor.begin_launch(launch, deadline=deadline) == deadline
        supervisor.check()
        result = subprocess.run([sys.executable, "-B", "-c", gui_code, str(tmp_path), SCOPE, str(deadline),
            str(launch), native_code], cwd=repo, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        supervisor.verify_finished(launch)
        assert supervisor.counts() == dict(gui_launches=launch, mock_posts=posts,
            native_launches=budget, reference_preparations=budget, synth_attempts=budget, playback_attempts=budget)

    for kind in ("native", "prepare", "generate", "play"):
        assert [clip for name, clip, _ in supervisor.admissions() if name == kind] == [2, 3, 5]
    with pytest.raises(TtsWorkerError):
        S50DailyVoiceLedger(tmp_path, SCOPE).begin_launch(1, deadline=deadline)


def test_second_launch_requires_same_parent_to_verify_first_completion(trial):
    _day_one(trial)
    with pytest.raises(TtsWorkerError, match="s48_ledger_role"):
        trial.make().begin_launch(2, deadline=DEADLINE)
    with pytest.raises(TtsWorkerError, match="s48_ledger_launch"):
        trial.supervisor.begin_launch(2, deadline=DEADLINE)
    assert trial.supervisor.counts()["gui_launches"] == 1
    with pytest.raises(TtsWorkerError):
        trial.gui.reserve("post", 2)


def test_rewritten_first_launch_finish_cannot_admit_second(trial):
    _day_one(trial)
    trial.supervisor.verify_finished(1)
    path = trial.directory / "finish-1" / "record.json"
    record = gate.decode(path.read_bytes())
    record["observed_at"] += 1
    path.write_bytes(canonical(record) + b"\n")
    with pytest.raises(TtsWorkerError, match="s48_ledger_record"):
        trial.supervisor.begin_launch(2, deadline=DEADLINE)


def test_second_launch_claim_is_exclusive(trial):
    _day_one(trial)
    trial.supervisor.verify_finished(1)
    trial.supervisor.begin_launch(2, deadline=DEADLINE)
    barrier = Barrier(2)

    def admit(_):
        gui = trial.make()
        barrier.wait(timeout=5)
        try:
            gui.admit_gui(launch=2, deadline=DEADLINE)
        except TtsWorkerError:
            return None
        return gui

    with ThreadPoolExecutor(2) as pool:
        owners = [gui for gui in pool.map(admit, range(2)) if gui is not None]
    assert len(owners) == 1
    owners[0].reserve("native", 3, lane_sha256="3" * 64)
    assert trial.supervisor.counts()["gui_launches"] == 2


def test_wrong_native_prepare_witness_stops_further_actions(trial):
    trial.gui.reserve("post", 1)
    native = _start(trial, 1, 2)
    trial.gui.reserve("prepare", 2, frame_sha256="a" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_witness"):
        native.verify_preparation(2, frame_sha256="b" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_closed"):
        native.verify_preparation(2, frame_sha256="a" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_stopped"):
        trial.gui.reserve("post", 2)
    assert trial.supervisor.counts()["reference_preparations"] == 1


@pytest.mark.parametrize("kind", ["native", "prepare", "generate", "play"])
def test_disconnected_turn_does_not_have_audio_budget(trial, kind):
    _day_one(trial)
    _launch_two(trial)
    _clip(trial, 2, 3)
    trial.gui.reserve("post", 4)
    with pytest.raises(TtsWorkerError, match="s48_ledger_sequence"):
        trial.gui.reserve(kind, 4)
    assert trial.supervisor.counts()["playback_attempts"] == 2


def test_new_actions_stop_at_cutoff(trial):
    _day_one(trial)
    _launch_two(trial)
    _clip(trial, 2, 3)
    trial.gui.reserve("post", 4)
    trial.clock.now = DEADLINE - 120
    with pytest.raises(TtsWorkerError, match="s48_ledger_deadline"):
        trial.gui.reserve("native", 5, lane_sha256="5" * 64)
    assert trial.supervisor.counts()["native_launches"] == 2


def test_finish_evidence_can_be_written_after_the_overall_deadline(trial):
    _day_one(trial)
    _launch_two(trial)
    _clip(trial, 2, 3)
    trial.gui.reserve("post", 4)
    _clip(trial, 2, 5)
    trial.clock.now = DEADLINE + 1
    trial.gui.finish_launch()
    trial.supervisor.verify_finished(2)
    assert trial.supervisor.counts()["playback_attempts"] == 3


def test_incomplete_prepare_claim_disallows_reuse_and_counts_unknown(trial):
    trial.gui.reserve("post", 1)
    _start(trial, 1, 2)
    (trial.directory / "prepare-2").mkdir()
    with pytest.raises(TtsWorkerError, match="s48_ledger_record"):
        trial.supervisor.counts()
    with pytest.raises(TtsWorkerError):
        trial.gui.reserve("prepare", 2, frame_sha256="a" * 64)
