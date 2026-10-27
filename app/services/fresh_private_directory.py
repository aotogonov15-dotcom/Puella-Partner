"""Atomic private directory creation, with exact handle custody and no repair.

WindowsPrivacy supplies the existing current-user identity and DACL contract.
NtCreateFile(FILE_CREATE) returns the new directory handle atomically; a
CreateDirectory/open sequence could instead open a concurrently replaced object.
Ancestors and the new directory deny delete sharing until the caller returns.
No native library is loaded at import, and no SID/ACL is observed by importing.
"""

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
from pathlib import Path
import re
import time

class UnicodeString(c.Structure):
    _fields_ = [("Length", w.USHORT), ("MaximumLength", w.USHORT), ("Buffer", w.LPWSTR)]


class ObjectAttributes(c.Structure):
    _fields_ = [("Length", w.ULONG), ("RootDirectory", w.HANDLE),
               ("ObjectName", c.POINTER(UnicodeString)), ("Attributes", w.ULONG),
               ("SecurityDescriptor", w.LPVOID), ("SecurityQualityOfService", w.LPVOID)]


class IoStatus(c.Structure):
    # NTSTATUS/Pointer is a pointer-sized union, including on 64-bit Windows.
    _fields_ = [("StatusOrPointer", c.c_void_p), ("Information", c.c_size_t)]


class AttributeTag(c.Structure):
    _fields_ = [("attributes", w.DWORD), ("tag", w.DWORD)]


class FileId(c.Structure):
    _fields_ = [("volume", c.c_ulonglong), ("identifier", c.c_ubyte * 16)]


class FileStandard(c.Structure):
    _fields_ = [("allocation", c.c_longlong), ("end", c.c_longlong),
               ("links", w.DWORD), ("delete_pending", w.BYTE), ("directory", w.BYTE)]


def _hold_unknown():
    # Same exact native handles/descriptor remain in the calling frame. Never
    # close a second time, retry creation, or turn cancellation into safe exit.
    while True:
        try:
            time.sleep(0.05)
        except BaseException:
            continue


def _free(kernel, pointer):
    if pointer:
        try:
            result = kernel.LocalFree(pointer)
        except BaseException:
            _hold_unknown()
        if result:
            _hold_unknown()


def _hold_reported(notify, reason):
    # Publication is diagnostic only. Even a failed publisher cannot release
    # the caller's exact UNKNOWN handle or turn this into a normal return.
    try:
        if notify is not None:
            notify(reason)
    finally:
        _hold_unknown()


def _close(kernel, handle, *, on_unknown=None):
    try:
        closed = kernel.CloseHandle(handle)
    except BaseException:
        _hold_reported(on_unknown, 'close_unknown')
    if not closed:
        _hold_reported(on_unknown, 'close_unknown')  # No second CloseHandle.


def _facts(kernel, handle, expected):
    attrs, identity, standard = AttributeTag(), FileId(), FileStandard()
    for kind, value in ((9, attrs), (18, identity), (1, standard)):
        if not kernel.GetFileInformationByHandleEx(handle, kind, c.byref(value), c.sizeof(value)):
            raise OSError("private directory identity unavailable")
    if attrs.attributes & 0x400 or not attrs.attributes & 0x10:
        raise OSError("private directory alias refused")
    if standard.links != 1 or standard.delete_pending or not standard.directory:
        raise OSError("ambiguous private directory")
    key = identity.volume, bytes(identity.identifier)
    if not key[0] or not any(key[1]):
        raise OSError("private directory identity unavailable")
    name = c.create_unicode_buffer(32768)
    size = kernel.GetFinalPathNameByHandleW(handle, name, len(name), 0)
    if (not 0 < size < len(name) or not re.match(r"^\\\\\?\\[A-Za-z]:\\", name.value)
            or Path(name.value[4:]) != expected):
        raise OSError("private directory path changed")
    return key


def _acl(privacy, handle, *, directory=True):
    from app.services.emergency_files import check_private_dacl

    descriptor, text = w.LPVOID(), w.LPWSTR()
    try:
        # Handle-based observation cannot be redirected to a replacement path.
        if privacy.a.GetSecurityInfo(handle, 1, 4, None, None, None, None, c.byref(descriptor)):
            raise OSError("private directory ACL unreadable")
        if not privacy.a.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor, 1, 4, c.byref(text), None):
            raise OSError("private directory ACL unavailable")
        check_private_dacl(privacy.sid, text.value, directory=directory)
    finally:
        _free(privacy.k, text)
        _free(privacy.k, descriptor)


