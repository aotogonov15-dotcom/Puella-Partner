"""Pinned, reviewed runtime evidence; never a new launch authority.

PE facts are derived from borrowed retained readers, without loading code. The
ledger accounts for every syntactic site, not a computed Python call graph.
Human source review, OS loader facts and real ABI evidence remain indispensable.
"""
from dataclasses import dataclass
import json
from pathlib import Path
import re
import struct


MAX_LEDGER = 32 * 1024 * 1024
MAX_SOURCE = 4 * 1024 * 1024
MAX_PE_TOTAL_READS = 250000
MAX_PE_TOTAL_BYTES = 128 * 1024 * 1024
RUNTIME_ROLES = frozenset({'interpreter', 'entry', 'source', 'dependency', 'dll'})
SEARCH_KINDS = frozenset({'module', 'data', 'metadata', 'plugin', 'dll'})


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _name(value):
    _require(type(value) is str and re.fullmatch(r'[A-Za-z0-9_+.-]+\.dll', value, re.I)
             and '..' not in value, 'plain DLL basename required')
    return value.lower()


DLL_NAMES = 'dll-only-v1'
PYD_NAMES = 'explicit-pyd-v1'


def dependency_name(value, policy=DLL_NAMES):
    """Syntax only; a name never supplies a binding or load authority."""
    _require(type(policy) is str and policy in {DLL_NAMES, PYD_NAMES}, 'PE dependency name policy refused')
    if policy == DLL_NAMES:return _name(value)
    _require(type(value) is str and re.fullmatch(r'[A-Za-z0-9_+.-]+\.(?:dll|pyd)', value, re.I)
             and '..' not in value, 'plain DLL basename required')
    return value.lower()


# Public diagnostics are identifiers from this table, never exception text.
PE_REASONS = {
    'PE dependency name policy refused': 'PE_NAME_POLICY',
    'PE use required': 'PE_USE_ARGUMENT', 'PE budget refused': 'PE_BUDGET_ARGUMENT',
    'PE range refused': 'PE_RANGE', 'PE short read': 'PE_SHORT_READ',
    'PE image read budget': 'PE_IMAGE_READ_BUDGET', 'PE image byte budget': 'PE_IMAGE_BYTE_BUDGET',
    'PE DOS header missing': 'PE_DOS_SIGNATURE', 'PE signature refused': 'PE_SIGNATURE',
    'PE AMD64 optional header required': 'PE_MACHINE_HEADER', 'PE machine refused': 'PE_MACHINE',
    'PE section count refused': 'PE_SECTION_COUNT', 'PE optional header refused': 'PE_OPTIONAL_HEADER',
    'PE machine/magic mismatch': 'PE_MAGIC', 'PE32+ required': 'PE_MAGIC',
    'PE directories refused': 'PE_DIRECTORIES', 'PE headers refused': 'PE_HEADERS',
    'PE section range refused': 'PE_SECTION_RANGE', 'PE RVA overlap': 'PE_RVA_OVERLAP',
    'PE raw overlap': 'PE_RAW_OVERLAP', 'PE unmapped/ambiguous RVA': 'PE_RVA_MAPPING',
    'PE string RVA refused': 'PE_STRING_RVA', 'PE string outside directory': 'PE_STRING_RANGE',
    'PE string unterminated/empty': 'PE_STRING_TERMINATOR', 'PE string refused': 'PE_STRING_ASCII',
    'PE thunk missing': 'PE_THUNK_MISSING', 'PE thunk limit': 'PE_THUNK_LIMIT',
    'PE directory incomplete': 'PE_IMPORT_DIRECTORY', 'PE import directory limit': 'PE_IMPORT_DIRECTORY_LIMIT',
    'PE delay VA/unknown flags refused': 'PE_DELAY_FLAGS', 'PE import terminator missing': 'PE_IMPORT_TERMINATOR',
    'PE export directory incomplete': 'PE_EXPORT_DIRECTORY', 'PE export directory limit': 'PE_EXPORT_DIRECTORY_LIMIT',
    'PE export limit': 'PE_EXPORT_FUNCTION_LIMIT', 'PE forwarder malformed': 'PE_FORWARDER',
    'PE forwarder symbol missing': 'PE_FORWARDER_SYMBOL', 'plain DLL basename required': 'PE_DLL_BASENAME',
    'PE export policy refused': 'PE_EXPORT_POLICY', 'PE export directory minimum': 'PE_EXPORT_DIRECTORY_MINIMUM',
    'PE export RVA range refused': 'PE_EXPORT_RVA_RANGE', 'PE export raw span refused': 'PE_EXPORT_RAW_SPAN',
}


