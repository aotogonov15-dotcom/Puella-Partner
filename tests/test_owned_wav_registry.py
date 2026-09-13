from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import threading
from uuid import UUID, uuid4

import pytest

from app.services.owned_wav_registry import (
    DEFAULT_CLEANUP_RETRY_DELAYS_MS,
    OwnedWavLimitExceeded,
    OwnedWavFact,
    OwnedWavRegistry,
    OwnedWavState,
    OwnershipBoundaryError,
    RECOVERY_FILE_IDENTITY_FIELD,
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


def make_orphaned_session(
    output_root: Path,
    *,
    session_id: str | None = None,
    create_wav: bool = True,
    include_identity: bool = True,
) -> tuple[str, Path, Path]:
    """Create the durable artifacts left by a process that did not close."""

    orphaned_session_id = session_id or uuid4().hex
    session_root = output_root / orphaned_session_id
    session_root.mkdir(parents=True)
    (session_root / ".lock").write_bytes(b"\0")
    wav_path = session_root / f"{uuid4().hex}.wav"
    if create_wav:
        wav_path.write_bytes(b"orphaned wav")
    entry = {
        "reservation_key": f"{orphaned_session_id}:{wav_path.name}",
        "request_id": "orphaned-request",
        "filename": wav_path.name,
        "state": "ready",
        "writer_started": True,
        "writer_finished": True,
        "referenced": False,
        "released": False,
        "cleanup_requested": False,
    }
    if create_wav and include_identity:
        wav_stat = wav_path.stat()
        entry[RECOVERY_FILE_IDENTITY_FIELD] = {
            "volume_serial_number": wav_stat.st_dev,
            "file_id": wav_stat.st_ino,
        }
    manifest = {
        "session_id": orphaned_session_id,
        "files": [entry],
    }
    manifest_path = session_root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return orphaned_session_id, wav_path, manifest_path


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
    original_disposition = registry._set_windows_delete_disposition
    failures_remaining = 3

    def temporarily_busy(candidate: Path, *args: object, **kwargs: object) -> None:
        nonlocal failures_remaining
        if candidate == path and failures_remaining:
            failures_remaining -= 1
            raise PermissionError("busy")
        original_unlink(candidate, *args, **kwargs)

    def temporarily_busy_disposition(handle: int) -> None:
        nonlocal failures_remaining
        if failures_remaining:
            failures_remaining -= 1
            raise PermissionError("busy")
        original_disposition(handle)

    if os.name == "nt":
        monkeypatch.setattr(
            registry,
            "_set_windows_delete_disposition",
            temporarily_busy_disposition,
        )
    else:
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


def test_startup_recovers_ready_wav_from_closed_previous_session(
    tmp_path: Path,
) -> None:
    old_registry = OwnedWavRegistry(tmp_path)
    old_path = old_registry.reserve("old-ready")
    old_path.write_bytes(b"ready")
    old_registry.mark_writing("old-ready")
    old_registry.mark_ready("old-ready", old_path)
    old_session_id = old_registry.session_id
    unknown = old_registry.session_root / "unknown.wav"
    unknown.write_bytes(b"not registry-owned")
    assert old_registry.close()
    assert old_path.exists()

    new_registry = OwnedWavRegistry(tmp_path)
    try:
        assert not old_path.exists()
        assert unknown.read_bytes() == b"not registry-owned"
        assert new_registry.recovered_old_session_ids == (old_session_id,)
        assert new_registry.recovered_old_wav_count == 1
        assert not new_registry.old_session_recovery_failures
        old_manifest = json.loads(
            (tmp_path / old_session_id / "manifest.json").read_text(
                encoding="utf-8"
            )
        )
        assert old_manifest["files"] == []
    finally:
        new_registry.close()


def test_original_identity_is_persisted_at_ready_ownership_boundary(
    tmp_path: Path,
) -> None:
    registry = OwnedWavRegistry(tmp_path)
    path = registry.reserve("identity-owner")
    path.write_bytes(b"original A")
    registry.mark_writing("identity-owner")

    registry.mark_ready("identity-owner", path)

    manifest = json.loads(registry._manifest_path.read_text(encoding="utf-8"))
    entry = manifest["files"][0]
    path_stat = path.stat()
    assert entry[RECOVERY_FILE_IDENTITY_FIELD] == {
        "volume_serial_number": path_stat.st_dev,
        "file_id": path_stat.st_ino,
    }
    assert registry.get("identity-owner").original_file_identity == (
        path_stat.st_dev,
        path_stat.st_ino,
    )
    assert registry.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows share-mode contract")
def test_ready_identity_handle_blocks_replacement_until_manifest_is_durable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = OwnedWavRegistry(tmp_path)
    path = registry.reserve("identity-handle")
    path.write_bytes(b"original A")
    registry.mark_writing("identity-handle")
    original_identity = (path.stat().st_dev, path.stat().st_ino)
    replacement = tmp_path / "ready-replacement-B.wav"
    replacement.write_bytes(b"replacement B")
    original_persist = registry._persist
    attack_errors: list[OSError] = []

    def attack() -> None:
        try:
            os.replace(replacement, path)
        except OSError as exc:
            attack_errors.append(exc)

    def persist_while_attacked() -> None:
        attacker = threading.Thread(target=attack)
        attacker.start()
        attacker.join(timeout=5)
        assert not attacker.is_alive()
        original_persist()

    monkeypatch.setattr(registry, "_persist", persist_while_attacked)
    registry.mark_ready("identity-handle", path)

    assert attack_errors
    assert path.read_bytes() == b"original A"
    assert replacement.read_bytes() == b"replacement B"
    manifest = json.loads(registry._manifest_path.read_text(encoding="utf-8"))
    assert manifest["files"][0][RECOVERY_FILE_IDENTITY_FIELD] == {
        "volume_serial_number": original_identity[0],
        "file_id": original_identity[1],
    }
    assert registry.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows share-mode contract")
@pytest.mark.parametrize("_iteration", range(20))
def test_ready_identity_handle_blocks_source_rename_and_path_rebinding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _iteration: int,
) -> None:
    registry = OwnedWavRegistry(tmp_path)
    path = registry.reserve("identity-source-rename")
    path.write_bytes(b"original A")
    registry.mark_writing("identity-source-rename")
    original_a_identity = (path.stat().st_dev, path.stat().st_ino)
    moved_a = tmp_path / f"moved-A-{_iteration}.wav"
    replacement_b = tmp_path / f"replacement-B-{_iteration}.wav"
    replacement_b.write_bytes(b"unverified B")
    replacement_b_identity = (
        replacement_b.stat().st_dev,
        replacement_b.stat().st_ino,
    )
    assert original_a_identity != replacement_b_identity

    original_persist = registry._persist
    attack_results: list[subprocess.CompletedProcess[str]] = []
    attack_code = (
        "import os, sys\n"
        "try:\n"
        "    os.replace(sys.argv[1], sys.argv[2])\n"
        "    os.replace(sys.argv[3], sys.argv[1])\n"
        "except OSError as exc:\n"
        "    print(exc.winerror or exc.errno, file=sys.stderr)\n"
        "    raise SystemExit(73)\n"
    )

    def persist_while_source_rename_is_attempted() -> None:
        attack_results.append(
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    attack_code,
                    str(path),
                    str(moved_a),
                    str(replacement_b),
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        )
        original_persist()

    monkeypatch.setattr(registry, "_persist", persist_while_source_rename_is_attempted)
    record = registry.get("identity-source-rename")
    assert record is not None
    ack = registry.acknowledge_ready(record.reservation_key, path)

    assert len(attack_results) == 1
    assert attack_results[0].returncode == 73
    assert "32" in attack_results[0].stderr
    assert ack.persisted(OwnedWavFact.WRITER_FINISHED)
    assert (path.stat().st_dev, path.stat().st_ino) == original_a_identity
    assert path.read_bytes() == b"original A"
    assert not moved_a.exists()
    assert (
        replacement_b.stat().st_dev,
        replacement_b.stat().st_ino,
    ) == replacement_b_identity
    assert replacement_b.read_bytes() == b"unverified B"

    manifest = json.loads(registry._manifest_path.read_text(encoding="utf-8"))
    entry = manifest["files"][0]
    assert manifest["session_id"] == registry.session_id
    assert entry["reservation_key"] == record.reservation_key
    assert entry["filename"] == path.name
    assert entry[RECOVERY_FILE_IDENTITY_FIELD] == {
        "volume_serial_number": original_a_identity[0],
        "file_id": original_a_identity[1],
    }

    monkeypatch.setattr(registry, "_persist", original_persist)
    cleanup_ack = registry.request_cleanup_ack(record.reservation_key)
    assert cleanup_ack.delete_confirmed
    assert not path.exists()
    assert replacement_b.read_bytes() == b"unverified B"
    assert registry.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows native file-ID contract")
