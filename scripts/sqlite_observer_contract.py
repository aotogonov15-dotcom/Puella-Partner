"""固定 SQLite 観測候補の純粋な入力契約。I/O や実行認可は持たない。

受理は、別途レビューされた bytes と値が一致したことだけを表す。署名、
製品承認、live HANDLE の保持、依存閉包、Windows loader/ABI の証明ではない。
実 pin はこのモジュール内で取得・補完せず、未知のままでは受理しない。
"""
from dataclasses import dataclass
import hashlib
import json
from pathlib import PureWindowsPath
import re


VERSION = 'puella-sqlite-observer-v1'
MAX_MANIFEST_BYTES = 32 * 1024
MAX_REQUESTS = 4
MAX_SQLITE_DEPENDENCIES = 128
MAX_FILE_BYTES = 32 * 1024 * 1024
TIMEOUT_SECONDS = 180
SETTLE_TIMEOUT_SECONDS = 10
CANONICAL_PYTHON_ROOT = PureWindowsPath(
    'C:/Users/aotog/AppData/Roaming/uv/python/cpython-3.10.20-windows-x86_64-none'
).as_posix()
PYTHON_PATH = CANONICAL_PYTHON_ROOT + '/python.exe'
SQLITE_PATH = CANONICAL_PYTHON_ROOT + '/DLLs/sqlite3.dll'
# Host 01 is consumed and immutable. These are unexecuted future candidates.
EVIDENCE_ROOT = 'C:/onseiAi/Puella-Partner/outputs/wlb-host-02'
FIXTURE_ROOT = 'C:/onseiAi/PP-WlbHost-02'


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _keys(value, fields):
    _require(type(value) is dict and set(value) == set(fields), 'exact manifest fields required')


def _hex(value, digits, label):
    _require(type(value) is str and re.fullmatch('[0-9a-f]{%d}' % digits, value)
             and int(value, 16) != 0, label + ' refused')
    return value


def _positive(value, label):
    _require(type(value) is int and 0 < value < 2**64, label + ' refused')
    return value


def _fixed_path(value, expected):
    # No filesystem resolution: aliases, case/separator alternatives and ADS are
    # intentionally not accepted as substitutes for the reviewed spelling.
    _require(type(value) is str and value == expected
             and PureWindowsPath(value).as_posix() == expected, 'fixed canonical path required')
    return value


@dataclass(frozen=True)
class RequestSpec:
    target: str
    flags: int
    release_before: bool
    expected_negative: bool


# release_before requires releasing only the successful refs of earlier steps.
# expected_negative concerns A-only ledger correlation, not a required load error.
# No process-wide search directory is added. The final absolute B request uses
# DLL_LOAD_DIR for B's own transitive dependencies, never a bare-name fallback.
REQUESTS = (
    RequestSpec('A/sqlite3.dll', 0x900, False, False),
    RequestSpec('sqlite3.dll', 0x800, False, False),
    RequestSpec('A/sqlite3.dll', 0x900, True, False),
    RequestSpec('B/sqlite3.dll', 0x900, True, True),
)


@dataclass(frozen=True)
class FilePin:
    path: str
    size: int
    sha256: str
    identity: tuple


@dataclass(frozen=True)
class SQLiteContract:
    commit: str
    python: FilePin
    sqlite: FilePin
    sqlite_dependencies: tuple
    evidence_root: str
    fixture_root: str
    requests: tuple
    timeout_seconds: int
    settle_timeout_seconds: int
    manifest_sha256: str


def _pin(value, expected_path):
    _keys(value, {'path', 'size', 'sha256', 'identity'})
    path = _fixed_path(value['path'], expected_path)
    size = _positive(value['size'], 'pin size')
    _require(size <= MAX_FILE_BYTES, 'bounded public runtime file required')
    digest = _hex(value['sha256'], 64, 'pin SHA256')
    identity = value['identity']
    _require(type(identity) is list and len(identity) == 2, 'pin identity required')
    volume = _positive(identity[0], 'pin volume')
    file_id = _hex(identity[1], 32, 'pin FILE_ID_128')
    return FilePin(path, size, digest, (volume, file_id))


