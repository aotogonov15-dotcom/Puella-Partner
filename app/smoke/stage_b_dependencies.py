"""固定read-only依存の検査。Smoke書込み用check_pathの規則は変更しない。"""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes as w
import hashlib
import os
from pathlib import Path
import re
import stat

from app.smoke.paths import (IsolationError, _canonical_directory, _check_windows_components,
                             check_path, normalized_absolute)


READ_BUFFER_SIZE = 4 * 1024 * 1024


class _FileBasicInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.c_longlong) for name in
                ('created', 'accessed', 'written', 'changed')] + [('attributes', w.DWORD)]


class _FileStandardInfo(ctypes.Structure):
    _fields_ = [('allocation', ctypes.c_longlong), ('end', ctypes.c_longlong),
                ('links', w.DWORD), ('delete_pending', w.BYTE), ('directory', w.BYTE)]


class _NativeReader:
    """Private sequential reader; buffer belongs to this retain_items scope.

    It never adopts a CRT descriptor, owns/ closes no handle and exposes no
    fileno. Readers in one scope are used sequentially before yielding custody;
    overlapping scopes have separate buffers and independent kernel cursors.
    """
    def __init__(self, kernel, handle, buffer, cancelled, on_unknown):
        self.kernel, self.handle, self.buffer = kernel, handle, buffer
        self.cancelled, self.on_unknown = cancelled, on_unknown

    def read(self, size):
        from app.services.fresh_private_directory import _hold_reported
        if not isinstance(size, int) or size < 0:
            raise ValueError('bounded native read required')
        blocks, remaining = [], size
        while remaining:
            if self.cancelled():
                raise IsolationError('verification cancelled')
            count = min(remaining, ctypes.sizeof(self.buffer))
            received = w.DWORD()
            try:
                returned = self.kernel.ReadFile(self.handle, self.buffer, count,
                                                ctypes.byref(received), None)
            except BaseException:
                _hold_reported(self.on_unknown, 'file_read_unknown')
                raise
            if not returned:
                if ctypes.get_last_error() == 997:  # Unexpected pending synchronous IO.
                    _hold_reported(self.on_unknown, 'file_read_pending')
                raise IsolationError('native dependency read failed')
            if received.value > count:
                _hold_reported(self.on_unknown, 'file_read_unknown')
            if not received.value:
                break
            blocks.append(ctypes.string_at(self.buffer, received.value))
            remaining -= received.value
        return b''.join(blocks)

    def read_at(self, offset, size):
        """Borrow the same HANDLE/cursor for bounded inspection, then restore it."""
        from app.services.fresh_private_directory import _hold_reported
        if (type(offset) is not int or offset < 0 or type(size) is not int
                or not 0 <= size <= 32 * 1024 * 1024):
            raise ValueError('bounded native inspection required')
        if self.cancelled():
            raise IsolationError('verification cancelled')
        seek = self.kernel.SetFilePointerEx
        seek.argtypes = [w.HANDLE, ctypes.c_longlong, ctypes.POINTER(ctypes.c_longlong), w.DWORD]
        seek.restype = w.BOOL
        position = ctypes.c_longlong()
        try:
            current = seek(self.handle, 0, ctypes.byref(position), 1)
        except BaseException:
            _hold_reported(self.on_unknown, 'file_cursor_unknown')
            raise
        if not current:
            raise IsolationError('native dependency cursor unknown')
        try:
            if not seek(self.handle, offset, None, 0):
                raise IsolationError('native dependency seek failed')
            return self.read(size)
        finally:
            # An indeterminate restore cannot escape this exact owner frame.
            try:
                restored = seek(self.handle, position.value, None, 0)
            except BaseException:
                _hold_reported(self.on_unknown, 'file_cursor_unknown')
                raise
            if not restored:
                _hold_reported(self.on_unknown, 'file_cursor_unknown')


@contextmanager
def _retained(path, buffer, *, cancelled=lambda: False, on_unknown=None):
    """Same read/delete exclusion as _opened, without a CRT handoff.

    Existing caller/ExitStack owns this exact native handle until its scope
    returns. Allocation/read/close failure never introduces another owner.
    """
    from app.smoke.paths import _kernel32
    from app.services.fresh_private_directory import _close, _hold_reported
    _kernel32.ReadFile.argtypes = [w.HANDLE, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD), w.LPVOID]
    _kernel32.ReadFile.restype = w.BOOL
    try:
        handle = _kernel32.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
    except BaseException:
        _hold_reported(on_unknown, 'file_open_unknown')
        raise
    if handle in (None, ctypes.c_void_p(-1).value):
        raise IsolationError('read-only dependency handle unavailable')
    try:
        yield handle, _NativeReader(_kernel32, handle, buffer, cancelled, on_unknown)
    finally:
        if on_unknown is None:
            _close(_kernel32, handle)
        else:
            _close(_kernel32, handle, on_unknown=lambda _: on_unknown('file_close_unknown'))


