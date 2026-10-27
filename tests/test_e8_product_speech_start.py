"""E8 regressions for the composed Product Speech start boundary."""

from pathlib import Path
from dataclasses import dataclass, replace
from threading import Barrier, Event, RLock, Thread
from types import SimpleNamespace

import pytest

from PySide6.QtWidgets import QApplication

from app.services.assistant_speech_pipeline import SpeechInteractionStatus
from app.models.character_activation import ActivationId, ExactActivationAdmission
from app.models.product_speech_start import ProductSpeechStartGate
from app.services.activation_owned_chat import ActivationOwnedChatRequestRegistry
from app.services.assistant_speech_pipeline import AssistantSpeechPipeline
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.character_session_manager import SessionBeginResult
from app.services.tts_service import (
    PreparedVoiceBinding,
    TtsPrepareResult,
    TtsService,
    VoiceReferenceSnapshot,
)
from test_e5_registered_speech_authority import _ready_request
from test_character_session import (
    RUNTIME,
    advance_to_prepare,
    make_binding,
    make_manager_environment,
    make_profile,
)
from test_assistant_speech_pipeline import FakePlaybackQueue, FakeTtsService


def test_e8_01_readiness_loss_at_final_chat_boundary_rejects_speech(
    qapp: QApplication,
) -> None:
    del qapp
    registry, request, pipeline, tts, _ = _ready_request("e8-readiness")
    gate = registry._coordinator.speech_start_gate
    gate.attach_session_source()
    session = _Session("e8-session")
    gate.bind_session(session)
    binding = _Binding(1, "runtime-1", session.character_session_id, "voice-1", "ref-1")
    gate.publish_realization(binding, 1)
    assert gate.publish_ready(request.activation, session, binding) is not None
    original = registry._is_authoritative_locked
    commit = registry.commit_if_authoritative
    in_final_commit = False

    def mark_final_commit(*args):
        nonlocal in_final_commit
        in_final_commit = True
        try:
            return commit(*args)
        finally:
            in_final_commit = False

    def revoke_during_final_check(candidate):
        valid = original(candidate)
        if in_final_commit:
            gate.revoke_session(session)
        return valid

    registry._is_authoritative_locked = revoke_during_final_check
    registry.commit_if_authoritative = mark_final_commit
    assert not pipeline.begin_interaction(
        request.request_id,
        chat_request=request,
        reference_audio=Path("voice.wav"),
    )
    assert pipeline.interaction_status(request.request_id) is None
    assert pipeline.current_interaction_id is None
    assert tts.requests == []


def test_e8_02_voice_authority_close_before_commit_rejects_speech(
    qapp: QApplication,
) -> None:
    del qapp
    registry, request, pipeline, tts, _ = _ready_request("e8-voice-close")
    original = registry._is_authoritative_locked
    commit = registry.commit_if_authoritative
    in_final_commit = False

    def mark_final_commit(*args):
        nonlocal in_final_commit
        in_final_commit = True
        try:
            return commit(*args)
        finally:
            in_final_commit = False

    def revoke_during_final_check(candidate):
        valid = original(candidate)
        if in_final_commit:
            request.activation.voice_authority.close()
        return valid

    registry._is_authoritative_locked = revoke_during_final_check
    registry.commit_if_authoritative = mark_final_commit
    assert not pipeline.begin_interaction(
        request.request_id,
        chat_request=request,
        reference_audio=Path("voice.wav"),
    )
    assert pipeline.interaction_status(request.request_id) is not SpeechInteractionStatus.ACTIVE
    assert tts.requests == []


@dataclass(frozen=True)
class _Binding:
    worker_generation: int
    runtime_generation: str
    character_session_id: str
    prepared_voice_id: str
    reference_revision: str