def test_ready_cleanup_preserves_rebound_path_after_ownership_handle_closes(
    tmp_path: Path,
) -> None:
    registry = OwnedWavRegistry(tmp_path)
    path = registry.reserve("identity-after-close")
    path.write_bytes(b"original A")
    registry.mark_writing("identity-after-close")
    registry.mark_ready("identity-after-close", path)
    record = registry.get("identity-after-close")
    assert record is not None
    original_a_identity = record.original_file_identity
    assert original_a_identity == (path.stat().st_dev, path.stat().st_ino)

    moved_a = tmp_path / "moved-A-after-close.wav"
    replacement_b = tmp_path / "replacement-B-after-close.wav"
    replacement_b.write_bytes(b"unverified B after close")
    replacement_b_identity = (
        replacement_b.stat().st_dev,
        replacement_b.stat().st_ino,
    )
    assert original_a_identity != replacement_b_identity
    os.replace(path, moved_a)
    os.replace(replacement_b, path)

    cleanup_ack = registry.request_cleanup_ack(record.reservation_key)

    assert cleanup_ack.accepted(OwnedWavFact.CLEANUP_REQUESTED)
    assert not cleanup_ack.delete_confirmed
    assert moved_a.read_bytes() == b"original A"
    assert (moved_a.stat().st_dev, moved_a.stat().st_ino) == original_a_identity
    assert path.read_bytes() == b"unverified B after close"
    assert (path.stat().st_dev, path.stat().st_ino) == replacement_b_identity
    manifest = json.loads(registry._manifest_path.read_text(encoding="utf-8"))
    assert manifest["files"][0][RECOVERY_FILE_IDENTITY_FIELD] == {
        "volume_serial_number": original_a_identity[0],
        "file_id": original_a_identity[1],
    }

    os.replace(path, replacement_b)
    os.replace(moved_a, path)
    assert registry.retry_cleanup() == ("identity-after-close",)
    assert not path.exists()
    assert replacement_b.read_bytes() == b"unverified B after close"
    assert (replacement_b.stat().st_dev, replacement_b.stat().st_ino) == (
        replacement_b_identity
    )
    assert registry.close()


