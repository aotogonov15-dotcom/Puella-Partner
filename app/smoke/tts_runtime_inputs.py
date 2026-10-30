"""Product preparation candidates, never expected pins or launch authority.

Pure validation/collection over borrowed readers. Native acquisition belongs
to the existing coordinator frame; importing this module has no runtime I/O.
"""
import hashlib
import json
import math
from pathlib import Path
import time

STAGE = 'runtime-inputs-candidate-v1'
PE_STAGE = 'runtime-inputs-candidate-v2'
EXPORT_STAGE = 'runtime-inputs-candidate-v3'
NAME_STAGE = 'runtime-inputs-candidate-v4'
PE_STAGES = frozenset({PE_STAGE, EXPORT_STAGE, NAME_STAGE})
PLAN_SHA256 = '306f4b75a440aea2a32e1ebf9cfa6123e9ad5f936943f67878f6e9dc3b810cd6'
REPO = Path('C:/onseiAi/Puella-Partner')
PARENT = REPO/'outputs/real-tts-parent-runtime-v2'
PYTHON = Path('C:/Users/aotog/AppData/Roaming/uv/python/cpython-3.10.20-windows-x86_64-none')
SITE = Path('C:/onseiAi/Irodori-TTS-cuda-demo/Lib/site-packages')
UPSTREAM = Path('C:/onseiAi/Irodori-TTS/irodori_tts')
FFMPEG = Path('C:/onseiAi/Puella-Smoke/dependencies/ffmpeg/btbn-n8.1.3-18-20261015-lgpl-shared/extracted/ffmpeg-n8.1.3-18-g46d899d7a0-win64-lgpl-shared-8.1/bin')
MAX_FILES, MAX_FILE, MAX_READ = 15000, 2*1024**3, 16*1024**3
MAX_NAMES, MAX_RESULT, SECONDS = 60000, 128*1024**2, 900
MAX_PE_READS, MAX_PE_BYTES = 250000, 128*1024**2
EAT_WINDOW = 1024  # Physical cache only; each logical four-byte read still counts.
NATIVE = {'.exe', '.dll', '.pyd'}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode()


def require(value):
    if not value:
        raise ValueError('runtime input candidate refused')


def digest(value):
    return type(value) is str and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def public_target(raw):
    from app.smoke.tts_source_pin import lexical_path
    path = lexical_path(raw)
    require(any(path.is_relative_to(root) for root in (PYTHON, SITE, UPSTREAM, FFMPEG, REPO/'app', REPO/'scripts', PARENT)))
    require(not any(p.lower().startswith('.env') or p.lower() in {'.git', '__pycache__'} for p in path.parts))
    require(path.suffix.lower() not in {'.pt', '.pth', '.ckpt', '.safetensors', '.wav', '.mp3', '.flac', '.key', '.pyc', '.whl'})
    if path.suffix.lower() == '.pem':
        require(path in {SITE/'certifi/cacert.pem', SITE/'grpc/_cython/_credentials/roots.pem'})
    if path.is_relative_to(UPSTREAM):
        require(path.relative_to(UPSTREAM).parts[0].lower() not in {'models', 'reference', 'references', 'assets', 'outputs'})
    return path


