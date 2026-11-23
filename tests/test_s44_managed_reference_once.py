"""Exercise the added one-shot scope with only fixture audio and silent peers."""

from dataclasses import replace
from datetime import date
import io
from pathlib import Path

import pytest

from app.normal.irodori_launch import canonical
from app.normal.reference_audio import ReferenceResult
from app.normal.storage import NormalStore
from app.normal.tts_worker import TtsWorkerError
from app.s11 import evidence, gate, managed_reference_gate, reference_gate
from app.s11.entry import child_session
from app.s11.managed_reference_operator import _ManagedGuiOperator, run_approved_managed_reference_gui_trial
from app.s11.transport import trial_peer_factory
from test_s11_operator import no_live_io, rows
from test_s27_gui import approval, drive, no_physical_player
from test_s38_reference_gui import _begin, _wave, reference_plan


@pytest.fixture
def plan(reference_plan):
    return managed_reference_gate.ManagedReferenceGuiPlan(**vars(reference_plan))


def _fixture_registration(plan):
    registered = Path(plan.registered_pin.path)
    registered.parent.mkdir(parents=True)
    registered.write_bytes(Path(plan.reference_file.path).read_bytes())
    return registered


def _approval(plan, **changes):
    return reference_gate.ApprovedReferenceGui(**vars(approval(plan, debug_heap_diagnostics_risk_accepted=True)),
        **(dict(reference_permission_reviewed=True, retention_confirmed=True, windows_volume_confirmed=True) | changes))


def test_managed_gui_one_turn_one_prepared_handle_and_releases_only_generated_wav(qapp, plan):
    session = managed_reference_gate.ManagedReferenceSession(plan)
    session.initialize()
    result, operator, _ = drive(qapp, session, operator_type=_ManagedGuiOperator)
    assert result["state"] == "PASS" and result["real_playback"] == 0
    assert result["schema"] == managed_reference_gate.RESULT_PREFIX + "-result-v1"
    assert operator.controller.audio_backend == "managed-irodori"
    assert operator.controller.storage.physically_closed and operator.controller.audio.physically_closed
    assert session.counts == dict(start=1, worker=1, preload=1, claim_character=1, prepare_voice=1,
                                  generate=1, playback=1, shutdown=1)
    assert rows(session) == [("SUCCEEDED", plan.user, plan.assistant)]
    assert list(Path(plan.root).rglob("*.wav")) == [Path(plan.registered_pin.path)]
    assert evidence.verify_pass_evidence(plan, result)[0]["state"] == "PASS"
    plan.reference_file.verify()
    plan.verify_registered()
    _wave(Path(plan.registered_pin.path), seconds=2)
    with pytest.raises(TtsWorkerError, match="s11_final_evidence_unconfirmed"):
        evidence.verify_pass_evidence(plan, result)


def test_registration_holds_its_protected_directory_through_the_s40_write(qapp, plan, monkeypatch):
    from app.services.emergency_files import WindowsPrivacy

    class PrivateRegistration(_ManagedGuiOperator):
        def __init__(self, *args):
            super().__init__(*args)
            self.registration_privacy = WindowsPrivacy(strict_release=True)

    session = managed_reference_gate.ManagedReferenceSession(plan)
    session.initialize()
    directory = Path(plan.registered_pin.path).parent
    save = NormalStore.save_reference_audio

    def check_lease(store, *args):
        with pytest.raises(PermissionError):
            directory.rename(directory.with_name("replaced-registration"))
        return save(store, *args)

    monkeypatch.setattr(NormalStore, "save_reference_audio", check_lease)
    result, operator, _ = drive(qapp, session, operator_type=PrivateRegistration)
    assert result["state"] == "PASS" and result["real_playback"] == 0
    operator.registration_privacy.check(Path(plan.registered_pin.path).parent, directory=True)
    operator.registration_privacy.check(plan.registered_pin.path, directory=False)


@pytest.mark.parametrize("problem", ["wrong_path", "changed_bytes", "pending"])
def test_prepare_rejects_a_different_or_unconfirmed_managed_reference(plan, problem):
    session = managed_reference_gate.ManagedReferenceSession(plan)
    session.initialize()
    session.create_layout()
    path = _fixture_registration(plan)
    common = _begin(session)
    frame = dict(id="prepare", type="prepare_voice", reference=plan.reference, **common)
    if problem == "wrong_path":
        frame["reference"]["files"] = [plan.reference_file.path]
    elif problem == "changed_bytes":
        _wave(path, seconds=2)
    else:
        (path.parent / f".{plan.character_id}.pending").mkdir()
    with pytest.raises((TtsWorkerError, ValueError)):
        session.phase(frame)
    assert session.failure and session.counts["prepare_voice"] == 0


