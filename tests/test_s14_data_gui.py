"""S14 ordinary GUI/owner lifecycle over isolated synthetic files only."""
from pathlib import Path
from threading import Event
from dataclasses import replace
import json
import sqlite3

import pytest
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

from app.normal.backup import BackupResult
from app.normal.data_dialog import DataProtectionDialog
from app.normal.storage import NormalTarget
from app.s1.model import InitialWrite, TerminalWrite
from test_normal_window import gui, no_live_io
from test_s1_gui import wait


def run_dialog(qapp, c, w, operation, *paths):
    assert w.open_data_protection()
    dialog = w._data_dialog
    assert dialog.start(operation, *paths)
    wait(qapp, lambda: not c.protection_busy)
    assert dialog.last_result is not None
    return dialog


def test_normal_gui_saved_data_roundtrip_and_restart(qapp, gui, tmp_path):
    c, w = gui(mode="http-offline")
    cid = next(x.character_id for x in c.snapshot.conversations if x.id == c.snapshot.selected)
    profile = c.catalog.get(cid)
    profile = replace(profile, display_name="合成の保護対象")
    assert c.save_character(profile)
    wait(qapp, c.idle_boundary)
    assert c.memory_save(cid, title="合成メモ", body="合成の大切な約束は7月7日。", enabled=True)
    wait(qapp, c.idle_boundary)
    w.editor.setPlainText("合成の保存済み会話")
    w.send_button.click()
    wait(qapp, lambda: c.idle_boundary() and c.snapshot.turns and not c._jobs)
    saved = c.snapshot.turns[-1]
    assert saved.status == "SUCCEEDED" and len(c.usage_ledger.records) == 1
    w.editor.setPlainText("未送信の入力は元の画面に保持")
    backup = tmp_path / "manual-backup"
    d = run_dialog(qapp, c, w, "create_backup", backup)
    assert d.last_result.outcome == "complete"
    assert d.result_path.text() == str(backup)
    assert w.editor.toPlainText() == "未送信の入力は元の画面に保持"
    assert not c.api_enabled
    d.close_button.click()
    restored = tmp_path / "restored-copy"
    d = run_dialog(qapp, c, w, "restore_backup", backup, restored)
    assert d.last_result.outcome == "complete"
    assert d.current_path.text() == str(c.storage.target.root)
    assert d.result_path_label.text() == "新しい復元先"
    assert d.result_path.text() == str(restored)
    assert all(s in d.next_step.text() for s in (
        "再起動", "別の保存先を開く", "前回の会話を再開", "起動先が「ホーム」以外", "起動先設定"))
    assert d.current_path.cursorPosition() == len(d.current_path.text())
    assert d.result_path.cursorPosition() == len(d.result_path.text())
    assert d.copy_restored_button.isEnabled() and not d.open_button.isEnabled()
    assert c.storage.target.root != restored
    d.close_button.click()
    c2, w2 = gui(target=NormalTarget.prepare(restored))
    assert c2.catalog.get(cid).display_name == "合成の保護対象"
    assert c2.snapshot.turns[-1] == saved
    assert c2.memory_list(cid)
    wait(qapp, c2.idle_boundary)
    assert [n.body for n in c2.memory_notes] == ["合成の大切な約束は7月7日。"]
    assert len(c2.usage_ledger.records) == 1
    assert not c2.api_enabled and not c2.audio.enabled
    assert c.storage.target.root != c2.storage.target.root


def test_busy_backup_blocks_mutation_and_close_waits_for_same_owner(qapp, gui, tmp_path, monkeypatch):
    c, w = gui()
    begun, release = Event(), Event()
    gui.releases.append(release)
    original = type(c.storage._store).create_backup
    def delayed(store, path):
        begun.set()
        assert release.wait(5)
        return original(store, path)
    monkeypatch.setattr(type(c.storage._store), "create_backup", delayed)
    d = run_start(w, tmp_path / "delayed")
    wait(qapp, begun.is_set)
    assert c.state == "data_protection" and c.protection_busy
    assert not c.can_send and not c.idle_boundary()
    assert not d.restore_button.isEnabled() and not d.close_button.isEnabled()
    assert not c.send("送信しない合成入力")
    other = next(x.id for x in c.snapshot.conversations if x.id != c.snapshot.selected)
    assert not c.switch(other)
    assert not c.apply_preferences(c.preferences)
    assert not c.memory_save(c.memory_character_id, body="書き込まない")
    assert not d.request_close()
    c.begin_close()
    wait(qapp, lambda: c.shutdown_unconfirmed)
    assert not c.storage.physically_closed and c.state != "closed"
    release.set()
    wait(qapp, lambda: c.state == "closed", timeout=6)
    assert c.storage.physically_closed and not c.protection_busy
    assert d.last_result.outcome == "complete"


