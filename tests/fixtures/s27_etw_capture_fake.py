"""File receipts linking the capture-window probe to the existing Native Fake."""
import json
import os
from pathlib import Path
import sys
from time import monotonic, sleep, time_ns


def publish(root, name, record):
    with (root / name).open("x", encoding="ascii") as stream:
        json.dump(record, stream)


def main():
    assert os.environ.get("PUELLA_S27_NATIVE_FAKE") == "1"
    mode, folder, *args = sys.argv[1:]
    root = Path(folder).resolve(strict=True)
    if mode == "open":
        publish(root, "capture-open.json", dict(unix_ns=time_ns()))
        return 0
    assert mode == "native" and args in (["finalization_normal-3-True"], ["finalization_tail_wait-3-False"])
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    import pytest
    from app.normal.native_peer import NativePeer

    observe = NativePeer._observe_close

    def witness(peer, phase, failure=None):
        result = observe(peer, phase, failure)
        path = root / f"native-{phase}.json"
        if phase in ("started", "shutdown_ack", "returned") and not path.exists():
            publish(root, path.name, dict(phase=phase, unix_ns=time_ns(), returned=peer.returned))
        if phase == "started":
            # Only this fixture waits before sending the synthetic shutdown.
            deadline = monotonic() + 4
            while not (root / "capture-open.json").exists() and monotonic() < deadline:
                sleep(.005)
        return result

    with pytest.MonkeyPatch.context() as fake:
        fake.setattr(NativePeer, "_observe_close", witness)
        return int(pytest.main(["-q", "-p", "no:cacheprovider", "--basetemp", str(root / "native-tmp"),
            "tests/test_s27_native_windows.py::test_finalization_markers_bound_waits_without_replacing_native_return["
            + args[0] + "]"]))


if __name__ == "__main__":
    sys.exit(main())
