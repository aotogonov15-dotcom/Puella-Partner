"""Fixed tail metrics, retained bytes, and ordered comparison with no live I/O."""
from dataclasses import replace
from datetime import date
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.tts_worker import TtsWorkerError
from app.s11.audio_tail import TailDiagnostic, verify_tail_evidence
from app.s11.entry import child_session
from app.s11.gate import FilePin, SPEECH, TailDiagnosticPlan, TrialSession, decode, write_once
from app.s11.operator import SafeSink
from app.s11.quality_compare import _run_route
from app.s11.quality_gate import (QualityGenerationApproval, QualityPlaybackApproval, QualityTailPlan,
                                  QualityRecomparisonPlan, RECOMPARISON_ROOT, check_generation_scope)
from app.s11.session_gate import TURNS
from test_s27_audio_tail import fake_modules


@pytest.fixture
def plan(tmp_path):
    root = tmp_path / "quality"
    launch = replace(synthetic_launch_spec(output_root=root / "chat/audio"), work_root=str(root / "runtime"))
    return QualityTailPlan(launch, str(root), (), dict(name="Fake", uuid="Fake", pci_bus_id="Fake"),
        device_id_hex="0102", inventory=FilePin(str(tmp_path / "manifest.json"), 1, "b" * 64),
        parent_python=str(tmp_path / "python.exe"))


def test_plan_pins_s28_turn_one_and_refuses_scope_drift(plan):
    assert (plan.user, plan.speech) == TURNS[0]
    assert plan.record()["limits"]["real_playback"] == 0
    assert plan.record()["comparison"]["routes"] == ["reference", "gui"]
    assert plan.record()["comparison"]["starts_per_route"] == 1
    assert QualityTailPlan.from_record(plan.record()).fingerprint == plan.fingerprint
    with pytest.raises(TtsWorkerError):
        TailDiagnosticPlan.from_record(plan.record())
    changed = plan.record()
    changed["comparison"]["routes"].reverse()
    with pytest.raises(TtsWorkerError):
        QualityTailPlan.from_record(changed)
    assert not Path(plan.root).exists()


def _generation_approval(plan, retain):
    return QualityGenerationApproval("a" * 40, plan.fingerprint, date.today(),
        True, True, True, True, True, True, True, retain)


@pytest.mark.parametrize("retain", [True, False, 1])
def test_child_requires_exact_retention_consent_for_s28_sample(plan, monkeypatch, retain):
    from app.s11 import quality_gate
    monkeypatch.setattr(quality_gate, "check_root", lambda _plan: None)
    monkeypatch.setattr(QualityTailPlan, "verify_pins", lambda _plan: None)
    session = TrialSession(plan, live=True, clock=lambda: 10.0)
    session.initialize(_generation_approval(plan, retain))
    stream = BytesIO(canonical(session.proof) + b"\n")
    if retain is not True:
        with pytest.raises(TtsWorkerError, match="s29_not_authorized"):
            child_session(stream, clock=lambda: 11.0)
        assert not (Path(plan.root) / "evidence/child-start.json").exists()
        return
    child = child_session(stream, clock=lambda: 11.0)
    assert child.plan.speech == plan.speech
    frame = dict(type="generate", id="generate", runtime_generation="g", character_session_id=plan.character_id,
                 text=plan.speech, output_path=str(Path(plan.launch.output_root) / "sample.wav"),
                 settings=plan.settings, no_ref=True)
    child._runtime = "g"
    child._validate_frame(frame)
    with pytest.raises(TtsWorkerError):
        child._validate_frame(dict(frame, text=SPEECH))
    with pytest.raises(TtsWorkerError):
        check_generation_scope(plan, QualityPlaybackApproval("a" * 40, plan.fingerprint, date.today(), True, True))


