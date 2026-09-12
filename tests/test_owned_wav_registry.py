from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import random
import subprocess
from uuid import UUID

import pytest

from app.services.owned_wav_registry import (
    DEFAULT_CLEANUP_RETRY_DELAYS_MS,
    OwnedWavLimitExceeded,
    OwnedWavFact,
    OwnedWavRegistry,
    OwnedWavState,
    OwnershipBoundaryError,
    RegistryClosedError,
    SessionLockUnavailable,
)


def make_directory_reparse(link: Path, target: Path) -> None:
    if os.name != "nt":
        link.symlink_to(target, target_is_directory=True)
        return
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        pytest.skip(f"directory junctions are unavailable: {completed.stderr}")


def test_reservations_use_internal_uuid_names_inside_session_root(tmp_path: Path) -> None:
    registry = OwnedWavRegistry(tmp_path)
    path = registry.reserve("external-request-id")

    UUID(registry.session_id)
    UUID(path.stem)
    assert path.parent == registry.session_root
    assert registry.owns(path)
    assert not registry.owns(tmp_path / "unknown.wav")
    assert registry.get("external-request-id").state is OwnedWavState.RESERVED


def test_only_owned_expected_path_can_be_validated_or_deleted(tmp_path: Path) -> None:
    registry = OwnedWavRegistry(tmp_path)
    path = registry.reserve("owned")
    unknown = registry.session_root / "unknown.wav"
    unknown.write_bytes(b"do not delete")
    registry.mark_writing("owned")

    assert not registry.request_cleanup("owned")
    with pytest.raises(ValueError):
        registry.mark_ready("owned", tmp_path / "outside.wav")
    registry.mark_generation_terminal("owned")
    path.write_bytes(b"owned")
    assert registry.request_cleanup("owned")
    assert not path.exists()
    assert unknown.exists()
    with pytest.raises(KeyError):
        registry.request_cleanup("unknown")


def test_backend_reference_blocks_cleanup_until_release(tmp_path: Path) -> None:
    registry = OwnedWavRegistry(tmp_path)
    path = registry.reserve("owned")
    path.write_bytes(b"owned")
    registry.mark_writing("owned")
    registry.mark_ready("owned", path)
    registry.mark_referenced("owned")

    assert not registry.request_cleanup("owned")
    assert path.exists()
    registry.mark_released("owned")
    assert registry.request_cleanup("owned")


