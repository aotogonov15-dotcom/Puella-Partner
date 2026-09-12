"""Small ownership registry for generated WAV paths."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import json
import os
from pathlib import Path
from typing import Callable
from uuid import UUID, uuid4


DEFAULT_MAX_OWNED_WAV_FILES = 64
DEFAULT_MAX_DELETED_WAV_RECORDS = 256
DEFAULT_CLEANUP_RETRY_DELAYS_MS = (100, 500, 2_000)


class OwnedWavLimitExceeded(RuntimeError):
    """The bounded set of owned WAV reservations is full."""


class SessionLockUnavailable(RuntimeError):
    """Another live owner holds this session directory lock."""


class OwnershipBoundaryError(RuntimeError):
    """The owned session directory no longer has its original identity."""


class RegistryClosedError(RuntimeError):
    """A mutation was attempted after the registry released its session lock."""


class OwnedWavState(Enum):
    RESERVED = "reserved"
    WRITING = "writing"
    READY = "ready"
    REFERENCED = "referenced"
    RELEASED = "released"
    CLEANUP_PENDING = "cleanup_pending"
    DELETED = "deleted"


class OwnedWavFact(Enum):
    """Irreversible ownership facts accepted by the registry."""

    WRITER_FINISHED = "writer_finished"
    MEDIA_REFERENCED = "media_referenced"
    MEDIA_RELEASED = "media_released"
    CLEANUP_REQUESTED = "cleanup_requested"
    DELETE_CONFIRMED = "delete_confirmed"


@dataclass(frozen=True)
class OwnedWavHandoffAck:
    """Point-in-time proof of facts accepted for one immutable reservation."""

    reservation_key: str
    accepted_facts: frozenset[OwnedWavFact]
    persisted_facts: frozenset[OwnedWavFact]
    delete_confirmed: bool

    def accepted(self, fact: OwnedWavFact) -> bool:
        return fact in self.accepted_facts

    def persisted(self, fact: OwnedWavFact) -> bool:
        return fact in self.persisted_facts


@dataclass(frozen=True)
class OwnedWavRecord:
    reservation_key: str
    request_id: str
    path: Path
    writer_started: bool = False
    writer_finished: bool = False
    referenced: bool = False
    released: bool = False
    cleanup_requested: bool = False
    cleanup_intent_durable: bool = False
    delete_confirmed: bool = False
    manifest_dirty: bool = False

    @property
    def state(self) -> OwnedWavState:
        """Compatibility summary; safety decisions use the independent facts."""

        if self.delete_confirmed:
            return OwnedWavState.DELETED
        if self.referenced and not self.released:
            return OwnedWavState.REFERENCED
        if self.released and not self.cleanup_intent_durable:
            return OwnedWavState.RELEASED
        if (
            self.cleanup_requested
            and self.writer_finished
            and (not self.referenced or self.released)
        ):
            return OwnedWavState.CLEANUP_PENDING
        if self.released:
            return OwnedWavState.RELEASED
        if self.writer_finished:
            return OwnedWavState.READY
        if self.writer_started:
            return OwnedWavState.WRITING
        return OwnedWavState.RESERVED


class OwnedWavRegistry:
    """Track only expected files created by one application session."""

    def __init__(
        self,
        output_root: Path | str,
        *,
        session_id: str | None = None,
        max_files: int = DEFAULT_MAX_OWNED_WAV_FILES,
        cleanup_retry_scheduler: (
            Callable[[int, Callable[[], None]], None] | None
        ) = None,
    ) -> None:
        if max_files < 1:
            raise ValueError("max_files must be positive")
        self.output_root = Path(output_root).expanduser().resolve(strict=False)
        self.session_id = session_id or uuid4().hex
        self.max_files = max_files
        UUID(self.session_id)
        self.session_root = self.output_root / self.session_id
        self._assert_output_contained(self.session_root)
        self.session_root.mkdir(parents=True, exist_ok=True)
        self._canonical_session_root = self.session_root.resolve(strict=True)
        if self._path_key(self._canonical_session_root) != self._path_key(
            self.session_root
        ):
            raise OwnershipBoundaryError(
                "session directory must not be a symlink, junction, or reparse redirect"
            )
        stat = self.session_root.stat()
        self._session_identity = (stat.st_dev, stat.st_ino)
        self._closed = False
        self._records: dict[str, OwnedWavRecord] = {}
        self._cleanup_retry_scheduler = cleanup_retry_scheduler
        self._cleanup_retry_attempts: dict[str, int] = {}
        self._cleanup_retry_scheduled: dict[str, object] = {}
        self._manifest_path = self.session_root / "manifest.json"
        self._lock_handle = (self.session_root / ".lock").open("a+b")
        if self._lock_handle.seek(0, os.SEEK_END) == 0:
            self._lock_handle.write(b"\0")
            self._lock_handle.flush()
        try:
            self._acquire_lock()
            self._persist()
        except Exception:
            self._lock_handle.close()
            raise

    def reserve(self, request_id: str) -> Path:
        self._ensure_open()
        self._validate_session_identity()
        existing = self._records.get(request_id)
        if existing is not None and (
            not existing.delete_confirmed or existing.manifest_dirty
        ):
            raise ValueError(f"duplicate TTS request ID: {request_id}")
        if existing is not None:
            self._clear_cleanup_retry(existing.reservation_key)
            self._records.pop(request_id, None)
        owned_count = sum(
            not record.delete_confirmed
            for record in self._records.values()
        )
        if owned_count >= self.max_files:
            raise OwnedWavLimitExceeded("owned WAV reservation limit reached")
        path = self.session_root / f"{uuid4().hex}.wav"
        self._assert_owned_path(path)
        record = OwnedWavRecord(
            reservation_key=f"{self.session_id}:{path.name}",
            request_id=request_id,
            path=path,
            manifest_dirty=True,
        )
        self._records[request_id] = record
        try:
            self._persist()
        except (OSError, OwnershipBoundaryError):
            self._records.pop(request_id, None)
            raise
        return path

    def get(self, request_id: str) -> OwnedWavRecord | None:
        return self._records.get(request_id)

    def get_by_reservation_key(
        self,
        reservation_key: str,
    ) -> OwnedWavRecord | None:
        return next(
            (
                record
                for record in self._records.values()
                if record.reservation_key == reservation_key
            ),
            None,
        )

    def handoff_snapshot(self, reservation_key: str) -> OwnedWavHandoffAck:
        """Return an explicit point-in-time acknowledgement for one reservation."""

        return self._make_ack(self._required_reservation(reservation_key))

    def cleanup_responsibility_accepted(self, request_id: str) -> bool:
        """Whether cleanup intent is retained in memory for this reservation."""

        record = self._records.get(request_id)
        return record is not None and record.cleanup_requested

    def owns(self, path: Path | str) -> bool:
        try:
            self._validate_session_identity()
            candidate = Path(path).expanduser().resolve(strict=False)
        except (OSError, OwnershipBoundaryError, RegistryClosedError):
            return False
        return any(
            self._path_key(record.path.resolve(strict=False))
            == self._path_key(candidate)
            for record in self._records.values()
        )

    def request_id_for_path(self, path: Path | str) -> str | None:
        if not self.owns(path):
            return None
        candidate_key = self._path_key(
            Path(path).expanduser().resolve(strict=False)
        )
        for record in self._records.values():
            if self._path_key(record.path.resolve(strict=False)) == candidate_key:
                return record.request_id
        return None

    def mark_writing(self, request_id: str) -> None:
        self.mark_writing_reservation(self._required(request_id).reservation_key)

    def mark_writing_reservation(self, reservation_key: str) -> None:
        self._ensure_open()
        record = self._required_reservation(reservation_key)
        self._assert_owned_path(record.path)
        if record.cleanup_requested or record.writer_finished or record.delete_confirmed:
            raise ValueError("a terminal WAV reservation cannot start writing")
        if record.writer_started:
            return
        updated = replace(record, writer_started=True, manifest_dirty=True)
        self._replace_record(record, updated)
        try:
            self._persist()
        except (OSError, OwnershipBoundaryError):
            # The worker has not received the request yet, so this transition
            # remains reversible.
            self._replace_record(updated, record)
            raise

    def mark_ready(self, request_id: str, response_path: Path | str) -> None:
        ack = self.acknowledge_ready(
            self._required(request_id).reservation_key,
            response_path,
        )
        if not ack.persisted(OwnedWavFact.WRITER_FINISHED):
            raise OSError("WAV ready state was accepted but not persisted")

    def acknowledge_ready(
        self,
        reservation_key: str,
        response_path: Path | str,
    ) -> OwnedWavHandoffAck:
        self._ensure_open()
        record = self._required_reservation(reservation_key)
        self._assert_owned_path(record.path)
        candidate = Path(response_path).expanduser().resolve(strict=False)
        if self._path_key(candidate) != self._path_key(
            record.path.resolve(strict=False)
        ):
            raise ValueError("worker response path does not match the owned expected path")
        if record.delete_confirmed:
            raise ValueError("a deleted WAV cannot become ready")
        # A validated worker response proves the writer is physically done.
        # Never roll that fact back when the manifest update fails.
        updated = replace(
            record,
            writer_started=True,
            writer_finished=True,
            manifest_dirty=True,
        )
        self._replace_record(record, updated)
        try:
            self._persist()
        except (OSError, OwnershipBoundaryError):
            self._schedule_cleanup_retry(reservation_key)
        return self._ack_for_reservation(reservation_key, fallback=updated)

    def mark_referenced(self, request_id: str) -> None:
        self.mark_referenced_reservation(self._required(request_id).reservation_key)

    def mark_referenced_reservation(
        self,
        reservation_key: str,
    ) -> OwnedWavHandoffAck:
        self._ensure_open()
        record = self._required_reservation(reservation_key)
        self._assert_owned_path(record.path)
        if (
            not record.writer_finished
            or record.cleanup_requested
            or record.referenced
            or record.delete_confirmed
        ):
            raise ValueError("only a ready WAV may be referenced")
        updated = replace(record, referenced=True, manifest_dirty=True)
        self._replace_record(record, updated)
        try:
            self._persist()
        except (OSError, OwnershipBoundaryError):
            # No playback reference is handed out until this call succeeds.
            self._replace_record(updated, record)
            raise
        return self._ack_for_reservation(reservation_key, fallback=updated)

    def mark_released(self, request_id: str) -> None:
        record = self._required(request_id)
        self._assert_owned_path(record.path)
        if record.delete_confirmed:
            return
        if not record.released:
            if not record.referenced:
                raise ValueError("only a referenced WAV may be released")
            updated = replace(
                record,
                released=True,
                cleanup_requested=True,
                manifest_dirty=True,
            )
            self._replace_record(record, updated)
            record = updated
        if record.manifest_dirty or not record.cleanup_intent_durable:
            try:
                self._persist()
            except (OSError, OwnershipBoundaryError):
                self._schedule_cleanup_retry(record.reservation_key)
                raise

    def acknowledge_media_released(
        self,
        reservation_key: str,
    ) -> OwnedWavHandoffAck:
        self._ensure_open()
        record = self._required_reservation(reservation_key)
        self._assert_owned_path(record.path)
        if record.delete_confirmed:
            return self._make_ack(record)
        if record.released:
            if record.manifest_dirty or not record.cleanup_intent_durable:
                try:
                    self._persist()
                except (OSError, OwnershipBoundaryError):
                    self._schedule_cleanup_retry(reservation_key)
                    return self._ack_for_reservation(
                        reservation_key,
                        fallback=record,
                    )
            return self._delete_after_acceptance(reservation_key)
        if not record.referenced:
            raise ValueError("only a referenced WAV may be released")
        # Physical release and the registry's cleanup policy are irreversible
        # facts. Keep both in memory across manifest failures.
        updated = replace(
            record,
            released=True,
            cleanup_requested=True,
            manifest_dirty=True,
        )
        self._replace_record(record, updated)
        try:
            self._persist()
        except (OSError, OwnershipBoundaryError):
            self._schedule_cleanup_retry(reservation_key)
            return self._ack_for_reservation(reservation_key, fallback=updated)
        return self._delete_after_acceptance(reservation_key)

    def mark_generation_terminal(self, request_id: str) -> None:
        record = self._required(request_id)
        self._assert_owned_path(record.path)
        if record.delete_confirmed:
            return
        updated = replace(
            record,
            writer_finished=True,
            cleanup_requested=True,
            manifest_dirty=True,
        )
        self._replace_record(record, updated)
        try:
            self._persist()
        except (OSError, OwnershipBoundaryError):
            self._schedule_cleanup_retry(record.reservation_key)
            raise

    def acknowledge_writer_finished(
        self,
        reservation_key: str,
    ) -> OwnedWavHandoffAck:
        self._ensure_open()
        record = self._required_reservation(reservation_key)
        self._assert_owned_path(record.path)
        if record.delete_confirmed:
            return self._make_ack(record)
        updated = replace(
            record,
            writer_finished=True,
            manifest_dirty=True,
        )
        self._replace_record(record, updated)
        try:
            self._persist()
        except (OSError, OwnershipBoundaryError):
            self._schedule_cleanup_retry(reservation_key)
            return self._ack_for_reservation(reservation_key, fallback=updated)
        if updated.cleanup_requested:
            return self._delete_after_acceptance(reservation_key)
        return self._ack_for_reservation(reservation_key, fallback=updated)

    def mark_all_writers_finished(self) -> tuple[str, ...]:
        """Record the physical writer boundary after a confirmed process exit."""

        self._ensure_open()
        self._validate_session_identity()
        completed: list[str] = []
        for request_id, record in tuple(self._records.items()):
            if record.writer_started and not record.writer_finished:
                self.acknowledge_writer_finished(record.reservation_key)
                completed.append(request_id)
        return tuple(completed)

    def request_cleanup(self, request_id: str) -> bool:
        ack = self.request_cleanup_ack(self._required(request_id).reservation_key)
        return ack.delete_confirmed and ack.persisted(
            OwnedWavFact.DELETE_CONFIRMED
        )

    def request_cleanup_ack(
        self,
        reservation_key: str,
    ) -> OwnedWavHandoffAck:
        self._ensure_open()
        record = self._required_reservation(reservation_key)
        self._assert_owned_path(record.path)
        if record.delete_confirmed:
            return self._make_ack(record)
        if not record.cleanup_requested:
            # RESERVED means no writer was ever submitted. Cleanup commits
            # that reservation to never becoming writable.
            updated = replace(
                record,
                writer_finished=(record.writer_finished or not record.writer_started),
                cleanup_requested=True,
                manifest_dirty=True,
            )
            self._replace_record(record, updated)
        current = self._required_reservation(reservation_key)
        if current.manifest_dirty or not current.cleanup_intent_durable:
            try:
                self._persist()
            except (OSError, OwnershipBoundaryError):
                self._schedule_cleanup_retry(reservation_key)
                return self._ack_for_reservation(
                    reservation_key,
                    fallback=current,
                )
        return self._delete_after_acceptance(reservation_key)

    def retry_cleanup(self) -> tuple[str, ...]:
        """Explicitly retry and re-arm automatic maintenance for live records."""

        self._ensure_open()
        self._validate_session_identity()
        completed: list[str] = []
        retry_targets = tuple(
            (record.reservation_key, record.delete_confirmed)
            for record in self._records.values()
            if self._maintenance_retry_pending(record)
        )
        # An explicit owner request starts a fresh bounded retry epoch. Any
        # already queued callback retains an obsolete token and is harmless.
        for reservation_key, _delete_confirmed in retry_targets:
            self._clear_cleanup_retry(reservation_key)
        for reservation_key, initially_delete_confirmed in retry_targets:
            # A prior retry can persist several dirty records and then compact
            # their clean DELETED history. Re-read the live record rather than
            # treating the initial record snapshot as valid for the whole loop.
            record = self.get_by_reservation_key(reservation_key)
            if record is None:
                if initially_delete_confirmed:
                    continue
                raise RuntimeError(
                    "live WAV reservation disappeared outside history compaction"
                )
            if not self._maintenance_retry_pending(record):
                continue
            request_id = record.request_id
            try:
                ack = self._retry_reservation(reservation_key)
            except (OSError, OwnershipBoundaryError):
                self._schedule_cleanup_retry(reservation_key)
                continue
            if ack.delete_confirmed:
                completed.append(request_id)
        self._compact_deleted_records()
        return tuple(completed)

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def pending_responsibility_keys(self) -> tuple[str, ...]:
        return tuple(
            record.reservation_key
            for record in self._records.values()
            if record.manifest_dirty
            or (record.writer_started and not record.writer_finished)
            or (record.referenced and not record.released)
            or (record.cleanup_requested and not record.delete_confirmed)
        )

    def can_close_safely(self) -> bool:
        return not self.pending_responsibility_keys

    def close(self) -> bool:
        handle = getattr(self, "_lock_handle", None)
        if handle is None or handle.closed:
            return True
        if not self.can_close_safely():
            for record in self._records.values():
                self._schedule_cleanup_retry(record.reservation_key)
            return False
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
            self._closed = True
            self._cleanup_retry_attempts.clear()
            self._cleanup_retry_scheduled.clear()
        return True

    def _acquire_lock(self) -> None:
        self._lock_handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(
                    self._lock_handle.fileno(),
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )
        except OSError as exc:
            raise SessionLockUnavailable(
                f"session output directory is already locked: {self.session_root}"
            ) from exc

    def _delete_after_acceptance(
        self,
        reservation_key: str,
    ) -> OwnedWavHandoffAck:
        fallback = self._required_reservation(reservation_key)
        try:
            return self._delete_accepted_reservation(reservation_key)
        except (OSError, OwnershipBoundaryError):
            self._schedule_cleanup_retry(reservation_key)
            return self._ack_for_reservation(
                reservation_key,
                fallback=fallback,
            )

    def _delete_accepted_reservation(
        self,
        reservation_key: str,
    ) -> OwnedWavHandoffAck:
        current = self._required_reservation(reservation_key)
        self._assert_owned_path(current.path)
        if current.delete_confirmed:
            return self._make_ack(current)
        if (
            not current.cleanup_requested
            or not current.writer_finished
            or (current.referenced and not current.released)
        ):
            return self._make_ack(current)
        if current.manifest_dirty or not current.cleanup_intent_durable:
            try:
                self._persist()
            except (OSError, OwnershipBoundaryError):
                self._schedule_cleanup_retry(reservation_key)
                return self._ack_for_reservation(
                    reservation_key,
                    fallback=current,
                )
            current = self._required_reservation(reservation_key)
        if not current.cleanup_intent_durable:
            return self._make_ack(current)
        try:
            current.path.unlink(missing_ok=True)
        except OSError:
            self._schedule_cleanup_retry(reservation_key)
            return self._make_ack(current)
        # Successful unlink (including confirmed absence) is a physical fact.
        # Preserve it in memory even when the following manifest update fails.
        deleted = replace(
            current,
            delete_confirmed=True,
            manifest_dirty=True,
        )
        self._replace_record(current, deleted)
        try:
            self._persist()
        except (OSError, OwnershipBoundaryError):
            self._schedule_cleanup_retry(reservation_key)
            return self._ack_for_reservation(
                reservation_key,
                fallback=deleted,
            )
        persisted = self._required_reservation(reservation_key)
        ack = self._make_ack(persisted)
        self._clear_cleanup_retry(reservation_key)
        self._compact_deleted_records()
        return ack

    def _retry_reservation(self, reservation_key: str) -> OwnedWavHandoffAck:
        record = self._required_reservation(reservation_key)
        self._assert_owned_path(record.path)
        if record.manifest_dirty:
            try:
                self._persist()
            except (OSError, OwnershipBoundaryError):
                self._schedule_cleanup_retry(reservation_key)
                return self._ack_for_reservation(
                    reservation_key,
                    fallback=record,
                )
        current = self._required_reservation(reservation_key)
        if (
            current.cleanup_requested
            and current.writer_finished
            and (not current.referenced or current.released)
            and not current.delete_confirmed
        ):
            return self._delete_after_acceptance(reservation_key)
        ack = self._make_ack(current)
        if not self._maintenance_retry_pending(current):
            self._clear_cleanup_retry(reservation_key)
        return ack

    def _schedule_cleanup_retry(self, reservation_key: str) -> None:
        scheduler = self._cleanup_retry_scheduler
        if (
            scheduler is None
            or self._closed
            or reservation_key in self._cleanup_retry_scheduled
        ):
            return
        attempt = self._cleanup_retry_attempts.get(reservation_key, 0)
        if attempt >= len(DEFAULT_CLEANUP_RETRY_DELAYS_MS):
            return
        record = self.get_by_reservation_key(reservation_key)
        if not self._maintenance_retry_pending(record):
            self._clear_cleanup_retry(reservation_key)
            return

        delay_ms = DEFAULT_CLEANUP_RETRY_DELAYS_MS[attempt]
        self._cleanup_retry_attempts[reservation_key] = attempt + 1
        token = object()
        self._cleanup_retry_scheduled[reservation_key] = token

        def retry_callback(
            owned_reservation_key: str = reservation_key,
            owned_token: object = token,
        ) -> None:
            self._run_cleanup_retry(owned_reservation_key, owned_token)

        scheduler(delay_ms, retry_callback)

    def _run_cleanup_retry(self, reservation_key: str, token: object) -> None:
        if self._cleanup_retry_scheduled.get(reservation_key) is not token:
            return
        self._cleanup_retry_scheduled.pop(reservation_key, None)
        if self._closed:
            return
        record = self.get_by_reservation_key(reservation_key)
        if not self._maintenance_retry_pending(record):
            self._clear_cleanup_retry(reservation_key)
            return
        try:
            self._retry_reservation(reservation_key)
        except (KeyError, OSError, RuntimeError):
            self._schedule_cleanup_retry(reservation_key)
            return
        current = self.get_by_reservation_key(reservation_key)
        if not self._maintenance_retry_pending(current):
            self._clear_cleanup_retry(reservation_key)
        else:
            self._schedule_cleanup_retry(reservation_key)

    @staticmethod
    def _maintenance_retry_pending(record: OwnedWavRecord | None) -> bool:
        return bool(
            record is not None
            and (
                record.manifest_dirty
                or (
                    record.cleanup_requested
                    and record.writer_finished
                    and (not record.referenced or record.released)
                    and not record.delete_confirmed
                )
            )
        )

    def _clear_cleanup_retry(self, reservation_key: str) -> None:
        self._cleanup_retry_attempts.pop(reservation_key, None)
        self._cleanup_retry_scheduled.pop(reservation_key, None)

    def _compact_deleted_records(self) -> None:
        deleted_ids = [
            request_id
            for request_id, record in self._records.items()
            if record.delete_confirmed and not record.manifest_dirty
        ]
        for request_id in deleted_ids[:-DEFAULT_MAX_DELETED_WAV_RECORDS]:
            record = self._records.pop(request_id, None)
            if record is not None:
                self._clear_cleanup_retry(record.reservation_key)

    def _required(self, request_id: str) -> OwnedWavRecord:
        try:
            return self._records[request_id]
        except KeyError as exc:
            raise KeyError(f"unknown owned WAV request: {request_id}") from exc

    def _required_reservation(self, reservation_key: str) -> OwnedWavRecord:
        record = self.get_by_reservation_key(reservation_key)
        if record is None:
            raise KeyError(f"unknown owned WAV reservation: {reservation_key}")
        return record

    def _replace_record(
        self,
        expected: OwnedWavRecord,
        updated: OwnedWavRecord,
    ) -> None:
        current = self._records.get(expected.request_id)
        if current is not expected or updated.reservation_key != expected.reservation_key:
            raise ValueError("owned WAV reservation identity changed unexpectedly")
        self._records[expected.request_id] = updated

    def _ack_for_reservation(
        self,
        reservation_key: str,
        *,
        fallback: OwnedWavRecord,
    ) -> OwnedWavHandoffAck:
        record = self.get_by_reservation_key(reservation_key)
        return self._make_ack(record if record is not None else fallback)

    @staticmethod
    def _make_ack(record: OwnedWavRecord) -> OwnedWavHandoffAck:
        accepted: set[OwnedWavFact] = set()
        if record.writer_finished:
            accepted.add(OwnedWavFact.WRITER_FINISHED)
        if record.referenced:
            accepted.add(OwnedWavFact.MEDIA_REFERENCED)
        if record.released:
            accepted.add(OwnedWavFact.MEDIA_RELEASED)
        if record.cleanup_requested:
            accepted.add(OwnedWavFact.CLEANUP_REQUESTED)
        if record.delete_confirmed:
            accepted.add(OwnedWavFact.DELETE_CONFIRMED)

        persisted: set[OwnedWavFact] = set()
        if not record.manifest_dirty:
            persisted.update(accepted)
        elif record.cleanup_intent_durable:
            persisted.add(OwnedWavFact.CLEANUP_REQUESTED)
        return OwnedWavHandoffAck(
            reservation_key=record.reservation_key,
            accepted_facts=frozenset(accepted),
            persisted_facts=frozenset(persisted),
            delete_confirmed=record.delete_confirmed,
        )

    def _assert_output_contained(self, path: Path) -> None:
        candidate = path.resolve(strict=False)
        try:
            common = os.path.commonpath(
                [self._path_key(candidate), self._path_key(self.output_root)]
            )
        except ValueError as exc:
            raise OwnershipBoundaryError(
                "WAV path is on a different filesystem root"
            ) from exc
        if common != self._path_key(self.output_root):
            raise OwnershipBoundaryError("WAV path escapes the configured output root")

    def _assert_owned_path(self, path: Path) -> None:
        self._validate_session_identity()
        if self._path_key(path.parent) != self._path_key(self.session_root):
            raise OwnershipBoundaryError("WAV path is outside the owned session directory")
        resolved = path.resolve(strict=False)
        if self._path_key(resolved.parent) != self._path_key(
            self._canonical_session_root
        ):
            raise OwnershipBoundaryError("WAV path resolves outside the owned session directory")

    def _validate_session_identity(self) -> None:
        self._ensure_open()
        try:
            resolved = self.session_root.resolve(strict=True)
            stat = self.session_root.stat()
        except OSError as exc:
            raise OwnershipBoundaryError(
                "owned session directory is unavailable"
            ) from exc
        if (
            self._path_key(resolved) != self._path_key(self._canonical_session_root)
            or (stat.st_dev, stat.st_ino) != self._session_identity
        ):
            raise OwnershipBoundaryError(
                "owned session directory identity changed"
            )

    def _ensure_open(self) -> None:
        if self._closed:
            raise RegistryClosedError("owned WAV registry is closed")

    @staticmethod
    def _path_key(path: Path) -> str:
        return os.path.normcase(os.path.normpath(str(path.absolute())))

    def _persist(self) -> None:
        self._ensure_open()
        self._validate_session_identity()
        payload = {
            "session_id": self.session_id,
            "files": [
                {
                    "reservation_key": record.reservation_key,
                    "request_id": record.request_id,
                    "filename": record.path.name,
                    "state": replace(
                        record,
                        cleanup_intent_durable=(
                            record.cleanup_intent_durable
                            or record.cleanup_requested
                        ),
                    ).state.value,
                    "writer_started": record.writer_started,
                    "writer_finished": record.writer_finished,
                    "referenced": record.referenced,
                    "released": record.released,
                    "cleanup_requested": record.cleanup_requested,
                }
                for record in self._records.values()
                if not record.delete_confirmed
            ],
        }
        serialized = json.dumps(payload, ensure_ascii=False)
        temporary: Path | None = None
        handle = None
        created_identity: tuple[int, int] | None = None
        try:
            for _attempt in range(16):
                candidate = self._new_manifest_temp_path()
                self._assert_owned_path(candidate)
                try:
                    handle = candidate.open("x", encoding="utf-8", newline="\n")
                except FileExistsError:
                    continue
                temporary = candidate
                opened = os.fstat(handle.fileno())
                created_identity = (opened.st_dev, opened.st_ino)
                break
            if temporary is None or handle is None or created_identity is None:
                raise FileExistsError("could not exclusively create a manifest temp file")

            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
            self._verify_owned_temp(temporary, created_identity)
            handle.close()
            handle = None
            self._verify_owned_temp(temporary, created_identity)
            os.replace(temporary, self._manifest_path)
            for request_id, record in tuple(self._records.items()):
                self._records[request_id] = replace(
                    record,
                    cleanup_intent_durable=(
                        record.cleanup_intent_durable or record.cleanup_requested
                    ),
                    manifest_dirty=False,
                )
        except Exception:
            if handle is not None:
                handle.close()
            if temporary is not None and created_identity is not None:
                self._remove_owned_temp(temporary, created_identity)
            raise

    def _new_manifest_temp_path(self) -> Path:
        return self.session_root / f".manifest-{uuid4().hex}.tmp"

    def _verify_owned_temp(
        self,
        temporary: Path,
        expected_identity: tuple[int, int],
    ) -> None:
        self._assert_owned_path(temporary)
        stat = temporary.stat(follow_symlinks=False)
        if (stat.st_dev, stat.st_ino) != expected_identity or stat.st_nlink != 1:
            raise OwnershipBoundaryError("manifest temp file identity changed")

    def _remove_owned_temp(
        self,
        temporary: Path,
        expected_identity: tuple[int, int],
    ) -> None:
        try:
            self._verify_owned_temp(temporary, expected_identity)
            temporary.unlink()
        except (FileNotFoundError, OSError, OwnershipBoundaryError):
            # Never unlink a path whose identity no longer matches the file
            # this process exclusively created.
            return
