"""Compose the reviewed local runtime into a normal GUI without starting it."""
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
import os
from pathlib import Path
import shutil
import stat
from uuid import uuid4

from app.s11 import gate

from .irodori_launch import LaunchSpec, VoiceSnapshot, canonical, validate_launch_layout
from .managed_voice import ManagedVoiceRuntime
from .tts_worker import TtsWorkerError, _hex


PROFILE_SCHEMA = "puella-s52-local-voice-profile-v1"
PROFILE_SHA256 = "2d00734c8f25ca1f670fedbdd45862fbf1283010cffc9e07ceec92d324094461"
PROOF_SCHEMA = "puella-daily-voice-worker-v1"
PROFILE_DIR = "registered-voice"
PROFILE_FILE = "runtime.json"
WORK_DIR = "voice-work"
HASH_INLINE_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True, repr=False)
class _RuntimeFile:
    path: str
    bytes: int
    sha256: str
    device: int
    inode: int
    mtime_ns: int

    def verify(self):
        file = gate.safe_path(self.path, exists=True)
        metadata = file.lstat()
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or (metadata.st_size, metadata.st_dev, metadata.st_ino, metadata.st_mtime_ns)
                != (self.bytes, self.device, self.inode, self.mtime_ns)):
            gate.refused("daily_voice_runtime_changed")
        if self.bytes <= HASH_INLINE_BYTES:
            gate.FilePin(self.path, self.bytes, self.sha256).verify()


@dataclass(frozen=True, repr=False)
class LocalVoiceProfile:
    path: Path
    launch_fields: bytes
    voice_options: VoiceSnapshot
    gpu_record: dict
    files: tuple[_RuntimeFile, ...]

    def launch(self, output_root, work_root):
        fields = gate.decode(self.launch_fields)
        fields.update(output_root=str(output_root), work_root=str(work_root))
        return LaunchSpec.from_bootstrap_frame(canonical(fields) + b"\n")

    def verify_runtime(self):
        if load_profile(self.path).launch_fields != self.launch_fields:
            gate.refused("daily_voice_profile_changed")
        for file in self.files:
            file.verify()

    def runtime(self):
        # These path placeholders are replaced by the selected store and the
        # exact worker. Merely presenting the option creates no paths or child.
        launch = self.launch(self.path.parent / "output-placeholder", self.path.parent / WORK_DIR)
        return ManagedVoiceRuntime(launch, partial(_LocalPeer, self), self.voice_options)


def load_profile(path):
    path = gate.safe_path(path, exists=True)
    raw = gate.read_bounded(path)
    if sha256(raw).hexdigest() != PROFILE_SHA256:
        gate.refused("daily_voice_profile_not_reviewed")
    record = gate.decode(raw)
    if (type(record) is not dict or set(record) != {"schema", "launch", "settings", "gpu", "files"}
            or record["schema"] != PROFILE_SCHEMA or raw != canonical(record) + b"\n"):
        gate.refused("daily_voice_profile_invalid")
    profile = LocalVoiceProfile(path, canonical(record["launch"]), VoiceSnapshot(record["settings"]),
                                record["gpu"], tuple(_RuntimeFile(**row) for row in record["files"]))
    launch = profile.launch(path.parent / "output-placeholder", path.parent / WORK_DIR)
    names = {entry.path for entry in profile.files}
    if (len(names) != len(profile.files) or not {launch.interpreter, launch.checkpoint, launch.codec} <= names
            or not all(entry.bytes > 0 and _hex(entry.sha256, 64) for entry in profile.files)
            or set(profile.gpu_record) != {"name", "uuid", "pci_bus_id"}):
        gate.refused("daily_voice_profile_invalid")
    return profile


def installed_voice_runtime(startup_path):
    path = startup_path.parent / PROFILE_DIR / PROFILE_FILE
    return load_profile(path).runtime() if os.path.lexists(path) else None


def verify_store_identity(root, store_id):
    if not _hex(store_id, 32):
        gate.refused("daily_voice_store_changed")
    marker = gate.decode(gate.read_bounded(root / "normal-chat.json"))
    expected = dict(type="puella-normal-chat", version=1, store_id=store_id)
    if canonical(marker) != canonical(expected):
        gate.refused("daily_voice_store_changed")


def worker_environment(launch):
    # Preserve the environment used for verified physical resource return on
    # this Windows runtime. Only the Native child receives this setting.
    return dict(launch.environment, _NO_DEBUG_HEAP="1")


