"""S18 global startup preferences and target routing, synthetic data only."""
from pathlib import Path
from types import SimpleNamespace
import json
import socket

import pytest
from PySide6.QtCore import QLockFile
from PySide6.QtWidgets import QDialog, QMessageBox

from app.normal import launch, startup
from app.normal.startup import DESTINATIONS, LastConversation, StartupPreferences, StartupStateError
from app.normal.startup_settings import StartupSettingsPanel
@pytest.fixture(autouse=True)
def no_live_io(monkeypatch):
    def denied(*_args, **_kwargs):
        raise AssertionError("live IO prohibited")
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    import app.s5.credentials as credentials
    monkeypatch.setattr(credentials, "_native_registry", denied)


def preferences(tmp_path):
    return StartupPreferences(tmp_path / "launcher" / "startup.json")


def target(tmp_path, name="synthetic-store", store_id="a" * 32):
    return SimpleNamespace(root=tmp_path / name, store_id=store_id)


def write_record(path, record, encoding="utf-8"):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(record).encode(encoding)
    path.write_bytes(raw)
    return raw


def record(p):
    return json.loads(p.path.read_bytes())


@pytest.mark.parametrize("destination", list(DESTINATIONS))
def test_all_destinations_roundtrip_without_opening_a_store(qapp, tmp_path, destination):
    p = preferences(tmp_path)
    assert p.destination == "home" and p.recent is None and p.last is None
    p.set_destination(destination)
    fresh = StartupPreferences(p.path)
    assert fresh.destination == destination and fresh.recent is None and fresh.last is None
    assert record(p) == {"schema": "puella-startup-v2", "recent": None,
                         "destination": destination, "last": None}
    assert sorted(x.name for x in p.path.parent.iterdir()) == ["startup.json"]


def test_v1_load_is_read_only_and_next_explicit_write_upgrades(qapp, tmp_path):
    p = preferences(tmp_path)
    t = target(tmp_path)
    raw = write_record(p.path, {"schema": "puella-startup-v1",
                               "recent": {"root": str(t.root), "store_id": t.store_id}})
    p.reload()
    assert p.path.read_bytes() == raw and p.destination == "home" and p.last is None
    assert p.recent.root == str(t.root)
    p.set_destination("character_selection")
    assert record(p)["schema"] == "puella-startup-v2"
    assert p.last is None and p.recent.store_id == t.store_id


def test_exact_open_hint_survives_same_target_and_settings_but_not_other_store(qapp, tmp_path):
    p, a, b = preferences(tmp_path), target(tmp_path), target(tmp_path, "other", "b" * 32)
    p.remember_conversation(a, "s1-akari", "1" * 32)
    assert p.last == LastConversation("s1-akari", "1" * 32)
    p.remember(a)
    p.set_destination("last_conversation")
    assert p.last == LastConversation("s1-akari", "1" * 32)
    fresh = StartupPreferences(p.path)
    assert fresh.destination == "last_conversation" and fresh.last == p.last
    p.remember(b)
    assert p.recent.store_id == b.store_id and p.last is None
    p.remember_conversation(b, "s1-hikari", "2" * 32)
    p.forget()
    assert p.recent is None and p.last is None and p.destination == "last_conversation"
    assert StartupPreferences(p.path).destination == "last_conversation"


@pytest.mark.parametrize("bad", [None, True, 42, "", "unknown"])
def test_invalid_destination_never_writes(qapp, tmp_path, bad):
    p = preferences(tmp_path)
    p.set_destination("home")
    before = p.path.read_bytes()
    with pytest.raises(StartupStateError):
        p.set_destination(bad)
    assert p.path.read_bytes() == before and p.destination == "home"


@pytest.mark.parametrize("character,conversation", [("CON", "1" * 32), ("bad/id", "1" * 32),
    (None, "1" * 32), ("s1-akari", "not-an-id"), ("s1-akari", True)])
