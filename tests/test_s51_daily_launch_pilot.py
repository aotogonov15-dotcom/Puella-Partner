from dataclasses import replace
from contextlib import contextmanager
from datetime import date, datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest

from app.normal.catalog import Catalog
from app.normal.metering import TokenUsage, UsageLedger
from app.normal.startup import StartupPreferences
from app.normal.storage import NormalStore, NormalTarget
from app.normal.tts_worker import TtsWorkerError
from app.s1.model import InitialWrite, TerminalWrite
from scripts import s51_daily_launch_pilot as pilot


DAY = date(2026, 11, 24)
RUN_ID = "a" * 12


def approval():
    return pilot.ApprovedS51DailyLaunchPilot(
        "a" * 40, pilot.SCOPE_SHA256, DAY, RUN_ID, **dict.fromkeys(pilot.GUI_CONDITIONS, True))


@pytest.mark.parametrize("problem", [None, "child", "receipt", "publish", "deadline", "output_changed"])
def test_only_verified_first_return_can_start_second_gui(tmp_path, monkeypatch, problem):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    now = [100.0]
    clock = lambda: now[0]
    monkeypatch.setattr(pilot, "monotonic", clock)
    monkeypatch.setattr(pilot, "_window", lambda *_, **__: None)
    ledger = pilot.S51DailyLaunchLedger(tmp_path, pilot.SCOPE_SHA256, clock=clock)
    plans = tuple(SimpleNamespace(fingerprint=str(index) * 64, device_id_hex="aa") for index in (2, 3))
    seen, device_checks = [], []
    write = pilot.gate.write_once

    def publish(path, record):
        if problem == "publish" and path.name == "gui-returned-1.json":
            pilot.gate.refused("test_return_publication")
        write(path, record)

    monkeypatch.setattr(pilot.gate, "write_once", publish)

    def launch_gui(root, proof):
        assert root == tmp_path and pilot._proof_day(proof) == DAY
        launch = proof["launch"]
        seen.append(launch)
        if problem == "child":
            pilot.gate.refused("test_child_failure")
        if launch == 2:
            previous, raw = pilot._canonical_receipt(evidence / "gui-closed-1.json")
            returned, _ = pilot._canonical_receipt(evidence / "gui-returned-1.json")
            assert returned == dict(slot=previous["slot"], returncode=0, closure_sha256=sha256(raw).hexdigest())
        gui = pilot.S51DailyLaunchLedger(root, pilot.SCOPE_SHA256, clock=clock)
        native = pilot.S51DailyLaunchLedger(root, pilot.SCOPE_SHA256, clock=clock)
        gui.admit_gui(launch=launch, deadline=proof["deadline"])
        if launch == 1:
            gui.reserve("post", 1)
        clip = launch + 1
        lane, = proof["lane_fingerprints"]
        gui.reserve("native", clip, lane_sha256=lane)
        native.observe(launch, deadline=proof["deadline"], next_clip=clip, lane_sha256=lane)
        gui.reserve("prepare", clip, frame_sha256=lane)
        native.verify_preparation(clip, frame_sha256=lane)
        gui.reserve("post", clip)
        gui.reserve("generate", clip, frame_sha256=lane)
        native.verify_generation(clip, frame_sha256=lane)
        gui.reserve("play", clip, playback_id=str(clip) * 32, wav_sha256=lane)
        publish(evidence / f"gui-closed-{launch}.json", dict(launch=launch, slot=proof["slot"]))
        gui.finish_launch()
        if problem == "deadline":
            now[0] = proof["deadline"]

    def check(device):
        assert device == "aa"
        device_checks.append(device)
        if problem == "output_changed" and len(device_checks) == 2:
            pilot.gate.refused("s51_output_mismatch")

    def verify(root, scope, plan, proof, result, observer, prior):
        launch = proof["launch"]
        assert (plan.fingerprint, result["launch"]) == (proof["lane_fingerprints"][0], launch)
        assert observer.counts() == pilot.COUNTS[launch - 1]
        assert (prior is None) == (launch == 1)
        if problem == "receipt":
            pilot.gate.refused("test_receipt_mismatch")

    def supervise():
        pilot._supervise(tmp_path, {}, plans, approval(), "b" * 64, 1200, ledger,
                         launch_gui=launch_gui, check_device=check, verify_receipt=verify)

    if problem is None:
        supervise()
        assert seen == [1, 2] and ledger.counts() == pilot.COUNTS[1]
        with pytest.raises(TtsWorkerError):
            ledger.begin_launch(2, deadline=1200)
    else:
        with pytest.raises(TtsWorkerError):
            supervise()
        assert seen == [1] and not (evidence / "gui-authority-2.json").exists()


