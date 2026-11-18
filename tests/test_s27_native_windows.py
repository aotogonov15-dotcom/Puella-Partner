"""明示opt-in時だけ、固定Fakeで新normalの実Windows Nativeを検証する。"""
import builtins
import ctypes
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from threading import Event, Timer, get_ident
from types import SimpleNamespace
import wave

import pytest

from app.normal.irodori_launch import TtsTimeouts, synthetic_launch_spec
from app.normal.native_peer import NativePeer, Win32Backend, _load_win32_primitives
from app.normal.tts_worker import TtsWorkerError, WorkerSynthesizer


pytestmark = pytest.mark.skipif(
    os.name != "nt" or os.environ.get("PUELLA_S27_NATIVE_FAKE") != "1",
    reason="requires explicit S27 fixed-Fake Windows Native authorization")
ENTRY = Path(__file__).with_name("fixtures") / "s27_fake_native_entry.py"
BOOTSTRAP = b'{"schema":"puella-s27-fixed-fake-v1"}\n'


@dataclass(frozen=True)
class FixedFakeSpec:
    root: Path
    fault: str = "none"
    timeouts: TtsTimeouts = TtsTimeouts(start=10, preload=10, prepare=5, generate=5, shutdown=5)
    model_id: str = "synthetic-a"

    def __post_init__(self):
        if self.fault not in {"none", "hang_generate", "shutdown_crash_after_ack", "shutdown_thread_burst",
                              "shutdown_non_daemon_wait", "shutdown_atexit_wait", "finalization_normal",
                              "finalization_thread_wait", "finalization_atexit_wait", "finalization_tail_wait",
                              "finalization_tail_cpu", "debug_heap_disabled"}:
            raise ValueError("s27_fixed_fault_refused")
        if self.model_id != "synthetic-a":
            raise ValueError("s27_fixed_model_refused")
        self.root.mkdir(parents=True)
        Path(self.output_root).mkdir()

    @property
    def command(self):
        return (sys.executable, "-I", "-S", "-B", "-u", str(ENTRY.resolve()), self.fault)

    @property
    def cwd(self):
        return str(self.root.resolve())

    @property
    def output_root(self):
        return str(self.root.resolve() / "audio")

    @property
    def environment(self):
        if self.fault == "debug_heap_disabled":
            from app.s11.gate import TrialPlan, TrialSession
            from app.s11.gui_gate import GuiPlaybackPlan
            from app.s11.transport import TrialSpec
            spec = replace(synthetic_launch_spec(output_root=self.root / "chat/audio"),
                           work_root=str(self.root / "runtime"))
            tts = TrialPlan(spec, str(self.root), (), dict(name="fake", uuid="fake", pci_bus_id="fake"))
            plan = GuiPlaybackPlan(tts, "01", disable_debug_heap=True)
            return TrialSpec(TrialSession(plan)).environment
        # Never enumerate or copy the ambient credential-bearing environment.
        values = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
        if "SystemRoot" in values:
            values["PATH"] = str(Path(values["SystemRoot"]) / "System32")
        return values

    @property
    def bootstrap_frame(self):
        return BOOTSTRAP


