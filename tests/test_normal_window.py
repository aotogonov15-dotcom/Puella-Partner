"""Actual normal Qt controls over synthetic HTTP, character files and SQLite."""
from dataclasses import replace
from threading import Event
import os
import socket

import pytest
from PySide6.QtWidgets import QMessageBox

from app.llm.http_offline import SyntheticBackend
from app.normal.catalog import Catalog
from app.normal.controller import NormalController, _SyntheticRegistry
from app.normal.runtime import Runtime
from app.normal.storage import NormalTarget, normal_storage
from app.normal.window import NormalWindow
from app.s1.model import TerminalWrite
from test_s1_gui import wait


@pytest.fixture(autouse=True)
def no_live_io(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("real network prohibited")
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    original_get, original_item = os._Environ.get, os._Environ.__getitem__
    forbidden = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                 "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE"}
    def check(key):
        if key.upper().startswith("OPENAI_") or key.upper() in forbidden:
            raise AssertionError("credential environment lookup prohibited")
    def guarded_get(self, key, default=None):
        check(key)
        return original_get(self, key, default)
    def guarded_item(self, key):
        check(key)
        return original_item(self, key)
    monkeypatch.setattr(os._Environ, "get", guarded_get)
    monkeypatch.setattr(os._Environ, "__getitem__", guarded_item)


@pytest.fixture
def gui(qapp, tmp_path):
    controllers, windows, releases, faults = [], [], [], []
    def make(*, mode="fake", target=None, hook=None, backend_factory=None, runtime=None):
        target = target or NormalTarget.prepare(tmp_path / ("normal-" + str(len(controllers))), create=True)
        catalog = Catalog(target.root / "characters")
        owner = normal_storage(target, catalog.characters, hook=hook)
        controller = NormalController(target, mode=mode, catalog=catalog, storage=owner,
            backend_factory=backend_factory, runtime=runtime, close_timeout=.03)
        controllers.append(controller)
        wait(qapp, lambda: controller.state == "idle" and controller._pending is None)
        window = NormalWindow(controller)
        windows.append(window)
        return controller, window
    make.controllers, make.windows, make.releases, make.faults = controllers, windows, releases, faults
    yield make
    for release in releases:
        release.set()
    for fault in faults:
        fault[0] = False
    for controller in controllers:
        if controller.storage._store:
            controller.storage._store.hook = lambda *_: None
        for job in list(controller._jobs.values()):
            if job.worker is not None:
                job.worker.stop()
                job.worker.retry_cleanup()
        if controller.state != "closed":
            controller.begin_close()
            if controller.state in ("unsaved", "pending") and controller._pending is None:
                controller.retry()
            wait(qapp, lambda: controller.state == "closed", timeout=6)
    for window in windows:
        window._character_dirty = False
        window.close()
        window.deleteLater()


@pytest.mark.parametrize("mode", ["fake", "http-offline"])
def test_normal_gui_sends_selected_character_and_keeps_cost_sources_distinct(qapp, gui, mode):
    c, window = gui(mode=mode)
    window.editor.setPlainText("合成の会話\n🙂")
    window.send_button.click()
    wait(qapp, lambda: c.state == "idle" and c.snapshot.turns and c.active is None)
    assert c.snapshot.turns[-1].status == "SUCCEEDED"
    assert "合成の会話" in window.history.toPlainText()
    assert not window.editor.toPlainText()
    assert "キャラクター会話" in window.windowTitle()
    assert "s1-" not in window.conversation_box.currentText()
    if mode == "http-offline":
        wait(qapp, lambda: len(c.usage_ledger.records) == 1 and c.usage_ledger.records[0]["state"] == "reported")
        assert c.usage_ledger.records[0]["source"] == "synthetic"
        assert "模擬応答" in window.usage_records.toPlainText()
        assert "入力 120" in window.usage_records.toPlainText()
        assert "請求" in window.tabs.widget(2).widget().layout().itemAt(1).widget().text()
    else:
        assert not c.usage_ledger.records and c.session_requests_used == 0


