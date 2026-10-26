"""TTS内部stdio。参照: native feasibility 1278bf7。creating threadがevent付きoverlapped I/Oを回収する。"""
import ctypes
from ctypes import wintypes as w
from uuid import uuid4

from app.smoke.paths import IsolationError
from app.smoke.native_release import capture_release, release_slot, release_many

CHUNK = 8192
INVALID = ctypes.c_void_p(-1).value


class _Overlapped(ctypes.Structure):
    _fields_ = [("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                ("offset", w.DWORD), ("offset_high", w.DWORD), ("event", w.HANDLE)]


class _Security(ctypes.Structure):
    _fields_ = [("length", w.DWORD), ("descriptor", w.LPVOID), ("inherit", w.BOOL)]


def configure(kernel):
    signatures = {
        "CreateNamedPipeW": ([w.LPCWSTR, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.LPVOID], w.HANDLE),
        "CreateFileW": ([w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE], w.HANDLE),
        "CreateEventW": ([w.LPVOID, w.BOOL, w.BOOL, w.LPCWSTR], w.HANDLE),
        "ResetEvent": ([w.HANDLE], w.BOOL),
        "SetHandleInformation": ([w.HANDLE, w.DWORD, w.DWORD], w.BOOL),
        "ConnectNamedPipe": ([w.HANDLE, ctypes.POINTER(_Overlapped)], w.BOOL),
        "ReadFile": ([w.HANDLE, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.POINTER(_Overlapped)], w.BOOL),
        "WriteFile": ([w.HANDLE, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.POINTER(_Overlapped)], w.BOOL),
        "GetOverlappedResult": ([w.HANDLE, ctypes.POINTER(_Overlapped), ctypes.POINTER(w.DWORD), w.BOOL], w.BOOL),
        "CancelIoEx": ([w.HANDLE, ctypes.POINTER(_Overlapped)], w.BOOL),
        "LocalFree": ([w.LPVOID], w.LPVOID),
    }
    for name, (args, result) in signatures.items():
        fn = getattr(kernel, name)
        fn.argtypes, fn.restype = args, result
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [w.HANDLE], w.BOOL
    capture_release(kernel)
    capture_release(kernel, "LocalFree")


class Pipe:
    """一stream/一operation。pending中のbuffer/event/OVERLAPPEDを再利用しない。"""
    def __init__(self, kernel, stream):
        self.kernel, self.stream = kernel, stream
        self.parent = self.child = None
        self.overlapped = _Overlapped()
        self.buffer = None
        self.pending = False
        self.kind = None
        self.cancel_requested = False
        self.eof = False
        self.completed = 0
        self.cancel_completions = 0
        self.normal_after_cancel = 0
        self.descriptor = w.LPVOID()
        self._releases = {}

    def prepare(self):
        k = self.kernel
        # 新kernel objectだけのprotected DACL。既存file/registry ACLは変更しない。
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
        convert.argtypes = [w.LPCWSTR, w.DWORD, ctypes.POINTER(w.LPVOID), w.LPVOID]
        convert.restype = w.BOOL
        if not convert("D:P(A;;GA;;;SY)(A;;GA;;;OW)", 1, ctypes.byref(self.descriptor), None):
            raise IsolationError("Fake pipe security unavailable")
        security = _Security(ctypes.sizeof(_Security), self.descriptor, False)
        name = "\\\\.\\pipe\\puella-fake-" + uuid4().hex
        self.parent = k.CreateNamedPipeW(name, (2 if self.stream == "stdin" else 1) | 0x40000000 | 0x80000,
                                        8, 1, 4096, 4096, 0, ctypes.byref(security))
        if self.parent == INVALID:
            self.server_error = ctypes.get_last_error()  # scalar only, before cleanup can replace it
            self.parent = None
            raise IsolationError("Fake overlapped pipe unavailable")
        self.overlapped.event = k.CreateEventW(None, True, False, None)
        if not self.overlapped.event:
            raise IsolationError("Fake I/O event unavailable")
        self.kind, self.pending = "connect", True
        if k.ConnectNamedPipe(self.parent, ctypes.byref(self.overlapped)):
            self.pending = False
        elif ctypes.get_last_error() != 997:
            self.pending = False
            raise IsolationError("Fake pipe connect failed")
        self.child = k.CreateFileW(name, 0x80000000 if self.stream == "stdin" else 0x40000000,
                                   0, None, 3, 0, None)
        if self.child == INVALID:
            self.client_error = ctypes.get_last_error()
            self.child = None
            raise IsolationError("Fake stdio client unavailable")
        if not k.SetHandleInformation(self.child, 1, 1):
            raise IsolationError("Fake stdio inheritance failed")
        # Connect completion is still polled by the owner; no blocking wait here.

    _guarded_prepare_code = prepare.__code__

    def issue(self, data=None):
        if self.pending or self.eof:
            return
        if not self.kernel.ResetEvent(self.overlapped.event):
            raise IsolationError("Fake I/O reset failed")
        self.kind = "write" if data is not None else "read"
        self.buffer = ctypes.create_string_buffer(data, len(data)) if data is not None else ctypes.create_string_buffer(CHUNK)
        self.cancel_requested = False
        count = w.DWORD()
        # Storage is retained BEFORE the OS can create an outstanding operation.
        self.pending = True
        fn = self.kernel.WriteFile if data is not None else self.kernel.ReadFile
        result = fn(self.parent, self.buffer, len(self.buffer), ctypes.byref(count), ctypes.byref(self.overlapped))
        if result:
            return self._finish(count.value, 0)
        error = ctypes.get_last_error()
        if error == 997:
            return None
        return self._finish(count.value, error)

    def poll(self):
        if not self.pending:
            return None
        count = w.DWORD()
        result = self.kernel.GetOverlappedResult(self.parent, ctypes.byref(self.overlapped), ctypes.byref(count), False)
        if result:
            return self._finish(count.value, 0)
        error = ctypes.get_last_error()
        if error == 996:  # IO_INCOMPLETE: cancellation request is not completion.
            return None
        # Unexpected observation errors do not prove the operation is complete.
        if error not in (109, 232, 995):
            raise IsolationError("Fake I/O completion unknown")
        return self._finish(count.value, error)

    def _finish(self, count, error):
        kind = self.kind
        if error not in (0, 109, 232, 995):
            # Immediate API failure has no pending request.
            self.pending = False
            self.buffer = None
            raise IsolationError("Fake I/O failed")
        if not error and kind in ("read", "write") and not 0 <= count <= len(self.buffer):
            raise IsolationError("Fake I/O byte count conflict")
        data = self.buffer.raw[:count] if kind == "read" and not error else b""
        self.completed += 1
        if self.cancel_requested:
            self.cancel_completions += error == 995
            self.normal_after_cancel += error == 0
        self.pending = False
        self.buffer = None
        if kind == "read" and (error in (109, 232) or not error and count == 0):
            self.eof = True
        return kind, count, data, error

    def cancel(self):
        if self.pending and not self.cancel_requested:
            if not self.kernel.CancelIoEx(self.parent, ctypes.byref(self.overlapped)) and ctypes.get_last_error() != 1168:
                raise IsolationError("Fake I/O cancellation pending")
            self.cancel_requested = True

    def close_child(self):
        release_slot(self._releases, "child", self, "child", self.kernel.CloseHandle)

    def close(self):
        if self.pending:
            raise IsolationError("Fake outstanding I/O must complete before close")
        release_many((self.close_child,
            lambda: release_slot(self._releases, "parent", self, "parent", self.kernel.CloseHandle),
            lambda: release_slot(self._releases, "event", self.overlapped, "event", self.kernel.CloseHandle),
            lambda: release_slot(self._releases, "descriptor", self.descriptor, "value", self.kernel.LocalFree, "LocalFree")))
