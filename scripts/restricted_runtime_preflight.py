"""Fixed public observation 02. No I/O/native calls when imported.

Only CPython stdlib executes before the pinned manifest/owner checks. The
caller pins this source, interpreter and manifest; no .ps1 is read/evaluated.
This is an observation launcher, never a TTS/source activation authority.
"""
import hashlib
import json
import os
from pathlib import Path
import sys

REPO = Path('C:/onseiAi/Puella-Partner')
BUNDLE = REPO/'outputs/restricted-runtime-preflight-plan02'
OUTPUT = REPO/'outputs/public-runtime-bounded-02'
ENTRY = REPO/'scripts/restricted_runtime_preflight.py'
PYTHON = Path('C:/Users/aotog/AppData/Roaming/uv/python/cpython-3.10.20-windows-x86_64-none/python.exe')
GIT = Path('C:/Program Files/Git/cmd/git.exe')
BRANCH = 'codex/current-v2-bounded-real-llm-prep'
ORIGIN_MAIN = '09bc549267a33dda074665cae6e58fb34c9d8365'
ORIGIN = 'https://github.com/aotogonov15-dotcom/Puella-Partner.git'
ALLOWED = (
    '%SystemDrive%/ProgramData/Microsoft/Windows/Caches/cversions.2.db',
    '%SystemDrive%/ProgramData/Microsoft/Windows/Caches/{6AF0698E-D558-4F6E-9B3C-3716689AF493}.2.ver0x0000000000000001.db',
    '%SystemDrive%/ProgramData/Microsoft/Windows/Caches/{A49919B2-3F19-49C4-BB07-86D81D9376AB}.2.ver0x0000000000000001.db',
    '%SystemDrive%/ProgramData/Microsoft/Windows/Caches/{DDF571F2-BE98-426D-8288-1A9A39C3FDA2}.2.ver0x0000000000000001.db',
    'scripts/phase_d_prepare_local_manifest.py')
CHANGED = ('scripts/sqlite_observer_native.py', 'tests/test_sqlite_loader_observer.py')
SCOPE_SHA = 'd03d3bcda32ff1fdb282f06d0c98d3b19541900aff0ba713c742754d93a4d3d4'
PLAN_SHA = '306f4b75a440aea2a32e1ebf9cfa6123e9ad5f936943f67878f6e9dc3b810cd6'
OLD_SHA = '63afa068cf9b1bb74d311f5084cc75c4c5492c6e3e817d9e1f70e2a7d33a27fb'
RUNTIME = ((str(PYTHON), 'f6b63c94be28804775ed65c067c51fa0c076d35fb091ebca04841252a2201ea5'),
           (str(PYTHON.parent/'python310.dll'), '0aca066bafb92dac1b0d301dfe38e9f7aec75e1d5fb580b01e2b912b8bc4fba2'))


class Refused(RuntimeError):
    pass


def require(value):
    if not value:
        raise Refused('fixed public observation refused')


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def sha(value):
    return type(value) is str and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode()