class _Session:
    def initialization_current(self) -> bool:
        return True  # Legacy fixture has no prepared-startup deadline.

    def __init__(self, session_id: str = "session-b1") -> None:
        self.character_session_id = session_id
        self.worker_generation = 1
        self.runtime_generation = "runtime-1"
        self.state = SimpleNamespace(value="initializing")
        self.neutral_binding = None

    def activate(self, binding: _Binding) -> None:
        self.neutral_binding = binding
        self.state = SimpleNamespace(value="active")


class _Voice:
    permits_voice = True

    def __init__(self, gate: ProductSpeechStartGate, activation_id: ActivationId):
        self._gate = gate
        self._activation_id = activation_id
        self._closed = False

    def close(self) -> None:
        with self._gate.lock:
            self._closed = True
            self._gate.revoke_attempt_readiness(self._activation_id)


class _Attempt:
    def __init__(self, gate: ProductSpeechStartGate, name: str = "b1") -> None:
        self.activation_id = ActivationId(name)
        self.admission = ExactActivationAdmission(self.activation_id)
        self.admission.open(self.activation_id)
        self.voice_authority = _Voice(gate, self.activation_id)
        self.has_authority = True
        self.plan = SimpleNamespace(
            character_id="same-character", display_name="Same", instructions="text"
        )


class _Coordinator:
    def __init__(self, gate: ProductSpeechStartGate, attempt: _Attempt) -> None:
        self.speech_start_gate = gate
        self.current = attempt

    def can_start_work(self, attempt: _Attempt) -> bool:
        return (
            self.current is attempt
            and attempt.has_authority
            and attempt.admission.is_open
        )


def _core_ready(name: str = "b1"):
    gate = ProductSpeechStartGate()
    attempt = _Attempt(gate, name)
    coordinator = _Coordinator(gate, attempt)
    gate.attach_session_source()
    gate.set_candidate(attempt)
    session = _Session(f"session-{name}")
    gate.bind_session(session)
    binding = _Binding(1, "runtime-1", session.character_session_id, "voice-1", "ref-1")
    gate.publish_realization(binding, 1)
    publication = gate.publish_ready(attempt, session, binding)
    assert publication is not None
    gate.set_current(attempt)
    registry = ActivationOwnedChatRequestRegistry(coordinator)  # type: ignore[arg-type]
    request = registry.accept(attempt, request_id=f"request-{name}")
    assert request is not None
    return gate, coordinator, attempt, session, binding, registry, request


def _start_core(rig, ownership: dict[str, object], expected: int) -> bool:
    gate, _coordinator, _attempt, _session, _binding, registry, request = rig

    def insert() -> bool:
        ownership["current"] = request.request_id
        ownership["interaction"] = request
        return True

    return registry.commit_if_authoritative(
        request, lambda: True, insert, expected
    )


def _revoke_core(kind: str, rig) -> None:
    gate, coordinator, attempt, session, binding, registry, request = rig
    if kind == "chat_release":
        assert registry.release(request)
    elif kind == "voice_close":
        attempt.voice_authority.close()
    elif kind == "readiness_loss":
        gate.revoke_session(session)
    elif kind == "admission_close":
        assert attempt.admission.close(attempt.activation_id)
    elif kind == "shutdown":
        gate.shutdown()
    elif kind == "supersession":
        replacement = _Attempt(gate, "b2")
        coordinator.current = replacement
        gate.set_current(replacement)
    elif kind == "runtime_loss":
        gate.revoke_realization()
    else:
        raise AssertionError(kind)


COMPETITORS = (
    "chat_release", "voice_close", "readiness_loss", "admission_close",
    "shutdown", "supersession", "runtime_loss",
)


@pytest.mark.parametrize("competitor", COMPETITORS)
@pytest.mark.parametrize("first", ["revocation", "commit"])
def test_e8_competing_winners(competitor: str, first: str) -> None:
    rig = _core_ready()
    expected = rig[0].snapshot_for_draft(rig[2])
    assert expected is not None
    ownership: dict[str, object] = {}
    if first == "revocation":
        _revoke_core(competitor, rig)
        assert not _start_core(rig, ownership, expected)
        assert ownership == {}
    else:
        assert _start_core(rig, ownership, expected)
        _revoke_core(competitor, rig)
        assert ownership == {
            "current": rig[6].request_id,
            "interaction": rig[6],
        }