def validate_spec(recipe, directory):
    """A fixed reviewed plan, never a recipe-supplied trust expectation."""
    from app.smoke.tts_source_pin import lexical_path
    require(type(recipe) is dict)
    new_pe = recipe.get('stage') in PE_STAGES
    require(set(recipe) == {'stage', 'launch_directory', 'preparation_id',
                           'closed_source', 'runtime_plan', 'profiles', 'targets'} |
                          ({'execution_targets'} if new_pe else set()) |
                          ({'pyd_bindings'} if recipe.get('stage') == NAME_STAGE else set()))
    require(recipe['stage'] in {STAGE, *PE_STAGES} and lexical_path(recipe['launch_directory']) == directory)
    require(directory.parent == REPO/'outputs' and directory != PARENT)
    identity = recipe['preparation_id']
    require(type(identity) is str and len(identity) == 32 and all(c in '0123456789abcdef' for c in identity))
    require(directory == REPO/'outputs'/('real-tts-inputs-'+identity))
    source = recipe['closed_source']
    require(type(source) is dict and set(source) == {'path', 'role', 'kind', 'size', 'sha256'})
    require(lexical_path(source['path']) == REPO/'app/smoke/tts_real_entry.py' and source['role'] == 'source'
            and source['kind'] == 'raw' and type(source['size']) is int and 0 < source['size'] <= 1024**2
            and digest(source['sha256']))
    plan = recipe['runtime_plan']
    require(hashlib.sha256(canonical(plan)).hexdigest() == PLAN_SHA256)
    require(plan['version'] == 'puella-final-runtime-plan-v2' and plan['contract'] == 'personal-local-bounded-runtime-v2')
    profiles = recipe['profiles']
    require(type(profiles) is list and profiles and profiles == sorted(set(profiles)) and set(profiles) <= {'parent', 'worker'})
    if new_pe:
        # Candidate-only planned executable, not actual runtime admission.
        # The product validator re-derives use from its exact pinned execution.
        require(recipe['execution_targets'] == {profile: [str(PYTHON/'python.exe')] for profile in profiles})
    declared = {}
    for profile in profiles:
        for row in plan['profiles'][profile]['inputs']:
            path = public_target(row['target'])
            public_target(row['source'])
            require(path not in declared or declared[path] == row['target'])
            declared[path] = row['target']
    targets = recipe['targets']
    require(type(targets) is list and 0 < len(targets) <= MAX_FILES)
    paths = [public_target(raw) for raw in targets]
    require(len(set(paths)) == len(paths) and targets == sorted(targets))
    require(all(path in declared and raw == declared[path] for path, raw in zip(paths, targets)))
    require(not any(path == directory or directory in path.parents or path in directory.parents for path in paths))
    if recipe['stage'] == NAME_STAGE:candidate_pyd_contexts(recipe, paths)
    # Partial candidates are permitted; they never claim complete profiles.
    census = {p.parent for p in paths if p.suffix.lower() in NATIVE or p.name == 'METADATA'}
    native = {p for p in declared if p.suffix.lower() in NATIVE}
    return tuple(paths), tuple(sorted(census)), frozenset(native)


def candidate_pe_uses(recipe):
    """The saved scope is observation input, never a source of load authority."""
    from app.smoke.tts_bounded_runtime import pe_uses
    result = {}
    for profile in recipe['profiles']:
        data = recipe['runtime_plan']['profiles'][profile]
        native = {public_target(row['target']) for row in data['inputs']
                  if Path(row['target']).suffix.lower() in NATIVE}
        searches = {(kind, Path(path)) for kind, paths in data['searches'].items() for path in paths}
        bindings = {row['name']: Path(row['path']) for row in data['dll_bindings']}
        uses = pe_uses(native, data['modules'], bindings, searches, recipe['execution_targets'][profile])
        for path, use in uses.items():
            previous = result.get(path)
            if previous is None or {'retained': 0, 'load': 1, 'execute': 2}[use['use']] > {
                    'retained': 0, 'load': 1, 'execute': 2}[previous['use']]:
                result[path] = use
    return result


def candidate_pyd_contexts(recipe, paths):
    """Explicit observation bindings, not expected pins or admission.

    Every destination must be selected for hash/identity collection. A module
    map can establish use but NEVER supplies the missing explicit binding.
    Actual product admission repeats validation against independent held pins.
    """
    from app.smoke.tts_bounded_runtime import validate_dll_bindings, pe_uses
    rows = recipe['pyd_bindings']
    require(type(rows) is dict and set(rows) == set(recipe['profiles']))
    result = {}
    selected = set(paths)
    for profile in recipe['profiles']:
        data = recipe['runtime_plan']['profiles'][profile]
        native = {public_target(row['target']) for row in data['inputs'] if Path(row['target']).suffix.lower() in NATIVE}
        searches = {(kind, Path(path)) for kind, roots in data['searches'].items() for path in roots}
        pins = {p:dict(role='interpreter' if str(p) in recipe['execution_targets'][profile] else 'dependency') for p in native}
        require(type(rows[profile]) is list)
        for row in rows[profile]:
            require(type(row) is dict and set(row) == {'name','path','reason'} and
                    public_target(row['path']).suffix.lower() == '.pyd' and Path(row['path']) in selected
                    and row['path'] in recipe['targets'])
        base = {row['name']:Path(row['path']) for row in data['dll_bindings']}
        uses = pe_uses(native, data['modules'], base, searches, recipe['execution_targets'][profile])
        require(all(uses[Path(row['path'])]['use'] == 'load' for row in rows[profile]))
        bindings = validate_dll_bindings(data['dll_bindings'] + rows[profile], pins, native,
                                         data['modules'], searches, pyd=True)
        result[profile] = (native, bindings)
    return result


