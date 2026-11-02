"""SDK seam restricted to HTTPX MockTransport until a live-use task is approved.

Track lower stream/transport close returns independently of HTTPX's early closed
flags. A failed public close is retried only through these explicit witnesses.
"""
from .responses import LLMFailure


class _ByteStream:
    def __init__(self, inner, control):
        self.inner, self.control = inner, control
        self.closed = False
        self.attempted = False
        self.assigned = False
        self.total = self.frame = 0
        self.tail = b""

    def __iter__(self):
        iterator = iter(self.inner)
        while True:
            self.control.check()
            try:
                chunk = next(iterator)
            except StopIteration:
                return
            self.control.check()
            if type(chunk) is not bytes:
                raise LLMFailure("invalid_response")
            self.total += len(chunk)
            if self.total > self.control.max_stream_bytes:
                raise LLMFailure("stream_limit")
            for value in chunk:
                self.frame += 1
                if self.frame > self.control.max_frame_bytes:
                    raise LLMFailure("stream_limit")
                self.tail = (self.tail + bytes((value,)))[-4:]
                if self.tail.endswith((b"\n\n", b"\r\r", b"\r\n\r\n")):
                    self.frame = 0
            yield chunk

    def close(self):
        if not self.closed:
            self.attempted = True
            self.inner.close()
            self.closed = True


class _Transport:
    def __init__(self, inner, control):
        self.inner, self.control = inner, control
        self.closed = False
        self.streams = []

    def handle_request(self, request):
        import httpx
        self.control.check()
        response = self.inner.handle_request(request)
        if not isinstance(response.stream, httpx.SyncByteStream):
            raise LLMFailure("invalid_response")
        # HTTPX requires a SyncByteStream instance. Keep the witness separate so
        # Response.close/is_closed cannot turn a failed inner.close into proof.
        witness = _ByteStream(response.stream, self.control)
        class GuardedStream(httpx.SyncByteStream):
            def __iter__(self):
                return iter(witness)
            def close(self):
                witness.close()
        self.streams.append(witness)
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            # Count the bytes the SSE decoder will actually see. Compressed
            # transfer could expand past raw limits, so it is unsupported here.
            raise LLMFailure("invalid_response")
        # Normalize preloaded Mock responses too: their cached content/early
        # closed flags must not bypass the raw guard or its close witness.
        return httpx.Response(response.status_code, headers=response.headers,
                              stream=GuardedStream(), extensions=response.extensions)

    def close(self):
        if not self.closed:
            self.inner.close()
            self.closed = True


class _SDKStream:
    def __init__(self, stream, witness):
        self.stream, self.witness = stream, witness
        witness.assigned = True

    def __iter__(self):
        return iter(self.stream)

    def close(self):
        self.stream.close()
        if not self.witness.closed:
            raise RuntimeError("stream_close_unconfirmed")

    def retry_close(self):
        self.witness.close()  # Bypass any public wrapper's premature closed flag.
        self.stream.close()
        if not self.witness.closed:
            raise RuntimeError("stream_close_unconfirmed")


class SdkOfflineClient:
    def __init__(self, options, *, transport):
        import httpx
        if not isinstance(transport, httpx.MockTransport):
            raise LLMFailure("not_authorized")
        # Construction has no client/stream resources; the producer owns this
        # object before create can allocate or fail part way through setup.
        self.responses = self
        self.options, self.inner = options, transport
        self.control = self.transport = self.http = self.sdk = None

    def bind_control(self, control):
        self.control = control

    def create(self, **payload):
        import httpx
        from openai import OpenAI
        if self.control is None or self.transport is not None:
            raise LLMFailure("invalid_response")
        self.control.check()
        self.transport = _Transport(self.inner, self.control)
        self.http = httpx.Client(transport=self.transport, timeout=self.options.timeout_seconds,
                                 trust_env=False, follow_redirects=False)
        self.sdk = OpenAI(api_key="synthetic-offline-not-a-real-credential", admin_api_key="",
                          organization="", project="", webhook_secret="",
                          base_url=self.options.base_url, timeout=self.options.timeout_seconds,
                          max_retries=0, http_client=self.http,
                          default_headers={"Accept-Encoding": "identity"})
        stream = self.sdk.responses.create(**payload)
        if len(self.transport.streams) != 1:
            raise LLMFailure("invalid_response")
        return _SDKStream(stream, self.transport.streams[0])

    def _close_unassigned(self, *, retry):
        pending = False
        for witness in self.transport.streams if self.transport else ():
            if not witness.assigned and not witness.closed:
                if witness.attempted and not retry:
                    pending = True
                    continue
                try:
                    witness.close()
                except Exception:
                    pending = True
        return pending

    def close(self):
        pending = self._close_unassigned(retry=False)
        if self.sdk is not None:
            self.sdk.close()
        elif self.http is not None:
            self.http.close()
        else:
            self.inner.close()
        if pending or (self.transport is not None and not self.transport.closed):
            raise RuntimeError("client_close_unconfirmed")

    def retry_close(self):
        pending = self._close_unassigned(retry=True)
        if self.transport is not None:
            self.transport.close()  # Direct witness, not SDK/httpx early flags.
        self.close()
        if pending:
            raise RuntimeError("client_close_unconfirmed")
