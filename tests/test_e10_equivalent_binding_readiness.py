"""E10 regressions for equivalent current TTS binding publication."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QProcess

from app.models.character_session import CharacterSessionState
from app.services.tts_service import (
    TtsGenerationResult,
    VoiceReferenceSnapshot,
)
from test_e8_product_speech_start import _Attempt, _Session, _core_ready, _start_core
from test_e9_product_source_fencing import _source_rig
from test_tts_service import (
    install_character_session_request_ids,
    make_real_character_manager,
    service_factory,
    wait_for_session_state,
    wait_for_signal_condition,
)


def test_e10_01_explicit_generation_keeps_ready_and_next_product_speech(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch, "e10-session", "e10-claim", "e10-prepare"
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    original = session.neutral_binding
    assert original is not None

    rig = _core_ready("e10-generation")
    gate, _coordinator, attempt, _old_session, _old_binding, _registry, _request = rig
    service.install_product_speech_start_gate(gate)
    gate.bind_session(session)
    assert gate.publish_ready(attempt, session, original) is not None
    ready = gate.readiness
    realization = gate.realization
    revision = gate.revision
    expected = gate.snapshot_for_draft(attempt)
    assert ready is not None and realization is not None and expected is not None

    results: list[TtsGenerationResult] = []
    service.generation_succeeded.connect(results.append)
    previous = original
    source_generation = service._source_generation
    for index in range(3):
        service.generate(
            "equivalent prepared realization",
            session.spec.neutral.reference_audio,
            session.spec.neutral.effective_settings(),
            request_id=f"e10-generation-{index}",
            character_session_id=session.character_session_id,
            runtime_generation=session.runtime_generation,
            worker_generation=session.worker_generation,
        )
        wait_for_signal_condition(
            service.generation_succeeded, lambda: len(results) == index + 1
        )
        replacement = service.prepared_voice_binding
        assert replacement is not None and replacement == original
        assert replacement is not previous
        assert gate.realization is realization
        assert gate.readiness is ready
        assert gate.revision == revision
        assert service._source_generation == source_generation
        assert gate.snapshot_for_draft(attempt) == expected
        assert service.discard_generated_output(
            results[index].request_id,
            reservation_key=results[index].reservation_key,
        )
        previous = replacement
    owned: dict[str, object] = {}
    assert _start_core(rig, owned, expected)
    assert owned["interaction"] is rig[6]


def _equivalent_install(service, worker, reference, binding, *, generation=None):
    return service._install_prepared_voice_binding(
        worker=worker,
        reference=reference,
        reference_epoch=service._reference_epoch,
        source_generation=generation,
        prepared_voice_id=binding.prepared_voice_id,
        runtime_generation=binding.runtime_generation,
        reference_revision=binding.reference_revision,
        character_session_id=binding.character_session_id,
        source="E10 equivalent generation",
    )


def test_e10_02_03_different_wrapper_and_same_object_do_not_churn(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qapp
    service, worker, reference, rig, original = _source_rig(tmp_path, monkeypatch)
    gate, _coordinator, attempt, *_ = rig
    fact, ready, revision = gate.realization, gate.readiness, gate.revision
    generation = service._source_generation
    wrapper = _equivalent_install(service, worker, reference, original)
    assert wrapper == original and wrapper is not original
    assert service._source_generation == generation
    assert gate.realization is fact and gate.readiness is ready
    assert gate.revision == revision
    assert gate.publish_realization(wrapper, service._reference_epoch, generation) is fact
    assert gate.publish_realization(wrapper, service._reference_epoch, generation) is fact
    assert service.is_prepared_voice_binding_current(replace(original))
    assert gate.revision == revision
    expected = gate.snapshot_for_draft(attempt)
    assert expected is not None and _start_core(rig, {}, expected)


def test_e10_04_05_06_07_08_changed_or_retired_source_rejects_equivalent(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del qapp
    for cause in ("reference", "worker", "runtime", "retired", "crash"):
        with monkeypatch.context() as patch:
            service, worker, reference, rig, old = _source_rig(tmp_path, patch)
            gate, _coordinator, attempt, *_ = rig
            generation = service._source_generation
            expected = gate.snapshot_for_draft(attempt)
            assert expected is not None
            if cause == "reference":
                service._activate_reference(
                    VoiceReferenceSnapshot.create(tmp_path / "changed.wav", {})
                )
            elif cause in {"worker", "retired"}:
                assert service._enter_generation_transition(worker) is not None
            elif cause == "runtime":
                assert service._observe_runtime_generation(worker, "runtime-2")
            else:
                service._on_process_error(worker, QProcess.ProcessError.Crashed)
            assert gate.realization is None and gate.readiness is None
            assert _equivalent_install(
                service, worker, reference, old, generation=generation
            ) is None
            assert gate.realization is None and gate.readiness is None
            assert not _start_core(rig, {}, expected)


def test_e10_09_10_11_exact_attempt_and_voice_authority(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qapp
    service, worker, reference, rig, old = _source_rig(tmp_path, monkeypatch)
    gate, coordinator, attempt, _session, _binding, registry, request = rig
    expected = gate.snapshot_for_draft(attempt)
    assert expected is not None
    attempt.voice_authority.permits_voice = False
    assert not _start_core(rig, {}, expected)
    attempt.voice_authority.permits_voice = True
    assert _start_core(rig, {}, expected)
    assert registry.release(request)
    assert not _start_core(rig, {}, expected)

    successor = _Attempt(gate, "e10-b2")
    assert successor.plan.character_id == attempt.plan.character_id
    gate.set_current(None)
    gate.set_candidate(successor)
    successor_session = _Session("session-e10-b2")
    gate.bind_session(successor_session)
    coordinator.current = successor
    assert _equivalent_install(service, worker, reference, old) == old
    assert gate.readiness is None
    assert gate.publish_ready(successor, successor_session, old) is None
    assert not _start_core(rig, {}, expected)


def test_e10_12_13_14_repetition_then_change_then_stale_callback(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qapp
    service, worker, reference, rig, old = _source_rig(tmp_path, monkeypatch)
    gate, _coordinator, attempt, *_ = rig
    initial_generation = service._source_generation
    initial_revision = gate.revision
    initial_ready = gate.readiness
    for _ in range(20):
        assert _equivalent_install(service, worker, reference, old) == old
        assert gate.readiness is initial_ready
        assert gate.revision == initial_revision
        assert service._source_generation == initial_generation
    expected = gate.snapshot_for_draft(attempt)
    assert expected is not None and _start_core(rig, {}, expected)
    service._activate_reference(
        VoiceReferenceSnapshot.create(tmp_path / "new-reference.wav", {})
    )
    assert gate.readiness is None and gate.realization is None
    assert gate.revision == initial_revision + 1
    assert _equivalent_install(
        service, worker, reference, old, generation=initial_generation
    ) is None
    assert gate.readiness is None and gate.realization is None
    assert not _start_core(rig, {}, expected)


def test_e10_15_16_queries_are_pure_and_committed_ownership_survives(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qapp
    service, worker, reference, rig, old = _source_rig(tmp_path, monkeypatch)
    gate, _coordinator, attempt, *_ = rig
    assert _equivalent_install(service, worker, reference, old) == old
    events: list[object] = []
    service.prepared_voice_binding_invalidated.connect(events.append)
    revision, ready, fact = gate.revision, gate.readiness, gate.realization
    expected = gate.snapshot_for_draft(attempt)
    assert expected is not None
    for _ in range(50):
        assert service.prepared_voice_binding == old
        assert service.is_prepared_voice_binding_current(replace(old))
        assert gate.readiness is ready and gate.realization is fact
        assert gate.snapshot_for_draft(attempt) == expected
    assert gate.revision == revision and events == []
    owned: dict[str, object] = {}
    assert _start_core(rig, owned, expected)
    service._activate_reference(
        VoiceReferenceSnapshot.create(tmp_path / "after-commit.wav", {})
    )
    assert owned["interaction"] is rig[6]
    assert not _start_core(rig, {}, expected)


def test_e10_1200_controlled_binding_and_fencing_transitions(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qapp
    transitions = valid_starts = stale_starts = resurrections = 0
    text_only_starts = post_close_starts = post_crash_starts = 0
    partial_ownership = cleanup_failures = 0
    for index in range(60):
        with monkeypatch.context() as patch:
            service, worker, reference, rig, old = _source_rig(tmp_path, patch)
            gate, _coordinator, attempt, _session, _binding, registry, request = rig
            fact, ready, revision = gate.realization, gate.readiness, gate.revision
            generation = service._source_generation
            expected = gate.snapshot_for_draft(attempt)
            assert expected is not None
            assert _equivalent_install(service, worker, reference, old) == old
            transitions += 1
            assert gate.publish_realization(old, service._reference_epoch, generation) is fact
            transitions += 1
            assert _equivalent_install(service, worker, reference, old) == old
            transitions += 1
            assert gate.realization is fact and gate.readiness is ready
            assert gate.revision == revision and service._source_generation == generation
            owned: dict[str, object] = {}
            if _start_core(rig, owned, expected):
                valid_starts += 1
            transitions += 1
            if owned.get("interaction") is not request:
                partial_ownership += 1
            service._activate_reference(
                VoiceReferenceSnapshot.create(tmp_path / f"changed-{index}.wav", {})
            )
            transitions += 1
            if _equivalent_install(
                service, worker, reference, old, generation=generation
            ) is not None or gate.realization is not None or gate.readiness is not None:
                resurrections += 1
            transitions += 1
            if _start_core(rig, {}, expected):
                stale_starts += 1
            transitions += 1
            if not registry.release(request):
                cleanup_failures += 1
            transitions += 1

        with monkeypatch.context() as patch:
            service, worker, reference, rig, old = _source_rig(tmp_path, patch)
            generation = service._source_generation
            assert service._enter_generation_transition(worker) is not None
            transitions += 1
            if _equivalent_install(
                service, worker, reference, old, generation=generation
            ) is not None or rig[0].readiness is not None:
                resurrections += 1
            transitions += 1

        with monkeypatch.context() as patch:
            service, worker, reference, rig, old = _source_rig(tmp_path, patch)
            generation = service._source_generation
            assert service._observe_runtime_generation(worker, "new-runtime")
            transitions += 1
            if _equivalent_install(
                service, worker, reference, old, generation=generation
            ) is not None or rig[0].readiness is not None:
                resurrections += 1
            transitions += 1

        with monkeypatch.context() as patch:
            service, worker, reference, rig, old = _source_rig(tmp_path, patch)
            expected = rig[0].snapshot_for_draft(rig[2])
            generation = service._source_generation
            service._on_process_error(worker, QProcess.ProcessError.Crashed)
            transitions += 1
            if _equivalent_install(
                service, worker, reference, old, generation=generation
            ) is not None or rig[0].readiness is not None:
                resurrections += 1
            transitions += 1
            if _start_core(rig, {}, expected):
                post_crash_starts += 1
            transitions += 1

        with monkeypatch.context() as patch:
            service, worker, reference, rig, old = _source_rig(tmp_path, patch)
            gate, coordinator, attempt, *_ = rig
            old_expected = gate.snapshot_for_draft(attempt)
            successor = _Attempt(gate, f"e10-stress-b2-{index}")
            gate.set_current(None)
            gate.set_candidate(successor)
            gate.bind_session(_Session(f"e10-stress-session-b2-{index}"))
            coordinator.current = successor
            transitions += 1
            assert _equivalent_install(service, worker, reference, old) == old
            transitions += 1
            if gate.readiness is not None or _start_core(rig, {}, old_expected):
                resurrections += 1

        with monkeypatch.context() as patch:
            service, _worker, _reference, rig, _old = _source_rig(tmp_path, patch)
            gate, _coordinator, attempt, *_ = rig
            expected = gate.snapshot_for_draft(attempt)
            attempt.voice_authority.permits_voice = False
            if _start_core(rig, {}, expected):
                text_only_starts += 1
            transitions += 1
            attempt.voice_authority.permits_voice = True
            if _start_core(rig, {}, expected):
                valid_starts += 1
            transitions += 1
            service.close_admission()
            gate.shutdown()
            transitions += 1
            if _start_core(rig, {}, expected):
                post_close_starts += 1
            transitions += 1
            assert gate.readiness is None and gate.realization is None

    assert transitions == 60 * 21 == 1260
    assert valid_starts == 120
    assert (
        stale_starts
        == resurrections
        == text_only_starts
        == post_close_starts
        == post_crash_starts
        == partial_ownership
        == cleanup_failures
        == 0
    )