@pytest.fixture
def fixed_native(monkeypatch):
    from app.smoke.stage_b_process import _DiagnosticProcess
    from app.s11 import gate
    from app.s11 import operator
    allowed, backends = [], []
    def denied(*args, **kwargs):
        raise AssertionError("S27 forbids model, network, credentials and live entry")
    monkeypatch.setattr(subprocess, "Popen", denied)
    for name in ("create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, denied)
    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, denied)
    import winreg
    for name in ("OpenKey", "QueryValueEx", "EnumValue", "ConnectRegistry"):
        monkeypatch.setattr(winreg, name, denied)
    monkeypatch.setattr(gate, "approved_run", denied)
    monkeypatch.setattr(operator, "run_approved_trial", denied)
    original_import = builtins.__import__
    def checked_import(name, *args, **kwargs):
        if name.split(".")[0] in {"torch", "torchaudio", "irodori_tts", "transformers",
                "huggingface_hub", "silentcipher", "sounddevice"}:
            denied()
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", checked_import)
    native_dll = ctypes.WinDLL
    def fixed_dll(name, *args, **kwargs):
        assert name in {"kernel32", "advapi32"}
        assert not args and kwargs == {"use_last_error": True}
        return native_dll(name, **kwargs)
    monkeypatch.setattr(ctypes, "WinDLL", fixed_dll)
    original_start = _DiagnosticProcess.start
    def fixed_start(process, command, cwd, environment, **kwargs):
        assert any(command == spec.command and cwd == spec.cwd
                   and environment == spec.environment for spec in allowed)
        assert len(kwargs["stdio_handles"]) == 3
        return original_start(process, command, cwd, environment, **kwargs)
    monkeypatch.setattr(_DiagnosticProcess, "start", fixed_start)
    def make(spec, *, close_observer=None):
        assert type(spec) is FixedFakeSpec
        allowed.append(spec)
        def backend_factory(candidate):
            assert candidate is spec
            primitives = _load_win32_primitives()
            class ObservedJob(primitives.Job):
                def __init__(self):
                    self.process_images = {}
                    super().__init__(image_observer=self.observe_image)
                def observe_image(self, event):
                    if event.code != 3:
                        return
                    query = self.kernel.QueryFullProcessImageNameW
                    query.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD,
                        ctypes.wintypes.LPWSTR, ctypes.POINTER(ctypes.wintypes.DWORD)]
                    query.restype = ctypes.wintypes.BOOL
                    size = ctypes.wintypes.DWORD(32768)
                    image = ctypes.create_unicode_buffer(size.value)
                    self.process_images[event.pid] = (image.value if query(
                        event.data.create.process, 0, image, ctypes.byref(size)) else None)
            injected = SimpleNamespace(Job=ObservedJob, Process=primitives.Process,
                Record=primitives.Record, Pipe=primitives.Pipe, configure=primitives.configure)
            backend = Win32Backend(candidate, primitives=injected)
            backend.test_creator = get_ident()
            backends.append(backend)
            return backend
        return NativePeer(spec, backend_factory=backend_factory, close_observer=close_observer)
    yield make, backends
    # No teardown replacement owner, forced timeout, or success inference.
    assert all(backend.returned for backend in backends)


def assert_physical_return(backend):
    assert backend.returned and backend._owner == backend.test_creator
    assert backend._tree_returned and backend._direct_returned
    assert backend.stdout_eof and backend.stderr_eof and backend.writer_complete
    snapshot = backend.job.return_snapshot
    assert snapshot["scope"] == "debug-tree-exact-handles"
    assert snapshot["job_total"] == len(snapshot["members"]) == len(backend.job.records)
    assert snapshot["job_total"] >= 1 and snapshot["job_active"] == 0
    assert snapshot["direct_wait"] == 0
    # Windows venv redirector starts base Python and its hidden console host.
    expected_images = {str(Path(path).resolve()).casefold() for path in
        (sys.executable, sys._base_executable, Path(os.environ["SystemRoot"]) / "System32/conhost.exe")}
    assert set(backend.job.process_images) == set(backend.job.records)
    assert {str(Path(path).resolve()).casefold() if path else None
            for path in backend.job.process_images.values()} <= expected_images, backend.job.process_images
    assert all(member["creation"] > 0 and member["wait"] == 0 for member in snapshot["members"])
    assert backend.job.verified and backend._evidence == ()
    assert backend.job.handle is None
    assert not backend.process.info.process and not backend.process.info.thread
    for pipe in backend.pipes.values():
        assert not pipe.pending and not pipe.parent and not pipe.child
        assert not pipe.overlapped.event and not pipe.descriptor.value
        assert all(receipt.state == "succeeded" for receipt in pipe._releases.values())
    assert all(receipt.state == "succeeded" for receipt in backend.job._releases.values())
    assert all(receipt.state == "succeeded" for receipt in backend.process._releases.values())
    (backend.spec.root / "native-return.json").write_text(json.dumps(dict(
        scope="s27-fixed-fake-only", tree=snapshot, direct_exit=backend.exit_code,
        normal_exit=backend.normal_exit, returned=backend.returned,
        stdout_eof=backend.stdout_eof, stderr_eof=backend.stderr_eof,
        writer_complete=backend.writer_complete,
        images={str(pid): Path(image).name for pid, image in backend.job.process_images.items()},
        release_receipts="all-succeeded"), ensure_ascii=True, indent=2), encoding="utf-8")


