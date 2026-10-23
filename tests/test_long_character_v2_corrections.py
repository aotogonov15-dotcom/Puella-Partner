"""F1/F2/F3 regression probes. Synthetic roots, Fake clocks and providers only."""
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import sqlite3
from threading import Event, Thread, get_ident
from uuid import uuid4

import pytest

from app.models.model_capacity import CAPACITY, CapacityClock, CapacityReason as R, CapacityRejected, admit_content
from app.services.conversation_store import ConversationStore, StoragePhase
from app.services.emergency_files import EmergencyFiles, WindowsPrivacy
from app.services.schema_maintenance import read_chain
from test_long_character_v2 import NOW, make_v1, upgrade
from test_persistent_startup import startup_product, wait_for


def draft():
    return dict(key="editor:1", kind="editor", target=None, request=dict(revision=1),
                user="synthetic unresolved draft", assistant=None, initial=None,
                terminal=None, state="UNSENT")


def publish_draft(app):
    return EmergencyFiles(ConversationStore(app_root=app).emergency_location).publish(uuid4().hex, 1, [draft()])


@pytest.mark.parametrize("state", ["unresolved", "incomplete", "draft"])
def test_product_admission_rejects_cached_recovery_and_draft(tmp_path, startup_product, state):
    app, database, request = make_v1(tmp_path)
    source = publish_draft(app) if state == "unresolved" else None
    before = database.read_bytes()
    ui = startup_product(directory=app.parent)
    wait_for(lambda: ui.p.emergency.settled and not ui.s._jobs)
    if state == "incomplete":
        ui.p.emergency.identity_observation = replace(ui.p.emergency.identity_observation, complete=False)
    elif state == "draft":
        ui.window.message_input.setText("synthetic unsent editor")
    with pytest.raises(RuntimeError):
        ui.root.request_schema_upgrade(request)
    assert database.read_bytes() == before and ui.p._maintenance is None
    assert not ui.s.sending_ready and ui.p.store.phase is StoragePhase.UPGRADE_REQUIRED
    if source is not None:
        assert source.exists()
    # Explicitly clear only this test's unsent editor so normal AppClose can run.
    if state == "draft":
        ui.window.message_input.clear()


@pytest.mark.parametrize("point", ["after_scan", "binding_reentry", "before_sql", "before_commit"])
def test_latest_inventory_blocks_even_when_gui_scan_was_clear(tmp_path, startup_product, monkeypatch, point):
    app, database, request = make_v1(tmp_path)
    before = database.read_bytes()
    ui = startup_product(directory=app.parent)
    wait_for(lambda: ui.p.emergency.settled and not ui.s._jobs)
    assert ui.p.emergency.recovery_ready
    copies = []
    if point == "after_scan":
        copies.append(publish_draft(app))
    elif point == "binding_reentry":
        clear = ui.p.binding.clear
        def reenter(**kwargs):
            result = clear(**kwargs)
            with pytest.raises(RuntimeError, match="reentered"):
                ui.root.request_schema_upgrade(request)
            copies.append(publish_draft(app))
            return result
        monkeypatch.setattr(ui.p.binding, "clear", reenter)
    else:
        def hook(event):
            if event == "maintenance_" + point:
                # Same-thread injected publication bypasses ordinary peer
                # ordering; the last inventory still must reject it.
                copies.append(publish_draft(app))
        # Publication here would wait on a different Store-thread mutex. Use
        # the current file worker for the fault, exactly before the next check.
        original = ui.p.emergency.maintenance_file_session
        armed = [False]
        def arm(event):
            if event == "maintenance_" + point:
                armed[0] = True
        ui.p.store._hook = arm
        @contextmanager
        def injecting_session():
            with original() as dispatch:
                def call(operation):
                    if armed[0] and operation.__name__ in ("inventory_check", "recovery_check"):
                        armed[0] = False
                        def inject():
                            hook("maintenance_" + point)
                            return operation()
                        return dispatch(inject)
                    return dispatch(operation)
                yield call
        monkeypatch.setattr(ui.p.emergency, "maintenance_file_session", injecting_session)
    pending = ui.root.request_schema_upgrade(request)
    wait_for(lambda: pending["done"])
    assert not pending["future"].result().ready and copies
    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
    assert database.read_bytes() == before
    assert all(path.exists() for path in copies)
    assert not ui.s.sending_ready
    monkeypatch.undo()