STOP_DIAGNOSTIC = 'runtime-input-stop-diagnostic-v1'
INPUT_REASONS = frozenset({'CANCELLED', 'DEADLINE', 'PARENT_DEADLINE', 'CLOCK_UNKNOWN', 'INPUT_READ_RANGE',
    'PYD_DEPENDENCY_BINDING',
    'INPUT_READ_BUDGET', 'INPUT_SHORT_READ', 'PE_TOTAL_READ_BUDGET', 'PE_TOTAL_BYTE_BUDGET',
    'INPUT_FETCH_BUDGET', 'PE_FETCH_READ_BUDGET', 'PE_FETCH_BYTE_BUDGET',
    'PE_IMAGE_FETCH_READ_BUDGET', 'PE_IMAGE_FETCH_BYTE_BUDGET'})
NATIVE_REASONS = {
    'verification cancelled': 'NATIVE_CANCELLED', 'native dependency read failed': 'WIN32_READ',
    'native dependency cursor unknown': 'WIN32_CURSOR', 'native dependency seek failed': 'WIN32_SEEK',
    'dependency identity unknown': 'WIN32_IDENTITY', 'dependency metadata unknown': 'WIN32_METADATA',
    'dependency real path unknown': 'WIN32_PATH', 'dependency real path or 8.3 alias refused': 'NATIVE_PATH',
    'dependency reparse or directory refused': 'NATIVE_FILE_TYPE', 'dependency metadata refused': 'NATIVE_METADATA',
}
FACT_PHASES = frozenset({'unknown','candidate_start','candidate_open','candidate_identity','candidate_hash',
    'candidate_pe','candidate_metadata','candidate_recheck','candidate_census','candidate_result',
    'layout_start','layout_source','layout_write','layout_readback','layout_result'})
FACT_NUMBERS = frozenset({'target_index','files','read_bytes','names','pe_reads','pe_bytes','write_bytes',
                         'fetch_bytes','pe_fetch_reads','pe_fetch_bytes'})
DIAGNOSTIC_NUMBERS = frozenset({'elapsed_ms','pe_start_reads','pe_start_bytes','pe_stop_reads','pe_stop_bytes',
    'image_reads','image_bytes','observed','limit_min','limit_max',
    'pe_start_fetch_reads','pe_start_fetch_bytes','pe_stop_fetch_reads','pe_stop_fetch_bytes',
    'image_fetch_reads','image_fetch_bytes'})
LIMIT_NAMES = frozenset({'image_reads','image_bytes','total_pe_reads','total_pe_bytes','total_read_bytes',
                        'request_bytes','deadline_ms'})


def _number(value):
    return value if type(value) is int and 0 <= value < 2**64 else None


def safe_diagnostic(value):
    from app.smoke.tts_runtime_dependencies import PE_REASONS
    allowed = INPUT_REASONS | frozenset(NATIVE_REASONS.values()) | frozenset(PE_REASONS.values()) | {'UNKNOWN'}
    if type(value) is not dict:value = {}
    reason = value.get('reason')
    reason = reason if type(reason) is str and reason in allowed else 'UNKNOWN'
    result = dict(version=STOP_DIAGNOSTIC, reason=reason)
    for key in DIAGNOSTIC_NUMBERS:
        if key in value:result[key] = _number(value[key])
    limits = value.get('limits')
    if type(limits) is dict:
        result['limits'] = {key:_number(limits[key]) for key in LIMIT_NAMES if key in limits}
    result['status'] = 'UNKNOWN' if reason == 'UNKNOWN' else 'PARTIAL' if result.get('elapsed_ms') is None else 'RECORDED'
    return result


