"""Bounded, pure correlation of future loader records with a retained ledger.

No Windows observation is implemented here. Matching serialized claims is not
provenance, a live HANDLE lease, pre-load enforcement or ABI evidence. Even a
consistent complete synthetic record remains UNKNOWN and cannot start TTS.
"""
from dataclasses import dataclass
import json
from pathlib import Path
import re

from app.smoke.tts_runtime_dependencies import _name, _require, dependency_name
from app.smoke.tts_source_pin import lexical_path

MAX_RECORD = 8 * 1024 * 1024
MAX_EVENTS = 10000
BINDING = {'scope', 'role', 'session', 'pid', 'process_created', 'generation', 'creator', 'owner', 'pin_sha256'}


def _keys(value, fields):
    _require(type(value) is dict and set(value) == set(fields), 'loader evidence fields mismatch')


def _number(value, *, positive=False):
    _require(type(value) is int and (0 < value if positive else 0 <= value) and value < 2**64,
             'loader evidence integer refused')
    return value


def _text(value):
    _require(type(value) is str and 0 < len(value) <= 512 and value.isprintable(), 'loader evidence token refused')
    return value


def _digest(value):
    _require(type(value) is str and re.fullmatch('[0-9a-f]{64}', value), 'loader evidence digest refused')
    return value


def _snapshot(value):
    # stage_b_dependencies._snapshot: volume, FILE_ID_128 hex, size, written ns, links.
    _require(type(value) in (list, tuple) and len(value) == 5, 'loader file snapshot required')
    volume, identifier, size, written, links = value
    _number(volume, positive=True)
    _require(type(identifier) is str and re.fullmatch('[0-9a-f]{32}', identifier)
             and int(identifier, 16) != 0, 'loader file identity refused')
    _number(size); _number(written); _number(links, positive=True)
    return tuple(value)


@dataclass(frozen=True)
class LoaderCorrelation:
    mapped: int
    resolved: int
    unmapped: int
    missing_pe: tuple
    unknown: tuple


