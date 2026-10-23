"""P2: Input draftと別のeditor/frozen本文をそれぞれexactに明示解決する。"""
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtWidgets import QFileDialog, QMessageBox

from app.services.emergency_files import EmergencyFiles, _native_path
from app.services.input_admission import InputDisposition
from test_product_composition import product, select, send, wait_for
from test_persistent_startup import startup_product, create_main, close_startup_product


ORIGINAL = "synthetic retained input draft"
SPACE = "   "
OTHER = "synthetic different late draft"


def held_draft(product):
    entered, release = Event(), Event()
    def hook(event):
        if event == "before_initial_insert" and not release.is_set():
            entered.set()
            assert release.wait(6)
    env = product(hook=hook)
    select(env)
    try:
        first = send(env, "synthetic predecessor")
        wait_for(entered.is_set)
        draft = send(env, ORIGINAL)
        assert draft.receipt.disposition is InputDisposition.DRAFT
    except BaseException:
        release.set()
        raise
    return env, first, draft, release


def choose(env, identity):
    ux = env.p.ux
    ux.inspect()
    index = next(i for i, body in enumerate(ux._dialog_bodies) if body.identity == identity)
    ux.body_choice.setCurrentIndex(index)
    ux.refresh()
    assert ux._displayed_body.identity == identity
    return ux


def resolve(env, identity, action, tmp_path, monkeypatch, number=0):
    ux = choose(env, identity)
    displayed = ux._displayed_body
    destination = tmp_path / f"explicit-{number}.txt"
    def consent(_parent, _title, message, _buttons, default):
        assert default == QMessageBox.StandardButton.No and displayed.label in message
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", consent)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(destination), ""))
    button = ux.save_draft_button if action == "save" else ux.withdraw_draft_button
    assert button.isEnabled()
    assert ux.settle_displayed_draft(action)
    wait_for(lambda: env.p.editor._settlement is None)
    if action == "save":
        assert destination.read_bytes() == displayed.text.encode("utf-8")


@pytest.mark.parametrize("replacement", ["", SPACE], ids=["empty", "whitespace"])
def test_astra_p2_counterexamples_resolve_original_and_remaining_editor(product, monkeypatch, tmp_path, replacement):
    # Astra review_input_draft_probe_v2's two failing scenarios, now with the
    # repaired expectation: each selected owner can actually finish its duty.
    env, first, draft, release = held_draft(product)
    try:
        env.window.message_input.setText(replacement)
        assert env.p.admission.draft is draft
    finally:
        release.set()
    wait_for(lambda: first.receipt.accepted.execution.retired)
    env.close.request_close()
    resolve(env, ("input", draft), "withdraw", tmp_path, monkeypatch)
    assert env.p.admission.draft is None
    if replacement:
        assert not env.quit_calls
        assert replacement in [text for _, text in env.p.editor.retained_values()]
        resolve(env, ("editor", None), "withdraw", tmp_path, monkeypatch)
    wait_for(lambda: bool(env.quit_calls))
    assert env.quit_calls == [True] and env.root.qt_disposed


@pytest.mark.parametrize("variant", ["empty", "whitespace", "different", "same_text_new_revision", "matching"])
@pytest.mark.parametrize("input_first", [False, True])
@pytest.mark.parametrize("action", ["save", "withdraw"])
def test_each_exact_draft_resolves_in_either_order(product, monkeypatch, tmp_path, variant, input_first, action):
    env, first, draft, release = held_draft(product)
    try:
        if variant != "matching":
            env.window.message_input.setText("" if variant == "empty" else SPACE)
            assert env.p.admission.draft is draft
    finally:
        release.set()
    wait_for(lambda: first.receipt.accepted.execution.retired)
    env.close.request_close()
    if variant in ("different", "same_text_new_revision"):
        env.window.message_input.setText(OTHER if variant == "different" else ORIGINAL)
    assert not env.window.message_input.isEnabled()
    retained = env.p.editor.retained_values()
    identity = (("input", draft) if input_first or not retained else ("editor", retained[0][0]))
    resolve(env, identity, action, tmp_path, monkeypatch)
    if variant in ("whitespace", "different", "same_text_new_revision"):
        assert not env.quit_calls
        if input_first:
            assert env.p.admission.draft is None and env.p.editor.retained_values() == retained
        else:
            assert env.p.admission.draft is draft
            assert env.p.admission.draft.submission.user_text == ORIGINAL
    # Every remaining source is selected and confirmed separately. Equal
    # revision/body/target aliases may be settled by the same exact consent.
    number = 1
    while env.p.admission.draft is not None or env.p.editor.retained_values():
        remaining = env.p.admission.draft
        identity = (("input", remaining) if remaining is not None else
                    ("editor", env.p.editor.retained_values()[0][0]))
        resolve(env, identity, action, tmp_path, monkeypatch, number)
        number += 1
        assert number <= 5
    wait_for(lambda: bool(env.quit_calls))
    assert env.root.qt_disposed and env.quit_calls == [True]
    assert env.store.observe().physically_closed and env.p.emergency.settled
    assert env.provider.calls == []


