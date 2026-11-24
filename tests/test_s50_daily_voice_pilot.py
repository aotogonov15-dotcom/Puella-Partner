from contextlib import closing
from datetime import datetime
from hashlib import sha256
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from app.normal.metering import UsageLedger
from app.normal.tts_worker import TtsWorkerError
from scripts import s50_daily_voice_pilot as pilot


def _approval():
    return pilot.ApprovedS50DailyVoicePilot(
        "a" * 40, "b" * 64, pilot.SCOPE_SHA256, "2026-11-24",
        reference_approved=True, retention_confirmed=True, local_runtime_accepted=True,
        mocked_recovery_passed=True, independent_review_passed=True)


@pytest.fixture
def paths(tmp_path, monkeypatch):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    monkeypatch.setattr(pilot, "RUN_ROOT", tmp_path)
    monkeypatch.setattr(pilot, "EVIDENCE", evidence)
    return tmp_path, evidence


@pytest.mark.parametrize("change", [None, "child_error", "receipt_invalid", "return_record_error", "deadline"])
def test_supervisor_requires_first_process_and_verified_return_before_second(paths, monkeypatch, change):
    root, evidence = paths
    clock = [60.0]
    monkeypatch.setattr(pilot, "monotonic", lambda: clock[0])
    monkeypatch.setattr(pilot, "_window", lambda *args, **kwargs: None)
    plans = tuple(SimpleNamespace(launch_number=launch, fingerprint=char * 64)
                  for launch, char in ((1, "1"), (2, "2"), (2, "3")))
    ledger = pilot.S50DailyVoiceLedger(root, pilot.SCOPE_SHA256, clock=lambda: clock[0])
    original = pilot.gate.write_once

    def publish(path, record):
        if change == "return_record_error" and path.name == "gui-returned-1.json":
            raise TtsWorkerError("s50_test_return_record_error")
        original(path, record)

    monkeypatch.setattr(pilot.gate, "write_once", publish)
    launched = []

    def launch_gui(proof):
        launch = proof["launch"]
        assert pilot._proof_valid(proof)
        assert not (evidence / f"gui-returned-{launch}.json").exists()
        if launch == 2:
            assert (evidence / "gui-returned-1.json").is_file()
        launched.append(launch)
        if change == "child_error":
            raise TtsWorkerError("s50_test_child_error")
        gui = pilot.S50DailyVoiceLedger(root, pilot.SCOPE_SHA256, clock=lambda: clock[0])
        gui.admit_gui(launch=launch, deadline=proof["deadline"])
        for clip in ((1, 2) if launch == 1 else (3, 4, 5)):
            if clip in (1, 4):
                gui.reserve("post", clip)
                continue
            native = pilot.S50DailyVoiceLedger(root, pilot.SCOPE_SHA256, clock=lambda: clock[0])
            lane = str(clip) * 64
            gui.reserve("native", clip, lane_sha256=lane)
            native.observe(launch, deadline=proof["deadline"], next_clip=clip, lane_sha256=lane)
            gui.reserve("prepare", clip, frame_sha256=lane)
            native.verify_preparation(clip, frame_sha256=lane)
            gui.reserve("post", clip)
            gui.reserve("generate", clip, frame_sha256=lane)
            native.verify_generation(clip, frame_sha256=lane)
            gui.reserve("play", clip, playback_id=str(clip) * 32, wav_sha256=lane)
        original(evidence / f"gui-closed-{launch}.json", dict(launch=launch))
        gui.finish_launch()
        if change == "deadline":
            clock[0] = proof["deadline"]

    def verify(scope, proof, phase_plans, receipt, observer, prior):
        launch = proof["launch"]
        assert receipt["launch"] == launch
        assert prior == (None if launch == 1 else {"launch": 1})
        assert observer.counts() == pilot.COUNTS[launch - 1]
        if change == "receipt_invalid":
            raise TtsWorkerError("s50_test_receipt_invalid")

    monkeypatch.setattr(pilot, "_verify_receipt", verify)
    if change is None:
        pilot._supervise({}, plans, _approval(), 1200, ledger, launch_gui=launch_gui, check_device=lambda _: None)
        assert launched == [1, 2]
        assert ledger.counts() == pilot.COUNTS[1]
    else:
        with pytest.raises(TtsWorkerError):
            pilot._supervise({}, plans, _approval(), 1200, ledger, launch_gui=launch_gui, check_device=lambda _: None)
        assert launched == [1]
        assert not (evidence / "gui-authority-2.json").exists()


def test_fixed_expiry_checks_jst_day_and_only_limits_first_start(monkeypatch):
    class Clock:
        @staticmethod
        def now(tz):
            return datetime(2026, 11, Clock.day, 23, 40, tzinfo=tz)

    Clock.day = 24
    monkeypatch.setattr(pilot, "datetime", Clock)
    scope = dict(prepared_on_jst="2026-11-24", timing=dict(latest_first_start_jst="23:40:00"))
    with pytest.raises(TtsWorkerError, match="s50_trial_expired"):
        pilot._window(scope, start=True)
    assert pilot._window(scope).day == 24
    Clock.day = 25
    with pytest.raises(TtsWorkerError, match="s50_trial_expired"):
        pilot._window(scope)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DACL")