def safe_failure_facts(value):
    """Bounded public fields only, including after a caller mutates an error."""
    if type(value) is not dict:value = {}
    phase = value.get('phase')
    result = dict(phase=phase if type(phase) is str and phase in FACT_PHASES else 'unknown')
    for key in FACT_NUMBERS:
        if key in value and _number(value[key]) is not None:result[key] = value[key]
    error_type = value.get('error_type')
    result['error_type'] = error_type if type(error_type) is str and error_type in {'ValueError','OSError','OTHER'} else 'OTHER'
    if 'diagnostic' in value:result['diagnostic'] = safe_diagnostic(value['diagnostic'])
    return result


SUCCESS_METRICS = 'runtime-input-success-metrics-v1'
SUCCESS_NUMBERS = dict(files=MAX_FILES, pe_images=MAX_FILES, names=MAX_NAMES,
    read_bytes=MAX_READ, fetch_bytes=MAX_READ, pe_reads=MAX_PE_READS, pe_bytes=MAX_PE_BYTES,
    pe_fetch_reads=MAX_PE_READS, pe_fetch_bytes=MAX_PE_BYTES, elapsed_ms=2**64-1)


def safe_success_metrics(value):
    """Diagnostic numbers only; never a candidate, pin or return witness."""
    result = dict(version=SUCCESS_METRICS, scope='collector-total', status='UNKNOWN')
    if type(value) is not dict or type(value.get('version')) is not str or value['version'] != SUCCESS_METRICS:
        return result
    for key, maximum in SUCCESS_NUMBERS.items():
        number = _number(value.get(key))
        result[key] = number if number is not None and number <= maximum else None
    result['limits'] = dict(image_reads=100000, image_bytes=64*1024**2,
        total_pe_reads=MAX_PE_READS, total_pe_bytes=MAX_PE_BYTES,
        total_read_bytes=MAX_READ, total_fetch_bytes=MAX_READ,
        request_bytes=1024**2, deadline_ms=SECONDS*1000)
    known = [result[key] is not None for key in SUCCESS_NUMBERS]
    result['status'] = 'RECORDED' if all(known) else 'PARTIAL' if any(known) else 'UNKNOWN'
    return result


def _success_metrics(state, pe_images, start, clock):
    try:
        value = dict(version=SUCCESS_METRICS, pe_images=pe_images,
                     **{key:state[key] for key in SUCCESS_NUMBERS if key in state})
        try:
            elapsed = clock()-start
            value['elapsed_ms'] = int(elapsed*1000) if type(elapsed) in (int,float) and math.isfinite(elapsed) and 0 <= elapsed < 2**53 else None
        except Exception:
            value['elapsed_ms'] = None
        return safe_success_metrics(value)
    except Exception:
        return dict(version=SUCCESS_METRICS, scope='collector-total', status='UNKNOWN')


class InputRefusal(ValueError):
    def __init__(self, reason, **numbers):
        super().__init__('runtime input refused')
        self.reason, self.numbers = reason, numbers


def _reason(error, cancel_reason):
    from app.smoke.tts_runtime_dependencies import PeRefusal
    from app.smoke.paths import IsolationError
    if type(error) in {PeRefusal, InputRefusal}:
        return error.reason, error.numbers
    if type(error) is IsolationError and len(error.args) == 1 and type(error.args[0]) is str:
        reason = NATIVE_REASONS.get(error.args[0], 'UNKNOWN')
        if reason == 'NATIVE_CANCELLED' and cancel_reason == 'PARENT_DEADLINE':reason = cancel_reason
        return reason, {}
    return 'UNKNOWN', {}


class CandidateFailure(ValueError):
    def __init__(self, facts, error, diagnostic=None):
        super().__init__('runtime input candidate stopped')
        error_type = 'OSError' if isinstance(error, OSError) else 'ValueError' if isinstance(error, ValueError) else 'OTHER'
        try:
            self.facts = dict(facts) if type(facts) is dict else {}
            self.facts['error_type'] = error_type
            if diagnostic is not None:self.facts['diagnostic'] = safe_diagnostic(diagnostic)
            self.facts = safe_failure_facts(self.facts)
        except Exception:
            self.facts = dict(phase='unknown',error_type=error_type,
                             diagnostic=dict(version=STOP_DIAGNOSTIC,reason='UNKNOWN',status='UNKNOWN'))