@pytest.mark.parametrize("fault", ["partial", "close_unknown", "return_loss"])
def test_input_file_failure_preserves_both_owners_and_backup(product, monkeypatch, tmp_path, fault):
    import builtins
    from app.services import emergency_backup
    env, first, draft, release = held_draft(product)
    try:
        env.window.message_input.setText(SPACE)
    finally:
        release.set()
    wait_for(lambda: first.receipt.accepted.execution.retired)
    env.close.request_close()
    wait_for(lambda: env.p.emergency.status == "saved")
    backup = env.p.emergency.last_file
    before = Path(_native_path(backup)).read_bytes()
    destination = tmp_path / "fault.txt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(destination), ""))
    native_open = builtins.open
    class FaultFile:
        def __init__(self, stream): self.stream = stream
        def __enter__(self): self.stream.__enter__(); return self
        def __getattr__(self, name): return getattr(self.stream, name)
        def write(self, raw): return self.stream.write(raw[:-1] if fault == "partial" else raw)
        def __exit__(self, *args):
            result = self.stream.__exit__(*args)
            if fault == "close_unknown": raise OSError("synthetic close result unknown")
            return result
    def fault_open(name, mode="r", *args, **kwargs):
        stream = native_open(name, mode, *args, **kwargs)
        return FaultFile(stream) if str(name).endswith("fault.txt") and mode == "xb" else stream
    if fault == "return_loss":
        export = emergency_backup.export_body
        def lost(*args):
            export(*args)
            raise OSError("synthetic return loss after readback")
        monkeypatch.setattr(emergency_backup, "export_body", lost)
    else:
        monkeypatch.setattr(builtins, "open", fault_open)
    ux = choose(env, ("input", draft))
    assert ux.settle_displayed_draft("save")
    wait_for(lambda: env.p.editor._settlement is None)
    assert env.p.admission.draft is draft and not env.quit_calls
    assert SPACE in [t for _, t in env.p.editor.retained_values()]
    assert Path(_native_path(backup)).read_bytes() == before
    assert destination.exists()  # partial/UNKNOWN/existing file is not success
    assert EmergencyFiles(env.p.emergency._files_root).read(backup)["entries"]


def test_resolved_drafts_still_wait_for_predecessor_cleanup(product, monkeypatch, tmp_path):
    env, first, draft, release = held_draft(product)
    try:
        env.window.message_input.setText(SPACE)
        env.close.request_close()
        resolve(env, ("editor", None), "withdraw", tmp_path, monkeypatch)
        assert env.p.admission.draft is draft and not env.quit_calls
        resolve(env, ("input", draft), "withdraw", tmp_path, monkeypatch)
        assert env.p.editor.settled and env.p.admission.draft is None
        assert not env.quit_calls and not env.store.observe().physically_closed
    finally:
        release.set()
    wait_for(lambda: bool(env.quit_calls))
    assert first.receipt.accepted.execution.retired and env.root.qt_disposed