@pytest.fixture
def capture(plan):
    session = TrialSession(plan)
    session.initialize()
    session.create_layout()
    output = Path(plan.launch.output_root) / "one.wav"
    runtime, engine, watermark, lifecycle = fake_modules(output, None)
    tail = TailDiagnostic(session)
    tail.generation_path(str(output))
    with tail.bind(runtime, engine, watermark):
        audio = runtime.InferenceRuntime().synthesize(SimpleNamespace(trim_tail=True, seconds=None))
        engine.save_wav(output, audio, 48000)
    assert lifecycle == ["original_trim", "checked_encode", "original_save"]
    sink = SafeSink(session.plan.launch.output_root)
    assert sink.play(output, playback_id="sample", start_authorized=lambda: True)
    [receipt] = sink.receipts
    record = verify_tail_evidence(plan, receipt)
    assert plan.retained_wav.read_bytes() == output.read_bytes()
    assert [record["stages"][phase]["frames"] for phase in ("decoded", "trimmed", "watermarked", "wav")] == [
        9000, 6000, 6000, 6000]
    assert len(list(Path(plan.root).rglob("*.wav"))) == 2
    return record, receipt


@pytest.mark.parametrize("fault", [None, "changed_wav", "reference_error", "late_release"])
def test_comparison_durable_order_exact_sha_and_no_retry(plan, capture, fault):
    tail, metadata = capture
    permit = QualityPlaybackApproval("a" * 40, plan.fingerprint, date.today(), True, True)
    seen = []

    def backend(route, path, *, playback_id, device_id_hex, allowed, deadline, clock):
        assert allowed() and device_id_hex == "0102"
        seen.append((route, sha256(path.read_bytes()).hexdigest()))
        if fault == "reference_error":
            raise TtsWorkerError("s29_player_refused")
        now = clock()
        return dict(events=[dict(kind="started", at=now, outcome=""),
                            dict(kind="terminal", at=now + 1, outcome="completed"),
                            dict(kind="released", at=deadline if fault == "late_release" else now + 2, outcome="")],
                    duration_ms=125, position_ms=125, owner_returned=True)

    def run(route):
        return _run_route(plan, permit, route, tail, "c" * 64, backend,
                          clock=lambda: 14.0 if route == "gui" else 10.0)

    with pytest.raises(TtsWorkerError, match="s29_reference_unconfirmed"):
        run("gui")
    if fault in ("reference_error", "late_release"):
        with pytest.raises(TtsWorkerError):
            run("reference")
        states = Path(plan.root) / "comparison"
        assert decode((states / "reference-result.json").read_bytes())["state"] == "UNKNOWN"
        with pytest.raises(TtsWorkerError, match="s29_reference_unconfirmed"):
            run("gui")
    else:
        assert run("reference")["state"] == "PASS"
        if fault == "changed_wav":
            with plan.retained_wav.open("ab") as stream:
                stream.write(b"x")
            with pytest.raises(TtsWorkerError):
                verify_tail_evidence(plan, metadata)
            with pytest.raises(TtsWorkerError):
                run("gui")
        else:
            assert run("gui")["state"] == "PASS"
            with pytest.raises(TtsWorkerError, match="s29_route_consumed"):
                run("gui")
    with pytest.raises((OSError, TtsWorkerError)):
        run("reference")
    assert seen == [(route, metadata["sha256"]) for route in (("reference", "gui") if fault is None else ("reference",))]


def test_generation_tail_snapshot_cannot_be_replaced_after_pass_check(plan, capture, monkeypatch):
    from app.s11 import quality_compare

    tail, _ = capture
    evidence = Path(plan.root) / "evidence"
    path = evidence / "audio-tail.json"
    trial_sha = "a" * 40
    nonce = "e" * 32
    (evidence / "start.json").write_bytes(canonical(dict(plan=plan.fingerprint, live=True, deadline=600)) + b"\n")
    write_once(evidence / "result.json", dict(live=True))
    write_once(evidence / "closure.json", dict(audio_tail_sha256=sha256(path.read_bytes()).hexdigest()))
    write_once(evidence / "authority.json", dict(schema=plan.proof_schema, plan=plan.record(), deadline=600,
        nonce=nonce, approval=_generation_approval(plan, True).record()))
    write_once(evidence / "child-start.json", dict(plan=plan.fingerprint, nonce=nonce))
    monkeypatch.setattr(quality_compare, "check_generation_scope", lambda *_: None)
    monkeypatch.setattr(quality_compare, "_closed_record", lambda *_: None)

    def alter_after_validation(*_):
        replaced = dict(tail, wav=dict(tail["wav"], sha256="f" * 64))
        path.write_bytes(canonical(replaced) + b"\n")

    monkeypatch.setattr(quality_compare, "verify_pass_evidence", alter_after_validation)
    with pytest.raises(TtsWorkerError, match="s29_generation_unconfirmed"):
        quality_compare._generation(plan, trial_sha)
    assert not (Path(plan.root) / "comparison").exists()


