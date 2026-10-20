"""Limited R5 1→2. SQL/backup connections belong to the calling Store QThread.

Only explicitly created synthetic fixtures under the task output namespace
can receive migration/cleanup authority in this release. No restore exists.
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
from time import time_ns
from uuid import uuid4

from app.services import conversation_schema as v1
from app.services import conversation_schema_v2 as v2


ISOLATED_ROOT = Path(__file__).resolve().parents[2] / "outputs" / "long-character-v2"
PHASES = ("PREPARING", "BACKUP_READY", "COMMITTED_UNVERIFIED",
          "VERIFIED_CLEANUP_PENDING", "COMPLETE", "MAINTENANCE_BLOCKED")


class MaintenanceBlocked(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise MaintenanceBlocked(reason)


def encode(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def create_isolated_fixture(root):
    """Exclusive creation; never mark an existing application/data directory."""
    root = Path(root).resolve(strict=False)
    require(root.is_relative_to(ISOLATED_ROOT) and root != ISOLATED_ROOT, "isolation scope")
    root.mkdir(parents=True, exist_ok=False)
    identity = uuid4().hex
    with (root / ".isolated-schema-v2").open("xb") as out:
        out.write(encode(dict(root=str(root), identity=identity)))
        out.flush()
        os.fsync(out.fileno())
    return identity


@dataclass(frozen=True, slots=True)
class MaintenanceRequest:
    database: str
    store_id: str
    source_digest: str
    isolation_id: str
    maintenance_id: str
    backup: str
    cleanup_backup: str
    program: str = v2.PROGRAM
    checksum: str = v2.MIGRATION_SHA256

    @classmethod
    def for_fixture(cls, root, store_id, source_digest, isolation_id, *, maintenance_id=None):
        root = Path(root).resolve(strict=False)
        mid = maintenance_id or uuid4().hex
        database = root / "PuellaPartner" / "conversations" / "conversations.sqlite3"
        backup = database.parent / "maintenance" / mid / "backup.sqlite3"
        return cls(str(database), store_id, source_digest, isolation_id, mid, str(backup), str(backup))

    def validate(self):
        from app.services.conversation_store import _reject_reparse_components
        database = Path(self.database)
        require(database == database.resolve(strict=False), "canonical database required")
        root = database.parents[2]
        require(database.is_absolute() and root.is_relative_to(ISOLATED_ROOT), "isolation scope")
        _reject_reparse_components(database)
        require(json.loads((root / ".isolated-schema-v2").read_bytes()) == dict(root=str(root), identity=self.isolation_id), "isolation authority")
        require(all(type(x) is str and re.fullmatch("[0-9a-f]{32}", x) for x in (self.store_id, self.isolation_id, self.maintenance_id)), "identity")
        require(type(self.source_digest) is str and re.fullmatch("[0-9a-f]{64}", self.source_digest), "source digest")
        require(self.program == v2.PROGRAM and self.checksum == v2.MIGRATION_SHA256, "program checksum")
        require(self.backup == str(database.parent / "maintenance" / self.maintenance_id / "backup.sqlite3")
                and self.cleanup_backup == self.backup, "exact cleanup authority")
        return self


def data_digest(db, *, target=False):
    """All cells, column positions/types, PK sets and bytes; no length shortcut.

    The only normalized differences are store_meta.schema_version and the new
    migration row. The caller independently validates the complete fixed DDL.
    """
    tables = []
    for table in ("store_meta", "schema_migrations", "conversations", "turns"):
        columns = db.execute(f'PRAGMA table_xinfo("{table}")').fetchall()
        require(columns and all(re.fullmatch("[a-z_][a-z_0-9]*", c[1]) for c in columns), "column inventory")
        selectors = []
        for col in columns:
            name = col[1]
            selectors.extend((f'typeof("{name}")', f'CASE WHEN typeof("{name}") IN (\'text\',\'blob\') THEN CAST("{name}" AS BLOB) ELSE "{name}" END'))
        rows = []
        for raw in db.execute(f'SELECT rowid,{",".join(selectors)} FROM "{table}"'):
            cells = []
            for i in range(1, len(raw), 2):
                kind, value = raw[i:i+2]
                if kind in ("text", "blob"):
                    value = value.hex()
                elif kind == "real":
                    value = struct.pack("!d", value).hex()
                cells.append([kind, value])
            if table == "schema_migrations" and target and cells[0] == ["integer", 2]:
                continue
            if table == "store_meta" and target:
                require(cells[3] == ["integer", 2], "target version type")
                cells[3] = ["integer", 1]
            rows.append([raw[0], cells])
        rows.sort(key=encode)
        tables.append([table, columns, rows])
    return sha256(encode(tables)).hexdigest()


def _file_digest(path):
    with Path(path).open("rb") as source:
        return sha256(source.read()).hexdigest()


def _identity(path):
    st = Path(path).stat()
    return [st.st_dev, st.st_ino]


def _safe_artifacts(root):
    from app.services.conversation_store import _reject_reparse_components
    from app.services.emergency_files import WindowsPrivacy
    privacy = WindowsPrivacy()
    _reject_reparse_components(root)
    privacy.check(root, directory=True)
    require(root.is_dir(), "maintenance directory")
    children = list(root.iterdir())
    require(len(children) <= 1024, "manifest quota")
    for path in children:
        _reject_reparse_components(path)
        privacy.check(path)
        require(path.is_file() and (path.name == "backup.sqlite3" or re.fullmatch(r"[0-9]{8}\.json", path.name)), "unknown maintenance artifact")
    return children


def read_chain(root):
    paths = sorted(p for p in _safe_artifacts(root) if p.suffix == ".json")
    require(paths, "manifest missing")
    previous = None
    records = []
    for index, path in enumerate(paths, 1):
        require(path.name == f"{index:08d}.json" and path.stat().st_size <= 32_768, "manifest generation")
        raw = path.read_bytes()
        record = json.loads(raw)
        require(encode(record) == raw and set(record) == {"generation", "previous", "request", "phase", "evidence", "last_phase", "reason", "checksum"}, "manifest format")
        require(record["checksum"] == sha256(encode({k:v for k,v in record.items() if k != "checksum"})).hexdigest(), "manifest checksum")
        request = MaintenanceRequest(**record["request"]).validate()
        evidence = record["evidence"]
        require(type(evidence) is dict and set(evidence) <= {"primary_identity", "backup_identity", "backup_sha256", "verified", "cleanup_plan", "cleanup_absent", "commit_confirmed", "commit_observed"}
                and "primary_identity" in evidence, "manifest evidence inventory")
        for key in ("primary_identity", "backup_identity"):
            if key in evidence:
                require(type(evidence[key]) is list and len(evidence[key]) == 2
                        and all(type(value) is int and value >= 0 for value in evidence[key]), "file identity evidence")
        if "verified" in evidence:
            require(evidence["verified"] == request.source_digest, "verification binding")
        if "cleanup_plan" in evidence:
            require(evidence["cleanup_plan"] == request.cleanup_backup, "cleanup plan binding")
        if "backup_sha256" in evidence:
            require(type(evidence["backup_sha256"]) is str and re.fullmatch("[0-9a-f]{64}", evidence["backup_sha256"]), "backup checksum evidence")
        if "cleanup_absent" in evidence:
            require(evidence["cleanup_absent"] is True, "absence evidence")
        for key in ("commit_confirmed", "commit_observed"):
            if key in evidence:
                require(evidence[key] is True, "commit observation evidence")
        require(Path(request.backup).parent == root and record["generation"] == index
                and record["previous"] == previous and record["phase"] in PHASES, "manifest chain")
        if records:
            require(record["request"] == records[0]["request"], "manifest identity drift")
            prior = records[-1]
            phase = prior["last_phase"] if prior["phase"] == "MAINTENANCE_BLOCKED" else prior["phase"]
            require(record["phase"] == "MAINTENANCE_BLOCKED" and record["last_phase"] == phase
                    or record["phase"] != "MAINTENANCE_BLOCKED" and PHASES.index(record["phase"]) in (PHASES.index(phase), PHASES.index(phase)+1), "phase chain")
        else:
            require(record["phase"] == "PREPARING", "first phase")
        records.append(record)
        previous = sha256(raw).hexdigest()
    return records


def _publish(root, request, phase, evidence, *, last_phase=None, reason=None):
    """Exclusive durable generations, preserving all earlier evidence."""
    from app.services.emergency_files import EmergencyFiles, _native_path
    from app.services.emergency_disposition import file_mutex
    from ctypes import wintypes as w
    files = EmergencyFiles(root)
    files.privacy.directory(root.parent)
    files.prepare()
    with file_mutex(files):
        records = read_chain(root) if list(root.iterdir()) else []
        prior = None if not records else sha256(encode(records[-1])).hexdigest()
        record = dict(generation=len(records)+1, previous=prior, request=asdict(request),
                      phase=phase, evidence=evidence, last_phase=last_phase, reason=reason)
        record["checksum"] = sha256(encode(record)).hexdigest()
        raw = encode(record)
        final = root / f"{record['generation']:08d}.json"
        staging = root / f"{record['generation']:08d}.partial"
        with open(_native_path(staging), "xb") as output:
            files.privacy.check(staging)
            require(output.write(raw) == len(raw), "short manifest write")
            output.flush()
            os.fsync(output.fileno())
        k = files.privacy.k
        k.MoveFileExW.argtypes = [w.LPCWSTR, w.LPCWSTR, w.DWORD]
        require(bool(k.MoveFileExW(_native_path(staging), _native_path(final), 8)), "manifest publication")
        require(final.read_bytes() == raw, "manifest readback")
        read_chain(root)
        return record


def classify_inventory(database, *, request=None):
    """Recognize only exact registered maintenance; unknown artifacts block."""
    directory = Path(database).parent / "maintenance"
    if not directory.exists():
        return ()
    from app.services.conversation_store import _reject_reparse_components
    from app.services.emergency_files import WindowsPrivacy
    _reject_reparse_components(directory)
    WindowsPrivacy().check(directory, directory=True)
    require(directory.is_dir(), "maintenance inventory")
    records = []
    roots = list(directory.iterdir())
    require(roots, "unregistered empty maintenance inventory")
    for root in roots:
        require(re.fullmatch("[0-9a-f]{32}", root.name) and root.is_dir(), "unknown maintenance ID")
        chain = read_chain(root)
        latest = chain[-1]
        require(latest["request"]["database"] == str(database), "maintenance target")
        if request is not None and latest["request"] == asdict(request):
            records.append(latest)
        else:
            require(latest["phase"] == "COMPLETE" and not (root / "backup.sqlite3").exists(), "unfinished maintenance")
            records.append(latest)
    return tuple(records)


def verify_complete(db, database):
    records = classify_inventory(database)
    for record in records:
        request = MaintenanceRequest(**record["request"])
        require(record["evidence"].get("verified") == request.source_digest
                and record["evidence"].get("cleanup_absent") is True, "completion evidence")
        require(db.execute("SELECT migration_sha256,maintenance_id FROM schema_migrations WHERE version=2").fetchone()
                == (request.checksum, request.maintenance_id), "completion migration binding")


def recovery_inventory_clear(files):
    """Latest complete projection and final dispositions, under the common mutex.

    Include every session, including this application's checkpoints. No GUI
    cached readiness or empty/failed inventory can grant maintenance authority.
    """
    from app.services.recovery_workflow import inventory_certificate
    observations = []
    recovery, issues = files.scan("maintenance", on_observation=observations.append)
    require(not issues and observations and observations[0].complete, "incomplete Recovery inventory")
    refs = [(str(p), e) for p, value in recovery for e in value["entries"]]
    require(inventory_certificate(files, "maintenance", refs) is not None, "unresolved Recovery")


@contextmanager
def _local_file_session(database, file_call):
    # Standalone synthetic Store probes execute their file calls inline on the
    # Store thread. Product composition supplies its existing serial worker.
    from app.services.emergency_files import EmergencyFiles
    files = EmergencyFiles(Path(database).parents[2] / "PuellaPartnerEmergency")
    with files.locked():
        yield file_call


def run(database, request, *, connections, owner_check, hook, file_call=lambda call: call(), file_session=None):
    session = file_session() if file_session is not None else _local_file_session(database, file_call)
    with session as call:
        return _run(database, request, connections=connections, owner_check=owner_check, hook=hook, file_call=call)


def _run(database, request, *, connections, owner_check, hook, file_call):
    """Calling Store retains every connection before any callback can escape."""
    request.validate()
    require(str(database) == request.database, "exact source")
    root, backup = Path(request.backup).parent, Path(request.backup)
    phase, evidence = "PREPARING", {}

    def recovery_check():
        from app.services.emergency_files import EmergencyFiles
        recovery_inventory_clear(EmergencyFiles(Path(database).parents[2] / "PuellaPartnerEmergency"))

    def inventory_check():
        recovery_check()
        owner_check()

    def connect(path, writable=False):
        from urllib.parse import quote
        uri = "file:" + quote(Path(path).as_posix(), safe="/:") + ("?mode=rw" if writable else "?mode=ro&immutable=1")
        db = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=1)
        connections.append(db)
        return db

    def close(db):
        if db.in_transaction:
            db.rollback()
        db.close()
        connections.remove(db)

    def publish(next_phase, **kwargs):
        nonlocal phase
        def publication():
            inventory_check()
            return _publish(root, request, next_phase, evidence, **kwargs)
        file_call(publication)
        phase = next_phase
        hook("maintenance_" + phase.lower())

    def observe(path, *, target=False):
        db = connect(path)
        try:
            (v2.verify if target else v1.verify)(db, request.store_id, read_only=True)
            require(not db.execute("SELECT 1 FROM turns WHERE status='PENDING'").fetchone(), "PENDING")
            if target:
                require(db.execute("SELECT migration_sha256,maintenance_id FROM schema_migrations WHERE version=2").fetchone()
                        == (request.checksum, request.maintenance_id), "target migration identity")
            require(data_digest(db, target=target) == request.source_digest, "full data mismatch")
        finally:
            close(db)

    try:
        file_call(inventory_check)
        if root.exists():
            record = file_call(lambda: read_chain(root)[-1])
            require(record["request"] == asdict(request), "request binding")
            evidence = dict(record["evidence"])
            phase = record["phase"]
            if phase == "MAINTENANCE_BLOCKED":
                phase = record["last_phase"]
                require(record["reason"] == "TRANSIENT", "blocked evidence requires investigation")
        else:
            observe(database)
            evidence = dict(primary_identity=_identity(database))
            publish("PREPARING")
        require(evidence.get("primary_identity") == _identity(database), "primary replaced")
        db = connect(database)
        version = db.execute("PRAGMA user_version").fetchone()[0]
        close(db)
        if phase == "COMPLETE":
            db = connect(database)
            try:
                v2.verify(db, request.store_id, read_only=True)
                verify_complete(db, database)
            finally:
                close(db)
            return
        require(version in (1, 2), "unknown observed schema")
        require(not (phase == "PREPARING" and version != 1), "PREPARING target contradiction")
        require(not (phase in ("COMMITTED_UNVERIFIED", "VERIFIED_CLEANUP_PENDING") and version != 2), "committed source contradiction")
        if phase == "PREPARING":
            owner_check()
            observe(database)
            if not backup.exists():
                # Exclusive path, never overwrite a partial or verified backup.
                source = connect(database)
                descriptor = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(descriptor)
                destination = connect(backup, writable=True)
                try:
                    source.backup(destination)
                finally:
                    close(destination)
                    close(source)
                with backup.open("r+b") as copied:
                    os.fsync(copied.fileno())
            observe(backup)
            evidence.update(backup_sha256=_file_digest(backup), backup_identity=_identity(backup))
            publish("BACKUP_READY")
        if phase == "BACKUP_READY":
            owner_check()
            require(backup.exists() and _file_digest(backup) == evidence.get("backup_sha256")
                    and _identity(backup) == evidence.get("backup_identity"), "backup missing/changed")
            observe(backup)
            if version == 1:
                require(not evidence.get("commit_confirmed") and not evidence.get("commit_observed"), "confirmed commit/source contradiction")
                observe(database)
                owner_check()
                db = connect(database, writable=True)
                try:
                    v1.verify(db, request.store_id)
                    db.execute("PRAGMA foreign_keys=OFF")
                    db.execute("BEGIN IMMEDIATE")
                    require(data_digest(db) == request.source_digest, "source changed in transaction")
                    hook("maintenance_before_sql")
                    # The file worker retains common exclusion through SQL and
                    # COMMIT. Recheck after the last callback-capable hook.
                    file_call(inventory_check)
                    for statement in v2.MIGRATION_SQL:
                        db.execute(statement)
                    db.execute("INSERT INTO schema_migrations VALUES (2,?,?,?)", (time_ns() // 1000, request.checksum, request.maintenance_id))
                    hook("maintenance_before_commit")
                    # Our active transaction may own a journal here. Keep the
                    # Recovery check, without classifying that owned journal as
                    # a foreign startup artifact before mandatory settlement.
                    file_call(recovery_check)
                    db.commit()
                    evidence["commit_confirmed"] = True
                    hook("maintenance_after_commit")
                finally:
                    close(db)
            # Also covers COMMIT return loss. Never execute SQL for target.
            observe(database, target=True)
            evidence["commit_observed"] = True
            publish("COMMITTED_UNVERIFIED")
        if phase == "COMMITTED_UNVERIFIED":
            owner_check()
            require(backup.exists() and _file_digest(backup) == evidence["backup_sha256"], "backup missing/changed")
            observe(backup)
            observe(database, target=True)
            hook("maintenance_after_reopen")
            evidence.update(verified=request.source_digest, cleanup_plan=request.cleanup_backup)
            publish("VERIFIED_CLEANUP_PENDING")
        if phase == "VERIFIED_CLEANUP_PENDING":
            owner_check()
            require(evidence.get("verified") == request.source_digest and evidence.get("cleanup_plan") == request.backup, "durable cleanup evidence")
            observe(database, target=True)
            target_sha256 = _file_digest(database)
            def cleanup():
                # This runs on the same file worker holding common exclusion.
                # No owner notification/callback separates this check and unlink.
                inventory_check()
                request.validate()
                records = classify_inventory(database, request=request)
                latest = next(r for r in records if r["request"] == asdict(request))
                durable_phase = latest["last_phase"] if latest["phase"] == "MAINTENANCE_BLOCKED" else latest["phase"]
                require(durable_phase == "VERIFIED_CLEANUP_PENDING"
                        and latest["evidence"] == evidence
                        and evidence.get("verified") == request.source_digest
                        and evidence.get("cleanup_plan") == request.cleanup_backup
                        and evidence.get("commit_observed") is True
                        and "backup_sha256" in evidence and "backup_identity" in evidence, "exact durable cleanup plan")
                require(evidence.get("primary_identity") == _identity(database)
                        and _file_digest(database) == target_sha256, "cleanup primary changed")
                require(not connections, "cleanup connection remains")
                if backup.exists():
                    require(_file_digest(backup) == evidence["backup_sha256"] and _identity(backup) == evidence["backup_identity"], "cleanup exact backup")
                    backup.unlink()
                require(not backup.exists(), "cleanup absence")
            owner_check()
            file_call(cleanup)
            hook("maintenance_after_cleanup")
            evidence["cleanup_absent"] = True
            publish("COMPLETE")
    except Exception as exc:
        # Preserve the last confirmed phase; a mismatch cannot become retryable
        # just because a later observer sees a valid source image.
        if root.exists() and phase != "COMPLETE":
            try:
                file_call(lambda: _publish(root, request, "MAINTENANCE_BLOCKED", evidence,
                    last_phase=phase, reason="TRANSIENT" if isinstance(exc, (OSError, sqlite3.Error)) else "EVIDENCE_MISMATCH"))
            except Exception:
                pass  # unknown/partial publication is itself a startup blocker
        raise
