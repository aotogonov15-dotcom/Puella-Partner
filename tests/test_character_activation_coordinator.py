from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from app.models.character_activation import (
    ActiveSnapshot,
    ActivatingSnapshot,
    ActivationCleanupStatus,
    ActivationError,
    ActivationId,
    CharacterActivationPlan,
    FailedSnapshot,
    NoCharacterSnapshot,
    ProductActivationState,
    ShuttingDownSnapshot,
    TextOnlySnapshot,
)
from app.models.character_profile import CharacterProfile
from app.models.character_session import ResolvedCharacterLora
from app.models.voice_profile import (
    ResolvedNeutralVoiceProfile,
    ResolvedVoiceProfile,
)
from app.services.character_activation_coordinator import (
    ActivationAttempt,
    ActivationCommitOutcome,
    ActivationCommitReason,
    ActivationRequestOutcome,
    ActivationRequestReason,
    ActivationRequestResult,
    CharacterActivationCoordinator,
)


def make_profile(character_id: str) -> CharacterProfile:
    return CharacterProfile(
        character_id=character_id,
        display_name=character_id.upper(),
        first_person="私",
        personality=[f"personality-{character_id}"],
        speaking_style=[f"style-{character_id}"],
        relationship="partner",
        response_rules=[f"rule-{character_id}"],
        voice_profile_id=f"voice-{character_id}",
    )


def make_voice(
    character_id: str,
    *,
    preprocessing: dict[str, object] | None = None,
    backend_options: dict[str, object] | None = None,
) -> ResolvedVoiceProfile:
    return ResolvedVoiceProfile(
        voice_profile_id=f"voice-{character_id}",
        revision=1,
        neutral=ResolvedNeutralVoiceProfile(
            reference_audio=Path(f"C:/private/{character_id}.wav"),
            preprocessing=preprocessing or {},
            backend_options=backend_options or {},
        ),
    )


def make_plan(character_id: str, *, text_only: bool = False) -> CharacterActivationPlan:
    return CharacterActivationPlan.from_resolved_profile(
        make_profile(character_id),
        voice_profile=None if text_only else make_voice(character_id),
    )


def accept_attempt(
    coordinator: CharacterActivationCoordinator,
    character_id: str,
    *,
    text_only: bool = False,
) -> ActivationAttempt:
    result = coordinator.accept(make_plan(character_id, text_only=text_only))
    assert result.outcome is ActivationRequestOutcome.ACCEPTED
    assert result.attempt is not None
    return result.attempt


def fail_attempt(
    coordinator: CharacterActivationCoordinator,
    attempt: ActivationAttempt,
    *,
    code: str = "activation_failed",
) -> None:
    assert coordinator.report_failure(
        attempt,
        ActivationError(code=code, stage="prepare", reason="test"),
        cleanup_status=ActivationCleanupStatus.PENDING,
    )


def test_initial_state_has_no_activation_and_coherent_snapshot() -> None:
    coordinator = CharacterActivationCoordinator()

    assert coordinator.current is None
    assert coordinator.desired is None
    assert not coordinator.shutdown_started
    assert coordinator.operation is None
    assert coordinator.failure is None
    assert coordinator.cleanup_status is None
    assert coordinator.snapshot == NoCharacterSnapshot()
    assert coordinator.snapshot.state is ProductActivationState.NO_CHARACTER


def test_first_accept_creates_desired_attempt_and_activating_snapshot() -> None:
    coordinator = CharacterActivationCoordinator()

    attempt = accept_attempt(coordinator, "b")

    assert coordinator.desired is attempt
    assert coordinator.current is None
    assert coordinator.has_authority(attempt)
    assert coordinator.can_start_activation(attempt)
    snapshot = coordinator.snapshot
    assert isinstance(snapshot, ActivatingSnapshot)
    assert snapshot.target.activation_id == attempt.activation_id
    assert snapshot.target.character_id == "b"
    assert snapshot.stage == "accepted"
    assert snapshot.from_display is None