@pytest.mark.parametrize("fault", [None, "first_changed", "reference_unconfirmed"])
def test_recomparison_binds_archives_and_spends_only_new_routes(plan, capture, tmp_path, qapp, monkeypatch, fault):
    from app.s11 import quality_compare, quality_players

    tail, metadata = capture
    old_sha, new_sha, generated = "a" * 40, "b" * 40, "c" * 64
    original = Path(plan.root) / "comparison"
    original.mkdir()
    first = dict(plan=plan.fingerprint, route="reference", wav_sha256=metadata["sha256"],
                 generation_result_sha256=generated)
    start_file, result_file = original / "reference-start.json", original / "reference-result.json"
    write_once(start_file, first)
    write_once(result_file, dict(first, state="UNKNOWN", failure="s29_player_terminal_unconfirmed"))
    old_start, old_result = start_file.read_bytes(), result_file.read_bytes()

    manifest = tmp_path / "manifest-r2.json"
    manifest.write_bytes(b"inventory")
    r2_root = tmp_path / "outputs" / RECOMPARISON_ROOT
    r2_root.parent.mkdir()
    r2 = QualityRecomparisonPlan(str(r2_root), plan, old_sha,
        FilePin(str(manifest), 9, sha256(b"inventory").hexdigest()), generated,
        sha256(old_start).hexdigest(), sha256(old_result).hexdigest())
    assert QualityRecomparisonPlan.from_record(r2.record()).fingerprint == r2.fingerprint
    changed = dict(r2.record(), generate=1)
    with pytest.raises(TtsWorkerError):
        QualityRecomparisonPlan.from_record(changed)

    monkeypatch.setattr(quality_compare, "__file__", str(tmp_path / "app/s11/quality_compare.py"))
    monkeypatch.setattr(quality_compare, "check_root", lambda source: None)
    monkeypatch.setattr(quality_compare, "check_host", lambda target: None)
    monkeypatch.setattr(quality_compare, "repository_state", lambda: (new_sha, True))
    monkeypatch.setattr(quality_compare, "HISTORICAL_WAV_SHA", metadata["sha256"])
    verified = []

    def inventory(bound, execution):
        assert bound is r2 and execution == new_sha
        verified.append("inventory")

    def archive(source, execution):
        assert source is plan and execution == old_sha
        verified.append("archive")
        return tail, generated

    seen = []

    def play(route, path, *, playback_id, device_id_hex, allowed, deadline, clock):
        assert allowed() and path == plan.retained_wav
        seen.append(route)
        if fault == "reference_unconfirmed":
            raise TtsWorkerError("s29_player_terminal_unconfirmed")
        now = clock()
        return dict(events=[dict(kind="started", at=now, outcome=""),
                            dict(kind="terminal", at=now, outcome="completed"),
                            dict(kind="released", at=now + 0.5, outcome="")],
                    duration_ms=125, position_ms=125, owner_returned=True)

    # Exercise the live entry's admission but run the route with deterministic fake time.
    run_route = quality_compare._run_route
    monkeypatch.setattr(quality_compare, "_verify_inventory", inventory)
    monkeypatch.setattr(quality_compare, "_generation", archive)
    monkeypatch.setattr(quality_players, "play_once", play)

    def run_fake(target, approval, route, tail, digest, backend):
        assert backend is play
        return run_route(target, approval, route, tail, digest, backend,
                         clock=lambda: 20.0 if route == "gui" else 10.0)

    monkeypatch.setattr(quality_compare, "_run_route", run_fake)
    permit = QualityPlaybackApproval(new_sha, r2.fingerprint, date.today(), True, True)
    wrong = replace(permit, plan_sha256=plan.fingerprint)
    with pytest.raises(TtsWorkerError, match="s29_not_authorized"):
        quality_compare.run_approved_quality_playback(r2, wrong, "reference")
    assert not r2_root.exists() and not verified
    if fault == "first_changed":
        result_file.write_bytes(old_result.replace(b"UNKNOWN", b"PASS"))
        with pytest.raises(TtsWorkerError, match="s29_recomparison_source_unconfirmed"):
            quality_compare.run_approved_quality_playback(r2, permit, "reference")
        assert not seen and not r2_root.exists()
        return
    if fault == "reference_unconfirmed":
        with pytest.raises(TtsWorkerError, match="s29_player_terminal_unconfirmed"):
            quality_compare.run_approved_quality_playback(r2, permit, "reference")
        with pytest.raises(TtsWorkerError, match="s29_reference_unconfirmed"):
            quality_compare.run_approved_quality_playback(r2, permit, "gui")
        assert not (r2_root / "comparison/gui-start.json").exists()
    else:
        with pytest.raises(TtsWorkerError):
            quality_compare.run_approved_quality_playback(r2, permit, "gui")
        assert not seen and not r2_root.exists()
        for route in ("reference", "gui"):
            result = quality_compare.run_approved_quality_playback(r2, permit, route)
            assert result["state"] == "PASS" and result["plan"] == r2.fingerprint
            with pytest.raises((OSError, TtsWorkerError)):
                quality_compare.run_approved_quality_playback(r2, permit, route)
    assert seen == (["reference"] if fault else ["reference", "gui"])
    assert start_file.read_bytes() == old_start and result_file.read_bytes() == old_result


