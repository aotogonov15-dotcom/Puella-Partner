"""Fresh-process normal entry exercise; credentials and HTTP are synthetic only."""
import argparse
import builtins
import contextlib
import hashlib
import importlib.abc
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
from time import monotonic

parser = argparse.ArgumentParser()
parser.add_argument("scenario")
parser.add_argument("data_dir")
args = parser.parse_args()
root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
target = Path(args.data_dir)
state = dict(native_registry_attempts=0, network_attempts=0, credential_file_reads=0,
    credential_environment_lookups=0, forbidden_imports=0, source_allocations=0,
    registry_reads=0, registry_closes=0, backend_allocations=0)
phase = "imports"


class DenyUnsafeImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "winreg":
            state["native_registry_attempts"] += 1
            raise AssertionError("native_registry_forbidden")
        denied = ("openai", "torch", "app.smoke", "app.main", "app.main_window",
            "app.product_composition", "app.services.conversation_store",
            "app.services.product_persistence", "app.services.openai_chat_service",
            "app.services.tts_service", "app.services.emergency_files", "app.services.recovery")
        if any(fullname == name or fullname.startswith(name + ".") for name in denied):
            state["forbidden_imports"] += 1
            raise AssertionError("legacy_sdk_or_tts_forbidden")


sys.meta_path.insert(0, DenyUnsafeImports())


def audit(event, arguments):
    if event.startswith("winreg.") or (event == "ctypes.dlopen" and arguments
            and "advapi32" in str(arguments[0]).lower()):
        state["native_registry_attempts"] += 1
        raise AssertionError("native_registry_forbidden")


sys.addaudithook(audit)
original_get, original_item = os._Environ.get, os._Environ.__getitem__
forbidden_env = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE"}


def check_environment(key):
    if str(key).upper().startswith("OPENAI_") or str(key).upper() in forbidden_env:
        state["credential_environment_lookups"] += 1
        raise AssertionError("credential_or_transport_environment_forbidden")


def guarded_get(self, key, default=None):
    check_environment(key)
    return original_get(self, key, default)


def guarded_item(self, key):
    check_environment(key)
    return original_item(self, key)


os._Environ.get, os._Environ.__getitem__ = guarded_get, guarded_item


def no_network(*args, **kwargs):
    state["network_attempts"] += 1
    raise AssertionError("real_network_forbidden")