@pytest.mark.parametrize(
    ("text_only", "snapshot_type", "expected_state"),
    [
        (False, ActiveSnapshot, ProductActivationState.ACTIVE),
        (True, TextOnlySnapshot, ProductActivationState.TEXT_ONLY),
    ],
)
def test_commit_moves_desired_to_voice_or_text_only_current(
    text_only: bool,
    snapshot_type: type[ActiveSnapshot] | type[TextOnlySnapshot],
    expected_state: ProductActivationState,
) -> None:
    coordinator = CharacterActivationCoordinator()
    attempt = accept_attempt(coordinator, "a", text_only=text_only)

    result = coordinator.commit(attempt)

    assert result.outcome is ActivationCommitOutcome.COMMITTED
    assert result.reason is ActivationCommitReason.COMMITTED
    assert coordinator.current is attempt
    assert coordinator.desired is None
    assert coordinator.operation is None
    assert coordinator.has_authority(attempt)
    assert isinstance(coordinator.snapshot, snapshot_type)
    assert coordinator.snapshot.state is expected_state


def test_same_current_is_no_op_without_new_identity_or_notification() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt = accept_attempt(coordinator, "a")
    assert coordinator.commit(attempt).outcome is ActivationCommitOutcome.COMMITTED
    notifications: list[object] = []
    coordinator.state_changed.connect(notifications.append)

    result = coordinator.accept(make_plan("a"))

    assert result.outcome is ActivationRequestOutcome.NO_OP
    assert result.reason is ActivationRequestReason.SAME_CURRENT
    assert result.attempt is attempt
    assert result.attempt.activation_id == attempt.activation_id
    assert coordinator.current is attempt
    assert notifications == []


def test_same_desired_is_no_op_without_new_identity_or_stage_restart() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt = accept_attempt(coordinator, "b")
    assert coordinator.update_stage(attempt, "voice_prepare")
    notifications: list[object] = []
    coordinator.state_changed.connect(notifications.append)

    result = coordinator.accept(make_plan("b"))

    assert result.outcome is ActivationRequestOutcome.NO_OP
    assert result.reason is ActivationRequestReason.SAME_DESIRED
    assert result.attempt is attempt
    assert coordinator.operation is not None
    assert coordinator.operation.stage == "voice_prepare"
    assert notifications == []


def test_supersede_invalidates_old_authority_and_keeps_one_desired() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt_a = accept_attempt(coordinator, "a")
    coordinator.commit(attempt_a)

    attempt_b = accept_attempt(coordinator, "b")
    assert not attempt_a.has_authority
    assert coordinator.current is None
    assert coordinator.from_display is not None
    assert coordinator.from_display.character_id == "a"

    attempt_c = accept_attempt(coordinator, "c")

    assert not attempt_b.has_authority
    assert coordinator.desired is attempt_c
    assert coordinator.current is None
    assert coordinator.from_display is not None
    assert coordinator.from_display.character_id == "a"
    stale_commit = coordinator.commit(attempt_b)
    assert stale_commit.reason is ActivationCommitReason.STALE_OR_INVALID
    assert coordinator.desired is attempt_c
    assert coordinator.commit(attempt_c).outcome is ActivationCommitOutcome.COMMITTED
    assert coordinator.current is attempt_c


def test_stale_failure_cannot_overwrite_newer_desired_or_its_stage() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt_b = accept_attempt(coordinator, "b")
    attempt_c = accept_attempt(coordinator, "c")
    assert coordinator.update_stage(attempt_c, "session_reserved")

    changed = coordinator.report_failure(
        attempt_b,
        ActivationError(code="late_b", stage="prepare"),
        cleanup_status=ActivationCleanupStatus.COMPLETE,
    )

    assert not changed
    assert coordinator.desired is attempt_c
    assert coordinator.failure is None
    assert coordinator.operation is not None
    assert coordinator.operation.stage == "session_reserved"


def test_failed_target_requires_explicit_retry_and_retry_gets_a_new_identity() -> None:
    coordinator = CharacterActivationCoordinator()
    failed = accept_attempt(coordinator, "b")
    fail_attempt(coordinator, failed)

    ordinary_selection = coordinator.accept(make_plan("b"))
    retry = coordinator.retry(failed)

    assert ordinary_selection.outcome is ActivationRequestOutcome.REJECTED
    assert ordinary_selection.reason is ActivationRequestReason.RETRY_REQUIRED
    assert retry.outcome is ActivationRequestOutcome.ACCEPTED
    assert retry.attempt is not None
    assert retry.attempt.activation_id != failed.activation_id
    assert not failed.has_authority
    assert retry.attempt.has_authority
    assert coordinator.desired is retry.attempt
    assert coordinator.failure is None


