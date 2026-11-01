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


def windows_local_appdata():
    """Known Folder API, current OS account; no creation or env fallback.

    Separate opt-in read boundary. Existing launcher CSIDL behavior is unchanged.
    """
    if os.name != 'nt':raise IsolationError('Windows known folder required')
    import ctypes as c
    from ctypes import wintypes as w
    from uuid import UUID
    from app.services.fresh_private_directory import _hold_unknown
    class Guid(c.Structure):
        _fields_=[('a',w.DWORD),('b',w.WORD),('d',w.WORD),('e',w.BYTE*8)]
    folder=Guid.from_buffer_copy(UUID('f1b32785-6fba-4fcf-9d55-7b8e7f157091').bytes_le)
    shell=c.WinDLL('shell32.dll',use_last_error=True,winmode=0x800)
    ole=c.WinDLL('ole32.dll',use_last_error=True,winmode=0x800)
    query=shell.SHGetKnownFolderPath
    query.argtypes=[c.POINTER(Guid),w.DWORD,w.HANDLE,c.POINTER(w.LPWSTR)]
    query.restype=c.c_long
    ole.CoTaskMemFree.argtypes=[w.LPVOID];ole.CoTaskMemFree.restype=None
    pointer=w.LPWSTR();returned=False
    try:
        try:
            code=query(c.byref(folder),0x4000,None,c.byref(pointer))  # DONT_VERIFY, never CREATE.
            returned=True
        except BaseException:_hold_unknown()  # Keep exact output buffer/frame.
        if code!=0 or not pointer:raise IsolationError('Windows known folder unavailable')
        value=pointer.value
    finally:
        if returned and pointer:
            try:ole.CoTaskMemFree(pointer)
            except BaseException:_hold_unknown()  # No second release.
    return normalized_absolute(value)
