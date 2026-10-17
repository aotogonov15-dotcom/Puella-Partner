"""明示Python/entrypoint/rootでStage C Fakeを一回検証する。"""

import argparse
import json

from app.smoke.stage_c import IsolatedWorkerRun, WorkerPlan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", required=True)
    parser.add_argument("--entrypoint", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--fake", action="store_true", required=True)
    args = parser.parse_args()
    owner = IsolatedWorkerRun()
    report = owner.run(WorkerPlan(args.python, args.entrypoint, args.root))
    print(json.dumps(report))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
