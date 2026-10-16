"""Stage B のfake-only CLI。実loader/実workerへの切替flagは提供しない。"""

import argparse
import json
import time

from app.smoke.stage_b import LoadPlan
from app.smoke.stage_b_process import FakeLoadRun


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "python", "upstream", "ffmpeg", "device", "dtype"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--watermark", required=True, choices=["disabled"])
    parser.add_argument("--fake", required=True, action="store_true")
    parser.add_argument("--scenario", choices=["success", "failure", "hang", "abnormal"], default="success")
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args(argv)
    run = FakeLoadRun()  # Keep exact custody even if run/cleanup loses its return.
    try:
        plan = LoadPlan(args.root, args.python, args.upstream, args.ffmpeg, args.device, args.dtype, args.watermark)
        report = run.run(plan, scenario=args.scenario, timeout=args.timeout)
    except BaseException:
        run.shutdown()
        # No successful/physical-return claim or CLI exit while cleanup is unknown.
        # Permanent OS failure can keep this diagnostic blocked; it is not a new
        # product shutdown policy. Retry cleanup, never resubmit the child.
        while run.process is not None or run.job is not None:
            try:
                run.cleanup()
            except Exception:
                time.sleep(0.05)
        parser.exit(2, "Stage B fake load refused; no real loader enabled.\n")
    print(json.dumps(report))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