def test_e8_06_same_character_old_publication_cannot_authorize_replacement() -> None:
    rig = _core_ready()
    gate, coordinator, old, _session, old_binding, registry, request = rig
    old_revision = gate.snapshot_for_draft(old)
    fresh = _Attempt(gate, "b2")
    assert fresh.plan.character_id == old.plan.character_id
    gate.set_current(None)
    gate.set_candidate(fresh)
    fresh_session = _Session("session-b2")
    gate.bind_session(fresh_session)
    coordinator.current = fresh
    assert gate.publish_ready(old, rig[3], old_binding) is None
    assert not _start_core(rig, {}, old_revision)
    assert not registry.is_authoritative(request)


def test_e8_09_binding_and_reference_revisions_are_exact() -> None:
    rig = _core_ready()
    gate, _coordinator, attempt, session, binding, *_ = rig
    revision = gate.snapshot_for_draft(attempt)
    assert gate.publish_realization(replace(binding), 1).revision == gate.realization.revision
    assert gate.snapshot_for_draft(attempt) == revision
    changed = _Binding(1, "runtime-1", session.character_session_id, "voice-2", "ref-2")
    gate.publish_realization(changed, 2)
    assert gate.readiness is None
    assert not _start_core(rig, {}, revision)


def test_e8_10_preparation_race_cannot_publish_ready() -> None:
    gate, _coordinator, attempt, session, binding, *_ = _core_ready()
    gate.revoke_realization()
    assert gate.publish_ready(attempt, session, binding) is None
    assert gate.readiness is None


def test_e8_20_queries_are_pure_and_retired_state_is_bounded() -> None:
    gate, _coordinator, attempt, session, _binding, *_ = _core_ready()
    revision = gate.revision
    publication = gate.readiness
    for _ in range(100):
        assert gate.revision == revision
        assert gate.readiness is publication
        assert gate.snapshot_for_draft(attempt) == revision
    gate.revoke_session(session)
    gate.revoke_realization()
    gate.set_current(None)
    assert gate.readiness is None
    assert gate.realization is None
    assert gate.publish_ready(attempt, session, publication.binding) is None


def test_e8_15_16_final_commit_has_r_g_a_order_and_no_policy_callback() -> None:
    rig = _core_ready()
    gate, coordinator, attempt, _session, _binding, registry, request = rig
    expected = gate.snapshot_for_draft(attempt)
    assert expected is not None
    held: list[str] = []
    observed: list[tuple[str, ...]] = []

    class RecordingLock:
        def __init__(self, name: str) -> None:
            self.name = name
            self.inner = RLock()

        def __enter__(self):
            self.inner.acquire()
            held.append(self.name)
            observed.append(tuple(held))
            return self

        def __exit__(self, *_args):
            assert held.pop() == self.name
            self.inner.release()

    registry._lock = RecordingLock("R")
    gate.lock = RecordingLock("G")
    attempt.admission._lock = RecordingLock("A")
    original_policy = coordinator.can_start_work

    def policy(candidate):
        assert not held, "policy callback ran under final commit protection"
        return original_policy(candidate)

    coordinator.can_start_work = policy

    def prepare() -> bool:
        assert not held
        return True

    def commit() -> bool:
        assert held == ["R", "G", "A"]
        return True

    assert registry.commit_if_authoritative(request, prepare, commit, expected)
    assert ("R", "G", "A") in observed
    assert held == []


def test_e8_17_preparation_can_finish_before_speech_readiness() -> None:
    gate = ProductSpeechStartGate()
    attempt = _Attempt(gate)
    gate.attach_session_source()
    gate.set_candidate(attempt)
    session = _Session()
    gate.bind_session(session)
    assert attempt.admission.is_open
    assert gate.readiness is None
    binding = _Binding(1, "runtime-1", session.character_session_id, "voice-1", "ref-1")
    gate.publish_realization(binding, 1)
    assert gate.publish_ready(attempt, session, binding) is not None