def test_legacy_manifest_without_identity_preserves_current_file_across_restarts(
    tmp_path: Path,
) -> None:
    old_session_id, old_path, manifest_path = make_orphaned_session(
        tmp_path,
        include_identity=False,
    )
    original_manifest = manifest_path.read_bytes()

    first = OwnedWavRegistry(tmp_path)
    assert first.close()
    assert old_path.read_bytes() == b"orphaned wav"
    assert manifest_path.read_bytes() == original_manifest
    assert first.recovered_old_wav_count == 0
    assert first.old_session_recovery_failures
    assert first.old_session_recovery_failures[0].session_id == old_session_id
    assert first.old_session_recovery_failures[0].stage.startswith("legacy-identity:")

    second = OwnedWavRegistry(tmp_path)
    try:
        assert old_path.read_bytes() == b"orphaned wav"
        assert manifest_path.read_bytes() == original_manifest
        assert second.recovered_old_wav_count == 0
        assert second.old_session_recovery_failures
        assert second.old_session_recovery_failures[0].session_id == old_session_id
        assert second.old_session_recovery_failures[0].stage.startswith(
            "legacy-identity:"
        )
    finally:
        second.close()


@pytest.mark.parametrize("_iteration", range(20))
def test_crash_before_identity_persistence_never_adopts_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _iteration: int,
) -> None:
    old_registry = OwnedWavRegistry(tmp_path)
    old_path = old_registry.reserve("uncommitted-identity")
    old_path.write_bytes(b"original A")
    old_registry.mark_writing("uncommitted-identity")
    manifest_path = old_registry._manifest_path
    original_persist = old_registry._persist

    def fail_identity_persistence() -> None:
        record = old_registry.get("uncommitted-identity")
        if record is not None and record.original_file_identity is not None:
            raise OSError("simulated crash before identity manifest commit")
        original_persist()

    monkeypatch.setattr(old_registry, "_persist", fail_identity_persistence)
    ack = old_registry.acknowledge_ready(
        old_registry.get("uncommitted-identity").reservation_key,
        old_path,
    )
    captured_a = old_registry.get("uncommitted-identity").original_file_identity
    assert captured_a is not None
    assert not ack.persisted(OwnedWavFact.WRITER_FINISHED)
    manifest_before_crash = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert RECOVERY_FILE_IDENTITY_FIELD not in manifest_before_crash["files"][0]

    # Abrupt process loss releases the OS lock without another manifest write.
    old_registry._lock_handle.close()
    old_registry._closed = True
    moved_a = tmp_path / f"uncommitted-A-{_iteration}.wav"
    os.replace(old_path, moved_a)
    old_path.write_bytes(b"replacement B")

    recovered = OwnedWavRegistry(tmp_path)
    try:
        assert old_path.read_bytes() == b"replacement B"
        manifest_after_restart = json.loads(
            manifest_path.read_text(encoding="utf-8")
        )
        assert RECOVERY_FILE_IDENTITY_FIELD not in manifest_after_restart["files"][0]
        assert recovered.recovered_old_wav_count == 0
        assert recovered.old_session_recovery_failures
        assert recovered.old_session_recovery_failures[0].stage.startswith(
            "legacy-identity:"
        )
    finally:
        recovered.close()


