from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Signal

from app.models.character_profile import (
    CharacterLoraCompatibility,
    CharacterLoraConfig,
    CharacterProfile,
)
from app.models.character_session import (
    CharacterPreloadAttemptPhase,
    CharacterSession,
    CharacterSessionFailure,
    CharacterSessionSpec,
    CharacterSessionState,
)
from app.models.voice_profile import ResolvedNeutralVoiceProfile, freeze_mapping
from app.services.character_session_manager import (
    CharacterSessionManager,
    CloseRequestResult,
    SessionBeginResult,
)
from app.services.tts_service import (
    PreparedVoiceBinding,
    TtsCharacterClaimFailure,
    TtsCharacterClaimResult,
    TtsPreloadAcceptance,
    TtsPreloadCancellation,
    TtsPreloadFailure,
    TtsPreloadPhysicalState,
    TtsPreloadResult,
    TtsPreloadWorkerMaterialized,
    TtsPrepareResult,
    TtsPreparedVoiceBindingInvalidated,
    TtsRuntimeLost,
    TtsRuntimeRetired,
    VoiceReferenceSnapshot,
)
from app.services.voice_profile_loader import VoiceProfileLoader

RUNTIME = "1" * 32


def neutral(reference: Path) -> ResolvedNeutralVoiceProfile:
    return ResolvedNeutralVoiceProfile(
        reference.resolve(),
        freeze_mapping({"max_ref_seconds": 20.0}),
        freeze_mapping({"seed": 7}),
    )


def make_spec(reference: Path, character_id: str = "a") -> CharacterSessionSpec:
    return CharacterSessionSpec.create(
        character_id=character_id,
        voice_profile_id=f"voice-{character_id}",
        voice_profile_revision=1,
        neutral=neutral(reference),
    )


def make_binding(session: CharacterSession) -> PreparedVoiceBinding:
    reference = VoiceReferenceSnapshot.create(
        session.spec.neutral.reference_audio,
        session.spec.neutral.effective_settings(),
    )
    return PreparedVoiceBinding(
        worker_generation=session.worker_generation or 1,
        runtime_generation=session.runtime_generation or RUNTIME,
        prepared_voice_id="a" * 32,
        reference_revision="b" * 64,
        reference=reference,
        character_session_id=session.character_session_id,
    )


def test_every_session_attempt_gets_a_fresh_opaque_id(tmp_path: Path) -> None:
    reference = tmp_path / "voice.wav"
    attempts = [make_spec(reference, value) for value in ("a", "a", "b", "a")]
    ids = [attempt.character_session_id for attempt in attempts]
    assert len(set(ids)) == len(ids)
    assert ids[0] != ids[1]
    assert ids[0] != ids[-1]


def test_initializing_is_not_speech_ready_and_active_is_ready(tmp_path: Path) -> None:
    session = CharacterSession(make_spec(tmp_path / "voice.wav"))
    assert not session.can_accept_speech
    with pytest.raises(RuntimeError, match="not closing or terminal"):
        session.finish_retirement()
    assert not session.runtime_retirement_complete
    session.worker_generation = 1
    session.runtime_generation = RUNTIME
    session.activate(make_binding(session))
    assert session.can_accept_speech


def test_failed_and_closed_sessions_cannot_revive(tmp_path: Path) -> None:
    failed = CharacterSession(make_spec(tmp_path / "voice-a.wav"))
    failed.fail_without_runtime(CharacterSessionFailure("bad", "profile"))
    assert failed.state is CharacterSessionState.FAILED
    assert not failed.runtime_retirement_complete
    with pytest.raises(RuntimeError, match="cannot activate"):
        failed.activate(make_binding(failed))
    failed.finish_retirement()
    assert failed.runtime_retirement_complete

    closed = CharacterSession(make_spec(tmp_path / "voice-b.wav"))
    closed.begin_closing()
    closed.finish_retirement()
    with pytest.raises(RuntimeError, match="cannot activate"):
        closed.activate(make_binding(closed))


class FakeTtsService(QObject):
    def initialization_source_current(self):
        return True  # No real source or execution permission in this test double.

    def startup_metrics(self, generation):
        return None

    preload_succeeded = Signal(object)
    preload_failed = Signal(object)
    preload_cancelled = Signal(object)
    preload_worker_materialized = Signal(object)
    character_claim_succeeded = Signal(object)
    character_claim_failed = Signal(object)
    character_claim_cancelled = Signal(object)
    prepare_succeeded = Signal(object)
    prepare_failed = Signal(object)
    prepare_cancelled = Signal(object)
    runtime_lost = Signal(object)
    runtime_retired = Signal(object)
    prepared_voice_binding_invalidated = Signal(object)
    admission_closed = Signal()
    shutdown_started = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.preload_calls: list[dict[str, object]] = []
        self.retire_preload_calls: list[dict[str, object]] = []
        self.claim_calls: list[dict[str, object]] = []
        self.prepare_calls: list[dict[str, object]] = []
        self.prepare_retire_calls: list[dict[str, object]] = []
        self.retire_calls: list[dict[str, object]] = []
        self.sync_claim_failure = False
        self.sync_retirement = False
        self.next_worker_generation: int | None = 1
        self.preload_hook: Callable[[str], None] | None = None
        self.retire_preload_hook: Callable[[str], None] | None = None
        self.retire_preload_worker_generation: int | None = None
        self.is_closing = False
        self.accepts_new_requests = True
        self.worker_generation = 0
        self.runtime_generation: str | None = None
        self.character_session_id: str | None = None
        self.prepared_voice_binding: PreparedVoiceBinding | None = None
        self.preload_worker_generations: dict[str, int | None] = {}

    def close_admission(self) -> None:
        if not self.accepts_new_requests:
            return
        self.accepts_new_requests = False
        self.admission_closed.emit()

    def is_prepared_voice_binding_current(
        self,
        binding: PreparedVoiceBinding,
    ) -> bool:
        return bool(
            not self.is_closing
            and self.accepts_new_requests
            and binding == self.prepared_voice_binding
            and binding.worker_generation == self.worker_generation
            and binding.runtime_generation == self.runtime_generation
            and binding.character_session_id == self.character_session_id
        )

    def require_runtime_retirement_on_binding_invalidation(
        self,
        binding: PreparedVoiceBinding,
    ) -> bool:
        return self.is_prepared_voice_binding_current(binding)

    def preload_character_session(self, **kwargs: object) -> TtsPreloadAcceptance:
        self.preload_calls.append(dict(kwargs))
        request_id = str(kwargs["request_id"])
        generation = self.next_worker_generation
        if generation is not None:
            self.next_worker_generation += 1
            self.worker_generation = generation
        self.preload_worker_generations[request_id] = generation
        if self.preload_hook is not None:
            self.preload_hook(request_id)
        return TtsPreloadAcceptance(
            request_id,
            generation,
            True,
            TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING,
        )

    def character_session_preload_worker_generation(
        self,
        *,
        request_id: str,
        character_session_id: str,
    ) -> int | None:
        del character_session_id
        return self.preload_worker_generations.get(request_id)

    def character_session_preload_retirement_complete(
        self,
        *,
        request_id: str,
        character_session_id: str,
    ) -> bool:
        del character_session_id
        return (
            request_id in self.preload_worker_generations
            and self.preload_worker_generations[request_id] is None
        )

    def retire_character_session_preload(
        self,
        reason: str,
        **kwargs: object,
    ) -> TtsPreloadAcceptance:
        self.retire_preload_calls.append({"reason": reason, **kwargs})
        request_id = str(kwargs["request_id"])
        if self.retire_preload_hook is not None:
            self.retire_preload_hook(request_id)
        return TtsPreloadAcceptance(
            request_id,
            self.retire_preload_worker_generation,
            True,
            (
                TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
                if self.retire_preload_worker_generation is not None
                else TtsPreloadPhysicalState.PHYSICALLY_SETTLED
            ),
        )

    def claim_character(
        self,
        character_session_id: str,
        runtime_generation: str,
        character_voice: object,
        **kwargs: object,
    ) -> str:
        call = {
            "character_session_id": character_session_id,
            "runtime_generation": runtime_generation,
            "character_voice": character_voice,
            **kwargs,
        }
        self.claim_calls.append(call)
        request_id = str(kwargs["request_id"])
        if self.sync_claim_failure:
            self.character_claim_failed.emit(
                TtsCharacterClaimFailure(
                    request_id=request_id,
                    code="invalid_character_voice",
                    message="failed",
                    stage="claim",
                    reason="character_finalize_failed",
                    worker_generation=int(kwargs["worker_generation"]),
                    runtime_generation=runtime_generation,
                    character_session_id=character_session_id,
                    retirement_required=True,
                )
            )
        return request_id

    def prepare_voice(self, *args: object, **kwargs: object) -> str:
        self.prepare_calls.append({"args": args, **kwargs})
        return str(kwargs["request_id"])

    def prepare_runtime_retirement(self, reason: str, **kwargs: object) -> bool:
        self.prepare_retire_calls.append({"reason": reason, **kwargs})
        return True

    def retire_runtime(self, reason: str, **kwargs: object) -> bool:
        call = {"reason": reason, **kwargs}
        self.retire_calls.append(call)
        if self.sync_retirement:
            self.runtime_retired.emit(
                TtsRuntimeRetired(
                    worker_generation=int(kwargs["worker_generation"]),
                    character_session_id=kwargs.get("character_session_id"),
                    reason=reason,
                )
            )
        return True


