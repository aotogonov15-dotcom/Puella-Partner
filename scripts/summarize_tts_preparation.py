"""Read two fixed local evidence records; print only allowlisted scalars.

No subprocess/native library/asset access, write, retry or launch authority.
Exit 0 means the records could be read, not that the GPU operation succeeded.
"""
import json
from pathlib import Path
import stat
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.smoke.stage_b_diagnostics import copy_manifest_summary, gpu_inventory_summary

MAX_RECORD_BYTES = 1024 * 1024


def _record(directory, name):
    try:
        path = directory / name
        for part in (path, *path.parents):
            facts = part.lstat()
            if stat.S_ISLNK(facts.st_mode) or getattr(facts, "st_file_attributes", 0) & 0x400:
                return None
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        with path.open("rb") as stream:
            data = stream.read(MAX_RECORD_BYTES + 1)
        if len(data) > MAX_RECORD_BYTES:
            return None
        value = json.loads(data)
        return value if type(value) is dict else None
    except Exception:
        # Never stringify an exception: JSON errors and paths can be private.
        return None


def summarize(directory):
    gpu = _record(directory, "gpu-inventory.private.json")
    copies = _record(directory, "copied-inputs.private.json")
    return dict(kind="RECORDED_METADATA_ONLY", records_read=gpu is not None and copies is not None,
                gpu=gpu_inventory_summary(gpu), copies=copy_manifest_summary(copies))


def main(arguments=None):
    args = sys.argv[1:] if arguments is None else arguments
    if len(args) != 1:
        print('{"status":"USAGE_ERROR"}')
        return 2
    result = summarize(Path(args[0]).absolute())
    print(json.dumps(result, sort_keys=True))
    return 0 if result["records_read"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
