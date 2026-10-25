"""検証専用のPython/native境界。製品の認可・ACLを変更しない。"""

import json
import os
from pathlib import Path
import sys
import time
from contextvars import ContextVar
from urllib.parse import unquote, urlparse


class BoundaryViolation(RuntimeError):
    pass


class NativeTestGuard:
    def __init__(self, root):
        if os.name != "nt" or sys.version_info[:2] != (3, 10):
            raise RuntimeError("verified Windows CPython 3.10 runtime required")
        self.root = Path(root).resolve(strict=True)
        self.fixture_root = Path(os.environ["PUELLA_NATIVE_FIXTURE_ROOT"]).resolve(strict=True)
        self.events = self.root / ("boundary-%s.jsonl" % os.getpid())
        self.violations = []
        self._creating_child = ContextVar("native_test_child", default=False)
        self._fixed_native_lookup = ContextVar("fixed_native_lookup", default=False)
        self._native_threads = {}
        self.bootstrap = Path(__file__).with_name("native_test_bootstrap.py").resolve()
        self.prefix = [sys.executable, "-I", "-S", "-B", str(self.bootstrap), str(self.root), "exec"]

    def record(self, kind, **facts):
        with self.events.open("a", encoding="utf-8") as output:
            output.write(json.dumps(dict(kind=kind, pid=os.getpid(), time_ns=time.monotonic_ns(), **facts)) + "\n")
            output.flush()

    def deny(self, kind, target=None):
        self.violations.append(kind)  # Exceptions caught inside product code remain failures.
        self.record("violation", boundary=kind, target=target)
        raise BoundaryViolation("isolated verification refused: " + kind)

    def path(self, value):
        value = os.fsdecode(value)
        if value.startswith("file:"):
            value = unquote(urlparse(value).path).lstrip("/")
        if value.startswith("\\\\?\\"):
            value = value[4:]
        return Path(value).resolve()

    def writable(self, path):
        return path.is_relative_to(self.root) or path.is_relative_to(self.fixture_root)

    def audit(self, event, args):
        if event == "puella.native_fake_return":
            module=sys.modules.get("app.services.tts_native_resources")
            cls=getattr(module,"_NativeResources",None)
            if sys._getframe(1).f_code is not getattr(cls,"_guarded_poll_return_code",None):
                self.deny("untrusted-native-return")
            root,records,created,resumed,complete=args
            if not complete: self.deny("incomplete-native-return")
            self.record("native-exact-return",root_pid=root,processes=records,created=created,resumed=resumed,complete=True)
            return
        if event == "ctypes.dlopen":
            name = str(args[0]).lower()
            system_kernel = Path(os.environ["SystemRoot"]) / "System32/kernel32.dll"
            if (name not in {"kernel32", "kernel32.dll"} and self.path(name) != system_kernel
                    and not (self._fixed_native_lookup.get() and name == "advapi32")):
                self.deny("native-library", Path(name).name)
        if event in {"ctypes.dlsym", "ctypes.dlsym/handle"}:
            name = args[1]
            if self._fixed_native_lookup.get() and name in {
                    "CreateProcessW", "ConvertStringSecurityDescriptorToSecurityDescriptorW"}:
                return
            if (not isinstance(name, str) or any(part in name.lower() for part in
                    ("token", "sid", "security", "acl", "accesscheck", "impersonat",
                     "logon", "account", "createprocess", "winexec", "shellexecute",
                     "loadlibrary", "getprocaddress", "ntquery", "ntset"))):
                self.deny("native-symbol", name if isinstance(name, str) else "#ordinal")
        if event == "ctypes.call_function":
            self.deny("raw-native-call")
        if event == "import" and args[0].split(".")[0] in {
                "win32security", "win32api", "win32net", "win32com", "ntsecuritycon",
                "torch", "torchaudio", "irodori_tts", "silentcipher", "cffi", "_cffi_backend"}:
            self.deny("unapproved-native-import")
        if event.startswith("winreg.") or event in {
                "socket.connect", "socket.connect_ex", "socket.sendto", "socket.getaddrinfo"}:
            self.deny("credential-or-network")
        if event == "_winapi.CreateProcess" and not self._creating_child.get():
            self.deny("unguarded-child")
        if event == "subprocess.Popen":
            # The raw _winapi route is also checked by its wrapper below.
            import subprocess
            command = args[1]
            expected = subprocess.list2cmdline(self.prefix)
            if not isinstance(command, str) or not command.startswith(expected + " "):
                self.deny("unguarded-child")
        if event in {"os.system", "os.startfile", "os.posix_spawn", "os.spawn", "os.exec", "os.fork"}:
            self.deny("unguarded-child")
        if event == "open" and isinstance(args[0], (str, bytes)):
            # Fixed discard device only: no filesystem object, SID/ACL, native
            # execution or private-data read. Alias/device paths still refuse.
            if os.fsdecode(args[0]).casefold() == os.devnull.casefold():
                return
            path = self.path(args[0])
            fixed = Path("C:/onseiAi/PuellaPartner-Trial-Authority")
            repo = self.bootstrap.parents[1]
            protected_gui = Path("C:/onseiAi/PuellaPartner-NormalGui-20261023-01")
            preserved_gui = Path("C:/onseiAi/PuellaPartner-LegacyGui-Recovery-20261024-22988")
            protected_outputs = path.is_relative_to(repo / "outputs") and not self.writable(path)
            if (path.is_relative_to(fixed) or path.is_relative_to(protected_gui)
                    or path.is_relative_to(preserved_gui)
                    or path.is_relative_to(repo / "%SystemDrive%") or protected_outputs
                    or path.name.startswith(".env")):
                self.deny("protected-read")
            flags = args[2]
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                if not self.writable(path):
                    self.deny("write-outside-root")
        if event == "sqlite3.connect" and os.fsdecode(args[0]) != ":memory:":
            if not self.writable(self.path(args[0])):
                self.deny("sqlite-outside-root")
        if event in {"os.mkdir", "os.remove", "os.rmdir", "os.rename", "os.link", "os.symlink"}:
            count = 2 if event in {"os.rename", "os.link", "os.symlink"} else 1
            if any(not self.writable(self.path(value)) for value in args[:count]):
                self.deny("mutation-outside-root")
        if event in {"os.chmod", "os.chown"}:
            self.deny("permission-change")

    def install(self):
        if (any(name in sys.modules for name in ("pytest", "ctypes", "_ctypes"))
                or any(name == "app" or name.startswith("app.") for name in sys.modules)):
            raise RuntimeError("guard installed too late")
        sys.addaudithook(self.audit)
        # This runs with -I -S, before .pth/sitecustomize, pytest or app imports.
        sys.path.extend([str(Path(sys.executable).parents[1] / "Lib/site-packages"),
                         str(self.bootstrap.parents[1]), str(self.bootstrap.parents[1] / "tests")])
        import platform
        platform.node = lambda: "synthetic-native-isolation"
        platform.win32_ver = lambda *a, **k: ("10", "10.0.0", "", "Multiprocessor Free")
        import subprocess
        import _winapi
        original = subprocess.Popen
        guard = self
        create_process = _winapi.CreateProcess

        def guarded_create_process(application, command, *args):
            # CPython 3.10's internal audit command_line is not usable on this
            # runtime (observed U+0002). Validate the real Python arguments before
            # calling it; only this exact frame admits the internal audit event.
            env = args[4] if len(args) > 4 else None
            if (not isinstance(command, str)
                    or not command.startswith(subprocess.list2cmdline(guard.prefix) + " ")
                    or application is not None and os.path.normcase(application) != os.path.normcase(sys.executable)
                    or env is not None and (env.get("PUELLA_NATIVE_TEST_ROOT") != str(guard.root)
                        or env.get("PUELLA_NATIVE_FIXTURE_ROOT") != str(guard.fixture_root))):
                guard.deny("unguarded-child")
            token = guard._creating_child.set(True)
            try:
                return create_process(application, command, *args)
            finally:
                guard._creating_child.reset(token)

        _winapi.CreateProcess = guarded_create_process
        self._install_fixed_native_fake()

        class GuardedPopen(original):
            def __init__(self, args, *positional, **kwargs):
                if (positional or not isinstance(args, (list, tuple)) or not args
                        or os.path.normcase(str(args[0])) != os.path.normcase(sys.executable)
                        or kwargs.get("shell") or kwargs.get("executable")):
                    guard.deny("unguarded-child")
                env = kwargs.get("env", os.environ)
                if (env is None or env.get("PUELLA_NATIVE_TEST_ROOT") != str(guard.root)
                        or env.get("PUELLA_NATIVE_FIXTURE_ROOT") != str(guard.fixture_root)):
                    guard.deny("child-environment")
                command = list(args[1:])
                if command[:1] == ["-B"]:
                    command.pop(0)
                if command[:2] == ["-X", "faulthandler"]:
                    # Probes enable faulthandler themselves. Preserve the
                    # fixed -I/-S/-B bootstrap and reject every other option.
                    del command[:2]
                if not command or command[0] not in {"-m", "-c"} and not command[0].endswith(".py"):
                    guard.deny("child-command")
                super().__init__(guard.prefix + command, **kwargs)
                guard.record("child-launched",child_pid=self.pid)

        subprocess.Popen = GuardedPopen
        self.record("ready", before_pytest=True, before_app=True, isolated=sys.flags.isolated,
                    no_site=sys.flags.no_site, before_ctypes=True)

    def _install_fixed_native_fake(self):
        """Private fixed-Fake wrappers; no raw native process/security surface."""
        import ctypes
        from ctypes import wintypes as w
        import subprocess
        original = ctypes.WinDLL
        guard = self
        # Freeze at guard installation, before pytest/app imports or mutable
        # product recipe helpers. Later environment changes cannot move custody.
        repo = self.bootstrap.parents[1]
        fixed_command = subprocess.list2cmdline([str(Path(sys.executable).resolve()),
            "-I", "-S", "-B", str(self.bootstrap), str(self.root), "exec",
            str(repo / "tests/fixtures/fake_tts_worker.py")])
        keys = ("SystemRoot", "WINDIR", "HOME", "USERPROFILE", "LOCALAPPDATA",
                "APPDATA", "TEMP", "TMP", "TMPDIR", "PATH", "PUELLA_NATIVE_TEST_ROOT", "PUELLA_NATIVE_FIXTURE_ROOT")
        fixed_environment = {k:os.environ[k] for k in keys if k in os.environ}
        fixed_environment["PATH"] = os.pathsep.join((str(Path(fixed_environment["SystemRoot"])/"System32"),fixed_environment["SystemRoot"]))
        fixed_env = '\0'.join(f'{k}={v}' for k,v in sorted(fixed_environment.items())) + '\0\0\0'
        attributes = {}

        def caller_is(module, class_name, method):
            frame = sys._getframe(2)
            loaded = sys.modules.get(module)
            cls = getattr(loaded, class_name, None)
            expected = getattr(cls, "_guarded_"+method+"_code", None) or getattr(getattr(cls, method, None), "__code__", None)
            return expected is not None and frame.f_code is expected

        def kernel_wrapper(raw):
          class Kernel:
            __slots__ = ()
            def __getattr__(self, name):
                if name == "_handle":
                    return raw._handle  # HMODULE only; borrowed lookups remain audited.
                if not isinstance(name,str) or name.startswith('_'):
                    guard.deny("native-symbol",name if isinstance(name,str) else "#ordinal")
                if name == "ResumeThread":
                    function=getattr(raw,name)
                    function.argtypes,function.restype=[w.HANDLE],w.DWORD
                    def resume(handle):
                        result=function(handle)
                        if result == 1 and handle in guard._native_threads:
                            guard.record("child-launched",native_fixed_fake=True,root_pid=guard._native_threads[handle])
                            del guard._native_threads[handle]
                        return result
                    return resume
                if name == "UpdateProcThreadAttribute":
                    function=getattr(raw,name)
                    function.argtypes=[w.LPVOID,w.DWORD,ctypes.c_size_t,w.LPVOID,ctypes.c_size_t,w.LPVOID,w.LPVOID]
                    function.restype=w.BOOL
                    def update(pointer,flags,attribute,value,size,previous,returned):
                        import threading
                        values=getattr(value,'_obj',None)
                        if (not caller_is("app.smoke.stage_b_process","_DiagnosticProcess","start")
                                or flags!=0 or attribute!=0x20002 or previous is not None or returned is not None
                                or not isinstance(values,ctypes.Array) or values._type_ is not w.HANDLE
                                or len(values)!=3 or len(set(values))!=3 or not all(values)
                                or size!=ctypes.sizeof(values) or not isinstance(pointer,ctypes.Array)):
                            guard.deny("unapproved-native-handles")
                        result=function(pointer,flags,attribute,value,size,previous,returned)
                        if result: attributes[(threading.get_ident(),ctypes.addressof(pointer))]=tuple(values)
                        return result
                    return update
                if name == "DeleteProcThreadAttributeList":
                    function=getattr(raw,name)
                    function.argtypes,function.restype=[w.LPVOID],None
                    def delete(pointer):
                        import threading
                        function(pointer)
                        attributes.pop((threading.get_ident(),ctypes.addressof(pointer)),None)
                    return delete
                if name != "CreateProcessW": return getattr(raw, name)
                if not (caller_is("app.smoke.stage_b_process", "DiagnosticJob", "__init__")
                        or caller_is("app.smoke.stage_b_process", "_DiagnosticProcess", "start")):
                    guard.deny("native-symbol", name)
                token = guard._fixed_native_lookup.set(True)
                try:
                    function = getattr(raw, name)
                    # ctypes caches looked-up symbols on the DLL object. Remove
                    # the privileged symbol so a later lookup is audited again.
                    raw.__dict__.pop(name,None)
                finally: guard._fixed_native_lookup.reset(token)
                from app.smoke.stage_b_process import _StartupEx, _ProcessInfo
                function.argtypes = [w.LPCWSTR,w.LPWSTR,w.LPVOID,w.LPVOID,w.BOOL,w.DWORD,w.LPVOID,w.LPCWSTR,
                                     ctypes.POINTER(_StartupEx),ctypes.POINTER(_ProcessInfo)]
                function.restype = w.BOOL
                def create(application, command, process_security, thread_security, inherit, flags, env, cwd, startup, output):
                    import threading
                    info = getattr(output, "_obj", None)
                    start = getattr(startup, "_obj", None)
                    fields_zero = ("reserved","desktop","title","x","y","width","height","columns","rows","fill","show","reserved_size","reserved_data")
                    valid = (caller_is("app.smoke.stage_b_process","_DiagnosticProcess","start")
                        and application == str(Path(sys.executable).resolve()) and getattr(command,"value",None) == fixed_command
                        and process_security is None and thread_security is None and inherit is True
                        and flags == 0x4|0x1|0x08000000|0x400|0x80000 and cwd == str(repo)
                        and isinstance(env,ctypes.Array) and ctypes.wstring_at(ctypes.addressof(env),len(env)) == fixed_env
                        and type(start) is _StartupEx and start.info.cb == ctypes.sizeof(_StartupEx) and start.info.flags == 0x100
                        and all(not getattr(start.info,k) for k in fields_zero)
                        and attributes.get((threading.get_ident(),start.attributes)) == (start.info.stdin,start.info.stdout,start.info.stderr)
                        and type(info) is _ProcessInfo and not info.process and not info.thread and not info.pid and not info.tid)
                    if not valid:
                        # Names only; never print environment/path/handle values.
                        checks = dict(command=getattr(command,'value',None)==fixed_command,
                            environment=isinstance(env,ctypes.Array) and ctypes.wstring_at(ctypes.addressof(env),len(env))==fixed_env,
                            handles=type(start) is _StartupEx and attributes.get((threading.get_ident(),start.attributes))==(start.info.stdin,start.info.stdout,start.info.stderr),
                            caller=caller_is("app.smoke.stage_b_process","_DiagnosticProcess","start"))
                        guard.deny("unguarded-native-fake",','.join(k for k,v in checks.items() if not v) or 'structure')
                    result = function(application,command,process_security,thread_security,inherit,flags,env,cwd,startup,output)
                    if info.process:
                        guard._native_threads[info.thread]=info.pid
                        guard.record("native-created-suspended",root_pid=info.pid)
                    return result
                return create
            def __getitem__(self, name): return self.__getattr__(name)
          return Kernel()

        def security_wrapper(raw):
          class Security:
            __slots__ = ()
            def __getattr__(self, name):
                if name != "ConvertStringSecurityDescriptorToSecurityDescriptorW": guard.deny("native-symbol",name)
                token = guard._fixed_native_lookup.set(True)
                try:
                    function = getattr(raw,name)
                    raw.__dict__.pop(name,None)
                finally: guard._fixed_native_lookup.reset(token)
                function.argtypes = [w.LPCWSTR,w.DWORD,ctypes.POINTER(w.LPVOID),w.LPVOID]
                function.restype = w.BOOL
                def convert(sddl, revision, output, size):
                    if (sddl != "D:P(A;;GA;;;SY)(A;;GA;;;OW)" or revision != 1 or size is not None
                            or type(getattr(output,"_obj",None)) is not w.LPVOID):
                        guard.deny("unapproved-pipe-security")
                    return function(sddl,revision,output,size)
                return convert
            def __getitem__(self,name): return self.__getattr__(name)
          return Security()

        def windll(name, *args, **kwargs):
            if str(name).lower() == "advapi32":
                if args or kwargs != {"use_last_error":True} or not caller_is("app.smoke.tts_native_pipe","Pipe","prepare"):
                    guard.deny("native-library","advapi32")
                token = guard._fixed_native_lookup.set(True)
                try: raw = original(name,**kwargs)
                finally: guard._fixed_native_lookup.reset(token)
                return security_wrapper(raw)
            raw = original(name,*args,**kwargs)
            if str(name).lower() in {"kernel32","kernel32.dll"} and "handle" not in kwargs:
                return kernel_wrapper(raw)
            return raw
        ctypes.WinDLL = windll

    def prepare_offline(self):
        # Before collection/composition, also in every guarded child PID.
        # Only privacy is synthetic; inventory, exact file identity, Recovery
        # and all native refusal audit boundaries remain active.
        from app.services import emergency_files
        from synthetic_windows_privacy import privacy_for_root
        emergency_files.WindowsPrivacy = privacy_for_root(self.fixture_root)
        # No new Fake registration, even when an unrelated fixture is selected.
        from app.smoke.authority import OfflineAuthority
        OfflineAuthority.begin = lambda *_a, **_k: self.deny("new-fake-registration")
        # Only the OS folder observation is synthetic. The production parser,
        # canonicalization, protected path checks and both seals stay active.
        from app.smoke import windows_user_paths
        folders = {0x28: str(self.root / "home"), 0x1C: str(self.root / "local")}
        windows_user_paths._special_folder = lambda csidl: folders[csidl]
        import openai
        openai.OpenAI = lambda *_a, **_k: self.deny("sdk-constructor")

    def pytest_sessionfinish(self, session, exitstatus):
        if self.violations:
            session.exitstatus = 86
