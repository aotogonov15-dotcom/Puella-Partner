"""検証専用のPython/native境界。製品の認可・ACLを変更しない。"""

import json
import os
from pathlib import Path
import sys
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
        self.bootstrap = Path(__file__).with_name("native_test_bootstrap.py").resolve()
        self.prefix = [sys.executable, "-I", "-S", "-B", str(self.bootstrap), str(self.root), "exec"]

    def record(self, kind, **facts):
        with self.events.open("a", encoding="utf-8") as output:
            output.write(json.dumps(dict(kind=kind, pid=os.getpid(), **facts)) + "\n")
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
        if event == "ctypes.dlopen":
            name = str(args[0]).lower()
            system_kernel = Path(os.environ["SystemRoot"]) / "System32/kernel32.dll"
            if name not in {"kernel32", "kernel32.dll"} and self.path(name) != system_kernel:
                self.deny("native-library", Path(name).name)
        if event in {"ctypes.dlsym", "ctypes.dlsym/handle"}:
            name = args[1]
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
                guard.record("child-launched")

        subprocess.Popen = GuardedPopen
        self.record("ready", before_pytest=True, before_app=True, isolated=sys.flags.isolated,
                    no_site=sys.flags.no_site, before_ctypes=True)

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