def test_delete_failure_remains_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = OwnedWavRegistry(tmp_path)
    path = registry.reserve("owned")
    path.write_bytes(b"owned")
    original_unlink = Path.unlink
    attempts = 0

    def flaky_unlink(candidate: Path, *args: object, **kwargs: object) -> None:
        nonlocal attempts
        if candidate == path and attempts == 0:
            attempts += 1
            raise PermissionError("busy")
        original_unlink(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    assert not registry.request_cleanup("owned")
    assert registry.get("owned").state is OwnedWavState.CLEANUP_PENDING
    assert registry.retry_cleanup() == ("owned",)
    assert registry.get("owned").state is OwnedWavState.DELETED


def test_cleanup_uses_bounded_automatic_retry_schedule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduled: list[tuple[int, Callable[[], None]]] = []
    registry = OwnedWavRegistry(
        tmp_path,
        cleanup_retry_scheduler=lambda delay, callback: scheduled.append(
            (delay, callback)
        ),
    )
    path = registry.reserve("owned")
    path.write_bytes(b"owned")
    registry.mark_writing("owned")
    registry.mark_ready("owned", path)
    untouched = registry.reserve("untouched")
    untouched.write_bytes(b"untouched")
    registry.mark_writing("untouched")
    registry.mark_ready("untouched", untouched)
    original_unlink = Path.unlink
    failures_remaining = 3

    def temporarily_busy(candidate: Path, *args: object, **kwargs: object) -> None:
        nonlocal failures_remaining
        if candidate == path and failures_remaining:
            failures_remaining -= 1
            raise PermissionError("busy")
        original_unlink(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", temporarily_busy)
    assert not registry.request_cleanup("owned")

    observed_delays: list[int] = []
    while scheduled:
        delay, callback = scheduled.pop(0)
        observed_delays.append(delay)
        callback()

    assert observed_delays == [100, 500, 2_000]
    assert registry.get("owned").delete_confirmed
    assert not path.exists()
    assert not registry.get("untouched").cleanup_requested
    assert untouched.exists()


def test_owned_file_limit_counts_cleanup_backlog_but_not_deleted(tmp_path: Path) -> None:
    registry = OwnedWavRegistry(tmp_path, max_files=1)
    first = registry.reserve("first")
    first.write_bytes(b"wav")
    with pytest.raises(OwnedWavLimitExceeded):
        registry.reserve("second")
    assert registry.request_cleanup("first")
    registry.reserve("second")


def test_live_session_lock_prevents_second_owner(tmp_path: Path) -> None:
    session_id = "12345678123456781234567812345678"
    registry = OwnedWavRegistry(tmp_path, session_id=session_id)
    try:
        with pytest.raises(SessionLockUnavailable):
            OwnedWavRegistry(tmp_path, session_id=session_id)
    finally:
        registry.close()


def test_mutation_is_rejected_after_registry_close(tmp_path: Path) -> None:
    registry = OwnedWavRegistry(tmp_path)
    path = registry.reserve("owned")
    registry.close()

    with pytest.raises(RegistryClosedError):
        registry.reserve("late")
    with pytest.raises(RegistryClosedError):
        registry.mark_writing("owned")
    with pytest.raises(RegistryClosedError):
        registry.request_cleanup("owned")
    assert not registry.owns(path)


def test_preexisting_session_reparse_redirect_is_rejected(tmp_path: Path) -> None:
    output_root = tmp_path / "outputs"
    foreign = tmp_path / "foreign"
    output_root.mkdir()
    foreign.mkdir()
    session_id = "12345678123456781234567812345678"
    session_path = output_root / session_id
    make_directory_reparse(session_path, foreign)

    with pytest.raises(OwnershipBoundaryError):
        OwnedWavRegistry(output_root, session_id=session_id)


def test_session_identity_change_blocks_foreign_cleanup(tmp_path: Path) -> None:
    output_root = tmp_path / "outputs"
    foreign = tmp_path / "foreign"
    registry = OwnedWavRegistry(output_root)
    path = registry.reserve("owned")
    path.write_bytes(b"owned")
    displaced = tmp_path / "original-session"
    foreign.mkdir()
    try:
        registry.session_root.rename(displaced)
        make_directory_reparse(registry.session_root, foreign)
    except OSError:
        # Windows may deny replacement while the registry's lock file is
        # open. That is already a safe outcome; other platforms continue to
        # exercise the explicit identity check below.
        assert registry.owns(path)
        assert path.read_bytes() == b"owned"
        registry.close()
        return
    foreign_path = foreign / path.name
    foreign_path.write_bytes(b"foreign")

    try:
        with pytest.raises(OwnershipBoundaryError):
            registry.request_cleanup("owned")
        assert foreign_path.read_bytes() == b"foreign"
    finally:
        registry.close()


def test_manifest_failure_after_unlink_remains_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = OwnedWavRegistry(tmp_path)
    path = registry.reserve("owned")
    path.write_bytes(b"owned")
    original_persist = registry._persist
    failed = False

    def fail_deleted_once() -> None:
        nonlocal failed
        record = registry.get("owned")
        if record is not None and record.state is OwnedWavState.DELETED and not failed:
            failed = True
            raise OSError("manifest replace failed")
        original_persist()

    monkeypatch.setattr(registry, "_persist", fail_deleted_once)
    assert not registry.request_cleanup("owned")
    assert not path.exists()
    assert registry.get("owned").state is OwnedWavState.DELETED
    assert registry.get("owned").manifest_dirty

    monkeypatch.setattr(registry, "_persist", original_persist)
    assert registry.retry_cleanup() == ("owned",)
    assert registry.get("owned").state is OwnedWavState.DELETED


def test_manifest_failure_after_unlink_uses_automatic_retry_without_reunlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduled: list[tuple[int, Callable[[], None]]] = []
    registry = OwnedWavRegistry(
        tmp_path,
        cleanup_retry_scheduler=lambda delay, callback: scheduled.append(
            (delay, callback)
        ),
    )
    path = registry.reserve("owned")
    path.write_bytes(b"owned")
    original_persist = registry._persist
    original_unlink = Path.unlink
    manifest_failures_remaining = 3
    owned_unlinks = 0

    def fail_deleted_manifest_temporarily() -> None:
        nonlocal manifest_failures_remaining
        record = registry.get("owned")
        if (
            record is not None
            and record.delete_confirmed
            and record.manifest_dirty
            and manifest_failures_remaining
        ):
            manifest_failures_remaining -= 1
            raise OSError("manifest replace failed")
        original_persist()

    def count_owned_unlink(
        candidate: Path,
        *args: object,
        **kwargs: object,
    ) -> None:
        nonlocal owned_unlinks
        if candidate == path:
            owned_unlinks += 1
        original_unlink(candidate, *args, **kwargs)

    monkeypatch.setattr(registry, "_persist", fail_deleted_manifest_temporarily)
    monkeypatch.setattr(Path, "unlink", count_owned_unlink)

    assert not registry.request_cleanup("owned")
    assert registry.cleanup_responsibility_accepted("owned")
    assert registry.get("owned").delete_confirmed
    assert registry.get("owned").manifest_dirty

    observed_delays: list[int] = []
    while scheduled:
        delay, callback = scheduled.pop(0)
        observed_delays.append(delay)
        callback()

    assert observed_delays == [100, 500, 2_000]
    assert owned_unlinks == 1
    assert registry.get("owned").delete_confirmed
    assert not registry.get("owned").manifest_dirty


def test_mark_released_persist_failure_keeps_physical_release_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = OwnedWavRegistry(tmp_path)
    path = registry.reserve("owned")
    path.write_bytes(b"owned")
    registry.mark_writing("owned")
    registry.mark_ready("owned", path)
    registry.mark_referenced("owned")
    original_persist = registry._persist
    failed = False

    def fail_released_once() -> None:
        nonlocal failed
        record = registry.get("owned")
        if record is not None and record.state is OwnedWavState.RELEASED and not failed:
            failed = True
            raise OSError("manifest replace failed")
        original_persist()

    monkeypatch.setattr(registry, "_persist", fail_released_once)
    with pytest.raises(OSError):
        registry.mark_released("owned")

    assert registry.get("owned").state is OwnedWavState.RELEASED
    assert path.exists()
    registry.mark_released("owned")

    monkeypatch.setattr(registry, "_persist", original_persist)
    assert registry.retry_cleanup() == ("owned",)
    assert registry.get("owned").state is OwnedWavState.DELETED
    assert not path.exists()


@pytest.mark.parametrize("initial_state", ["reserved", "ready"])
def test_cleanup_intent_persist_failure_remains_retryable_and_frees_capacity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initial_state: str,
) -> None:
    registry = OwnedWavRegistry(tmp_path, max_files=1)
    path = registry.reserve("owned")
    if initial_state == "ready":
        path.write_bytes(b"owned")
        registry.mark_writing("owned")
        registry.mark_ready("owned", path)

    original_persist = registry._persist
    storage_available = False

    def fail_cleanup_intent_while_storage_is_unavailable() -> None:
        record = registry.get("owned")
        if (
            record is not None
            and record.state is OwnedWavState.CLEANUP_PENDING
            and not storage_available
        ):
            raise OSError("manifest replace failed")
        original_persist()

    monkeypatch.setattr(
        registry,
        "_persist",
        fail_cleanup_intent_while_storage_is_unavailable,
    )
    assert not registry.request_cleanup("owned")
    assert not registry.request_cleanup("owned")
    assert registry.get("owned").state is OwnedWavState.CLEANUP_PENDING
    assert path.exists() is (initial_state == "ready")
    with pytest.raises(OwnedWavLimitExceeded):
        registry.reserve("blocked")

    storage_available = True
    assert registry.retry_cleanup() == ("owned",)
    assert registry.get("owned").state is OwnedWavState.DELETED
    assert not path.exists()
    registry.reserve("replacement")


def test_manifest_temp_collision_never_truncates_foreign_hard_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = OwnedWavRegistry(tmp_path / "outputs")
    foreign = tmp_path / "foreign.txt"
    foreign.write_bytes(b"foreign-content")
    collision = registry.session_root / ".manifest-collision.tmp"
    fresh = registry.session_root / ".manifest-fresh.tmp"
    try:
        os.link(foreign, collision)
    except OSError as exc:
        registry.close()
        pytest.skip(f"hard links are unavailable: {exc}")
    candidates = iter((collision, fresh))
    monkeypatch.setattr(registry, "_new_manifest_temp_path", lambda: next(candidates))

    try:
        registry.reserve("owned")
        assert foreign.read_bytes() == b"foreign-content"
        assert collision.read_bytes() == b"foreign-content"
        assert not fresh.exists()
    finally:
        registry.close()


def test_deleted_history_and_manifest_are_bounded(tmp_path: Path) -> None:
    registry = OwnedWavRegistry(tmp_path)
    try:
        for index in range(270):
            request_id = f"deleted-{index}"
            registry.reserve(request_id)
            assert registry.request_cleanup(request_id)

        assert len(registry._records) == 256
        manifest = json.loads(registry._manifest_path.read_text(encoding="utf-8"))
        assert manifest["files"] == []
        registry.reserve("new-live-record")
    finally:
        registry.close()


def test_retry_cleanup_is_safe_when_compaction_removes_later_snapshot_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = OwnedWavRegistry(tmp_path, max_files=300)
    b_path = registry.reserve("B")
    b_key = registry.get("B").reservation_key
    original_unlink = Path.unlink
    block_b_unlink = True

    def temporarily_block_b(
        candidate: Path,
        *args: object,
        **kwargs: object,
    ) -> None:
        if candidate == b_path and block_b_unlink:
            raise PermissionError("B is temporarily busy")
        original_unlink(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", temporarily_block_b)
    assert not registry.request_cleanup("B")
    block_b_unlink = False

    a_path = registry.reserve("A")
    registry.mark_writing("A")
    a_path.write_bytes(b"wav")
    registry.mark_ready("A", a_path)
    a_key = registry.get("A").reservation_key
    for index in range(256):
        request_id = f"history-{index}"
        registry.reserve(request_id)
        assert registry.request_cleanup(request_id)

    original_persist = registry._persist
    fail_a_deleted_persist = True

    def fail_a_manifest_after_unlink() -> None:
        record = registry.get_by_reservation_key(a_key)
        if (
            record is not None
            and record.delete_confirmed
            and record.manifest_dirty
            and fail_a_deleted_persist
        ):
            raise OSError("A manifest update temporarily failed")
        original_persist()

    monkeypatch.setattr(registry, "_persist", fail_a_manifest_after_unlink)
    assert not registry.request_cleanup("A")
    assert registry.get_by_reservation_key(a_key).manifest_dirty
    fail_a_deleted_persist = False

    completed = registry.retry_cleanup()

    assert completed == ("B",)
    assert registry.get_by_reservation_key(b_key) is None
    assert registry.get_by_reservation_key(a_key) is None
    assert len(registry._records) == 256
    assert all(
        record.delete_confirmed and not record.manifest_dirty
        for record in registry._records.values()
    )
    manifest = json.loads(registry._manifest_path.read_text(encoding="utf-8"))
    assert manifest["files"] == []


def test_ready_physical_fact_survives_persist_failure_and_recovers_capacity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = OwnedWavRegistry(tmp_path, max_files=1)
    path = registry.reserve("owned")
    registry.mark_writing("owned")
    path.write_bytes(b"owned")
    original_persist = registry._persist
    storage_available = False

    def fail_after_writer_finished() -> None:
        record = registry.get("owned")
        if record is not None and record.writer_finished and not storage_available:
            raise OSError("manifest unavailable")
        original_persist()

    monkeypatch.setattr(registry, "_persist", fail_after_writer_finished)
    with pytest.raises(OSError):
        registry.mark_ready("owned", path)

    record = registry.get("owned")
    assert record is not None
    assert record.writer_finished
    assert record.manifest_dirty
    assert not registry.request_cleanup("owned")
    assert registry.get("owned").cleanup_requested
    assert path.exists()

    storage_available = True
    assert registry.retry_cleanup() == ("owned",)
    assert registry.get("owned").delete_confirmed
    assert not path.exists()
    registry.reserve("replacement")


def test_explicit_ack_distinguishes_rejected_and_memory_accepted_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduled: list[tuple[int, Callable[[], None]]] = []
    registry = OwnedWavRegistry(
        tmp_path,
        cleanup_retry_scheduler=lambda delay, callback: scheduled.append(
            (delay, callback)
        ),
    )
    path = registry.reserve("owned")
    record = registry.get("owned")
    assert record is not None
    reservation_key = record.reservation_key
    original_assert_owned_path = registry._assert_owned_path

    def reject_before_acceptance(candidate: Path) -> None:
        if candidate == path:
            raise OwnershipBoundaryError("validation failed before acceptance")
        original_assert_owned_path(candidate)

    monkeypatch.setattr(registry, "_assert_owned_path", reject_before_acceptance)
    with pytest.raises(OwnershipBoundaryError):
        registry.request_cleanup_ack(reservation_key)
    assert not registry.get("owned").cleanup_requested

    monkeypatch.setattr(registry, "_assert_owned_path", original_assert_owned_path)
    original_persist = registry._persist
    storage_available = False

    def boundary_failure_after_memory_acceptance() -> None:
        current = registry.get("owned")
        if (
            current is not None
            and current.cleanup_requested
            and not storage_available
        ):
            raise OwnershipBoundaryError("boundary failed during persist")
        original_persist()

    monkeypatch.setattr(
        registry,
        "_persist",
        boundary_failure_after_memory_acceptance,
    )
    ack = registry.request_cleanup_ack(reservation_key)

    assert ack.reservation_key == reservation_key
    assert ack.accepted(OwnedWavFact.CLEANUP_REQUESTED)
    assert not ack.persisted(OwnedWavFact.CLEANUP_REQUESTED)
    assert not ack.delete_confirmed
    assert registry.get("owned").cleanup_requested
    assert [delay for delay, _callback in scheduled] == [100]

    storage_available = True
    scheduled.pop(0)[1]()
    assert registry.get("owned").delete_confirmed
    assert ack.accepted(OwnedWavFact.CLEANUP_REQUESTED)


def test_stale_retry_is_bound_to_reservation_key_after_request_id_reuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduled: list[tuple[int, Callable[[], None]]] = []
    registry = OwnedWavRegistry(
        tmp_path,
        max_files=1,
        cleanup_retry_scheduler=lambda delay, callback: scheduled.append(
            (delay, callback)
        ),
    )
    old_path = registry.reserve("reused")
    old_record = registry.get("reused")
    assert old_record is not None
    old_key = old_record.reservation_key
    original_unlink = Path.unlink
    unlink_blocked = True

    def block_old_unlink(
        candidate: Path,
        *args: object,
        **kwargs: object,
    ) -> None:
        if candidate == old_path and unlink_blocked:
            raise PermissionError("old file is temporarily busy")
        original_unlink(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", block_old_unlink)
    old_ack = registry.request_cleanup_ack(old_key)
    assert old_ack.accepted(OwnedWavFact.CLEANUP_REQUESTED)
    assert not old_ack.delete_confirmed
    assert len(scheduled) == 1
    stale_callback = scheduled[0][1]

    unlink_blocked = False
    assert registry.retry_cleanup() == ("reused",)
    new_path = registry.reserve("reused")
    new_path.write_bytes(b"new reservation")
    new_record = registry.get("reused")
    assert new_record is not None
    assert new_record.reservation_key != old_key

    stale_callback()

    assert registry.get("reused").reservation_key == new_record.reservation_key
    assert not registry.get("reused").cleanup_requested
    assert new_path.read_bytes() == b"new reservation"


def test_close_refuses_memory_accepted_pending_maintenance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduled: list[tuple[int, Callable[[], None]]] = []
    registry = OwnedWavRegistry(
        tmp_path,
        cleanup_retry_scheduler=lambda delay, callback: scheduled.append(
            (delay, callback)
        ),
    )
    registry.reserve("owned")
    record = registry.get("owned")
    assert record is not None
    original_persist = registry._persist
    storage_available = False

    def fail_cleanup_persist() -> None:
        current = registry.get("owned")
        if (
            current is not None
            and current.cleanup_requested
            and not storage_available
        ):
            raise OSError("manifest unavailable")
        original_persist()

    monkeypatch.setattr(registry, "_persist", fail_cleanup_persist)
    ack = registry.request_cleanup_ack(record.reservation_key)
    assert ack.accepted(OwnedWavFact.CLEANUP_REQUESTED)
    assert not ack.persisted(OwnedWavFact.CLEANUP_REQUESTED)

    assert not registry.close()
    assert not registry.is_closed
    assert registry.pending_responsibility_keys == (record.reservation_key,)

    storage_available = True
    scheduled.pop(0)[1]()
    assert registry.get("owned").delete_confirmed
    assert registry.close()
    assert registry.is_closed


@pytest.mark.parametrize("_iteration", range(10))
def test_explicit_retry_rearms_exhausted_maintenance_without_duplicate_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _iteration: int,
) -> None:
    scheduled: list[tuple[int, Callable[[], None]]] = []
    registry = OwnedWavRegistry(
        tmp_path / str(_iteration),
        cleanup_retry_scheduler=lambda delay, callback: scheduled.append(
            (delay, callback)
        ),
    )
    registry.reserve("owned")
    original_persist = registry._persist
    storage_available = False

    def fail_cleanup_persist() -> None:
        current = registry.get("owned")
        if (
            current is not None
            and current.cleanup_requested
            and not storage_available
        ):
            raise OSError("manifest unavailable")
        original_persist()

    monkeypatch.setattr(registry, "_persist", fail_cleanup_persist)
    assert not registry.request_cleanup("owned")
    exhausted_delays: list[int] = []
    while scheduled:
        delay_ms, callback = scheduled.pop(0)
        exhausted_delays.append(delay_ms)
        callback()
    assert exhausted_delays == list(DEFAULT_CLEANUP_RETRY_DELAYS_MS)
    assert registry.pending_responsibility_keys

    assert registry.retry_cleanup() == ()
    assert [delay for delay, _callback in scheduled] == [
        DEFAULT_CLEANUP_RETRY_DELAYS_MS[0]
    ]
    assert registry.retry_cleanup() == ()
    assert len(scheduled) == 2

    stale_callback = scheduled.pop(0)[1]
    stale_callback()
    assert len(scheduled) == 1
    storage_available = True
    scheduled.pop(0)[1]()

    assert not scheduled
    assert not registry.pending_responsibility_keys
    assert registry.get("owned").delete_confirmed
    assert registry.close()


def test_fixed_seed_registry_sequences_preserve_cleanup_invariants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rng = random.Random(20_260_910)
    registry = OwnedWavRegistry(tmp_path, max_files=64)
    original_persist = registry._persist
    failures_remaining = 0

    def finitely_flaky_persist() -> None:
        nonlocal failures_remaining
        if failures_remaining:
            failures_remaining -= 1
            raise OSError("finite manifest failure")
        original_persist()

    monkeypatch.setattr(registry, "_persist", finitely_flaky_persist)
    cleanup_ids: set[str] = set()
    unrequested_ids: set[str] = set()

    for index in range(24):
        request_id = f"request-{index}"
        path = registry.reserve(request_id)
        mode = rng.randrange(4)

        if mode == 0:
            failures_remaining = rng.randrange(3)
            registry.request_cleanup(request_id)
            cleanup_ids.add(request_id)
        elif mode == 1:
            path.write_bytes(b"writer")
            registry.mark_writing(request_id)
            failures_remaining = rng.randrange(3)
            assert not registry.request_cleanup(request_id)
            assert path.exists()
            assert not registry.get(request_id).writer_finished
            try:
                registry.mark_generation_terminal(request_id)
            except OSError:
                pass
            cleanup_ids.add(request_id)
        elif mode == 2:
            path.write_bytes(b"ready")
            registry.mark_writing(request_id)
            registry.mark_ready(request_id, path)
            unrequested_ids.add(request_id)
        else:
            path.write_bytes(b"referenced")
            registry.mark_writing(request_id)
            registry.mark_ready(request_id, path)
            registry.mark_referenced(request_id)
            failures_remaining = rng.randrange(3)
            assert not registry.request_cleanup(request_id)
            assert path.exists()
            assert not registry.get(request_id).released
            try:
                registry.mark_released(request_id)
            except OSError:
                pass
            cleanup_ids.add(request_id)

        for _retry in range(4):
            registry.retry_cleanup()

    for request_id in cleanup_ids:
        record = registry.get(request_id)
        assert record is not None
        assert record.delete_confirmed
        assert not record.path.exists()
    for request_id in unrequested_ids:
        record = registry.get(request_id)
        assert record is not None
        assert record.writer_finished
        assert not record.cleanup_requested
        assert not record.delete_confirmed
        assert record.path.exists()
