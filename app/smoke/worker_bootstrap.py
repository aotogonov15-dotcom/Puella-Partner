"""-I -Bで実行するstdlib-only入口。torch/upstreamは今回importしない。"""

import os
from pathlib import Path
import runpy
import sys


def main():
    mode, root = sys.argv[1:3]
    root = Path(root)
    if mode == '--personal-local-first-trial':
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from app.smoke.personal_local_trial_entry import main as trial_main
        trial_main(*sys.argv[1:])
        return
    if mode == "--reviewed-real":
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from app.smoke.tts_real_entry import main as real_main
        real_main(*sys.argv[1:])
        return
    if mode == "--stage-c-fake":
        # Dedicated -S path: no site hooks, upstream, model or product graph.
        if not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode:
            raise SystemExit("invalid Stage C interpreter flags")
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from app.smoke.stage_c_child import main as stage_c_main
        stage_c_main(root, sys.argv[3:])
        return
    if Path.cwd() != root / "worker" or not sys.dont_write_bytecode:
        raise SystemExit("invalid isolated bootstrap")
    # -I ignores PYTHON* environment, so enforce interpreter state directly.
    sys.dont_write_bytecode = True
    for name in ("TMP", "TEMP", "HF_HOME", "TORCH_HOME", "NUMBA_CACHE_DIR"):
        if not Path(os.environ.get(name, "")).is_relative_to(root):
            raise SystemExit("missing isolated cache")
    if mode != "--fake":
        if mode != "--real-disabled" or len(sys.argv) != 4:
            raise SystemExit("invalid worker mode")
        source = Path(sys.argv[3])
        if not source.is_absolute() or not (source / "irodori_tts" / "local_worker.py").is_file():
            raise SystemExit("missing explicit worker source")
        # -I removes ambient cwd/PYTHONPATH; only the explicit source is added.
        # The actual run_module import stays disabled pending separate consent.
        sys.path.insert(0, str(source))
        raise SystemExit("real TTS disabled pending independent review and approval")
    runpy.run_path(str(Path(__file__).with_name("fake_worker.py")), run_name="__main__")


if __name__ == "__main__":
    main()
