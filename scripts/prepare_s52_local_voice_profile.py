"""S51実機PASSに基づくローカル音声プロファイルを読み取り検証して作成する。"""

from hashlib import file_digest, sha256
import os
from pathlib import Path
import stat
import sys


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).absolute().parents[1]))

from app.normal.irodori_launch import canonical
from app.s11 import gate
from app.s11.session_gate import _file_identity, _plain
from app.services.emergency_files import WindowsPrivacy
from scripts import s51_daily_launch_pilot as s51


SOURCE_ROOT = s51.ANCHOR / "outputs/s51-daily-launch-voice-20261125-e276b211fb06-once"
SOURCE_EXECUTION = "0a8a79a3088b869f089f01c3083a71abaf43e434"
SOURCE_RESULT_SHA256 = "202805655e0462d55f502a1288525c0000f9b8ebedb09ec18b8c3ff2a7d6eed0"
PROFILE_PATH = s51.ANCHOR / "outputs/s52-local-voice-preparation/runtime.json"
PROFILE_SCHEMA = "puella-s52-local-voice-profile-v1"


def _require(condition, code):
    if not condition:
        gate.refused(code)


def _launch_fields(plan):
    record = plan.launch.record()
    del record["output_root"], record["work_root"]
    return record


def _verified_plan():
    result, raw = s51._canonical_receipt(SOURCE_ROOT / "evidence/result.json")
    _require(sha256(raw).hexdigest() == SOURCE_RESULT_SHA256
             and result.get("schema") == s51.GUI_SCHEMA and result.get("outcome") == "PASS"
             and result.get("execution_sha") == SOURCE_EXECUTION and result.get("scope_sha256") == s51.SCOPE_SHA256
             and result.get("attempts") == s51.COUNTS[-1], "s52_source_result_changed")
    first, second = s51._bundle(SOURCE_ROOT, SOURCE_EXECUTION, result["bundle_sha256"])
    _require(_launch_fields(first) == _launch_fields(second) and first.settings == second.settings
             and first.gpu_record == second.gpu_record and first.pins == second.pins,
             "s52_source_runtime_changed")
    return first


def _runtime_pins(plan):
    launch = plan.launch
    interpreter = Path(launch.interpreter)
    venv = interpreter.parent.parent
    roots = tuple(Path(path) for path in (launch.source_root, launch.site_packages, launch.tokenizer,
                  launch.caption_tokenizer, launch.silentcipher_root, *launch.dll_directories) if path is not None)
    pins = {Path(item.path): item for item in plan.pins}
    _require(len(pins) == len(plan.pins), "s52_runtime_pins_unconfirmed")
    base_dlls = [path for path in pins if path.name == "python311.dll" and not path.is_relative_to(venv)
                 and path.with_name("python.exe") in pins]
    _require(len(base_dlls) == 1, "s52_base_python_unconfirmed")
    base_dll, = base_dlls
    exact = {interpreter, venv / "pyvenv.cfg", base_dll.with_name("python.exe"), base_dll,
             Path(launch.checkpoint), Path(launch.codec)}
    _require(exact <= pins.keys() and all(any(path.is_relative_to(root) for path in pins) for root in roots),
             "s52_runtime_pins_unconfirmed")
    # S51's plan pins include evidence and first-party files. Admit only the
    # named runtime dependencies and the key files reviewed for those roots.
    return tuple(pins[path] for path in sorted(pins, key=str)
                 if path in exact or any(path.is_relative_to(root) for root in (*roots, venv)))


def _verify_pin(pin):
    path = gate.safe_path(pin.path, exists=True)
    before = path.lstat()
    identity = _file_identity(before)
    _require(_plain(before) and stat.S_ISREG(before.st_mode) and before.st_nlink == 1
             and before.st_size == pin.bytes, "s52_runtime_file_changed")
    with path.open("rb") as stream:
        _require(_file_identity(os.fstat(stream.fileno())) == identity, "s52_runtime_file_changed")
        digest = file_digest(stream, "sha256").hexdigest()
        _require(digest == pin.sha256 and _file_identity(os.fstat(stream.fileno())) == identity,
                 "s52_runtime_file_changed")
    after = path.lstat()
    _require(_plain(after) and _file_identity(after) == identity, "s52_runtime_file_changed")
    return dict(pin.record(), device=before.st_dev, inode=before.st_ino, mtime_ns=before.st_mtime_ns)


def prepare_profile():
    """Publish to an exclusive private directory and return only hash and file count."""
    destination = gate.safe_path(PROFILE_PATH)
    _require(os.name == "nt" and not destination.parent.exists(), "s52_profile_location_refused")
    plan = _verified_plan()
    profile = dict(schema=PROFILE_SCHEMA, launch=_launch_fields(plan), settings=dict(plan.settings),
                   gpu=plan.gpu_record, files=[_verify_pin(pin) for pin in _runtime_pins(plan)])
    expected = canonical(profile) + b"\n"
    privacy = WindowsPrivacy(strict_release=True)
    with privacy.fresh_directory(destination.parent):
        gate.write_once(destination, profile)
        privacy.check(destination, directory=False)
        _require(gate.read_bounded(destination) == expected, "s52_profile_write_unconfirmed")
    return sha256(expected).hexdigest(), len(profile["files"])


def install_profile(startup_path):
    """One-time setup of the reviewed runtime, without touching startup.json."""
    from app.normal.local_voice_runtime import PROFILE_DIR, PROFILE_FILE, PROFILE_SHA256, load_profile

    source = load_profile(PROFILE_PATH)
    source.verify_runtime()
    expected = gate.read_bounded(source.path)
    _require(sha256(expected).hexdigest() == PROFILE_SHA256, "s52_source_profile_changed")
    directory = gate.safe_path(startup_path.parent / PROFILE_DIR)
    target = directory / PROFILE_FILE
    privacy = WindowsPrivacy(strict_release=True)
    if os.path.lexists(directory):
        privacy._check_path_acl(gate.safe_path(directory, exists=True), directory=True)
        privacy._check_path_acl(gate.safe_path(target, exists=True))
        _require(gate.read_bounded(target) == expected, "s52_install_location_occupied")
        return target
    directory.parent.mkdir(parents=True, exist_ok=True)
    with privacy.fresh_directory(directory):
        gate.write_once(target, gate.decode(expected))
        privacy._check_path_acl(gate.safe_path(target, exists=True))
        _require(gate.read_bounded(target) == expected, "s52_install_unconfirmed")
    return target


if __name__ == "__main__":
    args = sys.argv[1:]
    if args not in ([], ["--install"]):
        raise SystemExit(2)
    try:
        if args:
            from app.normal.startup import default_startup_path

            install_profile(default_startup_path())
            print("LOCAL_VOICE_PROFILE_INSTALLED")
        else:
            digest, count = prepare_profile()
            print(f"PROFILE_SHA256={digest} FILES={count}")
    except Exception as error:
        print(s51._error_code(error), file=sys.stderr)
        raise SystemExit(3) from None