def test_openai_enable_requires_consent_and_default_gate_rejects_without_consuming_input(qapp, gui):
    calls = []
    def denied(*args):
        calls.append("unexpected")
        raise AssertionError("real source cannot be reached")
    runtime = Runtime(registry_factory=denied, backend_factory=denied)
    c, window = gui(mode="openai", runtime=runtime)
    window.editor.setPlainText("未受付の合成入力")
    assert not c.api_enabled and not window.send_button.isEnabled()
    assert not window.api_button.isEnabled()
    window.api_consent.setChecked(True)
    assert window.api_button.isEnabled()
    window.api_button.click()
    assert not c.api_enabled and not window.send_button.isEnabled()
    assert window.editor.toPlainText() == "未受付の合成入力"
    assert "CLOSED" in window.status.text() and calls == []
    assert c.active is None and not c.snapshot.turns
    # The user can leave the unavailable provider and edit settings at idle.
    window.provider_box.setCurrentIndex(window.provider_box.findData("fake"))
    assert c.mode == "fake" and window.apply_settings_button.isEnabled()
    assert window.send_button.isEnabled()


def test_settings_apply_preserves_invalid_draft_and_persists_valid_global_configuration(qapp, gui):
    c, window = gui(mode="http-offline")
    original = c.preferences
    window.model_edit.setText("custom-offline-model")
    window.read_timeout_spin.setValue(50)
    window.total_timeout_spin.setValue(10)
    assert not window.apply_settings()
    assert c.preferences == original and window.model_edit.text() == "custom-offline-model"
    window.read_timeout_spin.setValue(10)
    window.total_timeout_spin.setValue(30)
    window.input_bytes_spin.setValue(65536)
    window.tokens_spin.setValue(128)
    window.session_limit_spin.setValue(10000)
    window.apply_settings_button.click()
    assert c.preferences.llm.model == "custom-offline-model"
    assert c.preferences.llm.max_input_bytes == 65536
    assert c.preferences.llm.max_output_tokens == 128
    assert c.preferences.max_session_requests == 10000
    assert "金額未確認" in window.cost_status.text()
    target = c.storage.target.root
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    restarted, reopened = gui(mode="fake", target=NormalTarget.prepare(target))
    assert restarted.preferences == c.preferences
    assert reopened.session_limit_spin.value() == 10000
    assert not reopened.api_consent.isChecked() and not restarted.api_enabled


def test_active_request_locks_model_and_character_changes_but_keeps_stop(qapp, gui):
    seen = []
    def backend(request, control):
        seen.append(request)
        return SyntheticBackend("合成の長い応答" * 40, delay=.02)
    c, window = gui(mode="http-offline", backend_factory=backend)
    initial_profile = c.catalog.get(c.snapshot.conversations[0].character_id)
    window.editor.setPlainText("合成stream")
    window.send_button.click()
    wait(qapp, lambda: c.active is not None and c.active.worker is not None and bool(seen))
    assert not window.apply_settings_button.isEnabled()
    assert not window.new_character_button.isEnabled()
    assert not window.save_character_button.isEnabled()
    assert window.stop_button.isEnabled()
    window.character_name.setText("送信後の未保存名")
    window.model_edit.setText("changed-after-start")
    assert not window.apply_settings() and not window.save_character()
    assert seen[0].character_name == initial_profile.display_name
    window.stop_button.click()
    wait(qapp, lambda: c.state == "idle" and c.active is None)
    assert c.snapshot.turns[-1].status == "CANCELLED"
    assert c.snapshot.turns[-1].assistant is None
    assert c.session_requests_used == 1