def test_startup_recovers_valid_manifest_after_abrupt_owner_loss(
    tmp_path: Path,
) -> None:
    old_session_id, old_path, _manifest_path = make_orphaned_session(tmp_path)

    registry = OwnedWavRegistry(tmp_path)
    try:
        assert not old_path.exists()
        assert registry.recovered_old_session_ids == (old_session_id,)
        assert registry.recovered_old_wav_count == 1
    finally:
        registry.close()


def test_startup_preserves_wav_owned_by_live_previous_session(
    tmp_path: Path,
) -> None:
    old_registry = OwnedWavRegistry(tmp_path)
    old_path = old_registry.reserve("live-ready")
    old_path.write_bytes(b"live")
    old_registry.mark_writing("live-ready")
    old_registry.mark_ready("live-ready", old_path)

    new_registry = OwnedWavRegistry(tmp_path)
    try:
        assert old_path.read_bytes() == b"live"
        assert new_registry.live_old_session_ids == (old_registry.session_id,)
        assert not new_registry.recovered_old_session_ids
    finally:
        new_registry.close()
        old_registry.close()


def test_recovery_pass_never_treats_current_session_as_old(tmp_path: Path) -> None:
    registry = OwnedWavRegistry(tmp_path)
    current_path = registry.reserve("current")
    current_path.write_bytes(b"current")
    registry.mark_writing("current")
    registry.mark_ready("current", current_path)

    registry._recover_old_sessions()

    assert current_path.read_bytes() == b"current"
    assert registry.recovered_old_wav_count == 0


