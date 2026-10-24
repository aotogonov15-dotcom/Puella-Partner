"""One fixed seal slot, fully bound transitions; no source mutation/authority."""
import ast
import difflib
import hashlib
from pathlib import Path

SLOT = '_APPROVED_REAL_PIN'


def slot_span(data):
    tree = ast.parse(data)
    writes = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == SLOT and isinstance(n.ctx, ast.Store)]
    assignments = [n for n in tree.body if isinstance(n, ast.Assign) and len(n.targets) == 1
                   and isinstance(n.targets[0], ast.Name) and n.targets[0].id == SLOT]
    if len(writes) != 1 or len(assignments) != 1 or not isinstance(assignments[0].value, ast.Constant):
        raise ValueError('exact source seal slot required')
    value = assignments[0].value
    if value.value is not None and type(value.value) is not bytes:
        raise ValueError('source seal literal required')
    lines = data.splitlines(keepends=True)
    start = sum(map(len, lines[:value.lineno-1])) + value.col_offset
    end = sum(map(len, lines[:value.end_lineno-1])) + value.end_col_offset
    if data[start:end] != repr(value.value).encode('ascii'):
        raise ValueError('canonical seal literal spelling required')
    return start, end, value.value


def lexical_path(value, *, min_parts=3):
    """No stat/native I/O on GUI admission. Physical custody checks separately."""
    import os
    import re
    raw = str(value)
    path = Path(raw)
    if (not path.is_absolute() or len(path.parts) < min_parts or raw.startswith(('\\\\', '//'))
            or any(p in {'.', '..'} for p in re.split(r'[\\/]', raw))
            or os.path.normcase(os.path.normpath(raw)) != os.path.normcase(raw)):
        raise ValueError('exact local path required')
    for part in path.parts[1:]:
        if (part.endswith(('.', ' ')) or ':' in part
                or re.fullmatch(r'(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?', part)):
            raise ValueError('ambiguous path refused')
    return path


def normalized_source(data, pin_bytes, *, require_active=False):
    start, end, value = slot_span(data)
    if value != pin_bytes and (require_active or value is not None):
        raise ValueError('source seal exact value mismatch')
    return data[:start] + b'None' + data[end:]


def transitions(plan):
    target = str(Path(plan['repo']) / 'app/smoke/tts_real_entry.py')
    pins = [p for p in plan['files'] if p['path'] == target and p['kind'] == 'seal' and p['role'] == 'source']
    if len(pins) != 1:
        raise ValueError('complete source seal pin required')
    common = dict(version=1, target=target, slot=SLOT, source_sha256=pins[0]['sha256'], binding='canonical-plan-bytes')
    return (dict(common, before='sealed', after='approved-plan'),
            dict(common, before='approved-plan', after='sealed'))


def verify_transitions(plan):
    from app.smoke.tts_real_entry import canonical
    activation, reseal = transitions(plan)
    if canonical(plan['activation_diff']) != canonical(activation) or canonical(plan['reseal_diff']) != canonical(reseal):
        raise ValueError('source transition binding mismatch')


def render_changes(sealed_source, plan):
    """Deterministic review artefacts; never applies a diff or enables source.

    Recipes contain no self-including raw diff. Raw postimages/diffs are derived
    outside the plan and rederived by the reviewer/consumer before application.
    """
    from app.smoke.tts_real_entry import canonical
    verify_transitions(plan)
    pin = canonical(plan)
    start, end, value = slot_span(sealed_source)
    if value is not None:
        raise ValueError('sealed source required')
    item = next(p for p in plan['files'] if p['kind'] == 'seal')
    if len(sealed_source) != item['size'] or hashlib.sha256(sealed_source).hexdigest() != item['sha256']:
        raise ValueError('sealed source pin changed')
    active = sealed_source[:start] + repr(pin).encode('ascii') + sealed_source[end:]
    if normalized_source(active, pin, require_active=True) != sealed_source:
        raise ValueError('source transition not reversible')
    def diff(a, b, before, after):
        return ''.join(difflib.unified_diff(a.decode('utf-8').splitlines(True), b.decode('utf-8').splitlines(True),
                                           fromfile=before, tofile=after)).encode('utf-8')
    return dict(active=active, resealed=sealed_source,
                activation_diff=diff(sealed_source, active,'sealed','active'), reseal_diff=diff(active, sealed_source,'active','sealed'))


def verify_changes(sealed_source, plan, artefacts):
    if type(artefacts) is not dict or any(type(v) is not bytes for v in artefacts.values()) or artefacts != render_changes(sealed_source, plan):
        raise ValueError('source artefact changed')