class PeRefusal(ValueError):
    """Candidate-only facts. The default parser still raises plain ValueError."""
    def __init__(self, message, **numbers):
        super().__init__('PE refused')
        self.reason = PE_REASONS.get(message, 'UNKNOWN')
        self.numbers = numbers


@dataclass(frozen=True)
class PeEvidence:
    edges: tuple  # (import / delay / forwarder, lowercase DLL basename)
    symbols: tuple  # imported names/ordinals; not a dynamic-call proof
    machine: int = 0x8664
    magic: int = 0x20b


def inspect_pe(read_at, size, *, max_reads=100000, max_bytes=64 * 1024 * 1024, retained=False, diagnostics=False,
                eat_read=None, export_policy='size-limited-v1', name_policy=DLL_NAMES):
    """Bounded parser; default remains PE32+ AMD64 for execution/load.

    retained=True observes I386/PE32 or ARM64/PE32+ as well, with the same full
    structural/edge checks. It grants no load authority. Only the explicit v3
    contract may select it after deriving a file's retained-only use.

    read_at borrows the caller's reader; it owns no file/HANDLE. No LoadLibrary,
    subprocess, package import, recursive filesystem discovery or DLL execution.
    eat_read, if supplied, serves the SAME four-byte logical requests, with an
    exclusive end inside the EAT and current raw section. It must budget any
    physical prefetch separately and preserve every borrowed-reader check.
    raw-mapped-v1 is selected only by the separate v4 contract/candidate stage.
    It checks the declared export span using existing section metadata, without
    reading/allocating that span. This pure option grants no admission authority.
    """
    if type(diagnostics) is not bool:raise ValueError('PE diagnostic mode refused')
    def _require(condition, message, **numbers):
        if not condition:
            if diagnostics:raise PeRefusal(message, **numbers)
            raise ValueError(message)
    def dll_name(value):
        try:return dependency_name(value, name_policy)
        except ValueError:
            _require(False, 'plain DLL basename required')
    _require(type(export_policy) is str and export_policy in {'size-limited-v1','raw-mapped-v1'}, 'PE export policy refused')
    _require(type(name_policy) is str and name_policy in {DLL_NAMES, PYD_NAMES}, 'PE dependency name policy refused')
    _require(type(retained) is bool, 'PE use required')
    _require(type(max_reads) is int and 0 < max_reads <= 100000 and
             type(max_bytes) is int and 0 < max_bytes <= 64 * 1024 * 1024, 'PE budget refused')
    remaining = [max_reads, max_bytes]
    def read(offset, count, eat_end=None):
        _require(type(offset) is int and type(count) is int and
                 0 <= offset <= size and 0 <= count <= 1024 * 1024 and offset + count <= size,
                 'PE range refused')
        remaining[0] -= 1
        remaining[1] -= count
        if diagnostics:
            _require(remaining[0] >= 0, 'PE image read budget', observed=max_reads-remaining[0], limit_max=max_reads)
            _require(remaining[1] >= 0, 'PE image byte budget', observed=max_bytes-remaining[1], limit_max=max_bytes)
        else:
            _require(remaining[0] >= 0 and remaining[1] >= 0, 'PE total work budget exceeded')
        data = read_at(offset, count) if eat_end is None else eat_read(offset, count,
            min(eat_end,offset+remaining[1]+count))
        _require(type(data) is bytes and len(data) == count, 'PE short read')
        return data

    _require(read(0, 2) == b'MZ', 'PE DOS header missing')
    pe = struct.unpack('<I', read(60, 4))[0]
    _require(64 <= pe <= 1024 * 1024 and read(pe, 4) == b'PE\0\0', 'PE signature refused')
    machine, count, _, _, _, optional, _ = struct.unpack('<HHIIIHH', read(pe + 4, 20))
    allowed_machine = machine in {0x14c, 0x8664, 0xaa64} if retained else machine == 0x8664
    minimum = 224 if retained and machine == 0x14c else 240
    if diagnostics:
        _require(allowed_machine, 'PE machine refused', observed=machine)
        _require(0 < count <= 96, 'PE section count refused', observed=count, limit_min=1, limit_max=96)
        _require(minimum <= optional <= 4096, 'PE optional header refused', observed=optional, limit_min=minimum, limit_max=4096)
    else:
        _require(allowed_machine and 0 < count <= 96 and minimum <= optional <= 4096,
                 'PE AMD64 optional header required')
    header = read(pe + 24, optional)
    magic = struct.unpack_from('<H', header)[0]
    _require(magic == (0x10b if machine == 0x14c else 0x20b),
             'PE machine/magic mismatch' if retained else 'PE32+ required', observed=magic)
    directory_base, thunk_width = (96, 4) if machine == 0x14c else (112, 8)
    directories = struct.unpack_from('<I', header, directory_base - 4)[0]
    _require(14 <= directories <= 16 and directory_base + directories * 8 <= len(header), 'PE directories refused')
    header_size = struct.unpack_from('<I', header, 60)[0]
    _require(pe + 24 + optional + count * 40 <= header_size <= size, 'PE headers refused')
    sections = []
    for index in range(count):
        row = read(pe + 24 + optional + index * 40, 40)
        virtual_size, rva, length, offset = struct.unpack_from('<IIII', row, 8)
        extent = max(virtual_size, length)
        _require(extent and rva >= header_size and (not length or offset >= header_size)
                 and offset + length <= size,
                 'PE section range refused')
        _require(all(rva + extent <= a or a + b <= rva for a, b, _, _ in sections), 'PE RVA overlap')
        _require(not length or all(not d or offset + length <= c or c + d <= offset
                                  for _, _, c, d in sections), 'PE raw overlap')
        sections.append((rva, extent, offset, length))

    def mapped(rva, count, eat_remaining=None):
        matches = [(c + rva - a) for a, _, c, d in sections if a <= rva and rva + count <= a + d]
        _require(len(matches) == 1, 'PE unmapped/ambiguous RVA')
        if eat_read is not None and eat_remaining is not None:
            raw_end = next(c+d for a, _, c, d in sections if a <= rva and rva+count <= a+d)
            return read(matches[0], count, min(raw_end, matches[0]+eat_remaining))
        return read(matches[0], count)

    def string(rva, end=None):
        spans = [a + d - rva for a, _, _, d in sections if a <= rva < a + d]
        _require(len(spans) == 1, 'PE string RVA refused')
        count = min(4096, spans[0], 4096 if end is None else end - rva)
        _require(count > 0, 'PE string outside directory')
        # Most import names are short. Do not reread a 4 KiB tail for every
        # adjacent symbol. Each non-overlapping chunk still uses the same
        # bounded reader/budgets; long names may require more read calls.
        result = bytearray()
        offset, chunk = 0, 128
        while offset < count:
            length = min(chunk, count-offset)
            data = mapped(rva+offset, length)
            end_string = data.find(b'\0')
            if end_string >= 0:
                result.extend(data[:end_string])
                _require(bool(result), 'PE string unterminated/empty')
                _require(all(32 < c < 127 for c in result), 'PE string refused')
                return result.decode('ascii')
            result.extend(data)
            offset += length
            chunk *= 2
        _require(False, 'PE string unterminated/empty', limit_max=4096)

    edges, symbols = set(), set()

    def thunks(rva, dll):
        _require(rva != 0, 'PE thunk missing')
        for index in range(65536):
            value = struct.unpack('<I' if thunk_width == 4 else '<Q', mapped(rva + index * thunk_width, thunk_width))[0]
            if not value:
                return
            name = '#' + str(value & 0xffff) if value & (1 << (thunk_width * 8 - 1)) else string(value + 2)
            symbols.add(dll + '!' + name)
        _require(False, 'PE thunk limit', observed=65536, limit_max=65536)

    for slot, width, kind in ((1, 20, 'import'), (13, 32, 'delay')):
        rva, length = struct.unpack_from('<II', header, directory_base + slot * 8)
        _require(bool(rva) == bool(length), 'PE directory incomplete')
        if not rva:
            continue
        _require(width <= length <= 1024 * 1024, 'PE import directory limit', observed=length, limit_min=width, limit_max=1024*1024)
        terminated = False
        for offset in range(0, length - width + 1, width):
            row = mapped(rva + offset, width)
            if not any(row):
                terminated = True
                break
            values = struct.unpack('<' + 'I' * (width // 4), row)
            if kind == 'delay':
                _require(values[0] == 1, 'PE delay VA/unknown flags refused')
                name_rva, thunk = values[1], values[4]
            else:
                name_rva, thunk = values[3], values[0] or values[4]
            dll = dll_name(string(name_rva))
            edges.add((kind, dll))
            thunks(thunk, dll)
        _require(terminated, 'PE import terminator missing')

    rva, length = struct.unpack_from('<II', header, directory_base)
    _require(bool(rva) == bool(length), 'PE export directory incomplete')
    if rva:
        if export_policy == 'raw-mapped-v1':
            _require(length >= 40, 'PE export directory minimum', observed=length, limit_min=40)
            end = rva+length  # Half-open RVA interval; Python addition never wraps.
            _require(end <= 2**32, 'PE export RVA range refused', observed=end, limit_max=2**32)
            cursor = rva
            # At most 96 metadata intervals. RVA adjacency, not file-offset
            # adjacency, is required. Virtual zero-fill does not supply raw data.
            for start, _, _, raw_length in sorted(sections):
                stop = start+raw_length
                if stop <= cursor:continue
                if start > cursor:break
                cursor = min(end,stop)
                if cursor == end:break
            _require(cursor == end, 'PE export raw span refused', observed=length)
        else:
            _require(40 <= length <= 1024 * 1024, 'PE export directory limit', observed=length, limit_min=40, limit_max=1024*1024)
        row = mapped(rva, 40)
        functions, address = struct.unpack_from('<I', row, 20)[0], struct.unpack_from('<I', row, 28)[0]
        _require(functions <= 65536, 'PE export limit', observed=functions, limit_max=65536)
        for index in range(functions):
            target = struct.unpack('<I', mapped(address + index * 4, 4, (functions-index)*4))[0]
            if rva <= target < rva + length:
                forwarder = string(target, rva + length)
                _require('.' in forwarder, 'PE forwarder malformed')
                module, symbol = forwarder.rsplit('.', 1)
                _require(bool(symbol), 'PE forwarder symbol missing')
                if name_policy == PYD_NAMES:
                    # Only extensionless stems get the DLL default. An explicit
                    # .pyd stays .pyd; never invent foo.pyd.dll.
                    if '.' not in module:module += '.dll'
                    edges.add(('forwarder', dll_name(module)))
                else:
                    edges.add(('forwarder', dll_name(module if module.lower().endswith('.dll') else module + '.dll')))
    return PeEvidence(tuple(sorted(edges)), tuple(sorted(symbols)), machine, magic)


def worker_ledger_path(plan):
    root = Path(plan['root'])
    return root.with_name(root.name + '.worker-runtime.json')


@dataclass(frozen=True)
class RuntimeUnknown:
    """Concrete unresolved subject derived beside the original UNKNOWN result."""
    category: str
    profile: str
    source_path: Path | None = None
    source_sha256: str | None = None
    site: int | None = None
    native_path: Path | None = None
    os_name: str | None = None

    def record(self):
        return dict(category=self.category, profile=self.profile,
                    source_path=str(self.source_path) if self.source_path is not None else None,
                    source_sha256=self.source_sha256, site=self.site,
                    native_path=str(self.native_path) if self.native_path is not None else None,
                    os_name=self.os_name)


@dataclass(frozen=True)
class RuntimeLedger:
    native: frozenset
    searches: frozenset
    bindings: tuple
    unknown: tuple
    pe: tuple
    scope: str
    pins: tuple  # Immutable (path, size, hash), from the independently held pins.
    ledger_path: Path
    os_names: tuple
    unknown_details: tuple = ()
    name_policy: str = DLL_NAMES

    def require_closed(self):
        _require(not self.unknown, 'runtime dependency evidence UNKNOWN')
        return self

    def resolve_dll(self, name):
        """Resolve to an exact pinned name, NEVER pass a bare name to a loader.

        This does not itself load anything or override Windows transitive search.
        Duplicate basenames are rejected during validation, not selected by order.
        """
        key = dependency_name(name, self.name_policy)
        matches = [path for dll, path in self.bindings if dll == key]
        _require(len(matches) == 1, 'undeclared DLL resolution')
        return matches[0]

    def correlate_loader_evidence(self, held, evidence, *, binding):
        """Offline record correlation only; NEVER removes a require_closed gate.

        held is an independent caller-supplied same-HANDLE snapshot mapping, not
        something recovered from evidence. No observer/HANDLE is created here.
        """
        from app.smoke.tts_loader_evidence import correlate
        return correlate(self, held, evidence, binding=binding)


def validate_runtime_ledger(items, ledger_path, read_at, *, scope, pin_bytes=None, contract=None, execution=None):
    """Validate against the SAME held/hash-checked inventory, independently.

    read_at(path, offset, count) must borrow this scope's retained handles.
    Returns evidence, not source authority; callers must require_closed before
    third-party import/start. OS/API-set and unresolved dynamic work stay UNKNOWN.
    """
    _require(scope in {'parent', 'worker'}, 'runtime ledger scope refused')
    from app.smoke.tts_source_pin import lexical_path
    from app.smoke.tts_dependency_audit import inspect_python
    pins = {lexical_path(p['path']): p for p in items}
    _require(len(pins) == len(items), 'duplicate runtime pin')
    ledger_path = lexical_path(ledger_path)
    item = pins.get(ledger_path)
    _require(item is not None and item['kind'] == 'raw' and item['role'] == 'dependency'
             and 0 < item['size'] <= MAX_LEDGER, 'pinned runtime ledger missing')
    raw = read_at(ledger_path, 0, item['size'])
    data = json.loads(raw)
    _require(json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode() == raw,
             'canonical runtime ledger required')
    pyd_names = contract == 'personal-local-bounded-runtime-v5'
    mapped_exports = contract in {'personal-local-bounded-runtime-v4','personal-local-bounded-runtime-v5'}
    retained_pe = contract in {'personal-local-bounded-runtime-v3','personal-local-bounded-runtime-v4','personal-local-bounded-runtime-v5'}
    bounded = contract in {'personal-local-bounded-runtime-v2', 'personal-local-bounded-runtime-v3','personal-local-bounded-runtime-v4','personal-local-bounded-runtime-v5'}
    _require(contract is None or bounded, 'runtime ledger contract refused')
    site_field = 'modules' if bounded else 'sites'
    version = ('puella-bounded-runtime-ledger-v5' if pyd_names else 'puella-bounded-runtime-ledger-v4' if mapped_exports else
               'puella-bounded-runtime-ledger-v3' if retained_pe else
               'puella-bounded-runtime-ledger-v2' if bounded else 'puella-runtime-ledger-v1')
    _require(type(data) is dict and set(data) == {'version', 'scope', 'files', site_field, 'searches', 'os', 'dynamic'} | ({'dll_bindings'} if bounded else set())
             and data['version'] == version and data['scope'] == scope,
             'runtime ledger contract mismatch')
    for field in ('files', site_field, 'searches', 'os', 'dynamic'):
        _require(type(data[field]) is list, 'runtime ledger list required')
    paths, native, python = set(), set(), set()
    for record in data['files']:
        _require(type(record) is dict and set(record) == {'path', 'kind', 'reason'} and
                 type(record['reason']) is str and bool(record['reason'].strip()), 'file evidence required')
        path = lexical_path(record['path'])
        _require(path in pins and path != ledger_path and path not in paths, 'runtime file outside pins/duplicate')
        expected = ('python' if path.suffix.lower() in {'.py', '.pyi'} else 'native'
                    if path.suffix.lower() in {'.dll', '.pyd', '.exe'} or pins[path]['role'] in {'dll', 'interpreter'}
                    else 'metadata' if any(p.endswith('.dist-info') for p in path.parts) else 'data')
        _require(record['kind'] == expected, 'runtime file classification mismatch')
        paths.add(path)
        if expected == 'native': native.add(path)
        if expected == 'python': python.add(path)
    _require(bool(paths) and paths == set(pins) - {ledger_path}, 'runtime ledger file coverage mismatch')
    searches = set()
    for record in data['searches']:
        _require(type(record) is dict and set(record) == {'path', 'kind', 'reason'} and
                 record['kind'] in SEARCH_KINDS and type(record['reason']) is str and record['reason'].strip(),
                 'search evidence required')
        path = lexical_path(record['path'])
        key = (record['kind'], path)
        _require(key not in searches and any(path in p.parents for p in paths), 'search outside runtime pins/duplicate')
        searches.add(key)
    if not bounded:
        _require({p.parent for p in native} <= {p for k, p in searches if k == 'dll'}, 'native search root missing')
    expected_sites = set()
    for path in (() if bounded else sorted(python)):
        _require(pins[path]['size'] <= MAX_SOURCE, 'source evidence size limit')
        size = pins[path]['size']
        if pins[path]['kind'] == 'seal':
            from app.smoke.tts_source_pin import normalized_source
            _require(type(pin_bytes) is bytes, 'source binding required')
            # Existing check_item already verified the active literal on this
            # exact held file. Inspect normalized source, not a truncated active
            # source whose embedded canonical plan may be megabytes long.
            active_size = size - len(b'None') + len(repr(pin_bytes).encode('ascii'))
            source = normalized_source(read_at(path, 0, active_size), pin_bytes, require_active=True)
        else:
            source = read_at(path, 0, size)
        facts = inspect_python(source)
        # Deterministic occurrence within the source-hash-bound syntax ledger.
        # Same-line same-name calls/imports MUST NOT collapse into one set row.
        expected_sites.update((path, index, s.line, s.kind, s.target, s.deferred)
                              for index, s in enumerate(facts.sites))
    observed, unknown, unknown_details = set(), [], []
    for record in (() if bounded else data['sites']):
        _require(type(record) is dict and set(record) == {'path', 'site', 'line', 'kind', 'target', 'deferred', 'phase',
                  'state', 'requires', 'reason'}, 'source site evidence malformed')
        path = lexical_path(record['path'])
        _require(type(record['line']) is int and type(record['site']) is int and type(record['deferred']) is bool and
                 record['state'] in {'reviewed', 'excluded', 'unknown'} and type(record['requires']) is list and
                 all(type(record[k]) is str and record[k].strip() for k in ('phase', 'reason')), 'source site evidence required')
        key = (path, record['site'], record['line'], record['kind'], record['target'], record['deferred'])
        _require(key in expected_sites and key not in observed, 'unmatched/duplicate source site')
        _require(all(lexical_path(p) in paths for p in record['requires']), 'site dependency outside runtime pins')
        if record['state'] == 'unknown':
            unknown.append('source-site')
            unknown_details.append(RuntimeUnknown('source-site', scope, path, pins[path]['sha256'], record['site']))
        observed.add(key)
    _require(observed == expected_sites, 'runtime source site coverage mismatch')
    if bounded:
        from app.smoke.tts_bounded_runtime import validate_modules
        validate_modules(data['modules'], pins, searches)
    dynamic = set()
    for record in data['dynamic']:
        _require(type(record) is dict and set(record) == {'path', 'state', 'reason'} and
                 record['state'] in {'reviewed', 'unknown'} and type(record['reason']) is str and record['reason'].strip(),
                 'native dynamic review required')
        path = lexical_path(record['path'])
        _require(path in native and path not in dynamic, 'native dynamic review mismatch')
        dynamic.add(path)
        if record['state'] == 'unknown':
            unknown.append('native-dynamic')
            unknown_details.append(RuntimeUnknown('native-dynamic', scope, native_path=path))
    _require(dynamic == native, 'native dynamic review missing')
    bindings = {}
    if bounded:
        from app.smoke.tts_bounded_runtime import validate_dll_bindings
        bindings = validate_dll_bindings(data['dll_bindings'], pins, native, data['modules'], searches, pyd=pyd_names)
    else:
        for path in native:
            if path.suffix.lower() == '.dll':
                name = _name(path.name)
                _require(name not in bindings, 'ambiguous DLL basename')
                bindings[name] = path
    os_names = set()
    for record in data['os']:
        _require(type(record) is dict and set(record) == {'name', 'reason'} and
                 type(record['reason']) is str and record['reason'].strip(), 'OS dependency evidence required')
        name = _name(record['name'])
        _require(name not in bindings and name not in os_names, 'ambiguous OS DLL')
        os_names.add(name)
        unknown.append('OS-loader')  # No synthetic/offline assertion can certify this host.
        unknown_details.append(RuntimeUnknown('OS-loader', scope, os_name=name))
    pe = []
    uses = None
    if retained_pe:
        from app.smoke.tts_bounded_runtime import pe_uses
        _require(type(execution) is tuple and execution and type(execution[0]) is str,
                 'retained PE requires exact execution context')
        executables = {lexical_path(execution[0])} | {p for p in native if pins[p]['role'] == 'interpreter'}
        uses = pe_uses(native, data['modules'], bindings, searches, executables)
    remaining = [MAX_PE_TOTAL_READS, MAX_PE_TOTAL_BYTES]  # Aggregate, not per DLL.
    def read_pe(path, offset, count):
        remaining[0] -= 1
        remaining[1] -= count
        _require(remaining[0] >= 0 and remaining[1] >= 0, 'runtime PE total work budget exceeded')
        return read_at(path, offset, count)
    for path in sorted(native):
        options = dict(retained=uses[path]['use'] == 'retained') if uses is not None else {}
        if mapped_exports:options['export_policy'] = 'raw-mapped-v1'
        if pyd_names:options['name_policy'] = PYD_NAMES
        facts = inspect_pe(lambda offset, count: read_pe(path, offset, count), pins[path]['size'], **options)
        _require(all(name in bindings or name in os_names for _, name in facts.edges), 'unresolved PE dependency')
        pe.append((path, facts))
    if native:
        # Windows can resolve transitive imports via already-loaded modules,
        # API sets, KnownDLLs, SxS and search order. There is currently NO verified
        # host-loader witness in this contract. JSON "reviewed" cannot supply it.
        unknown.append('windows-loader-context')
        unknown_details.extend(RuntimeUnknown('windows-loader-context', scope, native_path=path)
                               for path in sorted(native))
    return RuntimeLedger(frozenset(native), frozenset(searches), tuple(sorted(bindings.items())),
                         tuple(sorted(unknown)), tuple(pe), scope,
                         tuple(sorted((p, v['size'], v['sha256']) for p, v in pins.items())),
                          ledger_path, tuple(sorted(os_names)), tuple(unknown_details), PYD_NAMES if pyd_names else DLL_NAMES)


def worker_runtime_inspector(plan, *, accept=lambda ledger: None, held=lambda: None):
    """Use in BOTH creator preparation and child custody; no cross-process cache."""
    items = [p for p in plan['files'] if p['role'] in RUNTIME_ROLES]
    from app.smoke.tts_real_entry import canonical
    pin_bytes = canonical(plan)
    def inspect(read_at):
        if plan.get('version') == 6:
            from app.smoke.tts_runtime_trust import validate_runtime_contract, validate_trusted_runtime
            record = validate_runtime_contract(plan)
            evidence = validate_trusted_runtime(items, record, read_at, scope='worker',
                                                pin_bytes=pin_bytes, held=held())
            accept(evidence)
            return
        ledger = validate_runtime_ledger(items, worker_ledger_path(plan), read_at,
                                        scope='worker', pin_bytes=pin_bytes).require_closed()
        accept(ledger)
    return inspect
