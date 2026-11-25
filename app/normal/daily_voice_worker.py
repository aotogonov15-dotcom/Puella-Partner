"""承認済みローカル構成でのみ起動する登録音源のNativeワーカー。"""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import stat
import sys
from types import SimpleNamespace

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).absolute().parents[2]))

from app.normal.irodori_entry import _LocalRuntimeBindings, assemble_entry
from app.normal.irodori_launch import LaunchSpec, absolute_path, canonical, opaque_id
from app.normal.reference_audio import DIRECTORY, inspect_reference
from app.normal.tts_worker import MAX_TEXT_BYTES, MAX_WIRE_BYTES, TtsWorkerError, _hex
from app.s11 import gate
from app.services.emergency_files import WindowsPrivacy
from app.services.windows_read_lease import WindowsReadLease


PROOF_SCHEMA = "puella-daily-voice-worker-v1"
_PROOF_KEYS = {"schema", "profile", "store_root", "store_id", "work_id"}
_PREPROCESSING = ("ref_normalize_db", "ref_ensure_max", "max_ref_seconds")
_SOCKET_IO = frozenset(("socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
                        "socket.sendto", "socket.sendmsg"))
_REGISTRY_IO = frozenset(("winreg.OpenKey", "winreg.QueryValue", "winreg.QueryValueEx"))


def _denied(event, _arguments):
    if event in _SOCKET_IO:
        raise TtsWorkerError("daily_voice_external_io_refused")
    if event in _REGISTRY_IO:
        # platform.win32_ver() treats an OS-level denial of its optional
        # registry lookup as unavailable. Report the denial before any read.
        raise PermissionError("daily_voice_external_io_refused")


def _exact_path(value):
    if type(value) is not str or absolute_path(value) != value:
        raise TtsWorkerError("daily_voice_path_refused")
    return gate.safe_path(value)


def _private_check(privacy, path, *, directory=False):
    gate.safe_path(path, exists=True)
    privacy._check_path_acl(path, directory=directory)
    gate.safe_path(path, exists=True)


def _store_matches(root, store_id):
    expected = dict(type="puella-normal-chat", version=1, store_id=store_id)
    marker = gate.decode(gate.read_bounded(root / "normal-chat.json"))
    if canonical(marker) != canonical(expected):
        raise TtsWorkerError("daily_voice_store_refused")


@dataclass(frozen=True, repr=False)
class _Admission:
    profile: object
    spec: LaunchSpec
    store: Path
    store_id: str
    proof_digest: str
    privacy: WindowsPrivacy


def _read_admission(stream):
    from app.normal.local_voice_runtime import load_profile

    raw = stream.readline(MAX_WIRE_BYTES + 1)
    if len(raw) > MAX_WIRE_BYTES or not raw.endswith(b"\n"):
        raise TtsWorkerError("daily_voice_proof_refused")
    proof = gate.decode(raw)
    if (type(proof) is not dict or set(proof) != _PROOF_KEYS or proof["schema"] != PROOF_SCHEMA
            or not _hex(proof["store_id"], 32) or not _hex(proof["work_id"], 32)
            or canonical(proof) + b"\n" != raw):
        raise TtsWorkerError("daily_voice_proof_refused")
    profile_path, store = _exact_path(proof["profile"]), _exact_path(proof["store_root"])
    profile = load_profile(profile_path)
    if str(profile.path) != str(profile_path):
        raise TtsWorkerError("daily_voice_proof_refused")
    work = profile.path.parent / "voice-work" / proof["work_id"]
    if work.is_relative_to(store) or store.is_relative_to(work):
        raise TtsWorkerError("daily_voice_path_refused")
    receipt = work / "launch.json"
    privacy = WindowsPrivacy(strict_release=True)
    _private_check(privacy, work, directory=True)
    _private_check(privacy, receipt)
    if gate.read_bounded(receipt) != raw:
        raise TtsWorkerError("daily_voice_proof_refused")
    _store_matches(store, proof["store_id"])
    spec = profile.launch(store / "audio", work)
    if (type(spec) is not LaunchSpec or spec.output_root != str(store / "audio") or spec.work_root != str(work)
            or not all(gate.safe_path(path, exists=True).is_dir() for path in spec.required_directories)):
        raise TtsWorkerError("daily_voice_layout_refused")
    return _Admission(profile, spec, store, proof["store_id"], sha256(raw).hexdigest(), privacy)