@contextmanager
def fresh_directory(privacy, value):
    text = str(value).replace("/", "\\")
    if (not re.match(r"^[A-Za-z]:\\[^\\]", text)
            or any(not part or part in {".", ".."} or part[-1:] in {".", " "}
                   or re.search(r'[<>:"|?*\x00-\x1f]', part)
                   for part in text[3:].split("\\"))):
        raise OSError("exact local private directory path required")
    path = Path(text)
    # TTS read custody only needs _facts/_close/_hold_unknown before its
    # dependency path is installed. Import privacy helpers only on creation.
    from app.services.emergency_files import _native_path

    kernel, security = privacy.k, privacy.a
    kernel.LocalFree.restype = w.HLOCAL
    kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.GetFileInformationByHandleEx.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
    kernel.GetFinalPathNameByHandleW.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD]
    security.GetSecurityInfo.argtypes = [w.HANDLE, c.c_int, w.DWORD, w.LPVOID,
                                       w.LPVOID, w.LPVOID, w.LPVOID, c.POINTER(w.LPVOID)]
    native = c.WinDLL("ntdll.dll", use_last_error=True, winmode=0x800)
    create = native.NtCreateFile
    create.argtypes = [c.POINTER(w.HANDLE), w.DWORD, c.POINTER(ObjectAttributes),
                       c.POINTER(IoStatus), w.LPVOID, w.ULONG, w.ULONG, w.ULONG,
                       w.ULONG, w.LPVOID, w.ULONG]
    create.restype = c.c_long
    handles, parents = [], []
    descriptor = w.LPVOID()
    try:
        # Every existing ancestor is pinned without FILE_SHARE_DELETE. No
        # junction, reparse point, alias or parent rename may redirect writes.
        # LIST_DIRECTORY makes the handle participate in delete sharing;
        # READ_ATTRIBUTES/READ_CONTROL alone cannot prevent directory rename.
        for parent in reversed(path.parents):
            try:
                handle = kernel.CreateFileW(_native_path(parent), 0x20081, 3, None, 3,
                                            0x02200000, None)
            except BaseException:
                _hold_unknown()  # Native return/handle handoff not observed.
            if handle is None or handle == w.HANDLE(-1).value:
                raise OSError("private parent lock unavailable")
            handle = w.HANDLE(handle)
            handles.append(handle)
            parents.append((handle, parent, _facts(kernel, handle, parent)))
        sddl = f"D:P(A;OICI;FA;;;{privacy.sid})(A;OICI;FA;;;SY)"
        if not security.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, c.byref(descriptor), None):
            raise OSError("private descriptor unavailable")
        name = c.create_unicode_buffer(path.name)
        length = len(path.name.encode("utf-16-le"))
        if length > 65532:
            raise OSError("private directory name too long")
        unicode = UnicodeString(length, length + 2, c.cast(name, w.LPWSTR))
        attributes = ObjectAttributes(c.sizeof(ObjectAttributes), parents[-1][0],
            c.pointer(unicode), 0x40, descriptor, None)  # OBJ_CASE_INSENSITIVE
        result, status = w.HANDLE(), IoStatus()
        try:
            code = create(c.byref(result), 0x120081, c.byref(attributes), c.byref(status),
                          None, 0x10, 3, 2, 0x00204021, None, 0)
            # FILE_CREATE only, DIRECTORY | SYNCHRONOUS | BACKUP | OPEN_REPARSE.
        except BaseException:
            # Neither completion nor output-handle handoff is known. Keep all
            # input buffers, IOSB, descriptor and handles in this exact frame.
            _hold_unknown()
        finally:
            # Adopt even an unexpected handle returned with an error/exception.
            if result.value is not None and result.value != w.HANDLE(-1).value:
                handles.append(result)
        if code == 0x103:  # Unexpected STATUS_PENDING despite synchronous mode.
            _hold_unknown()  # Do not infer IO completion from closing a handle.
        if (code != 0 or status.StatusOrPointer or status.Information != 2
                or result.value in (None, w.HANDLE(-1).value)):
            raise OSError("exclusive private creation failed or unknown")
        created = _facts(kernel, result, path)
        _acl(privacy, result)
        for handle, parent, identity in parents:
            if _facts(kernel, handle, parent) != identity:
                raise OSError("private parent changed")
        _free(kernel, descriptor)
        descriptor = w.LPVOID()
        try:
            yield path
        finally:
            if _facts(kernel, result, path) != created:
                raise OSError("created private directory changed")
            _acl(privacy, result)
            for handle, parent, identity in parents:
                if _facts(kernel, handle, parent) != identity:
                    raise OSError("private parent changed")
    finally:
        _free(kernel, descriptor)
        for handle in reversed(handles):
            _close(kernel, handle)