def synth_for(spec, fixed_native):
    make, backends = fixed_native
    peer = make(spec)
    return WorkerSynthesizer(peer_factory=lambda _: peer, model_id=spec.model_id,
                             output_dir=spec.output_root), peer, backends


def test_fixed_fake_native_roundtrip_and_exact_shutdown(tmp_path, fixed_native):
    spec = FixedFakeSpec(tmp_path / "native")
    synth, peer, backends = synth_for(spec, fixed_native)
    try:
        synth.prepare("synthetic-character")
        output = Path(spec.output_root) / "clip.wav"
        synth.generate("合成の接続確認です。", output)
        with wave.open(str(output), "rb") as wav:
            assert wav.getparams()[:3] == (1, 2, 24000)
            assert wav.getnframes() == 2400 and wav.readframes(2400) != bytes(4800)
    finally:
        synth.close()
    assert len(backends) == 1 and peer.returned and not peer.historical_close_failure
    assert backends[0].normal_exit
    assert_physical_return(backends[0])


def test_thread_exit_progress_is_observed_before_exact_native_return(tmp_path, fixed_native):
    spec = FixedFakeSpec(tmp_path / "native", fault="shutdown_thread_burst")
    synth, peer, backends = synth_for(spec, fixed_native)
    observations = []
    peer._close_observer = observations.append
    try:
        synth.prepare("synthetic-character")
    finally:
        synth.close()
    assert [record["phase"] for record in observations] == [
        "started", "shutdown_ack", "return_wait", "returned"]
    start, ack, waiting, returned = observations
    assert all(record["returned"] is False for record in (start, ack, waiting))
    assert returned["returned"] and not returned["historical_close_failure"]
    assert returned["native"]["debug_events_pumped"] >= start["native"]["debug_events_pumped"] + 256
    assert start["observed_at"] <= ack["observed_at"] <= returned["observed_at"]
    assert returned["native"]["last_job_accounting"]["active"] == 0
    assert all(member["exit_seen"] for member in returned["native"]["observed_members"])
    assert_physical_return(backends[0])
    (spec.root / "native-close-observations.json").write_text(
        json.dumps(observations, indent=2), encoding="utf-8")


@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancel"])
def test_fixed_fake_abort_retains_same_native_owner_until_return(tmp_path, fixed_native, cancel):
    spec = FixedFakeSpec(tmp_path / "native", fault="hang_generate",
        timeouts=TtsTimeouts(start=10, preload=10, prepare=5, generate=.15 if not cancel else 5, shutdown=5))
    synth, peer, backends = synth_for(spec, fixed_native)
    event = Event()
    timer = None
    try:
        synth.prepare("synthetic-character")
        backend = backends[0]
        owned = backend.job, backend.process, tuple(backend.pipes.values())
        if cancel:
            timer = Timer(.15, event.set)
            timer.start()
        with pytest.raises(TtsWorkerError, match="^audio_cancelled$" if cancel else "^audio_worker_timeout$"):
            synth.generate_cancellable("合成の接続確認です。", Path(spec.output_root) / "clip.wav", event)
        assert peer._backend is backend and len(backends) == 1
        assert owned == (backend.job, backend.process, tuple(backend.pipes.values()))
        assert not synth.ready
        assert_physical_return(backend)
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()
        synth.close()


def test_shutdown_ack_does_not_hide_abnormal_exit(tmp_path, fixed_native):
    spec = FixedFakeSpec(tmp_path / "native", fault="shutdown_crash_after_ack")
    synth, peer, backends = synth_for(spec, fixed_native)
    synth.prepare("synthetic-character")
    with pytest.raises(TtsWorkerError, match="^audio_worker_close_failed$"):
        synth.close()
    assert peer.returned and peer.historical_close_failure
    assert backends[0].exit_code == 9 and not backends[0].normal_exit
    assert_physical_return(backends[0])
    synth.close()
    assert peer.historical_close_failure