def test_v1_resolved_draft_waits_for_separate_explicit_upgrade(tmp_path, startup_product):
    app, database, request = make_v1(tmp_path)
    source = publish_draft(app)
    original = source.read_bytes()
    ui = startup_product(directory=app.parent)
    wait_for(lambda: ui.p.emergency.settled and not ui.s._jobs)
    assert ui.p.emergency.abandon_recovery(confirmed=True)
    wait_for(lambda: ui.p.emergency.settled and ui.p.emergency.recovery_ready)
    assert ui.p.store.phase is StoragePhase.UPGRADE_REQUIRED and not ui.s.sending_ready
    assert source.read_bytes() == original
    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
    pending = ui.root.request_schema_upgrade(request)
    wait_for(lambda: pending["done"])
    assert pending["future"].result().ready and ui.p.store.phase is StoragePhase.READY
    assert source.read_bytes() == original


@pytest.mark.parametrize("artifact", ["unknown", "other_id", "backup_identity", "backup_checksum", "primary_content", "permissions", "plan"])
def test_retention_rechecks_without_any_delete(tmp_path, monkeypatch, artifact):
    app, database, request = make_v1(tmp_path)
    backup = Path(request.backup)
    saved, deletion_attempts, injected = [], [], []
    unlink, check = Path.unlink, WindowsPrivacy.check
    def tracked_unlink(path, *args, **kwargs):
        if path == backup:
            deletion_attempts.append(True)
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", tracked_unlink)
    def checked(privacy, path, *args, **kwargs):
        if artifact == "permissions" and injected and Path(path) == backup:
            raise OSError("synthetic permission mismatch")
        return check(privacy, path, *args, **kwargs)
    monkeypatch.setattr(WindowsPrivacy, "check", checked)
    def file_call(operation):
        if operation.__name__ == "register_retention":
            saved.append(backup.read_bytes())
            injected.append(True)
            if artifact == "unknown":
                (backup.parent / "unknown-evidence.txt").write_bytes(b"synthetic")
            elif artifact == "other_id":
                (backup.parent.parent / ("a" * 32)).mkdir()
            elif artifact == "backup_identity":
                backup.rename(app.parent / "displaced-test-backup.sqlite3")
                backup.write_bytes(saved[0])
            elif artifact == "backup_checksum":
                with backup.open("r+b") as out:
                    out.write(b"wrong")
            elif artifact == "primary_content":
                with sqlite3.connect(database) as db:
                    db.execute("UPDATE conversations SET title='synthetic changed target'")
            elif artifact == "plan":
                from app.services.schema_maintenance import _publish
                evidence = dict(read_chain(backup.parent)[-1]["evidence"], cleanup_plan="unapproved")
                with pytest.raises(ValueError):
                    _publish(backup.parent, request, "VERIFIED_CLEANUP_PENDING", evidence)
        return operation()
    store = ConversationStore(app_root=app)
    result = store.start_maintenance(request, file_call=file_call).result(10)
    store.close()
    assert store.observe().physically_closed and injected
    assert not result.ready and not deletion_attempts and backup.exists()
    if artifact != "backup_checksum":
        assert backup.read_bytes() == saved[0]
    if artifact not in ("unknown", "other_id", "permissions", "plan"):
        try:
            assert read_chain(backup.parent)[-1]["phase"] == "MAINTENANCE_BLOCKED"
        except OSError:
            # The root-bounded synthetic privacy boundary also detects file
            # replacement. It may refuse even the BLOCKED publication/readback.
            # That is an unknown publication, never permission to reopen READY.
            assert artifact == "backup_identity"
            reopened = ConversationStore(app_root=app)
            try:
                assert not reopened.start().result(10).ready
                assert not reopened.observe().write_admission_open
            finally:
                reopened.close()
            assert reopened.observe().physically_closed
            assert backup.read_bytes() == saved[0] and not deletion_attempts


