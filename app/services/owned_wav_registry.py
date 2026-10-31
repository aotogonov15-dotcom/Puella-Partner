"""Small ownership registry for generated WAV paths."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import json
import logging
import os
from pathlib import Path
import stat as stat_module
from typing import Callable
from uuid import UUID, uuid4

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _WindowsByHandleFileInformation(ctypes.Structure):
        _fields_ = (
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        )

    class _WindowsFileDispositionInfo(ctypes.Structure):
        _fields_ = (("DeleteFile", ctypes.c_ubyte),)


DEFAULT_MAX_OWNED_WAV_FILES = 64
DEFAULT_MAX_DELETED_WAV_RECORDS = 256
DEFAULT_CLEANUP_RETRY_DELAYS_MS = (100, 500, 2_000)
MAX_RECOVERY_MANIFEST_BYTES = 1_048_576
OWNED_WAV_MANIFEST_SCHEMA_VERSION = 2
RECOVERY_FILE_IDENTITY_FIELD = "recovery_file_identity"

_WINDOWS_DELETE_ACCESS = 0x00010000
_WINDOWS_FILE_READ_ATTRIBUTES = 0x00000080
_WINDOWS_FILE_SHARE_READ = 0x00000001
_WINDOWS_FILE_SHARE_WRITE = 0x00000002
_WINDOWS_FILE_SHARE_DELETE = 0x00000004
_WINDOWS_OPEN_EXISTING = 3
_WINDOWS_FILE_ATTRIBUTE_DIRECTORY = 0x00000010
_WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WINDOWS_FILE_DISPOSITION_INFO_CLASS = 4


logger = logging.getLogger(__name__)


class OwnedWavLimitExceeded(RuntimeError):
    """The bounded set of owned WAV reservations is full."""


class SessionLockUnavailable(RuntimeError):
    """Another live owner holds this session directory lock."""


class OwnershipBoundaryError(RuntimeError):
    """The owned session directory no longer has its original identity."""


class RegistryClosedError(RuntimeError):
    """A mutation was attempted after the registry released its session lock."""


@dataclass(frozen=True)
class OldSessionRecoveryFailure:
    """Observable failure that left an old session wholly or partly untouched."""

    session_id: str
    stage: str
    detail: str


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
    original_file_identity: tuple[int, int] | None = None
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
        self._inspection_unknown: dict[str, int] = {}  # Same registry retains uncertain HANDLEs; never re-close.
        self._cleanup_retry_scheduler = cleanup_retry_scheduler
        self._cleanup_retry_attempts: dict[str, int] = {}
        self._cleanup_retry_scheduled: dict[str, object] = {}
        self._old_session_recovery_failures: list[OldSessionRecoveryFailure] = []
        self._recovered_old_session_ids: list[str] = []
        self._live_old_session_ids: list[str] = []
        self._recovered_old_wav_count = 0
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
        try:
            self._recover_old_sessions()
        except Exception as exc:  # pragma: no cover - final startup safety net
            self._record_old_session_recovery_failure(
                "<output-root>",
                "scan",
                exc,
            )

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
        *,
        inspect=None,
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
        if inspect is not None and (not record.writer_started or record.writer_finished
                or record.cleanup_requested or record.referenced
                or reservation_key in self._inspection_unknown):
            raise OwnershipBoundaryError('WAV inspection writer boundary refused')
        identity_handle, observed_identity = (self._open_owned_wav_identity_handle(record.path)
            if inspect is None else self._open_owned_wav_identity_handle(record.path, read_data=True))
        try:
            if (
                record.original_file_identity is not None
                and record.original_file_identity != observed_identity
            ):
                raise OwnershipBoundaryError(
                    "owned WAV identity changed before ownership acceptance"
                )
            # This is the ownership boundary for a generated WAV. Keep the
            # exact object fixed until its original native identity and the
            # writer-finished fact are both durably represented by the atomic
            # manifest replacement. Never roll either accepted fact back when
            # persistence fails: a retry may persist only this captured A
            # identity, never a later object found at the pathname.
            updated = replace(
                record,
                original_file_identity=(
                    record.original_file_identity or observed_identity
                ),
                writer_started=True,
                writer_finished=True,
                manifest_dirty=True,
            )
            self._replace_record(record, updated)
            try:
                self._persist()
            except (OSError, OwnershipBoundaryError):
                self._schedule_cleanup_retry(reservation_key)
            if inspect is not None and not self._required_reservation(reservation_key).manifest_dirty:
                try:self._inspect_owned_handle(identity_handle, observed_identity, inspect)
                except OSError:
                    raise OwnershipBoundaryError('WAV inspection I/O unavailable') from None
        finally:
            try:self._close_owned_wav_identity_handle(identity_handle)
            except BaseException:
                if inspect is None:raise
                self._inspection_unknown[reservation_key] = identity_handle
                raise OwnershipBoundaryError('WAV inspection release UNKNOWN')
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
            or record.reservation_key in self._inspection_unknown
        )

    @property
    def maintenance_retry_needed(self) -> bool:
        """Observe retryable persistence/deletion work, excluding physical waits."""

        return any(
            self._maintenance_retry_pending(record)
            for record in self._records.values()
        )

    @property
    def old_session_recovery_failures(
        self,
    ) -> tuple[OldSessionRecoveryFailure, ...]:
        """Failures observed during this registry's best-effort startup pass."""

        return tuple(self._old_session_recovery_failures)

    @property
    def recovered_old_session_ids(self) -> tuple[str, ...]:
        return tuple(self._recovered_old_session_ids)

    @property
    def live_old_session_ids(self) -> tuple[str, ...]:
        return tuple(self._live_old_session_ids)

    @property
    def recovered_old_wav_count(self) -> int:
        return self._recovered_old_wav_count

    def can_close_safely(self) -> bool:
        return not self.pending_responsibility_keys

    def close(self) -> bool:
        if self._inspection_unknown:return False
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

    def _recover_old_sessions(self) -> None:
        """Best-effort recovery of manifest-owned WAVs from dead sessions."""

        try:
            candidates = tuple(self.output_root.iterdir())
        except OSError as exc:
            self._record_old_session_recovery_failure(
                "<output-root>",
                "scan",
                exc,
            )
            return

        for candidate in candidates:
            if self._path_key(candidate) == self._path_key(self.session_root):
                continue
            session_id = candidate.name
            if not self._is_canonical_session_id(session_id):
                continue
            try:
                self._recover_old_session(candidate, session_id)
            except Exception as exc:
                # Recovery must never prevent the current session from starting.
                self._record_old_session_recovery_failure(
                    session_id,
                    "session",
                    exc,
                )

    def _recover_old_session(self, session_root: Path, session_id: str) -> None:
        session_identity = self._validated_old_session_identity(session_root)
        lock_path = session_root / ".lock"
        session_guard = self._open_windows_session_guard(
            session_root,
            session_identity,
            lock_path,
        )
        try:
            lock_handle = self._open_validated_old_file(
                session_root,
                session_identity,
                lock_path,
                require_nonempty=True,
            )
            lock_acquired = False
            try:
                lock_acquired = self._try_acquire_file_lock(lock_handle)
                if not lock_acquired:
                    self._live_old_session_ids.append(session_id)
                    return
                self._verify_opened_old_file(
                    session_root,
                    session_identity,
                    lock_path,
                    lock_handle,
                    require_nonempty=True,
                )
                manifest_path = session_root / "manifest.json"
                payload, manifest_identity = self._read_old_manifest(
                    session_root,
                    session_identity,
                    manifest_path,
                    session_id,
                )
                entries = self._validated_old_manifest_entries(
                    session_root,
                    session_identity,
                    session_id,
                    payload,
                )

                remaining = [raw_entry for raw_entry, _wav_path, _expected in entries]
                made_progress = False
                deleted_count = 0

                for raw_entry, wav_path, expected_identity in entries:
                    if expected_identity is None:
                        try:
                            self._validate_old_wav(
                                session_root,
                                session_identity,
                                wav_path,
                            )
                        except FileNotFoundError:
                            recovered_remaining = self._remove_old_manifest_entry(
                                remaining,
                                raw_entry,
                            )
                            recovered_payload = self._old_manifest_with_files(
                                payload,
                                recovered_remaining,
                            )
                            try:
                                manifest_identity = self._persist_old_manifest(
                                    session_root,
                                    session_identity,
                                    manifest_path,
                                    manifest_identity,
                                    recovered_payload,
                                )
                            except (OSError, OwnershipBoundaryError) as exc:
                                self._record_old_session_recovery_failure(
                                    session_id,
                                    f"manifest:{wav_path.name}",
                                    exc,
                                )
                                continue
                            remaining = recovered_remaining
                            payload = recovered_payload
                            made_progress = True
                            continue
                        except (OSError, OwnershipBoundaryError) as exc:
                            self._record_old_session_recovery_failure(
                                session_id,
                                f"legacy-identity:{wav_path.name}",
                                exc,
                            )
                            continue
                        self._record_old_session_recovery_failure(
                            session_id,
                            f"legacy-identity:{wav_path.name}",
                            ValueError(
                                "old WAV manifest lacks a durable original identity"
                            ),
                        )
                        continue

                    delete_handle: int | None = None
                    try:
                        if os.name == "nt":
                            delete_handle = self._open_verified_windows_delete_handle(
                                session_root,
                                session_identity,
                                wav_path,
                                expected_identity,
                            )
                            # The exact object is now protected from replacement.
                            # Mark that handle for deletion, durably remove its
                            # manifest responsibility, then close the handle.
                            self._set_windows_delete_disposition(delete_handle)
                        else:
                            self._validate_old_wav(
                                session_root,
                                session_identity,
                                wav_path,
                                expected_identity=expected_identity,
                            )
                            wav_path.unlink()

                        recovered_remaining = self._remove_old_manifest_entry(
                            remaining,
                            raw_entry,
                        )
                        recovered_payload = self._old_manifest_with_files(
                            payload,
                            recovered_remaining,
                        )
                        manifest_identity = self._persist_old_manifest(
                            session_root,
                            session_identity,
                            manifest_path,
                            manifest_identity,
                            recovered_payload,
                        )
                        remaining = recovered_remaining
                        payload = recovered_payload
                    except FileNotFoundError:
                        try:
                            recovered_remaining = self._remove_old_manifest_entry(
                                remaining,
                                raw_entry,
                            )
                            recovered_payload = self._old_manifest_with_files(
                                payload,
                                recovered_remaining,
                            )
                            manifest_identity = self._persist_old_manifest(
                                session_root,
                                session_identity,
                                manifest_path,
                                manifest_identity,
                                recovered_payload,
                            )
                            remaining = recovered_remaining
                            payload = recovered_payload
                            made_progress = True
                        except (OSError, OwnershipBoundaryError) as exc:
                            self._record_old_session_recovery_failure(
                                session_id,
                                f"manifest:{wav_path.name}",
                                exc,
                            )
                        continue
                    except (OSError, OwnershipBoundaryError) as exc:
                        self._record_old_session_recovery_failure(
                            session_id,
                            f"delete:{wav_path.name}",
                            exc,
                        )
                        continue
                    finally:
                        if delete_handle is not None:
                            self._close_windows_handle(delete_handle)
                    made_progress = True
                    deleted_count += 1

                if made_progress:
                    self._recovered_old_session_ids.append(session_id)
                    self._recovered_old_wav_count += deleted_count
            finally:
                if lock_acquired:
                    self._release_file_lock(lock_handle)
                lock_handle.close()
        finally:
            if session_guard is not None:
                self._close_windows_handle(session_guard)

    def _validated_old_session_identity(
        self,
        session_root: Path,
    ) -> tuple[int, int]:
        self._assert_output_contained(session_root)
        session_stat = session_root.stat(follow_symlinks=False)
        if not stat_module.S_ISDIR(session_stat.st_mode):
            raise OwnershipBoundaryError("old session path is not a real directory")
        if self._is_reparse_point(session_stat):
            raise OwnershipBoundaryError("old session directory is a reparse point")
        resolved = session_root.resolve(strict=True)
        if self._path_key(resolved) != self._path_key(session_root):
            raise OwnershipBoundaryError("old session directory redirects elsewhere")
        return (session_stat.st_dev, session_stat.st_ino)

    def _validate_old_session_identity(
        self,
        session_root: Path,
        expected_identity: tuple[int, int],
    ) -> None:
        current = self._validated_old_session_identity(session_root)
        if current != expected_identity:
            raise OwnershipBoundaryError("old session directory identity changed")

    def _open_windows_session_guard(
        self,
        session_root: Path,
        expected_identity: tuple[int, int],
        lock_path: Path,
    ) -> int | None:
        """Fix a child object so its validated session cannot be replaced."""

        if os.name != "nt":
            return None
        self._validate_old_session_identity(session_root, expected_identity)
        path_stat = self._validated_old_regular_file(
            session_root,
            lock_path,
            require_nonempty=True,
        )
        handle = self._open_windows_handle(
            lock_path,
            desired_access=_WINDOWS_FILE_READ_ATTRIBUTES,
            share_mode=_WINDOWS_FILE_SHARE_READ | _WINDOWS_FILE_SHARE_WRITE,
            flags=_WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT,
        )
        try:
            identity, attributes, link_count = self._windows_handle_information(
                handle
            )
            if (
                identity != (path_stat.st_dev, path_stat.st_ino)
                or attributes & _WINDOWS_FILE_ATTRIBUTE_DIRECTORY
                or attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT
                or link_count != 1
            ):
                raise OwnershipBoundaryError(
                    "old session lock identity changed"
                )
            # A no-FILE_SHARE_DELETE child handle prevents replacement of both
            # the lock pathname and its containing session directory.
            self._validate_old_session_identity(session_root, expected_identity)
        except Exception:
            self._close_windows_handle(handle)
            raise
        return handle

    def _open_validated_old_file(
        self,
        session_root: Path,
        session_identity: tuple[int, int],
        path: Path,
        *,
        require_nonempty: bool = False,
    ):
        self._validate_old_session_identity(session_root, session_identity)
        path_stat = self._validated_old_regular_file(
            session_root,
            path,
            require_nonempty=require_nonempty,
        )
        handle = path.open("r+b")
        try:
            opened = os.fstat(handle.fileno())
            if (
                (opened.st_dev, opened.st_ino)
                != (path_stat.st_dev, path_stat.st_ino)
                or opened.st_nlink != 1
                or not stat_module.S_ISREG(opened.st_mode)
                or (require_nonempty and opened.st_size < 1)
            ):
                raise OwnershipBoundaryError("old session file identity changed")
            self._validate_old_session_identity(session_root, session_identity)
        except Exception:
            handle.close()
            raise
        return handle

    def _verify_opened_old_file(
        self,
        session_root: Path,
        session_identity: tuple[int, int],
        path: Path,
        handle,
        *,
        require_nonempty: bool = False,
    ) -> tuple[int, int]:
        self._validate_old_session_identity(session_root, session_identity)
        path_stat = self._validated_old_regular_file(
            session_root,
            path,
            require_nonempty=require_nonempty,
        )
        opened = os.fstat(handle.fileno())
        identity = (opened.st_dev, opened.st_ino)
        if (
            identity != (path_stat.st_dev, path_stat.st_ino)
            or opened.st_nlink != 1
            or not stat_module.S_ISREG(opened.st_mode)
            or (require_nonempty and opened.st_size < 1)
        ):
            raise OwnershipBoundaryError("old session file identity changed")
        return identity

    def _validated_old_regular_file(
        self,
        session_root: Path,
        path: Path,
        *,
        require_nonempty: bool = False,
    ):
        if self._path_key(path.parent) != self._path_key(session_root):
            raise OwnershipBoundaryError("old session file is outside its directory")
        path_stat = path.stat(follow_symlinks=False)
        if (
            not stat_module.S_ISREG(path_stat.st_mode)
            or path_stat.st_nlink != 1
            or self._is_reparse_point(path_stat)
            or (require_nonempty and path_stat.st_size < 1)
        ):
            raise OwnershipBoundaryError("old session file is not an owned regular file")
        resolved = path.resolve(strict=True)
        if self._path_key(resolved.parent) != self._path_key(session_root):
            raise OwnershipBoundaryError("old session file redirects elsewhere")
        return path_stat

    def _read_old_manifest(
        self,
        session_root: Path,
        session_identity: tuple[int, int],
        manifest_path: Path,
        session_id: str,
    ) -> tuple[dict[str, object], tuple[int, int]]:
        handle = self._open_validated_old_file(
            session_root,
            session_identity,
            manifest_path,
        )
        try:
            raw = handle.read(MAX_RECOVERY_MANIFEST_BYTES + 1)
            if len(raw) > MAX_RECOVERY_MANIFEST_BYTES:
                raise ValueError("old session manifest is too large")
            manifest_identity = self._verify_opened_old_file(
                session_root,
                session_identity,
                manifest_path,
                handle,
            )
        finally:
            handle.close()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("old session manifest is invalid JSON") from exc
        if not isinstance(payload, dict) or payload.get("session_id") != session_id:
            raise ValueError("old session manifest identity does not match")
        schema_version = payload.get("schema_version")
        if schema_version is not None and (
            type(schema_version) is not int
            or schema_version != OWNED_WAV_MANIFEST_SCHEMA_VERSION
        ):
            raise ValueError("old session manifest schema version is unsupported")
        if not isinstance(payload.get("files"), list):
            raise ValueError("old session manifest files are invalid")
        return payload, manifest_identity

    def _validated_old_manifest_entries(
        self,
        session_root: Path,
        session_identity: tuple[int, int],
        session_id: str,
        payload: dict[str, object],
    ) -> list[tuple[dict[str, object], Path, tuple[int, int] | None]]:
        entries: list[tuple[dict[str, object], Path, tuple[int, int] | None]] = []
        request_ids: set[str] = set()
        filenames: set[str] = set()
        reservation_keys: set[str] = set()
        raw_files = payload["files"]
        assert isinstance(raw_files, list)
        for raw_entry in raw_files:
            if not isinstance(raw_entry, dict):
                raise ValueError("old session manifest contains a non-object entry")
            filename = raw_entry.get("filename")
            request_id = raw_entry.get("request_id")
            reservation_key = raw_entry.get("reservation_key")
            state = raw_entry.get("state")
            if (
                not isinstance(filename, str)
                or not self._is_owned_wav_filename(filename)
                or not isinstance(request_id, str)
                or not isinstance(reservation_key, str)
                or reservation_key != f"{session_id}:{filename}"
                or state not in {item.value for item in OwnedWavState}
            ):
                raise ValueError("old session manifest ownership entry is invalid")
            bool_fields = (
                "writer_started",
                "writer_finished",
                "referenced",
                "released",
                "cleanup_requested",
            )
            if any(type(raw_entry.get(field)) is not bool for field in bool_fields):
                raise ValueError("old session manifest facts are invalid")
            if (
                request_id in request_ids
                or filename in filenames
                or reservation_key in reservation_keys
            ):
                raise ValueError("old session manifest contains duplicate ownership")
            request_ids.add(request_id)
            filenames.add(filename)
            reservation_keys.add(reservation_key)

            wav_path = session_root / filename
            candidate_record = OwnedWavRecord(
                reservation_key=reservation_key,
                request_id=request_id,
                path=wav_path,
                writer_started=raw_entry["writer_started"],
                writer_finished=raw_entry["writer_finished"],
                referenced=raw_entry["referenced"],
                released=raw_entry["released"],
                cleanup_requested=raw_entry["cleanup_requested"],
                cleanup_intent_durable=raw_entry["cleanup_requested"],
            )
            if candidate_record.state.value != state:
                raise ValueError("old session manifest state contradicts its facts")
            if candidate_record.referenced and not candidate_record.writer_finished:
                raise ValueError("old session manifest reference lacks a finished writer")
            if candidate_record.released and not candidate_record.referenced:
                raise ValueError("old session manifest release lacks a reference")

            # Recovery consumes the identity captured at original ownership.
            # It must never inspect the current pathname and promote that
            # object's identity into the expected identity.
            expected_identity = self._recovery_identity_from_entry(raw_entry)
            entries.append((raw_entry, wav_path, expected_identity))
        return entries

    def _validate_old_wav(
        self,
        session_root: Path,
        session_identity: tuple[int, int],
        wav_path: Path,
        *,
        expected_identity: tuple[int, int] | None = None,
    ):
        self._validate_old_session_identity(session_root, session_identity)
        wav_stat = self._validated_old_regular_file(session_root, wav_path)
        identity = (wav_stat.st_dev, wav_stat.st_ino)
        if expected_identity is not None and identity != expected_identity:
            raise OwnershipBoundaryError("old WAV identity changed before deletion")
        return wav_stat

    def _open_owned_wav_identity_handle(
        self,
        wav_path: Path,
        *,
        read_data: bool = False,
    ) -> tuple[int, tuple[int, int]]:
        """Open the generated object and keep it fixed through manifest commit."""

        self._assert_owned_path(wav_path)
        if os.name == "nt":
            try:
                handle = self._open_windows_handle(
                    wav_path,
                    desired_access=(
                        _WINDOWS_DELETE_ACCESS | _WINDOWS_FILE_READ_ATTRIBUTES | (0x80000000 if read_data else 0)
                    ),
                    # Attribute-only handles do not make pathname rename/delete
                    # operations conflict with this open, even when share mode
                    # is zero. Holding DELETE access while omitting
                    # FILE_SHARE_DELETE fixes this exact pathname binding until
                    # the ownership facts are durable.
                    share_mode=0,
                    flags=_WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT,
                )
            except OSError as exc:
                raise OwnershipBoundaryError(
                    "generated WAV could not be fixed for ownership acceptance"
                ) from exc
            try:
                identity, attributes, link_count = self._windows_handle_information(
                    handle
                )
                self._validate_windows_old_wav_information(attributes, link_count)
                self._validate_session_identity()
            except Exception:
                self._close_windows_handle(handle)
                raise
            return handle, identity

        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            handle = os.open(wav_path, flags)
        except OSError as exc:
            raise OwnershipBoundaryError(
                "generated WAV could not be fixed for ownership acceptance"
            ) from exc
        try:
            opened = os.fstat(handle)
            if not stat_module.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                raise OwnershipBoundaryError(
                    "generated WAV handle is not an owned regular file"
                )
            self._validate_session_identity()
        except Exception:
            os.close(handle)
            raise
        return handle, (opened.st_dev, opened.st_ino)

    def _inspect_owned_handle(self, handle, expected_identity, inspect):
        """Bounded synchronous borrow of the Registry's exact exclusive handle."""
        import threading
        creator, active, budget = threading.get_ident(), True, 65536
        if os.name == 'nt':
            k = ctypes.WinDLL('kernel32', use_last_error=True)
            k.GetFileSizeEx.argtypes, k.GetFileSizeEx.restype = (wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong)), wintypes.BOOL
            k.SetFilePointerEx.argtypes, k.SetFilePointerEx.restype = (wintypes.HANDLE, ctypes.c_longlong, ctypes.c_void_p, wintypes.DWORD), wintypes.BOOL
            k.ReadFile.argtypes, k.ReadFile.restype = (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID), wintypes.BOOL
            size = ctypes.c_longlong()
            if not k.GetFileSizeEx(handle, ctypes.byref(size)):self._raise_windows_error()
            size = size.value
        else:size = os.fstat(handle).st_size
        def read_at(offset, count):
            nonlocal budget
            if (not active or threading.get_ident() != creator or type(offset) is not int or type(count) is not int
                    or offset < 0 or not 0 < count <= budget or offset+count > size):
                raise OwnershipBoundaryError('WAV bounded read refused')
            budget -= count
            if os.name == 'nt':
                if not k.SetFilePointerEx(handle, offset, None, 0):self._raise_windows_error()
                buffer, read = ctypes.create_string_buffer(count), wintypes.DWORD()
                if not k.ReadFile(handle, buffer, count, ctypes.byref(read), None):self._raise_windows_error()
                data = buffer.raw[:read.value]
            else:
                os.lseek(handle, offset, os.SEEK_SET)
                data = os.read(handle, count)
            if len(data) != count:raise OwnershipBoundaryError('short WAV header')
            return data
        try:
            inspect(read_at, size)
            if os.name == 'nt':
                identity, attributes, links = self._windows_handle_information(handle)
                self._validate_windows_old_wav_information(attributes, links)
            else:
                opened = os.fstat(handle)
                identity = (opened.st_dev, opened.st_ino)
            self._validate_session_identity()
            if identity != expected_identity:raise OwnershipBoundaryError('WAV identity changed')
        finally:active = False

    @staticmethod
    def _close_owned_wav_identity_handle(handle: int) -> None:
        if os.name == "nt":
            OwnedWavRegistry._close_windows_handle(handle)
        else:
            os.close(handle)

    def _open_verified_windows_delete_handle(
        self,
        session_root: Path,
        session_identity: tuple[int, int],
        wav_path: Path,
        expected_identity: tuple[int, int],
    ) -> int:
        """Open and fix the exact verified object until disposition and commit."""

        handle = self._open_windows_handle(
            wav_path,
            desired_access=(
                _WINDOWS_DELETE_ACCESS | _WINDOWS_FILE_READ_ATTRIBUTES
            ),
            # Exclusive sharing also omits FILE_SHARE_DELETE. No later open can
            # obtain rename/delete access while this handle is alive.
            share_mode=0,
            flags=_WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT,
        )
        try:
            identity, attributes, link_count = self._windows_handle_information(handle)
            self._validate_windows_old_wav_information(
                attributes,
                link_count,
            )
            if identity != expected_identity:
                raise OwnershipBoundaryError(
                    "old WAV object changed after identity verification"
                )
            self._validate_old_session_identity(session_root, session_identity)
        except Exception:
            self._close_windows_handle(handle)
            raise
        return handle

    @staticmethod
    def _validate_windows_old_wav_information(
        attributes: int,
        link_count: int,
    ) -> None:
        if (
            attributes & _WINDOWS_FILE_ATTRIBUTE_DIRECTORY
            or attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT
            or link_count != 1
        ):
            raise OwnershipBoundaryError(
                "old WAV handle is not an owned regular file"
            )

    @staticmethod
    def _serialized_recovery_identity(
        identity: tuple[int, int],
    ) -> dict[str, int]:
        return {
            "volume_serial_number": identity[0],
            "file_id": identity[1],
        }

    @staticmethod
    def _recovery_identity_from_entry(
        raw_entry: dict[str, object],
    ) -> tuple[int, int] | None:
        if RECOVERY_FILE_IDENTITY_FIELD not in raw_entry:
            return None
        raw_identity = raw_entry[RECOVERY_FILE_IDENTITY_FIELD]
        if not isinstance(raw_identity, dict):
            raise ValueError("old WAV durable recovery identity is invalid")
        volume_serial = raw_identity.get("volume_serial_number")
        file_id = raw_identity.get("file_id")
        if (
            set(raw_identity) != {"volume_serial_number", "file_id"}
            or type(volume_serial) is not int
            or type(file_id) is not int
            or not 0 <= volume_serial <= 0xFFFFFFFF
            or not 0 <= file_id <= 0xFFFFFFFFFFFFFFFF
        ):
            raise ValueError("old WAV durable recovery identity is invalid")
        return volume_serial, file_id

    @staticmethod
    def _old_manifest_with_files(
        payload: dict[str, object],
        files: list[dict[str, object]],
    ) -> dict[str, object]:
        updated = dict(payload)
        updated["files"] = files
        return updated

    @staticmethod
    def _remove_old_manifest_entry(
        entries: list[dict[str, object]],
        removed: dict[str, object],
    ) -> list[dict[str, object]]:
        reservation_key = removed["reservation_key"]
        updated = [
            entry
            for entry in entries
            if entry["reservation_key"] != reservation_key
        ]
        if len(updated) != len(entries) - 1:
            raise ValueError("old WAV recovery entry identity is ambiguous")
        return updated

    @staticmethod
    def _open_windows_handle(
        path: Path,
        *,
        desired_access: int,
        share_mode: int,
        flags: int,
    ) -> int:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        create_file.restype = wintypes.HANDLE
        handle = create_file(
            os.fspath(path),
            desired_access,
            share_mode,
            None,
            _WINDOWS_OPEN_EXISTING,
            flags,
            None,
        )
        if handle == ctypes.c_void_p(-1).value:
            OwnedWavRegistry._raise_windows_error(path)
        return int(handle)

    @staticmethod
    def _windows_handle_information(
        handle: int,
    ) -> tuple[tuple[int, int], int, int]:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_information = kernel32.GetFileInformationByHandle
        get_information.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(_WindowsByHandleFileInformation),
        )
        get_information.restype = wintypes.BOOL
        information = _WindowsByHandleFileInformation()
        if not get_information(wintypes.HANDLE(handle), ctypes.byref(information)):
            OwnedWavRegistry._raise_windows_error()
        file_id = information.nFileIndexHigh << 32 | information.nFileIndexLow
        return (
            (information.dwVolumeSerialNumber, file_id),
            information.dwFileAttributes,
            information.nNumberOfLinks,
        )

    @staticmethod
    def _set_windows_delete_disposition(handle: int) -> None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        set_information = kernel32.SetFileInformationByHandle
        set_information.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        )
        set_information.restype = wintypes.BOOL
        disposition = _WindowsFileDispositionInfo(1)
        if not set_information(
            wintypes.HANDLE(handle),
            _WINDOWS_FILE_DISPOSITION_INFO_CLASS,
            ctypes.byref(disposition),
            ctypes.sizeof(disposition),
        ):
            OwnedWavRegistry._raise_windows_error()

    @staticmethod
    def _close_windows_handle(handle: int) -> None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL
        if not close_handle(wintypes.HANDLE(handle)):
            OwnedWavRegistry._raise_windows_error()

    @staticmethod
    def _raise_windows_error(path: Path | None = None) -> None:
        error = ctypes.WinError(ctypes.get_last_error())
        if path is not None:
            error.filename = os.fspath(path)
        raise error

    def _persist_old_manifest(
        self,
        session_root: Path,
        session_identity: tuple[int, int],
        manifest_path: Path,
        manifest_identity: tuple[int, int],
        payload: dict[str, object],
    ) -> tuple[int, int]:
        serialized = json.dumps(payload, ensure_ascii=False)
        temporary = session_root / f".manifest-recovery-{uuid4().hex}.tmp"
        handle = None
        created_identity: tuple[int, int] | None = None
        try:
            self._validate_old_session_identity(session_root, session_identity)
            handle = temporary.open("x", encoding="utf-8", newline="\n")
            opened = os.fstat(handle.fileno())
            created_identity = (opened.st_dev, opened.st_ino)
            if opened.st_nlink != 1 or not stat_module.S_ISREG(opened.st_mode):
                raise OwnershipBoundaryError("recovery manifest temp is not owned")
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
            self._verify_recovery_temp(
                session_root,
                session_identity,
                temporary,
                created_identity,
            )
            handle.close()
            handle = None
            self._verify_recovery_temp(
                session_root,
                session_identity,
                temporary,
                created_identity,
            )
            manifest_stat = self._validated_old_regular_file(
                session_root,
                manifest_path,
            )
            if (manifest_stat.st_dev, manifest_stat.st_ino) != manifest_identity:
                raise OwnershipBoundaryError("old manifest identity changed")
            os.replace(temporary, manifest_path)
            return created_identity
        except Exception:
            if handle is not None:
                handle.close()
            if created_identity is not None:
                self._remove_recovery_temp(
                    session_root,
                    session_identity,
                    temporary,
                    created_identity,
                )
            raise

    def _verify_recovery_temp(
        self,
        session_root: Path,
        session_identity: tuple[int, int],
        temporary: Path,
        expected_identity: tuple[int, int],
    ) -> None:
        self._validate_old_session_identity(session_root, session_identity)
        temp_stat = self._validated_old_regular_file(session_root, temporary)
        if (temp_stat.st_dev, temp_stat.st_ino) != expected_identity:
            raise OwnershipBoundaryError("recovery manifest temp identity changed")

    def _remove_recovery_temp(
        self,
        session_root: Path,
        session_identity: tuple[int, int],
        temporary: Path,
        expected_identity: tuple[int, int],
    ) -> None:
        try:
            self._verify_recovery_temp(
                session_root,
                session_identity,
                temporary,
                expected_identity,
            )
            temporary.unlink()
        except (FileNotFoundError, OSError, OwnershipBoundaryError):
            return

    @staticmethod
    def _try_acquire_file_lock(handle) -> bool:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    @staticmethod
    def _release_file_lock(handle) -> None:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            # Closing the handle still releases an OS-owned lock.
            return

    def _record_old_session_recovery_failure(
        self,
        session_id: str,
        stage: str,
        error: Exception,
    ) -> None:
        failure = OldSessionRecoveryFailure(
            session_id=session_id,
            stage=stage,
            detail=str(error) or type(error).__name__,
        )
        self._old_session_recovery_failures.append(failure)
        logger.warning(
            "Owned WAV recovery left old session %s untouched during %s: %s",
            session_id,
            stage,
            failure.detail,
        )

    @staticmethod
    def _is_canonical_session_id(value: str) -> bool:
        try:
            return len(value) == 32 and UUID(value).hex == value
        except (ValueError, AttributeError):
            return False

    @staticmethod
    def _is_owned_wav_filename(value: str) -> bool:
        if len(value) != 36 or not value.endswith(".wav"):
            return False
        try:
            return UUID(value[:-4]).hex == value[:-4]
        except (ValueError, AttributeError):
            return False

    @staticmethod
    def _is_reparse_point(path_stat) -> bool:
        attributes = getattr(path_stat, "st_file_attributes", 0)
        reparse_flag = getattr(stat_module, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        return bool(reparse_flag and attributes & reparse_flag)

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
            or reservation_key in self._inspection_unknown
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
        delete_handle: int | None = None
        try:
            try:
                if os.name == "nt" and current.original_file_identity is not None:
                    delete_handle = self._open_verified_windows_delete_handle(
                        self.session_root,
                        self._session_identity,
                        current.path,
                        current.original_file_identity,
                    )
                    self._set_windows_delete_disposition(delete_handle)
                else:
                    current.path.unlink(missing_ok=True)
            except FileNotFoundError:
                # Absence is the same physical fact as missing_ok=True unlink.
                pass
            except (OSError, OwnershipBoundaryError):
                self._schedule_cleanup_retry(reservation_key)
                return self._make_ack(current)

            # Successful unlink, exact-handle delete disposition, or confirmed
            # absence is a physical fact. Preserve it in memory even when the
            # following manifest update fails. On Windows the verified handle
            # remains open through the manifest commit, so pathname replacement
            # cannot redirect this deletion to an unowned object.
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
        finally:
            if delete_handle is not None:
                self._close_windows_handle(delete_handle)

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
            "schema_version": OWNED_WAV_MANIFEST_SCHEMA_VERSION,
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
                    **(
                        {
                            RECOVERY_FILE_IDENTITY_FIELD: (
                                self._serialized_recovery_identity(
                                    record.original_file_identity
                                )
                            )
                        }
                        if record.original_file_identity is not None
                        else {}
                    ),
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
