from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import wave

import pytest

from app.normal import daily_voice_worker as worker
from app.normal.irodori_launch import VoiceSnapshot, canonical, synthetic_launch_spec
from app.normal.tts_worker import MAX_WIRE_BYTES, TtsWorkerError
from app.s11 import entry


def _record(path, value):
    path.write_bytes(canonical(value) + b"\n")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    profile_path = tmp_path / "approved" / "profile.json"
    work_id = "a" * 32
    work = profile_path.parent / "voice-work" / work_id
    store = tmp_path / "selected"
    store_id = "b" * 32
    spec = replace(synthetic_launch_spec(output_root=store / "audio"), work_root=str(work))
    for directory in spec.required_directories:
        Path(directory).mkdir(parents=True, exist_ok=True)
    _record(store / "normal-chat.json", dict(type="puella-normal-chat", version=1, store_id=store_id))
    proof = dict(schema=worker.PROOF_SCHEMA, profile=str(profile_path), store_root=str(store),
                 store_id=store_id, work_id=work_id)
    _record(work / "launch.json", proof)
    profile = SimpleNamespace(path=profile_path, gpu_record={"name": "synthetic"},
                              voice_options=VoiceSnapshot({"max_ref_seconds": 30.0, "num_steps": 16}))

    def launch(output_root, work_root):
        assert output_root == store / "audio" and work_root == work
        return spec

    profile.launch = launch
    monkeypatch.setitem(sys.modules, "app.normal.local_voice_runtime", SimpleNamespace(load_profile=lambda _: profile))
    calls = []

    class Privacy:
        def __init__(self, *, strict_release):
            assert strict_release

        def _check_path_acl(self, path, *, directory=False):
            calls.append((path, directory))

    monkeypatch.setattr(worker, "WindowsPrivacy", Privacy)
    return SimpleNamespace(work=work, store=store, store_id=store_id, profile=profile, spec=spec,
                           proof=proof, privacy_calls=calls)


def _admit(setup):
    return worker._read_admission(BytesIO(canonical(setup.proof) + b"\n"))


@pytest.mark.parametrize("fault", [None, "noncanonical", "extra", "receipt", "store"])
def test_bootstrap_requires_canonical_private_exact_store_and_proof(setup, fault):
    raw = canonical(setup.proof) + b"\n"
    if fault == "noncanonical":
        raw = b" " + raw
    elif fault == "extra":
        raw = canonical(dict(setup.proof, allow_fallback=True)) + b"\n"
    elif fault == "receipt":
        _record(setup.work / "launch.json", dict(setup.proof, work_id="c" * 32))
    elif fault == "store":
        _record(setup.store / "normal-chat.json", dict(type="puella-normal-chat", version=1, store_id="c" * 32))
    if fault:
        with pytest.raises(TtsWorkerError):
            worker._read_admission(BytesIO(raw))
    else:
        admission = worker._read_admission(BytesIO(raw))
        assert admission.spec == setup.spec and admission.store_id == setup.store_id
        assert admission.proof_digest == sha256(raw).hexdigest()
        assert setup.privacy_calls == [(setup.work, True), (setup.work / "launch.json", False)]


def test_admission_is_consumed_once_before_gpu_probe(setup, monkeypatch):
    admission = _admit(setup)
    receipt = setup.work / "admitted.json"
    bindings = worker._Bindings((None, None, None), admission)
    calls = []

    @contextmanager
    def context(self, spec):
        calls.append("context")
        assert self._expected_environment(spec) == {**spec.environment, "_NO_DEBUG_HEAP": "1"}
        yield

    def cuda(spec, expected, **_):
        assert spec == setup.spec and expected == setup.profile.gpu_record and receipt.is_file()
        calls.append("gpu")

    monkeypatch.setattr(worker._LocalRuntimeBindings, "runtime_scope", context)
    setup.profile.verify_runtime = lambda: calls.append("runtime_files")
    monkeypatch.setattr(entry, "_check_worker_debug_heap", lambda root: calls.append("debug_heap"))
    monkeypatch.setattr(entry, "check_cuda", cuda)
    with bindings.runtime_scope(setup.spec):
        calls.append("worker")
    with pytest.raises(FileExistsError):
        with bindings.runtime_scope(setup.spec):
            pytest.fail("replayed Native proof")
    assert calls == ["context", "runtime_files", "debug_heap", "gpu", "worker", "context"]
    assert admission.proof_digest.encode() in receipt.read_bytes()
    assert setup.privacy_calls[-1] == (receipt, False)