def correlate(ledger, held, raw, *, binding):
    """Compare claims to independent current-scope inputs; no I/O or ownership.

    raw must be bounded canonical JSON bytes. Caller supplies binding and held
    snapshots independently of raw, while the same creator retains the files.
    A future observer must establish that provenance; this function cannot.
    Contradictions/undeclared inputs raise. Missing coverage remains UNKNOWN.
    """
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_RECORD, 'loader record size refused')
    data = json.loads(raw)
    _require(json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode() == raw,
             'canonical loader evidence required')
    _keys(data, {'version', 'binding', 'ledger_sha256', 'window', 'events'})
    _require(data['version'] == 'puella-loader-observations-v1', 'loader evidence version refused')
    _keys(binding, BINDING); _keys(data['binding'], BINDING)
    _require(ledger.scope in {'parent', 'worker'} and binding['scope'] == ledger.scope and binding['role'] in
             ({'bootstrap', 'recipe', 'coordinator'} if ledger.scope == 'parent' else {'worker'}),
             'loader role/scope mismatch')
    for key in ('pid', 'process_created', 'generation', 'creator'):
        _number(binding[key], positive=True)
    for key in ('session', 'owner'):
        _text(binding[key])
    _digest(binding['pin_sha256'])
    _require(data['binding'] == binding and all(type(data['binding'][k]) is type(binding[k]) for k in binding),
             'loader binding mismatch')
    pins = {path: (size, digest) for path, size, digest in ledger.pins}
    _require(_digest(data['ledger_sha256']) == pins[ledger.ledger_path][1], 'loader ledger pin mismatch')
    _require(type(held) is dict and set(held) == set(ledger.native), 'independent retained native snapshots required')
    snapshots = {path: _snapshot(value) for path, value in held.items()}
    _require(all(snapshots[p][2] == pins[p][0] for p in snapshots), 'retained size/pin mismatch')
    window = data['window']
    _keys(window, {'start_ns', 'end_ns', 'start', 'end', 'lost'})
    start, end = _number(window['start_ns']), _number(window['end_ns'])
    _require(start < end, 'loader observation window refused')
    _require(window['start'] in {'process-create', 'late-attach'} and
             window['end'] in {'process-exit', 'ready', 'stopped'}, 'loader window boundary refused')
    _number(window['lost'])
    unknown = set(ledger.unknown) | {'observer-provenance', 'windows-loader-context', 'runtime-abi'}
    if window['start'] != 'process-create' or window['end'] != 'process-exit' or window['lost']:
        unknown.add('incomplete-observation-window')
    events = data['events']
    _require(type(events) is list and len(events) <= MAX_EVENTS, 'loader event bound refused')
    live, live_paths, seen_instances, mapped_paths = {}, set(), set(), set()
    requests, completed, seen_edges = {}, set(), set()
    bindings = dict(ledger.bindings)
    pe_edges = {(p, kind, name) for p, facts in ledger.pe for kind, name in facts.edges}
    mapped = resolved = unmapped = 0
    last_time = start
    for seq, event in enumerate(events, 1):
        _require(type(event) is dict and event.get('seq') == seq and type(event.get('seq')) is int,
                 'loader event sequence mismatch')
        when = _number(event.get('at_ns'))
        _require(last_time <= when <= end, 'loader event time mismatch')
        last_time = when
        kind = event.get('kind')
        if kind == 'map':
            _keys(event, {'seq', 'at_ns', 'kind', 'instance', 'path', 'snapshot', 'sha256', 'origin', 'os_name'})
            instance, path = _text(event['instance']), lexical_path(event['path'])
            _require(instance not in seen_instances and path not in live_paths,
                     'duplicate loader module instance/path')
            _require(event['origin'] in {'image-event-handle', 'snapshot', 'reopened-path'}, 'loader identity origin refused')
            facts = _snapshot(event['snapshot'])
            _digest(event['sha256'])
            os_name = None
            if path in ledger.native:
                _require(event['os_name'] is None and facts == snapshots[path] and
                         event['sha256'] == pins[path][1], 'mapped image/retained pin identity mismatch')
            else:
                os_name = _name(event['os_name'])
                _require(os_name in ledger.os_names, 'undeclared mapped image')
                unknown.add('OS-image-selection')  # Name/placement/hash is NOT OS trust.
            if event['origin'] != 'image-event-handle':
                unknown.add('mapped-file-identity-unproved')
            live[instance] = (path, os_name, seq)
            live_paths.add(path)
            mapped_paths.add(path)
            seen_instances.add(instance); mapped += 1
        elif kind == 'request':
            _keys(event, {'seq', 'at_ns', 'kind', 'request', 'source', 'target', 'edge', 'flags', 'directories'})
            request, source = _text(event['request']), event['source']
            _require(request not in requests and source in live and event['edge'] in
                     {'import', 'delay', 'forwarder', 'dynamic', 'extension'}, 'loader request/source refused')
            _number(event['flags'])
            _require(event['flags'] <= 0xffffffff, 'loader flags refused')
            directories = event['directories']
            _require(type(directories) is list and len(directories) <= 128, 'loader search list refused')
            paths = [lexical_path(p) for p in directories]
            _require(len(set(paths)) == len(paths) and all(('dll', p) in ledger.searches for p in paths),
                     'undeclared loader search directory')
            target = event['target']
            _text(target)
            if Path(target).is_absolute():
                selected = lexical_path(target)
                _require(selected in ledger.native, 'undeclared absolute image request')
                name = selected.name.lower()
            else:
                name = dependency_name(target, ledger.name_policy)
                selected = bindings.get(name)
                _require(selected is not None or name in ledger.os_names, 'undeclared DLL request')
            source_path = live[source][0]
            if event['edge'] in {'import', 'delay', 'forwarder'}:
                _require((source_path, event['edge'], name) in pe_edges,
                         'loader PE edge mismatch')
                seen_edges.add((source_path, event['edge'], name))
            else:
                unknown.add('dynamic-site-coverage')
            # Unique instance IDs + map sequence avoid copying the entire live
            # module set for each request (quadratic memory on large records).
            requests[request] = (selected, name, seq)
        elif kind == 'resolve':
            _keys(event, {'seq', 'at_ns', 'kind', 'request', 'instance', 'reused'})
            request, instance = event['request'], event['instance']
            _require(request in requests and request not in completed and instance in live and
                     type(event['reused']) is bool, 'loader resolution correlation missing')
            selected, name, request_seq = requests[request]
            path, os_name, map_seq = live[instance]
            _require((path == selected if selected is not None else os_name == name) and
                     event['reused'] == (map_seq < request_seq), 'loader selected/reused image mismatch')
            completed.add(request); resolved += 1
        elif kind == 'unmap':
            _keys(event, {'seq', 'at_ns', 'kind', 'instance'})
            _require(event['instance'] in live, 'loader unload without mapped instance')
            live_paths.remove(live[event['instance']][0])
            del live[event['instance']]; unmapped += 1
        else:
            raise ValueError('unknown loader event')
    missing = tuple(sorted(pe_edges - seen_edges))
    if missing: unknown.add('unobserved-PE-edge')
    if set(requests) != completed: unknown.add('unfinished-loader-request')
    if not ledger.native <= mapped_paths:
        unknown.add('unobserved-pinned-image')
    return LoaderCorrelation(mapped, resolved, unmapped, missing, tuple(sorted(unknown)))
