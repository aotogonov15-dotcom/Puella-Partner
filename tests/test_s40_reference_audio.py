from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Event
import wave

import pytest
from PySide6.QtWidgets import QFileDialog, QMessageBox

from app.normal import backup, reference_audio as references
from app.normal.storage import NormalStore, NormalTarget
from test_normal_window import gui, no_live_io
from test_s1_gui import wait


AKARI = "s1-akari"
HIKARI = "s1-hikari"


def make_wav(path, seconds=1, width=2):
    rate = 8000
    with wave.open(str(path), "wb") as output:
        output.setparams((1, width, rate, 0, "NONE", "not compressed"))
        output.writeframes(bytes(rate * width * seconds))
    return path


@pytest.fixture
def store(tmp_path):
    store = NormalStore(NormalTarget.prepare(tmp_path / "normal", create=True))
    store.open()
    try:
        yield store
    finally:
        assert store.close()


def test_registration_replacement_and_stale_confirmation(store, tmp_path):
    first = make_wav(tmp_path / "original.wav")
    second = make_wav(tmp_path / "replacement.wav", seconds=2)
    root = store.target.root
    saved = root / references.DIRECTORY / (AKARI + ".wav")
    assert store.save_reference_audio(AKARI, first, None).outcome == "complete"
    expected = references.reference_audio(root, AKARI, confirm=True)
    assert expected.seconds == 1 and references.reference_audio(root, HIKARI) is None
    assert store.save_reference_audio(AKARI, second, None).code == "reference_changed"
    assert saved.read_bytes() == first.read_bytes()
    assert store.save_reference_audio(AKARI, second, expected).outcome == "complete"
    assert store.save_reference_audio(AKARI, first, expected).code == "reference_changed"
    assert saved.read_bytes() == second.read_bytes()
    assert references.reference_audio(root, AKARI).seconds == 2
    assert list(saved.parent.iterdir()) == [saved]


@pytest.mark.parametrize("problem", ["wrong-format", "too-long", "hardlink", "outside-character"])
def test_invalid_references_leave_the_registered_audio_unchanged(store, tmp_path, problem):
    first = make_wav(tmp_path / "original.wav")
    assert store.save_reference_audio(AKARI, first, None).outcome == "complete"
    existing = references.reference_audio(store.target.root, AKARI, confirm=True)
    source = tmp_path / "invalid.wav"
    character = AKARI
    if problem == "wrong-format":
        make_wav(source, width=1)
    elif problem == "too-long":
        make_wav(source, seconds=31)
    elif problem == "hardlink":
        make_wav(tmp_path / "another.wav", seconds=2)
        os.link(tmp_path / "another.wav", source)
    else:
        make_wav(source)
        character = "../outside"
    assert store.save_reference_audio(character, source, existing).outcome == "rejected"
    assert references.reference_audio(store.target.root, AKARI, confirm=True) == existing


@pytest.mark.parametrize("source", [r"\\no-network.invalid\share\test.wav", r"C:\NUL.wav",
                                    r"C:\one.wav:stream.wav", r"\\?\C:\one.wav"])
def test_windows_alias_is_refused_before_any_source_lookup(monkeypatch, source):
    def unexpected(*_):
        pytest.fail("Windows alias must be refused before filesystem access")
    monkeypatch.setattr(backup, "_absolute", unexpected)
    with pytest.raises(ValueError):
        references._local_wav(source)


def test_same_size_changed_content_with_original_mtime_is_not_replaced(store, tmp_path):
    first = make_wav(tmp_path / "original.wav")
    second = make_wav(tmp_path / "replacement.wav", seconds=2)
    root = store.target.root
    assert store.save_reference_audio(AKARI, first, None).outcome == "complete"
    current = references.reference_audio(root, AKARI, confirm=True)
    saved = root / references.DIRECTORY / (AKARI + ".wav")
    times = saved.stat()
    changed = saved.read_bytes()[:-1] + b"\x01"
    saved.write_bytes(changed)
    os.utime(saved, ns=(times.st_atime_ns, times.st_mtime_ns))
    assert store.save_reference_audio(AKARI, second, current).code == "reference_changed"
    assert saved.read_bytes() == changed