def test_failure_is_visible_before_independently_reported_cleanup_completion() -> None:
    coordinator = CharacterActivationCoordinator()
    failed = accept_attempt(coordinator, "b")
    fail_attempt(coordinator, failed, code="voice_prepare_failed")

    snapshot = coordinator.snapshot
    assert isinstance(snapshot, FailedSnapshot)
    assert snapshot.failure.activation_id == failed.activation_id
    assert snapshot.failure.error.code == "voice_prepare_failed"
    assert snapshot.cleanup_status is ActivationCleanupStatus.PENDING
    assert not failed.has_authority

    assert coordinator.update_cleanup_status(
        failed,
        ActivationCleanupStatus.COMPLETE,
    )
    completed = coordinator.snapshot
    assert isinstance(completed, FailedSnapshot)
    assert completed.failure == snapshot.failure
    assert completed.cleanup_status is ActivationCleanupStatus.COMPLETE


def test_shutdown_while_activating_is_monotonic_and_rejects_actions() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt = accept_attempt(coordinator, "b")

    assert coordinator.begin_shutdown()

    assert not coordinator.begin_shutdown()
    assert coordinator.shutdown_started
    assert coordinator.desired is None
    assert coordinator.current is None
    assert not attempt.has_authority
    assert not coordinator.can_start_activation(attempt)
    assert isinstance(coordinator.snapshot, ShuttingDownSnapshot)
    assert coordinator.commit(attempt).reason is ActivationCommitReason.SHUTDOWN_STARTED
    assert coordinator.accept(make_plan("c")).reason is (
        ActivationRequestReason.SHUTDOWN_STARTED
    )
    assert coordinator.reactivate(make_plan("b")).reason is (
        ActivationRequestReason.SHUTDOWN_STARTED
    )
    assert coordinator.retry(attempt).reason is ActivationRequestReason.SHUTDOWN_STARTED


def test_shutdown_while_active_invalidates_current_and_prevents_new_selection() -> None:
    coordinator = CharacterActivationCoordinator()
    current = accept_attempt(coordinator, "a")
    coordinator.commit(current)

    assert coordinator.begin_shutdown()

    assert coordinator.current is None
    assert not current.has_authority
    assert not coordinator.has_authority(current)
    assert coordinator.accept(make_plan("b")).outcome is (
        ActivationRequestOutcome.REJECTED
    )


def test_f4_shutdown_commits_authority_closure_before_closer_reentry() -> None:
    coordinator = CharacterActivationCoordinator()
    activation_a = accept_attempt(coordinator, "a")
    assert coordinator.commit(activation_a).outcome is ActivationCommitOutcome.COMMITTED
    activation_b = accept_attempt(coordinator, "b")
    notifications: list[object] = []
    events: list[str] = []
    observations: dict[str, object] = {}
    coordinator.state_changed.connect(notifications.append)
    coordinator.state_changed.connect(lambda _snapshot: events.append("published"))

    def reenter_during_closer() -> None:
        events.append("closer")
        observations["shutdown_started"] = coordinator.shutdown_started
        observations["a_authority"] = coordinator.has_authority(activation_a)
        observations["b_authority"] = coordinator.has_authority(activation_b)
        observations["accept"] = coordinator.accept(make_plan("b"))
        observations["commit"] = coordinator.commit(activation_b)
        observations["retry"] = coordinator.retry(activation_b)
        observations["reactivate"] = coordinator.reactivate(make_plan("b"))
        observations["nested_shutdown"] = coordinator.begin_shutdown()
        observations["notifications_during_closer"] = tuple(notifications)

    assert coordinator.register_shutdown_admission_closer(reenter_during_closer)

    assert coordinator.begin_shutdown()

    assert observations["shutdown_started"] is True
    assert observations["a_authority"] is False
    assert observations["b_authority"] is False
    assert observations["nested_shutdown"] is False
    assert observations["notifications_during_closer"] == ()
    accept_result = observations["accept"]
    assert isinstance(accept_result, ActivationRequestResult)
    assert accept_result.reason is ActivationRequestReason.SHUTDOWN_STARTED
    commit_result = observations["commit"]
    assert commit_result.reason is ActivationCommitReason.SHUTDOWN_STARTED  # type: ignore[union-attr]
    retry_result = observations["retry"]
    assert retry_result.reason is ActivationRequestReason.SHUTDOWN_STARTED  # type: ignore[union-attr]
    reactivate_result = observations["reactivate"]
    assert reactivate_result.reason is ActivationRequestReason.SHUTDOWN_STARTED  # type: ignore[union-attr]
    assert events == ["closer", "published"]
    assert len(notifications) == 1
    assert isinstance(notifications[0], ShuttingDownSnapshot)


