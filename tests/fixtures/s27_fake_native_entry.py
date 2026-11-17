"""S27固定stdlib子。モデルentryを経由せず、bootstrap一行だけを消費する。"""
from pathlib import Path
import runpy
import sys
from threading import Event, Thread


BOOTSTRAP = b'{"schema":"puella-s27-fixed-fake-v1"}\n'
FAULTS = {"none", "hang_generate", "shutdown_crash_after_ack", "shutdown_thread_burst"}


def main():
    if (not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode
            or len(sys.argv) != 2 or sys.argv[1] not in FAULTS):
        raise SystemExit(2)
    if sys.stdin.buffer.readline(65537) != BOOTSTRAP:
        raise SystemExit(3)

    def audit(event, args):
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
    stop = Event()
    threads = []
    fault = sys.argv[1]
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


if __name__ == "__main__":
    main()
