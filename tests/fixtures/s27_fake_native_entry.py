"""S27固定stdlib子。モデルentryを経由せず、bootstrap一行だけを消費する。"""
from pathlib import Path
import atexit
import json
import os
import runpy
import sys
from threading import Event, Thread
from time import monotonic, thread_time
from types import SimpleNamespace


BOOTSTRAP = b'{"schema":"puella-s27-fixed-fake-v1"}\n'
FINALIZATION_FAULTS = {"shutdown_non_daemon_wait", "shutdown_atexit_wait"}
OBSERVED_FAULTS = {"finalization_normal", "finalization_thread_wait",
                   "finalization_atexit_wait", "finalization_tail_wait", "finalization_tail_cpu"}
FAULTS = {"none", "hang_generate", "shutdown_crash_after_ack", "shutdown_thread_burst",
          "debug_heap_disabled"} | FINALIZATION_FAULTS | OBSERVED_FAULTS


def record_phase(phase):
    with Path("synthetic-finalization.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(dict(phase=phase)) + "\n")


def main():
    if (not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode
            or len(sys.argv) != 2 or sys.argv[1] not in FAULTS):
        raise SystemExit(2)
    if sys.stdin.buffer.readline(65537) != BOOTSTRAP:
        raise SystemExit(3)

    heap_probe = sys.argv[1] == "debug_heap_disabled"
    if heap_probe:
        import ctypes  # stdlib initialization precedes the tightly scoped probe.
        system = Path(os.environ["SystemRoot"]) / "System32"
        allowed_symbols = {str(system / "kernel32.dll"): {"IsDebuggerPresent", "GetCurrentProcess", "GetProcessTimes"},
                           str(system / "ntdll.dll"): {"RtlGetNtGlobalFlags"}}

    def audit(event, args):
        if heap_probe and event == "ctypes.dlopen" and args[0] in allowed_symbols:
            return
        if (heap_probe and event == "ctypes.dlsym"
                and args[1] in allowed_symbols.get(args[0]._name, ())):
            return
        if (event.startswith("winreg.") or event.startswith("socket.")
                or event.startswith("ctypes.") or event == "subprocess.Popen"
                or event in {"os.system", "os.startfile", "os.spawn", "os.exec"}):
            raise RuntimeError("s27_child_boundary_refused")
        if event == "import" and args[0].split(".")[0] in {
                "torch", "torchaudio", "irodori_tts", "transformers",
                "huggingface_hub", "silentcipher", "sounddevice"}:
            raise RuntimeError("s27_child_model_refused")
    sys.addaudithook(audit)
    source = Path(__file__).resolve().parents[2] / "app/normal/fake_tts_worker.py"
    if heap_probe:
        sys.path.insert(0, str(source.parents[2]))
        from app.s11.entry import _check_worker_debug_heap
        assert os.environ.get("_NO_DEBUG_HEAP") == "1"
        heap = _check_worker_debug_heap(os.environ["SystemRoot"])
        Path("worker-debug-heap-fake.json").write_text(json.dumps(heap), encoding="utf-8")
    arm_late = child_observer = None
    if sys.argv[1] in OBSERVED_FAULTS:
        sys.path.insert(0, str(source.parents[2]))
        from app.s11.entry import _child_close_observer
        from app.s11.finalization import register_finalization
        session = SimpleNamespace(plan=SimpleNamespace(root=str(Path.cwd()), fingerprint="a" * 64),
                                  clock=monotonic)
        Path("evidence").mkdir()
        if sys.argv[1] == "finalization_tail_wait":
            # An earlier callback runs AFTER our tail. All markers still do
            # not prove all Python callbacks, native finalization or OS exit.
            atexit.register(lambda: Event().wait())
        elif sys.argv[1] == "finalization_tail_cpu":
            def busy_atexit():
                until = monotonic() + 3
                active_at = thread_time() + .030
                while monotonic() < until and thread_time() < active_at:
                    pass
                if thread_time() >= active_at:
                    record_phase("atexit_cpu_active")
                while monotonic() < until:
                    pass
            atexit.register(busy_atexit)
        arm_late = register_finalization(session)
        child_observer = _child_close_observer(session)
    stop = Event()
    threads = []
    fault = sys.argv[1]
    if heap_probe or fault in FINALIZATION_FAULTS | OBSERVED_FAULTS:
        fault = "none"
    try:
        if fault == "shutdown_thread_burst":
            for _ in range(256):
                thread = Thread(target=stop.wait)
                thread.start()
                threads.append(thread)
            fault = "none"
        runpy.run_path(str(source))["serve"]("synthetic-a", fault)
    finally:
        # serve emits the shutdown ACK before this stdlib-only teardown starts.
        stop.set()
        for thread in threads:
            thread.join()
    if sys.argv[1] in {"shutdown_non_daemon_wait", "finalization_thread_wait"}:
        ready = Event()
        def held_thread():
            record_phase("thread_waiting")
            ready.set()
            Event().wait()
        Thread(target=held_thread, daemon=False).start()
        ready.wait()
    elif sys.argv[1] in {"shutdown_atexit_wait", "finalization_atexit_wait"}:
        def held_atexit():
            record_phase("atexit_waiting")
            Event().wait()
        atexit.register(held_atexit)
    if arm_late is not None:
        for phase in ("worker_returned", "dependencies_released", "runtime_released", "entry_returned"):
            child_observer(phase)
        arm_late()


if __name__ == "__main__":
    main()
    if sys.argv[1] in FINALIZATION_FAULTS:
        # This is after the actual main frame returned. The existing Native
        # owner's bounded shutdown will stop and exactly collect this child.
        record_phase("main_returned")