def test_f4_shutdown_remains_committed_when_one_closer_raises() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt = accept_attempt(coordinator, "a")
    later_closer_observations: list[tuple[bool, bool]] = []

    def failing_closer() -> None:
        raise RuntimeError("expected closer failure")

    coordinator.register_shutdown_admission_closer(failing_closer)
    coordinator.register_shutdown_admission_closer(
        lambda: later_closer_observations.append(
            (coordinator.shutdown_started, coordinator.has_authority(attempt))
        )
    )

    assert coordinator.begin_shutdown()

    assert later_closer_observations == [(True, False)]
    assert coordinator.shutdown_started
    assert isinstance(coordinator.snapshot, ShuttingDownSnapshot)
    assert not coordinator.begin_shutdown()


def test_reentrant_accept_can_start_shutdown_without_resurrection() -> None:
    coordinator = CharacterActivationCoordinator()

    def shutdown_on_activation(snapshot: object) -> None:
        if isinstance(snapshot, ActivatingSnapshot):
            coordinator.begin_shutdown()

    coordinator.state_changed.connect(shutdown_on_activation)

    result = coordinator.accept(make_plan("b"))

    assert result.attempt is not None
    assert coordinator.shutdown_started
    assert coordinator.desired is None
    assert not result.attempt.has_authority
    assert not coordinator.can_start_activation(result.attempt)
    assert isinstance(coordinator.snapshot, ShuttingDownSnapshot)


def test_reentrant_accept_converges_all_subscribers_on_shutdown() -> None:
    coordinator = CharacterActivationCoordinator()
    passive_notifications: list[object] = []

    def shutdown_on_b_activation(snapshot: object) -> None:
        if (
            isinstance(snapshot, ActivatingSnapshot)
            and snapshot.target.character_id == "b"
        ):
            coordinator.begin_shutdown()

    coordinator.state_changed.connect(shutdown_on_b_activation)
    coordinator.state_changed.connect(passive_notifications.append)

    result = coordinator.accept(make_plan("b"))

    assert result.outcome is ActivationRequestOutcome.ACCEPTED
    assert isinstance(coordinator.snapshot, ShuttingDownSnapshot)
    assert passive_notifications
    assert passive_notifications[-1] == coordinator.snapshot
    assert [notification.state for notification in passive_notifications] == [
        ProductActivationState.ACTIVATING,
        ProductActivationState.SHUTTING_DOWN,
    ]


def test_reentrant_commit_can_accept_new_target_without_outer_overwrite() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt_b = accept_attempt(coordinator, "b")
    accepted_c: list[ActivationRequestResult] = []

    def accept_c_on_active(snapshot: object) -> None:
        if isinstance(snapshot, ActiveSnapshot):
            accepted_c.append(coordinator.accept(make_plan("c")))

    coordinator.state_changed.connect(accept_c_on_active)

    result = coordinator.commit(attempt_b)

    assert result.outcome is ActivationCommitOutcome.COMMITTED
    assert len(accepted_c) == 1
    accepted = accepted_c[0]
    assert accepted.outcome is ActivationRequestOutcome.ACCEPTED
    assert accepted.attempt is coordinator.desired
    assert coordinator.current is None
    assert not attempt_b.has_authority
    assert isinstance(coordinator.snapshot, ActivatingSnapshot)
    assert coordinator.snapshot.target.character_id == "c"