def _dependencies(value):
    _require(type(value) is list and 0 < len(value) <= MAX_SQLITE_DEPENDENCIES,
             'reviewed SQLite static dependencies required')
    result = []
    for edge in value:
        _keys(edge, {'kind', 'name'})
        kind, name = edge['kind'], edge['name']
        _require(type(kind) is str and kind in {'import', 'delay', 'forwarder'},
                 'SQLite dependency kind refused')
        _require(type(name) is str and len(name) <= 128
                 and re.fullmatch(r'[a-z0-9_+.-]+\.dll', name) and '..' not in name,
                 'canonical SQLite dependency basename required')
        result.append((kind, name))
    _require(result == sorted(set(result)), 'sorted unique SQLite dependencies required')
    return tuple(result)


def _requests(value):
    _require(type(value) is list and len(value) == MAX_REQUESTS, 'four fixed requests required')
    for supplied, fixed in zip(value, REQUESTS):
        _keys(supplied, {'target', 'flags'})
        _require(type(supplied['target']) is str and supplied['target'] == fixed.target
                 and type(supplied['flags']) is int and supplied['flags'] == fixed.flags,
                 'fixed request target/flags required')
    return REQUESTS


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, 'duplicate JSON field refused')
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError('non-finite JSON constant refused')


def parse_contract(raw, *, reviewed_sha256, expected_commit):
    """構造と独立に渡されたレビュー SHA/commit を照合し、不変値を返す。

    呼出側が review 値を raw 自身から逆算してよいという意味ではない。
    本関数は review 入力の来歴を認証せず、承認状態や実行 gate を返さない。
    SQLite の静的 edge 集合は必須だが、その正確性・完全性を取得する I/O はない。
    """
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_MANIFEST_BYTES, 'manifest byte bound refused')
    reviewed_sha256 = _hex(reviewed_sha256, 64, 'independent reviewed SHA256')
    expected_commit = _hex(expected_commit, 40, 'independent expected commit')
    _require(hashlib.sha256(raw).hexdigest() == reviewed_sha256, 'reviewed manifest SHA256 mismatch')
    try:
        data = json.loads(raw.decode('ascii'), object_pairs_hook=_unique_object,
                          parse_constant=_invalid_constant)
        canonical = json.dumps(data, sort_keys=True, separators=(',', ':'),
                               ensure_ascii=True, allow_nan=False).encode('ascii')
    except (UnicodeError, ValueError, RecursionError, OverflowError) as exc:
        raise ValueError('manifest JSON refused') from exc
    _require(raw == canonical, 'canonical manifest bytes required')
    _keys(data, {'version', 'commit', 'python', 'sqlite', 'sqlite_dependencies',
                 'evidence_root', 'fixture_root', 'requests', 'timeout_seconds', 'settle_timeout_seconds'})
    _require(type(data['version']) is str and data['version'] == VERSION, 'manifest version refused')
    commit = _hex(data['commit'], 40, 'manifest commit')
    _require(commit == expected_commit, 'manifest commit mismatch')
    python = _pin(data['python'], PYTHON_PATH)
    sqlite = _pin(data['sqlite'], SQLITE_PATH)
    _require(python.identity != sqlite.identity, 'distinct Python/SQLite identities required')
    dependencies = _dependencies(data['sqlite_dependencies'])
    evidence = _fixed_path(data['evidence_root'], EVIDENCE_ROOT)
    fixtures = _fixed_path(data['fixture_root'], FIXTURE_ROOT)
    requests = _requests(data['requests'])
    for field, fixed in (('timeout_seconds', TIMEOUT_SECONDS),
                         ('settle_timeout_seconds', SETTLE_TIMEOUT_SECONDS)):
        _require(type(data[field]) is int and data[field] == fixed, 'fixed timeout required')
    return SQLiteContract(commit, python, sqlite, dependencies, evidence, fixtures,
                          requests, TIMEOUT_SECONDS, SETTLE_TIMEOUT_SECONDS, reviewed_sha256)


def require_pin_matches(reviewed, measured):
    """独立に測定された source pin と review pin の厳密一致だけを要求する。

    測定や保持を実装せず、review pin を measured の値で埋め戻さない。
    caller が同じ値を自己申告しただけでは provenance の証明にならない。
    """
    for pin in (reviewed, measured):
        _require(type(pin) is FilePin and pin.path in (PYTHON_PATH, SQLITE_PATH), 'source FilePin required')
        _require(type(pin.identity) is tuple, 'immutable pin identity required')
        _pin({'path': pin.path, 'size': pin.size, 'sha256': pin.sha256,
              'identity': list(pin.identity)}, pin.path)
    _require(reviewed == measured, 'independent runtime pin mismatch')
