"""E9 exact-source and real AppClose interleavings."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Thread
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QProcess
from PySide6.QtWidgets import QApplication

from app.services.app_close_coordinator import AppCloseState
from app.services.tts_service import (
    PREPARED_VOICE_CAPABILITY,
    TtsService,
    VoiceReferenceSnapshot,
    _WorkerGenerationRecord,
    _WorkerLifecycle,
)
from test_app_close_coordinator import make_harness
from test_e8_product_speech_start import _core_ready, _start_core


def _source_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    rig = _core_ready("e9")
    gate, _coordinator, attempt, session, _old, _registry, _request = rig
    service = TtsService(tts_root=tmp_path, output_dir=tmp_path)
    service.install_product_speech_start_gate(gate)
    worker = _WorkerGenerationRecord(1, service._process)
    worker.lifecycle = _WorkerLifecycle.RUNNING
    worker.capability_negotiation_complete = True
    worker.capabilities = frozenset({PREPARED_VOICE_CAPABILITY})
    worker.runtime_generation = "runtime-1"
    worker.character_session_id = session.character_session_id
    service._current_worker = worker
    service._worker_generation = 1
    monkeypatch.setattr(
        service, "_owns_current_runtime", lambda candidate: candidate is worker
    )
    reference = VoiceReferenceSnapshot.create(tmp_path / "voice.wav", {})
    service._intended_reference = reference
    service._reference_epoch = 1
    old = service._install_prepared_voice_binding(
        worker=worker,
        reference=reference,
        reference_epoch=1,
        prepared_voice_id="old",
        runtime_generation="runtime-1",
        reference_revision="old-ref",
        character_session_id=session.character_session_id,
        source="test",
    )
    assert old is not None
    session.neutral_binding = old
    assert gate.publish_ready(attempt, session, old) is not None
    return service, worker, reference, rig, old


def _install(service, worker, reference, *, voice="new", source_generation=None):
    return service._install_prepared_voice_binding(
        worker=worker,
        reference=reference,
        reference_epoch=service._reference_epoch,
        source_generation=source_generation,
        prepared_voice_id=voice,
        runtime_generation=worker.runtime_generation,
        reference_revision=f"{voice}-ref",
        character_session_id=worker.character_session_id,
        source="E9",
    )


def test_e9_01_binding_replacement_and_fact_are_one_transition(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qapp
    service, worker, reference, rig, old = _source_rig(tmp_path, monkeypatch)
    gate, _coordinator, attempt, _session, *_ = rig
    old_revision = gate.snapshot_for_draft(attempt)
    assert old_revision is not None
    entered = Event()
    release = Event()
    original = gate.publish_realization

    def pause_publication(*args):
        # The real TTS binding remains old until the protected fact changes.
        assert service._prepared_voice_binding is old
        entered.set()
        assert release.wait(2)
        return original(*args)

    monkeypatch.setattr(gate, "publish_realization", pause_publication)
    installed: list[object] = []
    installer = Thread(target=lambda: installed.append(_install(service, worker, reference)))
    installer.start()
    assert entered.wait(2)
    owned: dict[str, object] = {}
    starts: list[bool] = []
    speech = Thread(target=lambda: starts.append(_start_core(rig, owned, old_revision)))
    speech.start()
    release.set()
    installer.join(2)
    speech.join(2)
    assert not installer.is_alive() and not speech.is_alive()
    assert installed[0] is not None
    assert service._prepared_voice_binding == gate.realization.binding
    assert gate.realization.source_generation == service._source_generation
    assert starts == [False]
    assert owned == {}


def test_e9_02_03_04_stale_installer_cannot_cross_source_transitions(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qapp
    for winner in ("retirement", "reference", "runtime"):
        with monkeypatch.context() as patch:
            service, worker, reference, rig, _old = _source_rig(tmp_path, patch)
            gate = rig[0]
            validated_generation = service._source_generation
            entered = Event()
            release = Event()
            original_owns = service._owns_current_runtime

            def pause_preflight(candidate):
                result = original_owns(candidate)
                entered.set()
                assert release.wait(2)
                return result

            patch.setattr(service, "_owns_current_runtime", pause_preflight)
            results: list[object] = []
            installer = Thread(target=lambda: results.append(
                _install(service, worker, reference, source_generation=validated_generation)
            ))
            installer.start()
            assert entered.wait(2)
            patch.setattr(service, "_owns_current_runtime", original_owns)
            if winner == "retirement":
                assert service._enter_generation_transition(worker) is not None
            elif winner == "reference":
                service._activate_reference(
                    VoiceReferenceSnapshot.create(tmp_path / "changed.wav", {})
                )
            else:
                assert service._observe_runtime_generation(worker, "runtime-2")
            release.set()
            installer.join(2)
            assert not installer.is_alive()
            assert results == [None]
            assert gate.readiness is None
            assert gate.realization is None
            assert service._source_generation != validated_generation
            if winner != "retirement":
                assert _install(
                    service, worker, service._intended_reference, voice="retired"
                ) is None

            # A later exact generation can publish a new realization and READY.
            if winner == "reference":
                reference = service._intended_reference
            assert reference is not None
            worker = _WorkerGenerationRecord(2, service._process)
            worker.lifecycle = _WorkerLifecycle.RUNNING
            worker.capability_negotiation_complete = True
            worker.capabilities = frozenset({PREPARED_VOICE_CAPABILITY})
            worker.runtime_generation = "runtime-2"
            worker.character_session_id = rig[3].character_session_id
            service._current_worker = worker
            service._worker_generation = 2
            service._generation_transition = None
            service._source_retired_worker = None
            patch.setattr(
                service, "_owns_current_runtime", lambda candidate: candidate is worker
            )
            recovered = _install(service, worker, reference, voice="recovered")
            assert recovered is not None
            assert gate.realization.binding == recovered
            session = rig[3]
            session.neutral_binding = recovered
            session.worker_generation = worker.generation
            session.runtime_generation = worker.runtime_generation
            assert gate.publish_ready(rig[2], session, recovered) is not None


def test_e9_05_06_07_connected_crash_fences_before_finished(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qapp
    service, worker, _reference, rig, old = _source_rig(tmp_path, monkeypatch)
    gate, _coordinator, attempt, _session, *_ = rig
    expected = gate.snapshot_for_draft(attempt)
    assert expected is not None
    old_process = QProcess()
    stale = _WorkerGenerationRecord(0, old_process)
    service._connect_process(stale)
    old_process.errorOccurred.emit(QProcess.ProcessError.Crashed)
    assert gate.realization is not None
    assert gate.readiness is not None

    service._connect_process(worker)
    worker.process.errorOccurred.emit(QProcess.ProcessError.Crashed)
    assert gate.realization is None
    assert gate.readiness is None
    assert service.prepared_voice_binding is None
    assert service._prepared_voice_binding is old
    assert worker.lifecycle is _WorkerLifecycle.RUNNING
    assert not worker.authoritatively_finalized
    assert not _start_core(rig, {}, expected)

    # A committed insertion remains owned when the connected crash wins later.
    fresh_service, fresh_worker, _reference, fresh, _binding = _source_rig(
        tmp_path, monkeypatch
    )
    fresh_service._connect_process(fresh_worker)
    fresh_expected = fresh[0].snapshot_for_draft(fresh[2])
    owned: dict[str, object] = {}
    assert _start_core(fresh, owned, fresh_expected)
    fresh_worker.process.errorOccurred.emit(QProcess.ProcessError.Crashed)
    assert fresh[0].realization is None
    assert owned["interaction"] is fresh[6]


def test_e9_12_13_getter_is_observational_and_invalidation_is_explicit(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qapp
    service, worker, _reference, rig, old = _source_rig(tmp_path, monkeypatch)
    gate = rig[0]
    notifications: list[object] = []
    service.prepared_voice_binding_invalidated.connect(notifications.append)
    revision = gate.revision
    assert service.is_prepared_voice_binding_current(replace(old))
    for _ in range(20):
        assert service.prepared_voice_binding == old
    assert gate.revision == revision and notifications == []

    service._on_process_error(worker, QProcess.ProcessError.Crashed)
    revision = gate.revision
    for _ in range(20):
        assert service.prepared_voice_binding is None
    assert gate.revision == revision and notifications == []
    service._invalidate_prepared_voice_binding("worker exited")
    assert len(notifications) == 1
    revision = gate.revision
    for _ in range(20):
        assert service.prepared_voice_binding is None
    assert gate.revision == revision and len(notifications) == 1


def test_e9_13_reference_change_explicitly_invalidates(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qapp
    service, _worker, _reference, rig, _old = _source_rig(tmp_path, monkeypatch)
    notifications: list[object] = []
    service.prepared_voice_binding_invalidated.connect(notifications.append)
    service._activate_reference(
        VoiceReferenceSnapshot.create(tmp_path / "replacement.wav", {})
    )
    assert service.prepared_voice_binding is None
    assert rig[0].realization is None
    assert len(notifications) == 1


def test_e9_08_pause_after_real_appclose_latch(
    qapp: QApplication
) -> None:
    rig = _core_ready("e9-pause-close")
    gate, _coordinator, attempt, *_ = rig
    expected = gate.snapshot_for_draft(attempt)
    assert expected is not None
    harness = make_harness(qapp)
    harness.window.activation_coordinator = SimpleNamespace(speech_start_gate=gate)
    latched = Event()
    release = Event()
    original_close = harness.pipeline.close_admission

    def pause_first_closer():
        assert harness.coordinator.state is AppCloseState.DRAINING
        latched.set()
        assert release.wait(2)
        original_close()

    harness.pipeline.close_admission = pause_first_closer
    closer = Thread(target=harness.coordinator.request_close)
    closer.start()
    assert latched.wait(2)
    assert not _start_core(rig, {}, expected)
    release.set()
    closer.join(2)
    assert not closer.is_alive()
    harness.scheduler.run_all()
    assert harness.window.close_calls == harness.app.quit_calls == 1


@pytest.mark.parametrize("first", ["close", "speech"])
def test_e9_08_11_real_appclose_latch_and_callback_reentry(
    qapp: QApplication, first: str
) -> None:
    rig = _core_ready(f"e9-appclose-{first}")
    gate, _coordinator, attempt, _session, _binding, _registry, _request = rig
    expected = gate.snapshot_for_draft(attempt)
    assert expected is not None
    harness = make_harness(qapp)
    harness.window.activation_coordinator = SimpleNamespace(speech_start_gate=gate)
    owned: dict[str, object] = {}
    callbacks: list[bool] = []
    original_close = harness.pipeline.close_admission

    def reentrant_close():
        callbacks.append(_start_core(rig, owned, expected))
        original_close()

    harness.pipeline.close_admission = reentrant_close
    if first == "speech":
        assert _start_core(rig, owned, expected)
    harness.coordinator.request_close()
    assert harness.coordinator.state is AppCloseState.DRAINING
    assert gate.snapshot_for_draft(attempt) is None
    assert not _start_core(rig, owned, expected)
    assert callbacks == [False]
    assert ("interaction" in owned) is (first == "speech")
    harness.scheduler.run_all()
    assert harness.window.close_calls == 1
    assert harness.app.quit_calls == 1


@pytest.mark.parametrize("first", ["close", "speech"])
def test_e9_200_controlled_real_appclose_overlaps(
    qapp: QApplication, first: str
) -> None:
    for index in range(100):
        rig = _core_ready(f"e9-close-{first}-{index}")
        gate, _coordinator, attempt, *_ = rig
        expected = gate.snapshot_for_draft(attempt)
        assert expected is not None
        harness = make_harness(qapp)
        harness.window.activation_coordinator = SimpleNamespace(speech_start_gate=gate)
        start = Barrier(2)
        winner_done = Event()
        owned: dict[str, object] = {}
        result: list[bool] = []

        def speech_start():
            start.wait()
            if first == "close":
                assert winner_done.wait(2)
            result.append(_start_core(rig, owned, expected))
            if first == "speech":
                winner_done.set()

        thread = Thread(target=speech_start)
        thread.start()
        start.wait()
        if first == "speech":
            assert winner_done.wait(2)
        harness.coordinator.request_close()
        if first == "close":
            winner_done.set()
        thread.join(2)
        assert not thread.is_alive()
        assert result == [first == "speech"]
        assert ("interaction" in owned) is (first == "speech")
        harness.scheduler.run_all()
        assert harness.window.close_calls == harness.app.quit_calls == 1


@pytest.mark.parametrize("first", ["crash", "speech"])
def test_e9_200_controlled_connected_crash_overlaps(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    del qapp
    for index in range(100):
        service, worker, _reference, rig, _binding = _source_rig(
            tmp_path, monkeypatch
        )
        service._connect_process(worker)
        expected = rig[0].snapshot_for_draft(rig[2])
        assert expected is not None
        start = Barrier(2)
        winner_done = Event()
        owned: dict[str, object] = {}
        result: list[bool] = []

        def speech_start():
            start.wait()
            if first == "crash":
                assert winner_done.wait(2)
            result.append(_start_core(rig, owned, expected))
            if first == "speech":
                winner_done.set()

        thread = Thread(target=speech_start)
        thread.start()
        start.wait()
        if first == "speech":
            assert winner_done.wait(2)
        worker.process.errorOccurred.emit(QProcess.ProcessError.Crashed)
        if first == "crash":
            winner_done.set()
        thread.join(2)
        assert not thread.is_alive()
        assert result == [first == "speech"]
        assert ("interaction" in owned) is (first == "speech")
        assert rig[0].realization is None
