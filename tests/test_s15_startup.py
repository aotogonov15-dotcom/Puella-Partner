"""Synthetic launcher state and real normal GUI restart behavior; no live IO."""
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys

import pytest
from PySide6.QtCore import QLockFile
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

from app.normal.launch import LaunchDialog, choose_target
from app.normal.startup import StartupPreferences, StartupStateError, remember_when_ready
from app.normal.storage import NormalTarget
from test_normal_window import gui, no_live_io
from test_s1_gui import wait


def state(tmp_path):
    return StartupPreferences(tmp_path / "launcher" / "startup.json")


def select_actions(monkeypatch, actions):
    pending = iter(actions)
    def execute(dialog):
        action = next(pending)
        if action is None:
            return QDialog.DialogCode.Rejected
        dialog.choose(action)
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(LaunchDialog, "exec", execute)


def test_recent_roundtrip_and_explicit_forget_preserve_data(gui, tmp_path):
    c, _ = gui()
    p = state(tmp_path)
    p.remember(c.storage.target)
    loaded = StartupPreferences(p.path)
    assert loaded.recent.root == str(c.storage.target.root)
    assert loaded.recent.store_id == c.storage.target.store_id
    assert set(json.loads(p.path.read_bytes())) == {"schema", "recent", "destination", "last"}
    before = c.storage.target.database.read_bytes()
    loaded.forget()
    assert StartupPreferences(p.path).recent is None
    assert c.storage.target.database.read_bytes() == before


@pytest.mark.parametrize("raw", [
    b"{", b'{"schema":"unknown","recent":null}',
    b'{"schema":"puella-startup-v1","recent":null,"api_enabled":true}',
    b'{"schema":"puella-startup-v1","recent":null,"recent":null}',
    json.dumps({"schema":"puella-startup-v1","recent":{"root":"relative","store_id":"a"*32}}).encode(),
    json.dumps({"schema":"puella-startup-v1","recent":{"root":"C:/synthetic","store_id":"invalid"}}).encode(),
])
def test_invalid_state_is_preserved_until_explicit_forget(gui, tmp_path, raw):
    c, _ = gui()
    p = state(tmp_path)
    p.path.parent.mkdir()
    p.path.write_bytes(raw)
    p = StartupPreferences(p.path)
    assert p.recent is None and p.warning
    with pytest.raises(StartupStateError):
        p.remember(c.storage.target)
    assert p.path.read_bytes() == raw
    p.forget()
    assert not StartupPreferences(p.path).warning


def test_concurrent_state_edit_and_qlock_are_not_overwritten(gui, tmp_path):
    c, _ = gui()
    first, stale = state(tmp_path), state(tmp_path)
    first.remember(c.storage.target)
    original = first.path.read_bytes()
    with pytest.raises(StartupStateError, match="startup_changed"):
        stale.forget()
    assert first.path.read_bytes() == original
    lock = QLockFile(str(first.path) + ".lock")
    lock.setStaleLockTime(0)
    assert lock.tryLock(0)
    try:
        with pytest.raises(StartupStateError, match="startup_busy"):
            first.remember(c.storage.target)
    finally:
        lock.unlock()
    assert first.path.read_bytes() == original


def test_publication_failure_preserves_previous_state(gui, tmp_path, monkeypatch):
    c, _ = gui()
    p = state(tmp_path)
    p.remember(c.storage.target)
    before = p.path.read_bytes()
    original = Path.replace
    def fail(path, destination):
        if destination == p.path:
            raise OSError("synthetic")
        return original(path, destination)
    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(StartupStateError, match="startup_save_unconfirmed"):
        p.forget()
    assert p.path.read_bytes() == before and p.recent is not None