def test_corrupt_old_manifest_is_observable_and_does_not_break_startup(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    old_session_id, old_path, manifest_path = make_orphaned_session(tmp_path)
    manifest_path.write_text("{broken", encoding="utf-8")

    registry = OwnedWavRegistry(tmp_path)
    try:
        assert old_path.read_bytes() == b"orphaned wav"
        assert registry.old_session_recovery_failures
        assert registry.old_session_recovery_failures[0].session_id == old_session_id
        assert "invalid JSON" in registry.old_session_recovery_failures[0].detail
        assert old_session_id in caplog.text
    finally:
        registry.close()


def test_manifest_path_traversal_rejects_entire_session_without_deletion(
    tmp_path: Path,
) -> None:
    old_session_id, old_path, manifest_path = make_orphaned_session(tmp_path)
    outside = tmp_path / "outside.wav"
    outside.write_bytes(b"outside")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"].append(
        {
            "reservation_key": f"{old_session_id}:../outside.wav",
            "request_id": "outside-request",
            "filename": "../outside.wav",
            "state": "ready",
            "writer_started": True,
            "writer_finished": True,
            "referenced": False,
            "released": False,
            "cleanup_requested": False,
        }
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    registry = OwnedWavRegistry(tmp_path)
    try:
        assert old_path.read_bytes() == b"orphaned wav"
        assert outside.read_bytes() == b"outside"
        assert registry.old_session_recovery_failures
        assert not registry.recovered_old_session_ids
    finally:
        registry.close()


def test_old_session_reparse_redirect_is_never_recovered(tmp_path: Path) -> None:
    output_root = tmp_path / "outputs"
    foreign = tmp_path / "foreign"
    output_root.mkdir()
    foreign.mkdir()
    old_session_id = uuid4().hex
    _foreign_session_id, foreign_wav, _manifest_path = make_orphaned_session(
        foreign,
        session_id=old_session_id,
    )
    make_directory_reparse(output_root / old_session_id, foreign / old_session_id)

    registry = OwnedWavRegistry(output_root)
    try:
        assert foreign_wav.read_bytes() == b"orphaned wav"
        assert registry.old_session_recovery_failures
        assert registry.old_session_recovery_failures[0].session_id == old_session_id
        assert not registry.recovered_old_session_ids
    finally:
        registry.close()


def test_missing_old_wav_is_idempotently_removed_from_manifest(
    tmp_path: Path,
) -> None:
    old_session_id, old_path, manifest_path = make_orphaned_session(
        tmp_path,
        create_wav=False,
    )
    assert not old_path.exists()

    first = OwnedWavRegistry(tmp_path)
    assert first.close()
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["files"] == []
    assert first.recovered_old_session_ids == (old_session_id,)

    second = OwnedWavRegistry(tmp_path)
    try:
        assert not old_path.exists()
        assert not second.old_session_recovery_failures
        assert old_session_id not in second.recovered_old_session_ids
    finally:
        second.close()


def test_recovery_retries_after_manifest_update_fails_post_unlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_session_id, old_path, manifest_path = make_orphaned_session(tmp_path)
    original_persist = OwnedWavRegistry._persist_old_manifest
    fail_manifest_update = True

    def fail_once_after_unlink(
        registry: OwnedWavRegistry,
        session_root: Path,
        session_identity: tuple[int, int],
        old_manifest_path: Path,
        manifest_identity: tuple[int, int],
        payload: dict[str, object],
    ) -> tuple[int, int]:
        # Allow the native file identity to become durable, then fail the
        # manifest removal after the exact handle has delete disposition.
        if fail_manifest_update and payload["files"] == []:
            raise OSError("recovery manifest unavailable")
        return original_persist(
            registry,
            session_root,
            session_identity,
            old_manifest_path,
            manifest_identity,
            payload,
        )

    monkeypatch.setattr(
        OwnedWavRegistry,
        "_persist_old_manifest",
        fail_once_after_unlink,
    )
    first = OwnedWavRegistry(tmp_path)
    assert not old_path.exists()
    assert first.old_session_recovery_failures
    failed_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert failed_manifest["files"]
    assert RECOVERY_FILE_IDENTITY_FIELD in failed_manifest["files"][0]
    assert first.close()

    fail_manifest_update = False
    second = OwnedWavRegistry(tmp_path)
    try:
        assert json.loads(manifest_path.read_text(encoding="utf-8"))["files"] == []
        assert second.recovered_old_session_ids == (old_session_id,)
        assert not second.old_session_recovery_failures
    finally:
        second.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows native file-ID contract")
@pytest.mark.parametrize("_iteration", range(20))
def test_replacement_between_verification_and_delete_open_is_detected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _iteration: int,
) -> None:
    old_session_id, old_path, manifest_path = make_orphaned_session(tmp_path)
    moved_verified_a = tmp_path / "verified-A-moved.wav"
    replacement = tmp_path / "unverified-B.wav"
    replacement.write_bytes(b"unverified B")
    verified_a_identity = (old_path.stat().st_dev, old_path.stat().st_ino)
    replacement_b_identity = (replacement.stat().st_dev, replacement.stat().st_ino)
    assert verified_a_identity != replacement_b_identity

    original_open = OwnedWavRegistry._open_verified_windows_delete_handle
    identity_passed_to_delete: tuple[int, int] | None = None

    def replace_before_delete_open(
        registry: OwnedWavRegistry,
        session_root: Path,
        session_identity: tuple[int, int],
        wav_path: Path,
        expected_identity: tuple[int, int],
    ) -> int:
        nonlocal identity_passed_to_delete
        identity_passed_to_delete = expected_identity
        os.replace(wav_path, moved_verified_a)
        os.replace(replacement, wav_path)
        return original_open(
            registry,
            session_root,
            session_identity,
            wav_path,
            expected_identity,
        )

    monkeypatch.setattr(
        OwnedWavRegistry,
        "_open_verified_windows_delete_handle",
        replace_before_delete_open,
    )

    registry = OwnedWavRegistry(tmp_path)
    try:
        assert identity_passed_to_delete == verified_a_identity
        assert moved_verified_a.read_bytes() == b"orphaned wav"
        assert old_path.read_bytes() == b"unverified B"
        assert (old_path.stat().st_dev, old_path.stat().st_ino) == (
            replacement_b_identity
        )
        assert registry.recovered_old_wav_count == 0
        assert not registry.recovered_old_session_ids
        assert registry.old_session_recovery_failures
        assert registry.old_session_recovery_failures[0].session_id == old_session_id
        assert "changed after identity verification" in (
            registry.old_session_recovery_failures[0].detail
        )
        assert json.loads(manifest_path.read_text(encoding="utf-8"))["files"]
    finally:
        registry.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows durable file-ID contract")
