"""合成draftの明示保存/取下げと正式AppClose。実GUI/実データは使用しない。"""
from threading import Event
from pathlib import Path

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QMessageBox

from test_product_composition import product, select, wait_for, rows, send
from test_persistent_startup import startup_product, create_main, close_startup_product
from app.services.emergency_files import export_body, _native_path


def test_closed_unsent_draft_can_be_explicitly_withdrawn_and_quit(product):
    env = product()
    select(env)
    env.window.message_input.setText("synthetic unsent draft")
    revision = env.window.chat_panel.input_revision
    env.close.request_close()
    QTest.qWait(100)
    assert not env.quit_calls and not env.p.editor.settled
    token = env.p.editor.begin_settlement(revision, "synthetic unsent draft", "withdraw")
    assert token is not None
    assert env.p.editor.complete_settlement(token)
    wait_for(lambda: bool(env.quit_calls))
    assert env.quit_calls == [True] and env.root.qt_disposed
    assert env.store.observe().physically_closed


@pytest.mark.parametrize("closing", [False, True])
@pytest.mark.parametrize("action", ["save", "withdraw"])
def test_explicit_gui_draft_choice_and_physical_return(product, tmp_path, monkeypatch, action, closing):
    env = product()
    select(env)
    text = "  synthetic draft 原文  "
    env.window.message_input.setText(text)
    wait_for(lambda: env.p.emergency.status == "saved")
    backup = env.p.emergency.last_file
    before = Path(_native_path(backup)).read_bytes()
    destination = tmp_path / "explicit-draft.txt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(destination), ""))
    monkeypatch.setattr(QMessageBox, "question", lambda *_a: QMessageBox.StandardButton.Yes)
    if closing:
        env.close.request_close()
        wait_for(lambda: env.store.observe().physically_closed)
        assert not env.window.message_input.isEnabled() and not env.window.send_button.isEnabled()
    env.p.ux.inspect()
    button = env.p.ux.save_draft_button if action == "save" else env.p.ux.withdraw_draft_button
    assert button.isEnabled()
    button.click()
    wait_for(lambda: not env.p.editor.retained_values())
    assert Path(_native_path(backup)).read_bytes() == before  # no deletion or rewrite of prior checkpoints
    if action == "save":
        assert destination.read_bytes() == text.encode("utf-8")
    else:
        assert not destination.exists()
    assert env.p.admission.draft is None and env.provider.calls == []
    if not closing:
        assert rows(env) == []  # unsent file custody is never a fabricated Turn
        env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    assert env.root.qt_disposed and env.quit_calls == [True]
    assert env.store.observe().physically_closed and env.tts.owned_wav_registry_closed


@pytest.mark.parametrize("failure", ["write", "readback", "return_loss"])
def test_unknown_or_failed_file_save_retains_closed_draft(product, tmp_path, monkeypatch, failure):
    from app.services import emergency_backup
    env = product()
    select(env)
    text = "synthetic failed save"
    env.window.message_input.setText(text)
    env.close.request_close()
    wait_for(lambda: env.store.observe().physically_closed)
    destination = tmp_path / "failed-save.txt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(destination), ""))
    original = export_body
    def broken(path, body):
        if failure == "return_loss":
            original(path, body)
        elif failure == "readback":
            import builtins
            native_open = builtins.open
            def deny_read(name, mode="r", *args, **kwargs):
                if mode == "rb" and "failed-save.txt" in str(name):
                    raise OSError("synthetic unknown readback")
                return native_open(name, mode, *args, **kwargs)
            with monkeypatch.context() as patch:
                patch.setattr(builtins, "open", deny_read)
                original(path, body)
        raise OSError("synthetic failure without confirmation")
    monkeypatch.setattr(emergency_backup, "export_body", broken)
    env.p.ux.inspect()
    assert env.p.ux.settle_displayed_draft("save")
    wait_for(lambda: env.p.editor._settlement is None)
    assert env.p.editor.retained_values() and not env.p.editor.settled
    assert not env.quit_calls and text in [t for _, t in env.p.editor.retained_values()]
    if failure == "return_loss":
        assert destination.exists()  # existence alone never settles ownership


def test_plain_export_and_backup_do_not_settle_draft(product, tmp_path):
    env = product()
    select(env)
    text = "synthetic export only"
    env.window.message_input.setText(text)
    wait_for(lambda: env.p.emergency.status == "saved")
    receipt = export_body(tmp_path / "plain-export.txt", text)
    assert receipt.size == len(text.encode())
    env.close.request_close()
    QTest.qWait(100)
    assert not env.quit_calls and not env.p.editor.settled


