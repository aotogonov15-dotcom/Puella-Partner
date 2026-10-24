"""Smokeの静的path検査。OS sandboxや敵対的な同時path交換への防御ではない。"""

import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4
import wave

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _FileIdInfo(ctypes.Structure):
        _fields_ = [("volume", ctypes.c_ulonglong), ("identifier", ctypes.c_ubyte * 16)]

    class _FileAttributeTagInfo(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                    ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                     ctypes.c_void_p, wintypes.DWORD]
    _kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    _kernel32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR,
                                                 wintypes.DWORD, wintypes.DWORD]
    _kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL


class IsolationError(ValueError):
    pass


def check_path(path: Path) -> None:
    """既存の全祖先をlstatし、junction、symlink、file hardlinkを拒否する。"""
    for item in (*reversed(path.parents), path):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise IsolationError("alias/reparse path refused")
        if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise IsolationError("hardlinked file refused")
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise IsolationError("special file refused")


def _check_windows_components(path: Path) -> None:
    for part in path.parts[1:]:
        if (part.endswith((".", " ")) or ":" in part
                or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part)):
            raise IsolationError("ambiguous Windows path refused")


def normalized_absolute(value: str | Path) -> Path:
    raw = str(value)
    path = Path(raw)
    parts = re.split(r"[\\/]", raw)
    if (not path.is_absolute() or raw.startswith(("\\\\", "//"))
            or any(part in {".", ".."} for part in parts)
            or os.path.normcase(os.path.normpath(raw)) != os.path.normcase(raw)
            or len(path.parts) < 3):
        raise IsolationError("a normalized absolute local path is required")
    _check_windows_components(path)
    check_path(path)
    return path


