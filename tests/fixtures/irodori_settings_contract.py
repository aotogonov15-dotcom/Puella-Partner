"""Independent stdlib synthetic peer for LocalWorker v4's settings contract.

Source observation: local_worker.py SHA256
88b666e1ed7cad5c3a6e5e4eef4eca30bace1a3ead0594c8c2efde9907d521c8.
No imports from product normalization or upstream. No model/audio inference.
"""
import hashlib
import json
import math

TYPES = {'num_steps': int, 't_schedule_mode': str, 'sway_coeff': (int, float),
    'cfg_guidance_mode': str, 'cfg_scale_text': (int, float), 'cfg_scale_speaker': (int, float),
    'duration_scale': (int, float), 'seed': int, 'num_candidates': int, 'decode_mode': str,
    'ref_normalize_db': (int, float, type(None)), 'ref_ensure_max': bool,
    'max_ref_seconds': (int, float)}
DEFAULTS = dict(ref_normalize_db=-16.0, ref_ensure_max=True, max_ref_seconds=30.0)


class Refused(ValueError):
    def __init__(self, code):
        self.code = code


def settings(value):
    if not isinstance(value, dict) or set(value) - TYPES.keys():
        raise Refused('invalid_settings')
    for name, item in value.items():
        kind = TYPES[name]
        if not isinstance(item, kind) or isinstance(item, bool) and kind is not bool:
            raise Refused('invalid_settings')
    return value


def preprocessing(reference, values=None):
    if not isinstance(reference, dict) or set(reference) - {'files', 'preprocessing'}:
        raise Refused('invalid_reference')
    files = reference.get('files')
    if not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], str) or not files[0].strip():
        raise Refused('invalid_reference')
    raw = reference.get('preprocessing', {})
    if not isinstance(raw, dict) or set(raw) - DEFAULTS.keys():
        raise Refused('invalid_reference')
    for key, item in raw.items():
        if key == 'ref_ensure_max':
            if not isinstance(item, bool):raise Refused('invalid_reference')
        elif item is not None and (not isinstance(item, (int, float)) or isinstance(item, bool)):
            raise Refused('invalid_reference')
    values = {} if values is None else values
    if any(raw[k] != values[k] for k in raw.keys() & values.keys()):
        raise Refused('invalid_request')
    result = dict(DEFAULTS)
    result.update({k: v for k, v in values.items() if k in DEFAULTS})
    result.update(raw)
    for key in ('ref_normalize_db', 'max_ref_seconds'):
        if result[key] is not None:
            result[key] = float(result[key])
            if not math.isfinite(result[key]):raise Refused('invalid_reference')
    if result['ref_normalize_db'] is not None:
        result['ref_normalize_db'] = result['ref_normalize_db'] or 0.0
        result['ref_ensure_max'] = False
    if result['max_ref_seconds'] is not None and result['max_ref_seconds'] <= 0:
        result['max_ref_seconds'] = None
    return result


def validate(request):
    kind = request.get('type')
    if kind == 'prepare_voice':
        if set(request) - {'id', 'type', 'runtime_generation', 'character_session_id', 'reference'}:
            raise Refused('invalid_request')
        preprocessing(request.get('reference'))
    elif kind == 'generate':
        values = settings(request.get('settings', {}))
        if 'reference' in request:
            preprocessing(request['reference'], values)


def revision(data, reference):
    payload = dict(content_sha256=[hashlib.sha256(data).hexdigest()], kind='audio_file',
        preparation_schema_revision=1, preprocessing=preprocessing(reference))
    return hashlib.sha256(json.dumps(payload, ensure_ascii=True, allow_nan=False,
        sort_keys=True, separators=(',', ':')).encode()).hexdigest()
