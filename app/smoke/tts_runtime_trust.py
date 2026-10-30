"""Schema 6's personal, exact runtime trust record; never source authority.

Only borrowed retained readers and snapshots are consumed here. No discovery,
DLL load, environment mutation, source transition or runtime measurement occurs.
The ordinary RuntimeLedger.require_closed() contract remains unchanged.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re

from app.smoke.tts_runtime_dependencies import (
    MAX_LEDGER, RUNTIME_ROLES, SEARCH_KINDS, RuntimeLedger, _name, _require,
    validate_runtime_ledger, worker_ledger_path, dependency_name,
)
from app.smoke.tts_source_pin import lexical_path


CONTRACT = 'personal-local-trusted-runtime-v1'
BOUNDED_CONTRACT = 'personal-local-bounded-runtime-v2'
BOUNDED_PE_CONTRACT = 'personal-local-bounded-runtime-v3'
BOUNDED_EXPORT_CONTRACT = 'personal-local-bounded-runtime-v4'
BOUNDED_NAME_CONTRACT = 'personal-local-bounded-runtime-v5'
BOUNDED_PE_CONTRACTS = frozenset({BOUNDED_PE_CONTRACT, BOUNDED_EXPORT_CONTRACT, BOUNDED_NAME_CONTRACT})
BOUNDED_CONTRACTS = frozenset({BOUNDED_CONTRACT, *BOUNDED_PE_CONTRACTS})
LOAD_FLAGS = 0x1100  # LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | SEARCH_DEFAULT_DIRS
CONDITIONS = dict(purpose='personal-local-only', publication='non-public',
                  route='prepared-lease-v1', runs=1, extra_operations=0)
SAFETY_SOURCES = (
    'app/smoke/tts_runtime_trust.py', 'app/smoke/tts_runtime_dependencies.py',
    'app/smoke/tts_trusted_loader.py', 'app/smoke/tts_entry_policy.py',
    'app/smoke/tts_entry_assets.py', 'app/smoke/stage_b_child.py',
)
_APPLICATION_DLL = re.compile(
    r'(?i)(?:vcruntime\d.*|msvcp\d.*|msvcr\d.*|concrt\d.*|libffi.*|sqlite.*|'
    r'python\d.*|torch.*|c10.*|cudart.*|cublas.*|cudnn.*|cufft.*|curand.*|'
    r'cusolver.*|cusparse.*|nvrtc.*|nvjitlink.*|nvtoolsext.*|amdhip.*|'
    r'(?:lib)?(?:avcodec|avformat|avutil|avdevice|avfilter|swresample|swscale|postproc).*)\.dll')
_DRIVER_DLL = frozenset({'nvcuda.dll', 'nvapi.dll', 'nvapi64.dll'})


def _keys(value, fields, message):
    _require(type(value) is dict and set(value) == set(fields), message)


def _text(value):
    _require(type(value) is str and 0 < len(value) <= 4096 and value.isprintable(),
             'trusted runtime text required')
    return value


def _digest(value):
    _require(type(value) is str and re.fullmatch('[0-9a-f]{64}', value),
             'trusted runtime digest required')
    return value


def _snapshot(value):
    _require(type(value) in (list, tuple) and len(value) == 5,
             'trusted runtime file identity required')
    volume, identifier, size, written, links = value
    _require(all(type(v) is int and 0 <= v < 2**64 for v in (volume, size, written, links))
             and volume > 0 and links > 0 and type(identifier) is str
             and re.fullmatch('[0-9a-f]{32}', identifier) and int(identifier, 16) > 0,
             'trusted runtime file identity refused')
    return tuple(value)


def _canonical(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':'),
                      ensure_ascii=True).encode()


def validate_runtime_contract(plan):
    """Pure schema/outer-pin check, usable before source/T0 without admission."""
    _require(type(plan) is dict and type(plan.get('version')) is int and plan['version'] == 6
             and plan.get('startup_contract') == 'prepared-lease-v1',
             'trusted runtime schema contract required')
    contract = plan.get('runtime_contract')
    _keys(contract, {'id', 'record'}, 'trusted runtime contract fields mismatch')
    _require(contract['id'] in {CONTRACT, *BOUNDED_CONTRACTS} and type(contract['record']) is str,
             'trusted runtime contract mismatch')
    record = lexical_path(contract['record'])
    _require(type(plan.get('files')) is list, 'trusted runtime pins required')
    matches = [item for item in plan['files'] if Path(item['path']) == record]
    _require(len(matches) == 1 and matches[0]['kind'] == 'raw'
             and matches[0]['role'] == 'dependency'
             and type(matches[0]['size']) is int and 0 < matches[0]['size'] <= MAX_LEDGER,
             'trusted runtime record raw dependency pin required')
    _digest(matches[0]['sha256'])
    pins = {lexical_path(item['path']): item for item in plan['files']}
    _require(len(pins) == len(plan['files']), 'duplicate trusted runtime pin')
    repo = lexical_path(plan['repo'])
    for relative in SAFETY_SOURCES:
        item = pins.get(repo / relative)
        _require(item is not None and item['kind'] == 'raw'
                 and item['role'] in {'source', 'dependency'},
                 'trusted runtime safety source pin missing')
    if contract['id'] in BOUNDED_CONTRACTS:
        item = pins.get(repo / 'app/smoke/tts_bounded_runtime.py')
        _require(item is not None and item['kind'] == 'raw' and item['role'] in {'source', 'dependency'},
                 'bounded runtime safety source pin missing')
    return record


def parent_plan_binding(plan):
    """Stable pre-T0 context only; final source/launch checks remain mandatory.

    Only the three documents generated by the existing coordinator and its two
    timestamps may differ. Every runtime/asset/other notice pin and setting is
    retained. Source transitions may be blank before publication, otherwise
    they must already equal the deterministic normalized-source transition.
    """
    validate_runtime_contract(plan)
    value = json.loads(_canonical(plan))
    root = lexical_path(value['root'])
    generated = {root / 'licenses' / name for name in (
        'parent-inputs.json', 'sony-license-facts.json', 'personal-local-decision.json')}
    kept = []
    for item in value['files']:
        if Path(item['path']) in generated:
            _require(item['role'] == 'notice' and item['kind'] == 'raw',
                     'trusted parent generated notice role mismatch')
        else:
            kept.append(item)
    value['files'] = kept
    for key in ('started_utc', 'expires_utc'):
        value[key] = ''
    from app.smoke.tts_source_pin import transitions
    for key, expected in zip(('activation_diff', 'reseal_diff'), transitions(plan)):
        _require(value[key] == '' or _canonical(value[key]) == _canonical(expected),
                 'trusted parent source transition mismatch')
        value[key] = expected
    return _canonical(value)


def _inventory(records, record_path):
    _require(type(records) is list and records, 'trusted runtime inventory required')
    result = {}
    for row in records:
        _keys(row, {'path', 'role', 'kind', 'size', 'sha256', 'identity'},
              'trusted runtime inventory fields mismatch')
        path = lexical_path(row['path'])
        _require(path != record_path and path not in result and row['role'] in RUNTIME_ROLES
                 and row['kind'] in {'raw', 'seal'} and type(row['size']) is int
                 and 0 <= row['size'] < 2**64, 'trusted runtime inventory mismatch')
        _digest(row['sha256'])
        # An active seal has new literal bytes and new metadata. Its normalized
        # source pin, checked on the same HANDLE, is the stable prior identity.
        if row['kind'] == 'seal':
            _require(row['identity'] is None and row['role'] == 'source',
                     'trusted runtime seal identity must be normalized')
            identity = None
        else:
            identity = _snapshot(row['identity'])
            _require(identity[2] == row['size'], 'trusted runtime inventory identity size mismatch')
        result[path] = (row['role'], row['kind'], row['size'], row['sha256'], identity)
    return result


def _searches(value):
    _keys(value, SEARCH_KINDS, 'trusted runtime search kinds incomplete')
    result = set()
    for kind, values in value.items():
        _require(type(values) is list, 'trusted runtime search list required')
        for raw in values:
            path = lexical_path(raw)
            _require((kind, path) not in result, 'duplicate trusted runtime search')
            result.add((kind, path))
    return frozenset(result)


def _execution(value, searches, os_bindings):
    _keys(value, {'argv', 'cwd', 'environment'}, 'trusted runtime execution fields mismatch')
    argv, env = value['argv'], value['environment']
    _require(type(argv) is list and len(argv) >= 5 and all(type(v) is str and '\x00' not in v for v in argv)
             and argv[1:4] == ['-I', '-S', '-B'], 'trusted runtime isolated command required')
    lexical_path(argv[0])
    cwd = lexical_path(value['cwd'])
    required = {'SystemRoot', 'WINDIR', 'PATH', 'HOME', 'USERPROFILE', 'TEMP', 'TMP',
                'HF_HUB_OFFLINE', 'TRANSFORMERS_OFFLINE', 'HF_HUB_DISABLE_TELEMETRY'}
    optional = {'HF_HOME', 'TORCH_HOME', 'NUMBA_CACHE_DIR', 'TORCH_DEVICE_BACKEND_AUTOLOAD',
                'QT_QPA_PLATFORM', 'QT_PLUGIN_PATH'}
    _require(type(env) is dict and required <= set(env) <= required | optional
             and all(type(k) is str and type(v) is str and '\x00' not in v for k, v in env.items())
             and len({k.upper() for k in env}) == len(env), 'trusted runtime fixed environment required')
    _require(all(env[k] == '1' for k in ('HF_HUB_OFFLINE', 'TRANSFORMERS_OFFLINE', 'HF_HUB_DISABLE_TELEMETRY'))
             and env.get('TORCH_DEVICE_BACKEND_AUTOLOAD', '0') == '0'
             and env.get('QT_QPA_PLATFORM', 'windows') == 'windows',
             'trusted runtime environment value refused')
    for key in {'SystemRoot', 'WINDIR', 'HOME', 'USERPROFILE', 'TEMP', 'TMP',
                'HF_HOME', 'TORCH_HOME', 'NUMBA_CACHE_DIR'} & set(env):
        lexical_path(env[key], min_parts=2 if key in {'SystemRoot', 'WINDIR'} else 3)
    dll_roots = {path for kind, path in searches if kind == 'dll'} | {p.parent for _, p in os_bindings}
    path_values = env['PATH'].split(os.pathsep)
    _require(bool(env['PATH']) and all(lexical_path(p) in dll_roots for p in path_values)
             and len(set(path_values)) == len(path_values), 'trusted runtime PATH search mismatch')
    if 'QT_PLUGIN_PATH' in env:
        _require(bool(env['QT_PLUGIN_PATH']) and all(
            ('plugin', lexical_path(p)) in searches for p in env['QT_PLUGIN_PATH'].split(os.pathsep)),
            'trusted runtime Qt plugin search mismatch')
    return tuple(argv), cwd, tuple(sorted((k.upper(), v) for k, v in env.items()))


def _profile(value, profile, record_path):
    _keys(value, {'ledger', 'inventory', 'searches', 'native', 'os', 'unknown', 'execution', 'load_flags'},
          'trusted runtime profile fields mismatch')
    ledger_path = lexical_path(value['ledger'])
    inventory = _inventory(value['inventory'], record_path)
    _require(ledger_path in inventory and inventory[ledger_path][:2] == ('dependency', 'raw'),
             'trusted runtime ledger inventory missing')
    searches = _searches(value['searches'])
    _require(type(value['load_flags']) is int and value['load_flags'] == LOAD_FLAGS,
             'trusted runtime loader flags mismatch')
    native = set()
    _require(type(value['native']) is list, 'trusted runtime native inventory required')
    for row in value['native']:
        _keys(row, {'path', 'name'}, 'trusted runtime native fields mismatch')
        path = lexical_path(row['path'])
        _require(path in inventory and row['name'] == path.name.lower() and path not in native,
                 'trusted runtime native inventory mismatch')
        native.add(path)
    os_bindings = {}
    os_classifications = {}
    _require(type(value['os']) is list, 'trusted runtime OS inventory required')
    for row in value['os']:
        _keys(row, {'name', 'path', 'classification', 'reason'}, 'trusted runtime OS fields mismatch')
        name, path = _name(row['name']), lexical_path(row['path'])
        _require(row['name'] == name and path.name.lower() == name and name not in os_bindings
                 and path not in inventory and path not in os_bindings.values()
                 and row['classification'] in {'os', 'driver'} and not _APPLICATION_DLL.fullmatch(name),
                 'trusted runtime OS mapping mismatch')
        _text(row['reason'])
        os_bindings[name] = path
        os_classifications[name] = row['classification']
    execution = _execution(value['execution'], searches, tuple(sorted(os_bindings.items())))
    environment = dict(execution[2])
    system_root = lexical_path(environment['SYSTEMROOT'], min_parts=2)
    _require(system_root == lexical_path(environment['WINDIR'], min_parts=2),
             'trusted runtime Windows root mismatch')
    for name, path in os_bindings.items():
        classification = os_classifications[name]
        # Each OS row is an explicitly reviewed trust decision for that exact
        # name/path, still OS-loader UNKNOWN. Being inside SystemRoot proves
        # neither its publisher nor that an arbitrary application DLL is OS.
        # Driver exceptions are limited to these named driver interfaces.
        _require((classification == 'os' and path == system_root/'System32'/name and name not in _DRIVER_DLL)
                 or (classification == 'driver' and name in _DRIVER_DLL and path.is_relative_to(system_root)),
                 'trusted runtime OS classification/path mismatch')
    _require(Path(execution[0][0]) in inventory, 'trusted runtime interpreter inventory missing')
    unknown = []
    _require(type(value['unknown']) is list, 'trusted runtime UNKNOWN details required')
    fields = {'category', 'profile', 'source_path', 'source_sha256', 'site', 'native_path', 'os_name'}
    for row in value['unknown']:
        _keys(row, fields | {'reason'}, 'trusted runtime UNKNOWN fields mismatch')
        _require(row['profile'] == profile, 'trusted runtime UNKNOWN profile mismatch')
        _text(row['reason'])
        subject = {key: row[key] for key in fields}
        canonical = _canonical(subject)
        _require(canonical not in unknown, 'duplicate trusted runtime UNKNOWN subject')
        unknown.append(canonical)
    return ledger_path, inventory, searches, frozenset(native), tuple(sorted(os_bindings.items())), tuple(unknown), execution


@dataclass(frozen=True, init=False)
class TrustedRuntimeEvidence:
    """Immutable derived admission facts, usable only in the caller's held scope."""
    ledger: RuntimeLedger
    profile: str
    record_bytes: bytes
    plan_bytes: bytes
    os_bindings: tuple
    load_flags: int
    execution_argv: tuple
    execution_cwd: Path
    execution_environment: tuple
    modules: tuple = ()

    def validate_binding(self, plan_bytes, ledger):
        _require(type(plan_bytes) is bytes and self.plan_bytes == plan_bytes and ledger is self.ledger
                 and self.profile == ledger.scope, 'trusted runtime evidence binding mismatch')
        return self

    def validate_parent_launch(self, plan_bytes):
        _require(self.profile == 'parent' and type(plan_bytes) is bytes,
                 'trusted parent evidence required')
        current = json.loads(plan_bytes)
        _require(_canonical(current) == plan_bytes
                 and parent_plan_binding(current) == parent_plan_binding(json.loads(self.plan_bytes)),
                 'trusted parent launch context mismatch')
        return self

    def resolve_dll(self, name):
        key = dependency_name(name, self.ledger.name_policy)
        bindings = dict(self.ledger.bindings)
        bindings.update(self.os_bindings)
        _require(key in bindings, 'undeclared trusted DLL resolution')
        return bindings[key]

    def allows_native(self, path):
        try:
            path = lexical_path(path)
            if json.loads(self.plan_bytes).get('runtime_contract',{}).get('id') in BOUNDED_CONTRACTS:
                selected = set(dict(self.ledger.bindings).values()) | {Path(p) for _,p,_ in self.modules if Path(p).suffix.lower()=='.pyd'}
                return path in selected or path in dict(self.os_bindings).values()
            return path in self.ledger.native or path in dict(self.os_bindings).values()
        except (TypeError, ValueError):
            return False

    def check_execution(self, argv, cwd, environment):
        _require(type(environment) is dict and all(type(k) is str and type(v) is str
                 for k, v in environment.items()), 'trusted runtime execution environment required')
        _require(tuple(argv) == self.execution_argv and lexical_path(cwd) == self.execution_cwd
                 and len(environment) == len(self.execution_environment)
                 and tuple(sorted((k.upper(), v) for k, v in environment.items())) == self.execution_environment,
                 'trusted runtime execution mismatch')
        return self