def _windows_directory(path: Path) -> tuple[Path, tuple[int, bytes]]:
    """既存directoryのlong DOS pathと128-bit identityをread-only handleで取得。"""
    # OPEN_EXISTING, access=0, share read/write/delete. OPEN_REPARSE_POINTは
    # 最終componentを追跡しない。祖先は呼出し側のlstatでも検査する。
    handle = _kernel32.CreateFileW(str(path), 0, 7, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise IsolationError("directory identity unavailable")
    try:
        attributes, identity = _FileAttributeTagInfo(), _FileIdInfo()
        for kind, info in ((9, attributes), (18, identity)):  # FileAttributeTagInfo / FileIdInfo
            if not _kernel32.GetFileInformationByHandleEx(handle, kind, ctypes.byref(info), ctypes.sizeof(info)):
                raise IsolationError("directory identity unavailable")
        if attributes.attributes & 0x400 or not attributes.attributes & 0x10:
            raise IsolationError("alias/reparse or non-directory path refused")
        key = identity.volume, bytes(identity.identifier)
        if not key[0] or not any(key[1]):
            raise IsolationError("unknown directory identity")
        buffer = ctypes.create_unicode_buffer(32768)
        # FILE_NAME_NORMALIZED | VOLUME_NAME_DOS (=0); OPENED名へのfallback禁止。
        length = _kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if not 0 < length < len(buffer) or not re.match(r"^\\\\\?\\[A-Za-z]:\\", buffer.value):
            raise IsolationError("normalized local directory path unavailable")
        canonical = Path(buffer.value[4:])
        # extended形式でしか扱えない通常名を通常DOS pathとして再使用しない。
        _check_windows_components(canonical)
        return canonical, key
    finally:
        _kernel32.CloseHandle(handle)


def _canonical_directory(path: Path) -> Path:
    """最も近い既存祖先を実体で確認し、未作成suffixをその後に付ける。"""
    check_path(path)
    ancestor, missing = path, []
    while True:
        try:
            info = ancestor.lstat()
        except FileNotFoundError:
            if ancestor == ancestor.parent:
                raise IsolationError("existing directory ancestor unavailable") from None
            missing.append(ancestor.name)
            ancestor = ancestor.parent
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise IsolationError("directory ancestor required")
        break
    if os.name == "nt":
        canonical, identity = _windows_directory(ancestor)
        check_path(canonical)
        confirmed, confirmed_identity = _windows_directory(canonical)
        if confirmed != canonical or confirmed_identity != identity:
            raise IsolationError("directory identity changed")
    else:
        canonical = ancestor.resolve(strict=True)
        check_path(canonical)
    return canonical.joinpath(*reversed(missing))


class SmokePaths:
    MARKER = ".puella-isolated-smoke.json"

    def _create_root(self):
        self.root.mkdir(parents=True, exist_ok=True)

    def _protected_user_directories(self):
        return Path.home(), os.environ.get("LOCALAPPDATA")

    def __init__(self, root):
        self.root = _canonical_directory(normalized_absolute(root))
        repo = Path(__file__).absolute().parents[2]
        home, local = self._protected_user_directories()
        protected = [repo, home]
        protected.extend([repo.parent / "Irodori-TTS", repo.parent / "Irodori-TTS-cuda-demo"])
        if os.environ.get("IRODORI_TTS_ROOT"):
            protected.append(Path(os.environ["IRODORI_TTS_ROOT"]).absolute())
        if local:
            protected.extend(Path(local) / name for name in ("PuellaPartner", "PuellaPartnerEmergency"))
        protected = [_canonical_directory(normalized_absolute(path)) for path in protected]
        repo = protected[0]
        for path in protected:
            if self.root == path or path.is_relative_to(self.root):
                raise IsolationError("protected root or ancestor refused")
        if self.root.is_relative_to(repo):
            raise IsolationError("Smoke root must be outside the repository")
        for path in protected[2:]:
            if self.root.is_relative_to(path):
                raise IsolationError("production data path refused")
        self.app = self.root / "PuellaPartner"
        self.settings = self.root / "settings.ini"
        self.characters = self.root / "characters"
        self.voices = self.root / "voices"
        self.assets = self.root / "assets"
        self.wav = self.root / "wav"
        self.cache = self.root / "cache"
        self.temp = self.root / "tmp"
        self.cwd = self.root / "worker"
        self.logs = self.root / "diagnostics"
        self.budget = self.root / "request-budget.sqlite3"

    def validate(self):
        check_path(self.root)
        # walk never follows aliases: inspect each entry before descending.
        def visit(directory):
            for item in directory.iterdir():
                check_path(item)
                if item.is_dir():
                    visit(item)
        visit(self.root)

    def inside(self, value):
        path = Path(os.path.abspath(value))
        if not path.is_absolute() or not path.is_relative_to(self.root):
            raise IsolationError("path outside Smoke root")
        check_path(path)
        return path

    def prepare(self, *, identity=None):
        if identity is not None and (type(identity) is not str or re.fullmatch("[0-9a-f]{32}", identity) is None):
            raise IsolationError("explicit identity must be 32 lowercase hex characters")
        # constructorで得た実体表記を使用する。利用前の静的path交換も再検査。
        # handle相対のatomic IOではなく、この検査後の敵対的交換は防げない。
        if _canonical_directory(self.root) != self.root:
            raise IsolationError("Smoke root directory changed")
        if self.root.exists() and any(self.root.iterdir()):
            self.validate()
            marker = json.loads((self.root / self.MARKER).read_text(encoding="utf-8"))
            if (type(marker) is not dict or set(marker) != {"format", "id"}
                    or marker["format"] != "puella-isolated-smoke-v1"
                    or re.fullmatch("[0-9a-f]{32}", marker["id"]) is None):
                raise IsolationError("unknown Smoke root; no import or repair")
            if not self.budget.is_file():
                raise IsolationError("missing durable budget; no reset")
            self.identity = marker["id"]
            if identity is not None and self.identity != identity:
                raise IsolationError("explicit identity mismatch")
            return self
        self._create_root()
        check_path(self.root)
        for path in (self.characters, self.voices, self.assets, self.wav, self.temp,
                     self.cwd, self.logs, self.cache):
            path.mkdir()
        self.identity = identity if identity is not None else uuid4().hex
        from app.smoke.budget import RequestBudget
        RequestBudget.initialize(self)
        character = dict(character_id="smoke-test", display_name="Smoke Test",
            first_person="私", personality=["テスト"], speaking_style=["簡潔"],
            relationship="テスト", response_rules=["合成テスト入力だけを使用する"],
            voice_profile_id="smoke-voice")
        (self.characters / "smoke-test.json").write_text(json.dumps(character), encoding="utf-8")
        voice = dict(voice_profile_id="smoke-voice", revision=1,
                     neutral=dict(reference_audio="synthetic.wav"))
        (self.voices / "smoke-voice.json").write_text(json.dumps(voice), encoding="utf-8")
        with wave.open(str(self.assets / "synthetic.wav"), "wb") as wav:
            wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            wav.writeframes(b"\0\0" * 2400)
        # Publish last: an interrupted initialization is nonempty/unmarked and
        # is refused on restart. Never adopt arbitrary existing user data.
        marker = dict(format="puella-isolated-smoke-v1", id=self.identity)
        with (self.root / self.MARKER).open("x", encoding="utf-8") as file:
            json.dump(marker, file)
            file.flush()
            os.fsync(file.fileno())
        self.validate()
        return self

    def diagnostic(self, event):
        if event not in {"fake_start", "fake_end"}:
            raise IsolationError("unknown diagnostic event")
        path = self.inside(self.logs / "launches.jsonl")
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(dict(event=event, pid=os.getpid())) + "\n")

    def environment(self):
        """親の秘密、proxy、Python hookを継承しない。各cacheのfallbackを固定。"""
        values = {}
        for key in ("SystemRoot", "WINDIR"):
            if os.environ.get(key):
                values[key] = os.environ[key]
        directories = {
            "HOME": self.cache / "home", "USERPROFILE": self.cache / "home",
            "APPDATA": self.cache / "roaming", "LOCALAPPDATA": self.cache / "local",
            "XDG_CACHE_HOME": self.cache / "xdg", "HF_HOME": self.cache / "hf",
            "HF_HUB_CACHE": self.cache / "hf" / "hub",
            "HUGGINGFACE_HUB_CACHE": self.cache / "hf" / "hub",
            "HF_ASSETS_CACHE": self.cache / "hf-assets",
            "TRANSFORMERS_CACHE": self.cache / "transformers",
            "HF_DATASETS_CACHE": self.cache / "datasets",
            "TORCH_HOME": self.cache / "torch", "TORCH_EXTENSIONS_DIR": self.cache / "extensions",
            "NUMBA_CACHE_DIR": self.cache / "numba", "CUDA_CACHE_PATH": self.cache / "cuda",
            "TRITON_CACHE_DIR": self.cache / "triton", "MPLCONFIGDIR": self.cache / "mpl",
            "TMP": self.temp, "TEMP": self.temp, "TMPDIR": self.temp,
        }
        for key, path in directories.items():
            self.inside(path).mkdir(parents=True, exist_ok=True)
            values[key] = str(path)
        values.update(PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", PYTHONUTF8="1",
                      HF_HUB_OFFLINE="1", HF_DATASETS_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      HF_HUB_DISABLE_TELEMETRY="1", DO_NOT_TRACK="1")
        windir = values.get("SystemRoot", values.get("WINDIR"))
        values["PATH"] = str(Path(windir) / "System32") if windir else ""
        return values


