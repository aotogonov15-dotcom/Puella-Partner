"""The single-reference trial is exercised with a generated WAV and silent leaves."""
from dataclasses import replace
from datetime import date
from hashlib import sha256
from importlib import util
import io
from pathlib import Path
import sys
import wave

import pytest

from app.normal.irodori_launch import canonical, synthetic_launch_spec
from app.normal.tts_worker import TtsWorkerError
from app.s11 import evidence, gate, gui_gate, gui_operator, reference_gate
from app.s11.entry import child_session
from scripts import prepare_s38_reference_demo as preparation
from synthetic_windows_privacy import privacy_for_root
from test_s11_operator import no_live_io, rows
from test_s27_gui import approval, drive, no_physical_player


def _wave(path, *, seconds=1, width=2):
    with wave.open(str(path), "wb") as target:
        target.setparams((1, width, 16000, 0, "NONE", "not compressed"))
        target.writeframes(bytes(16000 * seconds * width))


def _pin(path):
    raw = path.read_bytes()
    return gate.FilePin(str(path), len(raw), sha256(raw).hexdigest())


@pytest.fixture
def reference_plan(tmp_path):
    root = tmp_path / "single-reference"
    private = tmp_path / "single-reference-inputs"
    private.mkdir()
    reference = private / "reference.wav"
    _wave(reference)
    voice = _pin(reference)
    rights = private / "rights.json"
    gate.write_once(rights, dict(reference_sha256=voice.sha256, permission_confirmed=True,
        scope="local_one_line_generate_and_play_once", keep_until="2099-01-01"))
    inventory = tmp_path / "synthetic-inventory.json"
    gate.write_once(inventory, dict(synthetic=True))
    launch = synthetic_launch_spec(output_root=root / "chat/audio")
    launch = replace(launch, work_root=str(root / "runtime"), timeouts=replace(launch.timeouts, shutdown=10))
    base = gate.TrialPlan(launch, str(root), (),
        dict(name="synthetic GPU", uuid="synthetic-uuid", pci_bus_id="synthetic-pci"))
    return reference_gate.ReferenceGuiPlan(base, "01", disable_debug_heap=True,
        reference_file=voice, rights_record=_pin(rights), inventory=_pin(inventory), parent_python=launch.interpreter)


def test_reference_gui_saves_one_turn_and_releases_generated_wav(qapp, reference_plan):
    session = reference_gate.ReferenceSession(reference_plan)
    session.initialize()
    result, operator, _ = drive(qapp, session)
    assert result["state"] == "PASS" and result["real_playback"] == 0
    assert evidence.verify_pass_evidence(reference_plan, result)[0]["counts"]["prepare_voice"] == 1
    assert result["counts"]["generate"] == result["counts"]["playback"] == 1
    assert rows(session) == [("SUCCEEDED", reference_plan.user, reference_plan.assistant)]
    assert operator.controller.storage.physically_closed and operator.controller.audio.physically_closed
    assert not list(Path(reference_plan.root).rglob("*.wav"))
    reference_plan.reference_file.verify()


def _begin(session):
    plan = session.plan
    session.phase(dict(id="a", type="preload", output_dir=plan.launch.output_root, character_session_mode="explicit"))
    common = dict(runtime_generation="synth-runtime", character_session_id=plan.character_id)
    session.phase(dict(id="b", type="claim_character", character_voice={"kind": "base"}, **common))
    return common


@pytest.mark.parametrize("mistake", ["modified_wav", "different_path", "no_ref", "stale_handle", "second_prepare"])
def test_reference_parent_refuses_deviations(reference_plan, mistake):
    session = reference_gate.ReferenceSession(reference_plan)
    session.initialize()
    session.create_layout()
    common = _begin(session)
    path = Path(reference_plan.reference_file.path)
    if mistake == "modified_wav":
        _wave(path, seconds=2)
    ref = reference_plan.reference
    if mistake == "different_path":
        ref["files"] = [str(path.with_name("other.wav"))]
    prep = dict(id="c", type="prepare_voice", reference=ref, **common)
    if mistake in ("modified_wav", "different_path"):
        with pytest.raises(TtsWorkerError):
            session.phase(prep)
        assert session.failure and session.counts["prepare_voice"] == 0
        return
    session.phase(prep)
    handle, revision = "a" * 32, "b" * 64
    session.observe_reply(prep, dict(prepared_voice_id=handle, reference_revision=revision,
                                    runtime_generation="synth-runtime", cache_hit=False))
    frame = dict(id="d", type="generate", text=reference_plan.speech, settings=reference_plan.settings,
        prepared_voice_id=handle, reference=ref, reference_revision=revision,
        output_path=str(Path(reference_plan.launch.output_root) / "trial.wav"), **common)
    with pytest.raises(TtsWorkerError):
        if mistake == "second_prepare":
            session.phase(dict(prep, id="d"))
        else:
            frame.update(no_ref=True) if mistake == "no_ref" else frame.update(prepared_voice_id="c" * 32)
            session.phase(frame)
    assert session.failure and session.counts["generate"] == 0


