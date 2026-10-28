"""Dedicated diagnostic profile; existing NativeTestGuard is not relaxed.

The audited, fixed helper obtains four references only. This Python boundary is
not a native syscall sandbox or product permission. No third-party packages.
"""
import os
from pathlib import Path
import sys

from native_test_guard import NativeTestGuard
from sqlite_observer_contract import CANONICAL_PYTHON_ROOT


class SQLiteObserverGuard(NativeTestGuard):
    def __init__(self, root, *, role):
        if role not in {'observer', 'helper','measure'}:
            raise ValueError('fixed observer role required')
        super().__init__(root)
        self.role = role

    def _from_fixed_code(self, module, names):
        frame = sys._getframe(1)
        for _ in range(5):
            if frame is None: break
            if frame.f_globals.get('__name__') == module and frame.f_code.co_name in names:
                return True
            frame = frame.f_back
        return False

    def audit(self, event, args):
        if event in {'os.putenv','os.unsetenv','os.add_dll_directory'}:
            self.deny('observer-search-mutation')
        if event.startswith('socket.') or event.startswith('winreg.'):
            self.deny('credential-or-network')
        if event == 'import' and args[0].split('.')[0] in {'openai','sqlite3','_sqlite3'}:
            self.deny('unapproved-native-import')
        if event == 'open' and isinstance(args[0], (str,bytes)):
            value = os.fsdecode(args[0])
            if value.casefold() != os.devnull.casefold():
                path = self.path(value)
                repo = Path(__file__).resolve().parents[1]
                runtime = Path(CANONICAL_PYTHON_ROOT)
                readable = (self.writable(path) or path.is_relative_to(runtime) or
                    (path.is_relative_to(repo/'app') or path.is_relative_to(repo/'scripts'))
                    and path.suffix in {'.py','.json'})
                if not readable:
                    self.deny('observer-read-outside-scope')
        if event in {'subprocess.Popen','_winapi.CreateProcess'}:
            self.deny('unguarded-child')
        if event in {'ctypes.dlsym','ctypes.dlsym/handle'}:
            name = args[1]
            if type(name) is str and name.lower() in {'adddlldirectory','removedlldirectory',
                    'setdefaultdlldirectories','setdlldirectorya','setdlldirectoryw'}:
                self.deny('observer-search-mutation')
            if name == 'CreateProcessW' and self.role == 'observer' and self._from_fixed_code(
                    'app.smoke.stage_b_process', {'__init__','start'}):
                return
            if name == 'LoadLibraryExW' and self.role == 'helper' and self._from_fixed_code(
                    'sqlite_observer_native', {'helper'}):
                return
            if name == 'GetModuleHandleW' and self.role == 'helper' and self._from_fixed_code(
                    'sqlite_observer_native', {'helper'}):
                return
        super().audit(event,args)

    def install(self):
        if any(n in sys.modules for n in ('ctypes','_ctypes','openai')) or any(
                n == 'app' or n.startswith('app.') for n in sys.modules):
            raise RuntimeError('observer guard installed too late')
        # Deliberately do NOT append site-packages or install the different fixed
        # Fake worker wrappers. Their existing contract remains unchanged.
        sys.addaudithook(self.audit)
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
        self.record('ready',role=self.role,isolated=sys.flags.isolated,no_site=sys.flags.no_site)
