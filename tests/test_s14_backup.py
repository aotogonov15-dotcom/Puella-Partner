"""S14 data protection: synthetic normal stores only, no API/assets/environment changes."""
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from threading import Event, get_ident

import pytest

from app.normal import backup
from app.normal.catalog import Catalog
from app.normal.metering import TokenUsage, UsageLedger
from app.normal.settings import AppSettings, Preferences
from app.normal.storage import NormalStore, NormalTarget, normal_storage
from app.s1.model import CHARACTERS, InitialWrite, TerminalWrite, digest, identifier, now_us
from app.s1.storage import Store
from app.services.store_exclusive import ExclusiveOwner, OwnershipError

pytestmark = pytest.mark.skipif(os.name != "nt", reason="normal store owner uses Windows mutex")


@pytest.fixture
def store(tmp_path):
    value = NormalStore(NormalTarget.prepare(tmp_path / "synthetic-normal", create=True))
    value.open()
    for character_id, _, _ in CHARACTERS:
        assert value.create_main(character_id).outcome == "committed"
    value.snapshot(value.snapshot().conversations[0].id)
    try:
        yield value
    finally:
        value.hook = lambda *_: None
        value.unsettled = None
        value._memory_fence_pending = False
        assert value.close()


def _turn(store, *, pending=False):
    conversation = store.snapshot().conversations[0]
    first = InitialWrite(store.target.store_id, conversation.id, conversation.character_id,
                         identifier(), conversation.next_seq, "合成の会話本文🌸", now_us(),
                         digest("synthetic-persona"), digest("synthetic-context"))
    assert store.write(first).outcome == "committed"
    if not pending:
        assert store.write(TerminalWrite(first, identifier(), "SUCCEEDED", "合成の成功応答", None,
                                         max(now_us(), first.accepted_at))).outcome == "committed"
    return first


def _backup(store, tmp_path, name="backup"):
    path = tmp_path / name
    result = store.create_backup(path)
    assert result.outcome == "complete", result
    return path


def _rehash(root):
    path = root / "manifest.json"
    manifest = json.loads(path.read_text())
    for name in manifest["files"]:
        raw = (root / "data" / name).read_bytes()
        manifest["files"][name] = {"size": len(raw), "sha256": sha256(raw).hexdigest()}
    path.write_text(json.dumps(manifest), encoding="utf-8")