@pytest.mark.parametrize("_iteration", range(20))
def test_original_identity_survives_mismatch_and_second_startup(
    tmp_path: Path,
    _iteration: int,
) -> None:
    old_registry = OwnedWavRegistry(tmp_path)
    old_path = old_registry.reserve("original-A")
    old_path.write_bytes(b"original A")
    old_registry.mark_writing("original-A")
    old_registry.mark_ready("original-A", old_path)
    old_session_id = old_registry.session_id
    manifest_path = old_registry._manifest_path
    original_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_a = original_manifest["files"][0][RECOVERY_FILE_IDENTITY_FIELD]
    assert old_registry.close()

    moved_a = tmp_path / f"moved-A-{_iteration}.wav"
    os.replace(old_path, moved_a)
    old_path.write_bytes(b"replacement B")
    replacement_b_identity = (old_path.stat().st_dev, old_path.stat().st_ino)
    assert replacement_b_identity != (
        expected_a["volume_serial_number"],
        expected_a["file_id"],
    )

    first = OwnedWavRegistry(tmp_path)
    assert first.close()
    assert old_path.read_bytes() == b"replacement B"
    first_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert first_manifest["files"][0][RECOVERY_FILE_IDENTITY_FIELD] == expected_a
    assert first.recovered_old_wav_count == 0
    assert old_session_id not in first.recovered_old_session_ids
    assert first.old_session_recovery_failures

    second = OwnedWavRegistry(tmp_path)
    try:
        assert old_path.read_bytes() == b"replacement B"
        second_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert second_manifest["files"][0][RECOVERY_FILE_IDENTITY_FIELD] == expected_a
        assert second.recovered_old_wav_count == 0
        assert old_session_id not in second.recovered_old_session_ids
        assert second.old_session_recovery_failures
    finally:
        second.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows share-mode contract")