def test_fixed_venv_fake_inherits_gui_debug_heap_policy_and_returns_exactly(tmp_path, fixed_native):
    spec = FixedFakeSpec(tmp_path / "heap-native", fault="debug_heap_disabled")
    synth, peer, backends = synth_for(spec, fixed_native)
    parent_setting = os.environ.get("_NO_DEBUG_HEAP")
    try:
        synth.prepare("synthetic-character")
    finally:
        synth.close()
    assert os.environ.get("_NO_DEBUG_HEAP") == parent_setting
    backend = backends[0]
    assert peer.returned and backend.normal_exit and not peer.historical_close_failure
    assert_physical_return(backend)
    receipt = json.loads((spec.root / "worker-debug-heap-fake.json").read_text(encoding="utf-8"))
    assert receipt["debugger_present"] is True and receipt["nt_global_flags"] & 0x70 == 0
    assert any(row["pid"] == receipt["worker_pid"] and row["creation"] == receipt["worker_creation"]
               for row in backend.job.return_snapshot["members"])
    image = backend.job.process_images[receipt["worker_pid"]]
    assert Path(image).resolve() == Path(sys._base_executable).resolve()


@pytest.mark.parametrize("fault,phases", [
    ("shutdown_non_daemon_wait", ["thread_waiting", "main_returned"]),
    ("shutdown_atexit_wait", ["main_returned", "atexit_waiting"]),
])
def test_main_return_does_not_replace_interpreter_and_exact_native_return(tmp_path, fixed_native, fault, phases):
    spec = FixedFakeSpec(tmp_path / "native", fault=fault,
        timeouts=TtsTimeouts(start=10, preload=10, prepare=5, generate=5, shutdown=.5))
    synth, peer, backends = synth_for(spec, fixed_native)
    observations, requests = [], []
    peer._close_observer = observations.append
    original_request = peer.request
    def requested(frame, cancel_event=None):
        requests.append(frame["type"])
        return original_request(frame, cancel_event)
    peer.request = requested
    synth.prepare("synthetic-character")
    backend = backends[0]
    owned = backend.job, backend.process, tuple(backend.pipes.values())
    with pytest.raises(TtsWorkerError, match="^audio_worker_timeout$"):
        synth.close()
    assert peer._backend is backend and len(backends) == 1
    assert owned == (backend.job, backend.process, tuple(backend.pipes.values()))
    assert peer.returned and peer.historical_close_failure and synth.historical_close_failure
    assert backend.exit_code == 124 and not backend.normal_exit
    assert [record["phase"] for record in observations] == [
        "started", "shutdown_ack", "return_wait", "abort_wait", "returned"]
    assert not observations[-2]["returned"] and observations[-2]["failure"] == "audio_worker_timeout"
    trace = spec.root / "synthetic-finalization.jsonl"
    assert [json.loads(line)["phase"] for line in trace.read_text(encoding="utf-8").splitlines()] == phases
    assert_physical_return(backend)
    before = list(requests), list(observations), backend._debug_events_pumped
    synth.close()
    assert requests.count("shutdown") == 1
    assert before == (requests, observations, backend._debug_events_pumped)
    assert peer.historical_close_failure


@pytest.mark.parametrize("fault,marker_count,normal", [
    ("finalization_normal", 3, True),
    ("finalization_thread_wait", 1, False),
    ("finalization_atexit_wait", 2, False),
    ("finalization_tail_wait", 3, False),
])
def test_finalization_markers_bound_waits_without_replacing_native_return(tmp_path, fixed_native, fault, marker_count, normal):
    from app.s11.finalization import verify_finalization
    spec = FixedFakeSpec(tmp_path / "native", fault=fault,
        timeouts=TtsTimeouts(start=10, preload=10, prepare=5, generate=5, shutdown=1))
    synth, peer, backends = synth_for(spec, fixed_native)
    synth.prepare("synthetic-character")
    backend = backends[0]
    if normal:
        synth.close()
    else:
        with pytest.raises(TtsWorkerError, match="^audio_worker_timeout$"):
            synth.close()
    assert peer._backend is backend and len(backends) == 1
    assert peer.returned and backend.normal_exit is normal
    assert peer.historical_close_failure is (not normal)
    assert_physical_return(backend)
    evidence = spec.root / "evidence"
    records = [json.loads(path.read_text(encoding="utf-8"))
               for path in evidence.glob("child-finalization-*.json")]
    records.sort(key=lambda row: row["sequence"])
    assert [row["phase"] for row in records] == [
        "thread_shutdown_entered", "atexit_entered", "atexit_tail"][:marker_count]
    assert [row["sequence"] for row in records] == list(range(1, marker_count + 1))
    assert not list(evidence.glob("*.pending"))
    session = SimpleNamespace(plan=SimpleNamespace(root=str(spec.root), fingerprint="a" * 64))
    if marker_count == 3:
        verify_finalization(session)
    else:
        with pytest.raises(ValueError):
            verify_finalization(session)
    synth.close()
    assert peer.historical_close_failure is (not normal)