def test_static_plan_and_jst_cutoff_are_checked(monkeypatch):
    scope, snapshot = pilot._scope()
    assert snapshot.sha256 == pilot.SCOPE_SHA256 and scope["execution_authority"] is False
    assert {name: scope["limits"][name] for name in pilot.COUNTS[1]} == pilot.COUNTS[1]
    monkeypatch.setattr(pilot, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 11, 24, 23, 40, tzinfo=tz)))
    with pytest.raises(TtsWorkerError, match="s51_trial_expired"):
        pilot._window(scope, DAY, start=True)
    with pytest.raises(TtsWorkerError, match="s51_trial_expired"):
        pilot._window(scope, DAY.replace(day=25))
    pilot._window(scope, DAY)
    for flag in pilot.GUI_CONDITIONS:
        with pytest.raises(TtsWorkerError, match="s51_not_authorized"):
            pilot.run_approved_s51_daily_launch(replace(approval(), **{flag: False}))


def test_run_is_single_use_and_separate_runs_are_allowed_on_the_same_day(tmp_path, monkeypatch):
    (tmp_path / "outputs").mkdir()
    monkeypatch.setattr(pilot, "ANCHOR", tmp_path)
    first_run = approval()
    next_run = replace(first_run, run_id="b" * 12)
    root = pilot._root(DAY, first_run.run_id)
    next_root = pilot._root(DAY, next_run.run_id)
    assert pilot.invocation_id(root) == first_run.run_id and next_root != root

    def unavailable_runtime(*_):
        pilot.gate.refused("s51_test_runtime_failure")

    class FixturePrivacy:
        def __init__(self, *, strict_release):
            assert strict_release

        @contextmanager
        def fresh_directory(self, path):
            path.mkdir()
            yield

    def fail_preparation(root_arg, *_):
        assert root_arg in (root, next_root) and (root_arg / "plans").is_dir()
        pilot.gate.refused("s51_test_preparation_failure")

    monkeypatch.setattr(pilot, "_host", lambda _: None)
    monkeypatch.setattr(pilot, "_window", lambda *_, **__: None)
    monkeypatch.setattr(pilot, "_source", lambda _: (None, "aa"))
    monkeypatch.setattr(pilot, "_audio_enumeration_app", lambda: None)
    monkeypatch.setattr(pilot, "_device", lambda _: None)
    monkeypatch.setattr(pilot, "WindowsPrivacy", FixturePrivacy)
    monkeypatch.setattr(pilot, "_build_plans", fail_preparation)
    with monkeypatch.context() as checks:
        checks.setattr(pilot, "_runtime", unavailable_runtime)
        with pytest.raises(TtsWorkerError, match="s51_test_runtime_failure"):
            pilot.run_approved_s51_daily_launch(first_run)
    assert not root.exists()
    monkeypatch.setattr(pilot, "_runtime", lambda *_: ())
    with pytest.raises(TtsWorkerError, match="s51_test_preparation_failure"):
        pilot.run_approved_s51_daily_launch(first_run)
    result = root / "evidence" / "result.json"
    receipt, first = pilot._canonical_receipt(result)
    assert (receipt["outcome"], receipt["launch_2"], receipt["real_api_posts"]) == ("UNKNOWN", "NOT_RUN", 0)
    assert not (root / "evidence" / "gui-authority-1.json").exists()
    with pytest.raises(TtsWorkerError, match="s51_trial_consumed"):
        pilot.run_approved_s51_daily_launch(first_run)
    with pytest.raises(TtsWorkerError, match="s51_test_preparation_failure"):
        pilot.run_approved_s51_daily_launch(next_run)
    other, _ = pilot._canonical_receipt(next_root / "evidence" / "result.json")
    assert receipt["run_id"] == first_run.run_id and other["run_id"] == next_run.run_id
    assert result.read_bytes() == first


@pytest.mark.parametrize("run_id", ["../x", "A" * 12, "a" * 11, True])
def test_run_id_cannot_escape_or_alias_a_path(run_id):
    with pytest.raises(TtsWorkerError, match="s51_run_id_invalid"):
        pilot._root(DAY, run_id)