@pytest.mark.parametrize("_iteration", range(20))
def test_verified_wav_cannot_be_replaced_by_thread_before_exact_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _iteration: int,
) -> None:
    old_session_id, old_path, manifest_path = make_orphaned_session(tmp_path)
    replacement = tmp_path / "unverified-replacement.wav"
    replacement.write_bytes(b"unverified B")
    verified_a_identity = (old_path.stat().st_dev, old_path.stat().st_ino)
    replacement_b_identity = (replacement.stat().st_dev, replacement.stat().st_ino)
    assert verified_a_identity != replacement_b_identity

    original_disposition = OwnedWavRegistry._set_windows_delete_disposition
    opened_identity: tuple[int, int] | None = None
    replacement_succeeded = False
    attack_errors: list[OSError] = []

    def attack() -> None:
        nonlocal replacement_succeeded
        try:
            os.replace(replacement, old_path)
        except OSError as exc:
            attack_errors.append(exc)
        else:
            replacement_succeeded = True

    def attack_after_verification(handle: int) -> None:
        nonlocal opened_identity
        opened_identity = OwnedWavRegistry._windows_handle_information(handle)[0]
        attacker = threading.Thread(target=attack)
        attacker.start()
        attacker.join(timeout=5)
        if attacker.is_alive():
            raise RuntimeError("replacement thread did not reach the barrier")
        original_disposition(handle)

    monkeypatch.setattr(
        OwnedWavRegistry,
        "_set_windows_delete_disposition",
        staticmethod(attack_after_verification),
    )

    registry = OwnedWavRegistry(tmp_path)
    try:
        assert opened_identity == verified_a_identity
        assert not replacement_succeeded
        assert attack_errors
        assert not old_path.exists()
        assert replacement.read_bytes() == b"unverified B"
        assert (replacement.stat().st_dev, replacement.stat().st_ino) == (
            replacement_b_identity
        )
        assert registry.recovered_old_session_ids == (old_session_id,)
        assert registry.recovered_old_wav_count == 1
        assert not registry.old_session_recovery_failures
        assert json.loads(manifest_path.read_text(encoding="utf-8"))["files"] == []
    finally:
        registry.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows share-mode contract")
