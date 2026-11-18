"""S27末尾計測の承認・一回性・模擬終了を検証する。"""
from copy import deepcopy
from dataclasses import replace
from datetime import date
from io import BytesIO
from pathlib import Path

import pytest

from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.tts_worker import TtsWorkerError
from app.s11.entry import child_session
from app.s11.gate import (
    ApprovedTailDiagnostic, ApprovedTrial, TailDiagnosticPlan, TrialPlan, TrialSession,
    validate_approval,
)
from app.s11.gui_gate import GuiPlaybackPlan
from app.s11.operator import _run
from app.s11.transport import modelled_peer_factory
from test_s11_operator import load_evidence, no_live_io, rows


_EXECUTION_SHA = "a" * 40
_TODAY = date(2026, 11, 19)


@pytest.fixture
def tail_plan(tmp_path):
    root = tmp_path / "synthetic-tail"
    spec = replace(synthetic_launch_spec(output_root=root / "chat" / "audio"),
                   work_root=str(root / "runtime"))
    return TailDiagnosticPlan(spec, str(root), (), {
        "name": "synthetic GPU", "uuid": "synthetic-uuid", "pci_bus_id": "synthetic-pci",
    })


@pytest.fixture
def base_plan(tail_plan):
    return TrialPlan(tail_plan.launch, tail_plan.root, tail_plan.pins, tail_plan.gpu_record)


def _approval_fields(plan):
    return dict(execution_sha=_EXECUTION_SHA, plan_sha256=plan.fingerprint,
        approved_on=_TODAY, sony_personal_risk_accepted=True,
        gpu_metadata_confirmed=True, runtime_inventory_reviewed=True,
        local_runtime_network_trust_accepted=True, independent_review_passed=True)


def _tail_approval(plan, **changes):
    risks = dict(numeric_audio_tail_approved=True, debug_heap_diagnostics_risk_accepted=True)
    return ApprovedTailDiagnostic(**(_approval_fields(plan) | risks | changes))


def test_tail_plan_has_its_own_exact_schema_and_fixed_scope(tail_plan, base_plan):
    record = tail_plan.record()
    gui = GuiPlaybackPlan(base_plan, "01")
    assert record["schema"] == "puella-s27-audio-tail-diagnostic-v1"
    assert record["audio_tail"] == {
        "windows_ms": [50, 100, 200],
        "quiet_threshold_dbfs": -60,
        "stages": ["decoded", "trimmed", "watermarked", "wav"],
        "retain_unwatermarked_audio": False,
        "child_debug_heap": "disabled",
    }
    assert record["limits"] == base_plan.record()["limits"]
    assert record["limits"]["real_playback"] == 0
    assert record["settings"] == base_plan.record()["settings"]
    assert record["speech"] == base_plan.record()["speech"]
    assert tail_plan.environment == (base_plan.environment | {"_NO_DEBUG_HEAP": "1"})
    assert TailDiagnosticPlan.from_record(record).fingerprint == tail_plan.fingerprint
    assert len({tail_plan.fingerprint, base_plan.fingerprint, gui.fingerprint}) == 3
    for parser, wrong_record in (
        (TrialPlan, record), (GuiPlaybackPlan, record),
        (TailDiagnosticPlan, base_plan.record()), (TailDiagnosticPlan, gui.record()),
    ):
        with pytest.raises(TtsWorkerError):
            parser.from_record(wrong_record)
    assert not Path(tail_plan.root).exists()


@pytest.mark.parametrize("field, value", [
    ("windows_ms", [50, 100]),
    ("quiet_threshold_dbfs", -60.0),
    ("retain_unwatermarked_audio", 0),
    ("child_debug_heap", "enabled"),
    ("wav_output", "other"),
])
def test_tail_plan_rejects_changed_numeric_scope_or_storage(field, value, tail_plan):
    record = tail_plan.record()
    record["audio_tail"][field] = value
    with pytest.raises(TtsWorkerError):
        TailDiagnosticPlan.from_record(record)


