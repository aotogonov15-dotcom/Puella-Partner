"""Emergency files and isolated real-product restart / physical-close probes."""

import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

from app.services.emergency_files import EmergencyFiles, IdentityContextIncomplete, export_body, _native_path
from test_product_composition import product, select, wait_for


def entry(text="synthetic\r\n\u00a0\u2028\t本文"):
    return dict(key="editor:1", kind="editor", target=None, request=dict(revision=1),
                user=text, assistant=None, initial=None, terminal=None, state="UNSENT")


def probe(tmp_path, mode):
    result = subprocess.run([sys.executable, str(Path(__file__).with_name("emergency_recovery_probe.py")),
        mode, str(tmp_path)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)
    assert result.returncode == 0, (mode, result.returncode, result.stdout, result.stderr)
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("mode,expected", [("draft", "DRAFT"), ("failed", "PENDING"),
                                           ("unknown", "ALREADY_SAVED"), ("switch", "PENDING")])
def test_real_window_backup_process_death_and_restart(tmp_path, mode, expected):
    first = probe(tmp_path, mode)
    assert first["backup_verified"] and first["gui_ticks"] >= 3
    assert first["warning"] and first["copy_exact"] and first["export_exact"]
    second = probe(tmp_path, "restart")
    assert second["offered"] and second["identity_preserved"] and second["export_exact"]
    assert expected in second["comparisons"]
    assert second["db_unchanged"] and second["safe_quit"] and second["owner_thread_cleanup"]


@pytest.mark.parametrize("mode", ["backup_denied", "backup_full", "backup_close_race"])
def test_backup_failure_or_close_race_keeps_canonical_bodies(tmp_path, mode):
    out = probe(tmp_path, mode)
    assert out["gui_ticks"] >= 3 and out["copy_exact"] and out["export_exact"]
    assert out["body_retained"] and not out["quit_called"]
    if mode == "backup_close_race":
        assert out["backup_verified"] and out["serial_workers"]
    else:
        assert out["backup_failed"] and out["warning"]


def test_normal_close_waits_file_worker_and_qt_owner_cleanup(tmp_path):
    out = probe(tmp_path, "normal")
    assert out["safe_quit"], "ER_NORMAL_SAFE_QUIT"
    assert out["owner_thread_cleanup"], "ER_NORMAL_OWNER_THREAD_CLEANUP"
    assert out["empty_checkpoint"], "ER_NORMAL_EMPTY_CHECKPOINT"


def test_immutable_revision_integrity_and_no_overwrite(tmp_path):
    files = EmergencyFiles(tmp_path / "private")
    session = uuid4().hex
    a = files.publish(session, 1, [entry()])
    assert files.publish(session, 1, [entry()]) == a
    b = files.publish(session, 2, [entry("new synthetic")])
    assert files.read(a)["entries"] == [entry()]
    snapshots, issues = files.scan(uuid4().hex)
    assert not issues and snapshots[0][0] == b
    Path(_native_path(b)).write_bytes(Path(_native_path(b)).read_bytes()[:-1])
    snapshots, issues = files.scan(uuid4().hex)
    assert issues == 1 and snapshots[0][0] == a
    # Validation failure cannot turn a partial/latest record into success.
    with pytest.raises(IdentityContextIncomplete) as rejected:
        files.read(b)
    assert rejected.value.observation.issues == 1 and not rejected.value.observation.complete


def test_private_checkpoint_and_scan_support_windows_long_paths(tmp_path):
    root = tmp_path / ("long" * 30) / "private"
    Path(_native_path(root.parent)).mkdir(parents=True)
    files = EmergencyFiles(root)
    path = files.publish(uuid4().hex, 1, [entry()])
    assert len(str(path)) > 260
    assert files.read(path)["entries"] == [entry()]
    snapshots, issues = files.scan("0" * 32)
    assert not issues and len(snapshots) == 1 and snapshots[0][0] == path


def test_old_unknown_format_preserved(tmp_path):
    files = EmergencyFiles(tmp_path / "private")
    files.prepare()
    invalid = files.root / "old-v0.json"
    Path(_native_path(invalid)).write_bytes(b"synthetic-invalid-format")
    snapshots, issues = files.scan(uuid4().hex)
    assert not snapshots and issues == 1 and Path(_native_path(invalid)).exists()


@pytest.mark.skipif('PUELLA_NATIVE_TEST_ROOT' in os.environ,
                   reason='Real broad DACL observation is outside synthetic privacy; mocked DACL rejection is tested separately')
def test_broad_acl_preserved(tmp_path):
    broad = tmp_path / "broad"
    broad.mkdir()
    with pytest.raises(OSError):
        EmergencyFiles(broad).prepare()
    assert broad.exists()  # never change existing ACL to manufacture admission


def test_write_flush_publication_failure_and_quota_preserve_prior(tmp_path, monkeypatch):
    from app.services import emergency_files as module
    session = uuid4().hex
    files = EmergencyFiles(tmp_path / "private")
    prior = files.publish(session, 1, [entry()])
    def fail(event):
        if event == "after_flush":
            raise OSError("synthetic capacity failure")
    files.hook = fail
    with pytest.raises(OSError):
        files.publish(session, 2, [entry("new")])
    snapshots, issues = files.scan(uuid4().hex)
    assert snapshots[0][0] == prior and issues == 1
    monkeypatch.setattr(module, "MAX_TOTAL", 1)
    with pytest.raises(OSError):
        files.publish(session, 3, [entry("new")])
    assert files.read(prior)["entries"] == [entry()]
    snapshots, issues = files.scan(uuid4().hex)
    assert not snapshots and issues == 1 and Path(_native_path(prior)).exists()


@pytest.mark.parametrize("event", ["after_flush", "after_publish"])
def test_isolated_write_interruption_never_accepts_partial(tmp_path, event):
    code = """import os,sys
from pathlib import Path
from uuid import uuid4
from app.services.emergency_files import EmergencyFiles
def hook(event):
    if event == sys.argv[2]: os._exit(31)
f=EmergencyFiles(Path(sys.argv[1]),hook=hook)
f.publish(uuid4().hex,1,[])
"""
    root = tmp_path / "private"
    child = subprocess.run([sys.executable, "-c", code, str(root), event], timeout=10)
    assert child.returncode == 31
    files = EmergencyFiles(root)
    snapshots, issues = files.scan(uuid4().hex)
    assert not snapshots
    if event == "after_flush":
        assert issues == 1 and not list(root.glob("*.json"))
    else:
        assert issues == 0 and files.read(next(root.glob("*.json")))["entries"] == []


def test_two_processes_have_separate_immutable_sessions(tmp_path):
    code = """import sys
from pathlib import Path
from uuid import uuid4
from app.services.emergency_files import EmergencyFiles
e=dict(key='editor:1',kind='editor',target=None,request={'revision':1},user='synthetic',assistant=None,initial=None,terminal=None,state='UNSENT')
EmergencyFiles(Path(sys.argv[1])).publish(uuid4().hex,1,[e])
"""
    root = tmp_path / "private"
    children = [subprocess.Popen([sys.executable, "-c", code, str(root)]) for _ in range(2)]
    assert all(child.wait(10) == 0 for child in children)
    snapshots, issues = EmergencyFiles(root).scan(uuid4().hex)
    assert len(snapshots) == 2 and not issues


def test_export_preserves_original_bytes_and_refuses_overwrite(tmp_path):
    destination = tmp_path / "export.txt"
    text = entry()["user"]
    export_body(destination, text)
    assert destination.read_bytes() == text.encode("utf-8")
    with pytest.raises(FileExistsError):
        export_body(destination, "replacement")
    assert destination.read_bytes() == text.encode("utf-8")


@pytest.mark.parametrize("close_during", [False, True])
def test_export_callback_return_loss_retries_delivery_only(product, tmp_path, monkeypatch, close_during):
    from app.services import emergency_backup as module
    from app.services.unsaved_data_ux import BodySnapshot
    env = product()
    backup = env.p.emergency
    wait_for(lambda: backup.settled)
    writes, callbacks = [], []
    real = module.export_body
    def write(*args):
        writes.append(1)
        return real(*args)
    monkeypatch.setattr(module, "export_body", write)
    def receive(success, result):
        callbacks.append(success)
        if len(callbacks) == 1:
            raise RuntimeError("synthetic callback return loss")
    assert backup.export(tmp_path / "callback.txt", BodySnapshot((1,), "synthetic", "original"), receive)
    if close_during:
        env.close.request_close()
    wait_for(lambda: bool(callbacks))
    assert callbacks == [True] and not backup.settled and backup._notification is not None
    wait_for(lambda: backup.settled)
    assert callbacks == [True, True] and writes == [1]
    if close_during:
        wait_for(lambda: bool(env.quit_calls))
        assert env.quit_calls == [True] and env.root.qt_disposed and env.store.observe().physically_closed


def test_delayed_worker_old_snapshot_never_reports_new_body_saved(product, monkeypatch):
    from threading import Event
    from PySide6.QtTest import QTest
    env = product()
    select(env)
    backup = env.p.emergency
    wait_for(lambda: backup.settled)
    entered, release = Event(), Event()
    real = EmergencyFiles.publish
    def delayed(files, *args):
        path = real(files, *args)
        if not entered.is_set():
            entered.set()
            assert release.wait(6)
        return path
    monkeypatch.setattr(EmergencyFiles, "publish", delayed)
    try:
        env.window.message_input.setText("synthetic old")
        backup.capture(urgent=True)
        wait_for(entered.is_set)
        env.window.message_input.setText("synthetic latest")
        backup.capture(urgent=True)
        QTest.qWait(75)
        assert not backup.settled and backup.status != "saved"
        release.set()
        wait_for(lambda: backup.settled and backup.status == "saved")
        assert EmergencyFiles(backup._files_root).read(backup.last_file)["entries"][0]["user"] == "synthetic latest"
        snapshots, issues = EmergencyFiles(backup._files_root).scan("0" * 32)
        assert not issues and len(snapshots) == 1
        assert snapshots[0][1]["entries"][0]["user"] == "synthetic latest"
    finally:
        release.set()


def test_observation_failure_never_publishes_empty_success(product, monkeypatch):
    env = product()
    select(env)
    backup = env.p.emergency
    wait_for(lambda: backup.settled)
    env.window.message_input.setText("synthetic protected")
    backup.capture(urgent=True)
    wait_for(lambda: backup.settled and backup.status == "saved")
    prior, revision = backup.last_file, backup._revision
    def fail(): raise RuntimeError("synthetic observation failure")
    monkeypatch.setattr(env.p.core, "retained_bodies", fail)
    backup.capture(urgent=True)
    assert backup.status == "failed" and backup.last_file == prior and backup._revision == revision
    assert EmergencyFiles(backup._files_root).read(prior)["entries"][0]["user"] == "synthetic protected"


def test_exact_db_comparison_rejects_equal_text_other_turn_and_conflicts(product):
    from copy import deepcopy
    import sqlite3
    from app.services.emergency_files import reconcile
    from test_product_composition import send
    env = product()
    select(env)
    wait_for(lambda: env.p.emergency.recovery_ready)
    intent = send(env, "synthetic duplicate body")
    from test_emergency_recovery_handoff import wait_for_backup
    wait_for_backup(env, lambda: intent.receipt.accepted.execution is not None and intent.receipt.accepted.execution.retired)
    wait_for_backup(env, lambda: env.p.emergency.settled)
    database = env.store.storage_location
    with sqlite3.connect(database) as db:
        row = db.execute("SELECT turn_id,accepted_at_us,user_text,user_utf8_bytes,context_policy_version,persona_sha256,"
                         "terminal_op_id,status,terminal_at_us,reason_code,assistant_text,assistant_utf8_bytes,context_sha256 FROM turns").fetchone()
    initial = dict(expected_store_id=env.store.store_id, conversation_id="a"*32, character_id="test", **dict(zip(
        ("turn_id", "accepted_at_us", "user_text", "user_utf8_bytes", "context_policy_version", "persona_sha256"), row[:6])))
    terminal = dict(expected_store_id=env.store.store_id, conversation_id="a"*32, character_id="test", turn_id=row[0],
        **dict(zip(("terminal_op_id", "terminal_state", "terminal_at_us", "reason_code", "assistant_text", "assistant_utf8_bytes", "context_sha256"), row[6:])))
    ticket = intent.receipt.accepted.execution.ticket
    original = dict(key="turn:" + row[0], kind="turn", target=dict(store=env.store.store_id,character="test",conversation="a"*32),
        request=dict(session=ticket.orchestration_session_id, ticket=ticket.ticket_id, turn=row[0], request_id=None),
        user=row[2], assistant=row[10], initial=initial, terminal=terminal, state="UNKNOWN")
    assert reconcile(database, original) == "ALREADY_SAVED"
    for field in ("user_text", "persona_sha256", "accepted_at_us"):
        changed = deepcopy(original)
        changed["initial"][field] = {"user_text": "synthetic changed body", "persona_sha256": "f"*64, "accepted_at_us": 0}[field]
        if field == "user_text":
            changed["user"] = changed["initial"][field]
            changed["initial"]["user_utf8_bytes"] = len(changed["user"].encode())
        assert reconcile(database, changed) == "CONFLICT"
    changed = deepcopy(original)
    changed["terminal"]["terminal_op_id"] = "f"*32
    assert reconcile(database, changed) == "CONFLICT"
    changed = deepcopy(original)
    changed["initial"]["turn_id"] = changed["terminal"]["turn_id"] = "f"*32
    changed["request"]["turn"] = "f"*32
    changed["key"] = "turn:" + "f"*32
    changed["request"]["ticket"] = uuid4().hex  # absent Turn has its own ticket, never retarget an old one
    changed["terminal"]["terminal_op_id"] = uuid4().hex
    assert reconcile(database, changed) == "ABSENT"
    changed = deepcopy(original)
    changed["target"]["character"] = changed["initial"]["character_id"] = changed["terminal"]["character_id"] = "different"
    changed["initial"]["turn_id"] = changed["terminal"]["turn_id"] = changed["request"]["turn"] = "f"*32
    changed["key"] = "turn:" + "f"*32
    changed["request"]["ticket"] = uuid4().hex
    changed["terminal"]["terminal_op_id"] = uuid4().hex
    assert reconcile(database, changed) == "TARGET_MISMATCH"
    changed = deepcopy(original)
    changed["target"]["store"] = changed["initial"]["expected_store_id"] = changed["terminal"]["expected_store_id"] = "f"*32
    changed["request"]["session"] = changed["request"]["ticket"] = uuid4().hex
    assert reconcile(database, changed) == "UNAVAILABLE"
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM turns").fetchone() == (1,)