def test_profile_edit_changes_only_edited_fields_and_updates_visible_character_name(qapp, gui):
    c, _ = gui()
    selected = next(item for item in c.snapshot.conversations if item.id == c.snapshot.selected)
    original = replace(c.catalog.get(selected.character_id),
        personality=["  最初の行\r\n次の行  "], relationship="関係\r\n維持",
        backstory="画面に出さない来歴\n" * 30, detailed_prompt="追加指示\r\n保持")
    assert c.save_character(original)
    window = NormalWindow(c)
    gui.windows.append(window)
    window.character_name.setText("編集した名前🙂")
    assert window.save_character()
    saved = c.catalog.get(original.character_id)
    assert saved == replace(original, display_name="編集した名前🙂")
    assert "編集した名前🙂" in window.conversation_box.currentText()
    assert original.character_id == saved.character_id


def test_new_character_gui_save_creates_and_selects_its_conversation(qapp, gui):
    c, window = gui()
    assert window.new_character()
    assert not window.send_button.isEnabled()
    new_id = window._editing_profile.character_id
    window.character_name.setText("新しい合成キャラクター")
    window.character_first_person.setText("ぼく")
    long_text = "改行を保つ合成の追加指示🙂\n" * 1200
    window.character_prompt.setPlainText(long_text)
    window.save_character_button.click()
    wait(qapp, lambda: c.state == "idle" and c._pending is None and
        next(item for item in c.snapshot.conversations if item.id == c.snapshot.selected).character_id == new_id)
    assert c.catalog.get(new_id).detailed_prompt == long_text
    assert window.character_name.text() == "新しい合成キャラクター"
    assert window.send_button.isEnabled()
    window.editor.setPlainText("新しい相手への合成メッセージ")
    window.send_button.click()
    wait(qapp, lambda: c.state == "idle" and c.active is None and c.snapshot.turns)
    assert c.snapshot.turns[-1].status == "SUCCEEDED"


def test_unsaved_character_draft_does_not_leak_to_another_selection(qapp, gui, monkeypatch):
    c, window = gui()
    original_selected = c.snapshot.selected
    original_name = window.character_name.text()
    window.character_name.setText("保存しない下書き")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.No)
    other = next(i for i in range(window.conversation_box.count())
                 if window.conversation_box.itemData(i) != original_selected)
    window.conversation_box.setCurrentIndex(other)
    assert c.snapshot.selected == original_selected
    assert window.character_name.text() == "保存しない下書き"
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    window.conversation_box.setCurrentIndex(other)
    wait(qapp, lambda: c.snapshot.selected != original_selected and c.state == "idle")
    assert window.character_name.text() != "保存しない下書き"
    original_cid = next(item.character_id for item in c.snapshot.conversations if item.id == original_selected)
    assert c.catalog.get(original_cid).display_name == original_name


def test_terminal_save_failure_keeps_s1_decisions_and_never_reissues_http(qapp, gui, monkeypatch):
    fault = [True]
    gui.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and stage == "before_commit" and isinstance(command, TerminalWrite):
            raise OSError("synthetic-save-fault")
    c, window = gui(mode="http-offline", hook=hook)
    window.editor.setPlainText("合成保存失敗")
    window.send_button.click()
    wait(qapp, lambda: c.state == "unsaved")
    assert window.copy_button.isEnabled() and window.retry_button.isEnabled()
    assert window.discard_button.isEnabled() and window.unsaved.toPlainText()
    assert not window.provider_box.isEnabled() and not window.new_character_button.isEnabled()
    with monkeypatch.context() as scoped:
        scoped.setattr(type(c), "native_construction_unconfirmed", property(lambda _: True))
        window.render()
        assert window.copy_button.isEnabled() and window.discard_button.isEnabled()
        assert window.retry_button.isEnabled()
    fault[0] = False
    window.retry_button.click()
    wait(qapp, lambda: c.state == "idle" and c.active is None)
    assert c.snapshot.turns[-1].status == "SUCCEEDED"
    assert c.session_requests_used == 1


def test_native_construction_unknown_explains_unrecoverable_cleanup_without_wiping_save_actions(qapp, gui, monkeypatch):
    c, window = gui()
    monkeypatch.setattr(type(c), "native_construction_unconfirmed", property(lambda _: True))
    window.render()
    assert "cleanup再試行では解消できません" in window.safety_status.text()
    assert "異常終了" in window.safety_status.text()
    assert not window.retry_button.isEnabled()