def test_child_checks_new_proof_rights_and_rejects_fallback(reference_plan, monkeypatch):
    # Synthetic pins are deliberately incomplete for a real host. The test
    # substitutes only verification of host pins and keeps the child proof, frame,
    # reference path/hash and once-only checks in place.
    monkeypatch.setattr(reference_gate.ReferenceGuiPlan, "verify_pins", lambda self: self.verify_reference())
    source = approval(reference_plan, debug_heap_diagnostics_risk_accepted=True)
    auth = reference_gate.ApprovedReferenceGui(**vars(source), reference_permission_reviewed=True,
                                            retention_confirmed=True, windows_volume_confirmed=True)
    with pytest.raises(TtsWorkerError):
        gui_gate.validate_gui_approval(reference_plan, auth)
    with pytest.raises(TtsWorkerError):
        gate.require_live(reference_gate.ReferenceSession(reference_plan, live=True))
    parent = reference_gate.ReferenceSession(reference_plan, live=True)
    parent.initialize(auth)
    parent.create_layout()
    with pytest.raises(TtsWorkerError):
        child_session(io.BytesIO(canonical(parent.proof) + b"\n"), today=date.today())
    monkeypatch.setattr(reference_gate, "invocation_root", lambda: Path(reference_plan.root))
    monkeypatch.delenv("COMPUTERNAME", raising=False)
    invalid = dict(parent.proof, approval=dict(parent.proof["approval"], reference_permission_reviewed=False))
    with pytest.raises(TtsWorkerError):
        child_session(io.BytesIO(canonical(invalid) + b"\n"), today=date.today())
    child = child_session(io.BytesIO(canonical(parent.proof) + b"\n"), today=date.today())
    assert type(child) is reference_gate.ReferenceSession
    common = _begin(child)
    child.phase(dict(id="c", type="prepare_voice", reference=reference_plan.reference, **common), side="child")
    frame = dict(id="d", type="generate", text=reference_plan.speech, settings=reference_plan.settings,
        prepared_voice_id="a" * 32, output_path=str(Path(reference_plan.launch.output_root) / "trial.wav"), **common)
    assert parent.wire_frame(dict(frame, reference=reference_plan.reference, reference_revision="b" * 64)) == frame
    with pytest.raises(TtsWorkerError):
        child.phase(dict(frame, reference=reference_plan.reference, reference_revision="b" * 64), side="child")
    assert (child.counts["generate"], child.failure) == (0, "s11_request_refused")


@pytest.mark.parametrize("width,seconds", [(1, 1), (2, 31)])
def test_wav_metadata_rejects_outside_preflight_format(tmp_path, width, seconds):
    path = tmp_path / "reference.wav"
    _wave(path, width=width, seconds=seconds)
    with pytest.raises(TtsWorkerError, match="s38_reference_refused"):
        reference_gate.reference_format(path)


def test_rights_bind_the_exact_reference_and_exact_record_bytes(reference_plan):
    reference_plan.verify_rights()
    path = Path(reference_plan.rights_record.path)
    path.write_bytes(path.read_bytes().replace(b"2099-01-01", b"2099-01-02"))
    with pytest.raises(TtsWorkerError, match="s38_reference_rights_unconfirmed"):
        reference_plan.verify_rights()