def test_invalid_exact_hint_is_refused_without_touching_saved_state(qapp, tmp_path, character, conversation):
    p = preferences(tmp_path)
    p.set_destination("last_character_main")
    before = p.path.read_bytes()
    with pytest.raises(StartupStateError):
        p.remember_conversation(target(tmp_path), character, conversation)
    assert p.path.read_bytes() == before and p.last is None and p.recent is None


@pytest.mark.parametrize("kind", ["unknown_field", "bad_destination", "last_without_recent",
    "bad_character", "bad_conversation", "last_extra", "duplicate", "bom", "utf16", "oversize"])
def test_invalid_v2_keeps_original_until_explicit_forget(qapp, tmp_path, kind):
    p = preferences(tmp_path)
    t = target(tmp_path)
    value = {"schema": "puella-startup-v2",
        "recent": {"root": str(t.root), "store_id": t.store_id},
        "destination": "last_conversation",
        "last": {"character_id": "s1-akari", "conversation_id": "1" * 32}}
    if kind == "unknown_field": value["api_enabled"] = True
    elif kind == "bad_destination": value["destination"] = False
    elif kind == "last_without_recent": value["recent"] = None
    elif kind == "bad_character": value["last"]["character_id"] = "../invalid"
    elif kind == "bad_conversation": value["last"]["conversation_id"] = "missing"
    elif kind == "last_extra": value["last"]["authority"] = "unrecognized"
    raw = json.dumps(value).encode("utf-8")
    if kind == "duplicate":
        raw = raw[:-1] + b', "destination":"home"}'
    elif kind == "bom":
        raw = json.dumps(value).encode("utf-8-sig")
    elif kind == "utf16":
        raw = json.dumps(value).encode("utf-16")
    elif kind == "oversize":
        raw = b" " * 16384 + raw
    p.path.parent.mkdir()
    p.path.write_bytes(raw)
    p.reload()
    assert p.warning and p.recent is None and p.last is None and p.destination == "home"
    with pytest.raises(StartupStateError):
        p.set_destination("home")
    assert p.path.read_bytes() == raw
    p.forget()
    assert not p.warning and p.recent is None and p.last is None
    assert record(p)["schema"] == "puella-startup-v2"


def test_new_fields_are_covered_by_revision_and_process_lock(qapp, tmp_path):
    p, stale = preferences(tmp_path), preferences(tmp_path)
    p.remember_conversation(target(tmp_path), "s1-akari", "1" * 32)
    before = p.path.read_bytes()
    with pytest.raises(StartupStateError, match="startup_changed"):
        stale.set_destination("last_conversation")
    assert p.path.read_bytes() == before
    lock = QLockFile(str(p.path) + ".lock")
    lock.setStaleLockTime(0)
    assert lock.tryLock(0)
    try:
        with pytest.raises(StartupStateError, match="startup_busy"):
            p.set_destination("last_character_main")
    finally:
        lock.unlock()
    assert p.path.read_bytes() == before and p.last.conversation_id == "1" * 32


def test_publish_failure_keeps_destination_and_exact_hint(qapp, tmp_path, monkeypatch):
    p = preferences(tmp_path)
    p.remember_conversation(target(tmp_path), "s1-akari", "1" * 32)
    before = p.path.read_bytes()
    original = Path.replace
    def fail(path, destination):
        if destination == p.path:
            raise OSError("synthetic publication failure")
        return original(path, destination)
    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(StartupStateError, match="startup_save_unconfirmed"):
        p.set_destination("last_conversation")
    assert p.path.read_bytes() == before and p.destination == "home"
    assert p.last.conversation_id == "1" * 32