def dependency_path(value):
    """leafのhardlinkだけを許容する。全祖先/reparse/曖昧表記は従来同様拒否。"""
    raw, path = str(value), Path(value)
    if (not path.is_absolute() or raw.startswith(("\\\\", "//"))
            or any(p in {".", ".."} for p in re.split(r"[\\/]", raw))
            or os.path.normcase(os.path.normpath(raw)) != os.path.normcase(raw) or len(path.parts) < 3):
        raise IsolationError("normalized read-only dependency path required")
    _check_windows_components(path)
    parent = normalized_absolute(path.parent)
    if _canonical_directory(parent) != parent:
        raise IsolationError("canonical dependency path required")
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400):
        raise IsolationError("dependency reparse or non-file refused")
    return path


def _snapshot(handle, file, expected):
    from app.smoke.paths import _kernel32, _FileIdInfo, _FileAttributeTagInfo
    identity, attributes = _FileIdInfo(), _FileAttributeTagInfo()
    for kind, value in ((18, identity), (9, attributes)):
        if not _kernel32.GetFileInformationByHandleEx(handle, kind, ctypes.byref(value), ctypes.sizeof(value)):
            raise IsolationError("dependency identity unknown")
    if attributes.attributes & (0x400 | 0x10):
        raise IsolationError("dependency reparse or directory refused")
    buffer = ctypes.create_unicode_buffer(32768)
    length = _kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
    if not 0 < length < len(buffer) or not re.match(r"^\\\\\?\\[A-Za-z]:\\", buffer.value):
        raise IsolationError("dependency real path unknown")
    if Path(buffer.value[4:]) != expected:
        raise IsolationError("dependency real path or 8.3 alias refused")
    if not identity.volume or not any(identity.identifier):
        raise IsolationError("dependency identity unknown")
    # Both legacy short reads and native bulk leases inspect the exact HANDLE.
    basic, standard = _FileBasicInfo(), _FileStandardInfo()
    for kind, value in ((0, basic), (1, standard)):
        if not _kernel32.GetFileInformationByHandleEx(handle, kind, ctypes.byref(value), ctypes.sizeof(value)):
            raise IsolationError('dependency metadata unknown')
    if standard.directory or standard.delete_pending or standard.end < 0 or standard.links < 1:
        raise IsolationError('dependency metadata refused')
    unix_ns = (basic.written - 116444736000000000) * 100
    return (identity.volume, bytes(identity.identifier).hex(), standard.end, unix_ns, standard.links)


@contextmanager
def _opened(path, *, strict_release=False, on_unknown=None):
    import msvcrt
    from app.smoke.paths import _kernel32
    # GENERIC_READ / FILE_SHARE_READ only / OPEN_EXISTING / OPEN_REPARSE_POINT.
    # During this check even another hardlink cannot open a writer/delete handle.
    try:
        handle = _kernel32.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
    except BaseException:
        if strict_release:
            from app.services.fresh_private_directory import _hold_reported
            _hold_reported(on_unknown, 'file_open_unknown')
        raise
    if handle == ctypes.c_void_p(-1).value:
        raise IsolationError("read-only dependency handle unavailable")
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        if strict_release:
            from app.services.fresh_private_directory import _hold_reported
            _hold_reported(on_unknown, 'descriptor_adoption_unknown')  # Never close twice.
        else:
            _kernel32.CloseHandle(handle)
        raise
    try:
        file = os.fdopen(fd, "rb")  # fd/file now owns the exact handle.
    except BaseException:
        if strict_release:
            from app.services.fresh_private_directory import _hold_reported
            _hold_reported(on_unknown, 'stream_adoption_unknown')
        os.close(fd)
        raise
    try:
        yield handle, file
    finally:
        try:
            file.close()
        except BaseException:
            if strict_release:
                from app.services.fresh_private_directory import _hold_reported
                _hold_reported(on_unknown, 'stream_close_unknown')
            raise


def _check_pin(path, size, sha256, *, expected_identity=None, authenticate=None):
    """内部primitive。呼出し元は固定catalogue/Windows配置を先に制限する。"""
    path = dependency_path(path)
    with _opened(path) as (handle, file):
        before = _snapshot(handle, file, path)
        if expected_identity is not None and before[:2] != tuple(expected_identity):
            raise IsolationError("dependency identity changed")
        if before[2] != size:
            raise IsolationError("dependency size mismatch")
        digest = hashlib.sha256()
        for block in iter(lambda: file.read(4 * 1024 * 1024), b""):
            digest.update(block)
        if digest.hexdigest() != sha256:
            raise IsolationError("dependency hash mismatch")
        publisher = authenticate(path, handle) if authenticate is not None else None
        if _snapshot(handle, file, path) != before:
            raise IsolationError("dependency changed during verification")
        # Reopen by the admitted name while the first handle still denies delete.
        with _opened(path) as (confirmed, second):
            if _snapshot(confirmed, second, path) != before:
                raise IsolationError("dependency binding changed")
        check_path(path.parent)
        return dict(identity=list(before[:2]), size=size, sha256=sha256, links=before[4],
                    read_only=True, publisher=publisher)