@pytest.mark.parametrize("fault", [None, "tampered_baseline", "short_idle"])
def test_pcm_comparison_requires_prior_passes_and_observed_idle(
        plan, capture, tmp_path, qapp, monkeypatch, fault):
    from app.s11 import quality_compare, quality_players
    from app.s11.quality_gate import PCM_COMPARISON_ROOT, QualityPcmComparisonPlan

    tail, metadata = capture
    outputs = tmp_path / "outputs"
    old_sha, baseline_sha, execution, generation = "a" * 40, "b" * 40, "c" * 40, "d" * 64
    manifest = tmp_path / "inventory"
    manifest.write_bytes(b"fixture")
    manifest_pin = FilePin(str(manifest), 7, sha256(b"fixture").hexdigest())
    first_root = Path(plan.root) / "comparison"
    first_root.mkdir()
    first_start = dict(plan=plan.fingerprint, route="reference", wav_sha256=metadata["sha256"],
                       generation_result_sha256=generation)
    write_once(first_root / "reference-start.json", first_start)
    write_once(first_root / "reference-result.json", dict(
        first_start, state="UNKNOWN", failure="s29_player_terminal_unconfirmed"))

    def digest(path):
        return sha256(path.read_bytes()).hexdigest()

    outputs.mkdir(exist_ok=True)
    root = outputs / RECOMPARISON_ROOT
    root.mkdir()
    r2 = QualityRecomparisonPlan(str(root), plan, old_sha, manifest_pin, generation,
        digest(first_root / "reference-start.json"), digest(first_root / "reference-result.json"))
    baseline_path = tmp_path / "baseline.json"
    write_once(baseline_path, r2.record())
    baseline_pin = FilePin(str(baseline_path), baseline_path.stat().st_size, digest(baseline_path))
    played = []

    def play(route, path, *, playback_id, device_id_hex, allowed, deadline, clock, pcm_comparison=False):
        assert path == plan.retained_wav and allowed()
        played.append((route, pcm_comparison))
        now = clock()
        result = dict(events=[dict(kind="started", at=now, outcome=""),
                              dict(kind="terminal", at=now + 1.0, outcome="completed"),
                              dict(kind="released", at=now + 1.5, outcome="")],
                      duration_ms=125, position_ms=125, owner_returned=True)
        if route == "gui" and pcm_comparison:
            result["pcm_idle_at"] = now + (0.75 if fault == "short_idle" else 0.5)
        return result

    permit = QualityPlaybackApproval(baseline_sha, r2.fingerprint, date.today(), True, True)
    for route, at in (("reference", 8), ("gui", 10)):
        quality_compare._run_route(r2, permit, route, tail, generation, play, clock=lambda: at)
    old_reference, old_gui = (root / "comparison" / f"{route}-result.json" for route in ("reference", "gui"))
    old_reference_sha, old_gui_sha = digest(old_reference), digest(old_gui)

    r3_root = outputs / PCM_COMPARISON_ROOT
    r3 = QualityPcmComparisonPlan(str(r3_root), plan, old_sha, manifest_pin, generation,
        r2.first_reference_start_sha256, r2.first_reference_result_sha256,
        baseline_pin, baseline_sha, r2.fingerprint, old_reference_sha, old_gui_sha)
    assert QualityPcmComparisonPlan.from_record(r3.record()).fingerprint == r3.fingerprint
    wrong = r3.record()
    wrong["comparison"]["gui_idle_seconds"] = 0
    with pytest.raises(TtsWorkerError):
        QualityPcmComparisonPlan.from_record(wrong)

    monkeypatch.setattr(quality_compare, "__file__", str(tmp_path / "app/s11/quality_compare.py"))
    monkeypatch.setattr(quality_compare, "check_root", lambda source: None)
    monkeypatch.setattr(quality_compare, "check_host", lambda candidate: None)
    monkeypatch.setattr(quality_compare, "repository_state", lambda: (execution, True))
    monkeypatch.setattr(quality_compare, "_verify_inventory", lambda bound, sha: None)
    monkeypatch.setattr(quality_compare, "HISTORICAL_WAV_SHA", metadata["sha256"])
    monkeypatch.setattr(quality_compare, "_generation", lambda source, sha: (tail, generation))
    monkeypatch.setattr(quality_players, "play_once", play)
    run_route = quality_compare._run_route

    def run_fake(candidate, approval, route, tail, digest, backend):
        return run_route(candidate, approval, route, tail, digest, backend,
                         clock=lambda: 20 if route == "reference" else 22)

    monkeypatch.setattr(quality_compare, "_run_route", run_fake)
    approve = QualityPlaybackApproval(execution, r3.fingerprint, date.today(), True, True)
    if fault == "tampered_baseline":
        old_gui.write_bytes(old_gui.read_bytes().replace(b'"position_ms":125', b'"position_ms":126'))
        with pytest.raises(TtsWorkerError, match="s29_baseline_unconfirmed"):
            quality_compare.run_approved_quality_playback(r3, approve, "reference")
        assert not r3_root.exists()
        assert played == [("reference", False), ("gui", False)]
        return

    with pytest.raises((OSError, TtsWorkerError)):
        quality_compare.run_approved_quality_playback(r3, approve, "gui")
    assert quality_compare.run_approved_quality_playback(r3, approve, "reference")["state"] == "PASS"
    if fault == "short_idle":
        with pytest.raises(TtsWorkerError, match="s29_playback_unconfirmed"):
            quality_compare.run_approved_quality_playback(r3, approve, "gui")
        assert quality_compare._record(r3_root / "comparison/gui-result.json")["state"] == "UNKNOWN"
    else:
        result = quality_compare.run_approved_quality_playback(r3, approve, "gui")
        assert result["state"] == "PASS" and result["observation"]["pcm_idle_at"] == 22.5
    assert played == [("reference", False), ("gui", False), ("reference", True), ("gui", True)]
    assert digest(old_reference) == old_reference_sha and digest(old_gui) == old_gui_sha