def validate_trusted_runtime(items, record_path, read_at, *, scope, pin_bytes, held):
    """Independently derive exact trust facts from this scope's retained files.

    The record excludes itself from its inner inventory. The ordinary runtime
    ledger covers its path without hashing it, avoiding a record/hash cycle.
    Stable raw identities must match current snapshots. Active seal identity is
    deliberately not compared to pre-activation metadata; its normalized pin is.
    No source authorization or successful live-launch receipt is issued here.
    """
    _require(scope in {'parent', 'worker'} and type(pin_bytes) is bytes,
             'trusted runtime profile/plan required')
    plan = json.loads(pin_bytes)
    _require(_canonical(plan) == pin_bytes, 'trusted runtime canonical plan required')
    record_path = lexical_path(record_path)
    _require(validate_runtime_contract(plan) == record_path, 'trusted runtime record path mismatch')
    pins = {lexical_path(item['path']): item for item in items}
    _require(len(pins) == len(items), 'duplicate trusted runtime held pin')
    item = pins.get(record_path)
    plan_record = next(p for p in plan['files'] if Path(p['path']) == record_path)
    _require(item == plan_record, 'trusted runtime outer record pin mismatch')
    raw = read_at(record_path, 0, item['size'])
    _require(type(raw) is bytes and len(raw) == item['size'] and hashlib.sha256(raw).hexdigest() == item['sha256'],
             'trusted runtime record pin mismatch')
    data = json.loads(raw)
    _require(_canonical(data) == raw, 'trusted runtime canonical record required')
    _keys(data, {'version', 'conditions', 'profiles'}, 'trusted runtime record fields mismatch')
    contract = plan['runtime_contract']['id']
    _require(data['version'] == contract and _canonical(data['conditions']) == _canonical(CONDITIONS),
             'trusted runtime personal conditions mismatch')
    _keys(data['profiles'], {'parent', 'worker'}, 'trusted runtime profiles incomplete')
    profiles = {name: _profile(value, name, record_path) for name, value in data['profiles'].items()}
    ledger_path, inventory, searches, native, os_bindings, unknown, execution = profiles[scope]
    if scope == 'worker':
        _require(ledger_path == worker_ledger_path(plan), 'trusted runtime worker ledger path mismatch')
        expected = {lexical_path(p['path']): p for p in plan['files'] if p['role'] in RUNTIME_ROLES}
        _require(pins == expected, 'trusted runtime worker profile pin mismatch')
    _require(set(inventory) == set(pins) - {record_path}, 'trusted runtime inventory coverage mismatch')
    _require(type(held) is dict and set(pins) <= set(held), 'current retained runtime snapshots required')
    for path, facts in inventory.items():
        pin = pins[path]
        _require(facts[:4] == (pin['role'], pin['kind'], pin['size'], pin['sha256']),
                 'trusted runtime inventory pin mismatch')
        current = _snapshot(held[path])
        if pin['kind'] == 'raw':
            _require(current == facts[4], 'trusted runtime retained identity mismatch')
    # The record's own metadata is current held evidence, never its own digest.
    _require(_snapshot(held[record_path])[2] == item['size'], 'trusted runtime retained record size mismatch')
    ledger = validate_runtime_ledger(items, ledger_path, read_at, scope=scope, pin_bytes=pin_bytes,
        contract=contract if contract in BOUNDED_CONTRACTS else None,
        **(dict(execution=execution[0]) if contract in BOUNDED_PE_CONTRACTS else {}))
    modules = ()
    if contract in BOUNDED_CONTRACTS:
        # Read the module map through this independently retained reader too.
        from app.smoke.tts_bounded_runtime import validate_modules
        module_rows = json.loads(read_at(ledger_path, 0, pins[ledger_path]['size']))['modules']
        modules = validate_modules(module_rows, pins, ledger.searches)
    _require(searches == ledger.searches and native == ledger.native
             and set(dict(os_bindings)) == set(ledger.os_names), 'trusted runtime ledger profile mismatch')
    expected_unknown = tuple(_canonical(detail.record()) for detail in ledger.unknown_details)
    _require(len(expected_unknown) == len(set(expected_unknown)) and set(unknown) == set(expected_unknown)
             and len(unknown) == len(expected_unknown), 'trusted runtime UNKNOWN details mismatch')
    evidence = object.__new__(TrustedRuntimeEvidence)
    for key, value in dict(ledger=ledger, profile=scope, record_bytes=raw, plan_bytes=pin_bytes,
                           os_bindings=os_bindings, load_flags=LOAD_FLAGS,
                           execution_argv=execution[0], execution_cwd=execution[1],
                           execution_environment=execution[2], modules=modules).items():
        object.__setattr__(evidence, key, value)
    if scope == 'worker':
        evidence.check_execution((plan['interpreter'], *plan['argv']), plan['cwd'], plan['environment'])
    return evidence