def make_profile(character_id: str, voice_id: str) -> CharacterProfile:
    return CharacterProfile(
        character_id=character_id,
        display_name=character_id,
        first_person="私",
        personality=[],
        speaking_style=[],
        relationship="partner",
        response_rules=[],
        voice_profile_id=voice_id,
    )


def make_manager_environment(tmp_path: Path):
    profile_root = tmp_path / "voices"
    asset_root = tmp_path / "private"
    profile_root.mkdir()
    for character_id in ("a", "b"):
        reference = asset_root / character_id / "reference.wav"
        reference.parent.mkdir(parents=True)
        reference.write_bytes(character_id.encode())
        (profile_root / f"voice-{character_id}.json").write_text(
            json.dumps(
                {
                    "voice_profile_id": f"voice-{character_id}",
                    "revision": 1,
                    "neutral": {
                        "reference_audio": f"{character_id}/reference.wav",
                        "preprocessing": {},
                        "backend_options": {},
                    },
                }
            ),
            encoding="utf-8",
        )
    tts = FakeTtsService()
    manager = CharacterSessionManager(
        tts,
        voice_profile_loader=VoiceProfileLoader(profile_root, asset_root=asset_root),
    )
    return tts, manager


def emit_preload_success(tts: FakeTtsService, session: CharacterSession) -> None:
    request_id = str(tts.preload_calls[-1]["request_id"])
    tts.runtime_generation = RUNTIME
    tts.preload_succeeded.emit(
        TtsPreloadResult(
            request_id=request_id,
            already_loaded=False,
            protocol_version=4,
            capabilities=frozenset(
                {"no_ref", "prepared_voice_handles", "character_sessions"}
            ),
            runtime_generation=RUNTIME,
            worker_generation=session.worker_generation,
            character_session_mode="explicit",
            character_state="unclaimed",
        )
    )


def activate_session(tts: FakeTtsService, session: CharacterSession) -> None:
    emit_preload_success(tts, session)
    claim_id = str(tts.claim_calls[-1]["request_id"])
    tts.character_session_id = session.character_session_id
    tts.character_claim_succeeded.emit(
        TtsCharacterClaimResult(
            request_id=claim_id,
            worker_generation=session.worker_generation or 1,
            runtime_generation=RUNTIME,
            character_session_id=session.character_session_id,
            character_state="character_locked",
            voice_kind="base",
            already_claimed=False,
        )
    )
    prepare_id = str(tts.prepare_calls[-1]["request_id"])
    binding = make_binding(session)
    tts.prepared_voice_binding = binding
    tts.prepare_succeeded.emit(
        TtsPrepareResult(
            request_id=prepare_id,
            prepared_voice_id=binding.prepared_voice_id,
            runtime_generation=RUNTIME,
            reference_revision=binding.reference_revision,
            cache_hit=False,
            binding=binding,
            worker_generation=session.worker_generation or 1,
            character_session_id=session.character_session_id,
        )
    )


def advance_to_prepare(tts: FakeTtsService, session: CharacterSession) -> str:
    emit_preload_success(tts, session)
    claim_id = str(tts.claim_calls[-1]["request_id"])
    tts.character_session_id = session.character_session_id
    tts.character_claim_succeeded.emit(
        TtsCharacterClaimResult(
            request_id=claim_id,
            worker_generation=session.worker_generation or 1,
            runtime_generation=RUNTIME,
            character_session_id=session.character_session_id,
            character_state="character_locked",
            voice_kind="base",
            already_claimed=False,
        )
    )
    return str(tts.prepare_calls[-1]["request_id"])