def check_dependency(plan, pins, group, relative):
    roots = {"python": Path(plan.python).parent.parent, "upstream": Path(plan.upstream),
             "ffmpeg": Path(plan.ffmpeg), "real_upstream": Path(plan.upstream),
             "real_site": Path(plan.python).parent.parent / "Lib" / "site-packages"}
    if group not in roots or relative not in pins[group]:
        raise IsolationError("unlisted dependency refused")
    root = normalized_absolute(roots[group])
    if _canonical_directory(root) != root:
        raise IsolationError("canonical dependency root required")
    relative_path = Path(relative)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise IsolationError("invalid dependency catalogue")
    return _check_pin(root / relative_path, *pins[group][relative])


def system_directory():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetSystemDirectoryW.argtypes = [w.LPWSTR, w.UINT]
    kernel.GetSystemDirectoryW.restype = w.UINT
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer):
        raise IsolationError("Windows system directory unknown")
    return _canonical_directory(normalized_absolute(buffer.value))


def authenticode_publisher(path, handle):
    """対象DLLをLoadLibraryせず、同じread handleをoffline WinVerifyTrustへ渡す。"""
    class Guid(ctypes.Structure):
        _fields_ = [("a", w.DWORD), ("b", w.WORD), ("c", w.WORD), ("d", ctypes.c_ubyte * 8)]
    class FileInfo(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("path", w.LPCWSTR), ("file", w.HANDLE), ("subject", ctypes.c_void_p)]
    class TrustData(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("policy", ctypes.c_void_p), ("sip", ctypes.c_void_p),
            ("ui", w.DWORD), ("revocation", w.DWORD), ("choice", w.DWORD), ("file", ctypes.POINTER(FileInfo)),
            ("action", w.DWORD), ("state", w.HANDLE), ("url", w.LPCWSTR), ("flags", w.DWORD),
            ("context", w.DWORD), ("signature", ctypes.c_void_p)]
    class ProviderCert(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("cert", ctypes.c_void_p)]
    system = system_directory()
    trust = ctypes.WinDLL(str(system / "wintrust.dll"))
    crypt = ctypes.WinDLL(str(system / "crypt32.dll"))
    trust.WinVerifyTrust.argtypes = [w.HWND, ctypes.POINTER(Guid), ctypes.POINTER(TrustData)]
    trust.WinVerifyTrust.restype = w.LONG
    for name, args, result in (
        ("WTHelperProvDataFromStateData", [w.HANDLE], ctypes.c_void_p),
        ("WTHelperGetProvSignerFromChain", [ctypes.c_void_p, w.DWORD, w.BOOL, w.DWORD], ctypes.c_void_p),
        ("WTHelperGetProvCertFromChain", [ctypes.c_void_p, w.DWORD], ctypes.POINTER(ProviderCert))):
        function = getattr(trust, name)
        function.argtypes, function.restype = args, result
    crypt.CertGetNameStringW.argtypes = [ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.c_void_p, w.LPWSTR, w.DWORD]
    crypt.CertGetNameStringW.restype = w.DWORD
    action = Guid(0x00aac56b, 0xcd44, 0x11d0, (ctypes.c_ubyte * 8)(0x8c, 0xc2, 0, 0xc0, 0x4f, 0xc2, 0x95, 0xee))
    info = FileInfo(ctypes.sizeof(FileInfo), str(path), handle, None)
    data = TrustData()
    data.size, data.ui, data.choice, data.file, data.action = ctypes.sizeof(data), 2, 1, ctypes.pointer(info), 1
    # Cache-only chain/CRL lookup, no online revocation or MD2/MD4, no UI.
    data.flags = 0x1000 | 0x10 | 0x2000
    try:
        if trust.WinVerifyTrust(w.HWND(-1), ctypes.byref(action), ctypes.byref(data)) != 0:
            raise IsolationError("offline Authenticode trust refused")
        provider = trust.WTHelperProvDataFromStateData(data.state)
        signer = trust.WTHelperGetProvSignerFromChain(provider, 0, False, 0) if provider else None
        certificate = trust.WTHelperGetProvCertFromChain(signer, 0) if signer else None
        if not certificate or not certificate.contents.cert:
            raise IsolationError("Authenticode signer unknown")
        organization = ctypes.create_string_buffer(b"2.5.4.10")
        buffer = ctypes.create_unicode_buffer(1024)
        length = crypt.CertGetNameStringW(certificate.contents.cert, 3, 0,
            ctypes.cast(organization, ctypes.c_void_p), buffer, len(buffer))
        if not 1 < length <= len(buffer):
            raise IsolationError("Authenticode publisher unknown")
        return buffer.value
    finally:
        data.action = 2  # WTD_STATEACTION_CLOSE, even on failed verification.
        trust.WinVerifyTrust(w.HWND(-1), ctypes.byref(action), ctypes.byref(data))


def check_nvml(value, pin):
    path = dependency_path(value)
    if path != system_directory() / "nvml.dll":
        raise IsolationError("trusted Windows NVML placement required")
    evidence = _check_pin(path, pin["size"], pin["sha256"], authenticate=authenticode_publisher)
    if evidence["publisher"] != pin["publisher"]:
        raise IsolationError("NVML publisher mismatch")
    return evidence
