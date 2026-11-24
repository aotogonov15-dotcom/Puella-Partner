from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from threading import Barrier, Event
from time import monotonic
from types import SimpleNamespace

import pytest

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from app.s11 import gate
from app.s11.output_recovery_ledger import OutputRecoveryLedger


SCOPE = "a" * 64
DEADLINE = 1200.0


@pytest.fixture
def trial(tmp_path):
    (tmp_path / "evidence").mkdir()
    clock = SimpleNamespace(now=100.0)

    def make():
        return OutputRecoveryLedger(tmp_path, SCOPE, clock=lambda: clock.now)

    supervisor = make()
    assert supervisor.begin_launch(1, deadline=DEADLINE) == DEADLINE
    gui = make()
    assert gui.admit_gui(deadline=DEADLINE) == DEADLINE
    return SimpleNamespace(root=tmp_path, directory=tmp_path / "evidence" / "ledger",
        clock=clock, make=make, supervisor=supervisor, gui=gui)


def _start(trial, clip):
    lane = f"{clip:064x}"
    native = trial.make()
    trial.gui.reserve("native", clip, lane_sha256=lane)
    native.observe(1, deadline=DEADLINE, next_clip=clip, lane_sha256=lane)
    native.check_live(deadline=DEADLINE)
    trial.gui.reserve("post", clip)
    return native


def _finish_clip(trial, native, clip, *, frame=None, playback=None):
    frame = f"{clip:064x}" if frame is None else frame
    playback = f"{clip:032x}" if playback is None else playback
    trial.gui.reserve("generate", clip, frame_sha256=frame)
    native.verify_generation(clip, frame_sha256=frame)
    native.check_live(deadline=DEADLINE)
    trial.gui.reserve("play", clip, playback_id=playback, wav_sha256="f" * 64)


