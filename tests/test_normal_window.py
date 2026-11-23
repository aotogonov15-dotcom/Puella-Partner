"""Actual normal Qt controls over synthetic HTTP, character files and SQLite."""
from dataclasses import replace
from threading import Event
import os
import socket

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtTest import QTest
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
    import app.s5.credentials as credentials
    import app.normal.runtime as normal_runtime
    import app.normal.session_runtime as session_runtime
    import builtins
    monkeypatch.setattr(credentials, "_native_registry", denied)
    monkeypatch.setattr(normal_runtime, "WitnessedNativeBackend", denied)
    monkeypatch.setattr(session_runtime, "WitnessedNativeBackend", denied)
    original_import = builtins.__import__
    def safe_import(name, *args, **kwargs):
        if name == "winreg":
            raise AssertionError("real registry import prohibited")
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", safe_import)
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
    def make(*, mode="fake", target=None, hook=None, backend_factory=None, runtime=None, managed_voice=None, empty=False):
        target = target or NormalTarget.prepare(tmp_path / ("normal-" + str(len(controllers))), create=True)
        catalog = Catalog(target.root / "characters")
        owner = normal_storage(target, catalog.characters, hook=hook)
        controller = NormalController(target, mode=mode, catalog=catalog, storage=owner,
            backend_factory=backend_factory, runtime=runtime, managed_voice=managed_voice, close_timeout=.03)
        controllers.append(controller)
        wait(qapp, lambda: controller.state == "idle" and controller._pending is None)
        if not empty:
            from normal_test_setup import ensure_mains
            ensure_mains(qapp, controller)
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


def test_message_hint_stays_outside_japanese_composition_and_enter_edits(qapp, gui):
    c, window = gui()
    window.show()
    editor = window.editor
    editor.setFocus()
    qapp.processEvents()
    hint = window.editor_hint
    assert hint.isVisible() and editor.geometry().bottom() < hint.geometry().top()
    assert hint.buddy() is editor and not editor.placeholderText()

    qapp.sendEvent(editor, QInputMethodEvent("かな", []))
    assert editor.document().isEmpty()
    assert editor.document().firstBlock().layout().preeditAreaText() == "かな"
    assert hint.isVisible() and not editor.placeholderText()
    qapp.sendEvent(editor, QInputMethodEvent())
    assert not editor.toPlainText()
    assert not editor.document().firstBlock().layout().preeditAreaText()

    qapp.sendEvent(editor, QInputMethodEvent("仮名", []))
    commit = QInputMethodEvent()
    commit.setCommitString("仮名")
    qapp.sendEvent(editor, commit)
    QTest.keyClick(editor, Qt.Key_Return)
    QTest.keyClicks(editor, "170")
    assert editor.toPlainText() == "仮名\n170"
    assert c.active is None and not c.snapshot.turns
    window.send_button.click()
    wait(qapp, lambda: c.idle_boundary() and bool(c.snapshot.turns))
    assert c.snapshot.turns[-1].user == "仮名\n170"
    assert not editor.toPlainText() and hint.isVisible()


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