def test_product_cleanup_unknown_artifact_never_starts_delete(tmp_path, startup_product, monkeypatch):
    app, database, request = make_v1(tmp_path)
    ui = startup_product(directory=app.parent)
    wait_for(lambda: ui.p.emergency.settled and not ui.s._jobs)
    backup = Path(request.backup)
    original_session, unlink = ui.p.emergency.maintenance_file_session, Path.unlink
    saved, attempts = [], []
    def tracked(path, *args, **kwargs):
        if path == backup:
            attempts.append(True)
        return unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", tracked)
    @contextmanager
    def injecting_session():
        with original_session() as dispatch:
            def call(operation):
                if operation.__name__ == "register_retention":
                    def inject():
                        saved.append(backup.read_bytes())
                        (backup.parent / "unknown-evidence.txt").write_bytes(b"synthetic")
                        return operation()
                    return dispatch(inject)
                return dispatch(operation)
            yield call
    monkeypatch.setattr(ui.p.emergency, "maintenance_file_session", injecting_session)
    pending = ui.root.request_schema_upgrade(request)
    wait_for(lambda: pending["done"])
    assert not pending["future"].result().ready and not ui.s.sending_ready
    assert saved and not attempts and backup.read_bytes() == saved[0]
    import json
    assert all(json.loads(p.read_bytes())["phase"] != "COMPLETE" for p in backup.parent.glob("*.json"))


@pytest.mark.parametrize("artifact", ["PENDING", "unknown_recovery", "hot_journal"])
def test_maintenance_rejects_pending_unknown_and_journal_without_backup(tmp_path, artifact):
    app, database, request = make_v1(tmp_path, pending=artifact == "PENDING")
    if artifact == "unknown_recovery":
        files = EmergencyFiles(ConversationStore(app_root=app).emergency_location)
        files.prepare()
        (files.root / "unknown.partial").write_bytes(b"synthetic")
    elif artifact == "hot_journal":
        database.with_name(database.name + "-journal").write_bytes(b"synthetic")
    before = database.read_bytes()
    assert not upgrade(app, request).ready
    assert database.read_bytes() == before and not Path(request.backup).exists()


def test_product_file_worker_holds_common_mutex_through_sql_and_return_loss(tmp_path, startup_product, monkeypatch):
    app, database, request = make_v1(tmp_path)
    ui = startup_product(directory=app.parent)
    wait_for(lambda: ui.p.emergency.settled and not ui.s._jobs)
    entered, published, release, retry_after_settlement = Event(), Event(), Event(), Event()
    threads, peers, peer_errors = [], [], []
    def peer():
        entered.set()
        try:
            with EmergencyFiles(ui.p.emergency._files_root).locked():
                published.set()
                return
        except OSError as error:
            if str(error) != "emergency mutex busy":
                peer_errors.append(type(error).__name__)
                return
        # file_mutex has a bounded 2-second wait. A long valid migration may
        # outlast it. Only a proven busy refusal permits a new peer observation,
        # explicitly after the original file worker has physically settled.
        if not retry_after_settlement.wait(5):
            peer_errors.append("peer settlement handoff missing")
            return
        try:
            with EmergencyFiles(ui.p.emergency._files_root).locked():
                published.set()
        except OSError as error:
            peer_errors.append(type(error).__name__)
    def hook(event):
        threads.append((event, get_ident()))
        if event == "maintenance_before_sql":
            worker = Thread(target=peer)
            peers.append(worker)
            worker.start()
            assert entered.wait(1)
            assert not published.wait(.05)
            assert release.wait(5)
    ui.p.store._hook = hook
    original = ui.p.emergency.maintenance_file_session
    file_threads = []
    notifications = []
    put = ui.p.emergency._maintenance_files.put
    def lose_notification(item):
        operation, future = item
        publish = future.set_result
        def lost(value):
            publish(value)
            notifications.append(True)
            raise OSError("synthetic notification return loss")
        future.set_result = lost
        put(item)
    monkeypatch.setattr(ui.p.emergency._maintenance_files, "put", lose_notification)
    @contextmanager
    def observed_session():
        with original() as dispatch:
            def call(operation):
                def observed():
                    file_threads.append(get_ident())
                    return operation()
                return dispatch(observed)
            yield call
    monkeypatch.setattr(ui.p.emergency, "maintenance_file_session", observed_session)
    pending = ui.root.request_schema_upgrade(request)
    wait_for(entered.is_set)
    assert not pending["done"] and not ui.p.emergency.settled and not published.is_set()
    release.set()
    wait_for(lambda: pending["done"])
    wait_for(lambda: ui.p.emergency.settled)
    retry_after_settlement.set()
    for peer_thread in peers:
        peer_thread.join(3)
        assert not peer_thread.is_alive()
    assert not peer_errors and published.is_set() and pending["future"].result().ready
    assert file_threads and len(set(file_threads)) == 1
    assert {tid for _, tid in threads}.isdisjoint(file_threads)
    assert get_ident() not in file_threads
    wait_for(lambda: ui.p.emergency.settled)
    assert notifications == [True]