def test_resolve_activation_is_synchronous_pure_and_uses_c_c1_plan(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    notifications: list[object] = []
    manager.current_session_changed.connect(notifications.append)
    manager.session_event.connect(notifications.append)

    plan = manager.resolve_activation(make_profile("a", "voice-a"))

    assert plan.character_id == "a"
    assert plan.voice_profile is not None
    assert plan.voice_profile.voice_profile_id == "voice-a"
    assert manager.current_session is None
    assert notifications == []
    assert tts.preload_calls == []
    assert tts.worker_generation == 0
    assert tts.runtime_generation is None


def test_reserve_session_has_stable_identity_without_runtime_or_callbacks(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    notifications: list[object] = []
    manager.current_session_changed.connect(notifications.append)
    manager.session_event.connect(notifications.append)
    plan = manager.resolve_activation(make_profile("a", "voice-a"))

    session = manager.reserve_session(plan)

    assert manager.current_session is session
    assert session.character_session_id == session.spec.character_session_id
    assert session.state is CharacterSessionState.INITIALIZING
    assert session.progress_stage == "session_reserved"
    assert not session.initialization_begun
    assert not session.can_accept_speech
    assert not manager.session_readiness(session)
    assert not manager.is_session_terminal(session)
    assert not manager.runtime_retirement_complete(session)
    assert session.worker_generation is None
    assert session.runtime_generation is None
    assert session.neutral_binding is None
    assert notifications == []
    assert tts.preload_calls == []


def test_reserve_close_before_begin_terminalizes_without_tts_work(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.reserve_session(
        manager.resolve_activation(make_profile("a", "voice-a"))
    )

    result = manager.close_session(session, "character_switch")

    assert result is CloseRequestResult.ACCEPTED
    assert session.state is CharacterSessionState.CLOSED
    assert manager.is_session_terminal(session)
    assert manager.runtime_retirement_complete(session)
    assert manager.begin_session(session) is SessionBeginResult.INVALID_STATE
    assert manager.close_session(session) is CloseRequestResult.ALREADY_TERMINAL
    assert tts.preload_calls == []
    assert tts.retire_preload_calls == []
    assert tts.retire_calls == []


def test_begin_session_first_callback_observes_external_exact_correlation(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.reserve_session(
        manager.resolve_activation(make_profile("a", "voice-a"))
    )
    correlations = {session.character_session_id: session}
    observations: list[tuple[str, str]] = []

    def observe_current(callback_session: CharacterSession) -> None:
        assert correlations[callback_session.character_session_id] is callback_session
        assert callback_session is session
        assert callback_session.initialization_begun
        observations.append((callback_session.character_session_id, "current"))

    def observe_event(event) -> None:
        assert correlations[event.character_session_id] is session
        observations.append((event.character_session_id, event.stage))

    manager.current_session_changed.connect(observe_current)
    manager.session_event.connect(observe_event)

    assert manager.begin_session(session) is SessionBeginResult.STARTED

    assert observations[0] == (session.character_session_id, "current")
    assert observations[1] == (session.character_session_id, "session_created")
    assert observations[2] == (session.character_session_id, "base_preload_started")
    assert len(tts.preload_calls) == 1
    assert (
        tts.preload_calls[0]["character_session_id"]
        == session.character_session_id
    )
    assert manager.begin_session(session) is SessionBeginResult.ALREADY_STARTED
    assert len(tts.preload_calls) == 1


def test_shutdown_reentry_during_begin_cannot_create_or_activate_runtime(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.reserve_session(
        manager.resolve_activation(make_profile("a", "voice-a"))
    )
    manager.current_session_changed.connect(lambda _session: tts.close_admission())

    assert manager.begin_session(session) is SessionBeginResult.STARTED

    assert session.state is CharacterSessionState.FAILED
    assert manager.is_session_terminal(session)
    assert manager.runtime_retirement_complete(session)
    assert not manager.session_readiness(session)
    assert tts.preload_calls == []


def test_close_result_and_physical_completion_are_separate_and_targeted(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.reserve_session(
        manager.resolve_activation(make_profile("a", "voice-a"))
    )
    assert manager.begin_session(session) is SessionBeginResult.STARTED

    assert manager.close_session(session) is CloseRequestResult.ACCEPTED
    assert session.state is CharacterSessionState.CLOSING
    assert not manager.is_session_terminal(session)
    assert not manager.runtime_retirement_complete(session)
    assert manager.close_session(session) is CloseRequestResult.ALREADY_CLOSING
    assert len(tts.retire_calls) == 1

    tts.runtime_retired.emit(
        TtsRuntimeRetired(
            worker_generation=1,
            character_session_id=session.character_session_id,
            reason="character_switch",
        )
    )

    assert session.state is CharacterSessionState.CLOSED
    assert manager.is_session_terminal(session)
    assert manager.runtime_retirement_complete(session)
    assert manager.close_session(session) is CloseRequestResult.ALREADY_TERMINAL
    assert len(tts.retire_calls) == 1


def test_a15_se1_retirement_handoff_failure_resumes_exact_closing_session(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    original = tts.retire_runtime
    calls: list[tuple[int, str]] = []

    def fail_once(reason: str, **kwargs: object) -> bool:
        calls.append((int(kwargs["worker_generation"]), str(kwargs["character_session_id"])))
        if len(calls) == 1:
            raise RuntimeError("handoff failed")
        return original(reason, **kwargs)

    monkeypatch.setattr(tts, "retire_runtime", fail_once)
    with pytest.raises(RuntimeError, match="handoff failed"):
        manager.close_session(session)
    assert session.state is CharacterSessionState.CLOSING
    assert not session.retirement_handoff_complete
    assert not session.runtime_retirement_complete
    assert tts.retire_calls == []

    assert manager.close_session(session) is CloseRequestResult.ALREADY_CLOSING
    assert calls == [(1, session.character_session_id)] * 2
    assert len(tts.retire_calls) == 1
    assert session.retirement_handoff_complete
    assert not session.runtime_retirement_complete
    assert not manager.is_session_terminal(session)
    tts.runtime_retired.emit(TtsRuntimeRetired(1, session.character_session_id, "character_switch"))
    assert manager.is_session_terminal(session)
    assert manager.runtime_retirement_complete(session)


def test_a15_se2_repeated_retirement_failure_is_bounded_and_exact(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    original = tts.retire_runtime
    calls: list[tuple[int, str]] = []

    def fail_three(reason: str, **kwargs: object) -> bool:
        calls.append((int(kwargs["worker_generation"]), str(kwargs["character_session_id"])))
        if len(calls) <= 3:
            raise RuntimeError("transient")
        return original(reason, **kwargs)

    monkeypatch.setattr(tts, "retire_runtime", fail_three)
    for attempt in range(3):
        with pytest.raises(RuntimeError, match="transient"):
            manager.close_session(session)
        assert len(calls) == attempt + 1
        assert len(manager._sessions) == 1
        assert not session.retirement_handoff_complete
    assert manager.close_session(session) is CloseRequestResult.ALREADY_CLOSING
    assert calls == [(1, session.character_session_id)] * 4
    assert len(tts.retire_calls) == 1
    assert len(manager._sessions) == 1


def test_a15_false_retirement_acceptance_preserves_legacy_bool_and_target_retry(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    original = tts.retire_runtime
    calls = 0

    def refuse_once(reason: str, **kwargs: object) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            return False
        return original(reason, **kwargs)

    monkeypatch.setattr(tts, "retire_runtime", refuse_once)
    assert manager.close_current() is False
    assert session.state is CharacterSessionState.CLOSING
    assert not session.retirement_handoff_complete
    assert manager.close_session(session) is CloseRequestResult.ALREADY_CLOSING
    assert calls == 2
    assert session.retirement_handoff_complete
    assert len(tts.retire_calls) == 1


def test_a15_targeted_close_waits_for_other_in_flight_handoff(
    qapp, tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    session.begin_closing()
    session._retirement_handoff_in_flight = True
    assert manager.close_session(session) is CloseRequestResult.IN_PROGRESS
    assert tts.retire_calls == []
    assert not session.retirement_handoff_complete
    session._retirement_handoff_in_flight = False
    assert manager.close_session(session) is CloseRequestResult.ALREADY_CLOSING
    assert session.retirement_handoff_complete
    assert len(tts.retire_calls) == 1


def test_a15_targeted_close_rejects_false_retirement_acceptance(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    original = tts.retire_runtime
    attempts = 0

    def refuse_once(reason: str, **kwargs: object) -> bool:
        nonlocal attempts
        attempts += 1
        return False if attempts == 1 else original(reason, **kwargs)

    monkeypatch.setattr(tts, "retire_runtime", refuse_once)
    with pytest.raises(RuntimeError, match="not accepted"):
        manager.close_session(session)
    assert session.state is CharacterSessionState.CLOSING
    assert not session.retirement_handoff_complete
    assert manager.close_session(session) is CloseRequestResult.ALREADY_CLOSING
    assert attempts == 2
    assert len(tts.retire_calls) == 1


def test_a15_se3_accepted_handoff_is_not_resubmitted_before_physical_retirement(
    qapp, tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    assert manager.close_session(session) is CloseRequestResult.ACCEPTED
    assert session.retirement_handoff_complete
    for _ in range(5):
        assert manager.close_session(session) is CloseRequestResult.ALREADY_CLOSING
    assert len(tts.retire_calls) == 1
    assert not session.runtime_retirement_complete
    assert not manager.is_session_terminal(session)


def test_a15_se4_reentry_during_failed_handoff_remains_retryable(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    original = tts.retire_runtime
    nested: list[CloseRequestResult] = []
    calls = 0

    def reenter_then_fail(reason: str, **kwargs: object) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            nested.append(manager.close_session(session))
            raise RuntimeError("outer handoff failed")
        return original(reason, **kwargs)

    monkeypatch.setattr(tts, "retire_runtime", reenter_then_fail)
    with pytest.raises(RuntimeError, match="outer handoff failed"):
        manager.close_session(session)
    assert nested == [CloseRequestResult.IN_PROGRESS]
    assert calls == 1
    assert not session.retirement_handoff_complete
    assert manager.close_session(session) is CloseRequestResult.ALREADY_CLOSING
    assert calls == 2
    assert len(tts.retire_calls) == 1


def test_a15_se5_old_close_cannot_alias_fresh_same_character_session(
    qapp, tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    old = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, old)
    assert manager.close_session(old) is CloseRequestResult.ACCEPTED
    tts.runtime_retired.emit(TtsRuntimeRetired(1, old.character_session_id, "character_switch"))
    fresh = manager.start_session(make_profile("a", "voice-a"))
    assert fresh.character_session_id != old.character_session_id
    assert manager.close_session(old) is CloseRequestResult.ALREADY_TERMINAL
    assert fresh.state is CharacterSessionState.INITIALIZING
    assert len(tts.retire_calls) == 1


def test_reentrant_targeted_close_terminalizes_and_retires_exactly_once(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    nested_results: list[CloseRequestResult] = []

    def reenter(event) -> None:
        if event.stage == "session_closing":
            nested_results.append(manager.close_session(session))

    manager.session_event.connect(reenter)

    assert manager.close_session(session) is CloseRequestResult.ACCEPTED

    assert nested_results == [CloseRequestResult.IN_PROGRESS]
    assert session.state is CharacterSessionState.CLOSING
    assert len(tts.retire_calls) == 1
    tts.runtime_retired.emit(
        TtsRuntimeRetired(1, session.character_session_id, "character_switch")
    )
    assert manager.is_session_terminal(session)


def test_stale_targeted_close_cannot_mutate_replacement_session(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    first = manager.start_session(make_profile("a", "voice-a"))
    assert manager.close_session(first) is CloseRequestResult.ACCEPTED
    tts.runtime_retired.emit(
        TtsRuntimeRetired(1, first.character_session_id, "character_switch")
    )
    assert manager.is_session_terminal(first)
    second = manager.reserve_session(
        manager.resolve_activation(make_profile("b", "voice-b"))
    )
    assert manager.begin_session(second) is SessionBeginResult.STARTED
    second_snapshot = (
        second.state,
        second.preload_attempt_id,
        second.worker_generation,
        len(tts.retire_calls),
    )

    assert manager.close_session(first) is CloseRequestResult.ALREADY_TERMINAL
    assert manager.begin_session(first) is SessionBeginResult.STALE_TARGET

    assert manager.current_session is second
    assert (
        second.state,
        second.preload_attempt_id,
        second.worker_generation,
        len(tts.retire_calls),
    ) == second_snapshot
    assert not manager.is_session_terminal(second)
    assert not manager.runtime_retirement_complete(second)


def test_session_readiness_is_exact_pure_and_continuously_revalidated(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    invalidations: list[object] = []
    tts.prepared_voice_binding_invalidated.connect(invalidations.append)
    binding = session.neutral_binding
    assert binding is not None
    assert manager.session_readiness(session)

    tts.prepared_voice_binding = None
    assert not manager.session_readiness(session)
    assert invalidations == []
    tts.prepared_voice_binding = binding

    tts.runtime_generation = "2" * 32
    assert not manager.session_readiness(session)
    tts.runtime_generation = RUNTIME

    tts.worker_generation = 2
    assert not manager.session_readiness(session)
    tts.worker_generation = 1

    tts.character_session_id = "replacement"
    assert not manager.session_readiness(session)
    tts.character_session_id = session.character_session_id

    tts.accepts_new_requests = False
    assert not manager.session_readiness(session)
    tts.accepts_new_requests = True
    assert manager.session_readiness(session)

    foreign = CharacterSession(make_spec(tmp_path / "foreign.wav", "foreign"))
    assert not manager.session_readiness(foreign)
    assert not manager.is_session_terminal(foreign)
    assert not manager.runtime_retirement_complete(foreign)


@pytest.mark.parametrize(
    ("changed_field", "changed_value"),
    [
        ("prepared_voice_id", "c" * 32),
        ("runtime_generation", "2" * 32),
        ("character_session_id", "replacement-session"),
    ],
)
def test_session_readiness_uses_authoritative_realization_not_wrapper_identity(
    qapp,
    tmp_path: Path,
    changed_field: str,
    changed_value: str,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    binding = session.neutral_binding
    assert binding is not None

    equivalent_wrapper = replace(binding)
    assert equivalent_wrapper is not binding
    tts.prepared_voice_binding = equivalent_wrapper
    assert manager.session_readiness(session)
    assert manager.can_accept_speech

    tts.prepared_voice_binding = replace(
        binding,
        **{changed_field: changed_value},
    )
    assert not manager.session_readiness(session)
    assert not manager.can_accept_speech


def test_manager_activates_only_after_correlated_claim_and_neutral_prepare(
    qapp, tmp_path: Path
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    assert session.state is CharacterSessionState.INITIALIZING
    assert (
        session.preload_attempt_phase
        is CharacterPreloadAttemptPhase.MATERIALIZED
    )
    assert not manager.can_accept_speech

    activate_session(tts, session)

    assert manager.current_session is session
    assert session.state is CharacterSessionState.ACTIVE
    assert manager.can_accept_speech
    assert session.neutral_binding is not None
    assert session.preload_attempt_phase is None


def test_reserved_preload_closes_locally_and_duplicate_close_is_idempotent(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    snapshots: list[CharacterPreloadAttemptPhase | None] = []

    def close_reserved(event) -> None:
        if event.stage != "base_preload_started":
            return
        session = manager.current_session
        assert session is not None
        snapshots.append(session.preload_attempt_phase)
        assert manager.close_current()
        assert manager.close_current()

    manager.session_event.connect(close_reserved)
    session = manager.start_session(make_profile("a", "voice-a"))

    assert snapshots == [CharacterPreloadAttemptPhase.RESERVED]
    assert session.state is CharacterSessionState.CLOSED
    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None
    assert session.worker_generation is None
    assert tts.preload_calls == []
    assert tts.retire_preload_calls == []
    assert not manager.can_accept_speech


def test_admission_close_terminalizes_reserved_preload_without_shutdown(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)

    def close_admission(event) -> None:
        if event.stage == "base_preload_started":
            tts.close_admission()

    manager.session_event.connect(close_admission)
    session = manager.start_session(make_profile("a", "voice-a"))

    assert session.state is CharacterSessionState.FAILED
    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None
    assert session.worker_generation is None
    assert tts.preload_calls == []
    assert not manager.can_accept_speech


def test_reentrant_preload_retirement_does_not_restore_terminal_ownership(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    tts.next_worker_generation = None
    tts.preload_hook = lambda _request_id: tts.close_admission()
    tts.retire_preload_worker_generation = 99
    tts.retire_preload_hook = lambda request_id: tts.preload_cancelled.emit(
        TtsPreloadCancellation(
            request_id=request_id,
            reason="runtime_retired:session_initialization_failed",
        )
    )

    session = manager.start_session(make_profile("a", "voice-a"))

    assert session.state is CharacterSessionState.FAILED
    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None
    assert session.worker_generation is None
    assert tts.retire_preload_calls != []
    assert tts.retire_calls == []
    assert not manager.can_accept_speech


def test_submitted_preload_waits_for_service_cancellation_before_closing(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    tts.next_worker_generation = None
    session = manager.start_session(make_profile("a", "voice-a"))
    request_id = str(tts.preload_calls[-1]["request_id"])

    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.SUBMITTED
    assert manager.close_current()
    assert session.state is CharacterSessionState.CLOSING
    assert session.preload_attempt_id == request_id
    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.SUBMITTED
    assert len(tts.retire_preload_calls) == 1

    tts.preload_cancelled.emit(
        TtsPreloadCancellation(request_id, "runtime_retired:character_switch")
    )

    assert session.state is CharacterSessionState.CLOSED
    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None


def test_submitted_preload_adopts_materialized_worker_idempotently(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    tts.next_worker_generation = None
    session = manager.start_session(make_profile("a", "voice-a"))
    request_id = str(tts.preload_calls[-1]["request_id"])
    event = TtsPreloadWorkerMaterialized(
        request_id=request_id,
        worker_generation=2,
        character_session_id=session.character_session_id,
    )

    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.SUBMITTED
    assert session.worker_generation is None

    tts.worker_generation = 2
    tts.preload_worker_materialized.emit(event)
    tts.preload_worker_materialized.emit(event)

    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert session.worker_generation == 2
    assert tts.retire_calls == []


def test_preload_failure_without_generation_uses_service_allocation_evidence(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    tts.next_worker_generation = None
    session = manager.start_session(make_profile("a", "voice-a"))
    request_id = str(tts.preload_calls[-1]["request_id"])

    # TtsService owns a concrete allocation, but its materialization delivery
    # has not reached the manager and the failure payload omits the generation.
    tts.worker_generation = 7
    tts.preload_worker_generations[request_id] = 7
    tts.preload_failed.emit(
        TtsPreloadFailure(
            request_id=request_id,
            code="process_start_timeout",
            message="failed",
        )
    )

    assert session.worker_generation == 7
    assert session.state is CharacterSessionState.CLOSING
    assert not manager.runtime_retirement_complete(session)
    assert tts.retire_calls == [
        {
            "reason": "session_initialization_failed",
            "worker_generation": 7,
            "character_session_id": session.character_session_id,
        }
    ]

    tts.runtime_retired.emit(
        TtsRuntimeRetired(
            worker_generation=7,
            character_session_id=session.character_session_id,
            reason="session_initialization_failed",
        )
    )

    assert manager.is_session_terminal(session)
    assert manager.runtime_retirement_complete(session)


def test_stale_materialization_cannot_mutate_superseding_preload_attempt(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    tts.next_worker_generation = None
    first = manager.start_session(make_profile("a", "voice-a"))
    first_request = str(tts.preload_calls[-1]["request_id"])
    first_session_id = first.character_session_id
    assert manager.close_current()
    tts.preload_cancelled.emit(
        TtsPreloadCancellation(
            first_request,
            "runtime_retired:character_switch",
        )
    )
    assert first.state is CharacterSessionState.CLOSED

    second = manager.start_session(make_profile("b", "voice-b"))
    second_request = str(tts.preload_calls[-1]["request_id"])
    tts.worker_generation = 2
    tts.preload_worker_materialized.emit(
        TtsPreloadWorkerMaterialized(
            request_id=first_request,
            worker_generation=2,
            character_session_id=first_session_id,
        )
    )

    assert second.preload_attempt_id == second_request
    assert second.preload_attempt_phase is CharacterPreloadAttemptPhase.SUBMITTED
    assert second.worker_generation is None
    assert tts.retire_calls == []


def test_materialization_after_admission_close_is_cleanup_owned_until_exit(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    tts.next_worker_generation = None
    session = manager.start_session(make_profile("a", "voice-a"))
    request_id = str(tts.preload_calls[-1]["request_id"])
    event = TtsPreloadWorkerMaterialized(
        request_id=request_id,
        worker_generation=1,
        character_session_id=session.character_session_id,
    )

    tts.close_admission()
    assert session.state is CharacterSessionState.CLOSING
    assert session.worker_generation is None

    tts.worker_generation = 1
    tts.preload_worker_materialized.emit(event)
    tts.preload_worker_materialized.emit(event)

    assert session.state is CharacterSessionState.CLOSING
    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert session.worker_generation == 1
    assert len(tts.retire_calls) == 1
    assert not manager.can_accept_speech

    tts.runtime_retired.emit(
        TtsRuntimeRetired(
            worker_generation=1,
            character_session_id=session.character_session_id,
            reason="session_initialization_failed",
        )
    )

    assert session.state is CharacterSessionState.FAILED
    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None
    assert session.worker_generation is None


def test_initializing_cancellation_with_worker_waits_for_physical_exit(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    tts.next_worker_generation = None
    session = manager.start_session(make_profile("a", "voice-a"))
    request_id = str(tts.preload_calls[-1]["request_id"])

    tts.worker_generation = 1
    tts.preload_cancelled.emit(
        TtsPreloadCancellation(
            request_id,
            "runtime_retired:session_initialization_failed",
            worker_generation=1,
        )
    )

    assert session.state is CharacterSessionState.CLOSING
    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert session.worker_generation == 1
    assert len(tts.retire_calls) == 1

    tts.runtime_retired.emit(
        TtsRuntimeRetired(
            worker_generation=1,
            character_session_id=session.character_session_id,
            reason="session_initialization_failed",
        )
    )

    assert session.state is CharacterSessionState.FAILED
    assert session.preload_attempt_id is None
    assert session.worker_generation is None


def test_generationless_cancellation_recovers_retiring_worker_ownership(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    tts.next_worker_generation = None
    session = manager.start_session(make_profile("a", "voice-a"))
    request_id = str(tts.preload_calls[-1]["request_id"])

    assert manager.close_current()
    tts.worker_generation = 7
    tts.preload_worker_generations[request_id] = 7
    tts.preload_cancelled.emit(
        TtsPreloadCancellation(
            request_id,
            "runtime_retired:character_switch",
        )
    )

    assert session.state is CharacterSessionState.CLOSING
    assert session.worker_generation == 7
    assert not manager.runtime_retirement_complete(session)

    tts.runtime_lost.emit(
        TtsRuntimeLost(
            worker_generation=7,
            runtime_generation=None,
            character_session_id=session.character_session_id,
            reason="process_start_timeout",
            physical_retirement_complete=True,
        )
    )

    assert manager.is_session_terminal(session)
    assert manager.runtime_retirement_complete(session)


def test_close_between_materialization_signal_slots_still_adopts_cleanup(
    qapp,
    tmp_path: Path,
) -> None:
    profile_root = tmp_path / "voices"
    asset_root = tmp_path / "private"
    reference = asset_root / "a" / "reference.wav"
    reference.parent.mkdir(parents=True)
    reference.write_bytes(b"a")
    profile_root.mkdir()
    (profile_root / "voice-a.json").write_text(
        json.dumps(
            {
                "voice_profile_id": "voice-a",
                "revision": 1,
                "neutral": {
                    "reference_audio": "a/reference.wav",
                    "preprocessing": {},
                    "backend_options": {},
                },
            }
        ),
        encoding="utf-8",
    )
    tts = FakeTtsService()
    tts.next_worker_generation = None
    owner: dict[str, CharacterSessionManager] = {}
    tts.preload_worker_materialized.connect(
        lambda _event: owner["manager"].close_current()
    )
    manager = CharacterSessionManager(
        tts,
        voice_profile_loader=VoiceProfileLoader(
            profile_root,
            asset_root=asset_root,
        ),
    )
    owner["manager"] = manager
    session = manager.start_session(make_profile("a", "voice-a"))
    request_id = str(tts.preload_calls[-1]["request_id"])

    tts.worker_generation = 1
    tts.preload_worker_materialized.emit(
        TtsPreloadWorkerMaterialized(
            request_id=request_id,
            worker_generation=1,
            character_session_id=session.character_session_id,
        )
    )

    assert session.state is CharacterSessionState.CLOSING
    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert session.worker_generation == 1
    assert len(tts.retire_preload_calls) == 1
    assert len(tts.retire_calls) == 1


def test_admission_close_closes_active_gate_without_retiring_runtime(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    stages: list[str] = []
    manager.session_event.connect(lambda event: stages.append(event.stage))

    tts.close_admission()

    assert session.state is CharacterSessionState.CLOSING
    assert session.neutral_binding is None
    assert not manager.can_accept_speech
    assert tts.retire_calls == []
    assert stages == ["service_shutting_down", "session_closing"]

    tts.close_admission()

    assert tts.retire_calls == []
    assert stages == ["service_shutting_down", "session_closing"]


def test_admission_close_accepts_nested_terminal_completion(
    qapp,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    stages: list[str] = []
    uncaught: list[BaseException] = []
    monkeypatch.setattr(
        sys,
        "excepthook",
        lambda _kind, error, _traceback: uncaught.append(error),
    )

    def complete_close_during_notification(event) -> None:
        stages.append(event.stage)
        if event.stage != "session_closing":
            return
        tts.runtime_retired.emit(
            TtsRuntimeRetired(
                worker_generation=1,
                character_session_id=session.character_session_id,
                reason="worker_failure",
            )
        )

    manager.session_event.connect(complete_close_during_notification)

    tts.close_admission()

    assert uncaught == []
    assert manager.current_session is session
    assert session.state is CharacterSessionState.FAILED
    assert session.worker_generation is None
    assert session.runtime_generation is None
    assert not manager.can_accept_speech
    assert tts.retire_calls == []
    assert stages.count("session_closing") == 1
    assert stages.count("session_failed") == 1
    assert stages.count("session_closed") == 0


def test_service_close_still_closing_after_callback_continues_retirement_once(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    nested_results: list[bool] = []

    def reenter_without_completing(event) -> None:
        if event.stage == "session_closing":
            nested_results.append(manager.close_current())

    manager.session_event.connect(reenter_without_completing)

    tts.shutdown_started.emit()

    assert nested_results == [False]
    assert manager.current_session is session
    assert session.state is CharacterSessionState.CLOSING
    assert len(tts.retire_calls) == 1
    assert tts.retire_calls[0]["worker_generation"] == 1


def test_service_close_stale_frame_does_not_mutate_replacement_session(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    first = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, first)
    replacements: list[CharacterSession] = []

    def terminalize_and_replace(event) -> None:
        if event.stage != "session_closing":
            return
        tts.runtime_retired.emit(
            TtsRuntimeRetired(
                worker_generation=1,
                character_session_id=first.character_session_id,
                reason="worker_failure",
            )
        )
        replacements.append(manager.start_session(make_profile("b", "voice-b")))

    manager.session_event.connect(terminalize_and_replace)

    tts.shutdown_started.emit()

    second = replacements[0]
    assert first.state is CharacterSessionState.FAILED
    assert manager.current_session is second
    assert second.state is CharacterSessionState.INITIALIZING
    assert second.worker_generation == 2
    assert second.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert tts.retire_calls == []


def test_admission_close_does_not_retire_an_already_closing_session_twice(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)

    assert manager.close_current()
    retirement = list(tts.retire_calls)
    assert session.state is CharacterSessionState.CLOSING
    assert len(retirement) == 1

    tts.close_admission()
    tts.close_admission()

    assert session.state is CharacterSessionState.CLOSING
    assert not manager.can_accept_speech
    assert tts.retire_calls == retirement


def test_admission_close_blocks_late_prepare_activation_without_retirement(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    prepare_id = advance_to_prepare(tts, session)
    binding = make_binding(session)

    tts.close_admission()
    tts.prepared_voice_binding = binding
    tts.prepare_succeeded.emit(
        TtsPrepareResult(
            request_id=prepare_id,
            prepared_voice_id=binding.prepared_voice_id,
            runtime_generation=RUNTIME,
            reference_revision=binding.reference_revision,
            cache_hit=False,
            binding=binding,
            worker_generation=session.worker_generation or 1,
            character_session_id=session.character_session_id,
        )
    )

    assert session.state is CharacterSessionState.CLOSING
    assert session.neutral_binding is None
    assert not manager.can_accept_speech
    assert tts.retire_calls == []


def test_stale_callback_cannot_transition_superseding_current_session(
    qapp, tmp_path: Path
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    tts.sync_retirement = True
    first = manager.start_session(make_profile("a", "voice-a"))
    old_request = str(tts.preload_calls[-1]["request_id"])
    tts.preload_failed.emit(
        TtsPreloadFailure(old_request, "load_failed", "failed")
    )
    assert first.state is CharacterSessionState.FAILED

    second = manager.start_session(make_profile("b", "voice-b"))
    claims_before = len(tts.claim_calls)
    tts.preload_succeeded.emit(
        TtsPreloadResult(
            old_request,
            False,
            4,
            frozenset({"character_sessions"}),
            RUNTIME,
            1,
            "explicit",
            "unclaimed",
        )
    )

    assert manager.current_session is second
    assert second.state is CharacterSessionState.INITIALIZING
    assert len(tts.claim_calls) == claims_before


def test_retry_and_a_to_b_to_a_always_use_new_session_ids(qapp, tmp_path: Path) -> None:
    tts, manager = make_manager_environment(tmp_path)
    tts.sync_retirement = True
    ids: list[str] = []
    for character_id in ("a", "a", "b", "a"):
        session = manager.start_session(
            make_profile(character_id, f"voice-{character_id}")
        )
        ids.append(session.character_session_id)
        request_id = str(tts.preload_calls[-1]["request_id"])
        tts.preload_failed.emit(
            TtsPreloadFailure(request_id, "load_failed", "failed")
        )
    assert len(ids) == len(set(ids))
    assert ids[0] != ids[1]
    assert ids[0] != ids[-1]


def test_synchronous_claim_failure_is_correlated_before_callback(
    qapp, tmp_path: Path
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    tts.sync_claim_failure = True
    tts.sync_retirement = True
    session = manager.start_session(make_profile("a", "voice-a"))

    emit_preload_success(tts, session)

    assert session.state is CharacterSessionState.FAILED
    assert session.failure is not None
    assert session.failure.reason == "character_finalize_failed"
    assert len(tts.retire_calls) == 1


def test_reentrant_close_from_claim_started_event_prevents_claim_submission(
    qapp, tmp_path: Path
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    tts.sync_retirement = True
    manager.session_event.connect(
        lambda event: (
            manager.close_current()
            if event.stage == "character_claim_started"
            else None
        )
    )
    session = manager.start_session(make_profile("a", "voice-a"))

    emit_preload_success(tts, session)

    assert session.state is CharacterSessionState.CLOSED
    assert tts.claim_calls == []
    assert len(tts.retire_calls) == 1


def test_profile_validation_failure_never_mutates_tts_runtime(qapp, tmp_path: Path) -> None:
    tts, manager = make_manager_environment(tmp_path)
    (tmp_path / "private" / "a" / "reference.wav").unlink()

    session = manager.start_session(make_profile("a", "voice-a"))

    assert session.state is CharacterSessionState.FAILED
    assert tts.preload_calls == []
    assert tts.claim_calls == []
    assert tts.retire_calls == []


def test_lora_claim_failure_has_no_base_fallback_or_runtime_reuse(
    qapp, tmp_path: Path
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    lora_dir = tmp_path / "private" / "a" / "lora"
    lora_dir.mkdir()
    profile = make_profile("a", "voice-a")
    profile = CharacterProfile(
        **{
            **profile.to_persistent_dict(),
            "character_lora": CharacterLoraConfig(
                asset="a/lora",
                compatibility=CharacterLoraCompatibility(
                    backend="irodori",
                    base_model_id="Aratako/Irodori-TTS-500M-v3",
                ),
            ),
        }
    )
    tts.sync_claim_failure = True
    tts.sync_retirement = True
    session = manager.start_session(profile)

    emit_preload_success(tts, session)

    assert session.state is CharacterSessionState.FAILED
    assert len(tts.claim_calls) == 1
    assert tts.claim_calls[0]["character_voice"].kind == "lora"
    assert len(tts.retire_calls) == 1


def test_active_session_close_waits_for_correlated_runtime_retirement(
    qapp, tmp_path: Path
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    tts.sync_retirement = True

    assert manager.close_current()

    assert session.state is CharacterSessionState.CLOSED
    assert session.worker_generation is None
    assert session.neutral_binding is None


def test_close_current_reentry_while_same_session_is_closing_retires_once(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    stages: list[str] = []
    nested_snapshots: list[tuple[CharacterSessionState, int, bool]] = []

    def reenter_close(event) -> None:
        stages.append(event.stage)
        if event.stage != "session_closing":
            return
        nested_snapshots.append(
            (
                session.state,
                len(tts.retire_calls),
                manager.close_current(),
            )
        )

    manager.session_event.connect(reenter_close)

    assert manager.close_current()

    assert nested_snapshots == [(CharacterSessionState.CLOSING, 0, False)]
    assert session.state is CharacterSessionState.CLOSING
    assert len(tts.retire_calls) == 1
    assert stages.count("session_closing") == 1

    tts.runtime_retired.emit(
        TtsRuntimeRetired(
            worker_generation=1,
            character_session_id=session.character_session_id,
            reason="character_switch",
        )
    )

    assert session.state is CharacterSessionState.CLOSED
    assert manager.current_session is session
    assert not manager.can_accept_speech
    assert stages.count("session_closed") == 1
    assert stages.count("session_failed") == 0
    assert len(tts.retire_calls) == 1


def test_close_current_stale_frame_does_not_mutate_replacement_session(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    first = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, first)
    stages: list[tuple[str, str]] = []
    replacements: list[CharacterSession] = []

    def terminalize_and_replace(event) -> None:
        stages.append((event.character_session_id, event.stage))
        if (
            event.character_session_id != first.character_session_id
            or event.stage != "session_closing"
        ):
            return
        tts.runtime_retired.emit(
            TtsRuntimeRetired(
                worker_generation=1,
                character_session_id=first.character_session_id,
                reason="character_switch",
            )
        )
        replacements.append(
            manager.start_session(make_profile("b", "voice-b"))
        )

    manager.session_event.connect(terminalize_and_replace)

    assert manager.close_current()

    second = replacements[0]
    first_stages = [
        stage
        for session_id, stage in stages
        if session_id == first.character_session_id
    ]
    assert first.state is CharacterSessionState.CLOSED
    assert first_stages.count("session_closing") == 1
    assert first_stages.count("session_closed") == 1
    assert first_stages.count("session_failed") == 0
    assert manager.current_session is second
    assert second.state is CharacterSessionState.INITIALIZING
    assert second.worker_generation == 2
    assert second.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert tts.retire_calls == []
    assert not manager.can_accept_speech


def test_preload_owner_is_recorded_before_success_and_close_waits_for_retirement(
    qapp, tmp_path: Path
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    first = manager.start_session(make_profile("a", "voice-a"))
    first_preload_id = first.pending_preload_request_id

    assert first.worker_generation == 1
    assert manager.close_current()
    assert first.state is CharacterSessionState.CLOSING
    assert not first.can_accept_speech
    assert len(tts.retire_calls) == 1

    tts.runtime_retired.emit(
        TtsRuntimeRetired(1, first.character_session_id, "character_switch")
    )

    assert first.state is CharacterSessionState.CLOSED
    second = manager.start_session(make_profile("b", "voice-b"))
    assert second.worker_generation == 2
    assert second.pending_preload_request_id != first_preload_id
    activate_session(tts, second)
    assert second.state is CharacterSessionState.ACTIVE


def test_current_active_worker_loss_fails_gate_and_stale_loss_cannot_fail_retry(
    qapp, tmp_path: Path
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    first = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, first)
    first_generation = first.worker_generation
    assert first_generation == 1

    tts.runtime_lost.emit(
        TtsRuntimeLost(
            worker_generation=first_generation,
            runtime_generation=RUNTIME,
            character_session_id=first.character_session_id,
            reason="worker_crashed",
            physical_retirement_complete=False,
        )
    )

    assert first.state is CharacterSessionState.FAILED
    assert manager.is_session_terminal(first)
    assert not manager.runtime_retirement_complete(first)
    assert not manager.can_accept_speech
    assert first.neutral_binding is None
    assert first.runtime_generation is None
    assert tts.retire_calls == [
        {
            "reason": "worker_failure",
            "worker_generation": first_generation,
            "character_session_id": first.character_session_id,
        }
    ]
    with pytest.raises(RuntimeError, match="physically retired"):
        manager.reserve_session(
            manager.resolve_activation(make_profile("b", "voice-b"))
        )
    assert manager.close_current()
    assert first.state is CharacterSessionState.FAILED
    assert first.failure is not None
    assert first.failure.code == "worker_lost"
    tts.runtime_lost.emit(
        TtsRuntimeLost(
            worker_generation=first_generation,
            runtime_generation=RUNTIME,
            character_session_id=first.character_session_id,
            reason="worker_crashed",
        )
    )
    assert first.state is CharacterSessionState.FAILED
    assert manager.is_session_terminal(first)
    assert manager.runtime_retirement_complete(first)

    second = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, second)
    assert second.character_session_id != first.character_session_id
    assert second.worker_generation == 2
    assert second.state is CharacterSessionState.ACTIVE

    tts.runtime_lost.emit(
        TtsRuntimeLost(
            worker_generation=first_generation,
            runtime_generation=RUNTIME,
            character_session_id=first.character_session_id,
            reason="late_old_worker_exit",
        )
    )
    assert second.state is CharacterSessionState.ACTIVE
    assert manager.can_accept_speech


def test_runtime_loss_stale_frame_does_not_finish_terminal_session_again(
    qapp,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    first = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, first)
    replacements: list[CharacterSession] = []
    uncaught: list[BaseException] = []
    monkeypatch.setattr(
        sys,
        "excepthook",
        lambda _kind, error, _traceback: uncaught.append(error),
    )

    def terminalize_and_replace(event) -> None:
        if event.stage != "session_closing":
            return
        tts.runtime_retired.emit(
            TtsRuntimeRetired(
                worker_generation=1,
                character_session_id=first.character_session_id,
                reason="worker_crashed",
            )
        )
        replacements.append(manager.start_session(make_profile("b", "voice-b")))

    manager.session_event.connect(terminalize_and_replace)

    tts.runtime_lost.emit(
        TtsRuntimeLost(
            worker_generation=1,
            runtime_generation=RUNTIME,
            character_session_id=first.character_session_id,
            reason="worker_crashed",
            physical_retirement_complete=True,
        )
    )

    second = replacements[0]
    assert uncaught == []
    assert first.state is CharacterSessionState.FAILED
    assert manager.current_session is second
    assert second.state is CharacterSessionState.INITIALIZING
    assert second.worker_generation == 2
    assert tts.retire_calls == []


def test_initialization_failure_accepts_nested_terminal_completion(
    qapp,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    request_id = session.pending_preload_request_id
    assert request_id is not None
    uncaught: list[BaseException] = []
    stages: list[str] = []
    monkeypatch.setattr(
        sys,
        "excepthook",
        lambda _kind, error, _traceback: uncaught.append(error),
    )

    def complete_failure_during_notification(event) -> None:
        stages.append(event.stage)
        if event.stage != "session_closing":
            return
        tts.runtime_retired.emit(
            TtsRuntimeRetired(
                worker_generation=1,
                character_session_id=session.character_session_id,
                reason="session_initialization_failed",
            )
        )

    manager.session_event.connect(complete_failure_during_notification)

    tts.preload_failed.emit(
        TtsPreloadFailure(
            request_id=request_id,
            code="load_failed",
            message="failed",
            stage="base_preload_failed",
            worker_generation=1,
            runtime_generation=RUNTIME,
            retirement_required=True,
        )
    )

    assert uncaught == []
    assert session.state is CharacterSessionState.FAILED
    assert session.worker_generation is None
    assert tts.retire_calls == []
    assert stages.count("session_closing") == 1
    assert stages.count("session_failed") == 1


def test_binding_invalidation_stops_after_nested_terminal_completion(
    qapp,
    tmp_path: Path,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    stages: list[str] = []

    def complete_during_binding_notification(event) -> None:
        stages.append(event.stage)
        if event.stage != "binding_invalidated":
            return
        tts.runtime_retired.emit(
            TtsRuntimeRetired(
                worker_generation=1,
                character_session_id=session.character_session_id,
                reason="worker_failure",
            )
        )

    manager.session_event.connect(complete_during_binding_notification)

    tts.prepared_voice_binding_invalidated.emit(
        TtsPreparedVoiceBindingInvalidated(
            worker_generation=1,
            runtime_generation=RUNTIME,
            character_session_id=session.character_session_id,
            reason="binding_lost",
        )
    )

    assert session.state is CharacterSessionState.FAILED
    assert session.worker_generation is None
    assert stages.count("binding_invalidated") == 1
    assert stages.count("session_closing") == 0
    assert stages.count("session_failed") == 1
    assert tts.retire_calls == []


@pytest.mark.parametrize(
    "invalid_kind",
    ["binding_none", "wrong_runtime", "wrong_session"],
)
def test_current_invalid_prepare_completion_fails_instead_of_hanging(
    qapp,
    tmp_path: Path,
    invalid_kind: str,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    prepare_id = advance_to_prepare(tts, session)
    binding = make_binding(session)
    result_runtime = RUNTIME
    result_session = session.character_session_id
    result_binding: PreparedVoiceBinding | None = binding
    if invalid_kind == "binding_none":
        result_binding = None
    elif invalid_kind == "wrong_runtime":
        result_runtime = "2" * 32
    else:
        result_session = "stale-session"

    tts.prepare_succeeded.emit(
        TtsPrepareResult(
            request_id=prepare_id,
            prepared_voice_id=binding.prepared_voice_id,
            runtime_generation=result_runtime,
            reference_revision=binding.reference_revision,
            cache_hit=False,
            binding=result_binding,
            worker_generation=session.worker_generation,
            character_session_id=result_session,
        )
    )

    assert session.pending_prepare_request_id is None
    assert session.state is CharacterSessionState.CLOSING
    assert session.failure is not None
    assert session.failure.code == "invalid_prepare_completion"
    assert len(tts.retire_calls) == 1
    generation = session.worker_generation
    assert generation is not None
    tts.runtime_retired.emit(
        TtsRuntimeRetired(
            generation,
            session.character_session_id,
            "session_initialization_failed",
        )
    )
    assert session.state is CharacterSessionState.FAILED


def test_stale_prepare_completion_is_ignored_without_failing_new_session(
    qapp, tmp_path: Path
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    first = manager.start_session(make_profile("a", "voice-a"))
    old_prepare_id = advance_to_prepare(tts, first)
    old_binding = make_binding(first)
    assert manager.close_current()
    tts.runtime_retired.emit(
        TtsRuntimeRetired(1, first.character_session_id, "character_switch")
    )

    second = manager.start_session(make_profile("b", "voice-b"))
    current_prepare_id = advance_to_prepare(tts, second)
    tts.prepare_succeeded.emit(
        TtsPrepareResult(
            request_id=old_prepare_id,
            prepared_voice_id=old_binding.prepared_voice_id,
            runtime_generation=RUNTIME,
            reference_revision=old_binding.reference_revision,
            cache_hit=False,
            binding=old_binding,
            worker_generation=1,
            character_session_id=first.character_session_id,
        )
    )

    assert second.state is CharacterSessionState.INITIALIZING
    assert second.pending_prepare_request_id == current_prepare_id
    current_binding = make_binding(second)
    tts.prepared_voice_binding = current_binding
    tts.prepare_succeeded.emit(
        TtsPrepareResult(
            request_id=current_prepare_id,
            prepared_voice_id=current_binding.prepared_voice_id,
            runtime_generation=RUNTIME,
            reference_revision=current_binding.reference_revision,
            cache_hit=False,
            binding=current_binding,
            worker_generation=2,
            character_session_id=second.character_session_id,
        )
    )
    assert second.state is CharacterSessionState.ACTIVE
