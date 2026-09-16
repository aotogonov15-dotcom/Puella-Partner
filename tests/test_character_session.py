from __future__ import annotations

import json
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Signal

from app.models.character_profile import (
    CharacterLoraCompatibility,
    CharacterLoraConfig,
    CharacterProfile,
)
from app.models.character_session import (
    CharacterSession,
    CharacterSessionFailure,
    CharacterSessionSpec,
    CharacterSessionState,
)
from app.models.voice_profile import ResolvedNeutralVoiceProfile, freeze_mapping
from app.services.character_session_manager import CharacterSessionManager
from app.services.tts_service import (
    PreparedVoiceBinding,
    TtsCharacterClaimFailure,
    TtsCharacterClaimResult,
    TtsPreloadFailure,
    TtsPreloadResult,
    TtsPrepareResult,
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
        worker_generation=1,
        runtime_generation=RUNTIME,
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
    session.worker_generation = 1
    session.runtime_generation = RUNTIME
    session.activate(make_binding(session))
    assert session.can_accept_speech


def test_failed_and_closed_sessions_cannot_revive(tmp_path: Path) -> None:
    failed = CharacterSession(make_spec(tmp_path / "voice-a.wav"))
    failed.fail_without_runtime(CharacterSessionFailure("bad", "profile"))
    with pytest.raises(RuntimeError, match="cannot activate"):
        failed.activate(make_binding(failed))

    closed = CharacterSession(make_spec(tmp_path / "voice-b.wav"))
    closed.begin_closing()
    closed.finish_retirement()
    with pytest.raises(RuntimeError, match="cannot activate"):
        closed.activate(make_binding(closed))


class FakeTtsService(QObject):
    preload_succeeded = Signal(object)
    preload_failed = Signal(object)
    preload_cancelled = Signal(object)
    character_claim_succeeded = Signal(object)
    character_claim_failed = Signal(object)
    character_claim_cancelled = Signal(object)
    prepare_succeeded = Signal(object)
    prepare_failed = Signal(object)
    prepare_cancelled = Signal(object)
    runtime_retired = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.preload_calls: list[dict[str, object]] = []
        self.claim_calls: list[dict[str, object]] = []
        self.prepare_calls: list[dict[str, object]] = []
        self.retire_calls: list[dict[str, object]] = []
        self.sync_claim_failure = False
        self.sync_retirement = False

    def preload(self, **kwargs: object) -> str:
        self.preload_calls.append(dict(kwargs))
        return str(kwargs["request_id"])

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
    tts.preload_succeeded.emit(
        TtsPreloadResult(
            request_id=request_id,
            already_loaded=False,
            protocol_version=4,
            capabilities=frozenset(
                {"no_ref", "prepared_voice_handles", "character_sessions"}
            ),
            runtime_generation=RUNTIME,
            worker_generation=1,
            character_session_mode="explicit",
            character_state="unclaimed",
        )
    )


def activate_session(tts: FakeTtsService, session: CharacterSession) -> None:
    emit_preload_success(tts, session)
    claim_id = str(tts.claim_calls[-1]["request_id"])
    tts.character_claim_succeeded.emit(
        TtsCharacterClaimResult(
            request_id=claim_id,
            worker_generation=1,
            runtime_generation=RUNTIME,
            character_session_id=session.character_session_id,
            character_state="character_locked",
            voice_kind="base",
            already_claimed=False,
        )
    )
    prepare_id = str(tts.prepare_calls[-1]["request_id"])
    binding = make_binding(session)
    tts.prepare_succeeded.emit(
        TtsPrepareResult(
            request_id=prepare_id,
            prepared_voice_id=binding.prepared_voice_id,
            runtime_generation=RUNTIME,
            reference_revision=binding.reference_revision,
            cache_hit=False,
            binding=binding,
            worker_generation=1,
            character_session_id=session.character_session_id,
        )
    )


def test_manager_activates_only_after_correlated_claim_and_neutral_prepare(
    qapp, tmp_path: Path
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    assert session.state is CharacterSessionState.INITIALIZING
    assert not manager.can_accept_speech

    activate_session(tts, session)

    assert manager.current_session is session
    assert session.state is CharacterSessionState.ACTIVE
    assert manager.can_accept_speech
    assert session.neutral_binding is not None


def test_stale_callback_cannot_transition_superseding_current_session(
    qapp, tmp_path: Path
) -> None:
    tts, manager = make_manager_environment(tmp_path)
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