def test_one_full_pilot_across_separate_gui_and_native_processes(tmp_path):
    root = Path(__file__).resolve().parents[1]
    (tmp_path / "evidence").mkdir()
    config = str(tmp_path), SCOPE, str(monotonic() + 60)
    supervisor = OutputRecoveryLedger(*config[:2])
    supervisor.begin_launch(1, deadline=float(config[2]))
    supervisor.check()
    native_code = """
import sys
from app.s11.output_recovery_ledger import OutputRecoveryLedger
root, scope, deadline, clip = sys.argv[1:]
ledger = OutputRecoveryLedger(root, scope)
clip, deadline = int(clip), float(deadline)
ledger.observe(1, deadline=deadline, next_clip=clip, lane_sha256=f'{clip:064x}')
print('ready', flush=True)
assert sys.stdin.readline().strip() == 'generate'
ledger.verify_generation(clip, frame_sha256=f'{clip:064x}')
"""
    gui_code = """
import subprocess
import sys
from app.s11.output_recovery_ledger import OutputRecoveryLedger
root, scope, deadline, native_code = sys.argv[1:]
gui = OutputRecoveryLedger(root, scope)
gui.admit_gui(deadline=float(deadline))
for clip in (1, 3):
    if clip == 3:
        gui.reserve('post', 2)
    gui.reserve('native', clip, lane_sha256=f'{clip:064x}')
    with subprocess.Popen(
        [sys.executable, '-B', '-c', native_code, root, scope, deadline, str(clip)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as native:
        assert native.stdout.readline().strip() == 'ready'
        gui.reserve('post', clip)
        gui.reserve('generate', clip, frame_sha256=f'{clip:064x}')
        native.communicate('generate\\n', timeout=10)
        assert native.returncode == 0
    gui.reserve('play', clip, playback_id=f'{clip:032x}', wav_sha256='f' * 64)
gui.finish_launch()
"""
    result = subprocess.run([sys.executable, "-B", "-c", gui_code, *config, native_code],
        cwd=root, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    supervisor.verify_finished(1)
    assert supervisor.counts() == dict(gui_launches=1, mock_posts=3, native_launches=2,
        synth_attempts=2, playback_attempts=2)
    with pytest.raises(TtsWorkerError):
        OutputRecoveryLedger(*config[:2]).begin_launch(1, deadline=float(config[2]))


@pytest.mark.parametrize("kind", ["native", "generate", "play"])
def test_disconnected_turn_has_no_audio_budget_and_wrong_action_stops_trial(trial, kind):
    _finish_clip(trial, _start(trial, 1), 1)
    trial.gui.reserve("post", 2)
    with pytest.raises(TtsWorkerError, match="s48_ledger_sequence"):
        trial.gui.reserve(kind, 2)
    with pytest.raises(TtsWorkerError, match="s48_ledger_closed"):
        trial.gui.reserve("native", 3, lane_sha256="3" * 64)
    assert trial.supervisor.counts() == dict(gui_launches=1, mock_posts=2, native_launches=1,
        synth_attempts=1, playback_attempts=1)


def test_mismatched_or_replayed_child_admission_and_generation(trial):
    trial.gui.reserve("native", 1, lane_sha256="1" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_witness"):
        trial.make().observe(1, deadline=DEADLINE, next_clip=1, lane_sha256="2" * 64)
    native = trial.make()
    native.observe(1, deadline=DEADLINE, next_clip=1, lane_sha256="1" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_sequence"):
        trial.make().observe(1, deadline=DEADLINE, next_clip=1, lane_sha256="1" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_role"):
        native.reserve("post", 1)
    with pytest.raises(TtsWorkerError, match="s48_ledger_role"):
        trial.make().verify_generation(1, frame_sha256="3" * 64)
    trial.gui.reserve("post", 1)
    trial.gui.reserve("generate", 1, frame_sha256="3" * 64)
    native.verify_generation(1, frame_sha256="3" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_sequence"):
        native.verify_generation(1, frame_sha256="3" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_stopped"):
        trial.gui.reserve("play", 1, playback_id="1" * 32, wav_sha256="f" * 64)
    assert trial.supervisor.counts()["synth_attempts"] == 1
    assert trial.supervisor.counts()["playback_attempts"] == 0


def test_wrong_native_generation_witness_stops_further_actions(trial):
    native = _start(trial, 1)
    trial.gui.reserve("generate", 1, frame_sha256="a" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_witness"):
        native.verify_generation(1, frame_sha256="b" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_closed"):
        native.verify_generation(1, frame_sha256="a" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_stopped"):
        trial.gui.check()
    assert trial.supervisor.counts()["synth_attempts"] == 1


@pytest.mark.parametrize("whose", ["frame", "playback"])
def test_voice_identities_cannot_be_reused_for_reconnected_turn(trial, whose):
    _finish_clip(trial, _start(trial, 1), 1)
    trial.gui.reserve("post", 2)
    native = _start(trial, 3)
    kwargs = {"frame": f"{1:064x}"} if whose == "frame" else {"playback": f"{1:032x}"}
    with pytest.raises(TtsWorkerError, match="s48_ledger_witness"):
        _finish_clip(trial, native, 3, **kwargs)
    assert trial.supervisor.counts()["playback_attempts"] == 1


def test_two_gui_contenders_cannot_share_the_launch(tmp_path):
    (tmp_path / "evidence").mkdir()

    def make():
        return OutputRecoveryLedger(tmp_path, SCOPE, clock=lambda: 100.0)

    make().begin_launch(1, deadline=DEADLINE)
    barrier = Barrier(2)

    def admit():
        gui = make()
        barrier.wait(timeout=5)
        try:
            gui.admit_gui(deadline=DEADLINE)
        except TtsWorkerError:
            return None
        return gui

    with ThreadPoolExecutor(2) as pool:
        owners = [gui for gui in pool.map(lambda _: admit(), range(2)) if gui is not None]
    assert len(owners) == 1
    owners[0].reserve("native", 1, lane_sha256="1" * 64)


def test_gui_can_check_during_durable_native_write(trial, monkeypatch):
    trial.gui.reserve("native", 1, lane_sha256="1" * 64)
    pending, publish = Event(), Event()
    write = gate.write_once

    def delayed(path, value):
        write(path, value)
        if value.get("kind") == "native-admit":
            pending.set()
            assert publish.wait(5)

    monkeypatch.setattr(gate, "write_once", delayed)
    native = trial.make()
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(native.observe, 1, deadline=DEADLINE, next_clip=1, lane_sha256="1" * 64)
        assert pending.wait(5)
        trial.gui.check()
        publish.set()
        task.result(timeout=5)
    trial.gui.reserve("post", 1)


def test_stop_during_native_publication_denies_the_child(trial, monkeypatch):
    trial.gui.reserve("native", 1, lane_sha256="1" * 64)
    write = gate.write_once

    def stop(path, value):
        write(path, value)
        if value.get("kind") == "native-admit":
            trial.supervisor.fail()

    monkeypatch.setattr(gate, "write_once", stop)
    native = trial.make()
    with pytest.raises(TtsWorkerError, match="s48_ledger_stopped"):
        native.observe(1, deadline=DEADLINE, next_clip=1, lane_sha256="1" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_stopped"):
        trial.gui.check()
    assert trial.supervisor.counts()["native_launches"] == 1


def test_deadline_elapsed_when_reservation_is_written_still_spends_attempt(trial, monkeypatch):
    trial.gui.reserve("native", 1, lane_sha256="1" * 64)
    trial.make().observe(1, deadline=DEADLINE, next_clip=1, lane_sha256="1" * 64)
    write = gate.write_once

    def expire(path, value):
        write(path, value)
        if value.get("kind") == "post":
            trial.clock.now = DEADLINE

    monkeypatch.setattr(gate, "write_once", expire)
    with pytest.raises(TtsWorkerError, match="s48_ledger_deadline"):
        trial.gui.reserve("post", 1)
    assert trial.supervisor.counts()["mock_posts"] == 1
    with pytest.raises(TtsWorkerError, match="s48_ledger_stopped"):
        trial.supervisor.verify_finished(1)


def test_cleanup_evidence_is_allowed_after_the_action_deadline(trial):
    _finish_clip(trial, _start(trial, 1), 1)
    trial.gui.reserve("post", 2)
    _finish_clip(trial, _start(trial, 3), 3)
    trial.clock.now = DEADLINE + 10
    trial.gui.finish_launch()
    trial.supervisor.verify_finished(1)


def test_uncommitted_native_admission_consumes_slot_and_counts_are_unknown(trial):
    trial.gui.reserve("native", 1, lane_sha256="1" * 64)
    (trial.directory / "native-admit-1").mkdir()
    with pytest.raises(TtsWorkerError, match="s48_ledger_sequence"):
        trial.make().observe(1, deadline=DEADLINE, next_clip=1, lane_sha256="1" * 64)
    with pytest.raises(TtsWorkerError, match="s48_ledger_record"):
        trial.supervisor.counts()
    with pytest.raises(TtsWorkerError, match="s48_ledger_sequence"):
        trial.gui.reserve("post", 1)


def test_replaced_latest_gui_record_is_detected_against_memory(trial):
    trial.gui.reserve("native", 1, lane_sha256="1" * 64)
    path = trial.directory / "native-1" / "record.json"
    record = gate.decode(path.read_bytes())
    record["witness"]["lane_sha256"] = "e" * 64
    path.write_bytes(canonical(record) + b"\n")
    with pytest.raises(TtsWorkerError, match="s48_ledger_record"):
        trial.gui.check()
    with pytest.raises(TtsWorkerError, match="s48_ledger_stopped"):
        trial.make().observe(1, deadline=DEADLINE, next_clip=1, lane_sha256="e" * 64)
