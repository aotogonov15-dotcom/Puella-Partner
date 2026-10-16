"""承認された3系統の既存public cacheだけを専用rootへ実体copyする。"""

import argparse

from app.smoke.paths import SmokePaths
from app.smoke.stage_b_assets import prepare_assets


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--source-cache", required=True)
    args = parser.parse_args(argv)
    try:
        paths = SmokePaths(args.root).prepare()
        prepare_assets(paths, args.source_cache)
    except Exception:
        parser.exit(2, "Stage B asset preparation refused.\n")
    print("Stage B public cache verified; watermark=disabled; no model loaded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