@pytest.mark.parametrize("mutation", ["display", "edit", "selection", "reentry"])
def test_input_confirmation_is_exact_and_reentrant_safe(product, monkeypatch, tmp_path, mutation):
    env, first, draft, release = held_draft(product)
    try:
        env.window.message_input.setText(SPACE)
    finally:
        release.set()
    wait_for(lambda: first.receipt.accepted.execution.retired)
    if mutation != "selection":
        env.close.request_close()
    ux = choose(env, ("input", draft))
    def confirm(*_a):
        if mutation == "display":
            ux.body_choice.setCurrentIndex(0)
        elif mutation == "edit":
            env.window.message_input.setText(OTHER)
        elif mutation == "selection":
            before = env.p.binding.selection
            assert before is not None
            env.window.clear_conversation()
            assert env.p.binding.selection is not before
        else:
            assert not ux.settle_displayed_draft("withdraw")
            return QMessageBox.StandardButton.No
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", confirm)
    assert not ux.settle_displayed_draft("withdraw")
    assert env.p.admission.draft is draft and not env.quit_calls
    assert SPACE in [t for _, t in env.p.editor.retained_values()]


def test_late_input_file_callback_cannot_release_changed_editor_or_input(product, monkeypatch, tmp_path):
    from app.services import emergency_backup
    env, first, draft, release = held_draft(product)
    try:
        env.window.message_input.setText(SPACE)
    finally:
        release.set()
    wait_for(lambda: first.receipt.accepted.execution.retired)
    env.close.request_close()
    started, returned = Event(), Event()
    export = emergency_backup.export_body
    def held(path, body):
        started.set()
        assert returned.wait(6)
        return export(path, body)
    monkeypatch.setattr(emergency_backup, "export_body", held)
    destination = tmp_path / "late.txt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(destination), ""))
    ux = choose(env, ("input", draft))
    assert ux.settle_displayed_draft("save")
    try:
        wait_for(started.is_set)
        env.window.message_input.setText(OTHER)
        assert not ux.settle_displayed_draft("withdraw")
        assert not env.quit_calls
    finally:
        returned.set()
    wait_for(lambda: env.p.editor._settlement is None)
    assert destination.read_bytes() == ORIGINAL.encode("utf-8")
    assert env.p.admission.draft is draft and not env.quit_calls
    assert {text for _, text in env.p.editor.retained_values()} == {SPACE, OTHER}
    resolve(env, ("input", draft), "withdraw", tmp_path, monkeypatch)
    assert env.p.editor.retained_values() and not env.quit_calls


def test_equal_revision_and_text_with_other_frozen_target_remain_separate(product, monkeypatch, tmp_path):
    env, first, draft, release = held_draft(product)
    release.set()
    wait_for(lambda: first.receipt.accepted.execution.retired)
    env.close.request_close()
    # Synthetic independent frozen custody: equal bytes/revision do not grant
    # consent for another original conversation. No native target is retargeted.
    editor = env.p.editor
    original = editor._protection_targets[None]
    editor._protection_targets[None] = (*original[:2], "b" * 32)
    resolve(env, ("input", draft), "withdraw", tmp_path, monkeypatch)
    assert env.p.admission.draft is None and not env.quit_calls
    assert editor.retained_values() == ((None, ORIGINAL),)
    resolve(env, ("editor", None), "withdraw", tmp_path, monkeypatch)
    wait_for(lambda: bool(env.quit_calls))
    assert env.root.qt_disposed and env.quit_calls == [True]


@pytest.mark.parametrize("action", ["save", "withdraw"])
def test_persistent_frozen_and_input_owners_return_settings_and_qt(startup_product, monkeypatch, tmp_path, action):
    entered, release = Event(), Event()
    def hook(event):
        if event == "before_initial_insert" and not release.is_set():
            entered.set()
            assert release.wait(6)
    env = startup_product(hook=hook)
    create_main(env)
    first = send(env, "synthetic predecessor")
    try:
        wait_for(entered.is_set)
        draft = send(env, ORIGINAL)
        env.window.message_input.setText(SPACE)
    finally:
        release.set()
    wait_for(lambda: first.receipt.accepted.execution.retired)
    env.close.request_close()
    resolve(env, ("input", draft), action, tmp_path, monkeypatch)
    assert not env.quit_calls and env.p.editor.retained_values()
    resolve(env, ("editor", None), action, tmp_path, monkeypatch, 1)
    wait_for(lambda: bool(env.quit_calls))
    close_startup_product(env)