def run_start(w, path):
    assert w.open_data_protection()
    d = w._data_dialog
    assert d.start("create_backup", path)
    return d


def test_saved_result_uncertainty_is_not_success(qapp, gui, tmp_path, monkeypatch):
    c, w = gui()
    def failed(store, path):
        raise RuntimeError("private failure must not reach UI")
    monkeypatch.setattr(type(c.storage._store), "create_backup", failed)
    d = run_dialog(qapp, c, w, "create_backup", tmp_path / "unknown")
    assert d.last_result.outcome == "unknown"
    assert "未確認" in c.notice and "確認できません" in d.status.text()
    assert not d.result_path.text() and "private" not in d.status.text()
    assert c.idle_boundary() and not c.api_enabled


def test_generation_and_dirty_profile_reject_backup(qapp, gui, tmp_path):
    c, w = gui()
    w.character_name.setText("未保存の合成変更")
    assert w._character_dirty
    assert not w.open_data_protection()
    w._character_dirty = False



def test_standalone_restore_validates_then_opens_only_new_target(qapp, gui, tmp_path):
    c, w = gui()
    backup = tmp_path / "backup"
    d = run_dialog(qapp, c, w, "create_backup", backup)
    assert d.last_result.outcome == "complete"
    d.close_button.click()
    restored = tmp_path / "standalone"
    start = DataProtectionDialog()
    try:
        assert start.start("restore_backup", backup, restored)
        assert not start.request_close()
        wait(qapp, lambda: not start.busy)
        assert start.last_result.outcome == "complete" and start.open_button.isEnabled()
        assert not start.open_button.autoDefault()
        assert start.result_path_label.text() == "新しい復元先"
        assert "復元した保存先を開く" in start.next_step.text()
        assert NormalTarget.prepare(restored)
        assert not c.api_enabled
    finally:
        if not start.busy:
            start.reject()
            start.deleteLater()


def test_file_picker_paths_use_ordinary_gui_actions(qapp, gui, tmp_path, monkeypatch):
    c, w = gui()
    assert w.open_data_protection()
    d = w._data_dialog
    backup = tmp_path / "picked-backup"
    destination_picks = iter([backup, tmp_path / "picked-restore"])
    picker_calls = []
    def choose_destination(_parent, title, suggested_path, _filter, **options):
        picker_calls.append((title, suggested_path, options))
        return str(next(destination_picks)), ""
    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose_destination)
    d.backup_button.click()
    wait(qapp, lambda: not c.protection_busy)
    assert d.last_result.outcome == "complete"
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(backup))
    d.verify_button.click()
    wait(qapp, lambda: not c.protection_busy)
    assert d.last_result.code == "backup_verified"
    d.restore_button.click()
    wait(qapp, lambda: not c.protection_busy)
    assert d.last_result.code == "restore_complete"
    assert all("ファイル名" in title and "拡張子不要" in title for title, _, _ in picker_calls)
    assert picker_calls[1][1] == str(backup.parent / "復元した会話")
    assert picker_calls[1][2]["options"] == QFileDialog.DontConfirmOverwrite
    copied_paths = []
    monkeypatch.setattr(d.result_path, "copy", lambda: copied_paths.append(d.result_path.selectedText()))
    d.copy_restored_button.click()
    assert copied_paths == [str(tmp_path / "picked-restore")]