def test_read_only_reload_observes_publication_return_loss(qapp, tmp_path, monkeypatch):
    p = preferences(tmp_path)
    p.remember_conversation(target(tmp_path), "s1-akari", "1" * 32)
    original_read, original_replace = startup._read_state, Path.replace
    published = [False]
    def publish(path, destination):
        result = original_replace(path, destination)
        if destination == p.path:
            published[0] = True
        return result
    def lose_return(path):
        if published[0] and path == p.path:
            published[0] = False
            raise OSError("synthetic return loss")
        return original_read(path)
    monkeypatch.setattr(Path, "replace", publish)
    monkeypatch.setattr(startup, "_read_state", lose_return)
    with pytest.raises(StartupStateError, match="startup_save_unconfirmed"):
        p.set_destination("last_conversation")
    assert p.destination == "home" and record(p)["destination"] == "last_conversation"
    written = p.path.read_bytes()
    p.reload()
    assert p.path.read_bytes() == written
    assert p.destination == "last_conversation" and p.last.conversation_id == "1" * 32


def test_settings_panel_saves_only_next_launch_and_has_no_target_action(qapp, tmp_path):
    p = preferences(tmp_path)
    panel = StartupSettingsPanel(p)
    try:
        panel.destination_box.setCurrentIndex(panel.destination_box.findData("last_conversation"))
        assert panel.save()
        assert p.destination == "last_conversation" and p.recent is None and p.last is None
        assert "次回起動" in panel.message.text()
        assert not (tmp_path / "synthetic-store").exists()
    finally:
        panel.close()


def test_settings_panel_preserves_failed_draft_and_explicit_reload_resolves_conflict(qapp, tmp_path):
    p = preferences(tmp_path)
    p.set_destination("home")
    panel = StartupSettingsPanel(p)
    try:
        other = StartupPreferences(p.path)
        other.set_destination("last_character_main")
        before = p.path.read_bytes()
        panel.destination_box.setCurrentIndex(panel.destination_box.findData("last_conversation"))
        assert not panel.save()
        assert panel.destination_box.currentData() == "last_conversation"
        assert not panel.save_button.isEnabled() and panel.reload_button.isEnabled()
        assert p.path.read_bytes() == before and "確認できません" in panel.message.text()
        assert panel.reload()
        assert p.path.read_bytes() == before
        assert panel.destination_box.currentData() == "last_character_main"
        assert panel.save_button.isEnabled()
    finally:
        panel.close()


def test_settings_panel_none_never_resolves_or_reads_global_settings(qapp, monkeypatch):
    def denied(*_args, **_kwargs):
        pytest.fail("CLI-isolated settings access")
    monkeypatch.setattr(startup, "default_startup_path", denied)
    panel = StartupSettingsPanel(None)
    try:
        assert not panel.save_button.isEnabled() and not panel.reload_button.isEnabled()
        assert not panel.save() and not panel.reload()
    finally:
        panel.close()


def test_launch_home_can_save_startup_without_selecting_a_store(qapp, tmp_path):
    p = preferences(tmp_path)
    dialog = launch.LaunchDialog(p)
    try:
        dialog.destination_box.setCurrentIndex(dialog.destination_box.findData("character_selection"))
        dialog.save_destination_button.click()
        assert p.destination == "character_selection" and dialog.action is None
        assert dialog.result() == QDialog.DialogCode.Rejected
    finally:
        dialog.close()


@pytest.mark.parametrize("destination", list(DESTINATIONS))
def test_initial_target_routes_use_same_confirmed_store_without_creating(qapp, tmp_path, monkeypatch, destination):
    p, t = preferences(tmp_path), target(tmp_path)
    p.remember_conversation(t, "s1-akari", "1" * 32)
    p.set_destination(destination)
    calls = []
    monkeypatch.setattr(launch, "choose_target", lambda parent=None, preferences=None: calls.append("manual") or t)
    monkeypatch.setattr(launch.NormalTarget, "prepare", lambda path, create=False:
        calls.append(("prepare", path, create)) or t)
    chosen, route = launch.choose_initial_target(preferences=p)
    assert chosen is t
    if destination == "home":
        assert route == "conversation" and calls == ["manual"]
    else:
        assert route == destination and calls == [("prepare", str(t.root), False)]


