"""Actual S3 GUI in a fresh process with forbidden socket and secret access."""
import argparse
import importlib.abc
import json
import os
from pathlib import Path
import socket
import sys
from time import monotonic

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
parser = argparse.ArgumentParser()
parser.add_argument("sandbox")
parser.add_argument("--restart", action="store_true")
parser.add_argument("--provider", choices=("fake", "openai-offline", "http-offline"), default="http-offline")
parser.add_argument("--screenshot")
args = parser.parse_args()
state = {"phase": 0, "failed": False, "network_attempts": 0, "credential_lookups": 0}


class ForbidLegacyAndSDK(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        forbidden = ("openai", "torch", "app.main", "app.main_window", "app.product_composition",
                     "app.services.conversation_store", "app.services.product_persistence",
                     "app.services.openai_chat_service", "app.services.tts_service",
                     "app.services.emergency", "app.services.recovery")
        if args.provider != "http-offline":
            forbidden += ("httpx", "httpcore")
        if any(fullname == name or fullname.startswith(name + ".") for name in forbidden):
            raise AssertionError("forbidden dependency: " + fullname)


sys.meta_path.insert(0, ForbidLegacyAndSDK())
original_get, original_item = os._Environ.get, os._Environ.__getitem__
forbidden_env = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE"}


def guarded_get(self, key, default=None):
    if key.upper().startswith("OPENAI_") or key.upper() in forbidden_env:
        state["credential_lookups"] += 1
        raise AssertionError("credential/network environment lookup prohibited")
    return original_get(self, key, default)


def guarded_item(self, key):
    if key.upper().startswith("OPENAI_") or key.upper() in forbidden_env:
        state["credential_lookups"] += 1
        raise AssertionError("credential/network environment lookup prohibited")
    return original_item(self, key)


def no_network(*positional, **keyword):
    state["network_attempts"] += 1
    raise AssertionError("network attempt prohibited")


os._Environ.get, os._Environ.__getitem__ = guarded_get, guarded_item
socket.create_connection = socket.getaddrinfo = no_network
socket.socket.connect = socket.socket.connect_ex = no_network
from PySide6 import QtWidgets
from PySide6.QtCore import QTimer
from PySide6.QtGui import QFont, QFontDatabase

original_application = QtWidgets.QApplication


class SmokeApplication(original_application):
    def __init__(self, argv):
        super().__init__(argv)
        self.started = monotonic()
        font_path = Path("C:/Windows/Fonts/meiryo.ttc")
        if font_path.is_file():
            QFontDatabase.addApplicationFont(str(font_path))
            self.setFont(QFont("Meiryo", 9))
        self.driver = QTimer(self)
        self.driver.setInterval(5)
        self.driver.timeout.connect(self.drive)
        self.driver.start()

    def drive(self):
        from app.s3.window import HttpConversationWindow
        windows = [window for window in self.topLevelWidgets() if isinstance(window, HttpConversationWindow)]
        if not windows:
            return
        window, = windows
        controller = window.controller
        try:
            assert monotonic() - self.started < 12, "GUI entry timed out"
            phase = state["phase"]
            if phase == 0 and controller.can_send:
                if args.restart:
                    assert controller.snapshot.turns[-1].status == "CANCELLED"
                    window.conversation_box.setCurrentIndex(0)
                    state["phase"] = 5
                else:
                    window.model_edit.setText("offline-gui-selected")
                    window.tokens_spin.setValue(99)
                    window.read_timeout_spin.setValue(1)
                    window.total_timeout_spin.setValue(5)
                    assert window.apply_settings()
                    window.editor.setPlainText("合成S3 GUI入力\n二行目 🙂")
                    window.send_button.click()
                    state["phase"] = 1
            elif phase == 1 and controller.can_send:
                assert controller.snapshot.turns[-1].status == "SUCCEEDED"
                assert controller.snapshot.turns[-1].user == "合成S3 GUI入力\n二行目 🙂"
                assert "Offline" in controller.provider_label
                if args.provider == "http-offline":
                    assert controller.snapshot.turns[-1].assistant.startswith("【OpenAI HTTP形式の模擬返答】")
                assert window.apply_settings_button.isEnabled()
                if args.screenshot:
                    assert window.grab().save(args.screenshot)
                window.conversation_box.setCurrentIndex(1)
                state["phase"] = 2
            elif phase == 2 and controller.can_send:
                assert not controller.snapshot.turns
                window.editor.setPlainText("停止する合成S3 GUI入力")
                window.send_button.click()
                state["phase"] = 3
            elif phase == 3 and controller.state == "generating":
                assert not window.apply_settings_button.isEnabled()
                window.stop_button.click()
                state["phase"] = 4
            elif phase == 4 and controller.can_send:
                assert controller.snapshot.turns[-1].status == "CANCELLED"
                window.close()
                state["phase"] = 6
            elif phase == 5 and controller.can_send:
                assert controller.snapshot.turns[-1].status == "SUCCEEDED"
                assert controller.active is None
                window.close()
                state["phase"] = 6
        except Exception as error:
            state["failed"] = True
            print(type(error).__name__, str(error), flush=True)
            controller.begin_close()
            QTimer.singleShot(500, lambda: os._exit(3))


QtWidgets.QApplication = SmokeApplication
from app.s3.__main__ import main
code = main(["--sandbox", args.sandbox, "--provider", args.provider] + ([] if args.restart else ["--create"]))
assert code == 0 and not state["failed"] and state["phase"] == 6
assert state["network_attempts"] == state["credential_lookups"] == 0
print(json.dumps({"entry": "s3", "provider": args.provider, "restart": args.restart,
                  "normal_exit": True, "network_attempts": 0, "credential_lookups": 0}))
