"""環境/CLIから独立したWindows保護先。取得はpathだけ、SID/ACL/keyは扱わない。"""

import os
from pathlib import Path

from app.smoke.paths import IsolationError, normalized_absolute


def _query_folder(csidl):
    import ctypes
    from ctypes import wintypes

    # LOAD_LIBRARY_SEARCH_SYSTEM32: cwd/PATH/SystemRootの指定からDLLを選ばない。
    shell = ctypes.WinDLL("shell32.dll", use_last_error=True, winmode=0x800)
    query = shell.SHGetFolderPathW
    query.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.HANDLE,
                      wintypes.DWORD, wintypes.LPWSTR]
    query.restype = ctypes.c_long  # HRESULT; S_FALSEも成功扱いしない。
    buffer = ctypes.create_unicode_buffer(260)  # caller-owned; native allocationなし
    # CSIDL_FLAG_DONT_VERIFY + SHGFP_TYPE_CURRENT。作成/既定値fallbackなし。
    if query(None, csidl | 0x4000, None, 0, buffer) != 0 or not buffer.value:
        raise IsolationError("Windows protected user directory unavailable")
    return buffer.value


def _special_folder(csidl):
    return _query_folder(csidl)


def windows_user_directories():
    """各PIDが現在ユーザーのOS設定を読む。任意envによる保護先置換を許さない。"""
    if os.name != "nt":
        raise IsolationError("Windows protected user directories required")
    home = normalized_absolute(_special_folder(0x28))  # CSIDL_PROFILE
    local = normalized_absolute(_special_folder(0x1C))  # CSIDL_LOCAL_APPDATA
    if home == local or home.is_relative_to(local):
        raise IsolationError("inconsistent Windows protected user directories")
    return Path(home), Path(local)
