"""Stage C OS帰還testだけの外側controller。モデル/SDK/Qtなし。"""

import os
import subprocess
import sys

mode, entrypoint, root = sys.argv[1:]
if mode == "short_descendants":
    for _ in range(3):
        subprocess.run([sys.executable, "-I", "-B", "-S", "-c", "pass"], check=True)
if mode in {"pipe_holder", "outer_exit"}:
    subprocess.Popen([sys.executable, "-I", "-B", "-S", "-c", "import time; time.sleep(60)"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
child = subprocess.Popen([sys.executable, "-I", "-B", "-S", entrypoint,
                          "--stage-c-fake", root, "success"])
if mode == "outer_exit":
    os._exit(0)
raise SystemExit(child.wait())
