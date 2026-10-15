"""-I -Bで実行するstdlib-only入口。torch/upstreamは今回importしない。"""

import os
from pathlib import Path
import runpy
import sys


def main():
    mode, root = sys.argv[1:3]
    root = Path(root)
    if Path.cwd() != root / "worker" or not sys.dont_write_bytecode:
        raise SystemExit("invalid isolated bootstrap")
    # -I ignores PYTHON* environment, so enforce interpreter state directly.
    sys.dont_write_bytecode = True
    for name in ("TMP", "TEMP", "HF_HOME", "TORCH_HOME", "NUMBA_CACHE_DIR"):
        if not Path(os.environ.get(name, "")).is_relative_to(root):
            raise SystemExit("missing isolated cache")
    if mode != "--fake":
        # Future code must retain cwd/env/-I/-B and insert the explicit source
        # into sys.path BEFORE run_module('irodori_tts.local_worker'). That
        # import is deliberately unavailable pending review/separate consent.
        raise SystemExit("real TTS disabled pending independent review and approval")
    runpy.run_path(str(Path(__file__).with_name("fake_worker.py")), run_name="__main__")


if __name__ == "__main__":
    main()