@pytest.mark.parametrize("which", ["wall", "steady"])
def test_small_rollback_since_last_observation_latches_until_valid_reconfirm(which):
    values = [NOW, 100.0]
    clock = CapacityClock(lambda: values[0], lambda: values[1])
    values[:] = [NOW + 100, 200.0]
    assert admit_content("p", "u", clock=clock) is CAPACITY
    values[which == "steady"] -= 1
    with pytest.raises(CapacityRejected) as error:
        clock.validate()
    assert error.value.reason is R.CLOCK
    values[:] = [NOW + 101, 201.0]
    with pytest.raises(CapacityRejected):
        clock.validate()
    for invalid in (replace(CAPACITY, revision="wrong"), replace(CAPACITY, context_window=1), replace(CAPACITY, expires_at="2100-01-01T00:00:00Z")):
        with pytest.raises(CapacityRejected):
            clock.reconfirm(invalid)
        with pytest.raises(CapacityRejected):
            clock.validate()
    with pytest.raises(CapacityRejected):
        clock.reconfirm(model="other")
    clock.reconfirm()
    assert admit_content("p", "u", clock=clock) is CAPACITY


def test_exact_expiry_rollback_correction_reconfirm_and_restart():
    from datetime import datetime
    expiry = datetime.fromisoformat(CAPACITY.expires_at.replace("Z", "+00:00")).timestamp()
    values = [expiry - 1, 0.0]
    clock = CapacityClock(lambda: values[0], lambda: values[1])
    clock.validate()
    values[:] = [expiry, 1.0]
    with pytest.raises(CapacityRejected) as error:
        clock.validate()
    assert error.value.reason is R.EXPIRED
    values[:] = [expiry - 1, 2.0]
    with pytest.raises(CapacityRejected):
        clock.validate()
    values[:] = [expiry + 1, 3.0]
    for operation in (clock.validate, clock.reconfirm,
                      CapacityClock(lambda: values[0], lambda: values[1]).validate):
        with pytest.raises(CapacityRejected):
            operation()
    # OS UTC correction alone cannot release either latch. Explicit recheck
    # validates the original revision and validity interval again.
    values[:] = [expiry - 1, 4.0]
    with pytest.raises(CapacityRejected):
        clock.validate()
    clock.reconfirm()
    assert admit_content("p", "u", clock=clock) is CAPACITY


def test_first_expiry_observed_by_failed_reconfirm_cannot_be_erased():
    from datetime import datetime
    expiry = datetime.fromisoformat(CAPACITY.expires_at.replace("Z", "+00:00")).timestamp()
    values = [expiry - 100, 0.0]
    clock = CapacityClock(lambda: values[0], lambda: values[1])
    values[:] = [expiry, 100.0]
    with pytest.raises(CapacityRejected) as error:
        clock.reconfirm()
    assert error.value.reason is R.EXPIRED
    values[:] = [expiry - 1, 101.0]
    with pytest.raises(CapacityRejected):
        clock.validate()
    clock.reconfirm()
    assert admit_content("p", "u", clock=clock) is CAPACITY


def test_clock_read_failure_latches_and_normal_forward_observations_work():
    values = [NOW, 0.0]
    broken = [False]
    def wall():
        if broken[0]:
            raise OSError("synthetic clock unavailable")
        return values[0]
    clock = CapacityClock(wall, lambda: values[1])
    for offset in range(10):
        values[:] = [NOW + offset, float(offset)]
        clock.validate()
    broken[0] = True
    with pytest.raises(CapacityRejected) as error:
        clock.validate()
    assert error.value.reason is R.CLOCK
    broken[0] = False
    with pytest.raises(CapacityRejected):
        clock.validate()
    clock.reconfirm()
    assert admit_content("p", "u", clock=clock) is CAPACITY