@pytest.fixture
def requests(setup, monkeypatch):
    reference = setup.store / worker.DIRECTORY / "synthetic.wav"
    reference.parent.mkdir()
    with wave.open(str(reference), "wb") as dst:
        dst.setparams((1, 2, 24000, 0, "NONE", ""))
        dst.writeframes(b"\x00\x00" * 120)
    folder = setup.store / "audio" / ("c" * 32)
    folder.mkdir()
    held = []

    class Lease:
        def acquire(self, path):
            held.append(path)

        def close(self):
            held.pop()

    monkeypatch.setattr(worker, "WindowsReadLease", Lease)
    identity = dict(runtime_generation="synthetic-runtime", character_session_id="synthetic")
    frames = [
        dict(type="preload", output_dir=str(folder.parent), character_session_mode="explicit"),
        dict(type="claim_character", character_voice={"kind": "base"}, **identity),
        dict(type="prepare_voice", reference=dict(files=[str(reference)], preprocessing={"max_ref_seconds": 30.0}),
             **identity),
        *(dict(type="generate", text="試験です。", output_path=str(folder / (letter * 32 + ".wav")),
               settings=setup.profile.voice_options.settings, prepared_voice_id="e" * 32, **identity)
          for letter in ("a", "b")),
        dict(type="shutdown"),
    ]
    return SimpleNamespace(frames=frames, store=setup.store, store_id=setup.store_id, reference=reference,
                           held=held, settings=setup.profile.voice_options.settings)


def _requests(fixture):
    disk_format = b"".join(canonical(dict(frame, id=f"{index:032x}")) + b"\n"
                           for index, frame in enumerate(fixture.frames, 1))
    return worker._Requests(StringIO(disk_format.decode()), store=fixture.store, store_id=fixture.store_id,
                            settings=fixture.settings)


def test_repeated_registered_speech_stays_on_one_prepared_handle(requests):
    stream = _requests(requests)
    try:
        assert len(list(stream)) == len(requests.frames)
        assert requests.held == [requests.reference]
    finally:
        stream.close()
    assert requests.held == []


@pytest.mark.parametrize("fault,index", [("lora", 1), ("other_reference", 2), ("pending_reference", 2),
    ("no_ref", 3), ("settings", 3), ("outside", 3), ("store_replaced", 3), ("duplicate_path", 4), ("new_handle", 4)])
def test_worker_rejects_non_registered_or_out_of_scope_frames(requests, fault, index):
    frames = requests.frames
    if fault == "lora":
        frames[index]["character_voice"] = {"kind": "lora"}
    elif fault == "other_reference":
        frames[index]["reference"]["files"] = [str(requests.reference.with_name("other.wav"))]
    elif fault == "pending_reference":
        requests.reference.with_name(".synthetic.pending").write_text("pending", encoding="utf-8")
    elif fault == "no_ref":
        frames[index]["no_ref"] = True
    elif fault == "settings":
        frames[index]["settings"]["num_steps"] += 1
    elif fault == "outside":
        frames[index]["output_path"] = str(requests.store / "audio" / ("b" * 32 + ".wav"))
    elif fault == "duplicate_path":
        frames[index]["output_path"] = frames[3]["output_path"]
    elif fault == "new_handle":
        frames[index]["prepared_voice_id"] = "f" * 32
    stream = _requests(requests)
    try:
        for _ in range(index):
            next(stream)
        if fault == "store_replaced":
            _record(requests.store / "normal-chat.json", dict(type="puella-normal-chat", version=1, store_id="d" * 32))
        with pytest.raises(TtsWorkerError, match="daily_voice_"):
            next(stream)
        assert list(stream) == []
    finally:
        stream.close()
    assert requests.held == []


def test_wire_limit_counts_utf8_bytes(setup):
    stream = worker._Requests(StringIO("日" * (MAX_WIRE_BYTES // 3 + 1) + "\n"), store=setup.store,
                              store_id=setup.store_id, settings={})
    with pytest.raises(TtsWorkerError, match="daily_voice_request_refused"):
        next(stream)


def test_import_is_available_in_cold_python_without_qt_or_model_runtime():
    repo = Path(__file__).resolve().parents[1]
    command = ("import sys; sys.path.insert(0, sys.argv[1]); from app.normal import daily_voice_worker, local_voice_runtime; "
               "assert not {'PySide6','torch','irodori_tts'}.intersection(sys.modules)")
    process = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", command, str(repo)],
                             capture_output=True, text=True, timeout=20)
    assert process.returncode == 0, process.stderr


def test_worker_audit_denies_external_socket_and_registry_operations():
    for event in ("socket.getaddrinfo", "socket.connect", "socket.sendto"):
        with pytest.raises(TtsWorkerError, match="daily_voice_external_io_refused"):
            worker._denied(event, ())
    for event in ("winreg.OpenKey", "winreg.QueryValue", "winreg.QueryValueEx"):
        with pytest.raises(PermissionError, match="daily_voice_external_io_refused"):
            worker._denied(event, ())
    worker._denied("open", ())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows platform detection and registry audit")
def test_platform_detection_works_with_registry_blocked():
    repo = Path(__file__).resolve().parents[1]
    command = r"""
import platform, sys, winreg
sys.path.insert(0, sys.argv[1])
from app.normal.daily_voice_worker import _denied
sys.addaudithook(_denied)
assert platform.system() == "Windows"
assert platform.machine()
try:
    winreg.OpenKeyEx(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion")
except PermissionError as error:
    assert str(error) == "daily_voice_external_io_refused"
else:
    raise AssertionError("audit hook did not block the optional registry key")
"""
    process = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", command, str(repo)],
                             capture_output=True, text=True, timeout=20)
    assert process.returncode == 0, process.stderr
