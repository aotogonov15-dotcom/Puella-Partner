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
                                  check_generation_scope)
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
