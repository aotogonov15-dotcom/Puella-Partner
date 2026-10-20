"""案Bの保管・受付境界。全書込みは新規synthetic fixtureだけ。"""
from dataclasses import asdict, replace
import errno
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event, Thread
from time import perf_counter

import pytest

from app.services import schema_maintenance as m
from app.services.conversation_store import ConversationStore
from test_long_character_v2 import CID, TID, make_v1, upgrade
from test_persistent_startup import startup_product, wait_for


def open_store(app):
    store = ConversationStore(app_root=app)
    result = store.start().result(10)
    return store, result


def change_artifact(request, change):
    backup = Path(request.backup)
    if change == "backup_missing":
        backup.rename(backup.parents[4] / "external-backup.sqlite3")
    elif change == "directory_missing":
        backup.parent.parent.rename(backup.parents[4] / "external-maintenance")
    elif change == "manifest_missing":
        sorted(backup.parent.glob("*.json"))[-1].rename(backup.parents[4] / "external-manifest.json")
    elif change == "replacement":
        data = backup.read_bytes()
        backup.rename(backup.parents[4] / "external-original.sqlite3")
        backup.write_bytes(data)
    elif change == "checksum":
        with backup.open("r+b") as out:
            out.seek(100)
            out.write(b"external synthetic change")
    elif change == "unknown":
        (backup.parent / "external-unknown").write_bytes(b"synthetic")
    elif change == "partial":
        (backup.parent / "00000006.partial").write_bytes(b"synthetic")
    elif change == "manifest_checksum":
        path = sorted(backup.parent.glob("*.json"))[-1]
        record = json.loads(path.read_bytes())
        record["checksum"] = "0" * 64
        path.write_bytes(m.encode(record))
    elif change == "foreign_migration":
        with sqlite3.connect(request.database) as db:
            db.execute("UPDATE schema_migrations SET maintenance_id=? WHERE version=2", ("f" * 32,))
    else:
        raise AssertionError(change)


CHANGES = ["backup_missing", "directory_missing", "manifest_missing", "replacement", "checksum",
           "unknown", "partial", "manifest_checksum", "foreign_migration"]


@pytest.mark.parametrize("change", CHANGES)
def test_startup_requires_db_to_retention_and_retention_to_db(tmp_path, change):
    app, database, request = make_v1(tmp_path)
    assert upgrade(app, request).ready
    with sqlite3.connect(database) as db:
        original = db.execute("SELECT rowid,* FROM turns").fetchall()
    change_artifact(request, change)
    store, result = open_store(app)
    store.close()
    assert not result.ready and store.observe().physically_closed
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT rowid,* FROM turns").fetchall() == original


@pytest.mark.parametrize("change", CHANGES[:-1])
def test_explicit_check_latches_new_admission_without_revoking_db(tmp_path, change):
    app, database, request = make_v1(tmp_path)
    assert upgrade(app, request).ready
    store, result = open_store(app)
    try:
        assert result.ready and store.verify_retention()
        change_artifact(request, change)
        assert not store.verify_retention() and not store.retention_healthy
        assert not store.observe().write_admission_open
        with store.conversation_binding_guard(request.store_id, store.owner_session_id) as allowed:
            assert not allowed
        assert not store.verify_retention()  # no automatic unlatch/fallback
        assert "backup" in store.retention_message
    finally:
        store.close()