def test_paid_preview_and_saved_usage_after_restart(qapp, gui):
    from app.normal.controller import synthetic_backend

    calls, requests = [], []

    def backend(request, control):
        requests.append(request)
        if len(requests) == 2:
            return SyntheticBackend("合成の使用量未報告返答")
        return synthetic_backend(request, control)

    c, window = gui(mode="openai", runtime=_session(calls, backend))
    window.show()
    assert not window.tabs.isVisible() and not window.api_button.isEnabled()
    model = "gpt-5.4-mini-2026-03-17"
    window.model_edit.setText(model)
    window.input_bytes_spin.setValue(8192)
    window.tokens_spin.setValue(512)
    assert model not in window.applied_status.text()
    assert window.apply_settings()
    assert window.applied_status.isVisible() and window.api_scope.isVisible()
    assert model in window.applied_status.text() and "USD 0.009984" in window.applied_status.text()
    assert "単価確認日 2026-11-22" in window.applied_status.text()
    assert all(label in window.api_scope.text() for label in ("入力", "キャラ設定", "同じ会話の成功履歴", "メモ", "過去会話"))
    assert not calls and not requests and not c.api_enabled

    # An older receipt with a missing price keeps its original meaning even if
    # the model is now in the reference-price table.
    from app.normal.metering import TokenUsage
    old = "a" * 32
    assert c.usage_ledger.begin(old, model)
    assert c.usage_ledger.finish(old, TokenUsage(7, 3, 10), outcome="SUCCEEDED")
    original_receipt = c.usage_ledger.directory / (old + ".json")
    original_bytes = original_receipt.read_bytes()
    _enable_from_gui(window)
    for count in (1, 2):
        window.editor.setPlainText(f"模擬送信 {count}")
        window.send_button.click()
        wait(qapp, lambda: c.idle_boundary() and not c._jobs and len(c.snapshot.turns) == count)
    assert len(requests) == 2 and calls == ["open", "read", "close"] * 2
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")

    reopened, view = gui(mode="openai", runtime=_session(calls), target=NormalTarget.prepare(c.storage.target.root))
    assert not reopened.api_enabled and not view.api_consent.isChecked()
    view.show()
    assert view.usage_button.isVisible() and not view.tabs.isVisible()
    QTest.mouseClick(view.usage_button, Qt.LeftButton)
    assert view.settings_toggle.isChecked() and view.usage_records.isVisible()
    assert view.tabs.currentWidget() is view.usage_tab
    view.settings_toggle.click()
    assert not view.tabs.isVisible()
    assert calls == ["open", "read", "close"] * 2 and len(requests) == 2
    assert original_receipt.read_bytes() == original_bytes
    assert "残り 20 回" in view.applied_status.text()
    summary = view.usage_status.text()
    assert "保存済みのOpenAI報告：入力 127 ／ 出力 27 tokens" in summary
    assert "標準単価の既知分小計：USD 0.000198" in summary
    assert "使用量未照合：1件" in summary and "単価未登録：1件" in summary
    rows = view.usage_records.toPlainText()
    assert "入力 7 / 出力 3 / 合計 10 tokens / 単価未登録" in rows
    assert "使用量未照合" in rows and "推計 USD 0.000198" in rows


def test_usage_shortcut_keeps_open_settings_and_message_drafts(gui):
    c, window = gui(mode="openai")
    window.show()
    window.settings_toggle.click()
    original = c.preferences
    settings_tab = window.tabs.currentWidget()
    window.model_edit.setText("draft-model")
    window.editor.setPlainText("まだ送らない模擬入力")
    QTest.mouseClick(window.usage_button, Qt.LeftButton)
    assert window.settings_toggle.isChecked() and window.usage_records.isVisible()
    assert window.editor.toPlainText() == "まだ送らない模擬入力"
    assert c.preferences == original and c.api_access_state == "closed" and not window.api_consent.isChecked()
    assert not c.snapshot.turns and not c.usage_ledger.records
    window.tabs.setCurrentWidget(settings_tab)
    assert window.model_edit.text() == "draft-model"
    QTest.mouseClick(window.usage_button, Qt.LeftButton)
    QTest.mouseClick(window.usage_button, Qt.LeftButton)
    assert window.usage_records.isVisible()


def test_usage_publication_failure_is_not_in_saved_totals(qapp, gui, monkeypatch):
    c, window = gui(mode="http-offline")
    usage = c.usage_ledger.directory
    real_replace = os.replace

    def replace_except_usage(source, destination):
        if os.path.dirname(os.fspath(destination)) == str(usage):
            raise OSError("simulated usage write failure")
        return real_replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", replace_except_usage)
        window.editor.setPlainText("使用量だけ保存できない模擬要求")
        window.send_button.click()
        wait(qapp, lambda: c.idle_boundary() and not c._jobs and bool(c.snapshot.turns))
    assert c.snapshot.turns[0].status == "SUCCEEDED"
    assert "読取・記録不明：1件" in window.usage_status.text()
    assert "記録未確認" in window.usage_records.toPlainText()
    assert "入力 120" not in window.usage_status.text() + window.usage_records.toPlainText()
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")

    _, view = gui(mode="http-offline", target=NormalTarget.prepare(c.storage.target.root))
    assert "使用量未照合：1件" in view.usage_status.text()
    assert "前回の記録が未完了" in view.usage_records.toPlainText()
    assert "入力 120" not in view.usage_records.toPlainText()