def test_tail_parent_requires_distinct_typed_approval_without_creating_root(tail_plan, base_plan):
    def unread_state():
        pytest.fail("invalid approval reached the repository state check")

    rejected = (
        (tail_plan, ApprovedTrial(**_approval_fields(tail_plan))),
        (tail_plan, _tail_approval(tail_plan, numeric_audio_tail_approved=1)),
        (tail_plan, _tail_approval(tail_plan, debug_heap_diagnostics_risk_accepted=1)),
        (tail_plan, _tail_approval(tail_plan, debug_heap_diagnostics_risk_accepted=False)),
        (base_plan, _tail_approval(base_plan)),
    )
    for plan, approval in rejected:
        with pytest.raises(TtsWorkerError, match="^s11_not_authorized$"):
            validate_approval(plan, approval, today=_TODAY, state_reader=unread_state)
        assert not Path(plan.root).exists()

    approval = _tail_approval(tail_plan)
    assert validate_approval(tail_plan, approval, today=_TODAY,
        state_reader=lambda: (_EXECUTION_SHA, True)) is approval
    assert not Path(tail_plan.root).exists()


@pytest.fixture
def synthetic_handoff(tail_plan, monkeypatch):
    # Durable test files only. The global live gate and runtime stay closed.
    session = TrialSession(tail_plan, live=True, clock=lambda: 10.0)
    session.initialize(_tail_approval(tail_plan))
    verified = []
    monkeypatch.setattr(TailDiagnosticPlan, "verify_pins", lambda plan: verified.append(plan.fingerprint))
    return session.proof, Path(tail_plan.root) / "evidence", verified


def _child(proof):
    return child_session(BytesIO(canonical(proof) + b"\n"), clock=lambda: 11.0, today=_TODAY)


def test_tail_child_consumes_matching_proof_and_checks_pins_once(synthetic_handoff, tail_plan):
    proof, evidence, verified = synthetic_handoff
    assert proof["schema"] == "puella-s27-audio-tail-proof-v1"
    child = _child(proof)
    assert type(child.plan) is TailDiagnosticPlan
    assert child.plan.fingerprint == tail_plan.fingerprint
    assert child.counts == dict(start=1, preload=0, claim_character=0, generate=0, shutdown=0)
    assert (evidence / "child-start.json").read_bytes() == canonical({
        "plan": tail_plan.fingerprint, "nonce": proof["nonce"],
    }) + b"\n"
    with pytest.raises(FileExistsError):
        _child(proof)
    assert verified == [tail_plan.fingerprint]


@pytest.mark.parametrize("schema", ["puella-s11-proof-v1", "puella-s27-gui-proof-v1"])
def test_tail_child_refuses_other_proof_schema_before_pin_checks(synthetic_handoff, schema):
    proof, evidence, verified = synthetic_handoff
    wire = dict(proof, schema=schema)
    with pytest.raises(TtsWorkerError):
        _child(wire)
    assert verified == [] and not (evidence / "child-start.json").exists()


def test_tail_child_refuses_mismatched_durable_authority(synthetic_handoff):
    proof, evidence, verified = synthetic_handoff
    changed = deepcopy(proof)
    changed["approval"]["execution_sha"] = "b" * 40
    (evidence / "authority.json").write_bytes(canonical(changed) + b"\n")
    with pytest.raises(TtsWorkerError, match="^s11_plan_mismatch$"):
        _child(proof)
    assert verified == [] and not (evidence / "child-start.json").exists()


@pytest.mark.parametrize("field", [
    "numeric_audio_tail_approved", "debug_heap_diagnostics_risk_accepted",
])
def test_tail_child_refuses_numeric_approval_even_when_wire_and_durable_proof_match(synthetic_handoff, field):
    proof, evidence, verified = synthetic_handoff
    proof["approval"][field] = 1
    (evidence / "authority.json").write_bytes(canonical(proof) + b"\n")
    with pytest.raises(TtsWorkerError, match="^s11_not_authorized$"):
        _child(proof)
    assert verified == [] and not (evidence / "child-start.json").exists()