def test_paid_disable_during_synthetic_live_stream_cancels_without_second_request(qapp, gui):
    runtime = Runtime(guard=lambda: None, registry_factory=_SyntheticRegistry,
        backend_factory=lambda request, control: SyntheticBackend("合成応答" * 100, delay=.02))
    c, window = gui(mode="openai", runtime=runtime)
    window.api_consent.setChecked(True)
    window.api_button.click()
    assert c.api_enabled
    window.editor.setPlainText("合成の有料無効化")
    window.send_button.click()
    wait(qapp, lambda: c.active is not None and c.active.worker is not None and bool(c.partial))
    assert window.api_button.isEnabled()
    window.api_button.click()
    assert not c.api_enabled and not window.api_consent.isChecked()
    wait(qapp, lambda: c.state == "idle" and c.active is None)
    assert c.snapshot.turns[-1].status == "CANCELLED"
    assert c.snapshot.turns[-1].assistant is None
    assert c.session_requests_used == 1




def test_corrupt_usage_is_visibly_unknown_instead_of_zero_or_no_history(qapp, gui):
    c, _ = gui()
    directory=c.storage.target.root/"usage"
    directory.mkdir(exist_ok=True)
    (directory/("f"*32+".json")).write_text("{corrupt",encoding="utf-8")
    from app.normal.metering import UsageLedger
    c.usage_ledger=UsageLedger(directory)
    window=NormalWindow(c)
    gui.windows.append(window)
    assert "既知分小計" in window.usage_status.text()
    assert "記録不明：1件" in window.usage_status.text()
    assert "過去の利用がないとは確認できません" in window.usage_records.toPlainText()
    assert "まだありません" not in window.usage_records.toPlainText()


def test_usage_directory_unavailable_displays_unknown_count(qapp, gui):
    c, _ = gui()
    directory=c.storage.target.root/"blocked-usage"
    directory.write_text("synthetic-file-not-directory",encoding="utf-8")
    from app.normal.metering import UsageLedger
    c.usage_ledger=UsageLedger(directory)
    window=NormalWindow(c)
    gui.windows.append(window)
    assert "記録不明：件数不明" in window.usage_status.text()
    assert "過去の利用がないとは確認できません" in window.usage_records.toPlainText()




def test_normal_conversation_has_space_and_settings_can_expand_without_enabling_api(qapp,gui):
    c,window=gui(mode="http-offline")
    window.show()
    qapp.processEvents()
    assert not window.tabs.isVisible()
    collapsed_height=window.history.height()
    window.settings_toggle.click()
    qapp.processEvents()
    assert window.tabs.isVisible()
    assert window.history.height()<collapsed_height
    assert not c.api_enabled and c.mode=="http-offline"
    window.settings_toggle.click()
    qapp.processEvents()
    assert not window.tabs.isVisible() and window.history.height()==collapsed_height
    available=window.screen().availableGeometry()
    assert window.width()<=available.width() and window.height()<=available.height()




def test_invalid_settings_repair_requires_explicit_confirmation(qapp,gui,tmp_path,monkeypatch):
    target=NormalTarget.prepare(tmp_path/"invalid-settings-store",create=True)
    raw=b"{invalid-settings"
    path=target.root/"settings.json"
    path.write_bytes(raw)
    c,window=gui(target=target)
    window.model_edit.setText("custom-offline-model")
    assert c.settings_warning and not window.apply_settings()
    assert path.read_bytes()==raw
    monkeypatch.setattr(QMessageBox,"question",lambda *_:QMessageBox.No)
    assert not window._repair_settings() and path.read_bytes()==raw
    monkeypatch.setattr(QMessageBox,"question",lambda *_:QMessageBox.Yes)
    assert window._repair_settings()
    assert c.preferences.llm.model=="custom-offline-model"
    assert not c.settings_warning and path.read_bytes()!=raw
