"""Source-gated product profile for the existing supplemental Python guard.

The Stage B diagnostic policy remains unchanged. This is not an OS sandbox;
native syscall containment and real ABI remain separate execution gates.
"""
from dataclasses import dataclass, field
from contextlib import contextmanager, ExitStack
import json
from pathlib import Path


def scratch_roots(plan):
    return tuple(Path(plan['root'])/p for p in ('cache/torch','cache/numba'))


def check_scratch_disjoint(plan):
    import os
    from app.smoke.tts_source_pin import lexical_path
    scratch=scratch_roots(plan)
    for value in [p['path'] for p in plan['files']]+[plan[k] for k in ('repo','upstream','site_packages','entry','interpreter','pin')]+[plan['voice']['reference']]:
        path=Path(value)
        if any(path==p or path.is_relative_to(p) or p.is_relative_to(path) for p in scratch):
            raise ValueError('scratch cannot be an input or authority')
    for value in plan['environment']['PATH'].split(os.pathsep):
        path=lexical_path(value,min_parts=2 if Path(value) in {Path(plan['environment'][k]) for k in ('SystemRoot','WINDIR')} else 3)
        if any(path==p or path.is_relative_to(p) for p in scratch):
            raise ValueError('scratch cannot be a DLL search root')


@contextmanager
def retain_scratch(plan, *, policy=None):
    """Fresh generation scratch, same entry/native frame, no persistent reuse.

    JIT cache is executable derived data, NOT untrusted data made safe by suffix.
    Only reviewed pinned dependencies in this generation may produce/reuse it.
    """
    import ctypes
    from app.smoke.paths import _kernel32, check_path
    from app.services.fresh_private_directory import _facts, _close, _hold_unknown
    from app.smoke.tts_real_entry import canonical
    check_scratch_disjoint(plan)
    if policy is not None and (type(policy) is not ProductReadPolicy or policy.plan_bytes!=canonical(plan) or not policy.authorized()):
        raise ValueError('scratch policy not authorized')
    roots=scratch_roots(plan)
    with ExitStack() as stack:
        held=[]
        for path in sorted({p for root in roots for p in (root,*root.parents)},key=lambda p:(len(p.parts),str(p))):
            check_path(path)
            # LIST_DIRECTORY makes deny-delete effective even for empty dirs.
            try:handle=_kernel32.CreateFileW(str(path),0x81,3,None,3,0x02200000,None)
            except BaseException:_hold_unknown()
            if handle in (None,ctypes.c_void_p(-1).value):raise OSError('scratch directory unavailable')
            stack.callback(_close,_kernel32,handle)
            held.append((handle,path,_facts(_kernel32,handle,path)))
        if any(list(p.iterdir()) for p in roots):raise ValueError('fresh empty scratch required')
        if policy is not None:object.__setattr__(policy,'_scratch_ready',True)
        try:yield
        finally:
            if policy is not None:object.__setattr__(policy,'_scratch_ready',False)
            for handle,path,before in held:
                if _facts(_kernel32,handle,path)!=before:raise ValueError('scratch directory changed')


@dataclass(frozen=True)
class ProductReadPolicy:
    plan_bytes: bytes
    _scratch_ready: bool = field(default=False,init=False,compare=False)
    _inputs: frozenset = field(init=False,repr=False,compare=False)
    _dll_roots: frozenset = field(init=False,repr=False,compare=False)

    def __post_init__(self):
        if type(self.plan_bytes) is not bytes:
            raise ValueError('immutable plan bytes required')
        plan = self.plan
        object.__setattr__(self, '_inputs', frozenset(Path(p['path']) for p in plan['files']))
        object.__setattr__(self, '_dll_roots', frozenset(Path(p['path']).parent for p in plan['files'] if p.get('role') == 'dll'))

    def authorized(self):
        from app.smoke.tts_real_entry import RealTtsLaunch
        return RealTtsLaunch(self.plan_bytes).admitted()

    @property
    def plan(self):
        return json.loads(self.plan_bytes)

    def allows_read(self, path):
        return Path(path) in self._inputs or Path(path) == Path(self.plan['pin']) or self.scratch_access(path,body=True)

    def allows_native(self, value):
        """Exact pinned filename only; no ambient DLL search or scratch code.

        This checks the Python audit boundary, not native transitive loads or
        PE validity. Existing retained pin/identity checks remain independent.
        """
        from app.smoke.tts_source_pin import lexical_path
        try:
            return value is not None and lexical_path(value) in self._inputs
        except (TypeError, ValueError):
            return False

    def allows_dll_directory(self, value):
        from app.smoke.tts_source_pin import lexical_path
        try:
            return lexical_path(value) in self._dll_roots
        except (TypeError, ValueError):
            return False

    def in_scratch(self,path):
        return any(Path(path)==p or Path(path).is_relative_to(p) for p in scratch_roots(self.plan))

    def scratch_access(self,path,*,body=False):
        import re
        from app.smoke.tts_source_pin import lexical_path
        from app.smoke.paths import check_path
        path=lexical_path(path)
        if not self._scratch_ready or not self.in_scratch(path):return False
        check_path(path)  # Every access, including links created after initial admission.
        # Installed Numba caching.py uses TemporaryFile write probes and
        # <index/data>.tmp.<uuid4.hex[:16]> before atomic os.replace.
        temporary=bool(re.fullmatch(r'tmp[a-z0-9_]{8}',path.name)
                       or re.fullmatch(r'.+\.(?:nbi|nbc)\.tmp\.[0-9a-f]{16}',path.name))
        if body and path.suffix.lower() not in {'.nbc','.nbi','.json','.lock','.tmp','.cache','.txt','.log'} and not temporary:return False
        return True

    def allows_open(self,path,*,reading,writing):
        if self.in_scratch(path):return self.scratch_access(path,body=True)
        return (not reading or self.allows_read(path)) and (not writing or self.allows_write(path))

    def allows_directory(self, path):
        path = Path(path)
        plan = self.plan
        root = Path(plan['root'])
        return (path == root or path.is_relative_to(root)
                or any(path in Path(p['path']).parents for p in plan['files']))

    def allows_write(self, path):
        path = Path(path)
        plan = self.plan
        root = Path(plan['root'])
        immutable = [root / name for name in ('cache/hf/hub', 'Models', 'assets', 'licenses')]
        immutable.extend(Path(p['path']) for p in plan['files'])
        immutable.append(Path(plan['pin']))
        scratch=scratch_roots(plan)
        if any(path==p or p.is_relative_to(path) for p in scratch):return False
        if self.in_scratch(path) and not self.scratch_access(path):return False
        return (path.is_relative_to(root) and path != root
                and not any(path == p or path.is_relative_to(p) or p.is_relative_to(path) for p in immutable))
