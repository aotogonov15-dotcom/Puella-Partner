"""Real SDK serialization/SSE proof in a synthetic, socket-denied process."""
from pathlib import Path
import json
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

SECRET_ENV_NAMES = frozenset({'OPENAI_API_KEY', 'OPENAI_ADMIN_KEY', 'OPENAI_ORG_ID',
                              'OPENAI_PROJECT_ID', 'OPENAI_WEBHOOK_SECRET'})
credential_reads = []
class SyntheticEnvironment(dict):
    def get(self, key, default=None):
        if key in SECRET_ENV_NAMES:
            credential_reads.append(key)
            raise RuntimeError('credential_environment_read_forbidden')
        # The SDK optionally reads log/custom-header flags. Never consult the
        # calling process environment, including when these values are absent.
        return super().get(key, default)
    def __getitem__(self, key):
        if key in SECRET_ENV_NAMES:
            credential_reads.append(key)
            raise RuntimeError('credential_environment_read_forbidden')
        return super().__getitem__(key)
    def __contains__(self, key):
        if key in SECRET_ENV_NAMES:
            credential_reads.append(key)
            raise RuntimeError('credential_environment_read_forbidden')
        return super().__contains__(key)

os.environ = SyntheticEnvironment({'SYSTEMROOT': r'C:\Windows', 'WINDIR': r'C:\Windows',
                                  'TEMP': str(Path(sys.argv[1]).resolve()),
                                  'TMP': str(Path(sys.argv[1]).resolve())})
# Prove the refusal guard itself, without querying a host credential's presence.
try:
    os.getenv('OPENAI_API_KEY')
except RuntimeError:
    pass
else:
    raise SystemExit('credential_guard_not_effective')
assert len(credential_reads) == 1
credential_reads.clear()

import socket
network_attempts = []
def deny_network(*_args, **_kwargs):
    network_attempts.append(True)
    raise RuntimeError('network_forbidden')
socket.getaddrinfo = deny_network
socket.create_connection = deny_network
socket.socket.connect = deny_network
socket.socket.connect_ex = deny_network
socket.socket.sendto = deny_network
socket.socket.send = deny_network
socket.socket.sendall = deny_network

import httpx
import openai
from dataclasses import replace
from queue import Empty
from threading import Event
from time import monotonic

from app.llm.control import StreamControl
from app.llm.generation import ResponsesGeneration
from app.llm.responses import ClientOptions, ResponseDecoder, build_payload, classify_error
from app.llm.sdk_offline import SdkOfflineClient
from app.models.llm_settings import LLMSettings
from app.s1.model import Request

DUMMY_KEY = 'synthetic-offline-not-a-real-credential'
PREVIEW = '合成途中😀'
CANONICAL = '合成完成😀\n二行目'
PERSONA = 'synthetic-character-instructions'
USER = 'synthetic-current-user'
HISTORY = (('synthetic-previous-user', 'synthetic-previous-assistant'),)


def captured_request(**settings):
    return Request('synthetic-generation', 'synthetic-conversation', 'synthetic-character',
                   'synthetic-name', PERSONA, USER, HISTORY, provider='openai-offline',
                   llm_settings=LLMSettings(model='offline-sdk-model', reasoning_effort='low', **settings))


def events():
    message = dict(id='msg_synthetic', type='message', role='assistant', status='completed',
                   content=[dict(type='output_text', text=CANONICAL, annotations=[])])
    response = dict(id='resp_synthetic', object='response', created_at=0, model='offline-sdk-model',
                    status='completed', error=None, incomplete_details=None, output=[message])
    return [
        dict(type='response.created', sequence_number=0, response=dict(response, output=[], status='in_progress')),
        dict(type='response.output_item.added', sequence_number=1, output_index=0,
             item=dict(message, status='in_progress', content=[])),
        dict(type='response.content_part.added', sequence_number=2, output_index=0, content_index=0,
             item_id='msg_synthetic', part=dict(type='output_text', text='', annotations=[])),
        dict(type='response.output_text.delta', sequence_number=3, output_index=0, content_index=0,
             item_id='msg_synthetic', delta=PREVIEW),
        dict(type='response.output_text.done', sequence_number=4, output_index=0, content_index=0,
             item_id='msg_synthetic', text=CANONICAL),
        dict(type='response.content_part.done', sequence_number=5, output_index=0, content_index=0,
             item_id='msg_synthetic', part=message['content'][0]),
        dict(type='response.output_item.done', sequence_number=6, output_index=0, item=message),
        dict(type='response.completed', sequence_number=7, response=response),
    ]


def sse_bytes():
    return ''.join('data: ' + json.dumps(e, ensure_ascii=False) + '\n\n' for e in events()).encode()