def test_e8_18_19_text_only_and_unbound_have_no_speech_authority() -> None:
    rig = _core_ready()
    gate, _coordinator, attempt, _session, _binding, registry, request = rig
    expected = gate.snapshot_for_draft(attempt)
    attempt.voice_authority.permits_voice = False
    assert not _start_core(rig, {}, expected)
    assert registry.release(request)
    assert not _start_core(rig, {}, expected)


def test_e8_05_pipeline_closure_at_final_boundary_rejects() -> None:
    registry, request, pipeline, tts, _ = _ready_request("e8-pipeline-close")
    original = registry._is_authoritative_locked
    in_final = False
    commit = registry.commit_if_authoritative

    def wrapped_commit(*args):
        nonlocal in_final
        in_final = True
        try:
            return commit(*args)
        finally:
            in_final = False

    def close_during_check(candidate):
        result = original(candidate)
        if in_final:
            pipeline.close_admission()
        return result

    registry.commit_if_authoritative = wrapped_commit
    registry._is_authoritative_locked = close_during_check
    assert not pipeline.begin_interaction(
        request.request_id,
        chat_request=request,
        reference_audio=Path("voice.wav"),
    )
    assert pipeline.current_interaction_id is None
    assert tts.requests == []


def _pending_real_session(tmp_path: Path):
    tts, manager = make_manager_environment(tmp_path)
    coordinator = CharacterActivationCoordinator()
    gate = coordinator.speech_start_gate
    tts.install_product_speech_start_gate = lambda attached: setattr(
        tts, "product_start_gate", attached
    )
    manager.attach_product_speech_start_gate(gate)
    plan = manager.resolve_activation(make_profile("a", "voice-a"))
    attempt = coordinator.reactivate(plan).attempt
    assert attempt is not None
    session = manager.reserve_session(plan)
    assert manager.bind_work_admission(
        session, attempt, coordinator.can_start_work
    )
    assert manager.begin_session(session) is SessionBeginResult.STARTED
    prepare_id = advance_to_prepare(tts, session)
    binding = make_binding(session)
    tts.prepared_voice_binding = binding
    gate.publish_realization(binding, 1)
    result = TtsPrepareResult(
        request_id=prepare_id,
        prepared_voice_id=binding.prepared_voice_id,
        runtime_generation=RUNTIME,
        reference_revision=binding.reference_revision,
        cache_hit=False,
        binding=binding,
        worker_generation=session.worker_generation or 1,
        character_session_id=session.character_session_id,
    )
    return tts, manager, coordinator, attempt, session, gate, result