@pytest.mark.parametrize("mutation", ["edit", "selection", "close", "dialog"])
def test_stale_confirmation_does_not_discard_other_draft(product, monkeypatch, mutation):
    env = product()
    select(env)
    text = "synthetic exact consent"
    env.window.message_input.setText(text)
    env.p.ux.inspect()
    def confirm(*_a):
        if mutation == "edit":
            env.window.message_input.setText("synthetic newer draft")
        elif mutation == "selection":
            env.window.clear_conversation()
        elif mutation == "close":
            env.close.request_close()
        else:
            env.p.ux.dialog.reject()
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", confirm)
    assert not env.p.ux.settle_displayed_draft("withdraw")
    assert env.p.editor.retained_values() and not env.quit_calls
    assert text in [t for _, t in env.p.editor.retained_values()]


def test_reentrant_duplicate_and_native_clear_new_text_remain_owned(product, monkeypatch):
    env = product()
    select(env)
    text = "synthetic original draft"
    env.window.message_input.setText(text)
    editor = env.p.editor
    revision = editor.current_revision
    token = editor.begin_settlement(revision, text, "withdraw")
    assert editor.begin_settlement(revision, text, "withdraw") is None
    clear = env.window.message_input.clear
    def nested():
        assert editor.complete_settlement(token)  # same committed operation, no second clear
        clear()
        env.window.message_input.setText("synthetic reentrant new draft")
    monkeypatch.setattr(env.window.message_input, "clear", nested)
    assert editor.complete_settlement(token)
    assert not editor.complete_settlement(token)
    assert env.window.message_input.text() == "synthetic reentrant new draft"
    env.close.request_close()
    QTest.qWait(100)
    assert not env.quit_calls and not editor.settled


def test_held_unaccepted_draft_uses_exact_input_owner():
    from test_input_admission import environment, send as input_send
    from app.services.input_admission import InputDisposition
    env = environment()
    input_send(env, "synthetic predecessor")
    receipt = input_send(env, "synthetic held draft")
    assert receipt.disposition is InputDisposition.DRAFT
    env.input.latch_shutdown()
    assert not env.input.withdraw_draft(object())
    assert env.input.withdraw_draft(receipt.intent)
    assert not env.input.withdraw_draft(receipt.intent)
    assert env.input.draft is None


def test_pending_file_callback_and_cleanup_veto_normal_quit(product, tmp_path, monkeypatch):
    from app.services import emergency_backup
    env = product()
    select(env)
    text = "synthetic pending file save"
    env.window.message_input.setText(text)
    release, started = Event(), Event()
    original = export_body
    def held(path, body):
        started.set()
        assert release.wait(5)
        return original(path, body)
    monkeypatch.setattr(emergency_backup, "export_body", held)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(tmp_path / "pending.txt"), ""))
    env.close.request_close()
    wait_for(lambda: env.store.observe().physically_closed)
    env.p.ux.inspect()
    assert env.p.ux.settle_displayed_draft("save")
    try:
        wait_for(started.is_set)
        assert not env.p.emergency.settled and not env.quit_calls
    finally:
        release.set()
    wait_for(lambda: bool(env.quit_calls))
    assert env.quit_calls == [True] and env.root.qt_disposed


def test_send_rejection_observation_has_reason_without_body(product):
    from app.services.openai_chat_service import OpenAIChatService
    env = product(provider=OpenAIChatService())
    select(env)
    text = "synthetic unauthorized body"
    intent = send(env, text)
    assert intent.receipt.disposition.value == "rejected"
    assert env.p.editor.last_submit_status == ("rejected", "not_ready")
    assert text not in env.window.statusBar().currentMessage()
    assert env.window.message_input.text() == text and rows(env) == []
    env.close.request_close()
    env.p.editor.submit()
    assert env.p.editor.last_submit_status == ("rejected", "closed")


def test_disabled_panel_reports_refusal_without_entering_admission(product):
    env = product()
    env.window.message_input.setText("synthetic not ready")
    env.window.chat_panel.set_accepting_messages(False)
    env.window.send_current_message()
    assert env.p.editor.last_submit_status == ("rejected", "ui_not_ready")
    assert env.p.editor._intent is None and env.provider.calls == [] and rows(env) == []


