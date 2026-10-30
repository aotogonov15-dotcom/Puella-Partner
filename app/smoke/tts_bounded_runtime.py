"""Exact, held module/metadata view for the opt-in bounded runtime contract.

No runtime discovery or authority is issued here. Native-internal access remains
UNKNOWN; this controls Python's observable selection in a trusted runtime.
"""
from contextlib import contextmanager
from importlib.machinery import BuiltinImporter, FrozenImporter, SourceFileLoader, ExtensionFileLoader, ModuleSpec
from importlib.util import spec_from_file_location
import json
import os
from pathlib import Path
import re
import sys
import threading

from app.smoke.tts_source_pin import lexical_path
from app.smoke.tts_runtime_dependencies import _require

CONTRACT = 'personal-local-bounded-runtime-v2'
PE_CONTRACT = 'personal-local-bounded-runtime-v3'
EXPORT_CONTRACT = 'personal-local-bounded-runtime-v4'
NAME_CONTRACT = 'personal-local-bounded-runtime-v5'
PE_CONTRACTS = frozenset({PE_CONTRACT, EXPORT_CONTRACT, NAME_CONTRACT})
CONTRACTS = frozenset({CONTRACT, *PE_CONTRACTS})


def is_bounded(plan):
    return plan.get('version') == 6 and plan.get('runtime_contract', {}).get('id') in CONTRACTS


def pe_uses(native, modules, bindings, searches, executables):
    """Derive use from exact permissions, never a caller-supplied skip list.

    This is a Python-visible permission distinction, not an OS sandbox or proof
    of native-internal behaviour. Every retained PE still requires full parsing.
    """
    native = set(native)
    executables = {lexical_path(str(p)) for p in executables}
    dlls = set(bindings.values())
    extensions = {lexical_path(row['path']) for row in modules if Path(row['path']).suffix.lower() == '.pyd'}
    _require(executables and executables <= native and dlls <= native and extensions <= native,
             'PE use outside held native inputs')
    plugins = {p for p in native for kind, root in searches if kind == 'plugin' and p.is_relative_to(root)}
    result = {}
    for path in native:
        basis = tuple(name for name, selected in (
            ('exact-execution', executables), ('dll-binding', dlls),
            ('module-map', extensions), ('plugin-search', plugins)) if path in selected)
        result[path] = dict(use='execute' if path in executables else 'load' if basis else 'retained',
                            basis=basis or ('not-selected-by-exact-permissions',))
    return result


def validate_modules(rows, pins, searches):
    """Pure exact map; no all-source AST or directory discovery."""
    result = {}
    for row in rows:
        namespace=type(row) is dict and row.get('namespace') is True
        _require(type(row) is dict and set(row) == {'name', 'path', 'package', 'reason'}|({'namespace'} if namespace else set()),
                 'bounded module fields mismatch')
        name = row['name']
        _require(type(name) is str and re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*', name)
                 and name not in result and type(row['package']) is bool
                 and type(row['reason']) is str and row['reason'].strip(), 'bounded module declaration refused')
        _require(name.split('.')[0] != 'openai', 'bounded runtime excludes SDK')
        path = lexical_path(row['path'])
        if namespace:
            _require(name=='scipy.sparse.linalg._propack' and row['package'] is True
                     and path not in pins and ('module',path) in searches
                     and any(path in p.parents for p in pins), 'bounded namespace outside held search')
        else:
            _require(path in pins and path.suffix.lower() in {'.py', '.pyd'}
                     and ('module', path.parent) in searches, 'bounded module outside held search')
            _require(not row['package'] or path.name == '__init__.py'
                     or path.name.startswith('__init__.'), 'bounded package origin mismatch')
        result[name] = (path, row['package'])
    _require(bool(result), 'bounded module map required')
    for name in result:
        if '.' in name:
            parent = name.rsplit('.', 1)[0]
            _require(parent in result and result[parent][1], 'bounded module parent missing')
            if name=='scipy.sparse.linalg._propack' and result[name][0] not in pins:
                _require(result[name][0]==result[parent][0].parent/'_propack', 'bounded namespace parent mismatch')
    for kind, path in searches:
        if kind == 'metadata':
            _require(path.name.endswith('.dist-info') and any(path in p.parents for p in pins),
                     'bounded metadata must name exact distribution')
    return tuple(sorted((name, str(path), package) for name, (path, package) in result.items()))