def no_reparse(path):
    import stat
    for ancestor in (path, *path.parents):
        try:
            info = ancestor.lstat()
        except FileNotFoundError:
            require(ancestor == path)
            continue
        require(not stat.S_ISLNK(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400)


def read_small(path, maximum=16*1024**2):
    no_reparse(path)
    with path.open('rb') as stream:
        data = stream.read(maximum+1)
    require(len(data) <= maximum)
    return data


def file_hash(path):
    no_reparse(path)
    result = hashlib.sha256()
    with path.open('rb') as stream:
        require(os.fstat(stream.fileno()).st_size <= 2*1024**3)
        total = 0
        while True:
            block = stream.read(1024**2)
            if not block:
                break
            total += len(block)
            require(total <= 2*1024**3)
            result.update(block)
    return result.hexdigest()


def validate_manifest(raw, expected, entry_sha):
    require(sha(expected) and sha(entry_sha) and digest(raw) == expected)
    m = json.loads(raw)
    require(canonical(m) == raw and set(m) == {'version', 'commit', 'entry_sha256', 'pins'})
    require(m['version'] == 'restricted-public-preflight02-v1' and m['entry_sha256'] == entry_sha)
    require(type(m['commit']) is str and len(m['commit']) == 40 and all(c in '0123456789abcdef' for c in m['commit']))
    require(type(m['pins']) is list and 1 <= len(m['pins']) <= 512)
    pins = {}
    for row in m['pins']:
        require(type(row) is list and len(row) == 2 and type(row[0]) is str and sha(row[1]))
        name = row[0]
        require(name and '\\' not in name and ':' not in name and not name.startswith('/')
                and all(p not in {'', '.', '..', '.git'} for p in name.split('/')))
        require(name.startswith(('app/', 'scripts/', 'tests/')) or name in ALLOWED
                or name in {'outputs/restricted-runtime-preflight-plan02/scope.json',
                            'outputs/restricted-runtime-preflight-plan02/runtime-plan.json',
                            'outputs/final-runtime-preflight-plan01/run-approved.ps1'})
        require(name not in pins)
        pins[name] = row[1]
    require(pins.get('scripts/restricted_runtime_preflight.py') == entry_sha)
    require(pins.get('outputs/restricted-runtime-preflight-plan02/scope.json') == SCOPE_SHA)
    require(pins.get('outputs/restricted-runtime-preflight-plan02/runtime-plan.json') == PLAN_SHA)
    require(pins.get('outputs/final-runtime-preflight-plan01/run-approved.ps1') == OLD_SHA)
    require(set(ALLOWED) | set(CHANGED) | {'scripts/trusted_runtime_preflight.py', 'scripts/observe_worker_verification.py',
            'scripts/native_test_guard.py'} <= pins.keys())
    return m


def validate_authorization(raw, expected, manifest_sha, entry_sha):
    require(sha(expected) and digest(raw) == expected)
    a = json.loads(raw)
    require(canonical(a) == raw and set(a) == {'version', 'owner_sid_sha256', 'manifest_sha256', 'entry_sha256'})
    require(a['version'] == 'public-preflight02-owner-v1' and sha(a['owner_sid_sha256']))
    require(a['manifest_sha256'] == manifest_sha and a['entry_sha256'] == entry_sha)
    return a['owner_sid_sha256']


def bindings(entry_sha, manifest_sha, auth_sha):
    require(file_hash(ENTRY) == entry_sha)
    manifest = validate_manifest(read_small(BUNDLE/'launch.json'), manifest_sha, entry_sha)
    owner_hash = validate_authorization(read_small(BUNDLE/'owner-authorization.json'), auth_sha, manifest_sha, entry_sha)
    return manifest, owner_hash


def check_identity(api, owner_hash):
    """No SID in exceptions/logs. Acquired handles have one close attempt each."""
    require(sha(owner_hash))
    handles = []
    primary = None
    try:
        thread = api.open_thread()
        if thread is not None:
            handles.append(thread)
            raise Refused('thread token refused')
        process = api.open_process()
        require(process is not None)
        handles.append(process)
        sid, admin, elevated, container, token_type = api.facts(process)
        require(sid != 'S-1-5-18' and digest(sid.encode('utf-8')) == owner_hash)
        require(admin is False and elevated == 0 and container == 0 and token_type == 1)
    except BaseException as error:
        primary = error
    close_failed = False
    for handle in reversed(handles):
        try:
            if api.close(handle) is not True:
                close_failed = True
        except BaseException:
            close_failed = True
    if close_failed:
        # Do not retry/forget an unknown release; no child can follow this call.
        error = Refused('token release UNKNOWN')
        error.release_unknown, error.primary = True, primary
        raise error from primary
    if primary is not None:
        raise primary


class WinTokenApi:
    """Self-token query only; constructed only after fixed owner authorization.

    No impersonation/ACL/credential API, SID allocation or token duplication.
    TOKEN_GROUPS enabled Administrators membership matches the old role check.
    """
    def __init__(self, libraries=None):
        import ctypes as c
        from ctypes import wintypes as w
        self.c, self.w = c, w
        if libraries is None:
            libraries = (c.WinDLL('C:/Windows/System32/kernel32.dll', use_last_error=True),
                         c.WinDLL('C:/Windows/System32/advapi32.dll', use_last_error=True))
        self.k, self.a = libraries
        self.live_tokens = set()
        specs = ((self.k, 'GetCurrentProcess', [], w.HANDLE), (self.k, 'GetCurrentThread', [], w.HANDLE),
                 (self.k, 'CloseHandle', [w.HANDLE], w.BOOL),
                 (self.a, 'OpenThreadToken', [w.HANDLE, w.DWORD, w.BOOL, c.POINTER(w.HANDLE)], w.BOOL),
                 (self.a, 'OpenProcessToken', [w.HANDLE, w.DWORD, c.POINTER(w.HANDLE)], w.BOOL),
                 (self.a, 'GetTokenInformation', [w.HANDLE, c.c_int, w.LPVOID, w.DWORD, c.POINTER(w.DWORD)], w.BOOL))
        for lib, name, args, result in specs:
            fn = getattr(lib, name)
            fn.argtypes, fn.restype = args, result

    def open_thread(self):
        token = self.w.HANDLE()
        if not self.a.OpenThreadToken(self.k.GetCurrentThread(), 8, True, self.c.byref(token)):
            require(self.c.get_last_error() == 1008)  # ERROR_NO_TOKEN only
            return None
        require(bool(token.value))
        self.live_tokens.add(token.value)
        return token.value

    def open_process(self):
        token = self.w.HANDLE()
        require(self.a.OpenProcessToken(self.k.GetCurrentProcess(), 8, self.c.byref(token)) and token.value)
        self.live_tokens.add(token.value)
        return token.value

    def info(self, token, kind):
        size = self.w.DWORD()
        ok = self.a.GetTokenInformation(token, kind, None, 0, self.c.byref(size))
        require(not ok and self.c.get_last_error() == 122 and 1 <= size.value <= 128*1024)
        buffer = self.c.create_string_buffer(size.value)
        capacity = size.value
        require(self.a.GetTokenInformation(token, kind, buffer, capacity, self.c.byref(size)) and 1 <= size.value <= capacity)
        return buffer, size.value

    def sid(self, buffer, size, address):
        import struct
        offset = address - self.c.addressof(buffer)
        require(0 <= offset <= size-8)
        raw = buffer.raw[:size]
        revision, count = raw[offset], raw[offset+1]
        require(revision == 1 and count <= 15 and offset+8+4*count <= size)
        authority = int.from_bytes(raw[offset+2:offset+8], 'big')
        parts = struct.unpack_from('<'+'I'*count, raw, offset+8)
        return 'S-%d-%d%s' % (revision, authority, ''.join('-%d' % p for p in parts))

    def number(self, token, kind):
        buffer, size = self.info(token, kind)
        require(size == 4)
        return int.from_bytes(buffer.raw[:4], 'little')

    def facts(self, token):
        c, w = self.c, self.w
        class Group(c.Structure):
            _fields_ = [('sid', c.c_void_p), ('attributes', w.DWORD)]
        class Groups(c.Structure):
            _fields_ = [('count', w.DWORD), ('rows', Group*1)]
        user, size = self.info(token, 1)
        require(size >= c.sizeof(Group))
        owner = self.sid(user, size, Group.from_buffer(user).sid or 0)
        groups, size = self.info(token, 2)
        require(size >= Groups.rows.offset)
        count = w.DWORD.from_buffer(groups).value
        require(count <= 2048 and Groups.rows.offset+count*c.sizeof(Group) <= size)
        admin = False
        for i in range(count):
            row = Group.from_buffer(groups, Groups.rows.offset+i*c.sizeof(Group))
            if row.attributes & 4 and self.sid(groups, size, row.sid or 0) == 'S-1-5-32-544':
                admin = True
        return owner, admin, self.number(token, 20), self.number(token, 29), self.number(token, 8)

    def close(self, handle):
        result = bool(self.k.CloseHandle(handle))
        if result:
            self.live_tokens.discard(handle)
        return result


def check_repo(commit, read=None):
    if read is None:
        import subprocess
        no_reparse(GIT)
        def read(args, missing=False):
            result = subprocess.run([str(GIT), '-C', str(REPO), *args], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, shell=False)
            if missing and result.returncode == 1 and not result.stdout:
                return []
            require(result.returncode == 0)
            return result.stdout.decode('utf-8', errors='strict').splitlines()
    require(read(['rev-parse', '--show-toplevel']) == [str(REPO).replace('\\', '/')])
    require(read(['branch', '--show-current']) == [BRANCH] and read(['rev-parse', 'HEAD']) == [commit])
    require(not read(['diff', '--cached', '--name-only', '--no-ext-diff']))
    require(set(read(['diff', '--name-only', '--no-ext-diff'])) == set(CHANGED))
    require(sorted(read(['ls-files', '--others', '--exclude-standard', '--full-name'])) == sorted(ALLOWED))
    require(read(['rev-parse', '--verify', 'refs/remotes/origin/main']) == [ORIGIN_MAIN])
    require(read(['for-each-ref', '--format=%(upstream)', 'refs/heads/'+BRANCH]) == [''])
    require(read(['remote']) == ['origin'])
    require(read(['config', '--name-only', '--get-regexp', r'^remote\..*\.(url|pushurl)$'], True) == ['remote.origin.url'])
    require(read(['config', '--get-all', 'remote.origin.url']) == [ORIGIN])
    require(not read(['config', '--get-all', 'remote.origin.pushurl'], True))
    require(read(['remote', 'get-url', '--all', 'origin']) == [ORIGIN])
    require(read(['remote', 'get-url', '--push', '--all', 'origin']) == [ORIGIN])
    for key in ('branch.'+BRANCH+'.remote', 'branch.'+BRANCH+'.pushRemote', 'branch.'+BRANCH+'.merge', 'remote.pushDefault', 'push.default'):
        require(not read(['config', '--get-all', key], True))
    require(not read(['config', '--name-only', '--get-regexp', r'^url\..*\.(insteadOf|pushInsteadOf)$'], True))


def check_runtime():
    for path, expected in RUNTIME:
        require(file_hash(Path(path)) == expected)


def check_pins(manifest):
    for name, expected in manifest['pins']:
        require(file_hash(REPO/name) == expected)
    require(b'\n_APPROVED_REAL_PIN = None\n' in read_small(REPO/'app/smoke/tts_real_entry.py').replace(b'\r\n', b'\n'))


def failure(stage, error):
    kind = {Refused: 'Refused', OSError: 'OSError', ValueError: 'ValueError', RuntimeError: 'RuntimeError',
            FileExistsError: 'FileExistsError', FileNotFoundError: 'FileNotFoundError'}.get(type(error), 'OTHER')
    result = dict(stage=stage, type=kind)
    if getattr(error, 'release_unknown', False):
        result['token_release_unknown'] = True
        if error.primary is not None:
            result['primary'] = failure(stage, error.primary)
    return result


def orchestrate(checks, claim, collect, publish):
    """One claim/collector call; the existing host owns the actual child."""
    report = dict(status='STOP_NO_RETRY', primary=None, post=[], claimed=False, collector_called=False)
    identity_verified = False
    stage = 'pre_identity'
    try:
        for name, check in checks:
            stage = 'pre_'+name
            check()
            if name == 'identity':
                identity_verified = True
        stage = 'claim'
        claim()
        report['claimed'] = True
        stage = 'collect'
        report['collector_called'] = True
        collect()
    except BaseException as error:
        report['primary'] = failure(stage, error)
    finally:
        # A refused initial identity has no authority to read protected inputs.
        if identity_verified:
            for name, check in checks:
                try:
                    check()
                    report['post'].append(dict(stage='post_'+name, passed=True))
                except BaseException as error:
                    report['post'].append(dict(stage='post_'+name, passed=False, failure=failure('post_'+name, error)))
    if report['primary'] is None and report['post'] and all(r['passed'] for r in report['post']):
        report['status'] = 'UNREVIEWED_CANDIDATE_ONLY'
    if report['claimed']:
        try:
            publish(report)
        except BaseException as error:
            report['status'] = 'STOP_NO_RETRY'
            report['publication_failed'] = failure('publish', error)
    return report


def collect02(scope_sha):
    # Pin checks precede all repository imports. Never choose stale .pyc.
    from importlib.machinery import PathFinder, SourceFileLoader
    class SourceOnly(SourceFileLoader):
        def get_code(self, fullname):
            return self.source_to_code(self.get_data(self.path), self.path)
    class Finder:
        def find_spec(self, fullname, path=None, target=None):
            spec = PathFinder.find_spec(fullname, path, target)
            if spec is not None and isinstance(spec.loader, SourceFileLoader):
                spec.loader = SourceOnly(fullname, spec.origin)
            return spec
    sys.meta_path.insert(0, Finder())
    sys.path.insert(0, str(REPO))
    from scripts import trusted_runtime_preflight as collector
    collector.run_bounded02(scope_sha)
    host = json.loads(read_small(OUTPUT/'host.json'))
    candidate_raw = read_small(OUTPUT/'candidate.json', 128*1024**2)
    candidate = json.loads(candidate_raw)
    completed = json.loads(read_small(OUTPUT/'completed.json'))
    require(host['status'] == 'exited' and host['exit_code'] == 0 and host['physical_return'] is True
            and host['job_active'] == 0 and host['host_error'] is False and host['observation_errors'] == 0
            and host['threshold_seconds'] == 900)
    require(candidate['kind'] == 'UNREVIEWED_BOUNDED_RUNTIME_CANDIDATE'
            and type(candidate['candidate_dll_loads']) is int and candidate['candidate_dll_loads'] == 0
            and candidate['ml_imports'] == 0 and candidate['trust_record_created'] is False
            and candidate['admission'] == 'BLOCKED_PENDING_SCOPE_AND_TRUST_REVIEW'
            and candidate['real_tts'] == 'NO_GO' and candidate['windows_loader_context'] == 'UNKNOWN')
    require(completed['status'] == 'ACQUIRED_CANDIDATE_ONLY' and completed['scope_sha256'] == scope_sha
            and completed['candidate_sha256'] == digest(candidate_raw) and not (OUTPUT/'failed.json').exists())


def main():
    try:
        require(sys.argv[1::2] == ['--entry-sha256', '--manifest-sha256', '--authorization-sha256'] and len(sys.argv) == 7)
        entry_sha, manifest_sha, auth_sha = sys.argv[2::2]
        require(sha(entry_sha) and sha(manifest_sha) and sha(auth_sha))
        require(os.name == 'nt' and sys.version_info[:2] == (3, 10) and Path(sys.executable) == PYTHON
                and Path(__file__) == ENTRY and sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
                and sys.maxsize > 2**32)
        # Missing/unset binding refuses BEFORE token/native/runtime/protected I/O.
        manifest, owner_hash = bindings(entry_sha, manifest_sha, auth_sha)
        check_runtime()  # Python independently checks before ctypes/native use.
        api = WinTokenApi()
        checks = (('identity', lambda: check_identity(api, owner_hash)),
                  ('bindings', lambda: bindings(entry_sha, manifest_sha, auth_sha)),
                  ('repo', lambda: check_repo(manifest['commit'])),
                  ('runtime', check_runtime), ('pins', lambda: check_pins(manifest)), ('paths', lambda: no_reparse(OUTPUT)))
        def claim():
            no_reparse(OUTPUT)
            OUTPUT.mkdir()  # exclusive claim; never remove or reuse
        def publish(report):
            with (OUTPUT/'launcher-result.json').open('xb') as stream:
                stream.write(canonical(report))
        os.chdir(REPO)
        report = orchestrate(checks, claim, lambda: collect02(SCOPE_SHA), publish)
    except BaseException as error:
        report = dict(status='STOP_NO_RETRY', primary=failure('bootstrap', error), collector_called=False)
    # Body-free status only; no exception message, SID/hash, path or source text.
    print('PUBLIC_PREFLIGHT02_RESULT='+report['status'], flush=True)
    return 0 if report['status'] == 'UNREVIEWED_CANDIDATE_ONLY' else 1


if __name__ == '__main__':
    raise SystemExit(main())
