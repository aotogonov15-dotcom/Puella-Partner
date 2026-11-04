"""Isolated synthetic startup in a real Qt event loop, then a fresh process."""
import json
from pathlib import Path
import socket
import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QFileDialog

from app.normal import __main__ as entry
from app.normal import launch, startup
from app.normal.window import NormalWindow

root = Path(sys.argv[1])
operation = sys.argv[2]
startup.default_startup_path = lambda: root / "launcher" / "startup.json"
QFileDialog.getSaveFileName = lambda *_a, **_k: (str(root / "synthetic-chat"), "")
# Guards trip before any real network or credential use.
def denied(*_a, **_k):
    raise AssertionError("live IO prohibited")
socket.create_connection = socket.getaddrinfo = denied
socket.socket.connect = socket.socket.connect_ex = denied
import app.s5.credentials as credentials
credentials._native_registry = denied

original_exec = launch.LaunchDialog.exec
def choose(dialog):
    timer.start()
    QTimer.singleShot(15000, lambda: QApplication.instance().exit(8))
    QTimer.singleShot(0, dialog.create_button.click if operation == "create" else dialog.resume_button.click)
    return original_exec(dialog)
launch.LaunchDialog.exec = choose

progress = {"step": 0, "normal_exit": False}
failure = []
def tick():
    try:
        app = QApplication.instance()
        windows = [item for item in app.topLevelWidgets() if isinstance(item, NormalWindow)]
        if not windows:
            return
        window = windows[0]
        c = window.controller
        if c.state == "failed":
            raise AssertionError("startup failed")
        if c.state != "idle" or c._pending is not None or c.active is not None:
            return
        assert not c.api_enabled and not c.audio.enabled and not window.api_consent.isChecked()
        if progress["step"] == 0:
            if operation == "create":
                cid=c.characters[-1][0]
                if c.selected_character_id != cid:
                    window.character_box.setCurrentIndex(window.character_box.findData(cid))
                    return
                if c.selected_conversation is None:
                    window.main_button.click()
                    return
                progress["step"] = 1
            else:
                assert c.snapshot.selected == c.snapshot.conversations[-1].id
                assert c.snapshot.turns[-1].user == "合成の再開メッセージ"
                assert c.snapshot.turns[-1].status == "SUCCEEDED"
                assert startup.StartupPreferences(root/"launcher"/"startup.json").recent.store_id == c.storage.target.store_id
                window.close_button.click()
                progress["step"] = 3
        elif progress["step"] == 1:
            window.editor.setPlainText("合成の再開メッセージ")
            window.send_button.click()
            progress["step"] = 2
        elif progress["step"] == 2 and c.snapshot.turns:
            assert c.snapshot.turns[-1].status == "SUCCEEDED"
            assert startup.StartupPreferences(root/"launcher"/"startup.json").recent is not None
            window.close_button.click()
            progress["step"] = 3
    except BaseException as error:
        failure.append(type(error).__name__)
        QApplication.instance().exit(9)

timer = QTimer()
timer.setInterval(10)
timer.timeout.connect(tick)
result = entry.main([])
assert not failure, failure
assert result == 0 and progress["step"] == 3, (result, progress)
progress["normal_exit"] = True
print(json.dumps(progress))