def test_gui_proof_cannot_be_reused_in_another_run_on_the_same_day(tmp_path, monkeypatch):
    monkeypatch.setattr(pilot, "ANCHOR", tmp_path)
    monkeypatch.setattr(pilot, "_host", lambda _: None)
    monkeypatch.setattr(pilot, "_window", lambda *_, **__: None)
    monkeypatch.setattr(pilot, "monotonic", lambda: 100.0)
    monkeypatch.setattr(pilot, "WindowsPrivacy", lambda **_: SimpleNamespace(check=lambda *_args, **_kwargs: None))
    original, other = [pilot._root(DAY, letter * 12) for letter in ("a", "b")]
    for root in (original, other):
        for path in (root / "evidence", root / "plans", pilot._private(root)):
            path.mkdir(parents=True)
    execution = approval().execution_sha
    pins = [dict(path=str(original / "plans" / f"lane-{lane}.json"), bytes=1, sha256="c" * 64)
            for lane in pilot.LANES]
    binding = dict(schema=pilot.GUI_SCHEMA, execution_sha=execution, scope_sha256=pilot.SCOPE_SHA256, lanes=pins)
    for root in (original, other):
        pilot.gate.write_once(root / "plans" / "binding.json", binding)
    bundle_hash = sha256((original / "plans" / "binding.json").read_bytes()).hexdigest()
    proof = dict(schema=pilot.GUI_SCHEMA, execution_sha=execution, scope_sha256=pilot.SCOPE_SHA256,
                 bundle_sha256=bundle_hash, launch=1, deadline=900.0, slot="d" * 32, approved_on=DAY.isoformat(),
                 lane_fingerprints=["e" * 64], conditions=approval().conditions())
    for root in (original, other):
        pilot.gate.write_once(root / "evidence" / "gui-authority-1.json", proof)
    with pytest.raises(TtsWorkerError, match="s51_binding_changed"):
        pilot._child(proof, pilot.invocation_id(other))
    assert not (other / "evidence" / "gui-started-1.json").exists()


def test_real_isolated_store_receipts_and_usage_across_open_close(tmp_path):
    scope, _ = pilot._scope()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    target = pilot._initialize_store(tmp_path)
    preferences = StartupPreferences(tmp_path / pilot.STARTUP_FILE)
    assert preferences.destination == "character_selection" and preferences.last is None
    catalog = Catalog(target.root / "characters")
    character_id, _, _ = catalog.characters[0]
    meter = UsageLedger(target.root / "usage")
    saved, hashes = [], {}
    plan = SimpleNamespace(store_id=target.store_id, character_id=character_id)
    prior = None
    for launch in (1, 2):
        store = NormalStore(NormalTarget.prepare(target.root), characters=catalog.characters)
        try:
            snapshot = store.open()
            if launch == 1:
                created = store.create_main(character_id)
                assert created.outcome == "committed"
                main = created.snapshot.selected
                preferences.remember_conversation(target, character_id, main)
                preferences.set_destination("last_conversation")
            else:
                assert [turn.id for turn in snapshot.turns] == [record["turn_id"] for record in saved]
            current = []
            for phase in scope["phases"]:
                if phase["launch"] != launch:
                    continue
                index = phase["index"]
                projection = pilot._projection(phase)
                turn, generation = f"{index:032x}", f"{index + 4:032x}"
                initial = InitialWrite(target.store_id, main, character_id, turn, index, phase["user"],
                                       100 + index, "a" * 64, "b" * 64)
                assert store.write(initial).outcome == "committed"
                terminal = TerminalWrite(initial, f"{index + 8:032x}", "SUCCEEDED", projection.text, None, 200 + index)
                assert store.write(terminal).outcome == "committed"
                row = dict(store_id=target.store_id, scope_sha256=pilot.SCOPE_SHA256, index=index,
                           character="A", conversation_id=main, turn_id=turn, generation=generation, seq=index,
                           full_sha256=pilot._digest(projection.text), speech_sha256=pilot._digest(projection.speech[0]))
                pilot.gate.write_once(evidence / f"saved-{index}.json", row)
                current.append(row)
                meter.begin(generation, "mock-model", source="synthetic")
                incoming, outgoing = phase["input_tokens"], phase["output_tokens"]
                meter.finish(generation, TokenUsage(incoming, outgoing, incoming + outgoing), outcome="SUCCEEDED")
                name = generation + ".json"
                hashes[name] = sha256((meter.directory / name).read_bytes()).hexdigest()
            saved.extend(current)
        finally:
            assert store.close()
        receipt = dict(store_id=target.store_id, conversation_id=main, saved_turns=current, usage_hashes=dict(hashes))
        pilot._verify_store(tmp_path, scope, plan, receipt, prior)
        if launch == 1:
            prior = receipt
    key = next(iter(prior["usage_hashes"]))
    prior["usage_hashes"][key] = "e" * 64
    with pytest.raises(TtsWorkerError, match="s51_usage_mismatch"):
        pilot._verify_store(tmp_path, scope, plan, receipt, prior)