@pytest.mark.parametrize("point", ["before_retention_publication", "verified_retained", "after_existing_verification"])
@pytest.mark.parametrize("change", ["unknown", "replacement", "checksum"])
def test_external_pid_at_publication_and_startup_boundaries(tmp_path, monkeypatch, point, change):
    app, database, request = make_v1(tmp_path)
    backup = Path(request.backup)
    destroyed, injected = [], []
    unlink, rename = Path.unlink, Path.rename
    def no_delete(path, *args, **kwargs):
        if path == backup:
            destroyed.append("unlink")
        return unlink(path, *args, **kwargs)
    def no_rename(path, *args, **kwargs):
        if path == backup:
            destroyed.append("rename")
        return rename(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", no_delete)
    monkeypatch.setattr(Path, "rename", no_rename)
    code = r"""
from pathlib import Path
import sys
p, change = Path(sys.argv[1]), sys.argv[2]
if change == 'unknown': (p.parent / 'external-unknown').write_bytes(b'synthetic')
elif change == 'replacement':
    data=p.read_bytes();p.rename(p.parents[4] / 'external-original.sqlite3');p.write_bytes(data)
else:
    with p.open('r+b') as out: out.seek(100);out.write(b'external synthetic change')
"""
    def hook(event):
        if event == ("maintenance_" + point if point != "after_existing_verification" else point) and not injected:
            child = subprocess.run([sys.executable, "-B", "-c", code, str(backup), change], capture_output=True, timeout=15)
            assert child.returncode == 0, child.stderr
            injected.append(True)
    if point == "after_existing_verification":
        assert upgrade(app, request).ready
        store = ConversationStore(app_root=app, _test_hook=hook)
        result = store.start().result(10)
        store.close()
    else:
        result = upgrade(app, request, hook)
    assert injected and not result.ready and not destroyed and backup.exists()
    assert all(json.loads(path.read_bytes())["phase"] != "COMPLETE" for path in backup.parent.glob("*.json"))
    if change == "checksum":
        assert b"external synthetic change" in backup.read_bytes()


@pytest.mark.parametrize("change", ["unknown", "replacement", "checksum"])
def test_no_destroy_at_former_last_stat_race(tmp_path, monkeypatch, change):
    app, database, request = make_v1(tmp_path)
    backup, injected, deleted = Path(request.backup), [], []
    identity, unlink = m._identity, Path.unlink
    code = r"""
from pathlib import Path
import sys
p,change=Path(sys.argv[1]),sys.argv[2]
if change == 'unknown': (p.parent/'unknown').write_bytes(b'synthetic')
elif change == 'replacement':
    data=p.read_bytes();p.rename(p.parents[4]/'external-original.sqlite3');p.write_bytes(data)
else:
    with p.open('r+b') as out: out.seek(100);out.write(b'external synthetic change')
"""
    def inject(path):
        result = identity(path)
        if Path(path) == backup and sys._getframe(1).f_code.co_name == "register_retention" and not injected:
            child = subprocess.run([sys.executable,"-B","-c",code,str(backup),change],capture_output=True,timeout=10)
            assert child.returncode == 0,child.stderr
            injected.append(True)
        return result
    def tracked(path,*args,**kwargs):
        if path == backup: deleted.append(True)
        return unlink(path,*args,**kwargs)
    monkeypatch.setattr(m, "_identity", inject)
    monkeypatch.setattr(Path,"unlink",tracked)
    assert not upgrade(app, request).ready and injected and backup.exists() and not deleted


@pytest.mark.parametrize("point", ["before", "after", "readback"])
def test_retention_publication_return_loss_reuses_exact_record(tmp_path, monkeypatch, point):
    app, database, request = make_v1(tmp_path)
    original, injected = m._publish, []
    def publish(root, req, phase, evidence, **kwargs):
        if phase == "VERIFIED_RETAINED" and not injected:
            injected.append(True)
            if point == "before":
                raise OSError(errno.ENOSPC, "synthetic capacity")
            value = original(root, req, phase, evidence, **kwargs)
            raise OSError("synthetic publication/readback return loss")
        return original(root, req, phase, evidence, **kwargs)
    monkeypatch.setattr(m, "_publish", publish)
    assert not upgrade(app, request).ready and injected
    backup = Path(request.backup)
    before = (backup.stat().st_ino, backup.read_bytes())
    monkeypatch.undo()
    calls = []
    assert upgrade(app, request, calls.append).ready
    assert "maintenance_before_sql" not in calls
    assert (backup.stat().st_ino, backup.read_bytes()) == before
    records = m.read_chain(backup.parent)
    assert len([r for r in records if r["phase"] == "VERIFIED_RETAINED"]) == 1
    assert records[-1]["request"] == asdict(request)


def test_historical_complete_is_not_retrospectively_certified(tmp_path):
    app, database, request = make_v1(tmp_path)
    def pause(event):
        if event == "maintenance_verified_cleanup_pending":
            raise OSError("synthetic pause")
    assert not upgrade(app, request, pause).ready
    backup = Path(request.backup)
    evidence = dict(m.read_chain(backup.parent)[-1]["evidence"], cleanup_absent=True)
    backup.rename(app.parent / "external-old-cleanup.sqlite3")
    m._publish(backup.parent, request, "COMPLETE", evidence)
    calls = []
    assert not upgrade(app, request, calls.append).ready
    assert "maintenance_before_sql" not in calls
    store, result = open_store(app)
    store.close()
    assert not result.ready


def test_accepted_turn_terminal_commits_after_retention_fault(tmp_path):
    from app.services.turn_persistence import TurnPersistenceOwner
    from test_turn_persistence import drive
    app, database, request = make_v1(tmp_path)
    assert upgrade(app, request).ready
    store, result = open_store(app)
    core, owner = TurnPersistenceOwner(store), object()
    try:
        ticket = core.prepare(conversation_id=CID, character_id="test", user_text="synthetic new", instructions="synthetic", request_owner=owner)
        drive(core, lambda: core.snapshot_for(ticket, owner) is not None)
        assert core.record_provider_entry(ticket, owner)
        change_artifact(request, "checksum")
        assert not store.verify_retention()
        core.complete_final(ticket, owner, "synthetic final", complete=True, exact_live=True)
        drive(core, lambda: not core.observe().unresolved_logical_tickets)
        with sqlite3.connect(database) as db:
            assert db.execute("SELECT status,assistant_text FROM turns WHERE turn_seq=2").fetchone() == ("SUCCEEDED", "synthetic final")
    finally:
        store.close()
    store, result = open_store(app)
    store.close()
    assert not result.ready


@pytest.mark.parametrize("boundary", ["send", "binding", "rescan"])
def test_product_rejects_at_send_rebinding_and_explicit_check(tmp_path, startup_product, boundary):
    app, database, request = make_v1(tmp_path)
    assert upgrade(app, request).ready
    ui = startup_product(directory=app.parent)
    wait_for(lambda: ui.p.emergency.settled and not ui.s._jobs)
    if boundary == "send":
        from app.services.user_settings import ConversationRef
        ui.s.open_saved(ConversationRef(request.store_id, "test", CID))
        wait_for(lambda: ui.s.sending_ready)
    change_artifact(request, "checksum")
    if boundary == "send":
        # Exact GUI send path uses the file worker's fresh certificate.
        ui.window.message_input.setText("synthetic send")
        ui.window.send_current_message()
        wait_for(lambda: ui.p.emergency.settled)
        ui.window.message_input.clear()
    elif boundary == "binding":
        sub = ui.p.store.read_conversation(CID)
        sub.future.result(10)
    else:
        ui.p.emergency.rescan()
        wait_for(lambda: ui.p.emergency.settled)
    assert not ui.p.store.retention_healthy and not ui.s.sending_ready
    assert not ui.provider.calls


def test_hardlink_and_sharing_violation_are_not_healthy(tmp_path):
    app, database, request = make_v1(tmp_path)
    assert upgrade(app, request).ready
    backup = Path(request.backup)
    try:
        os.link(backup, app.parent / "external-alias.sqlite3")
    except OSError as exc:
        pytest.skip(f"hardlink unavailable: {type(exc).__name__} / {getattr(exc, 'winerror', None)}")
    store, result = open_store(app)
    store.close()
    assert not result.ready and backup.exists()


def test_permission_and_capacity_failure_preserve_registered_backup(tmp_path, monkeypatch):
    from app.services.emergency_files import WindowsPrivacy
    app, database, request = make_v1(tmp_path)
    assert upgrade(app, request).ready
    backup, check = Path(request.backup), WindowsPrivacy.check
    original = backup.read_bytes()
    def denied(privacy, path, **kwargs):
        if Path(path) == backup:
            raise PermissionError("synthetic denied")
        return check(privacy, path, **kwargs)
    monkeypatch.setattr(WindowsPrivacy, "check", denied)
    store, result = open_store(app)
    store.close()
    assert not result.ready and backup.read_bytes() == original


def test_retention_validation_cost_does_not_repeat_all_cell_proof(tmp_path, monkeypatch, startup_product):
    app, database, request = make_v1(tmp_path)
    with sqlite3.connect(database) as db:
        for i in range(200):
            cid = f"{i+1000:032x}"
            db.execute("INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (cid,"test","synthetic","LIVE",1,1,3,1,2,None,None,None))
            db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (f"{i+2000:032x}",cid,1,"SUCCEEDED","a"*12000,12000,"b"*12000,12000,1,2,f"{i+3000:032x}",None,"recent-pairs-v1","d"*64,None))
        digest = m.data_digest(db)
    request = replace(request, source_digest=digest)
    started = perf_counter()
    assert upgrade(app, request).ready
    migration = perf_counter() - started
    store, result = open_store(app)
    assert result.ready
    monkeypatch.setattr(m, "data_digest", lambda *a, **k: pytest.fail("migration proof repeated during admission"))
    times = []
    try:
        for _ in range(5):
            started = perf_counter()
            assert store.verify_retention()
            times.append((perf_counter() - started) * 1000)
        print(json.dumps(dict(backup_bytes=Path(request.backup).stat().st_size, migration_seconds=migration, verification_ms=times)))
    finally:
        store.close()

    from PySide6.QtCore import QTimer
    ui = startup_product(directory=app.parent)
    wait_for(lambda: ui.p.emergency.settled and not ui.s._jobs)
    beats, previous = [], [perf_counter()]
    timer = QTimer()
    timer.setInterval(2)
    def beat():
        now = perf_counter()
        beats.append((now-previous[0])*1000)
        previous[0] = now
    timer.timeout.connect(beat)
    timer.start()
    started = perf_counter()
    ui.p.emergency.rescan()
    wait_for(lambda: ui.p.emergency.settled)
    timer.stop()
    assert ui.p.store.retention_healthy and len(beats) > 1
    print(json.dumps(dict(ui_scan_ms=(perf_counter()-started)*1000, heartbeat_count=len(beats), heartbeat_max_ms=max(beats))))


def test_backup_open_sharing_violation_blocks_without_mutation(tmp_path):
    import ctypes
    from ctypes import wintypes as w
    from app.services.emergency_files import _native_path
    app, database, request = make_v1(tmp_path)
    assert upgrade(app, request).ready
    backup = Path(request.backup)
    original = backup.read_bytes()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [w.LPCWSTR,w.DWORD,w.DWORD,w.LPVOID,w.DWORD,w.DWORD,w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    handle = kernel.CreateFileW(_native_path(backup), 0x80000000, 0, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        pytest.skip(f"exclusive test handle unavailable: WinError {ctypes.get_last_error()}")
    kernel.CloseHandle.argtypes = [w.HANDLE]
    try:
        store, result = open_store(app)
        store.close()
        assert not result.ready
    finally:
        kernel.CloseHandle(handle)
    assert backup.read_bytes() == original


def test_junction_rejected_when_platform_allows_creation(tmp_path):
    app, database, request = make_v1(tmp_path)
    assert upgrade(app, request).ready
    backup = Path(request.backup)
    original = backup.parent
    displaced = app.parent / "external-directory"
    original.rename(displaced)
    child = subprocess.run(["cmd", "/c", "mklink", "/J", str(original), str(displaced)], capture_output=True)
    if child.returncode:
        pytest.skip(f"junction creation unavailable: exit {child.returncode}")
    store, result = open_store(app)
    store.close()
    assert not result.ready and (displaced / "backup.sqlite3").exists()


def test_real_qt_upgrade_main_sub_fake_50k_and_distinct_pid_continuation(tmp_path):
    app, database, request = make_v1(tmp_path)
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", ("8"*32,"test","synthetic sub","LIVE",1,1,3,1,2,None,None,None))
        db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("7"*32,"8"*32,1,"SUCCEEDED","synthetic old sub",17,"synthetic old response",22,1,2,"6"*32,None,"recent-pairs-v1","d"*64,None))
        original = db.execute("SELECT rowid,* FROM turns ORDER BY turn_id").fetchall()
        request = replace(request, source_digest=m.data_digest(db))
    (app.parent / "request.json").write_bytes(m.encode(asdict(request)))
    facts = []
    for mode in ("upgrade", "resume"):
        child = subprocess.run([sys.executable,"-X","utf8",str(Path(__file__).with_name("retained_backup_exec_probe.py")),mode,str(app.parent)],capture_output=True,text=True,timeout=45)
        (app.parent / (mode + "-stdout.log")).write_text(child.stdout,encoding="utf-8")
        (app.parent / (mode + "-stderr.log")).write_text(child.stderr,encoding="utf-8")
        assert child.returncode == 0,(child.stdout,child.stderr)
        facts.append(json.loads(child.stdout.strip().splitlines()[-1]))
    assert facts[0]["pid"] != facts[1]["pid"]
    assert facts[0]["turns"] == 4 and facts[1]["turns"] == 5
    assert facts[0]["backup_identity"] == facts[1]["backup_identity"]
    assert facts[0]["backup_sha256"] == facts[1]["backup_sha256"]
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT rowid,* FROM turns WHERE turn_id IN (?,?) ORDER BY turn_id",(TID.value,"7"*32)).fetchall() == original
    print(json.dumps(facts))


@pytest.mark.parametrize("finish", ["final", "stop", "close"])
def test_retention_fault_keeps_exact_live_request_and_physical_close(tmp_path, startup_product, finish):
    from app.services.user_settings import ConversationRef
    from test_product_composition import Provider
    entered, release = Event(), Event()
    provider = Provider()
    def wait(snapshot, *, on_delta, is_cancelled):
        provider.calls.append(snapshot)
        entered.set()
        assert release.wait(15)
        return provider.result
    provider.stream_snapshot_with_metrics = wait
    app, database, request = make_v1(tmp_path)
    assert upgrade(app, request).ready
    ui = startup_product(directory=app.parent, provider=provider)
    ui.s.open_saved(ConversationRef(request.store_id,"test",CID))
    wait_for(lambda: ui.s.sending_ready)
    try:
        ui.window.message_input.setText("synthetic accepted request")
        ui.window.send_current_message()
        wait_for(entered.is_set)
        active = ui.p.binding.selection
        change_artifact(request,"checksum")
        ui.p.emergency.rescan()
        wait_for(lambda: not ui.p.store.retention_healthy)
        assert ui.p.binding.selection is active and not ui.s.sending_ready
        if finish == "stop":
            ui.window.chat_panel.stop_button.click()
        elif finish == "close":
            ui.close.request_close()
        release.set()
        wait_for(lambda: not ui.p.core.observe().unresolved_logical_tickets)
        with sqlite3.connect(database) as db:
            status = db.execute("SELECT status FROM turns WHERE turn_seq=2").fetchone()[0]
            assert status == ("SUCCEEDED" if finish == "final" else "CANCELLED" if finish == "stop" else "INTERRUPTED")
        assert len(provider.calls) == 1
        if finish == "close":
            wait_for(lambda: ui.root.qt_disposed)
    finally:
        release.set()


def test_retention_readback_failure_never_repeats_sql(tmp_path, monkeypatch):
    app, database, request = make_v1(tmp_path)
    read_bytes, hit = Path.read_bytes, []
    final = Path(request.backup).parent / "00000005.json"
    def unreadable(path):
        if path == final and path.exists():
            hit.append(True)
            raise OSError("synthetic publication readback unavailable")
        return read_bytes(path)
    monkeypatch.setattr(Path,"read_bytes",unreadable)
    assert not upgrade(app,request).ready and hit
    monkeypatch.undo()
    calls = []
    assert upgrade(app,request,calls.append).ready
    assert "maintenance_before_sql" not in calls


def test_registered_backup_has_no_destructive_app_operations(tmp_path, monkeypatch):
    app, database, request = make_v1(tmp_path)
    backup, armed, destroyed = Path(request.backup), [], []
    original_open, original_unlink, original_rename, original_replace = Path.open, Path.unlink, Path.rename, Path.replace
    def guard(operation, original):
        def checked(path, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if path == backup and armed and (operation != "open" or any(c in mode for c in "wa+")):
                destroyed.append(operation)
                raise AssertionError("destructive operation on registered backup")
            return original(path, *args, **kwargs)
        return checked
    for name, original in [("open",original_open),("unlink",original_unlink),("rename",original_rename),("replace",original_replace)]:
        monkeypatch.setattr(Path,name,guard(name,original))
    def hook(event):
        if event == "maintenance_backup_ready":
            armed.append(True)
    assert upgrade(app,request,hook).ready
    before = backup.read_bytes()
    assert upgrade(app,request).ready
    store, result = open_store(app)
    assert result.ready and store.verify_retention()
    store.close()
    assert not destroyed and backup.read_bytes() == before


@pytest.mark.parametrize("loss", ["reply_after", "completion_before"])
def test_reply_return_loss_and_pending_appclose_recover_all_workers(tmp_path, startup_product, monkeypatch, loss):
    from concurrent.futures import Future
    from app.services import emergency_backup as e
    from PySide6.QtCore import QTimer
    app, database, request = make_v1(tmp_path)
    ui = startup_product(directory=app.parent)
    wait_for(lambda: ui.p.emergency.settled and not ui.s._jobs)
    created, lost = [], []
    class Loss(Future):
        def __init__(self):
            super().__init__()
            self.ordinal = len(created)+1
            created.append(self)
        def set_result(self,value):
            if self.ordinal == 2 and loss == "completion_before":
                lost.append(True)
                raise OSError("synthetic lost completion notification")
            super().set_result(value)
            if self.ordinal == 3 and loss == "reply_after":
                lost.append(True)
                raise OSError("synthetic reply return loss")
    monkeypatch.setattr(e,"Future",Loss)
    reached, release, sql = Event(), Event(), []
    def hook(event):
        if event == "maintenance_before_sql":
            sql.append(event)
        if event == "maintenance_before_commit":
            reached.set()
            assert release.wait(10)
    ui.p.store._hook = hook
    pending = ui.root.request_schema_upgrade(request)
    wait_for(reached.is_set)
    ui.close.request_close()
    QTimer.singleShot(30,release.set)
    wait_for(lambda: ui.root.qt_disposed)
    assert lost == [True] and len(sql) == 1 and Path(request.backup).exists()
    assert ui.p.emergency.settled and ui.p.settings_physically_closed
    assert all(owner.observe().physically_closed for owner in ui.p.core.storage_owners())
    assert all(job.physically_returned for job in ui.p.shutdown._jobs.values())
