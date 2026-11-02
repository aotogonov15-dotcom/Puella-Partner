"""S2 pure request/semantic decoder and SDK MockTransport contract tests."""
from dataclasses import FrozenInstanceError, replace
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.llm import responses as wire
from app.llm.responses import (ClientOptions, LLMFailure, ResponseDecoder, build_payload,
                               classify_error, live_client_factory, prepare_request)
from app.models.llm_settings import LLMSettings
from app.s1.model import MAX_TEXT_BYTES, Request


def request(*, persona='synthetic-persona', user='synthetic-current-user', history=(), settings=None):
    return Request('synthetic-generation', 'synthetic-conversation', 'synthetic-character', 'synthetic-name',
                   persona, user, history, provider='openai-offline',
                   llm_settings=settings or LLMSettings(model='offline-model'))


def created():
    return dict(type='response.created', sequence_number=0,
                response=dict(id='resp_synthetic', status='in_progress'))


def message(text='synthetic-canonical-final', *, item_id='msg_synthetic'):
    return dict(id=item_id, type='message', role='assistant', status='completed',
                content=[dict(type='output_text', text=text, annotations=[])])


def delta(text='synthetic-preview', *, sequence=1, output=0, content=0, item_id='msg_synthetic'):
    return dict(type='response.output_text.delta', sequence_number=sequence,
                item_id=item_id, output_index=output, content_index=content, delta=text)


def completed(text='synthetic-canonical-final', *, sequence=2, output=None):
    return dict(type='response.completed', sequence_number=sequence,
                response=dict(id='resp_synthetic', status='completed', error=None,
                              incomplete_details=None, output=[message(text)] if output is None else output))


def expect_failure(events, code='invalid_response', *, maximum=MAX_TEXT_BYTES):
    decoder = ResponseDecoder(maximum)
    with pytest.raises(LLMFailure) as error:
        for event in events:
            decoder.feed(event)
    assert error.value.code == code
    assert str(error.value) == code


def test_request_preserves_character_instructions_and_order_without_legacy_state():
    from app.s2.composition import synthetic_profiles
    profile = next(iter(synthetic_profiles().values()))
    instructions = profile.build_instructions()
    captured = request(persona=instructions, history=(('old-user', 'old-assistant'), ('new-user', 'new-assistant')))
    payload = build_payload(captured)
    assert payload['instructions'] == instructions
    assert payload['input'] == [{'role': 'user', 'content': 'old-user'},
                                {'role': 'assistant', 'content': 'old-assistant'},
                                {'role': 'user', 'content': 'new-user'},
                                {'role': 'assistant', 'content': 'new-assistant'},
                                {'role': 'user', 'content': captured.user}]
    assert not any(key in payload for key in ('previous_response_id', 'conversation', 'metadata'))


def test_settings_and_request_snapshot_are_immutable():
    settings = LLMSettings(model='offline-original', reasoning_effort='low')
    captured = request(settings=settings)
    with pytest.raises(FrozenInstanceError):
        settings.model = 'changed'
    with pytest.raises(FrozenInstanceError):
        captured.user = 'changed'
    later = replace(settings, model='offline-later', max_output_tokens=8192)
    assert later != settings
    assert build_payload(captured)['model'] == 'offline-original'
    assert captured.llm_settings.max_output_tokens == 4096