class Chunks(httpx.SyncByteStream):
    def __init__(self, data, *, fail_close=False):
        self.data = data
        self.closed = False
        self.close_calls = 0
        self.fail_close = fail_close
        self.read_chunks = 0
    def __iter__(self):
        for offset in range(0, len(self.data), 7):
            self.read_chunks += 1
            yield self.data[offset:offset + 7]
    def close(self):
        self.close_calls += 1
        if self.fail_close and self.close_calls == 1:
            raise RuntimeError('synthetic-inner-stream-close-failure')
        self.closed = True


class CloseTransport(httpx.MockTransport):
    def __init__(self, handler, *, fail_close=False):
        super().__init__(handler)
        self.fail_close = fail_close
        self.close_calls = 0
        self.closed = False
    def close(self):
        self.close_calls += 1
        if self.fail_close and self.close_calls == 1:
            raise RuntimeError('synthetic-inner-transport-close-failure')
        super().close()
        self.closed = True


def client_for(handler, *, control=None):
    client = SdkOfflineClient(ClientOptions(2.0), transport=httpx.MockTransport(handler))
    # The official seam must stay lazy until the owned producer calls create.
    assert client.http is None and client.sdk is None and client.transport is None
    client.bind_control(control or StreamControl(Event(), monotonic() + 20))
    return client


def assert_closed(client):
    assert client.sdk is None or client.sdk.is_closed()
    assert client.http is None or client.http.is_closed
    assert client.transport is None or client.transport.closed
    assert all(witness.closed for witness in client.transport.streams) if client.transport else True


def wait_for(predicate, timeout=8):
    deadline = monotonic() + timeout
    while not predicate():
        if monotonic() >= deadline:
            raise AssertionError('synthetic_progress_timeout')
        Event().wait(.005)


def published(worker):
    result = []
    while True:
        try:
            result.append(worker.events.get_nowait())
        except Empty:
            return result


def run_wire(*, preloaded=False):
    requests = []
    chunked = Chunks(sse_bytes())
    def handler(request):
        assert request.method == 'POST'
        assert str(request.url) == 'https://api.openai.com/v1/responses'
        assert request.headers.get('authorization') == 'Bearer ' + DUMMY_KEY
        assert request.headers.get('accept-encoding') == 'identity'
        requests.append(json.loads(request.read()))
        if preloaded:
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=sse_bytes())
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=chunked)
    request = captured_request()
    client = client_for(handler)
    decoded, typed = [], []
    stream = None
    try:
        stream = client.responses.create(**build_payload(request))
        decoder = ResponseDecoder()
        for event in stream:
            typed.append(not isinstance(event, dict) and hasattr(event, 'sequence_number'))
            value = decoder.feed(event)
            if value is not None:
                decoded.append(value)
        assert decoded == [('delta', PREVIEW), ('final', CANONICAL)]
    finally:
        if stream is not None:
            stream.close()
        client.close()
    assert len(requests) == 1 and all(typed) and len(typed) == 8
    body = requests[0]
    assert body['model'] == request.llm_settings.model and body['instructions'] == PERSONA
    assert body['input'] == [{'role': 'user', 'content': HISTORY[0][0]},
                             {'role': 'assistant', 'content': HISTORY[0][1]},
                             {'role': 'user', 'content': USER}]
    assert body['store'] is False and body['background'] is False and body['stream'] is True
    assert body['truncation'] == 'disabled' and body['tools'] == [] and body['tool_choice'] == 'none'
    assert body['parallel_tool_calls'] is False and body['reasoning'] == {'effort': 'low'}
    assert 'timeout' not in body
    assert preloaded or chunked.closed
    assert_closed(client)
    classified = []
    for status, expected in [(401, 'authentication'), (403, 'authentication'), (429, 'rate_limit'),
                             (500, 'server'), (503, 'server')]:
        calls = []
        def error_handler(request, status=status):
            calls.append(True)
            return httpx.Response(status, json={'error': {'message': 'synthetic-provider-body-canary',
                                                          'type': 'synthetic-provider-error'}})
        current = client_for(error_handler)
        try:
            try:
                current.responses.create(**build_payload(request))
            except Exception as error:
                code = classify_error(error)
            else:
                raise AssertionError('expected_typed_http_error')
            assert code == expected and len(calls) == 1
            classified.append(code)
        finally:
            current.close()
        assert_closed(current)
    for kind, expected in [('timeout', 'timeout'), ('connection', 'connection')]:
        calls = []
        def transport_error(request, kind=kind):
            calls.append(True)
            cls = httpx.ReadTimeout if kind == 'timeout' else httpx.ConnectError
            raise cls('synthetic-transport-error', request=request)
        current = client_for(transport_error)
        try:
            try:
                current.responses.create(**build_payload(request))
            except Exception as error:
                code = classify_error(error)
            else:
                raise AssertionError('expected_typed_transport_error')
            assert code == expected and len(calls) == 1
            classified.append(code)
        finally:
            current.close()
        assert_closed(current)
    return dict(request_serialization=True, typed_events=True, canonical_final=True,
                stream_closed=True, client_closed=True, no_retry=True, error_codes=classified)