def test_verified_wav_cannot_be_replaced_by_separate_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_session_id, old_path, _manifest_path = make_orphaned_session(tmp_path)
    replacement = tmp_path / "process-replacement.wav"
    replacement.write_bytes(b"unverified process B")
    verified_a_identity = (old_path.stat().st_dev, old_path.stat().st_ino)
    replacement_b_identity = (replacement.stat().st_dev, replacement.stat().st_ino)
    assert verified_a_identity != replacement_b_identity

    original_disposition = OwnedWavRegistry._set_windows_delete_disposition
    opened_identity: tuple[int, int] | None = None
    attack_result: subprocess.CompletedProcess[str] | None = None
    attack_code = (
        "import os, sys\n"
        "try:\n"
        "    os.replace(sys.argv[1], sys.argv[2])\n"
        "except OSError:\n"
        "    raise SystemExit(23)\n"
    )

    def attack_after_verification(handle: int) -> None:
        nonlocal opened_identity, attack_result
        opened_identity = OwnedWavRegistry._windows_handle_information(handle)[0]
        attack_result = subprocess.run(
            [sys.executable, "-c", attack_code, str(replacement), str(old_path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        original_disposition(handle)

    monkeypatch.setattr(
        OwnedWavRegistry,
        "_set_windows_delete_disposition",
        staticmethod(attack_after_verification),
    )

    registry = OwnedWavRegistry(tmp_path)
    try:
        assert opened_identity == verified_a_identity
        assert attack_result is not None
        assert attack_result.returncode == 23
        assert not old_path.exists()
        assert replacement.read_bytes() == b"unverified process B"
        assert (replacement.stat().st_dev, replacement.stat().st_ino) == (
            replacement_b_identity
        )
        assert registry.recovered_old_session_ids == (old_session_id,)
        assert registry.recovered_old_wav_count == 1
        assert not registry.old_session_recovery_failures
    finally:
        registry.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows durable file-ID contract")
def test_failed_manifest_removal_never_retries_against_recreated_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_session_id, old_path, manifest_path = make_orphaned_session(tmp_path)
    verified_a_identity = (old_path.stat().st_dev, old_path.stat().st_ino)
    original_persist = OwnedWavRegistry._persist_old_manifest

    def fail_manifest_removal(
        registry: OwnedWavRegistry,
        session_root: Path,
        session_identity: tuple[int, int],
        old_manifest_path: Path,
        manifest_identity: tuple[int, int],
        payload: dict[str, object],
    ) -> tuple[int, int]:
        if payload["files"] == []:
            raise OSError("recovery manifest unavailable after disposition")
        return original_persist(
            registry,
            session_root,
            session_identity,
            old_manifest_path,
            manifest_identity,
            payload,
        )

    monkeypatch.setattr(
        OwnedWavRegistry,
        "_persist_old_manifest",
        fail_manifest_removal,
    )
    first = OwnedWavRegistry(tmp_path)
    assert not old_path.exists()
    assert first.recovered_old_wav_count == 0
    assert first.old_session_recovery_failures
    sealed_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert sealed_manifest["files"][0][RECOVERY_FILE_IDENTITY_FIELD]
    assert first.close()

    replacement_content = b"unverified B after verified handle close"
    old_path.write_bytes(replacement_content)
    replacement_b_identity = (old_path.stat().st_dev, old_path.stat().st_ino)
    assert verified_a_identity != replacement_b_identity
    monkeypatch.setattr(
        OwnedWavRegistry,
        "_persist_old_manifest",
        original_persist,
    )

    second = OwnedWavRegistry(tmp_path)
    try:
        assert old_path.read_bytes() == replacement_content
        assert (old_path.stat().st_dev, old_path.stat().st_ino) == (
            replacement_b_identity
        )
        assert second.recovered_old_wav_count == 0
        assert second.old_session_recovery_failures
        assert second.old_session_recovery_failures[0].session_id == old_session_id
        assert json.loads(manifest_path.read_text(encoding="utf-8"))["files"]
    finally:
        second.close()


def test_multiple_old_sessions_recover_only_sessions_without_live_owner(
    tmp_path: Path,
) -> None:
    live_registry = OwnedWavRegistry(tmp_path)
    live_path = live_registry.reserve("live")
    live_path.write_bytes(b"live")
    live_registry.mark_writing("live")
    live_registry.mark_ready("live", live_path)
    safe_session_id, safe_path, _manifest_path = make_orphaned_session(tmp_path)

    new_registry = OwnedWavRegistry(tmp_path)
    try:
        assert not safe_path.exists()
        assert live_path.read_bytes() == b"live"
        assert safe_session_id in new_registry.recovered_old_session_ids
        assert live_registry.session_id in new_registry.live_old_session_ids
    finally:
        new_registry.close()
        live_registry.close()


def test_concurrent_registries_recover_one_old_identity_exactly_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_session_id, old_path, manifest_path = make_orphaned_session(tmp_path)
    barrier = threading.Barrier(2)
    original_recover = OwnedWavRegistry._recover_old_session
    registries: list[OwnedWavRegistry] = []
    failures: list[BaseException] = []

    def synchronized_recover(
        registry: OwnedWavRegistry,
        session_root: Path,
        session_id: str,
    ) -> None:
        if session_id == old_session_id:
            barrier.wait(timeout=10)
        original_recover(registry, session_root, session_id)

    monkeypatch.setattr(
        OwnedWavRegistry,
        "_recover_old_session",
        synchronized_recover,
    )

    def construct_registry() -> None:
        try:
            registries.append(OwnedWavRegistry(tmp_path))
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)

    workers = [threading.Thread(target=construct_registry) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)

    try:
        assert all(not worker.is_alive() for worker in workers)
        assert not failures
        assert len(registries) == 2
        assert not old_path.exists()
        assert json.loads(manifest_path.read_text(encoding="utf-8"))["files"] == []
        assert sum(item.recovered_old_wav_count for item in registries) == 1
    finally:
        for registry in registries:
            registry.close()