def test_usage_listing_failure_on_restart_is_not_empty_history(qapp, gui, monkeypatch):
    from app.normal.metering import TokenUsage

    c, _ = gui()
    generation = "a" * 32
    assert c.usage_ledger.begin(generation, "gpt-4.1-mini")
    assert c.usage_ledger.finish(generation, TokenUsage(19, 1, 20), outcome="SUCCEEDED")
    usage = c.usage_ledger.directory
    receipt = usage / (generation + ".json")
    original = receipt.read_bytes()
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")

    def deny_usage_listing(listing):
        def read(path="."):
            if not isinstance(path, int) and os.fspath(path) == str(usage):
                raise PermissionError("simulated usage directory denial")
            return listing(path)
        return read

    with monkeypatch.context() as patch:
        patch.setattr(os, "listdir", deny_usage_listing(os.listdir))
        patch.setattr(os, "scandir", deny_usage_listing(os.scandir))
        _, view = gui(target=NormalTarget.prepare(c.storage.target.root))
        assert "読取・記録不明：件数不明" in view.usage_status.text()
        assert "過去の利用がないとは確認できません" in view.usage_records.toPlainText()
    assert receipt.read_bytes() == original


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
        c.selected_character_id == new_id and not c.conversation_busy)
    assert not c.selected_conversation
    window.main_button.click()
    wait(qapp, lambda: c.state == "idle" and not c.conversation_busy and c.selected_conversation is not None)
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
    other = next(i for i in range(window.character_box.count())
                 if window.character_box.itemData(i) != c.selected_character_id)
    window.character_box.setCurrentIndex(other)
    assert c.snapshot.selected == original_selected
    assert window.character_name.text() == "保存しない下書き"
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    window.character_box.setCurrentIndex(other)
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
    assert "保存し直す" in window.retry_button.text()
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


class _CountedRegistry(_SyntheticRegistry):
    def __init__(self, calls):
        self.calls = calls

    def OpenKey(self, *args):
        self.calls.append("open")
        return super().OpenKey(*args)

    def QueryValueEx(self, *args):
        self.calls.append("read")
        return super().QueryValueEx(*args)

    def CloseKey(self, *args):
        self.calls.append("close")
        return super().CloseKey(*args)


def _session(calls, backend_factory=None):
    from app.normal.session_runtime import SessionRuntime
    return SessionRuntime(registry_factory=lambda: _CountedRegistry(calls),
        backend_factory=backend_factory or (lambda request, control: SyntheticBackend("合成の通常返答")))


def _enable_from_gui(window):
    assert not window.api_consent.isChecked()
    assert not window.api_button.isEnabled()
    window.api_consent.setChecked(True)
    window.api_button.click()
    assert window.controller.api_enabled
    assert window.controller.api_access_state == "enabled"


def test_s7_gui_session_activation_and_key_help_are_deferred_until_send(qapp, gui, monkeypatch):
    calls, requests, help_text = [], [], []
    def backend(request, control):
        requests.append(request)
        return SyntheticBackend("合成の通常返答")
    c, window = gui(runtime=_session(calls, backend))
    window.provider_box.setCurrentIndex(window.provider_box.findData("openai"))
    assert c.mode == "openai" and c.api_access_state == "closed"
    assert not c.api_enabled and not window.api_consent.isChecked()
    assert not window.send_button.isEnabled() and calls == [] and requests == []
    monkeypatch.setattr(QMessageBox, "information", lambda _, title, body: help_text.append(body))
    window.credentials_help_button.click()
    assert len(help_text) == 1
    assert "HKCU\\Environment\\OPENAI_API_KEY" in help_text[0]
    assert "REG_SZ" in help_text[0] and "実際の送信時だけ" in help_text[0]
    _enable_from_gui(window)
    assert calls == [] and requests == [] and "この起動中のみ" in window.connection_status.text()
    assert "gpt-4.1-mini" in window.applied_status.text()
    assert "残り 20 回" in window.applied_status.text()
    assert "強制上限ではありません" in window.cost_status.text()
    window.editor.setPlainText("合成キャラクターと最初の会話")
    window.send_button.click()
    wait(qapp, lambda: c.state == "idle" and c.active is None and c.snapshot.turns)
    assert calls == ["open", "read", "close"] and len(requests) == 1
    assert requests[0].persona and requests[0].history == ()
    assert c.snapshot.turns[-1].assistant == "合成の通常返答"
    assert c.api_enabled and "残り 19 回" in window.applied_status.text()
    assert "参考見積" in window.cost_status.text() and "強制上限ではありません" in window.cost_status.text()
    target = c.storage.target.root
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    reopened, reopened_window = gui(mode="openai", runtime=_session(calls), target=NormalTarget.prepare(target))
    assert reopened.snapshot.turns[-1].assistant == "合成の通常返答"
    assert reopened.api_access_state == "closed" and not reopened.api_enabled
    assert not reopened_window.api_consent.isChecked() and not reopened_window.send_button.isEnabled()
    assert calls == ["open", "read", "close"]


