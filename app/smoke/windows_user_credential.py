"""Windows User scope only. Import and source selection perform no key IO.

The accessor is invoked only by the selected deferred lease after the existing
transport has verified the real grant, exact identities and durable spend.
Current source seals and the empty real pin reject that path before any IO.
"""

from app.smoke.responses_transport import ResponsesTransportError, TransportFailure
from app.smoke.scoped_activation import WINDOWS_USER_SOURCE


def _read_windows_user_value(lease):
    from app.smoke.live_execution import _require_real_entry
    _require_real_entry("credential")  # Refuse before observing even the lease.
    operation = "initialize" if lease._enrollment_source is not None else "resume"
    _require_real_entry(operation)  # Before importing actual winreg.
    try:
        from app.smoke.live_execution import _SCOPED_CALLER, PreparedLiveExecutionTransport
        caller = _SCOPED_CALLER.get()
        if type(caller) is not PreparedLiveExecutionTransport or caller._attempt.get().get("lease") is not lease:
            raise ValueError()
        caller._validate_scoped_io(credential=True)
        from app.smoke.scoped_activation import require_scoped_conditions
        from dataclasses import replace
        scope = require_scoped_conditions()
        if (lease.selection != scope.credentials or lease._scope not in
                (scope, replace(scope, credential_sha256="0" * 64))):
            raise ValueError()
        if _read_windows_user_identity(operation) != scope.windows_user_identity:
            raise ValueError()  # Before HKCU/key IO, independently of caller SID arguments.
        import winreg
        value = _query_user_value(lease, winreg)
        if _read_windows_user_identity(operation) != scope.windows_user_identity:
            raise ValueError()  # Do not publish a value across an identity change.
        return value
    except BaseException:
        raise ResponsesTransportError(TransportFailure.CONFIGURATION) from None


def _read_windows_user_identity(operation="resume"):
    """Sealed native observation; never use names, environment or caller IDs.

    No token handles are opened. The effective-token pseudo-handle needs no
    close. Only a primary token is accepted, so impersonation cannot select HKCU.
    Tests substitute the native call with synthetic buffers; no actual SID IO.
    """
    from app.smoke.live_execution import _require_real_entry, _require_real_issuance
    (_require_real_issuance if operation == "issue" else _require_real_entry)(operation)
    try:
        import ctypes
        from ctypes import wintypes
        api = ctypes.WinDLL("advapi32.dll", use_last_error=True, winmode=0x800)
        query = api.GetTokenInformation
        query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                          wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        query.restype = wintypes.BOOL
        return _query_windows_user_identity(query)
    except BaseException:
        raise ResponsesTransportError(TransportFailure.CONFIGURATION) from None


def _query_windows_user_identity(query):
    """Bounded TokenType/TokenUser parsing, with an explicit native Mock seam."""
    import ctypes
    from ctypes import wintypes
    try:
        class TokenUser(ctypes.Structure):
            _fields_ = [("sid", ctypes.c_void_p), ("attributes", wintypes.DWORD)]
        # GetCurrentThreadEffectiveToken() is the constant pseudo-handle -6.
        token, size, kind = wintypes.HANDLE(-6), wintypes.DWORD(), wintypes.DWORD()
        if (not query(token, 8, ctypes.byref(kind), ctypes.sizeof(kind), ctypes.byref(size))
                or size.value != ctypes.sizeof(kind) or kind.value != 1):
            raise ValueError()  # TokenPrimary only, never an impersonation token.
        data = ctypes.create_string_buffer(256)  # TOKEN_USER + maximum 68-byte SID.
        if not query(token, 1, data, len(data), ctypes.byref(size)) or not 16 <= size.value <= len(data):
            raise ValueError()
        start = ctypes.c_void_p.from_buffer(data).value
        offset = start - ctypes.addressof(data) if start is not None else -1
        if not ctypes.sizeof(TokenUser) <= offset <= size.value - 8:
            raise ValueError()
        sid = data.raw[offset:size.value]
        count = sid[1]
        if sid[0] != 1 or not 1 <= count <= 15 or len(sid) < 8 + count * 4:
            raise ValueError()
        authority = int.from_bytes(sid[2:8], "big")
        parts = [int.from_bytes(sid[n:n + 4], "little") for n in range(8, 8 + count * 4, 4)]
        return "S-1-" + "-".join(map(str, (authority, *parts)))
    except BaseException:
        raise ResponsesTransportError(TransportFailure.CONFIGURATION) from None


def _query_user_value(lease, registry):
    """Read exact HKCU User storage, never Process/Machine or .env fallback.

    REG_EXPAND_SZ is refused: expansion could consult inherited Process values.
    The handle must close normally before a value is returned. Nothing is
    cached, persisted or logged. Tests explicitly pass an in-memory registry Mock.
    """
    try:
        key = registry.OpenKey(registry.HKEY_CURRENT_USER, "Environment", 0, registry.KEY_QUERY_VALUE)
        lease._retain_source_resource(key, registry.CloseKey)
        value, kind = registry.QueryValueEx(key, "OPENAI_API_KEY")
        if kind != registry.REG_SZ or type(value) is not str or not value:
            raise ResponsesTransportError(TransportFailure.CONFIGURATION)
        lease._close_source_resource()
        return value
    except BaseException:
        raise ResponsesTransportError(TransportFailure.CONFIGURATION) from None


def _validate_registry_event(event, arguments, lease):
    """CPython audit arguments only; never import/query the actual registry."""
    try:
        held = lease._source_resource
        if event == "winreg.OpenKey":
            if (len(arguments) != 3 or type(arguments[0]) is not int
                    or arguments[0] & 0xffffffff != 0x80000001
                    or arguments[1:] != ("Environment", 1) or held is not None):
                raise ValueError()
        elif event == "winreg.QueryValue":
            if (len(arguments) != 3 or held is None or held[2]
                    or arguments != (int(held[0]), None, "OPENAI_API_KEY")):
                raise ValueError()
        else:
            raise ValueError()  # No enumeration, Machine access, writes or expansion.
    except BaseException:
        raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED) from None


def windows_user_credential_source():
    """Select metadata behind the real entry seal; do not query the registry."""
    from app.smoke.live_execution import ScopedCredentialAdapter, _require_real_entry
    from app.smoke.scoped_activation import require_scoped_conditions
    _require_real_entry()
    scope = require_scoped_conditions()
    if scope.credential_source != WINDOWS_USER_SOURCE:
        raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED)
    return ScopedCredentialAdapter(scope.credentials, lambda _, lease: _read_windows_user_value(lease),
                                   source_id=WINDOWS_USER_SOURCE)


def windows_user_enrollment_source(selection):
    """Future enrollment source selection; no grant and no acquisition here.

    Separate approval/source change is required even to select this source.
    The accessor independently denies before actual User/registry access.
    """
    from app.smoke.live_execution import ScopedCredentialAdapter, _require_real_issuance
    _require_real_issuance("initialize")
    return ScopedCredentialAdapter(selection, lambda _, lease: _read_windows_user_value(lease),
                                   source_id=WINDOWS_USER_SOURCE)