def _files(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_roundtrip_keeps_conversations_memory_profiles_settings_selection_and_usage(store, tmp_path):
    root = store.target.root
    initial = _turn(store)
    assert store.save_memory("s1-akari", None, None, "合成メモ", "合成の本人編集本文", False,
        conversation_id=store.snapshot().conversations[0].id).outcome == "committed"
    catalog = Catalog(root / "characters")
    catalog.save(replace(catalog.get("s1-akari"), detailed_prompt="本人の合成詳細指示"))
    settings = Preferences(root)
    settings.save(replace(AppSettings(), max_session_requests=42, structured_reply=True))
    usage = UsageLedger(root / "usage")
    generation = identifier()
    assert usage.begin(generation, "gpt-4.1-mini", source="synthetic")
    assert usage.finish(generation, TokenUsage(10, 5, 15), outcome="SUCCEEDED")
    for excluded in ("audio", "models", "credentials", "old-backup"):
        (root / excluded).mkdir()
        (root / excluded / "synthetic-secret.txt").write_text("excluded-synthetic-value")
    before = _files(root)
    source = _backup(store, tmp_path)
    assert backup.verify_backup(source).code == "backup_verified"
    assert before == _files(root)
    manifest = json.loads((source / "manifest.json").read_text())
    assert set(manifest["files"]) == {backup.MARKER, backup.DATABASE, "selection.json", "settings.json",
                                     "characters/s1-akari.json", "usage/" + generation + ".json"}
    assert manifest["excluded"] == list(backup.EXCLUDED)
    source_before = _files(source)
    restored = tmp_path / "restored"
    result = store.restore_backup(source, restored)
    assert result.outcome == "complete" and result.path == restored
    assert source_before == _files(source)
    reopened = NormalStore(NormalTarget.prepare(restored))
    try:
        snapshot = reopened.open()
        assert snapshot.turns[0].id == initial.turn_id and snapshot.turns[0].status == "SUCCEEDED"
        assert reopened.list_memory("s1-akari").notes[0].body == "合成の本人編集本文"
        assert not reopened.list_memory("s1-akari").notes[0].enabled
        assert Catalog(restored / "characters").get("s1-akari").detailed_prompt == "本人の合成詳細指示"
        assert Preferences(restored).value.max_session_requests == 42
        assert Preferences(restored).value.structured_reply is True
        assert UsageLedger(restored / "usage").records[0]["usage"]["total_tokens"] == 15
    finally:
        assert reopened.close()


def test_old_normal_schema2_without_memory_restores_without_migrating_original(tmp_path):
    target = NormalTarget.prepare(tmp_path / "old-normal", create=True)
    legacy = Store(target)
    legacy.open()
    _turn(legacy)
    assert legacy.close()
    source = tmp_path / "legacy-backup"
    source.mkdir()
    data = source / "data"
    data.mkdir()
    (data / "conversations").mkdir()
    for name in (backup.MARKER, backup.DATABASE, "selection.json"):
        (data / name).write_bytes((target.root / name).read_bytes())
    records = backup._records(data, (backup.MARKER, backup.DATABASE, "selection.json"))
    (source / "manifest.json").write_text(json.dumps({"type": backup.FORMAT, "version": 1,
        "store_id": target.store_id, "created_at_us": 1, "files": records, "excluded": list(backup.EXCLUDED)}))
    before = _files(source)
    restored = tmp_path / "legacy-restored"
    assert backup.restore_backup(source, restored).outcome == "complete"
    assert _files(source) == before
    connection = sqlite3.connect((restored / backup.DATABASE).as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        assert not connection.execute("SELECT name FROM sqlite_schema WHERE name LIKE 'normal_memory_%'").fetchall()
    finally:
        connection.close()
    reopened = NormalStore(NormalTarget.prepare(restored))
    try:
        reopened.open()
        assert reopened.list_memory("s1-akari").available
        assert reopened.connection.execute("SELECT schema_version FROM normal_memory_meta").fetchone() == (1,)
    finally:
        assert reopened.close()
    assert _files(source) == before


@pytest.mark.parametrize("kind", ["ddl", "version", "identity", "pending", "memory_half", "memory_meta",
    "memory_orphan", "memory_body", "memory_revision", "memory_enabled", "memory_duplicate", "corrupt"])
def test_restore_rejects_hash_consistent_unsupported_or_corrupt_domains_before_destination(store, tmp_path, kind):
    _turn(store)
    source = _backup(store, tmp_path)
    database = source / "data" / backup.DATABASE
    connection = sqlite3.connect(database, isolation_level=None)
    try:
        if kind == "ddl": connection.execute("CREATE TABLE unknown_extension (value TEXT)")
        elif kind == "version": connection.execute("PRAGMA user_version=99")
        elif kind == "identity":
            connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute("UPDATE store_meta SET store_id=?", (identifier(),))
        elif kind == "pending":
            # Construct a schema-valid PENDING snapshot without NormalStore.open recovery.
            _turn(store, pending=True)
            store.connection.backup(connection)
        elif kind == "memory_half": connection.execute("DROP TABLE normal_memory_meta")
        elif kind == "memory_meta": connection.execute("UPDATE normal_memory_meta SET schema_version=2")
        elif kind.startswith("memory_"):
            cid = "orphan" if kind == "memory_orphan" else "s1-akari"
            body = "" if kind == "memory_body" else "合成メモ"
            revision = 0 if kind == "memory_revision" else 1
            enabled = 2 if kind == "memory_enabled" else 1
            connection.execute("INSERT INTO normal_memory_notes VALUES (?,?,?,?,?,?,?,?)",
                               (identifier(), cid, revision, "", body, enabled, 1, 1))
            if kind == "memory_duplicate":
                connection.execute("INSERT INTO normal_memory_notes VALUES (?,?,?,?,?,?,?,?)",
                                   (identifier(), cid, 1, "", body, 1, 1, 1))
    finally:
        connection.close()
    if kind == "corrupt":
        with database.open("r+b") as file:
            file.write(b"synthetic-corrupt-header")
    _rehash(source)
    before = _files(source)
    destination = tmp_path / "refused"
    assert backup.restore_backup(source, destination).outcome == "rejected"
    assert not destination.exists() and _files(source) == before


@pytest.mark.parametrize("name,raw", [
    ("settings.json", b'{"schema":"puella-normal-settings-v1","llm":{},"max_session_requests":0}'),
    ("settings.json", b'{"schema":1,"schema":2}'),
    ("selection.json", b'{"conversation_id":"missing"}'),
    ("characters/s1-akari.json", b'{"character_id":"other"}'),
    ("usage/" + "a" * 32 + ".json", b'{"schema":"invalid"}'),
])
def test_malformed_auxiliary_files_never_fall_back_to_success(store, tmp_path, name, raw):
    path = store.target.root / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw)
    before = _files(store.target.root)
    result = store.create_backup(tmp_path / "refused-backup")
    assert result.outcome == "partial"
    assert not (tmp_path / "refused-backup" / "manifest.json").exists()
    assert before == _files(store.target.root)


def test_hash_mismatch_is_rejected_without_modifying_source_or_creating_destination(store, tmp_path):
    source = _backup(store, tmp_path)
    (source / "data" / "selection.json").write_text('{"private":"synthetic-body"}')
    before = _files(source)
    result = backup.restore_backup(source, tmp_path / "refused")
    assert result.outcome == "rejected" and result.code == "backup_hash_mismatch"
    assert "synthetic-body" not in repr(result) and "selection" not in result.code
    assert before == _files(source) and not (tmp_path / "refused").exists()


@pytest.mark.parametrize("change", ["traversal", "absolute", "backslash", "case", "extra", "bad_size", "duplicate"])
def test_untrusted_manifest_paths_and_extras_are_rejected(store, tmp_path, change):
    source = _backup(store, tmp_path)
    path = source / "manifest.json"
    record = json.loads(path.read_text())
    if change in ("traversal", "absolute", "backslash", "case"):
        name = {"traversal":"../outside.json", "absolute":"/outside.json", "backslash":"characters\\x.json", "case":"Normal-chat.json"}[change]
        record["files"][name] = record["files"][backup.MARKER]
    elif change == "extra": (source / "data" / "credentials.json").write_text("{}")
    elif change == "bad_size": record["files"][backup.DATABASE]["size"] = True
    if change == "duplicate":
        raw = json.dumps(record)
        path.write_text('{"version":99,' + raw[1:])
    else:
        path.write_text(json.dumps(record))
    result = backup.restore_backup(source, tmp_path / "refused")
    assert result.outcome == "rejected" and not (tmp_path / "refused").exists()


@pytest.mark.parametrize("destination", ["existing", "live_child", "live_parent", "backup_child"])
def test_existing_and_related_destinations_are_not_changed(store, tmp_path, destination):
    source = _backup(store, tmp_path)
    if destination == "existing":
        target = tmp_path / "existing"
        target.mkdir()
        (target / "synthetic.txt").write_text("preserve")
    elif destination == "live_child": target = store.target.root / "new-child"
    elif destination == "live_parent": target = store.target.root.parent
    else: target = source / "new-child"
    before = _files(tmp_path)
    assert store.restore_backup(source, target).outcome == "rejected"
    assert _files(tmp_path) == before
    assert store.create_backup(store.target.root / "child-backup").outcome == "rejected"


@pytest.mark.parametrize("fence", ["unsettled", "memory_fence", "memory_refresh", "transaction", "closed"])
def test_every_store_entry_refuses_unsettled_or_unavailable_store(store, tmp_path, fence):
    source = _backup(store, tmp_path)
    if fence == "unsettled": store.unsettled = object()
    elif fence == "memory_fence": store._memory_fence_pending = True
    elif fence == "memory_refresh": store._memory_requires_refresh = True
    elif fence == "transaction": store.connection.execute("BEGIN IMMEDIATE")
    else: assert store.close()
    assert store.create_backup(tmp_path / "blocked-backup").outcome == "rejected"
    assert store.restore_backup(source, tmp_path / "blocked-restore").outcome == "rejected"
    assert store.verify_backup(source).outcome == "rejected"
    assert not (tmp_path / "blocked-backup").exists() and not (tmp_path / "blocked-restore").exists()


def test_create_rejects_pending_without_interrupting_it(store, tmp_path):
    first = _turn(store, pending=True)
    assert store.create_backup(tmp_path / "refused").code == "backup_pending_turn"
    assert store.connection.execute("SELECT status FROM turns WHERE turn_id=?", (first.turn_id,)).fetchone() == ("PENDING",)
    assert not (tmp_path / "refused").exists()


@pytest.mark.parametrize("operation", ["backup", "restore"])
def test_partial_copy_failure_has_no_completion_marker_and_never_exposes_exception(store, tmp_path, monkeypatch, operation):
    source = _backup(store, tmp_path)
    def fail(*_): raise OSError("synthetic-private-path-or-body")
    monkeypatch.setattr(backup, "_copy", fail)
    destination = tmp_path / "partial"
    result = store.create_backup(destination) if operation == "backup" else backup.restore_backup(source, destination)
    assert result.outcome == "partial" and destination.is_dir()
    assert "synthetic-private" not in repr(result)
    assert not (destination / ("manifest.json" if operation == "backup" else backup.MARKER)).exists()
    if operation == "restore":
        with pytest.raises(Exception): NormalTarget.prepare(destination)


@pytest.mark.parametrize("after", [False, True])
def test_publication_failure_is_explicit_unknown_and_can_be_verified(store, tmp_path, monkeypatch, after):
    source = _backup(store, tmp_path)
    publish = backup._publish
    def fail(path, raw):
        if after: publish(path, raw)
        raise OSError("synthetic-publication-result-lost")
    monkeypatch.setattr(backup, "_publish", fail)
    destination = tmp_path / "unknown"
    result = backup.restore_backup(source, destination)
    assert result.outcome == "unknown" and result.code == "restore_publication_unknown"
    assert (destination / backup.MARKER).exists() is after
    if after:
        assert NormalTarget.prepare(destination).store_id == store.target.store_id


def test_source_change_during_copy_refuses_publication(store, tmp_path, monkeypatch):
    source = _backup(store, tmp_path)
    original = backup._copy
    changed = []
    def change(incoming, outgoing, expected):
        original(incoming, outgoing, expected)
        if not changed:
            changed.append(True)
            (source / "data" / "selection.json").write_text("{}")
    monkeypatch.setattr(backup, "_copy", change)
    destination = tmp_path / "partial"
    assert backup.restore_backup(source, destination).outcome == "partial"
    assert not (destination / backup.MARKER).exists()


def test_hardlinks_in_backup_payload_are_refused_without_touching_other_link(store, tmp_path):
    source = _backup(store, tmp_path)
    target = source / "data" / "selection.json"
    other = tmp_path / "same-file.json"
    os.link(target, other)
    before = other.read_bytes()
    assert backup.restore_backup(source, tmp_path / "refused").outcome == "rejected"
    assert other.read_bytes() == before and not (tmp_path / "refused").exists()


def test_size_limit_is_checked_before_backup_sqlite_copy(store, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "MAX_DATABASE_BYTES", 100)
    assert store.create_backup(tmp_path / "refused").outcome == "rejected"
    assert not (tmp_path / "refused").exists()


@pytest.mark.parametrize("wait_stage", ["backup_before_snapshot", "backup_before_publish"])
def test_single_storage_owner_serializes_backup_and_close(tmp_path, wait_stage):
    entered, release, observed = Event(), Event(), []
    def hook(stage, *_):
        if stage == wait_stage:
            observed.append(get_ident())
            entered.set()
            assert release.wait(10)
    target = NormalTarget.prepare(tmp_path / "worker", create=True)
    worker = normal_storage(target, CHARACTERS, hook=hook)
    try:
        worker.startup.result(10)
        future = worker.submit("create_backup", tmp_path / "backup")
        assert entered.wait(10)
        owner = ExclusiveOwner(target.database)
        with pytest.raises(OwnershipError): owner.acquire()
        closing = worker.submit("close")
        assert not future.done() and not closing.done() and not worker.physically_closed
        release.set()
        assert future.result(10).outcome == "complete"
        assert closing.result(10)
        worker._thread.join(5)
        assert worker.physically_closed and observed[0] != get_ident()
    finally:
        release.set()
        if not worker.physically_closed:
            assert worker.submit("close").result(10)
            worker._thread.join(5)


def test_restore_preflight_does_not_invoke_normal_startup_or_write_source(store, tmp_path, monkeypatch):
    source = _backup(store, tmp_path)
    before = _files(source)
    def forbidden(*_): raise AssertionError("normal startup must not run during backup validation")
    monkeypatch.setattr(NormalStore, "open", forbidden)
    assert backup.verify_backup(source).outcome == "complete"
    assert backup.restore_backup(source, tmp_path / "restored").outcome == "complete"
    assert _files(source) == before
    assert not list((source / "data" / "conversations").glob("conversations.sqlite3-*"))


def test_opening_backup_payload_as_normal_store_then_mutating_is_rejected(store, tmp_path):
    source = _backup(store, tmp_path)
    other = NormalStore(NormalTarget.prepare(source / "data"))
    try:
        other.open()
        _turn(other)
    finally:
        assert other.close()
    before = _files(source)
    assert backup.verify_backup(source).code == "backup_hash_mismatch"
    assert backup.restore_backup(source, tmp_path / "refused").code == "backup_hash_mismatch"
    assert _files(source) == before and not (tmp_path / "refused").exists()


def test_restore_marker_is_the_last_published_file(store, tmp_path, monkeypatch):
    source = _backup(store, tmp_path)
    destination = tmp_path / "restored"
    original, observed = backup._publish, []
    def publish(path, raw):
        assert path == destination / backup.MARKER and not path.exists()
        names = backup._data_files(destination, strict=True, require_marker=False)
        assert backup._validate_data(destination, names, marker_raw=raw) == store.target.store_id
        observed.append(path)
        original(path, raw)
    monkeypatch.setattr(backup, "_publish", publish)
    assert backup.restore_backup(source, destination).outcome == "complete"
    assert observed == [destination / backup.MARKER]


@pytest.mark.parametrize("after", [False, True])
def test_backup_publish_hook_failure_is_not_promoted_to_complete(store, tmp_path, after):
    def hook(stage, *_):
        if stage == ("backup_after_publish" if after else "backup_before_publish"):
            raise OSError("synthetic-private-hook-error")
    store.hook = hook
    destination = tmp_path / "failed"
    result = store.create_backup(destination)
    assert result.outcome == ("unknown" if after else "partial")
    assert (destination / "manifest.json").exists() is after
    assert "synthetic-private" not in repr(result)
    if after: assert backup.verify_backup(destination).outcome == "complete"


@pytest.mark.parametrize("where", ["source", "destination_parent", "payload_directory"])
def test_windows_junction_aliases_are_refused_without_touching_target(store, tmp_path, where):
    import _winapi
    source = _backup(store, tmp_path)
    destination = tmp_path / "refused"
    if where == "source":
        alias = tmp_path / "source-alias"
        _winapi.CreateJunction(str(source), str(alias))
        result = backup.restore_backup(alias, destination)
    elif where == "destination_parent":
        outside = tmp_path / "outside"
        outside.mkdir()
        alias = tmp_path / "destination-alias"
        _winapi.CreateJunction(str(outside), str(alias))
        result = backup.restore_backup(source, alias / "refused")
        assert not list(outside.iterdir())
    else:
        outside = tmp_path / "outside-profiles"
        outside.mkdir()
        _winapi.CreateJunction(str(outside), str(source / "data" / "characters"))
        result = backup.restore_backup(source, destination)
        assert not list(outside.iterdir())
    assert result.outcome == "rejected" and not destination.exists()


def test_legacy_win32_dot_alias_cannot_hide_live_destination_relationship(store, tmp_path):
    source = _backup(store, tmp_path)
    alias = Path(str(store.target.root) + ".") / "not-allowed"
    result = store.restore_backup(source, alias)
    assert result.outcome == "rejected"
    assert not (store.target.root / "not-allowed").exists()


@pytest.mark.parametrize("limit", ["file_count", "total_size", "manifest_size"])
def test_resource_limits_refuse_without_silently_truncating_content(store, tmp_path, monkeypatch, limit):
    if limit == "file_count": monkeypatch.setattr(backup, "MAX_FILES", 2)
    elif limit == "total_size": monkeypatch.setattr(backup, "MAX_TOTAL_BYTES", store.target.database.stat().st_size - 1)
    else: monkeypatch.setattr(backup, "MAX_MANIFEST_BYTES", 100)
    destination = tmp_path / "refused"
    result = store.create_backup(destination)
    assert result.outcome in ("rejected", "partial") and result.code == "backup_size_limit"
    assert not (destination / "manifest.json").exists()


def test_pending_usage_receipt_is_preserved_as_unknown_metadata_not_free_or_completed(store, tmp_path):
    ledger = UsageLedger(store.target.root / "usage")
    generation = identifier()
    assert ledger.begin(generation, "gpt-4.1-mini", source="synthetic")
    source = _backup(store, tmp_path)
    destination = tmp_path / "restored"
    assert backup.restore_backup(source, destination).outcome == "complete"
    raw = json.loads((destination / "usage" / (generation + ".json")).read_text())
    assert raw["state"] == "pending" and raw["usage"] is None and raw["estimated_usd"] is None
    record = UsageLedger(destination / "usage").records[0]
    assert record["state"] == "unknown" and record["outcome"] == "INTERRUPTED"
    assert record["usage"] is None and record["estimated_usd"] is None


@pytest.mark.parametrize("replacement", ["hardlink", "parent_junction", "root_junction"])
def test_sqlite_output_replacement_never_overwrites_existing_nonempty_database(store, tmp_path, monkeypatch, replacement):
    """Astra P1: inject at SQLite's output entry, after any Python path checks."""
    import _winapi
    destination = tmp_path / "backup"
    output = destination / "data" / backup.DATABASE
    outside = tmp_path / "existing-data"
    outside.mkdir()
    victim = outside / "conversations.sqlite3"
    raw_connect = sqlite3.connect
    connection = raw_connect(victim)
    connection.execute("CREATE TABLE sentinel(value TEXT)")
    connection.execute("INSERT INTO sentinel VALUES (?)", ("synthetic-existing-sentinel",))
    connection.commit()
    connection.close()
    before, source_before = victim.read_bytes(), store.target.database.read_bytes()
    owner_handle, injected = store.owner.handle, []
    database_names = [row[1] for row in store.connection.execute("PRAGMA database_list")]
    def replace_output():
        if injected:
            return
        injected.append(True)
        if replacement == "hardlink":
            if output.exists(): output.rename(output.with_name(".old-empty-output"))
            os.link(victim, output)
        elif replacement == "parent_junction":
            output.parent.rename(output.parent.with_name(".original-conversations"))
            _winapi.CreateJunction(str(outside), str(output.parent))
        else:
            existing_root = outside / "existing-root"
            (existing_root / "data" / "conversations").mkdir(parents=True)
            os.link(victim, existing_root / "data" / backup.DATABASE)
            destination.rename(destination.with_name(".original-backup"))
            _winapi.CreateJunction(str(existing_root), str(destination))
    def connect(filename, *args, **kwargs):
        if not kwargs.get("uri") and Path(filename) == output:
            replace_output()
        return raw_connect(filename, *args, **kwargs)
    # New byte-copy implementation: attack at the actual exclusive-create
    # boundary, after _safe() and after the input handle has opened. For the
    # former implementation this branch is inactive and connect() above is
    # the matching SQLite-write boundary (the recorded pre-fix failure).
    raw_copy, raw_open, copying_database = backup._copy, Path.open, []
    def copy(incoming, outgoing, expected):
        if outgoing == output:
            copying_database.append(True)
            try:
                return raw_copy(incoming, outgoing, expected)
            finally:
                copying_database.pop()
        return raw_copy(incoming, outgoing, expected)
    def open_file(path, mode="r", *args, **kwargs):
        if copying_database and path == output and mode == "xb":
            replace_output()
        return raw_open(path, mode, *args, **kwargs)
    monkeypatch.setattr(backup.sqlite3, "connect", connect)
    monkeypatch.setattr(backup, "_copy", copy)
    monkeypatch.setattr(Path, "open", open_file)
    store.connection.set_trace_callback(lambda statement: replace_output() if statement.lstrip().upper().startswith("VACUUM") else None)
    try:
        result = store.create_backup(destination)
    finally:
        store.connection.set_trace_callback(None)
    connection = raw_connect(victim.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")]
        rows = connection.execute("SELECT value FROM sentinel").fetchall() if "sentinel" in tables else []
    finally:
        connection.close()
    (tmp_path / "replacement-probe.json").write_text(json.dumps({
        "replacement": replacement, "injected": bool(injected), "outcome": result.outcome, "code": result.code,
        "victim_sha256_before": sha256(before).hexdigest(), "victim_sha256_after": sha256(victim.read_bytes()).hexdigest(),
        "sentinel_tables": tables, "sentinel_rows": rows,
        "source_sha256_before": sha256(source_before).hexdigest(),
        "source_sha256_after": sha256(store.target.database.read_bytes()).hexdigest(),
        "sqlite_version": sqlite3.sqlite_version}, indent=2), encoding="utf-8")
    assert injected and result.outcome in ("rejected", "partial")
    assert victim.read_bytes() == before
    assert tables == ["sentinel"] and rows == [("synthetic-existing-sentinel",)]
    assert store.target.database.read_bytes() == source_before
    assert store.owner.handle == owner_handle and not store.connection.in_transaction
    assert [row[1] for row in store.connection.execute("PRAGMA database_list")] == database_names
    assert not (destination / "manifest.json").exists()
    _turn(store)  # Rejecting an unsafe output must leave the existing owner usable.


def test_snapshot_retains_exact_database_bytes_schema_rows_and_memory_rowids(store, tmp_path):
    _turn(store)
    note_ids = []
    for number in range(3):
        result = store.save_memory("s1-akari", None, None, "", "合成の同時刻メモ" + str(number), True,
            conversation_id=store.snapshot().conversations[0].id)
        note_ids.append(result.note.id)
    store.connection.execute("UPDATE normal_memory_notes SET rowid=-rowid")
    for nid, rowid in zip(note_ids, (100, 3, 800)):
        store.connection.execute("UPDATE normal_memory_notes SET rowid=?,created_at_us=500,updated_at_us=500 WHERE note_id=?", (rowid, nid))
    before_order = store.list_memory("s1-akari").notes
    rowids = store.connection.execute("SELECT rowid,* FROM normal_memory_notes ORDER BY rowid").fetchall()
    before, owner = store.target.database.read_bytes(), store.owner.handle
    schemas = store.connection.execute("SELECT type,name,sql FROM sqlite_schema ORDER BY name").fetchall()
    database_names = store.connection.execute("PRAGMA database_list").fetchall()
    tables = [row[1] for row in schemas if row[0] == "table"]
    rows = {table: store.connection.execute('SELECT rowid,* FROM "' + table + '" ORDER BY rowid').fetchall() for table in tables}
    source = _backup(store, tmp_path)
    assert store.target.database.read_bytes() == before
    assert (source / "data" / backup.DATABASE).read_bytes() == before
    assert not store.connection.in_transaction and store.owner.handle == owner
    assert store.connection.execute("PRAGMA database_list").fetchall() == database_names
    destination = tmp_path / "restored"
    assert backup.restore_backup(source, destination).outcome == "complete"
    assert (destination / backup.DATABASE).read_bytes() == before
    readonly = sqlite3.connect((destination / backup.DATABASE).as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        assert readonly.execute("SELECT type,name,sql FROM sqlite_schema ORDER BY name").fetchall() == schemas
        assert readonly.execute("SELECT rowid,* FROM normal_memory_notes ORDER BY rowid").fetchall() == rowids
        assert {table: readonly.execute('SELECT rowid,* FROM "' + table + '" ORDER BY rowid').fetchall() for table in tables} == rows
    finally:
        readonly.close()
    reopened = NormalStore(NormalTarget.prepare(destination))
    try:
        reopened.open()
        assert reopened.list_memory("s1-akari").notes == before_order
    finally:
        assert reopened.close()
    _turn(store)


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_output_sidecar_injected_at_write_boundary_is_never_modified_or_deleted(store, tmp_path, monkeypatch, suffix):
    destination = tmp_path / "backup"
    output = destination / "data" / backup.DATABASE
    victim = tmp_path / "existing-sidecar"
    raw = b"synthetic-existing-sidecar-sentinel" * 100
    victim.write_bytes(raw)
    sidecar = Path(str(output) + suffix)
    original, injected = Path.open, []
    source_before, owner = store.target.database.read_bytes(), store.owner.handle
    databases = store.connection.execute("PRAGMA database_list").fetchall()
    def open_file(path, mode="r", *args, **kwargs):
        if path == output and mode == "xb" and not injected:
            injected.append(True)
            os.link(victim, sidecar)
        return original(path, mode, *args, **kwargs)
    monkeypatch.setattr(Path, "open", open_file)
    result = store.create_backup(destination)
    assert injected and result.outcome == "partial" and result.code == "backup_sidecar_present"
    assert victim.read_bytes() == raw and sidecar.read_bytes() == raw
    assert victim.stat().st_nlink == 2 and not (destination / "manifest.json").exists()
    assert store.target.database.read_bytes() == source_before and store.owner.handle == owner
    assert not store.connection.in_transaction and store.connection.execute("PRAGMA database_list").fetchall() == databases
    _turn(store)


def test_existing_empty_hardlinked_file_at_output_boundary_is_not_adopted(store, tmp_path, monkeypatch):
    destination = tmp_path / "backup"
    output = destination / "data" / backup.DATABASE
    victim = tmp_path / "existing-empty.sqlite3"
    victim.write_bytes(b"")
    original, injected = Path.open, []
    def open_file(path, mode="r", *args, **kwargs):
        if path == output and mode == "xb" and not injected:
            injected.append(True)
            os.link(victim, output)
        return original(path, mode, *args, **kwargs)
    monkeypatch.setattr(Path, "open", open_file)
    result = store.create_backup(destination)
    assert injected and result.outcome == "partial"
    assert victim.read_bytes() == b"" and output.read_bytes() == b""
    assert not (destination / "manifest.json").exists()


@pytest.mark.parametrize("stage", ["backup_before_snapshot", "backup_after_snapshot", "during_copy"])
def test_snapshot_exception_keeps_primary_connection_clean_and_usable(store, tmp_path, monkeypatch, stage):
    before, owner = store.target.database.read_bytes(), store.owner.handle
    databases = store.connection.execute("PRAGMA database_list").fetchall()
    def hook(where, *_):
        if where == stage: raise OSError("synthetic-snapshot-interruption")
    store.hook = hook
    destination = tmp_path / "failed"
    original_open = Path.open
    class InterruptedOutput:
        def __init__(self, output): self.output = output
        def __enter__(self): return self
        def __exit__(self, *args): return self.output.__exit__(*args)
        def __getattr__(self, name): return getattr(self.output, name)
        def write(self, raw):
            self.output.write(raw)
            raise OSError("synthetic-mid-copy-interruption")
    def open_file(path, mode="r", *args, **kwargs):
        file = original_open(path, mode, *args, **kwargs)
        if stage == "during_copy" and path == destination / "data" / backup.DATABASE and mode == "xb":
            return InterruptedOutput(file)
        return file
    monkeypatch.setattr(Path, "open", open_file)
    result = store.create_backup(destination)
    assert result.outcome == "partial" and not (destination / "manifest.json").exists()
    assert store.target.database.read_bytes() == before and store.owner.handle == owner
    assert not store.connection.in_transaction and store.connection.execute("PRAGMA database_list").fetchall() == databases
    store.hook = lambda *_: None
    _turn(store)
    _backup(store, tmp_path, "next-backup")


def test_sqlite_output_connections_are_never_opened_writable(store, tmp_path, monkeypatch):
    original, inspected = sqlite3.connect, []
    def connect(filename, *args, **kwargs):
        assert kwargs.get("uri") and "?mode=ro&immutable=1" in str(filename)
        inspected.append(filename)
        return original(filename, *args, **kwargs)
    monkeypatch.setattr(backup.sqlite3, "connect", connect)
    _backup(store, tmp_path)
    assert inspected


def test_writer_ignoring_owner_during_database_copy_cannot_publish_mixed_backup(store, tmp_path, monkeypatch):
    destination = tmp_path / "failed"
    output = destination / "data" / backup.DATABASE
    original, injected, owner = Path.open, [], store.owner.handle
    database_names = store.connection.execute("PRAGMA database_list").fetchall()
    note_id = identifier()
    def open_file(path, mode="r", *args, **kwargs):
        if path == output and mode == "xb" and not injected:
            injected.append(True)
            # Deliberately bypass ExclusiveOwner to emulate an unrelated writer.
            other = sqlite3.connect(store.target.database, isolation_level=None)
            try:
                other.execute("INSERT INTO normal_memory_notes VALUES (?,?,?,?,?,?,?,?)",
                              (note_id, "s1-akari", 1, "", "合成の外部更新", 1, 1, 1))
            finally:
                other.close()
        return original(path, mode, *args, **kwargs)
    monkeypatch.setattr(Path, "open", open_file)
    result = store.create_backup(destination)
    assert injected and result.outcome == "partial" and result.code == "backup_source_changed"
    assert not (destination / "manifest.json").exists()
    assert store.owner.handle == owner and not store.connection.in_transaction
    assert store.connection.execute("PRAGMA database_list").fetchall() == database_names
    assert store.list_memory("s1-akari").notes[0].id == note_id
    _turn(store)