def test_ready_remembers_only_once_and_failed_startup_preserves_previous(qapp, gui, tmp_path):
    from app.normal.controller import NormalController
    from app.normal.catalog import Catalog
    from app.normal.storage import normal_storage
    c, _ = gui()
    p = state(tmp_path)
    remember_when_ready(c, p)
    before = p.path.read_bytes()
    c.changed.emit()
    assert p.path.read_bytes() == before
    broken = NormalTarget.prepare(tmp_path / "broken", create=True)
    broken.database.parent.mkdir()
    broken.database.write_bytes(b"synthetic corrupt DB")
    catalog = Catalog(broken.root / "characters")
    owner = normal_storage(broken, catalog.characters)
    failed = NormalController(broken, catalog=catalog, storage=owner, close_timeout=.03)
    gui.controllers.append(failed)
    remember_when_ready(failed, p)
    wait(qapp, lambda: failed.state == "failed")
    assert p.path.read_bytes() == before


def test_success_is_not_recorded_until_storage_startup_completes(qapp, gui, tmp_path):
    from threading import Event
    from app.normal.controller import NormalController
    from app.normal.catalog import Catalog
    from app.normal.storage import normal_storage
    release = Event()
    gui.releases.append(release)
    target = NormalTarget.prepare(tmp_path / "delayed", create=True)
    catalog = Catalog(target.root / "characters")
    # Hold startup in catalog sync, before the first validated snapshot.
    def hook(stage, command, connection):
        if stage == "catalog_before_commit":
            release.wait(4)
    owner = normal_storage(target, catalog.characters, hook=hook)
    c = NormalController(target, catalog=catalog, storage=owner, close_timeout=.03)
    gui.controllers.append(c)
    p = state(tmp_path)
    remember_when_ready(c, p)
    assert c.state == "starting" and not p.path.exists()
    release.set()
    wait(qapp, lambda: c.state == "idle")
    assert p.recent.store_id == target.store_id


def test_optional_record_failure_does_not_disable_conversation(qapp, gui, tmp_path, monkeypatch):
    c, _ = gui()
    p = state(tmp_path)
    monkeypatch.setattr(p, "remember", lambda *_: (_ for _ in ()).throw(OSError("synthetic private detail")))
    remember_when_ready(c, p)
    assert c.can_send and "次回起動用" in c.notice
    assert "private" not in c.notice
    assert c.send("合成の継続")
    wait(qapp, lambda: c.state == "idle" and c.active is None)
    assert c.snapshot.turns[-1].status == "SUCCEEDED"


def test_dialog_requires_explicit_action_and_forget_confirmation(gui, tmp_path, monkeypatch):
    c, _ = gui()
    p = state(tmp_path)
    p.remember(c.storage.target)
    d = LaunchDialog(p)
    try:
        assert d.action is None and d.resume_button.isEnabled()
        assert d.recent_path.text() == str(c.storage.target.root)
        assert d.recent_path.isReadOnly()
        assert not d.resume_button.autoDefault()
        before = p.path.read_bytes()
        monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.No)
        d.forget_button.click()
        assert p.path.read_bytes() == before
        monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
        d.forget_button.click()
        assert not d.resume_button.isEnabled() and c.storage.target.database.is_file()
        d.open_button.click()
        assert d.action == "open" and d.result() == QDialog.DialogCode.Accepted
    finally:
        d.close()
        d.deleteLater()


def test_cancel_never_reads_or_creates_remembered_target(tmp_path, monkeypatch):
    p = state(tmp_path)
    missing = NormalTarget(tmp_path / "not-created", "a"*32)
    p.remember(missing)
    before = p.path.read_bytes()
    select_actions(monkeypatch, [None])
    monkeypatch.setattr(NormalTarget, "prepare", lambda *_a, **_k: pytest.fail("cancel touched target"))
    assert choose_target(preferences=p) is None
    assert p.path.read_bytes() == before and not missing.root.exists()