@pytest.mark.parametrize("pytest_cache", [False, True])
@pytest.mark.parametrize("sequence", [False, True])
def test_only_the_preverified_added_cache_set_is_accepted(tmp_path, pytest_cache, sequence, monkeypatch):
    source = tmp_path / "fixture.py"
    source.write_text("assert (7 + 10) == 17\n", encoding="ascii")
    cache = Path(util.cache_from_source(str(source), optimization=""))
    if pytest_cache:
        cache = cache.with_name(cache.stem + "-pytest-9.1.1.pyc")
    cache.parent.mkdir()
    cache.write_bytes(b"opaque preverified cache fixture")
    expected_rows = [dict(_pin(cache).record(), links=1)]
    constant = "SEQUENCE_ADDED_CACHE_SET_SHA" if sequence else "ADDED_CACHE_SET_SHA"
    monkeypatch.setattr(preparation, constant, sha256(canonical(expected_rows)).hexdigest())
    assert preparation.pin_added_cache_set([tmp_path], set(), sequence=sequence) == expected_rows
    if sequence:
        with pytest.raises(TtsWorkerError, match="s38_cache_source_unconfirmed"):
            preparation.pin_added_cache_set([tmp_path], set())
    data = cache.read_bytes()
    cache.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    with pytest.raises(TtsWorkerError, match="s38_cache_source_unconfirmed"):
        preparation.pin_added_cache_set([tmp_path], set(), sequence=sequence)


@pytest.mark.skipif(sys.platform != "win32", reason="Reference copy uses Windows read custody")
def test_sequence_freeze_binds_separate_invocation_and_rights(tmp_path, reference_plan, monkeypatch):
    from app.s11 import managed_sequence_gate
    from app.services import emergency_files

    root = tmp_path / managed_sequence_gate.INVOCATION
    inbox = tmp_path / "synthetic-inbox"
    inbox.mkdir()
    source = inbox / "reference.wav"
    _wave(source)
    fingerprint = _pin(source)
    monkeypatch.setattr(managed_sequence_gate, "invocation_root", lambda: root)
    monkeypatch.setattr(preparation, "INBOX", inbox)
    monkeypatch.setattr(preparation, "clean_execution", lambda _: None)
    monkeypatch.setattr(preparation, "approved_baseline", lambda: (reference_plan, None))
    monkeypatch.setattr(preparation, "rebound_inventory", lambda *_, **__: dict(added_cache_checks={}))
    monkeypatch.setattr(preparation, "_verify_inventory", lambda *_: 1)
    monkeypatch.setattr(gui_gate.GuiPlaybackPlan, "verify_pins", lambda _: None)
    monkeypatch.setattr(emergency_files, "WindowsPrivacy", privacy_for_root(tmp_path))

    keep_until = "2099-01-01"
    args = ("a" * 40, source.name, fingerprint.sha256, fingerprint.bytes, keep_until)
    result = preparation.freeze(*args, sequence=True)
    frozen = root.with_name("s45-managed-voice-sequence-preparation")
    plan = managed_sequence_gate.ManagedSequencePlan.from_record(gate.decode(
        gate.read_bounded(frozen / "trial-plan.json")))
    assert Path(plan.root) == root and not root.exists()
    assert Path(plan.reference_file.path).parent == root.with_name(root.name + "-inputs")
    assert Path(plan.reference_file.path).read_bytes() == source.read_bytes()
    required_pins = {str(preparation.REPO / "app" / name) for name in managed_sequence_gate.REQUIRED_PINS}
    assert required_pins <= {item.path for item in plan.pins}
    assert gate.decode(gate.read_bounded(frozen / "binding.json")) == result
    assert result["plan_sha256"] == plan.fingerprint and result["user_approval_recorded"] is False
    rights = gate.decode(gate.read_bounded(plan.rights_record.path))
    assert rights == dict(reference_sha256=fingerprint.sha256, permission_confirmed=True,
                          scope=plan.reference_scope, keep_until=keep_until)
    assert rights["scope"] != reference_gate.ReferenceGuiPlan.reference_scope
    plan.verify_pins()
    with pytest.raises(TtsWorkerError, match="s38_preparation_occupied"):
        preparation.freeze(*args, sequence=True)


@pytest.mark.parametrize(("options", "error"), [
    (["--permission-confirmed", "--managed", "--sequence"], "not allowed with argument --managed"),
    (["--sequence"], "arguments are required: --permission-confirmed"),
])
def test_sequence_freeze_requires_exclusive_mode_and_permission(capsys, options, error):
    argv = ["freeze", "--execution-sha", "a" * 40, "--source-name", "reference.wav",
            "--source-sha256", "b" * 64, "--source-bytes", "42", "--keep-until", "2099-01-01"]
    with pytest.raises(SystemExit) as stopped:
        preparation.main([*argv, *options])
    assert stopped.value.code == 2
    assert error in capsys.readouterr().err