for name in ("create_connection", "getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "getnameinfo"):
    setattr(socket, name, no_network)
for name in ("connect", "connect_ex", "sendto"):
    setattr(socket.socket, name, no_network)


def guarded_open(original):
    def opening(file, *args, **kwargs):
        if isinstance(file, (str, bytes, os.PathLike)):
            name = os.path.basename(os.fsdecode(file)).lower()
            if name.startswith(".env") or name in ("auth.json", "credentials.json"):
                state["credential_file_reads"] += 1
                raise AssertionError("credential_file_forbidden")
        return original(file, *args, **kwargs)
    return opening


builtins.open, io.open, os.open = guarded_open(builtins.open), guarded_open(io.open), guarded_open(os.open)


def file_hashes():
    return {p.relative_to(target).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in target.rglob("*") if p.is_file()} if target.exists() else {}


from PySide6 import QtCore, QtWidgets
from app.normal import launch, session_runtime, startup
from app.normal.controller import synthetic_backend
from app.llm.http_offline import SyntheticBackend
from app.s5.credentials import WindowsUserSessionCredentials

SOURCE_SECRET = "synthetic-s7-private-credential"
RELATIONSHIP = "S7合成の継続会話の友人"
STOP_MESSAGE = "S7合成の停止確認"
requests = []
backends = []
real_source_init = WindowsUserSessionCredentials.__init__


def counted_source(self, *args, **kwargs):
    state["source_allocations"] += 1
    return real_source_init(self, *args, **kwargs)


WindowsUserSessionCredentials.__init__ = counted_source


class Registry:
    HKEY_CURRENT_USER = "synthetic-hkcu"
    KEY_QUERY_VALUE = 1
    REG_SZ = 1
    @staticmethod
    def OpenKey(*args):
        return object()
    @staticmethod
    def QueryValueEx(handle, name):
        assert name == "OPENAI_API_KEY"
        state["registry_reads"] += 1
        return SOURCE_SECRET, Registry.REG_SZ
    @staticmethod
    def CloseKey(handle):
        state["registry_closes"] += 1


def backend_factory(request, control):
    state["backend_allocations"] += 1
    requests.append(request)
    if request.user == STOP_MESSAGE:
        backend = SyntheticBackend("停止する合成途中返答です。" * 100, delay=.01)
    else:
        backend = synthetic_backend(request, control)
        backend.delay = .002
    backends.append(backend)
    return backend


RealRuntime = session_runtime.SessionRuntime


class MockRuntime(RealRuntime):
    def __init__(self):
        super().__init__(registry_factory=lambda: Registry, backend_factory=backend_factory)


session_runtime.SessionRuntime = MockRuntime
startup_path = target.parent / "startup-state" / "startup.json"
startup.default_startup_path = lambda: startup_path
warnings = []
exit_confirmations = []
closed_checks = ("closed-new", "closed-existing", "restart")
selection_choices = {
    "cancel": ["cancel_button"], "file-cancel": ["create_button", "cancel_button"],
    "create-dialog": ["create_button"], "open-dialog": ["open_button"],
    "invalid-dialog": ["open_button", "cancel_button"],
}.get(args.scenario, [])


def warning(parent, title, message):
    assert title == "保存先を開けません"
    assert str(target) not in message and "synthetic-private" not in message
    warnings.append(message)


def discard_exit_draft(parent, title, message, *buttons):
    assert title == "未保存の編集を確認" and "未送信の入力" in message
    exit_confirmations.append(title)
    return QtWidgets.QMessageBox.Yes


if selection_choices:
    launch.QMessageBox.warning = warning
    launch.QFileDialog.getSaveFileName = lambda *a, **kw: (("" if args.scenario == "file-cancel" else str(target)), "")
    launch.QFileDialog.getExistingDirectory = lambda *a, **kw: str(target)
QtWidgets.QMessageBox.question = discard_exit_draft


class DrivenApplication(QtWidgets.QApplication):
    held = None
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        type(self).held = self
        self.window = None
        self.error = None
        self.started = monotonic()
        self.first = self.other = None
        self.stage = "startup"
        self.saw_partial = False
        self.timer = QtCore.QTimer(self)
        self.timer.setInterval(5)
        self.timer.timeout.connect(self.drive)
        self.timer.start()
    def select(self, conversation_id):
        w, c = self.window, self.window.controller
        conversation = next(v for v in c.snapshot.conversations if v.id == conversation_id)
        if conversation.character_id != c.selected_character_id:
            index = w.character_box.findData(conversation.character_id)
            assert index >= 0
            w.character_box.setCurrentIndex(index)
        else:
            index = w.conversation_box.findData(conversation_id)
            assert index >= 0
            w.conversation_box.setCurrentIndex(index)

    def send(self, text):
        w = self.window
        assert w.controller.idle_boundary()
        w.editor.setPlainText(text)
        assert w.send_button.isEnabled()
        w.send_button.click()
        assert w.controller.active is not None or w.controller.memory_preparing

    def drive(self):
        global phase
        phase = self.stage
        try:
            assert monotonic() - self.started < 18
            from app.normal.window import NormalWindow
            if self.window is None:
                modal = self.activeModalWidget()
                if isinstance(modal, launch.LaunchDialog):
                    phase = "launch-dialog"
                    assert selection_choices
                    button = getattr(modal, selection_choices.pop(0))
                    assert button.isEnabled()
                    button.click()
                    return
                windows = [w for w in self.topLevelWidgets() if isinstance(w, NormalWindow)]
                if not windows:
                    return
                self.window = windows[0]
            w, c = self.window, self.window.controller
            assert c.state not in ("failed", "pending", "unsaved", "cleanup_unconfirmed", "closing_unconfirmed")
            if c.partial:
                self.saw_partial = True
            if self.stage == "startup":
                if not c.idle_boundary():
                    return
                assert not c.api_enabled and not w.api_consent.isChecked()
                assert all(state[key] == 0 for key in ("source_allocations", "registry_reads", "backend_allocations"))
                if args.scenario != "live":
                    if args.scenario in closed_checks:
                        w.editor.setPlainText("S7未送信の合成入力")
                        assert c.mode == "openai" and not w.send_button.isEnabled()
                        w.send_button.click()
                        assert c.active is None and w.editor.toPlainText() == "S7未送信の合成入力"
                    if args.scenario == "restart":
                        assert [t.status for t in c.snapshot.turns] == ["SUCCEEDED", "SUCCEEDED", "CANCELLED"]
                        assert c.preferences.llm.max_output_tokens == 64
                        assert c.catalog.get(c.snapshot.conversations[0].character_id).relationship == RELATIONSHIP
                        assert len(c.snapshot.history) == 2
                        assert "S7合成の第一発言" in w.history.toPlainText()
                    else:
                        assert not c.snapshot.turns and not c.snapshot.conversations
                    self.stage = "closing"
                    w.close()
                    return
                profiles = c.catalog.profiles
                mains = {v.character_id: v.id for v in c.snapshot.conversations if v.role == "MAIN"}
                missing = next((p.character_id for p in profiles[:2] if p.character_id not in mains), None)
                if missing is not None:
                    if c.selected_character_id == missing:
                        assert w.main_button.isEnabled()
                        w.main_button.click()
                    else:
                        index = w.character_box.findData(missing)
                        assert index >= 0
                        w.character_box.setCurrentIndex(index)
                    return
                self.first, self.other = (mains[p.character_id] for p in profiles[:2])
                if c.snapshot.selected != self.first:
                    self.select(self.first)
                    return
                w.settings_toggle.setChecked(True)
                w.tabs.setCurrentIndex(0)
                assert w.apply_settings_button.isVisible()
                w.tokens_spin.setValue(64)
                w.input_bytes_spin.setValue(8192)
                w.apply_settings_button.click()
                assert c.preferences.llm.max_output_tokens == 64
                w.tabs.setCurrentIndex(1)
                assert w.save_character_button.isVisible()
                w.character_relationship.setPlainText(RELATIONSHIP)
                w.save_character_button.click()
                assert c.catalog.get(profiles[0].character_id).relationship == RELATIONSHIP
                w.api_consent.setChecked(True)
                w.api_button.click()
                assert c.api_enabled
                assert not state["source_allocations"] and not state["backend_allocations"]
                self.send("S7合成の第一発言")
                self.stage = "first"
            elif self.stage == "first" and c.idle_boundary():
                assert len(c.snapshot.turns) == 1 and c.snapshot.turns[0].status == "SUCCEEDED"
                self.send("S7合成の第二発言")
                self.stage = "second"
            elif self.stage == "second" and c.idle_boundary():
                assert len(c.snapshot.history) == 2
                self.select(self.other)
                self.stage = "other"
            elif self.stage == "other" and c.idle_boundary():
                assert c.snapshot.selected == self.other and not c.snapshot.turns
                self.send("S7別キャラクターへの合成発言")
                self.stage = "other-done"
            elif self.stage == "other-done" and c.idle_boundary():
                self.select(self.first)
                self.stage = "back"
            elif self.stage == "back" and c.idle_boundary():
                assert c.snapshot.selected == self.first and len(c.snapshot.history) == 2
                self.send(STOP_MESSAGE)
                self.stage = "partial"
            elif self.stage == "partial" and c.partial:
                w.stop_button.click()
                self.stage = "stopped"
            elif self.stage == "stopped" and c.idle_boundary():
                assert c.snapshot.turns[-1].status == "CANCELLED" and c.snapshot.turns[-1].assistant is None
                assert c.api_enabled
                w.api_button.click()
                assert not c.api_enabled and not w.api_consent.isChecked()
                w.editor.setPlainText("無効化後の未送信の合成入力")
                w.send_button.click()
                assert c.active is None and len(requests) == 4 and c.session_requests_used == 4
                assert self.saw_partial
                self.stage = "closing"
                w.close()
        except BaseException as error:
            self.error = type(error).__name__
            self.timer.stop()
            if self.window is None:
                modal = self.activeModalWidget()
                if isinstance(modal, launch.LaunchDialog):
                    modal.reject()
                else:
                    self.quit()
            else:
                self.window.controller.begin_close()


QtWidgets.QApplication = DrivenApplication


def run():
    from app.normal.__main__ import main
    before = file_hashes()
    if args.scenario in ("cancel", "file-cancel", "create-dialog", "open-dialog", "invalid-dialog"):
        argv = []
    else:
        argv = ["--data-dir", str(target), "--mode", "openai"]
        if args.scenario in ("closed-new", "live"):
            argv.append("--create")
    output, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        code = main(argv)
    combined = output.getvalue() + errors.getvalue()
    assert SOURCE_SECRET not in combined and "synthetic-private" not in combined
    assert code == 0 and not output.getvalue()
    app = DrivenApplication.held
    assert app is not None and app.error is None
    assert not selection_choices
    assert len(exit_confirmations) == int(args.scenario in (*closed_checks, "live"))
    if args.scenario in ("cancel", "file-cancel", "invalid-dialog"):
        assert app.window is None and before == file_hashes() and not startup_path.exists()
        assert len(warnings) == (1 if args.scenario == "invalid-dialog" else 0)
    else:
        c = app.window.controller
        if args.scenario in ("create-dialog", "open-dialog"):
            recent = startup.StartupPreferences(startup_path).recent
            assert recent is not None and Path(recent.root) == target
            assert recent.store_id == c.storage.target.store_id
        assert c.state == "closed" and c.storage.physically_closed and not c._jobs
        assert not c.api_enabled and c.usage_ledger.summary()["pending_count"] == 0
        assert all(stream.closed for backend in backends for stream in backend.streams)
        if args.scenario in ("closed-existing", "open-dialog", "restart"):
            assert before == file_hashes()
        if args.scenario == "live":
            assert [len(r.history) for r in requests] == [0, 1, 0, 2]
            assert all(r.llm_settings.max_output_tokens == 64 for r in requests)
            assert all(RELATIONSHIP in r.persona for r in (requests[0], requests[1], requests[3]))
            assert RELATIONSHIP not in requests[2].persona
            assert state["registry_reads"] == state["registry_closes"] == state["source_allocations"] == state["backend_allocations"] == 4
            assert len(c.usage_ledger.records) == 4
            db = sqlite3.connect(c.storage.target.database.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
            try:
                assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                rows = db.execute("SELECT status, assistant_text FROM turns ORDER BY accepted_at_us").fetchall()
                assert [r[0] for r in rows] == ["SUCCEEDED", "SUCCEEDED", "SUCCEEDED", "CANCELLED"]
                assert rows[-1][1] is None
            finally:
                db.close()
        else:
            assert not requests and not any(state[key] for key in ("registry_reads", "source_allocations", "backend_allocations"))
        for file in target.rglob("*"):
            if file.is_file():
                assert SOURCE_SECRET.encode() not in file.read_bytes()
    for name in ("native_registry_attempts", "network_attempts", "credential_file_reads", "credential_environment_lookups", "forbidden_imports"):
        assert state[name] == 0
    return {"scenario": args.scenario, "pass": True, "normal_exit": code == 0,
        "requests": len(requests), "warning_count": len(warnings), "saw_partial": app.saw_partial, **state}


try:
    proof = run()
except BaseException as error:
    print(json.dumps({"scenario": args.scenario, "phase": phase, "failure_type": type(error).__name__}), flush=True)
    os._exit(3)
print(json.dumps(proof))