def test_e8_10_real_manager_refuses_publication_after_source_loss(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qapp
    tts, manager, _coordinator, _attempt, session, gate, result = (
        _pending_real_session(tmp_path)
    )
    original = manager._activation_gate_open

    def revoke_after_validation(candidate, binding):
        valid = original(candidate, binding)
        if valid:
            gate.revoke_realization()
        return valid

    monkeypatch.setattr(manager, "_activation_gate_open", revoke_after_validation)
    tts.prepare_succeeded.emit(result)
    assert gate.readiness is None
    assert session.state.value != "active"


def test_e8_11_tts_source_loss_fences_speech_before_session_notification(
    qapp: QApplication, tmp_path: Path
) -> None:
    del qapp
    tts, manager, coordinator, attempt, session, gate, result = (
        _pending_real_session(tmp_path)
    )
    tts.prepare_succeeded.emit(result)
    assert gate.readiness is not None
    assert coordinator.commit(attempt).outcome.value == "committed"
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    request = registry.accept(attempt, request_id="e8-source-loss")
    assert request is not None
    speech_tts = FakeTtsService()
    pipeline = AssistantSpeechPipeline(
        speech_tts, FakePlaybackQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    # TTS source transition wins. The Session observer has not run yet and
    # still reports live callback readiness, so only the protected source
    # fact can prevent the Product Speech start.
    gate.revoke_realization()
    assert manager.session_readiness(session)
    assert not pipeline.begin_interaction(
        request.request_id, chat_request=request, reference_audio=Path("voice.wav")
    )
    assert pipeline.current_interaction_id is None
    assert speech_tts.requests == []


def test_e8_11_real_tts_revokes_source_before_binding_signal(
    qapp: QApplication, tmp_path: Path
) -> None:
    del qapp
    service = TtsService(tts_root=tmp_path, output_dir=tmp_path)
    gate = ProductSpeechStartGate()
    service.install_product_speech_start_gate(gate)
    binding = PreparedVoiceBinding(
        worker_generation=1,
        runtime_generation="runtime-1",
        prepared_voice_id="voice-1",
        reference_revision="ref-1",
        reference=VoiceReferenceSnapshot.create(tmp_path / "voice.wav", {}),
        character_session_id="session-1",
    )
    service._prepared_voice_binding = binding
    gate.publish_realization(binding, 1)
    source = service.product_speech_realization
    source_revision = gate.revision
    for _ in range(50):
        assert service.product_speech_realization is source
        assert gate.revision == source_revision
    observed: list[object] = []
    service.prepared_voice_binding_invalidated.connect(
        lambda _event: observed.append(gate.realization)
    )
    service._invalidate_prepared_voice_binding("test-source-loss")
    assert observed == [None]
    assert gate.realization is None
    gate.publish_realization(binding, 1)
    service.close_admission()
    assert gate.realization is None
    assert gate.publish_realization(binding, 1) is None


def test_e8_07_real_session_close_revokes_published_speech_readiness(
    qapp: QApplication, tmp_path: Path
) -> None:
    del qapp
    tts, manager, coordinator, attempt, session, gate, result = (
        _pending_real_session(tmp_path)
    )
    tts.prepare_succeeded.emit(result)
    assert gate.readiness is not None
    assert coordinator.commit(attempt).outcome.value == "committed"
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    request = registry.accept(attempt, request_id="e8-session-close")
    assert request is not None
    manager.close_session(session)
    assert gate.readiness is None
    assert not coordinator.can_start_speech(attempt)
    speech_tts = FakeTtsService()
    pipeline = AssistantSpeechPipeline(
        speech_tts, FakePlaybackQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    assert not pipeline.begin_interaction(
        request.request_id, chat_request=request, reference_audio=Path("voice.wav")
    )
    assert speech_tts.requests == []


@pytest.mark.parametrize("competitor", COMPETITORS)
@pytest.mark.parametrize("first", ["revocation", "commit"])
def test_e8_1400_controlled_start_races(competitor: str, first: str) -> None:
    for _ in range(100):
        rig = _core_ready()
        gate, _coordinator, attempt, _session, _binding, _registry, _request = rig
        expected = gate.snapshot_for_draft(attempt)
        assert expected is not None
        start_barrier = Barrier(3)
        winner_done = Event()
        results: dict[str, object] = {}
        ownership: dict[str, object] = {}

        def speech() -> None:
            start_barrier.wait()
            if first == "revocation":
                assert winner_done.wait(2)
            results["speech"] = _start_core(rig, ownership, expected)
            if first == "commit":
                winner_done.set()

        def revoke() -> None:
            start_barrier.wait()
            if first == "commit":
                assert winner_done.wait(2)
            _revoke_core(competitor, rig)
            if first == "revocation":
                winner_done.set()

        threads = (Thread(target=speech), Thread(target=revoke))
        for thread in threads:
            thread.start()
        start_barrier.wait()
        for thread in threads:
            thread.join(2)
            assert not thread.is_alive(), "Product Speech start deadlocked"
        assert results["speech"] is (first == "commit")
        assert ("interaction" in ownership) is (first == "commit")
        assert ("current" in ownership) is (first == "commit")
