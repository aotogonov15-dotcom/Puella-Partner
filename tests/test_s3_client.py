"""S3 explicit credential, framing, policy and privacy boundaries."""
from dataclasses import replace
import json
import logging
from threading import Thread

import pytest

from app.llm.credentials import MemoryCredential
from app.llm.http_client import HttpResponsesClient, live_http_client_factory, _body
from app.llm.log_privacy import PrivateTransportLogs
from app.llm.responses import ClientOptions, LLMFailure, build_payload
from app.llm.structured_reply import text_format
from app.llm.sse import iter_events
from app.models.llm_settings import LLMSettings
from app.s1.model import Request


def payload():
    request = Request("synth-gen", "synth-conv", "synth-character", "name", "synthetic-persona",
                      "synthetic-user", (), provider="openai-http-offline",
                      llm_settings=LLMSettings(model="offline-model"))
    return build_payload(request)


@pytest.mark.parametrize("ending", [b"\n", b"\r", b"\r\n"])
@pytest.mark.parametrize("step", [1, 2, 7, 10000])
def test_sse_utf8_bom_multiline_json_comments_id_retry_and_split_delimiters(ending, step):
    event = {"type": "response.created", "sequence_number": 0, "response": {"id": "合成🙂"}}
    text = json.dumps(event, ensure_ascii=False)
    first, second = text.split(',', 1)
    wire = b"\xef\xbb\xbf: synthetic heartbeat" + ending + ending
    wire += ending.join([b"id: never-replayed", b"retry: 1", b"event: response.created",
                         b"data: " + first.encode() + b",", b"data: " + second.encode(), b"", b""])
    chunks = [wire[i:i + step] for i in range(0, len(wire), step)]
    assert list(iter_events(chunks)) == [event]


@pytest.mark.parametrize("wire", [
    b'data: {"type":"a","type":"b"}\n\n',
    b'event: a\ndata: {"type":"b"}\n\n',
    b'data: [1,2]\n\n', b'data: null\n\n',
    b'data: {"number":NaN}\n\n', b'data: {"number":Infinity}\n\n',
    b'data: synthetic-not-json\n\n', b'data: \xff\n\n',
])
def test_invalid_sse_is_generic_and_does_not_echo_body(wire):
    with pytest.raises(LLMFailure) as error:
        list(iter_events([wire]))
    assert str(error.value) == "invalid_response"
    assert "synthetic" not in repr(error.value)


@pytest.mark.parametrize("wire", [b"data: {}", b"data: {}\n", b": pending comment"])
def test_partial_frame_at_eof_cannot_become_completed(wire):
    with pytest.raises(LLMFailure, match="stream_ended"):
        list(iter_events([wire]))


def test_frame_bound_includes_ignored_comments_and_done_is_only_eof():
    with pytest.raises(LLMFailure, match="stream_limit"):
        list(iter_events([b":" + b"x" * 33], max_frame_bytes=32))
    assert list(iter_events([b": heartbeat\n\ndata: [DONE]\n\n"])) == []


@pytest.mark.parametrize("value", ["", "token with space", "token\nline", "token\rline", "token\x00", "あ", "x" * 1025, None, 12])
def test_credential_validation_never_echoes_value(value):
    with pytest.raises(LLMFailure) as error:
        MemoryCredential(value)
    assert str(error.value) == "authentication"


def test_explicit_credential_is_redacted_memory_only_and_clearable():
    credential = MemoryCredential("synthetic-private-credential")
    assert "synthetic-private" not in repr(credential) + str(credential)
    assert credential.authorization_header() == "Bearer synthetic-private-credential"
    assert not hasattr(credential, "__dict__")
    credential.clear()
    with pytest.raises(LLMFailure, match="authentication"):
        credential.authorization_header()


@pytest.mark.parametrize("changes", [
    {"base_url": "http://api.openai.com/v1"}, {"base_url": "https://synthetic.invalid/v1"},
    {"max_retries": 1}, {"max_retries": False}, {"trust_env": True},
    {"follow_redirects": True}, {"timeout_seconds": float("nan")},
    {"timeout_seconds": float("inf")}, {"timeout_seconds": 0},
])
def test_invalid_http_options_fail_before_any_factory_or_secret(changes):
    def forbidden(*args):
        raise AssertionError("must not allocate or obtain credentials")
    with pytest.raises(LLMFailure, match="not_authorized"):
        HttpResponsesClient(replace(ClientOptions(30), **changes),
                            credential_source=forbidden, transport_factory=forbidden)


def test_live_factory_is_closed_before_credential_lookup(monkeypatch):
    import os
    def forbidden(*args, **kwargs):
        raise AssertionError("credential acquisition is forbidden")
    monkeypatch.setattr(os._Environ, "get", forbidden)
    monkeypatch.setattr(os._Environ, "__getitem__", forbidden)
    with pytest.raises(LLMFailure, match="not_authorized"):
        live_http_client_factory(ClientOptions(30), credential_source=forbidden)


@pytest.mark.parametrize("changes", [
    {"extra_headers": {"Authorization": "synthetic-private"}}, {"base_url": "synthetic"},
    {"store": True}, {"stream": False}, {"background": True}, {"tools": [{}]},
    {"parallel_tool_calls": True}, {"timeout": 600},
])
def test_http_payload_cannot_override_transport_or_storage_policy(changes):
    request = payload()
    request.update(changes)
    with pytest.raises(LLMFailure, match="input_limit"):
        _body(request, 30)


def test_timeout_is_transport_only_and_body_retains_explicit_policy():
    decoded = json.loads(_body(payload(), 30))
    assert "timeout" not in decoded
    assert decoded["model"] == "offline-model" and decoded["store"] is False
    assert decoded["input"] == [{"role": "user", "content": "synthetic-user"}]


def test_fixed_structured_schema_cannot_be_enabled_implicitly_or_replaced():
    plain = payload()
    fixed = dict(plain, text=text_format())
    assert json.loads(_body(fixed, 30, structured_reply=True))["text"] == text_format()
    with pytest.raises(LLMFailure, match="input_limit"):
        _body(fixed, 30)
    with pytest.raises(LLMFailure, match="input_limit"):
        _body(plain, 30, structured_reply=True)
    for replacement in ({"format": {"type": "json_object"}}, {**text_format(), "verbosity": "high"},
                        {"format": {**text_format()["format"], "strict": 1}}):
        with pytest.raises(LLMFailure, match="input_limit"):
            _body(dict(plain, text=replacement), 30, structured_reply=True)


def test_debug_suppression_is_thread_scoped_and_restores_filters(caplog):
    logger = logging.getLogger("httpcore.http11")
    previous = tuple(logger.filters)
    with caplog.at_level(logging.DEBUG):
        privacy = PrivateTransportLogs()
        privacy.start()
        try:
            logger.debug("synthetic-private-credential-and-body")
            logging.getLogger("synthetic-app").info("unrelated-same-thread")
            thread = Thread(target=lambda: logger.debug("unrelated-other-thread"))
            thread.start()
            thread.join()
        finally:
            privacy.close()
        logger.debug("restored-after-cleanup")
    assert "synthetic-private" not in caplog.text
    assert "unrelated-same-thread" in caplog.text and "unrelated-other-thread" in caplog.text
    assert "restored-after-cleanup" in caplog.text and tuple(logger.filters) == previous