@pytest.mark.parametrize("problem", ["no_history", "invalid_record", "missing", "replaced", "unavailable"])
def test_failed_initial_reference_requires_manual_selection_and_never_opens_another_chat(qapp, tmp_path, monkeypatch, problem):
    p, t = preferences(tmp_path), target(tmp_path)
    p.set_destination("last_conversation")
    if problem not in ("no_history", "invalid_record", "unavailable"):
        p.remember_conversation(t, "s1-akari", "1" * 32)
    if problem == "invalid_record":
        p.path.write_bytes(b"{synthetic broken")
        p.reload()
    if problem == "unavailable":
        p.available, p.warning = False, "startup_location_unavailable"
    before = p.path.read_bytes()
    warnings, manual = [], []
    monkeypatch.setattr(QMessageBox, "warning", lambda *_a: warnings.append(True))
    def prepare(path, create=False):
        assert not create
        if problem == "missing":
            raise OSError("synthetic missing")
        return target(tmp_path, store_id="b" * 32)
    monkeypatch.setattr(launch.NormalTarget, "prepare", prepare)
    monkeypatch.setattr(launch, "choose_target", lambda parent=None, preferences=None:
        manual.append(True) or t)
    chosen, route = launch.choose_initial_target(preferences=p)
    assert chosen is t and route == "character_selection"
    assert warnings == [True] and manual == [True] and p.path.read_bytes() == before


def test_initial_target_without_preferences_remains_manual(qapp, tmp_path, monkeypatch):
    t, calls = target(tmp_path), []
    monkeypatch.setattr(launch, "choose_target", lambda parent=None, preferences=None:
        calls.append(preferences) or t)
    assert launch.choose_initial_target(preferences=None) == (t, "conversation")
    assert calls == [None]


def test_append_during_settings_read_cannot_hide_unrecognized_trailing_data(qapp, tmp_path, monkeypatch):
    p = preferences(tmp_path)
    p.set_destination("last_conversation")
    original, appended = Path.open, [False]
    class ConcurrentReader:
        def __init__(self, stream):
            self.stream = stream
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.stream.close()
        def read(self, size=-1):
            chunk = self.stream.read(size)
            if not appended[0] and chunk:
                appended[0] = True
                with original(p.path, "ab") as other:
                    other.write(b'{"unrecognized":"synthetic concurrent edit"}')
            return chunk
    def open_path(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        return ConcurrentReader(result) if path == p.path and args and args[0] == "rb" else result
    monkeypatch.setattr(Path, "open", open_path)
    loaded = StartupPreferences(p.path)
    assert appended[0] and loaded.warning and loaded.recent is None
    raw = p.path.read_bytes()
    with pytest.raises(StartupStateError):
        loaded.set_destination("home")
    assert p.path.read_bytes() == raw


def test_launcher_refreshes_recent_controls_after_read_only_reload(qapp, tmp_path):
    p = preferences(tmp_path)
    t = target(tmp_path)
    p.remember(t)
    dialog = launch.LaunchDialog(p)
    try:
        assert dialog.resume_button.isEnabled()
        other = StartupPreferences(p.path)
        other.forget()
        before = p.path.read_bytes()
        dialog.settings_panel.reload_button.click()
        assert p.path.read_bytes() == before and not dialog.resume_button.isEnabled()
        assert "未登録" in dialog.recent_path.text()
        assert "確認しました" in dialog.settings_panel.message.text()
        p.path.write_bytes(b"{synthetic damaged")
        dialog.settings_panel.reload_button.click()
        assert dialog.forget_button.isEnabled() and not dialog.resume_button.isEnabled()
        assert not dialog.settings_panel.save_button.isEnabled()
        assert p.path.read_bytes() == b"{synthetic damaged"
    finally:
        dialog.close()
