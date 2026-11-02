"""Socket-free HTTP/1.1 probe and reusable synthetic httpcore backend."""
from collections import deque
import json
from pathlib import Path
import sys


def wire_response(body=b"synthetic-wire-body", *, status=200, chunked=False):
    headers = [b"HTTP/1.1 " + str(status).encode() + b" Synthetic", b"Content-Type: text/event-stream"]
    if chunked:
        headers.append(b"Transfer-Encoding: chunked")
        encoded = b"".join(hex(len(part))[2:].encode() + b"\r\n" + part + b"\r\n"
                            for part in (body[:3], body[3:]) if part)
        body = encoded + b"0\r\n\r\n"
    else:
        headers.append(b"Content-Length: " + str(len(body)).encode())
    return b"\r\n".join(headers) + b"\r\n\r\n" + body


# Imported only after the CLI installs socket/credential guards. Imports alone
# do not create a backend or read actual environment credentials.
def backend_class():
    import httpcore

    class ScriptedStream(httpcore.NetworkStream):
        def __init__(self, owner, chunks, *, role="raw"):
            self.owner, self.chunks, self.role = owner, deque(chunks), role
            self.closed = False
            self.close_calls = self.read_calls = self.write_calls = 0
            self.timeouts = []

        def read(self, max_bytes, timeout=None):
            self.read_calls += 1
            self.timeouts.append(("read", timeout))
            self.owner.invoke("read", self)
            if self.owner.read_error is not None:
                raise self.owner.read_error
            if not self.chunks:
                return b""
            chunk = self.chunks.popleft()
            if len(chunk) > max_bytes:
                self.chunks.appendleft(chunk[max_bytes:])
                chunk = chunk[:max_bytes]
            return chunk

        def write(self, buffer, timeout=None):
            self.write_calls += 1
            self.timeouts.append(("write", timeout))
            self.owner.writes.append(bytes(buffer))
            self.owner.invoke("write", self)
            if self.owner.write_error is not None:
                raise self.owner.write_error

        def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            self.owner.tls_calls.append((server_hostname, timeout, ssl_context))
            self.owner.invoke("tls", self)
            if self.owner.tls_error is not None:
                raise self.owner.tls_error
            if self.owner.tls_distinct:
                stream = ScriptedStream(self.owner, self.chunks, role="tls")
                self.chunks.clear()
                self.owner.streams.append(stream)
                return stream
            return self

        def get_extra_info(self, info):
            return False if info == "is_readable" else None

        def close(self):
            self.close_calls += 1
            self.owner.invoke("close", self)
            if self.owner.close_failures > 0 and self.role == self.owner.fail_role:
                self.owner.close_failures -= 1
                raise RuntimeError("synthetic-private-close-detail")
            self.closed = True

    class ScriptedBackend(httpcore.NetworkBackend):
        def __init__(self, wire=None, *, chunks=None, hook=None, close_failures=0,
                     tls_distinct=False, fail_role="raw", connect_error=None,
                     tls_error=None, read_error=None, write_error=None):
            self.chunks = [wire_response() if wire is None else wire] if chunks is None else list(chunks)
            self.hook, self.close_failures = hook, close_failures
            self.tls_distinct, self.fail_role = tls_distinct, fail_role
            self.connect_error, self.tls_error = connect_error, tls_error
            self.read_error, self.write_error = read_error, write_error
            self.connect_calls, self.tls_calls, self.streams, self.writes = [], [], [], []
            self.operations = []

        def invoke(self, phase, stream=None):
            from threading import get_ident
            self.operations.append((phase, get_ident()))
            if self.hook is not None:
                self.hook(phase, stream)

        def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            self.connect_calls.append((host, port, timeout, local_address, socket_options))
            self.invoke("connect")
            if self.connect_error is not None:
                raise self.connect_error
            stream = ScriptedStream(self, self.chunks)
            self.streams.append(stream)
            return stream

        def connect_unix_socket(self, *args, **kwargs):
            raise AssertionError("unexpected unix socket")

        def sleep(self, seconds):
            raise AssertionError("unexpected retry sleep")

    return ScriptedBackend


def __getattr__(name):
    if name == "ScriptedBackend":
        return backend_class()
    raise AttributeError(name)