@pytest.mark.parametrize("race", ["prior-replaced", "new-collision", "publish-failed"])
def test_replacement_never_overwrites_a_competing_file_and_blocks_export(store, tmp_path, monkeypatch, race):
    first = make_wav(tmp_path / "original.wav")
    second = make_wav(tmp_path / "replacement.wav", seconds=2)
    root = store.target.root
    assert store.save_reference_audio(AKARI, first, None).outcome == "complete"
    current = references.reference_audio(root, AKARI, confirm=True)
    target = root / references.DIRECTORY / (AKARI + ".wav")
    competitor = make_wav(tmp_path / "competing.wav", seconds=3)
    competitor_bytes = competitor.read_bytes()
    move = references._move_exclusive

    def racing_move(source, destination):
        if source == target and race == "prior-replaced":
            os.replace(competitor, target)
        if destination == target:
            if race == "publish-failed":
                raise OSError("synthetic uncertain publication")
            if race == "new-collision":
                os.rename(competitor, target)
        return move(source, destination)

    monkeypatch.setattr(references, "_move_exclusive", racing_move)
    result = store.save_reference_audio(AKARI, second, current)
    assert result == references.ReferenceResult("unknown", "reference_unknown")
    guard = target.with_name("." + AKARI + ".pending")
    assert (guard / "previous.wav").read_bytes() == (competitor_bytes if race == "prior-replaced" else first.read_bytes())
    assert not (guard / "incoming.tmp").exists()
    if race == "new-collision":
        assert target.read_bytes() == competitor_bytes
    else:
        assert not target.exists()
    with pytest.raises(ValueError, match="reference_unknown"):
        references.reference_audio(root, AKARI)
    included = tmp_path / "blocked"
    assert store.create_backup(included, True).code == "backup_reference_unconfirmed"
    assert not included.exists()
    assert store.create_backup(tmp_path / "text").outcome == "complete"


def test_text_backup_remains_v1_and_opt_in_restores_the_exact_managed_wav(store, tmp_path):
    source = make_wav(tmp_path / "external-with-private-name.wav")
    assert store.save_reference_audio(HIKARI, source, None).outcome == "complete"
    source.unlink()
    text, included, restored = (tmp_path / part for part in ("text", "with-audio", "restored"))
    assert store.create_backup(text).reference_count == 0
    assert json.loads((text / "manifest.json").read_text())["version"] == 1
    assert not (text / "data" / references.DIRECTORY).exists()
    assert store.create_backup(included, True).reference_count == 1
    assert backup.verify_backup(included).reference_count == 1
    assert json.loads((included / "manifest.json").read_text())["version"] == 2
    assert store.restore_backup(included, restored).reference_count == 1
    relative = Path(references.DIRECTORY) / (HIKARI + ".wav")
    assert (restored / relative).read_bytes() == (included / "data" / relative).read_bytes()
    assert (restored / relative).read_bytes() == (store.target.root / relative).read_bytes()
    assert "external-with-private-name" not in (included / "manifest.json").read_text()
    assert backup.restore_backup(included, restored).code == "backup_destination_exists"


@pytest.mark.parametrize("filename", ["other.wav", "S1-AKARI.wav"])
def test_disallowed_binding_is_never_written_to_backup_destination(store, tmp_path, filename):
    managed = store.target.root / references.DIRECTORY
    managed.mkdir()
    make_wav(managed / filename)
    destination = tmp_path / "audio-backup"
    assert store.create_backup(destination, True).code == "backup_reference_invalid"
    assert not destination.exists()
    assert store.create_backup(destination).outcome == "complete"


def test_case_alias_cannot_register_or_disappear_from_an_inclusive_backup(store, tmp_path):
    directory = store.target.root / "Reference_Audio"
    directory.mkdir()
    external = make_wav(tmp_path / "source.wav")
    assert store.save_reference_audio(AKARI, external, None).outcome == "rejected"
    with pytest.raises(ValueError):
        references.reference_audio(store.target.root, AKARI)
    assert not list(directory.iterdir())
    assert store.create_backup(tmp_path / "included", True).code == "backup_reference_invalid"
    assert store.create_backup(tmp_path / "text").outcome == "complete"


@pytest.mark.parametrize("phase", ["backup", "restore"])
def test_changed_reference_bytes_are_not_written_out_even_in_a_partial_destination(store, tmp_path, monkeypatch, phase):
    external = make_wav(tmp_path / "source.wav")
    assert store.save_reference_audio(AKARI, external, None).outcome == "complete"
    included = tmp_path / "included"
    if phase == "restore":
        assert store.create_backup(included, True).outcome == "complete"
    copy_payload = backup._copy_payload

    def mutate(source, destination, name, record):
        if name.startswith(references.DIRECTORY + "/"):
            (source / name).write_bytes(bytes(record["size"]))
        return copy_payload(source, destination, name, record)

    monkeypatch.setattr(backup, "_copy_payload", mutate)
    destination = tmp_path / "interrupted"
    result = (store.create_backup(destination, True) if phase == "backup"
              else store.restore_backup(included, destination))
    assert result.outcome == "partial" and result.code == "backup_source_changed"
    assert not list(destination.rglob("*.wav"))
    assert not (destination / ("manifest.json" if phase == "backup" else backup.MARKER)).exists()