def test_visible_gui_fake_reply_then_explicit_draft_close(product, monkeypatch):
    from app.services.openai_chat_service import OpenAIChatService
    env = product(provider=OpenAIChatService.offline_fake())
    env.window.show()
    select(env)
    assert env.window.isVisible()
    env.window.message_input.setText("synthetic GUI send")
    env.window.send_button.click()
    wait_for(lambda: bool(rows(env)) and rows(env)[0][1] == "SUCCEEDED")
    wait_for(lambda: env.p.adapter.observe_shutdown().pending_workers == 0)
    assert env.window.message_input.text() == ""
    assert env.p.editor.last_submit_status == ("accepted", None)
    assert env.window.chat_panel._messages[-1].text
    env.window.message_input.setText("synthetic GUI draft for close")
    env.p.ux.request_close()
    assert env.p.ux.dialog.isVisible()
    env.p.ux.begin_close_button.click()
    assert env.close.is_closing and not env.quit_calls
    monkeypatch.setattr(QMessageBox, "question", lambda *_a: QMessageBox.StandardButton.Yes)
    env.p.ux.withdraw_draft_button.click()
    wait_for(lambda: bool(env.quit_calls))
    assert env.root.qt_disposed and env.quit_calls == [True]


@pytest.mark.parametrize("action", ["save", "withdraw"])
def test_persistent_settings_draft_settlement_returns_all_resources(startup_product, tmp_path, monkeypatch, action):
    env = startup_product()
    create_main(env)
    text = "synthetic persistent draft"
    env.window.message_input.setText(text)
    destination = tmp_path / "persistent-draft.txt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(destination), ""))
    monkeypatch.setattr(QMessageBox, "question", lambda *_a: QMessageBox.StandardButton.Yes)
    env.close.request_close()
    env.p.ux.inspect()
    assert env.p.ux.settle_displayed_draft(action)
    wait_for(lambda: bool(env.quit_calls))
    close_startup_product(env)  # observes Store/Settings/file/Qt physical return and owner thread
    if action == "save":
        assert destination.read_text(encoding="utf-8") == text


def test_unbound_no_backup_still_requires_exact_withdrawal(product, monkeypatch):
    from app.services.emergency_files import EmergencyFiles
    monkeypatch.setattr(EmergencyFiles, "publish", lambda *_a, **_k: (_ for _ in ()).throw(OSError("synthetic unavailable backup")))
    env = product()
    text = "synthetic unbound draft without backup"
    env.window.message_input.setText(text)
    revision = env.window.chat_panel.input_revision
    env.close.request_close()
    wait_for(lambda: env.p.emergency.status == "failed")
    assert env.p.emergency.last_file is None and not env.quit_calls
    token = env.p.editor.begin_settlement(revision, text, "withdraw")
    assert token is not None and env.p.editor.complete_settlement(token)
    wait_for(lambda: bool(env.quit_calls))
    assert env.quit_calls == [True]


def test_accepted_clear_failure_cannot_be_settled_as_unsent(product, monkeypatch):
    env = product()
    select(env)
    monkeypatch.setattr(env.window.message_input, "clear", lambda: (_ for _ in ()).throw(RuntimeError("synthetic clear failure")))
    intent = send(env, "synthetic accepted body")
    assert intent.receipt.accepted is not None
    assert env.p.editor.begin_settlement(intent.submission.input_revision,
        intent.submission.user_text, "withdraw") is None


@pytest.mark.parametrize("revision_kind", ["current", "shutdown"])
def test_late_successful_save_cannot_clear_new_text(product, tmp_path, revision_kind):
    env = product()
    select(env)
    text = "synthetic save with delayed callback"
    env.window.message_input.setText(text)
    env.close.request_close()
    revision = env.window.chat_panel.input_revision if revision_kind == "current" else None
    editor = env.p.editor
    token = editor.begin_settlement(revision, text, "save")
    receipt = export_body(tmp_path / "late-success.txt", text)
    env.window.message_input.setText("synthetic later value")
    assert not editor.complete_settlement(token, receipt)
    editor.cancel_settlement(token)
    assert text in [t for _, t in editor.retained_values()]
    assert env.window.message_input.text() == "synthetic later value"
    token = editor.begin_settlement(revision, text, "withdraw")
    assert token is not None and editor.complete_settlement(token)
    assert text not in [t for _, t in editor.retained_values()]
    assert env.window.message_input.text() == "synthetic later value" and not env.quit_calls