class _Requests:
    def __init__(self, stream, *, store, store_id, settings):
        self._stream = stream
        self._store = store
        self._store_id = store_id
        self._settings = canonical(settings)
        self._preprocessing = {key: settings[key] for key in _PREPROCESSING if key in settings}
        self._stage = "preload"
        self._runtime = self._character = self._lease = self._handle = None
        self._paths = set()

    def __iter__(self):
        return self

    def __next__(self):
        if self._stage == "closed":
            raise StopIteration
        line = self._stream.readline(MAX_WIRE_BYTES + 1)
        if not line:
            raise StopIteration
        try:
            if not line.endswith("\n") or len(line.encode("utf-8")) > MAX_WIRE_BYTES:
                raise TtsWorkerError("daily_voice_request_refused")
            self._accept(gate.decode(line))
        except (OSError, RuntimeError, ValueError):
            self._stage = "closed"
            raise
        return line

    def close(self):
        if self._lease is not None:
            self._lease.close()
            self._lease = None

    def _accept(self, frame):
        if type(frame) is not dict or not _hex(frame.get("id"), 32):
            raise TtsWorkerError("daily_voice_request_refused")
        keys = set(frame) - {"id", "type"}
        kind = frame.get("type")
        if kind == "shutdown" and not keys:
            self._stage = "closed"
            return
        if kind != self._stage:
            raise TtsWorkerError("daily_voice_request_refused")
        if kind == "preload":
            output = self._store / "audio"
            if (keys != {"output_dir", "character_session_mode"} or frame["output_dir"] != str(output)
                    or frame["character_session_mode"] != "explicit" or not gate.safe_path(output).is_dir()):
                raise TtsWorkerError("daily_voice_request_refused")
            self._stage = "claim_character"
            return
        subject = {"runtime_generation", "character_session_id"}
        runtime, character = frame.get("runtime_generation"), frame.get("character_session_id")
        if kind == "claim_character":
            if (keys != subject | {"character_voice"} or frame["character_voice"] != {"kind": "base"}
                    or type(runtime) is not str or not runtime or len(runtime) > 128):
                raise TtsWorkerError("daily_voice_request_refused")
            self._reference_path(character)
            self._runtime, self._character = runtime, character
            self._stage = "prepare_voice"
            return
        if (runtime, character) != (self._runtime, self._character):
            raise TtsWorkerError("daily_voice_request_refused")
        if kind == "prepare_voice":
            path = self._reference_path(character)
            expected = dict(files=[str(path)], preprocessing=self._preprocessing)
            if keys != subject | {"reference"} or canonical(frame["reference"]) != canonical(expected):
                raise TtsWorkerError("daily_voice_request_refused")
            self._hold_reference(path)
            self._stage = "generate"
            return
        if (keys != subject | {"text", "settings", "output_path", "prepared_voice_id"}
                or not _hex(frame["prepared_voice_id"], 32) or type(frame["text"]) is not str
                or not frame["text"].strip() or len(frame["text"].encode("utf-8")) > MAX_TEXT_BYTES
                or canonical(frame["settings"]) != self._settings
                or (self._handle is not None and frame["prepared_voice_id"] != self._handle)):
            raise TtsWorkerError("daily_voice_request_refused")
        self._claim_output(frame["output_path"])
        self._handle = frame["prepared_voice_id"]

    def _reference_path(self, character):
        opaque_id(character)
        return self._store / DIRECTORY / (character + ".wav")

    def _hold_reference(self, path):
        # Recheck pending and exact on-disk spelling through the held name.
        path = gate.safe_path(path, exists=True)
        self._lease = WindowsReadLease()
        self._lease.acquire(path)
        actual = path.resolve(strict=True)
        if (actual.name != path.name or actual.parent.name != DIRECTORY
                or os.path.lexists(path.with_name("." + path.stem + ".pending"))):
            raise TtsWorkerError("daily_voice_reference_refused")
        _store_matches(self._store, self._store_id)
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise TtsWorkerError("daily_voice_reference_refused")
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if not os.path.samestat(before, info) or info.st_nlink != 1:
                raise TtsWorkerError("daily_voice_reference_refused")

            def read_at(offset, count):
                stream.seek(offset)
                return stream.read(count)

            inspect_reference(read_at, info.st_size)

    def _claim_output(self, value):
        path = _exact_path(value)
        if (not _hex(path.parent.name, 32) or not _hex(path.stem, 32) or path.suffix != ".wav"
                or str(path.parent.parent) != str(self._store / "audio") or not path.parent.is_dir()
                or os.path.lexists(path) or path in self._paths):
            raise TtsWorkerError("daily_voice_output_refused")
        _store_matches(self._store, self._store_id)
        self._paths.add(path)


class _Bindings(_LocalRuntimeBindings):
    def __init__(self, streams, admission):
        super().__init__(streams)
        self._admission = admission

    def _expected_environment(self, spec):
        return {**spec.environment, "_NO_DEBUG_HEAP": "1"}

    @contextmanager
    def runtime_scope(self, spec):
        from app.s11.entry import _check_worker_debug_heap, check_cuda

        with super().runtime_scope(spec):
            admission = self._admission
            consumed = Path(spec.work_root) / "admitted.json"
            gate.write_once(consumed, dict(schema=PROOF_SCHEMA, proof_sha256=admission.proof_digest))
            _private_check(admission.privacy, consumed)
            admission.profile.verify_runtime()
            _check_worker_debug_heap(spec.system_root)
            check_cuda(spec, admission.profile.gpu_record, importer=super().import_module, record=lambda _value: None)
            yield

    def import_module(self, name):
        module = super().import_module(name)
        if name != "irodori_tts.local_worker":
            return module

        def run_worker(input_stream, output_stream, error_stream, *, engine_factory):
            admission = self._admission
            requests = _Requests(input_stream, store=admission.store, store_id=admission.store_id,
                                 settings=admission.profile.voice_options.settings)
            try:
                return module.run_worker(requests, output_stream, error_stream, engine_factory=engine_factory)
            finally:
                requests.close()

        return SimpleNamespace(run_worker=run_worker, _configure_standard_streams=module._configure_standard_streams)


def main():
    if (sys.platform != "win32" or sys.argv[1:] or not sys.flags.isolated or not sys.flags.no_site
            or not sys.dont_write_bytecode or sys.flags.optimize):
        raise TtsWorkerError("daily_voice_context_refused")
    sys.addaudithook(_denied)
    admission = _read_admission(sys.stdin.buffer)
    return assemble_entry(admission.spec, bindings=_Bindings((sys.stdin, sys.stdout, sys.stderr), admission))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("daily_voice_worker_refused", file=sys.stderr)
        raise SystemExit(1) from None