def validate_dll_bindings(rows, pins, native, modules, searches, *, pyd=False):
    """Held candidates are distinct from loadable DLLs in this process context."""
    from app.smoke.tts_runtime_dependencies import _name, dependency_name, PYD_NAMES
    _require(type(pyd) is bool, 'bounded binding policy refused')
    _require(type(rows) is list, 'bounded DLL bindings required')
    bindings={}
    for row in rows:
        _require(type(row) is dict and set(row)=={'name','path','reason'}
                 and type(row['reason']) is str and row['reason'].strip(), 'bounded DLL binding malformed')
        path=lexical_path(row['path']);name=dependency_name(row['name'], PYD_NAMES) if pyd else _name(row['name'])
        _require(name==path.name.lower() and name not in bindings and path in native
                  and path.suffix.lower() in ({'.dll','.pyd'} if pyd else {'.dll'}), 'bounded DLL binding outside native pins')
        bindings[name]=path
    directories={p for k,p in searches if k=='dll'}
    effective={p.parent for p in bindings.values()}
    effective.update(lexical_path(r['path']).parent for r in modules if Path(r['path']).suffix.lower()=='.pyd')
    effective.update(p.parent for p in native if pins[p]['role']=='interpreter')
    _require(effective<=directories, 'bounded effective DLL directory missing')
    for path in native:
        if path.suffix.lower()=='.dll' and path.parent in directories:
            _require(bindings.get(_name(path.name))==path, 'ambiguous DLL in bounded search context')
    if pyd:
        for name, path in bindings.items():
            if path.suffix.lower() == '.pyd':
                matches = {p for p in native if p.parent in directories and p.name.lower() == name}
                _require(matches == {path}, 'ambiguous PYD in bounded search context')
    return bindings


class _Source(SourceFileLoader):
    def __init__(self, name, path, view):
        super().__init__(name, path)
        self.view = view

    def get_code(self, fullname):
        self.view.check()
        # Ignore pre-existing pyc as well as disabling new bytecode writes.
        return self.source_to_code(self.get_data(self.path), self.path)

    def get_data(self, path):
        self.view.check()
        self.view.readable(path)
        return super().get_data(path)

    def create_module(self, spec):
        self.view.check()
        return super().create_module(spec)

    def exec_module(self, module):
        self.view.check()
        return super().exec_module(module)

    def get_resource_reader(self, fullname):
        self.view.check()
        return _Resources(Path(self.path).parent, self.view)


class _Extension(ExtensionFileLoader):
    def __init__(self, name, path, view):
        super().__init__(name, path)
        self.view = view

    def create_module(self, spec):
        self.view.check()
        return super().create_module(spec)

    def exec_module(self, module):
        self.view.check()
        return super().exec_module(module)

    def get_data(self, path):
        self.view.readable(path)
        return super().get_data(path)


class _Resource:
    def __init__(self, path, view):self.path,self.view=path,view
    @property
    def name(self):self.view.check();return self.path.name
    def is_file(self):self.view.check();return self.path in self.view.pins
    def is_dir(self):self.view.check();return any(self.path in p.parents for p in self.view.pins)
    def joinpath(self, *names):
        self.view.check()
        path=self.path.joinpath(*names)
        _require(path == self.path or path.is_relative_to(self.path), 'bounded resource traversal refused')
        _require(not any(n in {'.','..'} for name in names for n in Path(name).parts),
                 'bounded resource traversal refused')
        return _Resource(path,self.view)
    def __truediv__(self,name):return self.joinpath(name)
    def iterdir(self):
        self.view.check()
        return iter(_Resource(p,self.view) for p in sorted({self.path/p.relative_to(self.path).parts[0]
            for p in self.view.pins if self.path in p.parents}))
    def open(self, mode='r', *args, **kwargs):
        self.view.readable(self.path)
        _require(mode in {'r','rb'}, 'bounded resource write refused')
        return self.path.open(mode,*args,**kwargs)
    def read_bytes(self):
        with self.open('rb') as stream:return stream.read()
    def read_text(self,encoding=None,errors=None):
        with self.open('r',encoding=encoding,errors=errors) as stream:return stream.read()


class _Resources:
    def __init__(self,path,view):self.path,self.view=path,view
    def files(self):self.view.check();return _Resource(self.path,self.view)
    def open_resource(self,name):return self.files().joinpath(name).open('rb')
    def resource_path(self,name):raise FileNotFoundError('no resource path lease')
    def is_resource(self,name):return self.files().joinpath(name).is_file()
    def contents(self):return iter(p.name for p in self.files().iterdir())


def _distribution(path,view):
    # Import only after the independent ledger is bound and the view is live.
    from importlib.metadata import PathDistribution
    class Selected(PathDistribution):
        def read_text(self,filename):
            view.check()
            path=self._path/filename
            # Optional metadata omitted from the selected view is absent;
            # a declared file's read failure must not become absence.
            if path not in view.pins:return None
            view.readable(path)
            return path.read_text(encoding='utf-8')
    return Selected(path)