@pytest.mark.parametrize("kind", ["missing", "different-store"])
def test_resume_refuses_missing_or_replaced_target_without_fallback(gui, tmp_path, monkeypatch, kind):
    p = state(tmp_path)
    if kind == "missing":
        target = NormalTarget(tmp_path / "missing", "b"*32)
    else:
        c, _ = gui()
        target = replace(c.storage.target, store_id="b"*32)
    p.remember(target)
    before = p.path.read_bytes()
    warnings = []
    select_actions(monkeypatch, ["resume", None])
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: warnings.append(True))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: pytest.fail("no fallback"))
    assert choose_target(preferences=p) is None
    assert warnings == [True] and p.path.read_bytes() == before
    if kind == "missing":
        assert not target.root.exists()


def test_explicit_resume_and_other_selection_do_not_record_before_open(gui, tmp_path, monkeypatch):
    first, _ = gui()
    second, _ = gui()
    p = state(tmp_path)
    p.remember(first.storage.target)
    before = p.path.read_bytes()
    select_actions(monkeypatch, ["resume"])
    assert choose_target(preferences=p).store_id == first.storage.target.store_id
    select_actions(monkeypatch, ["open"])
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(second.storage.target.root))
    chosen = choose_target(preferences=p)
    assert chosen.store_id == second.storage.target.store_id
    assert p.path.read_bytes() == before
    remember_when_ready(second, p)
    assert p.recent.store_id == second.storage.target.store_id


def test_cancelled_picker_returns_to_launcher_without_changing_state(tmp_path, monkeypatch):
    p = state(tmp_path)
    select_actions(monkeypatch, ["open", "create", None])
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: "")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: ("", ""))
    assert choose_target(preferences=p) is None and not p.path.exists()


def test_gui_restarts_with_character_history_notes_settings_and_closed_access(qapp, gui, tmp_path):
    from app.normal.launch import choose_target
    c, w = gui(mode="http-offline")
    p = state(tmp_path)
    remember_when_ready(c, p)
    other = c.snapshot.conversations[-1]
    c.switch(other.id)
    wait(qapp, lambda: c.state == "idle" and c.snapshot.selected == other.id)
    assert c.apply_preferences(replace(c.preferences, max_session_requests=7,
        llm=replace(c.preferences.llm, max_output_tokens=77)))
    assert c.memory_save(other.character_id, title="合成の好み", body="桃が好き", enabled=True)
    wait(qapp, lambda: not c.memory_busy and c.state == "idle")
    w.editor.setPlainText("再開確認の合成入力")
    w.send_button.click()
    wait(qapp, lambda: c.state == "idle" and c.active is None and c.snapshot.turns)
    expected = c.snapshot.turns
    target = c.storage.target
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    restarted, view = gui(target=NormalTarget.prepare(target.root), mode="openai")
    assert restarted.snapshot.selected == other.id and restarted.snapshot.turns == expected
    assert restarted.preferences.max_session_requests == 7
    assert view.tokens_spin.value() == 77 and "再開確認の合成入力" in view.history.toPlainText()
    assert not restarted.api_enabled and not view.api_consent.isChecked()
    assert not restarted.audio.enabled
    assert restarted.memory_list(other.character_id)
    wait(qapp, lambda: not restarted.memory_busy)
    assert any(note.body == "桃が好き" for note in restarted.memory_notes)