@pytest.mark.parametrize("problem", ["prepared_twice", "wrong_handle", "fallback_path", "generated_twice"])
def test_generation_cannot_prepare_again_fallback_or_send_a_second_clip(plan, problem):
    session = managed_reference_gate.ManagedReferenceSession(plan)
    session.initialize()
    session.create_layout()
    _fixture_registration(plan)
    common = _begin(session)
    prepared = dict(id="prepare", type="prepare_voice", reference=plan.reference, **common)
    session.phase(prepared)
    session.observe_reply(prepared, dict(prepared_voice_id="a" * 32, reference_revision="b" * 64,
                                         runtime_generation=common["runtime_generation"], cache_hit=False))
    frame = dict(id="generate", type="generate", text=plan.speech, settings=plan.settings,
                 output_path=str(Path(plan.launch.output_root) / "trial.wav"), prepared_voice_id="a" * 32, **common)
    if problem == "prepared_twice":
        frame = dict(prepared, id="second-prepare")
    elif problem == "wrong_handle":
        frame["prepared_voice_id"] = "c" * 32
    elif problem == "fallback_path":
        frame.update(reference=plan.reference, reference_revision="b" * 64)
    else:
        session.phase(frame)
        assert session.wire_frame(frame) == frame
        frame["id"] = "second-generate"
    with pytest.raises(TtsWorkerError):
        session.phase(frame)
    assert session.failure and session.counts["prepare_voice"] == 1
    assert session.counts["generate"] == int(problem == "generated_twice")


def test_old_schema_and_incomplete_approval_cannot_open_new_entry(plan, reference_plan, monkeypatch):
    monkeypatch.setattr(managed_reference_gate, "invocation_root", lambda: Path(plan.root))
    with pytest.raises(TtsWorkerError):
        run_approved_managed_reference_gui_trial(reference_plan, _approval(reference_plan))
    with pytest.raises(TtsWorkerError):
        run_approved_managed_reference_gui_trial(plan, _approval(plan, windows_volume_confirmed=False))
    assert not Path(plan.root).exists()
    with pytest.raises(TtsWorkerError):
        reference_gate.ReferenceGuiPlan.from_record(plan.record())


def test_child_requires_the_registered_copy_before_any_runtime_entry(plan, monkeypatch):
    monkeypatch.setattr(managed_reference_gate, "invocation_root", lambda: Path(plan.root))
    monkeypatch.setattr(managed_reference_gate.ManagedReferenceGuiPlan, "verify_pins",
                        lambda value: value.verify_reference())
    parent = managed_reference_gate.ManagedReferenceSession(plan, live=True)
    parent.initialize(_approval(plan))
    parent.create_layout()
    with pytest.raises(TtsWorkerError, match="s44_registered_reference_mismatch"):
        child_session(io.BytesIO(canonical(parent.proof) + b"\n"), today=date.today())


def test_s44_live_seam_requires_exact_active_scope_without_starting_a_child(plan, monkeypatch):
    session = managed_reference_gate.ManagedReferenceSession(plan, live=True)
    session.initialize(_approval(plan))
    with pytest.raises(TtsWorkerError, match="s11_not_authorized"):
        trial_peer_factory(session, plan.launch)
    monkeypatch.setattr(gate, "_active", session)
    peer = trial_peer_factory(session, plan.launch)
    assert peer.session is session and session.counts["worker"] == 1
    assert session.counts["preload"] == 0
    foreign = managed_reference_gate.ManagedReferenceSession(plan, live=True)
    with pytest.raises(TtsWorkerError, match="s11_not_authorized"):
        gate.require_live(foreign)


def test_s40_size_limit_is_enforced_before_freezing_reference(plan):
    oversized = replace(plan.reference_file, bytes=managed_reference_gate.MAX_BYTES + 1)
    with pytest.raises(TtsWorkerError, match="s44_reference_size_refused"):
        replace(plan, reference_file=oversized)


def test_failed_registration_retains_same_storage_owner_for_close_recheck(qapp, plan, monkeypatch):
    session = managed_reference_gate.ManagedReferenceSession(plan)
    session.initialize()
    calls = []
    close = NormalStore.close

    def fail_registration(store, *_):
        calls.append(("register", store))
        return ReferenceResult("unknown", "reference_unknown")

    def uncertain_close(store):
        calls.append(("close", store))
        return close(store) if len(calls) > 2 else False

    monkeypatch.setattr(NormalStore, "save_reference_audio", fail_registration)
    monkeypatch.setattr(NormalStore, "close", uncertain_close)

    def recheck(operator, _):
        controller = operator.controller
        if controller.state == "closing_unconfirmed" and len(calls) == 2:
            assert not controller.storage.physically_closed
            operator.window.retry_button.click()
            return True
        return False

    result, operator, _ = drive(qapp, session, action=recheck, operator_type=_ManagedGuiOperator)
    assert result["state"] == "UNKNOWN" and operator.controller.storage.physically_closed
    assert result["counts"]["generate"] == result["counts"].get("playback", 0) == 0
    assert not result["playback_events"]
    assert [action for action, _ in calls] == ["register", "close", "close"]
    assert all(owner is calls[0][1] for _, owner in calls)