@pytest.mark.parametrize("action", ["disable", "settings", "provider", "resume", "close"])
def test_s7_gui_revoke_actions_require_fresh_consent_without_key_reads(qapp, gui, action):
    calls = []
    c, window = gui(mode="openai", runtime=_session(calls))
    _enable_from_gui(window)
    if action == "disable":
        window.api_button.click()
    elif action == "settings":
        window.tokens_spin.setValue(64)
        window.apply_settings_button.click()
    elif action == "provider":
        window.provider_box.setCurrentIndex(window.provider_box.findData("fake"))
        window.provider_box.setCurrentIndex(window.provider_box.findData("openai"))
    elif action == "resume":
        c.interrupt_resume()
    else:
        window.close_button.click()
    assert not c.api_enabled and not window.api_consent.isChecked()
    assert calls == [] and not window.send_button.isEnabled()
    if action != "close":
        assert c.api_access_state == "closed" and not window.api_button.isEnabled()
        _enable_from_gui(window)
        assert calls == []


def test_s7_gui_stop_only_current_request_and_next_turn_keeps_session(qapp, gui):
    calls, requests = [], []
    def backend(request, control):
        requests.append(request)
        return SyntheticBackend("停止する長い合成返答" * 60, delay=.01) if len(requests) == 1 else SyntheticBackend("次の完成返答")
    c, window = gui(mode="openai", runtime=_session(calls, backend))
    _enable_from_gui(window)
    window.editor.setPlainText("停止する合成入力")
    window.send_button.click()
    wait(qapp, lambda: bool(c.partial))
    window.stop_button.click()
    wait(qapp, lambda: c.state == "idle" and c.active is None)
    assert c.snapshot.turns[-1].status == "CANCELLED"
    assert c.api_enabled and c.api_access_state == "enabled"
    assert window.api_consent.isChecked() and window.send_button.isEnabled()
    window.editor.setPlainText("再同意なしの次の合成入力")
    window.send_button.click()
    wait(qapp, lambda: c.state == "idle" and c.active is None and len(c.snapshot.turns) == 2)
    assert c.snapshot.turns[-1].assistant == "次の完成返答"
    assert calls.count("read") == 2 and len(requests) == 2
    assert requests[1].history == ()  # Cancelled turns never enter later context.


@pytest.mark.parametrize("failure,expected", [(401,"authentication"), (429,"rate_limit"), (503,"server"), ("connect","connection")])
def test_s7_gui_api_errors_revoke_and_show_safe_guidance_without_retry(qapp, gui, failure, expected):
    calls, requests = [], []
    def backend(request, control):
        requests.append(request)
        if failure == "connect":
            from app.llm.responses import LLMFailure
            raise LLMFailure("connection")
        value = SyntheticBackend()
        body = b"SENSITIVE_PROVIDER_BODY_SHOULD_NOT_RENDER"
        value.wire = ("HTTP/1.1 " + str(failure) + " Error\r\nContent-Length: " + str(len(body)) +
                      "\r\nConnection: close\r\n\r\n").encode() + body
        return value
    c, window = gui(mode="openai", runtime=_session(calls, backend))
    _enable_from_gui(window)
    window.editor.setPlainText("エラー条件用の合成入力")
    window.send_button.click()
    wait(qapp, lambda: c.state == "idle" and c.active is None and c.snapshot.turns)
    assert c.snapshot.turns[-1].status == "FAILED"
    assert not c.api_enabled and c.api_access_state == "closed"
    assert c.last_error_code == expected and not window.api_consent.isChecked()
    assert not window.api_button.isEnabled() and not window.send_button.isEnabled()
    assert "CLOSED" in window.connection_status.text() and window.safety_status.text()
    assert "SENSITIVE_PROVIDER_BODY" not in "\n".join((window.status.text(), window.safety_status.text(), window.history.toPlainText()))
    for _ in range(3):
        qapp.processEvents()
    assert len(requests) == 1 and calls.count("read") == 1