class BoundedRuntimeView:
    """One view inside the existing retained scope, with no HANDLE/Job owner."""
    def __init__(self, evidence, recheck, *, authorized):
        from app.smoke.tts_runtime_trust import TrustedRuntimeEvidence
        _require(type(evidence) is TrustedRuntimeEvidence and callable(recheck) and callable(authorized),
                 'bounded retained evidence required')
        _require(json.loads(evidence.plan_bytes)['runtime_contract']['id'] in CONTRACTS,
                 'bounded runtime evidence required')
        self.evidence, self.recheck, self.authorized = evidence, recheck, authorized
        self.modules = {n: (Path(p), package) for n, p, package in evidence.modules}
        self.pins = {p for p, _, _ in evidence.ledger.pins}
        self.searches = {p for _, p in evidence.ledger.searches}
        self.metadata = tuple(p for k, p in evidence.ledger.searches if k == 'metadata')
        plan = json.loads(evidence.plan_bytes)
        self.product_roots = (Path(plan['root']), Path(plan['evidence'])) if evidence.profile == 'parent' else ()
        self.immutable = {Path(p['path']) for p in plan['files']}
        self.asset_roots = tuple(Path(plan['root'])/p for p in ('assets','Models','licenses','cache/hf/hub'))
        self.seals = {Path(p['path']) for p in plan['files'] if p['kind'] == 'seal'} if evidence.profile == 'parent' else set()
        self.roots = tuple(lexical_path(p) for p in (
            str(Path(plan['interpreter']).parent), plan['site_packages'], plan['upstream'],
            str(Path(plan['repo'])/'app'), str(Path(plan['repo'])/'scripts'))) + tuple(self.searches)
        self.active = False
        self.used = False
        self.creator = threading.get_ident()
        self.enumerating = threading.local()
        self.raw_listdir = os.listdir

    def check(self):
        _require(self.active and self.authorized(), 'bounded runtime view expired')
        if hasattr(self,'meta'):
            _require(sys.meta_path is self.meta and self.meta == [self], 'bounded finder changed')
            _require(sys.path is self.path and not self.path, 'bounded import path changed')
        # Retained HANDLEs belong to the original creator. Background product
        # owners keep their own independent verification, never borrow these.
        if threading.get_ident() == self.creator:
            self.recheck()

    def managed(self, path):
        return any(path == root or path.is_relative_to(root) for root in self.roots)

    def readable(self, value):
        self.check()
        _require(lexical_path(os.fsdecode(value)) in self.pins | self.seals, 'unheld bounded runtime read')

    def mutable_product(self, path):
        return (any(path.is_relative_to(root) for root in self.product_roots)
                and path not in self.immutable
                and not any(path == root or path.is_relative_to(root) or root.is_relative_to(path) for root in self.asset_roots))

    def configure_qt_plugins(self, core=None):
        """Replace Qt's defaults before QApplication and reassert afterward."""
        self.check()
        _require(self.evidence.profile=='parent', 'Qt plugin selection is parent only')
        if core is None:
            from importlib import import_module
            core=import_module('PySide6.QtCore').QCoreApplication
        roots=sorted(str(p) for k,p in self.evidence.ledger.searches if k=='plugin')
        _require(bool(roots), 'bounded Qt plugin roots missing')
        core.setLibraryPaths(roots)
        _require([str(lexical_path(p)) for p in core.libraryPaths()]==roots, 'bounded Qt plugin path mismatch')
        self.check()

    def find_spec(self, fullname, path=None, target=None):
        self.check()
        for finder in (BuiltinImporter, FrozenImporter):
            spec = finder.find_spec(fullname)
            if spec is not None:
                return spec  # CPython built-in/frozen code, no ambient file search.
        if fullname not in self.modules:
            _require(fullname.split('.')[0]!='openai', 'bounded runtime excludes SDK')
            return None  # Singleton meta_path: absence cannot fall back to PathFinder.
        origin, package = self.modules[fullname]
        if origin not in self.pins:
            _require(fullname=='scipy.sparse.linalg._propack' and package, 'undeclared bounded namespace')
            spec=ModuleSpec(fullname,loader=None,is_package=True)
            spec.submodule_search_locations=[str(origin)]
            return spec
        if origin.suffix.lower()=='.pyd':self.check_native_directories()
        loader = (_Source if origin.suffix.lower() == '.py' else _Extension)(fullname, str(origin), self)
        return spec_from_file_location(fullname, str(origin), loader=loader,
            submodule_search_locations=[str(origin.parent)] if package else None)

    def find_distributions(self, context=None):
        self.check()
        # No MetadataPathFinder or sys.path-wide enumeration is consulted.
        selected = []
        for path in self.metadata:
            distribution = _distribution(path,self)
            name = distribution.metadata.get('Name', '')
            if context is None or context.name is None or re.sub('[-_.]+', '-', name).lower() == re.sub('[-_.]+', '-', context.name).lower():
                selected.append(distribution)
        return iter(selected)

    def audit(self, event, args):
        if not self.active:
            return
        if event == 'open' and not isinstance(args[0], int):
            path = lexical_path(os.path.abspath(os.fsdecode(args[0])))
            if self.managed(path):
                self.readable(path)
                _require(not args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND),
                         'bounded runtime is read only')
            elif self.evidence.profile == 'parent':
                _require(path in self.pins or any(path == root or path.is_relative_to(root) for root in self.product_roots),
                         'bounded parent external file refused')
                if args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                    _require(self.mutable_product(path), 'bounded parent asset mutation refused')
        elif event in {'os.listdir', 'os.scandir'}:
            _require(not isinstance(args[0], int), 'bounded directory fd refused')
            path = lexical_path(os.path.abspath(os.fsdecode(args[0] or os.curdir)))
            if self.managed(path):
                if not getattr(self.enumerating,'active',False):self.check()
                _require(getattr(self.enumerating,'active',False) and path in self.searches, 'undeclared bounded enumeration')
            elif self.evidence.profile == 'parent':
                _require(any(path == root or path.is_relative_to(root) for root in self.product_roots),
                         'bounded parent external enumeration refused')
        elif event in {'os.mkdir','os.remove','os.rmdir','os.chmod','os.utime','os.rename','os.link','os.symlink','os.truncate'}:
            for index in ((0,1) if event in {'os.rename','os.link','os.symlink'} else (0,)):
                path=lexical_path(os.path.abspath(os.fsdecode(args[index])))
                _require(not self.managed(path), 'bounded runtime mutation refused')
                if self.evidence.profile == 'parent':
                    _require(self.mutable_product(path), 'bounded parent asset mutation refused')
        elif event == 'import' and len(args) > 1 and args[1]:
            self.readable(args[1])
            if Path(args[1]).suffix.lower()=='.pyd':
                _require(self.evidence.allows_native(args[1]), 'unselected bounded extension')
                self.check_native_directories()
        elif event == 'ctypes.dlopen':
            self.check()
            self.check_native_directories()
            _require(type(args[0]) is str and self.evidence.allows_native(args[0]),
                     'undeclared bounded native load')
        elif event == 'os.add_dll_directory':
            self.check()
            _require(('dll',lexical_path(args[0])) in self.evidence.ledger.searches,
                     'undeclared bounded DLL directory')
        elif event in {'ctypes.dlsym','ctypes.dlsym/handle'}:
            from app.smoke.tts_trusted_loader import _BLOCKED
            _require(type(args[1]) is str and args[1].lower() not in _BLOCKED,
                     'bounded loader symbol refused')
        elif event.startswith(('socket.', 'winreg.', 'os.exec', 'os.spawn')) or event in {
                'subprocess.Popen','os.system','os.startfile','os.posix_spawn','os.putenv','os.unsetenv'}:
            raise ValueError('bounded external access refused')

    def check_native_directories(self):
        """Compare names before Python-observed loads; never acquire new pins.

        Native-internal loads/races still belong to the explicit UNKNOWN trust
        boundary. Filtering the public Python view must not hide this census.
        """
        for kind,path in self.evidence.ledger.searches:
            if kind!='dll':continue
            self.enumerating.active=True
            try:names=self.raw_listdir(path)
            finally:self.enumerating.active=False
            _require(all(path/os.fsdecode(name) in self.pins for name in names
                         if Path(os.fsdecode(name)).suffix.lower() in {'.dll','.pyd','.exe'}),
                     'unheld native name in bounded DLL directory')

    def check_preloaded(self):
        for name, module in tuple(sys.modules.items()):
            if module is None:
                continue
            spec = getattr(module, '__spec__', None)
            origin = getattr(spec, 'origin', None) or getattr(module, '__file__', None)
            if name=='scipy.sparse.linalg._propack' and origin is None and name in self.modules:
                path,package=self.modules[name]
                _require(package and path not in self.pins and list(getattr(module,'__path__',()))==[str(path)],
                         'bounded preloaded namespace mismatch')
                continue
            # CPython's fixed stdlib aliases are not namespace packages. They
            # must be the exact original object backed by its held base module.
            base_name = 'ntpath' if name=='os.path' else 'typing' if name in {'typing.io','typing.re'} else None
            if base_name:
                base=sys.modules.get(base_name)
                expected=base if name=='os.path' else getattr(base,name.split('.')[1],None)
                base_path=getattr(base,'__file__',None)
                _require(module is expected and base_path is not None and base_name in self.modules
                         and self.modules[base_name][0]==lexical_path(base_path), 'bounded stdlib alias mismatch')
                continue
            if origin in {'built-in', 'frozen'}:
                continue
            _require(origin is not None, 'unmapped preloaded bounded module')
            path = lexical_path(origin)
            _require(path in self.pins | self.seals, 'unheld preloaded bounded module')
            _require(name in self.modules and self.modules[name][0] == path
                     or name == 'app.smoke.tts_real_entry' and path in self.seals,
                     'preloaded bounded module origin mismatch')
            locations = getattr(module, '__path__', ())
            _require(all(lexical_path(p) in self.searches for p in locations),
                     'preloaded bounded package search mismatch')

    @contextmanager
    def installed(self):
        _require(not self.active and not self.used, 'bounded view already used')
        self.used = True
        old_meta, old_path = sys.meta_path, sys.path
        old_listdir, old_scandir = os.listdir, os.scandir
        import ctypes
        old_cdll, old_windll = ctypes.CDLL, ctypes.WinDLL
        def constructor(original):
            def load(name, *args, **kwargs):
                self.check()
                _require(not args and 'handle' not in kwargs and type(name) is str,
                         'bounded borrowed/ambiguous DLL refused')
                if re.fullmatch(r'[A-Za-z0-9_+.-]+', name):
                    from app.smoke.tts_runtime_dependencies import PYD_NAMES
                    suffixes = ('.dll','.pyd') if self.evidence.ledger.name_policy == PYD_NAMES else ('.dll',)
                    name = name if name.lower().endswith(suffixes) else name + '.dll'
                    name = str(self.evidence.resolve_dll(name))
                _require(self.evidence.allows_native(name), 'bounded DLL outside pins')
                # Existing OS custody uses SYSTEM32 for ntdll. App loads use
                # the existing 0x1100 contract, never PATH fallback.
                flags = kwargs.get('winmode', 0x1100)
                _require(flags == 0x1100 or flags == 0x800 and Path(name) in dict(self.evidence.os_bindings).values(),
                         'bounded DLL flags refused')
                return original(name, **dict(kwargs, winmode=flags))
            return load
        view = self
        def directory(value):
            return lexical_path(os.path.abspath(os.fsdecode(value or os.curdir)))
        def permitted(path, name):
            child = path/os.fsdecode(name)
            return child in self.pins or any(child in p.parents for p in self.pins)
        def listdir(value='.'):
            path = directory(value)
            if not view.managed(path):
                return old_listdir(value)
            view.check()
            _require(path in view.searches, 'undeclared bounded enumeration')
            view.enumerating.active = True
            try:
                return [n for n in old_listdir(value) if permitted(path, n)]
            finally:
                view.enumerating.active = False
        def scandir(value='.'):
            path = directory(value)
            if not view.managed(path):
                return old_scandir(value)
            view.check()
            _require(path in view.searches, 'undeclared bounded enumeration')
            view.enumerating.active = True
            try:
                iterator = old_scandir(value)
            finally:
                view.enumerating.active = False
            class Selected:
                def __iter__(self): return self
                def __next__(self):
                    view.check()
                    while True:
                        entry = next(iterator)
                        if permitted(path, entry.name): return entry
                def close(self): iterator.close()
                def __enter__(self): return self
                def __exit__(self, *args): self.close()
            return Selected()
        self.active = True
        try:
            self.check_preloaded()
            self.check_native_directories()
            sys.addaudithook(self.audit)
            self.meta=[self]
            self.path=[]
            sys.meta_path, sys.path = self.meta, self.path
            os.listdir, os.scandir = listdir, scandir
            if self.evidence.profile == 'parent':
                ctypes.CDLL, ctypes.WinDLL = constructor(old_cdll), constructor(old_windll)
            self.check()
            yield self
        finally:
            self.active = False
            if hasattr(self,'meta'):del self.meta
            ctypes.CDLL, ctypes.WinDLL = old_cdll, old_windll
            os.listdir, os.scandir = old_listdir, old_scandir
            sys.meta_path, sys.path = old_meta, old_path
