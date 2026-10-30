"""Product preparation candidates, never expected pins or launch authority.

Pure validation/collection over borrowed readers. Native acquisition belongs
to the existing coordinator frame; importing this module has no runtime I/O.
"""
import hashlib
import json
from pathlib import Path
import time

STAGE = 'runtime-inputs-candidate-v1'
PE_STAGE = 'runtime-inputs-candidate-v2'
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
    new_pe = recipe.get('stage') == PE_STAGE
    require(set(recipe) == {'stage', 'launch_directory', 'preparation_id',
                           'closed_source', 'runtime_plan', 'profiles', 'targets'} |
                          ({'execution_targets'} if new_pe else set()))
    require(recipe['stage'] in {STAGE, PE_STAGE} and lexical_path(recipe['launch_directory']) == directory)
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


class CandidateFailure(ValueError):
    def __init__(self, facts, error):
        super().__init__('runtime input candidate stopped')
        self.facts = dict(facts)
        self.facts['error_type'] = 'OSError' if isinstance(error, OSError) else 'ValueError' if isinstance(error, ValueError) else 'OTHER'


def collect(recipe, paths, directories, native, read_file, list_names, *, cancelled=lambda: False, clock=time.monotonic):
    """One sequential same-HANDLE reader at a time; all readers returned first.
    Cooperative budget only. No Job/timeout termination or admission receipt.
    """
    from app.smoke.tts_runtime_dependencies import inspect_pe
    from app.smoke.tts_runtime_trust import _snapshot
    start = clock()
    state = dict(phase='candidate_start', target_index=0, files=0, read_bytes=0, names=0, pe_reads=0, pe_bytes=0)
    files, census = [], []
    def check():
        require(not cancelled() and clock()-start < SECONDS)
    try:
        uses = None
        if recipe.get('stage') == PE_STAGE:
            # Recheck the whole finite spec, not just a requested use per file.
            expected_paths, expected_dirs, expected_native = validate_spec(recipe, Path(recipe['launch_directory']))
            require(tuple(paths) == expected_paths and tuple(directories) == expected_dirs and set(native) == expected_native)
            uses = candidate_pe_uses(recipe)
        for index, path in enumerate(paths, 1):
            state.update(phase='candidate_open', target_index=index)
            check()
            primary = None
            try:
                with read_file(path) as (before, raw_read, recheck):
                    try:
                        state['phase'] = 'candidate_identity'
                        before = _snapshot(before)
                        require(0 <= before[2] <= MAX_FILE and len(files) < MAX_FILES)
                        def read_at(offset, size):
                            check()
                            require(type(offset) is int and type(size) is int and 0 <= size <= 1024**2
                                    and 0 <= offset <= before[2] and offset+size <= before[2]
                                    and state['read_bytes']+size <= MAX_READ)
                            state['read_bytes'] += size
                            block = raw_read(offset, size)
                            require(type(block) is bytes and len(block) == size)
                            return block
                        state['phase'] = 'candidate_hash'
                        value = hashlib.sha256()
                        for offset in range(0, before[2], 1024**2):
                            value.update(read_at(offset, min(1024**2, before[2]-offset)))
                        row = dict(path=str(path), size=before[2], sha256=value.hexdigest(), identity=list(before))
                        if path.suffix.lower() in NATIVE:
                            state['phase'] = 'candidate_pe'
                            def pe_read(offset, size):
                                require(state['pe_reads'] < MAX_PE_READS and state['pe_bytes']+size <= MAX_PE_BYTES)
                                state['pe_reads'] += 1; state['pe_bytes'] += size
                                return read_at(offset, size)
                            options = dict(retained=uses[path]['use'] == 'retained') if uses is not None else {}
                            pe = inspect_pe(pe_read, before[2], **options)
                            row['pe'] = dict(edges=pe.edges, symbols=pe.symbols)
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
                        primary = CandidateFailure(state, error)
                        raise primary from error
                files.append(row); state['files'] += 1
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
                primary = CandidateFailure(state, error)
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
        result = dict(version='puella-runtime-inputs-candidate-v2' if uses is not None else 'puella-runtime-inputs-candidate-v1', preparation_id=recipe['preparation_id'],
                      runtime_plan_sha256=hashlib.sha256(canonical(recipe['runtime_plan'])).hexdigest(),
                      profiles=recipe['profiles'], selected_targets=recipe['targets'], files=files, census=census,
                      status='UNREVIEWED', admission=False, real_tts='NO_GO', source_activation=False,
                      complete_profiles=False, dependency_closure='UNKNOWN', windows_loader_context='UNKNOWN',
                      timeout_model='cooperative-only-no-job', owner_identity='product-private-launch-no-fixed-SID-binding')
        require(len(canonical(result)) <= MAX_RESULT)
        return result
    except CandidateFailure:
        raise
    except Exception as error:
        raise CandidateFailure(state, error) from error