def test_actual_entry_launcher_and_second_process_resume(tmp_path):
    import os
    root = Path(__file__).resolve().parents[1]
    probe = root / "tests" / "s15_startup_exec_probe.py"
    environment = {"SYSTEMROOT": "C:/Windows", "WINDIR": "C:/Windows",
        "PATH": "C:/Windows/System32", "TEMP": str(tmp_path), "TMP": str(tmp_path),
        "QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(root), "PYTHONIOENCODING": "utf-8"}
    for operation in ("create", "resume"):
        result = subprocess.run([sys.executable, "-B", str(probe), str(tmp_path), operation],
            cwd=root, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=25)
        assert result.returncode == 0, result.stdout + result.stderr
        assert '"normal_exit": true' in result.stdout

@pytest.mark.parametrize("position", ["same", "ancestor", "descendant"])
def test_launcher_rejects_startup_namespace_overlap_before_creation(tmp_path, monkeypatch, position):
    p = state(tmp_path)
    target = {"same": p.path, "ancestor": p.path.parent,
              "descendant": p.path / "chat"}[position]
    select_actions(monkeypatch, ["create", None])
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: warnings.append(True))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(target), ""))
    assert choose_target(preferences=p) is None
    assert warnings == [True] and not p.path.exists() and not target.exists()
    with pytest.raises(StartupStateError, match="startup_target_related"):
        p.remember(NormalTarget(target, "a"*32))
    assert not p.path.parent.exists()


@pytest.mark.parametrize("operation", ["open", "resume"])
def test_related_existing_target_never_reaches_prepare(tmp_path, monkeypatch, operation):
    from app.normal.startup import RecentTarget
    p = state(tmp_path)
    p.recent = RecentTarget(str(p.path.parent), "a"*32)
    select_actions(monkeypatch, [operation, None])
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(p.path.parent))
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: None)
    monkeypatch.setattr(NormalTarget, "prepare", lambda *_a, **_k: pytest.fail("related target prepared"))
    assert choose_target(preferences=p) is None and not p.path.exists()


def test_startup_restore_rejects_related_destination_before_worker(qapp, tmp_path):
    from app.normal.data_dialog import DataProtectionDialog
    p = state(tmp_path)
    d = DataProtectionDialog(destination_guard=p.check_target)
    try:
        assert not d.start("restore_backup", tmp_path / "unused-backup", p.path)
        assert not d.busy and d._worker is None and d._future is None
        assert d.last_result.outcome == "rejected"
        assert d.last_result.code == "backup_destination_related"
        assert not p.path.exists()
    finally:
        d.close()
        d.deleteLater()

@pytest.mark.parametrize("operation", ["create_backup", "restore_backup"])
def test_normal_gui_destination_keeps_startup_file_free_even_if_remember_failed(gui, tmp_path, operation):
    from app.normal.window import NormalWindow
    c, _ = gui()
    p = state(tmp_path)
    assert not p.path.exists()
    view = NormalWindow(c, data_destination_guard=p.check_target)
    gui.windows.append(view)
    assert view.open_data_protection()
    d = view._data_dialog
    paths = (tmp_path / "unused-backup", p.path) if operation == "restore_backup" else (p.path,)
    assert not d.start(operation, *paths)
    assert not d.busy and d.last_result.code == "backup_destination_related"
    assert not p.path.exists()
    d.close_button.click()

@pytest.mark.parametrize("position", ["same", "ancestor", "descendant"])
def test_extended_drive_alias_cannot_become_startup_namespace(tmp_path, position):
    import os
    if os.name != "nt":
        pytest.skip("Windows extended drive paths")
    p = state(tmp_path)
    selected = {"same": p.path, "ancestor": p.path.parent,
                "descendant": p.path / "chat"}[position]
    alias = "\\\\?\\" + str(selected)
    with pytest.raises(StartupStateError, match="startup_target_related"):
        p.check_target(alias)
    assert not p.path.parent.exists()


@pytest.mark.parametrize("reverse", [False, True])
def test_extended_unc_spelling_is_normalized_without_network(tmp_path, monkeypatch, reverse):
    import os
    if os.name != "nt":
        pytest.skip("Windows UNC spelling")
    p = state(tmp_path)
    ordinary = Path(r"\\synthetic.invalid\share\config\startup.json")
    extended = Path(r"\\?\UNC\synthetic.invalid\share\config\startup.json")
    p.path = extended if reverse else ordinary
    # Exercise the shared prefix normalization while forbidding all filesystem/
    # network access to the synthetic UNC host.
    monkeypatch.setattr(Path, "lstat", lambda *_: (_ for _ in ()).throw(FileNotFoundError()))
    monkeypatch.setattr(Path, "resolve", lambda self, **_kwargs: self)
    with pytest.raises(StartupStateError, match="startup_target_related"):
        p.check_target(ordinary if reverse else extended)

