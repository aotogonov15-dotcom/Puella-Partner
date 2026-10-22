"""Windows User scope only. Import and source selection perform no key IO.

The accessor is invoked only by the selected deferred lease after the existing
transport has verified the real grant, exact identities and durable spend.
Current source seals and the empty real pin reject that path before any IO.
"""

from app.smoke.responses_transport import ResponsesTransportError, TransportFailure
from app.smoke.scoped_activation import WINDOWS_USER_SOURCE


def _read_windows_user_value(lease):
    from app.smoke.live_execution import _require_real_entry
    _require_real_entry()  # Direct use also denies before importing actual winreg.
    try:
        import winreg
        return _query_user_value(lease, winreg)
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
    _require_real_issuance()
    return ScopedCredentialAdapter(selection, lambda _, lease: _read_windows_user_value(lease),
                                   source_id=WINDOWS_USER_SOURCE)