def test_candidate_setup_protects_directories_the_child_checks(tmp_path, monkeypatch):
    root = tmp_path / "trial"
    private = tmp_path / "inputs"
    evidence = root / "evidence"
    monkeypatch.setattr(pilot, "RUN_ROOT", root)
    monkeypatch.setattr(pilot, "PRIVATE", private)
    monkeypatch.setattr(pilot, "EVIDENCE", evidence)
    monkeypatch.setattr(pilot, "_scope", lambda: (dict(timing=dict(overall_seconds=1200)), None))
    monkeypatch.setattr(pilot, "_window", lambda *args, **kwargs: datetime(2026, 11, 24, 16, tzinfo=pilot.JST))
    monkeypatch.setattr(pilot, "_host", lambda _: None)
    monkeypatch.setattr(pilot, "_audio_enumeration_app", lambda: None)
    monkeypatch.setattr(pilot, "_device", lambda _: None)
    monkeypatch.setattr(pilot, "_bundle", lambda *_: (SimpleNamespace(verify_pins=lambda: None),))
    monkeypatch.setattr(pilot, "_verify_inventory", lambda *_: 1)
    privacy = pilot.WindowsPrivacy(strict_release=True)

    def supervise(*_):
        for path in (root, evidence, private, root / "workers"):
            privacy.check(path, directory=True)
        raise TtsWorkerError("s50_test_stop_before_gui")

    monkeypatch.setattr(pilot, "_supervise", supervise)
    with privacy.fresh_directory(private):
        with pytest.raises(TtsWorkerError, match="s50_test_stop_before_gui"):
            pilot.run_approved_s50_daily_voice(_approval())
    result, _ = pilot._canonical_receipt(evidence / "result.json")
    assert result["outcome"] == "UNKNOWN" and result["real_api_posts"] == 0
    assert not (evidence / "gui-authority-1.json").exists()


def test_store_checks_full_saved_rows_and_preserved_usage(paths):
    root, evidence = paths
    db = root / "chat/conversations/conversations.sqlite3"
    db.parent.mkdir(parents=True)
    ledger = UsageLedger(root / "chat/usage")
    phases, saved, hashes = [], [], {}
    store, main = "1" * 32, "2" * 32
    with closing(sqlite3.connect(db)) as connection:
        connection.executescript("CREATE TABLE store_meta(store_id);"
            "CREATE TABLE normal_conversation_roles(character_id,role,main_id);"
            "CREATE TABLE turns(conversation_id,turn_id,turn_seq,status,user_text,assistant_text);")
        connection.execute("INSERT INTO store_meta VALUES (?)", (store,))
        connection.execute("INSERT INTO normal_conversation_roles VALUES (?, 'MAIN', ?)", ("akari", main))
        for index in range(1, 4):
            phase = dict(index=index, user=f"mock {index}", input_tokens=900, output_tokens=72, segments=[
                dict(kind="narration", text="描写"), dict(kind="quote", text="引用"), dict(kind="speech", text="発話")])
            phases.append(phase)
            reply = pilot._projection(phase)
            turn, generation = f"{index:032x}", f"{index + 4:032x}"
            row = dict(scope_sha256=pilot.SCOPE_SHA256, index=index, character="A", conversation_id=main,
                       turn_id=turn, generation=generation, seq=index, full_sha256=pilot._digest(reply.text),
                       speech_sha256=pilot._digest(reply.speech[0]))
            saved.append(row)
            pilot.gate.write_once(evidence / f"saved-{index}.json", row)
            connection.execute("INSERT INTO turns VALUES (?, ?, ?, 'SUCCEEDED', ?, ?)",
                               (main, turn, index, phase["user"], reply.text))
            ledger.begin(generation, "mock-model", source="provider")
            ledger.finish(generation, pilot.TokenUsage(900, 72, 972), outcome="SUCCEEDED")
            name = generation + ".json"
            hashes[name] = sha256((ledger.directory / name).read_bytes()).hexdigest()
        connection.commit()

    prior = dict(store_id=store, conversation_id=main, saved_turns=saved[:2],
                 usage_hashes={key: hashes[key] for key in list(hashes)[:2]})
    receipt = dict(store_id=store, conversation_id=main, saved_turns=saved[2:], usage_hashes=hashes)
    pilot._verify_store(dict(phases=phases), "akari", receipt, prior)
    key = next(iter(prior["usage_hashes"]))
    prior["usage_hashes"][key] = "b" * 64
    with pytest.raises(TtsWorkerError, match="s50_usage_reopen_mismatch"):
        pilot._verify_store(dict(phases=phases), "akari", receipt, prior)