@dataclass(frozen=True, repr=False)
class _WorkerSpec:
    launch: LaunchSpec
    bootstrap_frame: bytes

    def __getattr__(self, name):
        return getattr(self.launch, name)

    @property
    def command(self):
        entry = str(Path(__file__).with_name("daily_voice_worker.py").absolute())
        return (self.launch.interpreter, "-I", "-S", "-B", "-u", entry)

    @property
    def environment(self):
        return worker_environment(self.launch)


class _LocalPeer:
    """Use the existing Native owner, one private workspace per worker."""

    def __init__(self, profile, launch, *, store_id):
        self.profile, self.launch, self.store_id = profile, launch, store_id
        self._peer = self._workspace = self._lease = None
        self._attempted = self._closed = False

    @property
    def usable(self):
        return self._peer is not None and self._peer.usable

    @property
    def returned(self):
        return (self._lease is None and self._workspace is None
                and (self._peer is None or self._peer.returned))

    @property
    def historical_close_failure(self):
        return self._peer is not None and self._peer.historical_close_failure

    def _start(self, cancel_event):
        from app.services.emergency_files import WindowsPrivacy
        from .native_peer import NativePeer, Win32Backend, _load_win32_primitives

        def check_cancelled():
            if cancel_event is not None and cancel_event.is_set():
                raise TtsWorkerError("audio_cancelled")
            return True

        if self._attempted or self._closed:
            gate.refused("daily_voice_worker_unavailable")
        self._attempted = True
        check_cancelled()
        self.profile.verify_runtime()
        output = gate.safe_path(self.launch.output_root)
        verify_store_identity(output.parent, self.store_id)
        base = gate.safe_path(self.profile.path.parent / WORK_DIR)
        privacy = WindowsPrivacy(strict_release=True)
        privacy._check_path_acl(gate.safe_path(base.parent, exists=True), directory=True)
        if not base.exists():
            with privacy.fresh_directory(base):
                pass
        privacy._check_path_acl(gate.safe_path(base, exists=True), directory=True)
        root = base / uuid4().hex
        launch = self.profile.launch(output, root)
        check_cancelled()
        lease = privacy.fresh_directory(root)
        lease.__enter__()
        self._lease = lease
        actual = root.lstat()
        self._workspace = root, actual.st_dev, actual.st_ino
        for directory in launch.required_directories:
            gate.safe_path(directory).mkdir(parents=True, exist_ok=True)
        validate_launch_layout(launch)
        proof = dict(schema=PROOF_SCHEMA, profile=str(self.profile.path), store_root=str(output.parent),
                     store_id=self.store_id, work_id=root.name)
        gate.write_once(root / "launch.json", proof)
        spec = _WorkerSpec(launch, canonical(proof) + b"\n")

        def make_backend(candidate):
            if candidate is not spec:
                gate.refused("daily_voice_worker_scope")
            return Win32Backend(candidate, primitives=_load_win32_primitives(), admission_check=check_cancelled)

        self._peer = NativePeer(spec, backend_factory=make_backend)

    def request(self, frame, cancel_event=None):
        if self._closed:
            gate.refused("daily_voice_worker_unavailable")
        if self._peer is None:
            self._start(cancel_event)
        return self._peer.request(frame, cancel_event)

    def abort_and_wait(self):
        if self._peer is not None:
            self._peer.abort_and_wait()

    def close(self):
        self._closed = True
        if self._peer is not None:
            self._peer.close()
            if not self._peer.returned:
                raise TtsWorkerError("audio_worker_return_unknown")
        if self._lease is not None:
            self._lease.__exit__(None, None, None)
            self._lease = None
        if self._workspace is not None:
            root, device, inode = self._workspace
            # Preserve a workspace of uncertain origin. The only recursive
            # removal is this worker's returned, privately created scratch.
            base = self.profile.path.parent / WORK_DIR
            if os.path.lexists(root):
                root = gate.safe_path(root, exists=True)
                current = root.lstat()
                if (str(root.resolve(strict=True)) != str(root) or str(root.parent) != str(base.resolve(strict=True))
                        or not _hex(root.name, 32) or (current.st_dev, current.st_ino) != (device, inode)):
                    gate.refused("audio_worker_return_unknown")
                shutil.rmtree(root)
            self._workspace = None