def test_valid_hash_does_not_make_invalid_wav_a_valid_restore(store, tmp_path):
    source = make_wav(tmp_path / "source.wav")
    assert store.save_reference_audio(AKARI, source, None).outcome == "complete"
    included, restored = tmp_path / "included", tmp_path / "restored"
    assert store.create_backup(included, True).outcome == "complete"
    relative = references.DIRECTORY + "/" + AKARI + ".wav"
    raw = b"synthetic broken WAV"
    (included / "data" / relative).write_bytes(raw)
    manifest_path = included / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][relative] = {"size": len(raw), "sha256": sha256(raw).hexdigest()}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert backup.verify_backup(included).code == "backup_reference_invalid"
    assert backup.restore_backup(included, restored).code == "backup_reference_invalid"
    assert not restored.exists()


def test_gui_register_replace_and_reopen_restored_data(qapp, gui, tmp_path, monkeypatch):
    first = make_wav(tmp_path / "sample-a.wav")
    second = make_wav(tmp_path / "sample-b.wav", seconds=2)
    inputs = iter((first, second, second, first))
    confirmations = iter((QMessageBox.Yes, QMessageBox.Yes, QMessageBox.Cancel, QMessageBox.Yes))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(next(inputs)), ""))
    monkeypatch.setattr(QMessageBox, "exec", lambda _: next(confirmations))
    controller, window = gui(mode="http-offline")
    window.show()
    assert controller.selected_character_id == AKARI

    def choose(seconds):
        assert window.reference_button.isEnabled() and window._choose_reference_audio()
        wait(qapp, lambda: not controller.protection_busy)
        assert f"{seconds:.2f}秒" in window.reference_status.text()
        assert "この音源の合成・再生は無効" in window.reference_status.text()

    choose(1)
    choose(2)
    assert not window._choose_reference_audio()  # Cancelled replacement.
    assert controller.select_character(HIKARI)
    wait(qapp, lambda: controller.state == "idle" and controller.selected_character_id == HIKARI)
    assert "未登録" in window.reference_status.text()
    choose(1)

    assert window.open_data_protection()
    dialog = window._data_dialog
    assert not dialog.include_references.isChecked()
    dialog.include_references.setChecked(True)
    included, restored = tmp_path / "included", tmp_path / "restored"
    monkeypatch.setattr(dialog, "_new_destination", lambda *_: str(included))
    dialog.backup_button.click()
    wait(qapp, lambda: not dialog.busy and dialog.last_result is not None)
    assert "参照音源 2件" in dialog.status.text()
    assert dialog.start("restore_backup", included, restored)
    wait(qapp, lambda: not dialog.busy and dialog.last_result is not None)
    assert dialog.last_result.outcome == "complete" and "参照音源 2件" in dialog.status.text()
    dialog.reject()
    controller.begin_close()
    wait(qapp, lambda: controller.state == "closed")
    reopened, restored_window = gui(mode="http-offline", target=NormalTarget.prepare(restored), empty=True)
    assert not reopened.audio.enabled and not reopened.api_enabled
    for character_id, seconds in ((AKARI, 2), (HIKARI, 1)):
        if reopened.selected_character_id != character_id:
            assert reopened.select_character(character_id)
            wait(qapp, lambda: reopened.state == "idle" and reopened.selected_character_id == character_id)
        assert f"{seconds:.2f}秒" in restored_window.reference_status.text()


def test_storage_job_blocks_switch_backup_and_close_until_import_returns(qapp, gui, tmp_path, monkeypatch):
    source = make_wav(tmp_path / "source.wav")
    controller, _ = gui()
    entered, release = Event(), Event()
    gui.releases.append(release)
    save = references.save_reference

    def blocked(*args):
        entered.set()
        assert release.wait(5)
        return save(*args)

    monkeypatch.setattr(references, "save_reference", blocked)
    assert controller.register_reference_audio(AKARI, source, None)
    wait(qapp, entered.is_set)
    assert not controller.select_character(HIKARI)
    assert not controller.protect_data("create_backup", tmp_path / "too-early")
    controller.begin_close()
    assert controller.protection_busy and not controller.storage.physically_closed
    release.set()
    wait(qapp, lambda: controller.state == "closed")
    assert controller.storage.physically_closed
