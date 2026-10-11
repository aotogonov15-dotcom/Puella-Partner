"""別processのWindows clipboard読取。合成marker一致後だけtextを検査する。"""

import ctypes
import json
import os
from pathlib import Path
import sys

os.environ["QT_QPA_PLATFORM"] = "windows"
from PySide6.QtWidgets import QApplication

app = QApplication([])
expected = Path(sys.argv[1]).read_bytes()
mime = app.clipboard().mimeData()
exact = bytes(mime.data("application/x-puella-body-utf8")) == expected
facts = dict(utf8_exact=exact, plain_exact=False, native_exact=False,
             plain_crlf_folded=False, native_crlf_expanded=False)
if exact:  # do not inspect unrelated user clipboard data
    text = expected.decode("utf-8")
    plain = app.clipboard().text()
    facts["plain_exact"] = plain == text
    facts["plain_crlf_folded"] = plain == text.replace("\r\n", "\n")
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    user32.GetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    assert user32.OpenClipboard(None)
    try:
        handle = user32.GetClipboardData(13)  # CF_UNICODETEXT
        pointer = kernel32.GlobalLock(handle)
        try:
            native = ctypes.wstring_at(pointer)
            facts["native_exact"] = native == text
            facts["native_crlf_expanded"] = native == text.replace("\r\n", "\n").replace("\n", "\r\n")
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()
print(json.dumps(facts))  # no body/clipboard content in output
