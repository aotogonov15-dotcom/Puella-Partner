"""Explicit session-memory credential ownership; no discovery or live grant."""
from threading import Lock

from app.llm.credentials import MemoryCredential
from app.llm.http_client import live_http_client_factory
from app.llm.responses import ClientOptions, LLMFailure


class SessionCredentials:
    __slots__ = ("_buffer", "_issued", "_closed", "_lock")

    def __init__(self, explicit_token):
        checked = MemoryCredential(explicit_token)
        self._buffer = bytearray(explicit_token.encode("ascii"))
        checked.clear()
        self._issued, self._closed = 0, False
        self._lock = Lock()

    def __repr__(self):
        return "SessionCredentials(<redacted>)"

    __str__ = __repr__

    def __call__(self):
        with self._lock:
            if self._closed or self._issued >= 2:
                raise LLMFailure("authentication")
            credential = MemoryCredential(self._buffer.decode("ascii"))
            self._issued += 1
            return credential

    def close(self):
        with self._lock:
            self._buffer[:] = b"\x00" * len(self._buffer)
            self._buffer.clear()
            self._closed = True
        # No claim of zeroizing copies held by Python/Qt/HTTP/OS or the caller.


def prepare_live_trial(plan, *, credential_prompt=None):
    # The existing S3 gate runs first, before plan evaluation, UI, keys or I/O.
    # It always raises. This preparation task adds no grant/enable mechanism.
    return live_http_client_factory(ClientOptions(10), credential_source=credential_prompt)