@pytest.mark.parametrize("fault,verdict", [("finalization_normal", "PASS"), ("finalization_tail_cpu", "UNKNOWN")])
def test_s11_s24_operator_nonlive_uses_actual_native_fake(qapp, tmp_path, fixed_native, fault, verdict):
    from app.s11.finalization import verify_finalization
    from app.s11.gate import TrialPlan, TrialSession
    from app.s11.operator import _run
    from app.s11.transport import RestrictedPeer, _allocate, _close_observer
    root = tmp_path / "trial"
    launch = replace(synthetic_launch_spec(output_root=root / "chat/audio"), work_root=str(root / "runtime"))
    plan = TrialPlan(launch, str(root), (),
        dict(name="synthetic GPU", uuid="synthetic-uuid", pci_bus_id="synthetic-pci"))
    session = TrialSession(plan, live=False)
    session.initialize()
    peers = []
    def factory(spec):
        assert spec == launch and not session.live
        _allocate(session)
        spec = FixedFakeSpec(root / "native", fault=fault,
            timeouts=TtsTimeouts(start=10, preload=10, prepare=5, generate=5, shutdown=1))
        inner = fixed_native[0](spec, close_observer=_close_observer(session))
        peer = RestrictedPeer(session, inner)
        peers.append(peer)
        return peer
    result = _run(session, factory)
    assert result["state"] == verdict and result["normal_exit"] == (verdict == "PASS")
    assert result["accepted_turns"] == result["synthetic_generation_count"] == 1
    assert result["sink_receipts"] == 1 and result["real_playback"] == 0
    assert result["counts"] == dict(start=1, worker=1, preload=1, claim_character=1, generate=1, shutdown=1)
    assert all(result["closure"][key] for key in ("controller_closed", "storage_closed", "audio_closed"))
    assert len(peers) == len(fixed_native[1]) == 1 and peers[0].returned
    backend = fixed_native[1][0]
    assert backend.test_creator != get_ident()
    assert_physical_return(backend)
    evidence_session = SimpleNamespace(plan=SimpleNamespace(root=backend.spec.cwd, fingerprint="a" * 64))
    verify_finalization(evidence_session)
    if fault == "finalization_tail_cpu":
        assert json.loads((backend.spec.root / "synthetic-finalization.jsonl").read_text(encoding="utf-8")) == {
            "phase": "atexit_cpu_active"}
        abort = json.loads((root / "evidence/native-close-abort_wait.json").read_text(encoding="utf-8"))
        returned = json.loads((root / "evidence/native-close-returned.json").read_text(encoding="utf-8"))
        assert abort["failure"] == returned["failure"] == "audio_worker_timeout"
        assert not abort["returned"] and returned["returned"] and returned["historical_close_failure"]
        assert peers[0].historical_close_failure and not backend.normal_exit
        assert result["failure"] == "s11_close_failed"
    db = root / "chat/conversations/conversations.sqlite3"
    with sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True) as connection:
        assert connection.execute("SELECT status,user_text,assistant_text FROM turns").fetchall() == [
            ("SUCCEEDED", plan.user, plan.assistant)]
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert json.loads((root / "evidence/result.json").read_text(encoding="utf-8"))["state"] == verdict
    assert json.loads((root / "evidence/closure.json").read_text(encoding="utf-8")) == result["closure"]
