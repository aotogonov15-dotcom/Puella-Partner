"""Hold a checked local pathname read-only across consumers on Windows."""

import os
from pathlib import Path


class ReadLeaseError(RuntimeError):
    pass


class WindowsReadLease:
    def __init__(self):
        self._handles = []
        self._kernel = None

    def acquire(self, path):
        if os.name != "nt" or self._handles or not path.is_absolute():
            raise ReadLeaseError("read_lease_refused")
        import ctypes
        from app.services.emergency_files import _native_path
        from app.smoke.paths import _FileAttributeTagInfo, _kernel32

        self._kernel = _kernel32
        invalid = ctypes.c_void_p(-1).value
        # Hold the directory names as well as the file against deletion/rename.
        for item in (*reversed(path.parents), path):
            directory = item != path
            access = 0x81 if directory else 0x80000000
            share = 3 if directory else 1
            flags = 0x02200000 if directory else 0x00200000
            handle = self._kernel.CreateFileW(_native_path(item), access, share, None, 3, flags, None)
            if handle in (None, invalid):
                raise ReadLeaseError("read_lease_refused")
            self._handles.append(handle)
            attrs = _FileAttributeTagInfo()
            if (not self._kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(attrs), ctypes.sizeof(attrs))
                    or attrs.attributes & 0x400 or bool(attrs.attributes & 0x10) != directory):
                raise ReadLeaseError("read_lease_refused")
            name = ctypes.create_unicode_buffer(32768)
            length = self._kernel.GetFinalPathNameByHandleW(handle, name, len(name), 0)
            if (not 4 < length < len(name) or not name.value.startswith("\\\\?\\")
                    or Path(name.value[4:]) != item):
                raise ReadLeaseError("read_lease_refused")

    def close(self):
        while self._handles:
            # Keep a failed return observable and available to the same owner.
            if not self._kernel.CloseHandle(self._handles[-1]):
                raise ReadLeaseError("read_lease_return_unconfirmed")
            self._handles.pop()