def run_close_fault(kind):
    fail_stream = kind in ('close-stream', 'close-both')
    fail_transport = kind in ('close-transport', 'close-both')
    raw = Chunks(sse_bytes(), fail_close=fail_stream)
    sdk_streams, clients = [], []
    def handler(_request):
        response = httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=raw)
        return response
    lower_transport = CloseTransport(handler, fail_close=fail_transport)
    class CapturingClient(SdkOfflineClient):
        def create(self, **payload):
            stream = super().create(**payload)
            sdk_streams.append(stream)
            return stream
    def factory(options):
        client = CapturingClient(options, transport=lower_transport)
        clients.append(client)
        return client
    worker = ResponsesGeneration(captured_request(), client_factory=factory)
    try:
        wait_for(lambda: worker.cleanup_unconfirmed)
        assert not worker.physically_finished and worker._thread.is_alive()
        assert worker.cleanup_retry_supported
        client = clients[0]
        # These public flags are already True on the real installed wrappers,
        # while the exact lower resource has not returned from close.
        assert sdk_streams[0].stream.response.is_closed and client.sdk.is_closed()
        assert raw.close_calls == 1 and lower_transport.close_calls == 1
        if fail_stream:
            assert not raw.closed and not client.transport.streams[0].closed
        if fail_transport:
            assert not lower_transport.closed and not client.transport.closed
        results = published(worker)
        assert sum(event.kind == 'final' and event.text == CANONICAL for event in results) == 1
        assert not any(event.kind == 'failed' for event in results)
        worker.retry_cleanup()
        wait_for(lambda: worker.physically_finished)
        assert raw.closed and lower_transport.closed
        assert raw.close_calls == (2 if fail_stream else 1)
        assert lower_transport.close_calls == (2 if fail_transport else 1)
        assert_closed(client)
        assert not published(worker)  # Cleanup retry never reruns generation.
    finally:
        worker.stop()
        if not worker.physically_finished:
            worker.retry_cleanup()
            worker._thread.join(5)
    return dict(public_flags_were_insufficient=True, worker_blocked_before_retry=True,
                exact_lower_retry_returned=True, single_final=True, physical_return=True)


def run_raw_boundary(mode):
    from app.llm import control as control_module
    clients, requests = [], []
    entered, release = Event(), Event()
    clock = {'now': monotonic()}
    old_clock = control_module.monotonic
    if mode.endswith('deadline'):
        control_module.monotonic = lambda: clock['now']
    class RawStream(httpx.SyncByteStream):
        chunks = 0
        raw_bytes = 0
        close_calls = 0
        closed = False
        def __iter__(self):
            for number in range(1100):
                self.chunks += 1
                if mode.endswith('stop') and number == 0:
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError('synthetic_read_gate_timeout')
                if mode.endswith('deadline') and number == 3:
                    clock['now'] = clients[0].control.deadline + 1
                if mode == 'raw-total':
                    chunk = b':' + b'x' * 4093 + b'\n\n'
                elif mode == 'raw-frame':
                    chunk = b'data:' + b'x' * 4091
                elif mode.startswith('heartbeat'):
                    chunk = b': synthetic-heartbeat\n\n'
                else:
                    chunk = b'data:' if number == 0 else b' '
                self.raw_bytes += len(chunk)
                yield chunk
        def close(self):
            self.close_calls += 1
            self.closed = True
    raw = RawStream()
    def handler(_request):
        requests.append(True)
        response = httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=raw)
        return response
    lower_transport = CloseTransport(handler)
    def factory(options):
        client = SdkOfflineClient(options, transport=lower_transport)
        clients.append(client)
        return client
    worker = ResponsesGeneration(captured_request(), client_factory=factory)
    try:
        if mode.endswith('stop'):
            assert entered.wait(5)
            worker.stop()  # Must return while the actual raw read is still held.
            assert not worker.physically_finished
            release.set()
        wait_for(lambda: worker.physically_finished)
        result = published(worker)
        assert len(requests) == 1 and raw.raw_bytes > 0
        assert not any(event.kind in ('delta', 'final') for event in result)
        if mode.endswith('stop'):
            assert not any(event.kind == 'failed' for event in result)
            assert raw.chunks == 1
        else:
            expected = 'timeout' if mode.endswith('deadline') else 'stream_limit'
            assert [event.code for event in result if event.kind == 'failed'] == [expected]
            assert raw.chunks == (4 if mode.endswith('deadline') else 1025 if mode == 'raw-total' else 65)
        assert raw.closed and raw.close_calls == 1 and lower_transport.closed
        assert_closed(clients[0])
    finally:
        release.set()
        worker.stop()
        control_module.monotonic = old_clock
        if not worker.physically_finished:
            worker.retry_cleanup()
            worker._thread.join(5)
    return dict(no_semantic_yield_needed=True, raw_boundary_stopped_read=True,
                physical_return=True, exact_close=True, request_reached=True, raw_bytes_read=True)