def test_reentrant_commit_converges_passive_subscriber_on_new_target() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt_b = accept_attempt(coordinator, "b")
    passive_notifications: list[object] = []

    def accept_c_on_b_active(snapshot: object) -> None:
        if (
            isinstance(snapshot, ActiveSnapshot)
            and snapshot.character.character_id == "b"
        ):
            coordinator.accept(make_plan("c"))

    coordinator.state_changed.connect(accept_c_on_b_active)
    coordinator.state_changed.connect(passive_notifications.append)

    result = coordinator.commit(attempt_b)

    assert result.outcome is ActivationCommitOutcome.COMMITTED
    assert coordinator.current is None
    assert coordinator.desired is not None
    assert coordinator.desired.plan.character_id == "c"
    assert isinstance(coordinator.snapshot, ActivatingSnapshot)
    assert coordinator.snapshot.target.character_id == "c"
    assert passive_notifications[-1] == coordinator.snapshot
    assert not any(
        isinstance(snapshot, ActiveSnapshot)
        and snapshot.character.character_id == "b"
        for snapshot in passive_notifications[1:]
    )


def test_reentrant_failure_converges_passive_subscriber_on_new_target() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt_b = accept_attempt(coordinator, "b")
    passive_notifications: list[object] = []

    def accept_c_on_b_failure(snapshot: object) -> None:
        if (
            isinstance(snapshot, FailedSnapshot)
            and snapshot.failure.target.character_id == "b"
        ):
            coordinator.accept(make_plan("c"))

    coordinator.state_changed.connect(accept_c_on_b_failure)
    coordinator.state_changed.connect(passive_notifications.append)

    assert coordinator.report_failure(
        attempt_b,
        ActivationError(code="b_failed", stage="prepare"),
        cleanup_status=ActivationCleanupStatus.PENDING,
    )

    assert coordinator.failure is None
    assert coordinator.desired is not None
    assert coordinator.desired.plan.character_id == "c"
    assert isinstance(coordinator.snapshot, ActivatingSnapshot)
    assert coordinator.snapshot.target.character_id == "c"
    assert passive_notifications[-1] == coordinator.snapshot
    assert not any(
        isinstance(snapshot, FailedSnapshot)
        and snapshot.failure.target.character_id == "b"
        for snapshot in passive_notifications[1:]
    )


def test_reentrant_stage_update_converges_passive_subscriber_on_new_target() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt_b = accept_attempt(coordinator, "b")
    passive_notifications: list[object] = []

    def accept_c_on_b_stage(snapshot: object) -> None:
        if (
            isinstance(snapshot, ActivatingSnapshot)
            and snapshot.target.character_id == "b"
            and snapshot.stage == "voice_prepare"
        ):
            coordinator.accept(make_plan("c"))

    coordinator.state_changed.connect(accept_c_on_b_stage)
    coordinator.state_changed.connect(passive_notifications.append)

    assert coordinator.update_stage(attempt_b, "voice_prepare")

    assert not attempt_b.has_authority
    assert coordinator.current is None
    assert coordinator.desired is not None
    assert coordinator.desired.plan.character_id == "c"
    assert isinstance(coordinator.snapshot, ActivatingSnapshot)
    assert coordinator.snapshot.target.character_id == "c"
    assert passive_notifications[-1] == coordinator.snapshot
    assert not any(
        isinstance(snapshot, ActivatingSnapshot)
        and snapshot.target.character_id == "b"
        for snapshot in passive_notifications[1:]
    )


def test_failure_of_current_active_attempt_is_visible_and_invalidates_authority() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt = accept_attempt(coordinator, "a")
    assert coordinator.commit(attempt).outcome is ActivationCommitOutcome.COMMITTED

    assert coordinator.report_failure(
        attempt,
        ActivationError(code="active_failed", stage="active"),
        cleanup_status=ActivationCleanupStatus.PENDING,
    )

    assert coordinator.current is None
    assert coordinator.desired is None
    assert not attempt.has_authority
    assert coordinator.failure is not None
    assert coordinator.failure.activation_id == attempt.activation_id
    assert isinstance(coordinator.snapshot, FailedSnapshot)
    assert coordinator.snapshot.state is ProductActivationState.FAILED


def test_failed_activation_cannot_commit_or_restore_authority() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt = accept_attempt(coordinator, "b")
    fail_attempt(coordinator, attempt)
    failed_snapshot = coordinator.snapshot

    result = coordinator.commit(attempt)

    assert result.outcome is ActivationCommitOutcome.REJECTED
    assert result.reason is ActivationCommitReason.STALE_OR_INVALID
    assert coordinator.current is None
    assert coordinator.desired is None
    assert not attempt.has_authority
    assert coordinator.snapshot == failed_snapshot