def load_catalogue(paths):
    from app.services.character_profile_loader import CharacterProfileLoader
    from app.services.voice_profile_loader import VoiceProfileLoader

    class IsolatedVoices(VoiceProfileLoader):
        def load_resolved(self, identity):
            paths.validate()
            profile = self.load(identity)
            # Smoke exposes no arbitrary backend file/model options.
            if profile.neutral.preprocessing or profile.neutral.backend_options:
                raise IsolationError("Smoke voice options must be empty")
            resolved = self.resolve(profile)
            path = paths.inside(resolved.neutral.reference_audio)
            if not path.is_file():
                raise IsolationError("missing isolated reference asset")
            return resolved

    paths.validate()
    loader = IsolatedVoices(paths.voices, asset_root=paths.assets)
    profiles = []
    for path in sorted(paths.characters.glob("*.json")):
        profile = CharacterProfileLoader.load(paths.inside(path))
        if profile.voice is not None or profile.character_lora is not None:
            raise IsolationError("inline voice/LoRA disabled in Smoke")
        if profile.voice_profile_id is not None:
            loader.load_resolved(profile.voice_profile_id)
        profiles.append(profile)
    if not profiles or len({p.character_id for p in profiles}) != len(profiles):
        raise IsolationError("empty or ambiguous isolated Character catalogue")
    return (tuple(profiles), ()), loader