@pytest.mark.parametrize('field,maximum', [('persona', 262144), ('user', 32768)])
def test_exact_long_input_byte_limits_are_preserved(field, maximum):
    value = 'あ' * (maximum // 3) + 'x' * (maximum % 3)
    original = request(**{field: value})
    assert len(getattr(prepare_request(original), field).encode()) == maximum
    assert build_payload(original)['instructions' if field == 'persona' else 'input']
    with pytest.raises(LLMFailure) as error:
        prepare_request(replace(original, **{field: value + 'x'}))
    assert error.value.code == 'input_limit'


def test_history_selection_discards_oldest_before_initial_snapshot_is_saved():
    history = tuple((str(i) * 200, chr(65 + i) * 200) for i in range(3))
    captured = request(persona='p' * 300, user='u' * 200, history=history,
                       settings=LLMSettings(model='offline-model', max_input_bytes=1300))
    selected = prepare_request(captured)
    assert selected.history == history[1:]
    assert captured.history == history
    with pytest.raises(LLMFailure) as error:
        build_payload(captured)
    assert error.value.code == 'input_limit'
    assert len(build_payload(selected)['input']) == 5


@pytest.mark.parametrize('history', [tuple(('u', 'a') for _ in range(9)), [('u', 'a')],
                                     (['u', 'a'],), (('u',),), (('u', ''),),
                                     (('u', 'a' * 32769),)])
def test_invalid_or_excess_history_is_not_silently_adopted(history):
    with pytest.raises(LLMFailure) as error:
        prepare_request(request(history=history))
    assert error.value.code == 'input_limit'


def test_eight_history_pairs_and_explicit_wire_controls():
    settings = LLMSettings(model='offline-model', max_output_tokens=1000, reasoning_effort='medium')
    captured = request(history=tuple(('u', 'a') for _ in range(8)), settings=settings)
    payload = build_payload(captured)
    assert len(payload['input']) == 17
    assert payload['stream'] is True and payload['store'] is False and payload['background'] is False
    assert payload['truncation'] == 'disabled' and payload['max_output_tokens'] == 1000
    assert payload['tools'] == [] and payload['tool_choice'] == 'none'
    assert payload['parallel_tool_calls'] is False and payload['reasoning'] == {'effort': 'medium'}
    options = ClientOptions(settings.read_timeout_seconds)
    assert options.max_retries == 0 and options.trust_env is False and options.follow_redirects is False


@pytest.mark.parametrize('updates', [dict(model=''), dict(model='bad model'), dict(max_output_tokens=True),
                                    dict(max_output_tokens=0), dict(max_output_tokens=32769),
                                    dict(max_input_bytes=1023), dict(max_input_bytes=True),
                                    dict(read_timeout_seconds=float('nan')),
                                    dict(read_timeout_seconds=float('inf')),
                                    dict(total_timeout_seconds=0),
                                    dict(read_timeout_seconds=5, total_timeout_seconds=4),
                                    dict(reasoning_effort='unknown')])
def test_invalid_settings_are_rejected_before_request_construction(updates):
    settings = replace(LLMSettings(model='offline-model'), **updates)
    with pytest.raises(LLMFailure) as error:
        prepare_request(request(settings=settings))
    assert error.value.code == 'input_limit'


@pytest.mark.parametrize('field,value', [('persona', ''), ('user', ''), ('user', 'a\x00b'),
                                        ('persona', 'a\x00b'), ('user', '\ud800'),
                                        ('persona', '\ud800')])
def test_invalid_input_text_never_becomes_wire_payload(field, value):
    with pytest.raises(LLMFailure) as error:
        build_payload(request(**{field: value}))
    assert error.value.code == 'input_limit'


def test_canonical_final_replaces_provisional_deltas_and_duplicate_final_is_inert():
    decoder = ResponseDecoder()
    assert decoder.feed(created()) is None
    assert decoder.feed(delta()) == ('delta', 'synthetic-preview')
    assert decoder.feed(completed()) == ('final', 'synthetic-canonical-final')
    assert decoder.feed(completed(sequence=3)) is None
    assert decoder.completed


@pytest.mark.parametrize('kind,code', [('response.incomplete', 'incomplete'), ('response.failed', 'provider')])
def test_noncompleted_terminal_never_saves_partial_text(kind, code):
    event = dict(type=kind, sequence_number=2, response=dict(id='resp_synthetic'))
    expect_failure([created(), delta(), event], code)


@pytest.mark.parametrize('change,code', [('status', 'incomplete'), ('error', 'incomplete'),
                                       ('incomplete_details', 'incomplete')])
def test_completed_event_requires_affirmative_completion(change, code):
    event = completed()
    event['response'][change] = 'in_progress' if change == 'status' else {'code': 'synthetic-error'}
    expect_failure([created(), delta(), event], code)


@pytest.mark.parametrize('shape', ['delta', 'done', 'final'])
def test_refusal_is_not_a_completed_text_reply(shape):
    if shape == 'final':
        item = message()
        item['content'] = [dict(type='refusal', refusal='synthetic-refusal')]
        event = completed(output=[item])
    else:
        event = dict(type='response.refusal.' + shape, sequence_number=1,
                     output_index=0, content_index=0, item_id='msg_synthetic',
                     **{shape if shape == 'delta' else 'refusal': 'synthetic-refusal'})
    expect_failure([created(), event], 'refused')


@pytest.mark.parametrize('text', ['', '\ud800', 'a\x00b'])
def test_empty_invalid_utf8_or_nul_final_is_rejected(text):
    expect_failure([created(), completed(text)], 'invalid_response')


@pytest.mark.parametrize('text', ['\ud800', 'a\x00b'])
def test_invalid_utf8_or_nul_delta_is_rejected(text):
    expect_failure([created(), delta(text)], 'invalid_response')


@pytest.mark.parametrize('kind', ['response.in_progress', 'response.failed', 'response.incomplete', 'response.completed'])
def test_foreign_response_id_is_rejected(kind):
    event = completed()
    event['type'] = kind
    event['response']['id'] = 'resp_foreign'
    expect_failure([created(), event])


def test_duplicate_response_created_is_rejected():
    event = created()
    event['sequence_number'] = 1
    expect_failure([created(), event])


@pytest.mark.parametrize('shape', ['delta', 'done', 'final'])
def test_foreign_output_item_is_rejected(shape):
    added = dict(type='response.output_item.added', sequence_number=1, output_index=0,
                 item=message(item_id='msg_original'))
    if shape == 'final':
        event = completed(sequence=2)
    else:
        event = delta(sequence=2)
        if shape == 'done':
            event['type'] = 'response.output_item.done'
            event['item'] = message()
    expect_failure([created(), added, event])


@pytest.mark.parametrize('name,value', [('output_index', -1), ('output_index', True), ('output_index', 64),
                                       ('content_index', -1), ('content_index', True), ('content_index', 64)])
def test_invalid_output_or_content_index_is_rejected(name, value):
    event = delta()
    event[name] = value
    expect_failure([created(), event])


def test_final_must_contain_the_observed_content_index():
    expect_failure([created(), delta(content=1), completed()])


@pytest.mark.parametrize('sequence', [0, -1, True, 0.5, '1', None])
def test_duplicate_or_invalid_sequence_is_rejected(sequence):
    event = delta()
    event['sequence_number'] = sequence
    expect_failure([created(), event])


def test_decreasing_sequence_is_rejected():
    expect_failure([created(), delta(sequence=5), delta(sequence=4)])


def test_delta_before_response_created_is_rejected():
    expect_failure([delta()])


def test_event_budget_stops_even_metadata_only_stream(monkeypatch):
    monkeypatch.setattr(wire, 'MAX_STREAM_EVENTS', 4)
    events = [created()] + [dict(type='response.synthetic_metadata', sequence_number=i) for i in range(1, 5)]
    expect_failure(events, 'stream_limit')


@pytest.mark.parametrize('shape', ['delta', 'final', 'aggregate'])
def test_output_limit_is_utf8_bytes_for_delta_final_and_multiple_parts(shape):
    if shape == 'delta':
        expect_failure([created(), delta('😀😀'), delta('x', sequence=2)], 'output_limit', maximum=8)
    elif shape == 'final':
        expect_failure([created(), completed('あああ')], 'output_limit', maximum=8)
    else:
        item = message('abcde')
        item['content'].append(dict(type='output_text', text='fghi', annotations=[]))
        expect_failure([created(), completed(output=[item])], 'output_limit', maximum=8)


@pytest.mark.parametrize('change', ['role', 'status', 'type', 'content_type', 'missing_content', 'too_many_items'])
def test_invalid_final_output_structure_is_rejected(change):
    item = message()
    output = [item]
    if change == 'content_type':
        item['content'] = [dict(type='synthetic_unknown', text='synthetic')]
    elif change == 'missing_content':
        del item['content']
    elif change == 'too_many_items':
        output = [message(item_id='msg_' + str(i)) for i in range(65)]
    else:
        item[change] = {'role': 'user', 'status': 'in_progress', 'type': 'function_call'}[change]
    expect_failure([created(), completed(output=output)])


def test_reasoning_item_is_not_saved_as_dialogue():
    decoder = ResponseDecoder()
    decoder.feed(created())
    output = [dict(id='reasoning_synthetic', type='reasoning', summary=[]), message('synthetic-answer')]
    assert decoder.feed(completed(output=output)) == ('final', 'synthetic-answer')


@pytest.mark.parametrize('status,code', [(401, 'authentication'), (403, 'authentication'),
                                        (429, 'rate_limit'), (500, 'server'), (503, 'server'),
                                        (400, 'provider')])
def test_http_error_classification_never_uses_provider_body(status, code):
    class SyntheticError(Exception):
        status_code = status
    error = SyntheticError('synthetic-body-canary')
    assert classify_error(error) == code
    assert str(LLMFailure(classify_error(error))) == code


@pytest.mark.parametrize('name,code', [('APITimeoutError', 'timeout'), ('ReadTimeout', 'timeout'),
                                      ('ConnectTimeout', 'timeout'), ('TimeoutError', 'timeout'),
                                      ('APIConnectionError', 'connection'), ('ConnectError', 'connection'),
                                      ('ReadError', 'connection'), ('ConnectionError', 'connection')])
def test_known_transport_error_classification(name, code):
    error = type(name, (Exception,), {})('synthetic-error')
    assert classify_error(error) == code


def test_live_factory_stays_closed_without_reading_any_environment(monkeypatch):
    def denied(*_args, **_kwargs):
        raise AssertionError('environment_access_forbidden')
    with monkeypatch.context() as guard:
        guard.setattr(os, 'getenv', denied)
        guard.setattr(os.environ, 'get', denied)
        with pytest.raises(LLMFailure) as error:
            live_client_factory(ClientOptions(1.0))
        assert error.value.code == 'not_authorized'


@pytest.mark.parametrize('preloaded', [False, True])
def test_real_sdk_serializes_and_decodes_only_through_guarded_mock_transport(tmp_path, preloaded):
    # No copy/enumeration of the host environment: all child values are explicit
    # synthetic non-credential process settings.
    environment = {'SYSTEMROOT': r'C:\Windows', 'WINDIR': r'C:\Windows',
                   'TEMP': str(tmp_path), 'TMP': str(tmp_path), 'QT_QPA_PLATFORM': 'offscreen'}
    child = subprocess.run([sys.executable, '-B', str(Path(__file__).with_name('s2_sdk_probe.py')), str(tmp_path),
                            'wire-preloaded' if preloaded else 'wire'],
                           cwd=Path(__file__).resolve().parents[1], env=environment,
                           capture_output=True, text=True, timeout=25)
    assert child.returncode == 0, 'guarded_sdk_probe_failed'
    result = json.loads(child.stdout)
    assert result['sdk_version'] == '2.52.0'
    assert all(result[key] for key in ('request_serialization', 'typed_events', 'canonical_final',
                                       'stream_closed', 'client_closed', 'no_retry'))
    assert result['network_attempts'] == result['credential_env_reads'] == 0
    assert result['error_codes'] == ['authentication', 'authentication', 'rate_limit', 'server', 'server',
                                     'timeout', 'connection']


@pytest.mark.parametrize('mode', ['close-stream', 'close-transport', 'close-both',
                                  'heartbeat-stop', 'partial-stop', 'heartbeat-deadline',
                                  'partial-deadline', 'raw-total', 'raw-frame',
                                  'preloaded-total', 'preloaded-frame', 'gzip-stream', 'gzip-preloaded'])
def test_real_sdk_close_witness_and_presemantic_stream_guards(tmp_path, mode):
    environment = {'SYSTEMROOT': r'C:\Windows', 'WINDIR': r'C:\Windows',
                   'TEMP': str(tmp_path), 'TMP': str(tmp_path), 'QT_QPA_PLATFORM': 'offscreen'}
    child = subprocess.run([sys.executable, '-B', str(Path(__file__).with_name('s2_sdk_probe.py')),
                            str(tmp_path), mode], cwd=Path(__file__).resolve().parents[1], env=environment,
                           capture_output=True, text=True, timeout=25)
    assert child.returncode == 0, 'guarded_sdk_regression_failed:' + mode
    result = json.loads(child.stdout)
    assert result['sdk_version'] == '2.52.0'
    assert result['network_attempts'] == result['credential_env_reads'] == 0
    assert result['physical_return']
    if mode.startswith('close-'):
        assert all(result[key] for key in ('public_flags_were_insufficient', 'worker_blocked_before_retry',
                                           'exact_lower_retry_returned', 'single_final'))
    elif mode.startswith('gzip-'):
        assert all(result[key] for key in ('compression_rejected', 'compressed_body_closed', 'no_semantic_output'))
    else:
        assert all(result[key] for key in ('no_semantic_yield_needed', 'raw_boundary_stopped_read', 'exact_close',
                                           'request_reached', 'raw_bytes_read'))


@pytest.mark.parametrize('kind', ['response.content_part.added', 'response.content_part.done'])
@pytest.mark.parametrize('fault', ['foreign_item', 'bad_output', 'bad_content', 'missing_final_part',
                                  'unknown_part', 'invalid_utf8', 'nul', 'refusal'])
def test_content_part_events_validate_identity_indices_and_text(kind, fault):
    event = dict(type=kind, sequence_number=2, output_index=0, content_index=0,
                 item_id='msg_synthetic', part=dict(type='output_text', text=''))
    expected = 'invalid_response'
    if fault == 'foreign_item':
        event['item_id'] = 'msg_foreign'
    elif fault == 'bad_output':
        event['output_index'] = True
    elif fault == 'bad_content':
        event['content_index'] = 64
    elif fault == 'missing_final_part':
        event['content_index'] = 1
    elif fault == 'unknown_part':
        event['part']['type'] = 'unknown_content'
    elif fault == 'invalid_utf8':
        event['part']['text'] = '\ud800'
    elif fault == 'nul':
        event['part']['text'] = 'a\x00b'
    else:
        event['part'] = dict(type='refusal', refusal='synthetic-refusal')
        expected = 'refused'
    added = dict(type='response.output_item.added', sequence_number=1, output_index=0,
                 item=message())
    expect_failure([created(), added, event, completed(sequence=3)], expected)


def test_duplicate_final_item_ids_are_invalid():
    expect_failure([created(), completed(output=[message(), message()])])
