"""Stage B load-only CLI。既定Fake、実GPU計算は別承認後の明示選択専用。"""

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
    backend = parser.add_mutually_exclusive_group()
    backend.add_argument("--fake", action="store_true")
    backend.add_argument("--real-load", action="store_true")
    parser.add_argument("--acknowledge-gpu-compute", action="store_true")
    parser.add_argument("--nvml")
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--scenario", choices=["success", "failure", "hang", "abnormal"], default="success")
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args(argv)
    run = FakeLoadRun()  # Keep exact custody even if run/cleanup loses its return.
    try:
        plan = LoadPlan(args.root, args.python, args.upstream, args.ffmpeg, args.device, args.dtype, args.watermark)
        from dataclasses import replace
        plan = replace(plan, backend="real" if args.real_load else "fake",
            acknowledge_gpu_compute=args.acknowledge_gpu_compute, nvml=args.nvml)
        if args.preflight_only:
            from app.smoke.paths import IsolationError
            if args.scenario != "success":
                raise IsolationError("preflight does not execute fault scenarios")
            report = plan.preflight()
        else:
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
        parser.exit(2, "Stage B load refused or cleanup failed.\n")
    print(json.dumps(report))
    return 0 if report["status"] in {"ok", "preflight_ok"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