def install_guards():
    import os
    import socket
    import ssl  # Define SSLSocket before replacing socket construction.
    counters = {"environment_lookups": 0, "network_attempts": 0}
    denied = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy",
              "all_proxy", "no_proxy", "SSLKEYLOGFILE", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    original_get, original_item = os._Environ.get, os._Environ.__getitem__
    def guarded_get(self, key, default=None):
        if key.startswith("OPENAI_") or key in denied:
            counters["environment_lookups"] += 1
            raise AssertionError("forbidden environment lookup")
        return original_get(self, key, default)
    def guarded_item(self, key):
        if key.startswith("OPENAI_") or key in denied:
            counters["environment_lookups"] += 1
            raise AssertionError("forbidden environment lookup")
        return original_item(self, key)
    os._Environ.get, os._Environ.__getitem__ = guarded_get, guarded_item
    def deny(*args, **kwargs):
        counters["network_attempts"] += 1
        raise AssertionError("network prohibited")
    original_socket = socket.socket
    class DeniedSocket(original_socket):
        def __init__(self, *args, **kwargs):
            deny()
    socket.socket = DeniedSocket
    for name in ("create_connection", "getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "socketpair"):
        if hasattr(socket, name):
            setattr(socket, name, deny)
    return counters


def run(scenario):
    counters = install_guards()
    import httpcore
    import httpx
    import ssl
    from threading import Event
    from time import monotonic
    from app.llm.control import StreamControl
    from app.llm.http_transport import ControlledHTTPTransport
    from app.llm.responses import LLMFailure
    ScriptedBackend = backend_class()
    control = StreamControl(Event(), monotonic() + 60)
    backend = ScriptedBackend(wire_response("合成SSE 🙂".encode(), chunked=scenario == "chunked"),
                              tls_distinct=scenario == "tls-distinct")
    client = response = None
    transport = None
    observed = {}
    try:
        if scenario == "no-default-backend":
            try:
                ControlledHTTPTransport(control, None)
                raise AssertionError("default backend accepted")
            except LLMFailure as error:
                assert error.code == "not_authorized"
            return counters
        if scenario.startswith("cancel-") or scenario.startswith("deadline-"):
            phase = scenario.split("-", 1)[1]
            if scenario.startswith("cancel-"):
                backend.hook = lambda actual, stream: control.cancel.set() if actual == phase else None
            else:
                import app.llm.control as control_module
                import app.llm.http_transport as transport_module
                clock = [0.0]
                control_module.monotonic = transport_module.monotonic = lambda: clock[0]
                control = StreamControl(Event(), 10.0)
                backend.hook = lambda actual, stream: clock.__setitem__(0, 11.0) if actual == phase else None
        if scenario == "timeouts":
            import app.llm.control as control_module
            import app.llm.http_transport as transport_module
            clock = [0.0]
            control_module.monotonic = transport_module.monotonic = lambda: clock[0]
            control = StreamControl(Event(), 10.0)
            backend.hook = lambda phase, stream: clock.__setitem__(0, clock[0] + .2)
        errors = {
            "connect-timeout": ("connect_error", httpcore.ConnectTimeout("synthetic-private-detail"), httpx.ConnectTimeout),
            "read-timeout": ("read_error", httpcore.ReadTimeout("synthetic-private-detail"), httpx.ReadTimeout),
            "write-timeout": ("write_error", httpcore.WriteTimeout("synthetic-private-detail"), httpx.WriteTimeout),
            "connect-error": ("connect_error", httpcore.ConnectError("synthetic-private-detail"), httpx.ConnectError),
            "tls-error": ("tls_error", httpcore.ConnectError("synthetic-private-detail"), httpx.ConnectError),
        }
        if scenario in errors:
            attribute, error, _ = errors[scenario]
            setattr(backend, attribute, error)
        if scenario in ("close-after-eof", "close-pool", "close-tls-failure", "close-two-failures"):
            backend.close_failures = 2 if scenario == "close-two-failures" else 1
        if scenario == "close-tls-failure":
            backend.tls_error = httpcore.ConnectError("synthetic-private-tls")
        transport = ControlledHTTPTransport(control, backend)
        client = httpx.Client(transport=transport, trust_env=False, follow_redirects=False)
        url, method = "https://api.openai.com/v1/responses", "POST"
        invalid = {
            "bad-host": "https://example.com/v1/responses",
            "bad-port": "https://api.openai.com:444/v1/responses",
            "bad-scheme": "http://api.openai.com/v1/responses",
            "bad-path": "https://api.openai.com/v1/models",
            "bad-query": "https://api.openai.com/v1/responses?secret=synthetic",
            "bad-userinfo": "https://synthetic:synthetic@api.openai.com/v1/responses",
            "bad-fragment": "https://api.openai.com/v1/responses#synthetic",
        }
        url = invalid.get(scenario, url)
        if scenario == "bad-method":
            method = "GET"
        request = client.build_request(method, url, content=b'{"synthetic":true}',
                                       headers={"Authorization": "Bearer synthetic-not-a-real-credential"}, timeout=30.0)
        def send():
            return client.send(request, stream=True)
        if scenario in invalid or scenario == "bad-method":
            try:
                send()
                raise AssertionError("invalid endpoint accepted")
            except LLMFailure as error:
                assert error.code == "not_authorized"
            assert not backend.connect_calls and not backend.writes
        elif scenario.startswith("cancel-") or scenario.startswith("deadline-"):
            try:
                response = send()
                response.read()
                raise AssertionError("control did not stop")
            except LLMFailure as error:
                assert error.code == ("cancelled" if scenario.startswith("cancel-") else "timeout")
        elif scenario in errors:
            try:
                response = send()
                response.read()
                raise AssertionError("network fault did not fail")
            except errors[scenario][2] as error:
                assert "private" not in str(error)
            assert len(backend.connect_calls) == 1
        elif scenario == "close-tls-failure":
            try:
                send()
                raise AssertionError("tls fault did not fail")
            except httpx.ConnectError:
                pass
            try:
                client.close()
                raise AssertionError("close fault not retained")
            except RuntimeError:
                pass
            assert client.is_closed and not transport.closed
            assert backend.streams[0].close_calls == 1
            transport.retry_close()
            assert backend.streams[0].close_calls == 2
        elif scenario in ("close-after-eof", "close-pool", "close-two-failures"):
            response = send()
            try:
                if scenario == "close-pool":
                    client.close()
                else:
                    response.read()
                raise AssertionError("close fault not retained")
            except RuntimeError:
                pass
            assert not transport.closed
            try:
                transport.assert_streams_closed()
                raise AssertionError("lower close falsely confirmed")
            except RuntimeError:
                pass
            try:
                client.close()
            except RuntimeError:
                pass
            assert client.is_closed and backend.streams[0].close_calls == 1
            assert not transport.closed
            if scenario == "close-two-failures":
                try:
                    transport.retry_close()
                    raise AssertionError("second failure falsely confirmed")
                except RuntimeError:
                    pass
                assert not transport.closed and backend.streams[0].close_calls == 2
            transport.retry_close()
            assert transport.closed
            assert backend.streams[0].close_calls == (3 if scenario == "close-two-failures" else 2)
        else:
            response = send()
            assert response.http_version == "HTTP/1.1"
            assert response.read() == "合成SSE 🙂".encode()
            transport.assert_streams_closed()
            assert len(backend.connect_calls) == 1 and len(backend.tls_calls) == 1
            host, timeout, context = backend.tls_calls[0]
            assert host == "api.openai.com" and timeout > 0
            assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
            assert context.minimum_version >= ssl.TLSVersion.TLSv1_2
            wire = b"".join(backend.writes)
            assert wire.startswith(b"POST /v1/responses HTTP/1.1\r\n")
            assert b"Bearer synthetic-not-a-real-credential" in wire
            if scenario == "tls-distinct":
                assert len(backend.streams) == 2 and all(stream.closed for stream in backend.streams)
            if scenario == "timeouts":
                values = [backend.connect_calls[0][2], timeout]
                values += [value for stream in backend.streams for phase, value in stream.timeouts]
                assert all(0 < value <= 10 for value in values)
                assert values[-1] < values[0]
            if scenario == "one-request":
                try:
                    send()
                    raise AssertionError("second request accepted")
                except LLMFailure as error:
                    assert error.code == "not_authorized"
                assert len(backend.connect_calls) == 1
    finally:
        if response is not None:
            try:
                response.close()
            except RuntimeError:
                pass
        if client is not None:
            try:
                client.close()
            except RuntimeError:
                pass
        if transport is not None:
            if not transport.closed:
                transport.retry_close()
            assert transport.closed
            transport.assert_streams_closed()
            assert all(stream.closed for stream in backend.streams)
    assert counters == {"environment_lookups": 0, "network_attempts": 0}
    return counters


def run_client(scenario):
    counters = install_guards()
    import gc
    import io
    import logging
    from queue import Empty
    from threading import Event
    from time import monotonic, sleep
    import httpcore
    from app.llm.control import StreamControl
    from app.llm.credentials import MemoryCredential
    from app.llm.generation import ResponsesGeneration
    from app.llm.http_client import HttpResponsesClient
    from app.llm.http_transport import ControlledHTTPTransport
    from app.llm.responses import ClientOptions, LLMFailure, ResponseDecoder, build_payload
    from app.models.llm_settings import LLMSettings
    from app.s1.model import Request
    ScriptedBackend = backend_class()
    final_text, preview = "合成canonical完成🙂", "合成preview"
    events = [
        {"type": "response.created", "sequence_number": 0, "response": {"id": "resp_http"}},
        {"type": "response.output_text.delta", "sequence_number": 1, "item_id": "msg_http",
         "output_index": 0, "content_index": 0, "delta": preview},
        {"type": "response.completed", "sequence_number": 2,
         "response": {"id": "resp_http", "status": "completed", "error": None, "incomplete_details": None,
                      "output": [{"id": "msg_http", "type": "message", "role": "assistant", "status": "completed",
                                  "content": [{"type": "output_text", "text": final_text}]}]}},
    ]
    body = b"".join(b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n" for event in events)
    wire = wire_response(body, chunked=scenario == "client-chunked")
    backend = ScriptedBackend(wire, chunks=[wire[index:index+1] for index in range(len(wire))] if scenario == "client-byte-split" else None)
    control = StreamControl(Event(), monotonic() + 60)
    expected = None
    if scenario.startswith("client-status-") or scenario == "client-error-body":
        status = 401 if scenario == "client-error-body" else int(scenario.rsplit("-", 1)[1])
        header = (b"HTTP/1.1 " + str(status).encode() + b" Synthetic\r\nContent-Length: 29\r\n"
                  b"X-Private: synthetic-private-header\r\nLocation: https://forbidden.invalid/\r\n\r\n")
        backend = ScriptedBackend(chunks=[header, b"synthetic-private-server-body"])
        expected = "authentication" if status in (401, 403) else "rate_limit" if status == 429 else "server" if status >= 500 else "provider"
    elif scenario == "client-bad-content-type":
        backend = ScriptedBackend(wire.replace(b"text/event-stream", b"application/json"))
        expected = "invalid_response"
    elif scenario == "client-compressed":
        backend = ScriptedBackend(wire.replace(b"\r\n\r\n", b"\r\nContent-Encoding: gzip\r\n\r\n", 1))
        expected = "invalid_response"
    elif scenario in ("client-heartbeat-cancel", "client-heartbeat-deadline"):
        comment = b": tick\n\n"
        frame = hex(len(comment))[2:].encode() + b"\r\n" + comment + b"\r\n"
        backend = ScriptedBackend(chunks=[b"HTTP/1.1 200 Synthetic\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"] + [frame] * 20)
        if scenario.endswith("cancel"):
            backend.hook = lambda phase, stream: control.cancel.set() if phase == "read" and stream.read_calls == 4 else None
            expected = "cancelled"
        else:
            import app.llm.control as control_module
            import app.llm.http_transport as transport_module
            clock = [0.0]
            control_module.monotonic = transport_module.monotonic = lambda: clock[0]
            control = StreamControl(Event(), 10.0)
            backend.hook = lambda phase, stream: clock.__setitem__(0, 11.0) if phase == "read" and stream.read_calls == 4 else None
            expected = "timeout"
    elif scenario == "client-body-read-timeout":
        header, data = wire.split(b"\r\n\r\n", 1)
        backend = ScriptedBackend(chunks=[header + b"\r\n\r\n", data])
        def read_timeout(phase, stream):
            if phase == "read" and stream.read_calls == 2:
                backend.read_error = httpcore.ReadTimeout("synthetic-private-read")
        backend.hook = read_timeout
        expected = "timeout"
    elif scenario.startswith("generation-close-"):
        backend.close_failures = 2 if scenario == "generation-close-twice" else 1
        if scenario == "generation-close-tls":
            backend.tls_distinct = True
            backend.fail_role = "tls"
    root_logger = logging.getLogger()
    previous_level = root_logger.level
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.DEBUG)
    unraisable, original_hook = [], sys.unraisablehook
    sys.unraisablehook = lambda item: unraisable.append(type(item.exc_value).__name__)
    clients, credentials, transports = [], [], []
    def credential_source():
        credential = MemoryCredential("synthetic-private-credential")
        credentials.append(credential)
        return credential
    def factory(options):
        def transport_factory(bound_control, timeout_seconds):
            transport = ControlledHTTPTransport(bound_control, backend)
            transports.append(transport)
            return transport
        client = HttpResponsesClient(options, credential_source=credential_source, transport_factory=transport_factory)
        clients.append(client)
        return client
    request = Request("synthetic-g", "synthetic-c", "synthetic-character", "synthetic-name", "synthetic-persona",
                      "synthetic-current", (("synthetic-old-user", "synthetic-old-assistant"),),
                      provider="openai-offline", llm_settings=LLMSettings(model="synthetic-http-model"))
    client, stream, worker = None, None, None
    try:
        if scenario.startswith("generation-close-"):
            worker = ResponsesGeneration(request, client_factory=factory)
            emitted = []
            limit = monotonic() + 5
            while monotonic() < limit:
                try:
                    while True:
                        emitted.append(worker.events.get_nowait())
                except Empty:
                    pass
                if worker.cleanup_unconfirmed:
                    break
                sleep(.005)
            assert worker.cleanup_unconfirmed and not worker.physically_finished
            assert [(event.kind, event.text) for event in emitted if event.kind == "final"] == [("final", final_text)]
            failed_stream = next(stream for stream in backend.streams if stream.role == backend.fail_role)
            assert failed_stream.close_calls == 1
            worker.stop()
            worker.retry_cleanup()
            if scenario == "generation-close-twice":
                limit = monotonic() + 5
                while failed_stream.close_calls < 2 and monotonic() < limit:
                    sleep(.005)
                assert not worker.physically_finished and failed_stream.close_calls == 2
                worker.retry_cleanup()
            limit = monotonic() + 5
            while not worker.physically_finished and monotonic() < limit:
                sleep(.005)
            assert worker.physically_finished
            assert len(set(ident for phase, ident in backend.operations)) == 1
        else:
            client = factory(ClientOptions(request.llm_settings.read_timeout_seconds))
            client.bind_control(control)
            try:
                stream = client.responses.create(**build_payload(request))
                decoder = ResponseDecoder()
                decoded = [result for event in stream if (result := decoder.feed(event)) is not None]
                assert expected is None
                assert decoded[-1] == ("final", final_text) and decoded[0] == ("delta", preview)
            except LLMFailure as error:
                assert expected is not None and error.code == expected
            if scenario.startswith("client-status-") or scenario == "client-error-body":
                assert backend.streams[0].read_calls == 1  # HTTP error body was never consumed.
        assert len(clients) == len(credentials) == len(transports) == 1
        assert len(backend.connect_calls) == 1
        sent = b"".join(backend.writes)
        headers, json_body = sent.split(b"\r\n\r\n", 1)
        assert b"Accept-Encoding: identity" in headers
        assert b"X-Synthetic" not in headers
        payload = json.loads(json_body)
        assert payload["model"] == "synthetic-http-model" and "timeout" not in payload
        assert payload["instructions"] == "synthetic-persona" and payload["input"][-1]["content"] == "synthetic-current"
        assert payload["store"] is False and payload["stream"] is True
    finally:
        if stream is not None:
            stream.close()
        for owned in clients:
            try:
                owned.close()
            except RuntimeError:
                owned.retry_close()
        if worker is not None and not worker.physically_finished:
            worker.stop()
            worker.retry_cleanup()
        gc.collect()
        gc.collect()
        captured = output.getvalue()
        root_logger.removeHandler(handler)
        root_logger.setLevel(previous_level)
        sys.unraisablehook = original_hook
    assert not unraisable
    assert "synthetic-private" not in captured and "synthetic-persona" not in captured
    assert all(transport.closed for transport in transports)
    assert all(client.credential is None and "Authorization" not in client.request.headers for client in clients)
    assert counters == {"environment_lookups": 0, "network_attempts": 0}
    return counters


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    try:
        result = (run_client if sys.argv[1].startswith(("client-", "generation-")) else run)(sys.argv[1])
    except BaseException as error:
        trace = error.__traceback__
        while trace.tb_next is not None:
            trace = trace.tb_next
        print(json.dumps({"scenario": sys.argv[1], "failure_type": type(error).__name__, "failure_line": trace.tb_lineno}))
        raise SystemExit(2)
    print(json.dumps({"scenario": sys.argv[1], "pass": True, **result}))