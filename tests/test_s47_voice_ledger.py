from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Barrier
from time import monotonic
from types import SimpleNamespace

import pytest

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from app.s11.daily_voice_ledger import DailyVoiceLedger
from app.s11 import gate


SCOPE = "a" * 64


@pytest.fixture
def group(tmp_path):
    (tmp_path / "evidence").mkdir()
    clock = SimpleNamespace(now=100.0)
    return SimpleNamespace(root=tmp_path, directory=tmp_path / "evidence" / "ledger",
        clock=clock, ledger=lambda: DailyVoiceLedger(tmp_path, SCOPE, clock=lambda: clock.now))


def _generate(ledger, clip):
    ledger.reserve("generate", clip, frame_sha256=f"{clip:064x}")


def _play(ledger, clip):
    ledger.reserve("play", clip, playback_id=f"{clip:032x}", wav_sha256="b" * 64)


def _clips(ledger, clips):
    for clip in clips:
        _generate(ledger, clip)
        _play(ledger, clip)


def _first(group):
    ledger = group.ledger()
    assert ledger.begin_launch(1, deadline=1200) == 1200
    return ledger


def test_two_gui_processes_share_a_single_ordered_budget(group):
    probe = """
import sys
from app.s11.daily_voice_ledger import DailyVoiceLedger

root, scope, launch, deadline = sys.argv[1:]
launch = int(launch)
deadline = float(deadline)
ledger = DailyVoiceLedger(root, scope)
assert ledger.begin_launch(launch, deadline=deadline if launch == 1 else None) == deadline
assert ledger.deadline == deadline
for clip in ((1, 2, 3) if launch == 1 else (4,)):
    frame = f"{clip:064x}"
    ledger.reserve("generate", clip, frame_sha256=frame)
    observer = DailyVoiceLedger(root, scope)
    assert observer.observe(launch, deadline=deadline) == deadline
    observer.verify_generation(clip, frame_sha256=frame)
    ledger.reserve("play", clip, playback_id=f"{clip:032x}", wav_sha256="b" * 64)
ledger.finish_launch()
"""
    deadline = monotonic() + 60
    observer = DailyVoiceLedger(group.root, SCOPE)
    for launch in (1, 2):
        result = subprocess.run(
            [sys.executable, "-B", "-c", probe, str(group.root), SCOPE, str(launch), str(deadline)],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, result.stderr
        observer.verify_finished(launch)
    first_finish = group.directory / "launch-1-finish.json"
    second_begin = json.loads((group.directory / "launch-2-begin.json").read_bytes())
    assert second_begin["previous_sha256"] == sha256(first_finish.read_bytes()).hexdigest()
    assert second_begin["deadline"] == deadline
    assert len(list(group.directory.glob("*.json"))) == 12
    for launch in (1, 2):
        with pytest.raises(TtsWorkerError):
            DailyVoiceLedger(group.root, SCOPE).begin_launch(launch, deadline=deadline)


def test_generation_observer_requires_matching_current_reservation(group):
    first = _first(group)
    observer = group.ledger()
    assert observer.observe(1, deadline=1200) == 1200
    with pytest.raises(TtsWorkerError, match="s47_ledger_deadline"):
        observer.observe(1, deadline=1201)
    with pytest.raises(TtsWorkerError, match="s47_ledger_launch"):
        observer.observe(2, deadline=1200)
    with pytest.raises(TtsWorkerError, match="s47_ledger_sequence"):
        observer.verify_generation(1, frame_sha256=f"{1:064x}")
    _generate(first, 1)
    with pytest.raises(TtsWorkerError, match="s47_ledger_witness"):
        observer.verify_generation(1, frame_sha256=f"{2:064x}")
    observer.verify_generation(1, frame_sha256=f"{1:064x}")
    with pytest.raises(TtsWorkerError, match="s47_ledger_launch"):
        first.verify_generation(1, frame_sha256=f"{1:064x}")
    _play(first, 1)
    with pytest.raises(TtsWorkerError, match="s47_ledger_sequence"):
        observer.verify_generation(1, frame_sha256=f"{1:064x}")


def test_worker_observer_checks_its_first_slot_is_next(group):
    first = _first(group)
    observer = group.ledger()
    assert observer.observe(1, next_clip=1) == 1200
    with pytest.raises(TtsWorkerError, match="s47_ledger_sequence"):
        observer.observe(1, next_clip=3)
    _clips(first, (1,))
    _generate(first, 2)
    with pytest.raises(TtsWorkerError, match="s47_ledger_sequence"):
        observer.observe(1, next_clip=3)
    _play(first, 2)
    assert observer.observe(1, next_clip=3) == 1200


def test_first_launch_needs_verified_closure_even_after_full_audio_budget(group):
    first = _first(group)
    _clips(first, (1, 2, 3))
    with pytest.raises(TtsWorkerError, match="s47_ledger_unfinished"):
        group.ledger().begin_launch(2)
    first.fail()
    with pytest.raises(TtsWorkerError, match="s47_ledger_closed"):
        first.finish_launch()
    with pytest.raises(TtsWorkerError, match="s47_ledger_stopped"):
        group.ledger().begin_launch(2)
    assert not (group.directory / "launch-1-finish.json").exists()


def test_attempting_early_finish_consumes_group(group):
    first = _first(group)
    _clips(first, (1,))
    with pytest.raises(TtsWorkerError, match="s47_ledger_sequence"):
        first.finish_launch()
    with pytest.raises(TtsWorkerError, match="s47_ledger_closed"):
        _generate(first, 2)
    assert (group.directory / "fault.json").is_file()


@pytest.mark.parametrize("launch", [1, 2])
def test_fifth_clip_cannot_use_either_launch_budget(group, launch):
    first = _first(group)
    _clips(first, (1, 2, 3))
    if launch == 2:
        first.finish_launch()
        current = group.ledger()
        current.begin_launch(2)
        _clips(current, (4,))
    else:
        current = first
    with pytest.raises(TtsWorkerError, match="s47_ledger_sequence"):
        _generate(current, 5)
    with pytest.raises(TtsWorkerError, match="s47_ledger_closed"):
        current.finish_launch()
    assert not list(group.directory.glob("*-5.json"))


@pytest.mark.parametrize("attempt", ["same_slot", "same_frame", "same_playback_id"])
def test_replayed_effect_or_identifier_is_terminal(group, attempt):
    first = _first(group)
    _clips(first, (1,))
    with pytest.raises(TtsWorkerError):
        if attempt == "same_slot":
            _generate(first, 1)
        elif attempt == "same_frame":
            first.reserve("generate", 2, frame_sha256=f"{1:064x}")
        else:
            _generate(first, 2)
            first.reserve("play", 2, playback_id=f"{1:032x}", wav_sha256="c" * 64)
    with pytest.raises(TtsWorkerError, match="s47_ledger_closed"):
        first.check()


@pytest.mark.parametrize("launch", [1, 2])
def test_concurrent_process_style_claim_has_one_owner(group, launch):
    if launch == 2:
        first = _first(group)
        _clips(first, (1, 2, 3))
        first.finish_launch()
    start = Barrier(2)

    def open_ledger():
        contender = group.ledger()
        start.wait(timeout=5)
        try:
            contender.begin_launch(launch, deadline=1200)
        except TtsWorkerError:
            return None
        return contender

    with ThreadPoolExecutor(2) as executor:
        admissions = [executor.submit(open_ledger) for _ in range(2)]
        owners = [owner for admission in admissions if (owner := admission.result(timeout=10))]
    assert len(owners) == 1
    clip = 1 if launch == 1 else 4
    _generate(owners[0], clip)
    group.ledger().verify_generation(clip, frame_sha256=f"{clip:064x}")


@pytest.mark.parametrize("alteration", ["torn", "missing", "swapped", "unknown_marker"])
def test_corrupt_first_launch_cannot_admit_second(group, alteration):
    first = _first(group)
    _clips(first, (1, 2, 3))
    first.finish_launch()
    receipt = group.directory / "launch-1-generate-1.json"
    if alteration == "torn":
        receipt.write_bytes(b"{")
    elif alteration == "missing":
        receipt.unlink()
    elif alteration == "swapped":
        value = json.loads(receipt.read_bytes())
        value["witness"]["frame_sha256"] = "f" * 64
        receipt.write_bytes(canonical(value) + b"\n")
    else:
        (group.directory / "unexpected.json").touch()
    with pytest.raises(TtsWorkerError):
        group.ledger().begin_launch(2)
    assert not (group.directory / "launch-2-begin.json").exists()


def test_live_prefix_cannot_be_replaced_and_restored_after_detection(group):
    first = _first(group)
    _generate(first, 1)
    receipt = group.directory / "launch-1-generate-1.json"
    original = receipt.read_bytes()
    record = json.loads(original)
    record["witness"]["frame_sha256"] = "f" * 64
    receipt.write_bytes(canonical(record) + b"\n")
    with pytest.raises(TtsWorkerError, match="s47_ledger_record"):
        first.check()
    receipt.write_bytes(original)
    with pytest.raises(TtsWorkerError, match="s47_ledger_stopped"):
        group.ledger().verify_generation(1, frame_sha256=f"{1:064x}")


def test_source_root_and_scope_are_part_of_every_admission(group):
    first = _first(group)
    _clips(first, (1, 2, 3))
    first.finish_launch()
    wrong_scope = DailyVoiceLedger(group.root, "f" * 64, clock=lambda: group.clock.now)
    with pytest.raises(TtsWorkerError, match="s47_ledger_record"):
        wrong_scope.begin_launch(2)
    wrong_root = group.root / "another-root"
    shutil.copytree(group.directory.parent, wrong_root / "evidence")
    transplanted = DailyVoiceLedger(wrong_root, SCOPE, clock=lambda: group.clock.now)
    with pytest.raises(TtsWorkerError, match="s47_ledger_record"):
        transplanted.begin_launch(2)


@pytest.mark.parametrize("deadline", [None, 100, 99, 1300.01, float("nan"), float("inf"), True])
def test_first_admission_requires_a_finite_absolute_deadline(group, deadline):
    with pytest.raises(TtsWorkerError, match="s47_ledger_deadline"):
        group.ledger().begin_launch(1, deadline=deadline)
    assert not group.directory.exists()


def test_second_launch_cannot_extend_deadline_or_use_it_at_boundary(group):
    first = _first(group)
    _clips(first, (1, 2, 3))
    first.finish_launch()
    with pytest.raises(TtsWorkerError, match="s47_ledger_deadline"):
        group.ledger().begin_launch(2, deadline=1201)
    group.clock.now = 1200
    with pytest.raises(TtsWorkerError, match="s47_ledger_deadline"):
        group.ledger().begin_launch(2)


def test_expiry_after_durable_write_spends_clip_and_prevents_external_action(group, monkeypatch):
    first = _first(group)
    write_once = gate.write_once

    def write_at_deadline(path, value):
        write_once(path, value)
        if value.get("kind") == "generate":
            group.clock.now = 1200

    monkeypatch.setattr(gate, "write_once", write_at_deadline)
    with pytest.raises(TtsWorkerError, match="s47_ledger_deadline"):
        _generate(first, 1)
    assert (group.directory / "launch-1-generate-1.json").is_file()
    assert (group.directory / "fault.json").is_file()
    with pytest.raises(TtsWorkerError, match="s47_ledger_stopped"):
        group.ledger().verify_generation(1, frame_sha256=f"{1:064x}")


def test_leftover_first_admission_directory_never_reopens(group):
    group.directory.mkdir()
    with pytest.raises(TtsWorkerError, match="s47_ledger_launch"):
        _first(group)
    with pytest.raises(TtsWorkerError):
        group.ledger().begin_launch(2)