def run_preloaded_boundary(mode):
    clients, calls = [], []
    data = ((b':' + b'x' * 4093 + b'\n\n') * 1025 if mode == 'preloaded-total'
            else b'data:' + b'x' * (262144 - 4))
    def handler(request):
        calls.append(True)
        assert request.headers.get('accept-encoding') == 'identity'
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=data)
    lower_transport = CloseTransport(handler)
    def factory(options):
        client = SdkOfflineClient(options, transport=lower_transport)
        clients.append(client)
        return client
    worker = ResponsesGeneration(captured_request(), client_factory=factory)
    try:
        wait_for(lambda: worker.physically_finished)
        result = published(worker)
        assert len(calls) == 1
        assert [event.code for event in result if event.kind == 'failed'] == ['stream_limit']
        assert not any(event.kind in ('delta', 'final') for event in result)
        witness = clients[0].transport.streams[0]
        assert witness.total == len(data) and witness.closed and witness.attempted
        assert lower_transport.closed
        assert_closed(clients[0])
    finally:
        worker.stop()
        if not worker.physically_finished:
            worker.retry_cleanup()
            worker._thread.join(5)
    return dict(no_semantic_yield_needed=True, raw_boundary_stopped_read=True,
                physical_return=True, exact_close=True, request_reached=True, raw_bytes_read=True)


def run_compressed_rejection(mode):
    import gzip
    clients, calls = [], []
    expanded = b'data:' + b'x' * 300000 + b'\n\n'
    compressed = gzip.compress(expanded, mtime=0)
    assert len(compressed) < 1024
    raw = Chunks(compressed)
    def handler(request):
        calls.append(True)
        assert request.headers.get('accept-encoding') == 'identity'
        headers = {'content-type': 'text/event-stream', 'content-encoding': 'gzip'}
        if mode == 'gzip-preloaded':
            return httpx.Response(200, headers=headers, content=compressed)
        return httpx.Response(200, headers=headers, stream=raw)
    lower_transport = CloseTransport(handler)
    def factory(options):
        client = SdkOfflineClient(options, transport=lower_transport)
        clients.append(client)
        return client
    worker = ResponsesGeneration(captured_request(), client_factory=factory)
    try:
        wait_for(lambda: worker.physically_finished)
        result = published(worker)
        assert len(calls) == 1
        assert len([event for event in result if event.kind == 'failed']) == 1
        assert not any(event.kind in ('delta', 'final') for event in result)
        witness = clients[0].transport.streams[0]
        assert witness.closed and witness.attempted and not witness.assigned
        assert witness.total == 0 and lower_transport.closed
        if mode == 'gzip-stream':
            assert raw.closed and raw.close_calls == 1 and raw.read_chunks == 0
        assert_closed(clients[0])
    finally:
        worker.stop()
        if not worker.physically_finished:
            worker.retry_cleanup()
            worker._thread.join(5)
    return dict(compression_rejected=True, compressed_body_closed=True,
                no_semantic_output=True, physical_return=True)


def run(mode):
    if mode.startswith('wire'):
        result = run_wire(preloaded=mode == 'wire-preloaded')
    elif mode.startswith('close-'):
        result = run_close_fault(mode)
    elif mode.startswith('preloaded-'):
        result = run_preloaded_boundary(mode)
    elif mode.startswith('gzip-'):
        result = run_compressed_rejection(mode)
    else:
        result = run_raw_boundary(mode)
    assert not network_attempts and not credential_reads
    return dict(result, sdk_version=openai.__version__, network_attempts=len(network_attempts),
                credential_env_reads=len(credential_reads))


if __name__ == '__main__':
    try:
        print(json.dumps(run(sys.argv[2] if len(sys.argv) > 2 else 'wire'), sort_keys=True))
    except BaseException as error:
        trace = error.__traceback__
        location = None
        while trace is not None:
            if trace.tb_frame.f_code.co_filename == __file__:
                location = trace.tb_lineno
            trace = trace.tb_next
        print(json.dumps({'probe_failed': True, 'error_type': type(error).__name__, 'at_line': location}), flush=True)
        raise SystemExit(2) from None