@pytest.mark.parametrize("variant", ["leaf-dot", "leaf-space", "parent-dot", "parent-space"])
def test_win32_trailing_alias_cannot_create_startup_directory(tmp_path, variant):
    import os
    if os.name != "nt":
        pytest.skip("Win32 trailing dot/space aliases")
    p = state(tmp_path)
    selected = (str(p.path) + ("." if variant == "leaf-dot" else " ")
        if variant.startswith("leaf-") else
        str(p.path.parent) + ("." if variant == "parent-dot" else " "))
    with pytest.raises(StartupStateError, match="startup_target_related"):
        p.check_target(selected)
    assert not p.path.parent.exists()

@pytest.mark.parametrize("position", ["same", "ancestor", "descendant"])
def test_fixed_startup_lock_path_is_reserved(tmp_path, position):
    p = state(tmp_path)
    lock = Path(str(p.path) + ".lock")
    selected = {"same": lock, "ancestor": lock.parent, "descendant": lock / "chat"}[position]
    with pytest.raises(StartupStateError, match="startup_target_related"):
        p.check_target(selected)
    assert not lock.exists()


def test_launcher_cannot_create_fixed_lock_directory(tmp_path, monkeypatch):
    p = state(tmp_path)
    lock = Path(str(p.path) + ".lock")
    select_actions(monkeypatch, ["create", None])
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: warnings.append(True))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a, **_k: (str(lock), ""))
    assert choose_target(preferences=p) is None
    assert warnings == [True] and not lock.exists()


@pytest.mark.parametrize("operation", ["create_backup", "restore_backup"])
def test_data_destinations_cannot_poison_startup_lock(gui, tmp_path, operation):
    from app.normal.window import NormalWindow
    c, _ = gui()
    p = state(tmp_path)
    lock = Path(str(p.path) + ".lock")
    view = NormalWindow(c, data_destination_guard=p.check_target)
    gui.windows.append(view)
    assert view.open_data_protection()
    d = view._data_dialog
    paths = (tmp_path / "unused-backup", lock) if operation == "restore_backup" else (lock,)
    assert not d.start(operation, *paths)
    assert not d.busy and d.last_result.code == "backup_destination_related"
    assert not lock.exists()
    d.close_button.click()

def test_unavailable_optional_location_allows_manual_target_without_state_io(gui, tmp_path, monkeypatch):
    import app.normal.startup as module
    from app.services.store_exclusive import OwnershipError
    c, _ = gui()
    path = tmp_path / "unavailable-config" / "startup.json"
    def unavailable(_path):
        raise OwnershipError("synthetic unsafe optional location")
    monkeypatch.setattr(module, "canonical_database_path", unavailable)
    original = Path.read_bytes
    def guard_read(selected):
        if selected == path:
            pytest.fail("unavailable optional location read")
        return original(selected)
    monkeypatch.setattr(Path, "read_bytes", guard_read)
    p = StartupPreferences(path)
    assert not p.available and p.warning == "startup_location_unavailable" and p.recent is None
    with pytest.raises(StartupStateError, match="startup_location_unavailable"):
        p.remember(c.storage.target)
    with pytest.raises(StartupStateError, match="startup_location_unavailable"):
        p.forget()
    d = LaunchDialog(p)
    try:
        assert not d.resume_button.isEnabled() and not d.forget_button.isEnabled()
        assert "手動選択" in d.message.text()
    finally:
        d.close()
        d.deleteLater()
    select_actions(monkeypatch, ["open"])
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(c.storage.target.root))
    chosen = choose_target(preferences=p)
    assert chosen.store_id == c.storage.target.store_id and not path.parent.exists()