def test_s7_gui_unknown_resource_state_preserves_saved_turn_and_manual_cleanup(qapp, gui):
    fault, calls, requests = [True], [], []
    gui.faults.append(fault)
    class CloseFaultBackend(SyntheticBackend):
        def connect_tcp(self, *args, **kwargs):
            stream = super().connect_tcp(*args, **kwargs)
            original = stream.close
            def close():
                if fault[0]:
                    raise OSError("synthetic-close-fault")
                original()
            stream.close = close
            return stream
    def backend(request, control):
        requests.append(request)
        return CloseFaultBackend("完成保存後の合成close失敗")
    c, window = gui(mode="openai", runtime=_session(calls, backend))
    _enable_from_gui(window)
    window.editor.setPlainText("合成の終了未確認")
    window.send_button.click()
    wait(qapp, lambda: c.api_access_state == "unknown" and c.active is not None and c.active.terminal_saved)
    assert not c.api_enabled and not window.api_consent.isChecked()
    assert "UNKNOWN" in window.connection_status.text()
    assert not window.api_button.isEnabled() and not window.send_button.isEnabled()
    assert window.retry_button.isEnabled() and c.unsaved_text is None
    assert "通信資源の終了確認" in window.retry_button.text()
    assert c.active.terminal.status == "SUCCEEDED"
    assert c.active.terminal.text == "完成保存後の合成close失敗"
    fault[0] = False
    window.retry_button.click()
    wait(qapp, lambda: c.state == "idle" and c.active is None and c.api_access_state == "closed")
    assert not window.api_consent.isChecked() and len(requests) == 1
    assert c.snapshot.turns[-1].status == "SUCCEEDED"


def test_s7_gui_model_draft_is_distinct_from_applied_cost_and_requires_reenable_on_save(qapp, gui):
    calls = []
    c, window = gui(mode="openai", runtime=_session(calls))
    _enable_from_gui(window)
    window.model_edit.setText("custom-price-unknown-model")
    assert "未適用" in window.settings_draft_status.text()
    assert "gpt-4.1-mini" in window.applied_status.text()
    assert "金額未確認" not in window.cost_status.text()
    window.apply_settings_button.click()
    assert not c.api_enabled and not window.api_consent.isChecked()
    assert "custom-price-unknown-model" in window.applied_status.text()
    assert "金額未確認" in window.cost_status.text()
    assert "一致" in window.settings_draft_status.text()
    assert calls == [] and not window.api_button.isEnabled()


@pytest.mark.parametrize("enabled", [False, True])
def test_s7_gui_connection_and_settings_fit_screen_with_main_actions_accessible(qapp, gui, enabled):
    c, window = gui(mode="openai", runtime=_session([]))
    if enabled:
        _enable_from_gui(window)
    window.show()
    qapp.processEvents()
    assert window.history.height() >= 100
    window.settings_toggle.click()
    qapp.processEvents()
    available = window.screen().availableGeometry()
    assert window.width() <= available.width() and window.height() <= available.height()
    assert window.close_button.isVisible() and window.editor.isVisible()
    assert window.tabs.height() >= 140
    assert window.api_button.isVisible() and window.api_consent.isVisible()


def test_s7_gui_long_character_name_does_not_push_controls_off_screen(qapp, gui):
    c, window = gui()
    selected = next(item for item in c.snapshot.conversations if item.id == c.snapshot.selected)
    profile = replace(c.catalog.get(selected.character_id), display_name="合成の長い表示名" * 80)
    assert c.save_character(profile)
    window.render()
    window.show()
    qapp.processEvents()
    assert profile.display_name in window.conversation_box.currentText()
    available = window.screen().availableGeometry()
    assert window.width() <= available.width() and window.height() <= available.height()
    assert c.catalog.get(profile.character_id).display_name == profile.display_name


@pytest.mark.parametrize("action", ["disable", "resume"])
def test_s7_gui_revocation_clears_checked_consent_even_before_activation(qapp, gui, action):
    calls = []
    c, window = gui(mode="openai", runtime=_session(calls))
    window.api_consent.setChecked(True)
    assert window.api_button.isEnabled() and not c.api_enabled
    revision = c.api_access_revision
    c.disable_api() if action == "disable" else c.interrupt_resume()
    assert c.api_access_revision > revision
    assert c.api_access_state == "closed" and not c.api_enabled
    assert not window.api_consent.isChecked() and not window.api_button.isEnabled()
    assert calls == [] and not c.snapshot.turns