def collect(recipe, paths, directories, native, read_file, list_names, *, cancelled=lambda: False, clock=time.monotonic,
            cancel_reason='CANCELLED', with_metrics=False):
    """One sequential same-HANDLE reader at a time; all readers returned first.
    Cooperative budget only. No Job/timeout termination or admission receipt.
    Internal with_metrics returns a value-only pair; candidate bytes stay unchanged.
    """
    from app.smoke.tts_runtime_dependencies import inspect_pe
    from app.smoke.tts_runtime_trust import _snapshot
    require(type(with_metrics) is bool)
    start = clock()
    state = dict(phase='candidate_start', target_index=0, files=0, read_bytes=0, names=0, pe_reads=0, pe_bytes=0,
                 fetch_bytes=0, pe_fetch_reads=0, pe_fetch_bytes=0)
    files, census = [], []
    pe_start = None
    pyd_contexts = candidate_pyd_contexts(recipe, paths) if recipe.get('stage') == NAME_STAGE else None
    cancel_reason = 'PARENT_DEADLINE' if cancel_reason == 'PARENT_DEADLINE' else 'CANCELLED'
    def refuse(condition, reason, **numbers):
        if not condition:raise InputRefusal(reason, **numbers)
    def check():
        refuse(not cancelled(), cancel_reason, limit_max=SECONDS*1000 if cancel_reason == 'PARENT_DEADLINE' else None)
        elapsed = clock()-start
        if not elapsed < SECONDS:
            known = type(elapsed) in (int,float) and math.isfinite(elapsed)
            raise InputRefusal('DEADLINE' if known else 'CLOCK_UNKNOWN',limit_max=SECONDS*1000)
    def failure(error):
        # Diagnostic-only clock/format failures must not replace the first stop.
        try:
            reason, numbers = _reason(error, cancel_reason)
            try:
                elapsed = clock()-start
                elapsed_ms = int(elapsed*1000) if type(elapsed) in (int,float) and math.isfinite(elapsed) and 0 <= elapsed < 2**53 else None
            except Exception:elapsed_ms = None
            diagnostic = dict(reason=reason, elapsed_ms=elapsed_ms, limits=dict(image_reads=100000,image_bytes=64*1024**2,
                total_pe_reads=MAX_PE_READS,total_pe_bytes=MAX_PE_BYTES,total_read_bytes=MAX_READ,
                request_bytes=1024**2,deadline_ms=SECONDS*1000))
            diagnostic.update({key:numbers[key] for key in ('observed','limit_min','limit_max') if type(numbers) is dict and key in numbers})
            if pe_start is not None:
                diagnostic.update(pe_start_reads=pe_start[0],pe_start_bytes=pe_start[1],
                    pe_stop_reads=state['pe_reads'],pe_stop_bytes=state['pe_bytes'],
                    image_reads=state['pe_reads']-pe_start[0],image_bytes=state['pe_bytes']-pe_start[1],
                    pe_start_fetch_reads=pe_start[2],pe_start_fetch_bytes=pe_start[3],
                    pe_stop_fetch_reads=state['pe_fetch_reads'],pe_stop_fetch_bytes=state['pe_fetch_bytes'],
                    image_fetch_reads=state['pe_fetch_reads']-pe_start[2],
                    image_fetch_bytes=state['pe_fetch_bytes']-pe_start[3])
            return CandidateFailure(state,error,diagnostic)
        except Exception:
            return CandidateFailure(state,error,dict(reason='UNKNOWN'))
    try:
        uses = None
        if recipe.get('stage') in PE_STAGES:
            # Recheck the whole finite spec, not just a requested use per file.
            expected_paths, expected_dirs, expected_native = validate_spec(recipe, Path(recipe['launch_directory']))
            require(tuple(paths) == expected_paths and tuple(directories) == expected_dirs and set(native) == expected_native)
            uses = candidate_pe_uses(recipe)
        for index, path in enumerate(paths, 1):
            pe_start = None
            state.update(phase='candidate_open', target_index=index)
            check()
            primary = None
            try:
                with read_file(path) as (before, raw_read, recheck):
                    try:
                        state['phase'] = 'candidate_identity'
                        before = _snapshot(before)
                        require(0 <= before[2] <= MAX_FILE and len(files) < MAX_FILES)
                        def fetch(offset, size):
                            refuse(state['fetch_bytes']+size <= MAX_READ, 'INPUT_FETCH_BUDGET',
                                   observed=state['fetch_bytes']+size,limit_max=MAX_READ)
                            state['fetch_bytes'] += size
                            block = raw_read(offset, size)
                            refuse(type(block) is bytes and len(block) == size, 'INPUT_SHORT_READ')
                            return block
                        def read_at(offset, size, reader=fetch):
                            check()
                            refuse(type(offset) is int and type(size) is int and 0 <= size <= 1024**2
                                   and 0 <= offset <= before[2] and offset+size <= before[2], 'INPUT_READ_RANGE')
                            refuse(state['read_bytes']+size <= MAX_READ, 'INPUT_READ_BUDGET',
                                   observed=state['read_bytes']+size,limit_max=MAX_READ)
                            state['read_bytes'] += size
                            block = reader(offset, size)
                            refuse(type(block) is bytes and len(block) == size, 'INPUT_SHORT_READ')
                            return block
                        state['phase'] = 'candidate_hash'
                        value = hashlib.sha256()
                        for offset in range(0, before[2], 1024**2):
                            value.update(read_at(offset, min(1024**2, before[2]-offset)))
                        row = dict(path=str(path), size=before[2], sha256=value.hexdigest(), identity=list(before))
                        if path.suffix.lower() in NATIVE:
                            state['phase'] = 'candidate_pe'
                            pe_start = (state['pe_reads'],state['pe_bytes'],state['pe_fetch_reads'],state['pe_fetch_bytes'])
                            cache = []
                            cache_active = [True]  # A fresh token for this image, never revived.
                            def pe_fetch(offset, size):
                                image_reads = state['pe_fetch_reads']-pe_start[2]
                                image_bytes = state['pe_fetch_bytes']-pe_start[3]
                                refuse(image_reads < 100000, 'PE_IMAGE_FETCH_READ_BUDGET', observed=image_reads+1,limit_max=100000)
                                refuse(image_bytes+size <= 64*1024**2, 'PE_IMAGE_FETCH_BYTE_BUDGET', observed=image_bytes+size,limit_max=64*1024**2)
                                refuse(state['pe_fetch_reads'] < MAX_PE_READS, 'PE_FETCH_READ_BUDGET', observed=state['pe_fetch_reads']+1,limit_max=MAX_PE_READS)
                                refuse(state['pe_fetch_bytes']+size <= MAX_PE_BYTES, 'PE_FETCH_BYTE_BUDGET', observed=state['pe_fetch_bytes']+size,limit_max=MAX_PE_BYTES)
                                state['pe_fetch_reads'] += 1; state['pe_fetch_bytes'] += size
                                return fetch(offset, size)
                            def eat_fetch(offset, size, end, _active=cache_active):
                                require(_active[0])
                                refuse(size == 4 and type(end) is int and offset+size <= end <= before[2], 'INPUT_READ_RANGE')
                                if cache and cache[0] <= offset and offset+size <= cache[0]+len(cache[1]):
                                    # A hit has NO cursor operation, but keeps both exact
                                    # scope/creator/cancel/identity checks of the old read.
                                    recheck(); block=cache[1][offset-cache[0]:offset-cache[0]+size]; recheck()
                                    return block
                                available = min(EAT_WINDOW,end-offset,MAX_READ-state['fetch_bytes'],
                                    MAX_PE_BYTES-state['pe_fetch_bytes'],64*1024**2-(state['pe_fetch_bytes']-pe_start[3]))
                                count = max(size, available//4*4)
                                block = pe_fetch(offset,count)  # charge ALL prefetch bytes before I/O
                                cache[:] = [offset,block]
                                return block[:size]
                            def pe_read(offset, size, eat_end=None, _active=cache_active):
                                require(_active[0])
                                refuse(state['pe_reads'] < MAX_PE_READS, 'PE_TOTAL_READ_BUDGET',
                                       observed=state['pe_reads']+1,limit_max=MAX_PE_READS)
                                refuse(state['pe_bytes']+size <= MAX_PE_BYTES, 'PE_TOTAL_BYTE_BUDGET',
                                       observed=state['pe_bytes']+size,limit_max=MAX_PE_BYTES)
                                state['pe_reads'] += 1; state['pe_bytes'] += size
                                return read_at(offset, size, pe_fetch if eat_end is None else lambda o,n:eat_fetch(o,n,eat_end))
                            options = dict(retained=uses[path]['use'] == 'retained') if uses is not None else {}
                            if recipe.get('stage') in {EXPORT_STAGE, NAME_STAGE}:options['export_policy'] = 'raw-mapped-v1'
                            if pyd_contexts is not None:
                                from app.smoke.tts_runtime_dependencies import PYD_NAMES
                                options['name_policy'] = PYD_NAMES
                            try:
                                pe = inspect_pe(pe_read, before[2], diagnostics=True, eat_read=pe_read, **options)
                            finally:
                                cache_active[0] = False
                                cache.clear()
                            row['pe'] = dict(edges=pe.edges, symbols=pe.symbols)
                            if pyd_contexts is not None:
                                contexts = [bindings for native,bindings in pyd_contexts.values() if path in native]
                                for _, name in pe.edges:
                                    if name.endswith('.pyd'):
                                        refuse(bool(contexts) and all(name in bindings and bindings[name] in paths
                                               for bindings in contexts), 'PYD_DEPENDENCY_BINDING')
                            if uses is not None:
                                row['pe'].update(machine=pe.machine, magic=pe.magic, **uses[path])
                        elif path.name == 'METADATA':
                            state['phase'] = 'candidate_metadata'
                            require(before[2] <= 1024**2)
                            headers = read_at(0, before[2]).decode('utf-8').replace('\r\n','\n').split('\n\n', 1)[0].splitlines()
                            row['package'] = {k: [v[len(k)+2:] for v in headers if v.startswith(k+': ')] for k in ('Name', 'Version')}
                            require(all(len(values) == 1 and values[0].strip() for values in row['package'].values()))
                        state['phase'] = 'candidate_recheck'
                        check(); recheck()
                    except Exception as error:
                        primary = failure(error)
                        raise primary from error
                files.append(row); state['files'] += 1
                pe_start = None
            except Exception as error:
                raise primary if primary is not None else error
        for index, directory in enumerate(directories, 1):
            state.update(phase='candidate_census', target_index=index)
            check()
            found = set()
            iterator = iter(list_names(directory, MAX_NAMES-state['names']))
            primary = None
            try:
                for path in iterator:
                    check(); require(state['names'] < MAX_NAMES); state['names'] += 1
                    require(path.parent == directory)
                    if path.suffix.lower() in NATIVE:
                        require(path in native); found.add(path)
                require(found == {p for p in native if p.parent == directory})
            except Exception as error:
                primary = failure(error)
                raise primary from error
            finally:
                close = getattr(iterator, 'close', None)
                if close is not None:
                    try:close()
                    except Exception:
                        if primary is None:raise
            census.append(dict(directory=str(directory), native=sorted(str(p) for p in found)))
        state['phase'] = 'candidate_result'
        check()
        result = dict(version=('puella-runtime-inputs-candidate-v4' if recipe.get('stage') == NAME_STAGE else
                              'puella-runtime-inputs-candidate-v3' if recipe.get('stage') == EXPORT_STAGE else
                              'puella-runtime-inputs-candidate-v2' if uses is not None else 'puella-runtime-inputs-candidate-v1'), preparation_id=recipe['preparation_id'],
                      runtime_plan_sha256=hashlib.sha256(canonical(recipe['runtime_plan'])).hexdigest(),
                      profiles=recipe['profiles'], selected_targets=recipe['targets'], files=files, census=census,
                      status='UNREVIEWED', admission=False, real_tts='NO_GO', source_activation=False,
                      complete_profiles=False, dependency_closure='UNKNOWN', windows_loader_context='UNKNOWN',
                      timeout_model='cooperative-only-no-job', owner_identity='product-private-launch-no-fixed-SID-binding')
        if pyd_contexts is not None:
            result['pyd_bindings'] = {profile:[dict(name=name,path=str(path)) for name,path in sorted(bindings.items())
                if path.suffix.lower() == '.pyd'] for profile,(_,bindings) in pyd_contexts.items()}
        require(len(canonical(result)) <= MAX_RESULT)
        if with_metrics:
            return result, _success_metrics(state, sum('pe' in row for row in files), start, clock)
        return result
    except CandidateFailure:
        raise
    except Exception as error:
        raise failure(error) from error