def test_missing_numeric_evidence_preserves_saved_turn_and_full_physical_close(tail_plan, qapp):
    session = TrialSession(tail_plan)
    session.initialize()
    peers = []

    def factory(spec):
        peer = modelled_peer_factory(session, spec)
        peers.append(peer)
        return peer

    result = _run(session, factory)
    assert result["state"] == "UNKNOWN"
    assert result["failure"] == "s27_audio_tail_unconfirmed"
    assert result["normal_exit"] is False and result["owner_retained"] is False
    assert not result["deadline_exceeded"]
    assert result["accepted_turns"] == result["sink_receipts"] == 1
    assert result["real_playback"] == 0
    assert result["counts"] == dict(start=1, worker=1, preload=1,
        claim_character=1, generate=1, shutdown=1)
    assert len(peers) == 1 and peers[0].returned
    assert rows(session) == [("SUCCEEDED", tail_plan.user, tail_plan.assistant)]

    closure = load_evidence(session, "closure.json")
    assert closure == result["closure"]
    assert closure["state"] == "UNKNOWN" and closure["failure"] == result["failure"]
    assert closure["controller_closed"] and closure["storage_closed"] and closure["audio_closed"]
    assert load_evidence(session, "result.json") == {
        key: value for key, value in result.items() if key != "closure"
    }
    assert not (Path(tail_plan.root) / "evidence/audio-tail.json").exists()
    assert not list(Path(tail_plan.launch.output_root).glob("*.wav"))


def test_pass_seals_numeric_evidence_against_later_change_or_loss(tail_plan, qapp, monkeypatch):
    from hashlib import sha256
    from app.s11.audio_tail_metrics import measure_wav
    from app.s11.evidence import publish_record, verify_pass_evidence
    from app.s11.operator import SafeSink

    session = TrialSession(tail_plan)
    session.initialize()
    marker = Path(tail_plan.root) / "evidence/audio-tail.json"
    original_play = SafeSink.play

    def play(self, path, **kwargs):
        assert original_play(self, path, **kwargs)
        # Simulate the child's numeric receipt from the same synthetic PCM.
        facts, digest, size = measure_wav(path)
        frames = facts["frames"]
        publish_record(marker, dict(schema="puella-s27-audio-tail-evidence-v1",
            plan=tail_plan.fingerprint, windows_ms=[50, 100, 200], quiet_threshold_dbfs=-60,
            trim=dict(predicted_latent_frames=float(frames), latent_frames=frames,
                      codec_hop_samples=1, target_samples=frames, flattening_latent_frame=0),
            stages={key: facts for key in ("decoded", "trimmed", "watermarked", "wav")},
            wav=dict(sha256=digest, file_bytes=size)))
        return True

    monkeypatch.setattr(SafeSink, "play", play)
    result = _run(session, lambda spec: modelled_peer_factory(session, spec))
    assert result["state"] == "PASS" and result["real_playback"] == 0
    assert result["closure"]["audio_tail_sha256"] == sha256(marker.read_bytes()).hexdigest()
    verify_pass_evidence(tail_plan, result)
    altered = load_evidence(session, "audio-tail.json")
    altered["stages"]["decoded"]["windows"]["50"]["peak_dbfs"] = -3.5
    marker.write_bytes(canonical(altered) + b"\n")
    with pytest.raises(TtsWorkerError, match="s11_final_evidence_unconfirmed"):
        verify_pass_evidence(tail_plan, result)
    marker.unlink()
    with pytest.raises(TtsWorkerError, match="s11_final_evidence_unconfirmed"):
        verify_pass_evidence(tail_plan, result)
