"""Run the actual S1 entry in a fresh process; forbid legacy/real imports."""
import argparse
import importlib.abc
import json
import os
from pathlib import Path
import sys
from time import monotonic

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class ForbidRealAndLegacy(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        forbidden = ("openai", "httpx", "torch", "app.main", "app.main_window", "app.product_composition",
                     "app.services.conversation_store", "app.services.product_persistence",
                     "app.services.openai_chat_service", "app.services.tts_service",
                     "app.services.emergency", "app.services.recovery")
        if any(fullname == name or fullname.startswith(name + ".") for name in forbidden):
            raise AssertionError("forbidden dependency: " + fullname)


sys.meta_path.insert(0, ForbidRealAndLegacy())
credential_names = {"OPENAI_API_KEY", "OPENAI_ADMIN_KEY", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "OPENAI_WEBHOOK_SECRET"}
original_get = os._Environ.get
original_item = os._Environ.__getitem__
def guarded_get(self, key, default=None):
    if key in credential_names:
        raise AssertionError("credential environment lookup")
    return original_get(self, key, default)
def guarded_item(self, key):
    if key in credential_names:
        raise AssertionError("credential environment lookup")
    return original_item(self, key)
os._Environ.get = guarded_get
os._Environ.__getitem__ = guarded_item
from PySide6 import QtWidgets
from PySide6.QtCore import QTimer
from PySide6.QtGui import QFont, QFontDatabase

parser = argparse.ArgumentParser()
parser.add_argument("sandbox")
parser.add_argument("--restart", action="store_true")
parser.add_argument("--provider", choices=("fake", "openai-offline"), default="openai-offline")
parser.add_argument("--screenshot")
args = parser.parse_args()
original_application = QtWidgets.QApplication
state = {"phase": 0, "failed": False}


class SmokeApplication(original_application):
    def __init__(self, argv):
        super().__init__(argv)
        self.started = monotonic()
        font_path = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "meiryo.ttc"
        if font_path.is_file():
            QFontDatabase.addApplicationFont(str(font_path))
            self.setFont(QFont("Meiryo", 9))
        self.driver = QTimer(self)
        self.driver.setInterval(10)
        self.driver.timeout.connect(self.drive)
        self.driver.start()

    def drive(self):
        from app.s1.window import ConversationWindow
        windows = [w for w in self.topLevelWidgets() if isinstance(w, ConversationWindow)]
        if not windows:
            return
        window = windows[0]
        controller = window.controller
        try:
            assert monotonic() - self.started < 8, "GUI entry timed out"
            phase = state["phase"]
            if phase == 0 and controller.can_send:
                if args.restart:
                    assert controller.snapshot.turns[-1].status == "CANCELLED"
                    window.conversation_box.setCurrentIndex(0)
                    state["phase"] = 5
                else:
                    window.editor.setPlainText("合成GUI入力\n二行目 🙂")
                    window.send_button.click()
                    state["phase"] = 1
            elif phase == 1 and controller.can_send:
                assert controller.snapshot.turns[-1].status == "SUCCEEDED"
                assert controller.snapshot.turns[-1].user == "合成GUI入力\n二行目 🙂"
                assert "Offline" in controller.provider_label
                if args.provider == "openai-offline":
                    assert controller.snapshot.turns[-1].assistant.startswith("【OpenAI形式の模擬返答】")
                if args.screenshot:
                    assert window.grab().save(args.screenshot)
                window.conversation_box.setCurrentIndex(1)
                state["phase"] = 2
            elif phase == 2 and controller.can_send:
                assert not controller.snapshot.turns
                window.editor.setPlainText("停止する合成GUI入力")
                window.send_button.click()
                state["phase"] = 3
            elif phase == 3 and controller.state == "generating":
                window.stop_button.click()
                state["phase"] = 4
            elif phase == 4 and controller.can_send:
                assert controller.snapshot.turns[-1].status == "CANCELLED"
                window.close()
                state["phase"] = 6
            elif phase == 5 and controller.can_send:
                assert controller.snapshot.turns[-1].status == "SUCCEEDED"
                assert controller.active is None  # No replay after restart.
                window.close()
                state["phase"] = 6
        except Exception as exc:
            state["failed"] = True
            print(type(exc).__name__, str(exc), flush=True)
            controller.begin_close()
            QTimer.singleShot(500, lambda: os._exit(3))


QtWidgets.QApplication = SmokeApplication
from app.s2.__main__ import main
code = main(["--sandbox", args.sandbox, "--provider", args.provider] + ([] if args.restart else ["--create"]))
assert code == 0 and not state["failed"] and state["phase"] == 6
print(json.dumps({"entry": "s2", "provider": args.provider, "restart": args.restart, "normal_exit": True, "forbidden_imports": False}))