def test_stale_failure_cannot_overwrite_newer_visible_failure() -> None:
    coordinator = CharacterActivationCoordinator()
    attempt_b = accept_attempt(coordinator, "b")
    attempt_c = accept_attempt(coordinator, "c")
    fail_attempt(coordinator, attempt_c, code="c_failed")
    failure_c = coordinator.snapshot

    changed = coordinator.report_failure(
        attempt_b,
        ActivationError(code="late_b", stage="prepare"),
        cleanup_status=ActivationCleanupStatus.COMPLETE,
    )

    assert not changed
    assert coordinator.snapshot == failure_c
    assert isinstance(coordinator.snapshot, FailedSnapshot)
    assert coordinator.snapshot.failure.activation_id == attempt_c.activation_id
    assert coordinator.snapshot.failure.error.code == "c_failed"


def test_explicit_fresh_reactivation_replaces_same_current_with_new_identity() -> None:
    coordinator = CharacterActivationCoordinator()
    first = accept_attempt(coordinator, "a")
    coordinator.commit(first)

    fresh = coordinator.reactivate(make_plan("a"))

    assert fresh.outcome is ActivationRequestOutcome.ACCEPTED
    assert fresh.attempt is not None
    assert fresh.attempt.activation_id != first.activation_id
    assert not first.has_authority
    assert coordinator.current is None
    assert coordinator.desired is fresh.attempt


def test_plan_freezes_profile_instructions_and_nested_voice_configuration() -> None:
    profile = make_profile("a")
    preprocessing: dict[str, object] = {"nested": [1, 2]}
    backend_options: dict[str, object] = {"seed": 7}
    resolved_voice = make_voice(
        "a",
        preprocessing=preprocessing,
        backend_options=backend_options,
    )
    lora = ResolvedCharacterLora(
        path=Path("C:/private/a/lora"),
        backend="irodori",
        base_model_id="base-a",
    )

    plan = CharacterActivationPlan.from_resolved_profile(
        profile,
        voice_profile=resolved_voice,
        character_lora=lora,
    )
    frozen_instructions = plan.instructions
    profile.personality.append("mutated")
    preprocessing["nested"] = [99]
    backend_options["seed"] = 999

    assert plan.instructions == frozen_instructions
    assert "mutated" not in plan.instructions
    assert plan.voice_profile is not None
    assert plan.voice_profile.neutral.effective_settings() == {
        "seed": 7,
        "nested": [1, 2],
    }
    with pytest.raises(TypeError):
        plan.voice_profile.neutral.preprocessing["new"] = "value"
    with pytest.raises(FrozenInstanceError):
        plan.display_name = "changed"


def test_accepted_plan_isolated_from_nested_source_configuration_mutation() -> None:
    coordinator = CharacterActivationCoordinator()
    profile = make_profile("a")
    nested_levels = [1, {"gain": [2, 3]}]
    preprocessing: dict[str, object] = {"levels": nested_levels}
    backend_options: dict[str, object] = {"sampling": {"steps": [4, 5]}}
    resolved_voice = make_voice(
        "a",
        preprocessing=preprocessing,
        backend_options=backend_options,
    )
    source_lora = ResolvedCharacterLora(
        path=Path("C:/private/a/lora"),
        backend="irodori",
        base_model_id="base-a",
    )
    plan = CharacterActivationPlan.from_resolved_profile(
        profile,
        voice_profile=resolved_voice,
        character_lora=source_lora,
    )

    attempt = coordinator.accept(plan).attempt
    assert attempt is not None
    profile.personality.append("mutated-after-accept")
    nested_levels.append(99)
    gain = nested_levels[1]
    assert isinstance(gain, dict)
    gain["gain"] = [999]
    sampling = backend_options["sampling"]
    assert isinstance(sampling, dict)
    sampling["steps"] = [999]

    assert "mutated-after-accept" not in attempt.plan.instructions
    assert attempt.plan.voice_profile is not None
    assert attempt.plan.voice_profile.neutral.effective_settings() == {
        "sampling": {"steps": [4, 5]},
        "levels": [1, {"gain": [2, 3]}],
    }
    assert attempt.plan.character_lora == source_lora
    assert attempt.plan.character_lora is not source_lora