def test_existing_destination_is_preserved_in_gui(qapp, gui, tmp_path):
    c, w = gui()
    existing = tmp_path / "existing"
    existing.mkdir()
    sentinel = existing / "do-not-change.txt"
    sentinel.write_text("合成の既存データ", encoding="utf-8")
    d = run_dialog(qapp, c, w, "create_backup", existing)
    assert d.last_result.outcome == "rejected" and not d.result_path.text()
    assert sentinel.read_text(encoding="utf-8") == "合成の既存データ"


def test_titlebar_close_releases_dialog_reference(qapp, gui):
    c, w = gui()
    assert w.open_data_protection()
    d = w._data_dialog
    d.close()
    wait(qapp, lambda: w._data_dialog is None)
    assert w.open_data_protection()
    w._data_dialog.close_button.click()


def test_startup_restore_chooses_verified_new_target(qapp, gui, tmp_path, monkeypatch):
    from app.normal.launch import choose_target
    c, w = gui()
    backup = tmp_path / "launcher-backup"
    d = run_dialog(qapp, c, w, "create_backup", backup)
    assert d.last_result.outcome == "complete"
    d.close_button.click()
    destination = tmp_path / "launcher-restored"
    from app.normal.launch import LaunchDialog
    def choose_restore(box):
        box.action = "restore"
        return QDialog.DialogCode.Accepted
    def restore_exec(dialog):
        assert dialog.start("restore_backup", backup, destination)
        wait(qapp, lambda: not dialog.busy)
        assert dialog.last_result.outcome == "complete"
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(LaunchDialog, "exec", choose_restore)
    monkeypatch.setattr(DataProtectionDialog, "exec", restore_exec)
    target = choose_target()
    assert target.root == destination and c.storage.target.root != destination


def test_startup_worker_start_failure_does_not_leave_busy_dialog(qapp, monkeypatch, tmp_path):
    import app.normal.data_dialog as module
    def unavailable(worker):
        raise RuntimeError("synthetic thread capacity failure")
    monkeypatch.setattr(module.Thread, "start", unavailable)
    d = DataProtectionDialog()
    try:
        assert not d.start("restore_backup", tmp_path / "source", tmp_path / "destination")
        assert not d.busy and d.close_button.isEnabled()
        assert d.last_result.outcome == "rejected" and not d.open_button.isEnabled()
    finally:
        d.reject()
        d.deleteLater()


@pytest.mark.parametrize("phase", ["initial", "terminal", "memory"])
def test_real_inflight_save_does_not_admit_data_protection(qapp, gui, tmp_path, phase):
    entered, release = Event(), Event()
    gui.releases.append(release)
    def hook(stage, command, connection):
        target = ((phase == "initial" and stage == "before_commit" and isinstance(command, InitialWrite))
            or (phase == "terminal" and stage == "before_commit" and isinstance(command, TerminalWrite))
            or (phase == "memory" and stage == "memory_before_commit"))
        if target:
            entered.set()
            assert release.wait(5)
    c, w = gui(hook=hook)
    if phase == "memory":
        cid = next(x.character_id for x in c.snapshot.conversations if x.id == c.snapshot.selected)
        assert c.memory_save(cid, body="合成の保存中メモ")
    else:
        w.editor.setPlainText("合成の保存待機")
        w.send_button.click()
    wait(qapp, entered.is_set)
    assert not c.can_protect_data
    assert not w.open_data_protection()
    assert not c.protect_data("create_backup", tmp_path / "not-admitted")
    assert not (tmp_path / "not-admitted").exists()
    release.set()
    wait(qapp, c.idle_boundary, timeout=6)
    assert c.can_protect_data


def test_partial_output_path_is_shown_without_claiming_valid_restore(qapp, gui, tmp_path, monkeypatch):
    c, w = gui()
    path = tmp_path / "partial-output"
    monkeypatch.setattr(type(c.storage._store), "create_backup",
        lambda store, destination: BackupResult("partial", "backup_failed", Path(destination)))
    d = run_dialog(qapp, c, w, "create_backup", path)
    assert d.last_result.outcome == "partial" and d.result_path.text() == str(path)
    assert "完了していません" in d.status.text()
    assert not d.open_button.isEnabled() and not d.copy_restored_button.isEnabled()