def test_activation_identity_is_runtime_only_exact_and_not_a_session_identity() -> None:
    coordinator = CharacterActivationCoordinator()
    profile = make_profile("a")
    attempt = coordinator.accept(
        CharacterActivationPlan.from_resolved_profile(
            profile,
            voice_profile=make_voice("a"),
        )
    ).attempt
    assert attempt is not None

    assert attempt.activation_id == ActivationId(attempt.activation_id.value)
    assert attempt.activation_id != attempt.activation_id.value
    assert not hasattr(attempt, "character_session_id")
    assert not hasattr(attempt, "runtime_generation")
    assert not hasattr(attempt, "request_id")
    assert not hasattr(attempt, "to_persistent_dict")
    assert "activation_id" not in profile.to_persistent_dict()
    with pytest.raises(FrozenInstanceError):
        attempt.activation_id = ActivationId.create()
    with pytest.raises(TypeError):
        _ = attempt.activation_id < ActivationId.create()


def test_stale_cleanup_and_stage_updates_cannot_mutate_a_newer_attempt() -> None:
    coordinator = CharacterActivationCoordinator()
    failed_b = accept_attempt(coordinator, "b")
    fail_attempt(coordinator, failed_b)
    attempt_c = accept_attempt(coordinator, "c")

    assert not coordinator.update_cleanup_status(
        failed_b,
        ActivationCleanupStatus.COMPLETE,
    )
    assert not coordinator.update_stage(failed_b, "late_b")
    assert coordinator.desired is attempt_c
    assert coordinator.operation is not None
    assert coordinator.operation.stage == "accepted"
    assert coordinator.failure is None


def test_exact_work_admission_opens_only_after_prepublication_preparation() -> None:
    coordinator = CharacterActivationCoordinator()
    prepared: list[ActivationAttempt] = []
    observations: list[tuple[bool, bool]] = []

    def prepare(attempt: ActivationAttempt) -> None:
        assert coordinator.desired is None
        assert not attempt.admits_new_work
        assert not coordinator.can_start_work(attempt)
        prepared.append(attempt)

    coordinator.register_work_admission_preparer(prepare)
    coordinator.state_changed.connect(
        lambda _snapshot: observations.append(
            (
                coordinator.desired is prepared[0],
                coordinator.can_start_work(prepared[0]),
            )
        )
    )

    result = coordinator.accept(make_plan("b"))

    assert result.attempt is prepared[0]
    assert result.attempt.admits_new_work
    assert observations == [(True, True)]


def test_supersede_failure_and_shutdown_close_work_admission_before_callbacks() -> None:
    coordinator = CharacterActivationCoordinator()
    first = coordinator.accept(make_plan("a"))
    assert first.attempt is not None
    attempt_a = first.attempt
    supersede_observations: list[bool] = []
    coordinator.state_changed.connect(
        lambda snapshot: (
            supersede_observations.append(attempt_a.admits_new_work)
            if getattr(getattr(snapshot, "target", None), "character_id", None)
            == "b"
            else None
        )
    )

    second = coordinator.reactivate(make_plan("b"))
    assert second.attempt is not None
    attempt_b = second.attempt
    assert supersede_observations == [False]

    failure_observations: list[bool] = []
    coordinator.state_changed.connect(
        lambda snapshot: (
            failure_observations.append(attempt_b.admits_new_work)
            if isinstance(snapshot, FailedSnapshot)
            else None
        )
    )
    assert coordinator.report_failure(
        attempt_b,
        ActivationError(code="failed", stage="test"),
        cleanup_status=ActivationCleanupStatus.PENDING,
    )
    assert failure_observations == [False]

    retry = coordinator.retry(attempt_b)
    assert retry.attempt is not None
    retry_attempt = retry.attempt
    shutdown_observations: list[bool] = []
    coordinator.state_changed.connect(
        lambda snapshot: (
            shutdown_observations.append(retry_attempt.admits_new_work)
            if isinstance(snapshot, ShuttingDownSnapshot)
            else None
        )
    )
    assert coordinator.begin_shutdown()
    assert shutdown_observations == [False]
