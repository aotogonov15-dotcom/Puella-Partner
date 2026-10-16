"""Cold dill-only/guard probe。torch/GPU/追加native DLLを明示拒否する。"""

import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace


def main():
    repo, root, site = map(Path, sys.argv[1:4])
    sys.path.insert(0, str(repo))
    from app.smoke.stage_b import FakeLoader, STAGES
    from app.smoke.stage_b_child import diagnose_load, install_guard
    from app.smoke.stage_b_diagnostics import GuardRefusal, exception_diagnostic
    from app.smoke.stage_b_measurements import Measurements

    forbidden = {"torch", "torchaudio", "torchcodec", "transformers", "irodori_tts", "dacvae", "silentcipher", "openai"}
    class NoModel:
        def find_spec(self, fullname, path=None, target=None):
            if fullname.split(".")[0] in forbidden:
                raise AssertionError("model import attempted")
    sys.meta_path.insert(0, NoModel())
    events = []
    def audit(event, args):
        if event == "open" and args[0] == os.devnull:
            events.append(dict(event=event, target="os.devnull", mode=args[1], flags=args[2]))
        if event == "ctypes.dlopen" and args[0] is not None and Path(str(args[0])).name.lower() not in {"kernel32", "kernel32.dll"}:
            raise AssertionError("additional native DLL attempted")
    sys.addaudithook(audit)
    install_guard(root, [root, repo / "app" / "smoke", Path(sys.base_prefix), site.parent.parent],
                  real=sys.argv[4] == "real")
    sys.path.insert(0, str(site))
    measurements = Measurements(device="cuda:0", mode="fake")
    records = []
    def publish(report, code):
        records.append(dict(report, python_exit=code, run_id="d" * 32))
    selected = SimpleNamespace(backend="fake", synthetic=True, device="cuda:0", dtype="bf16",
        validate=lambda **kw: SimpleNamespace(_stage_b_assets={stage: [] for stage in STAGES}))
    def bind(resources):
        resources.diagnostics.enter("dependency_import", "dill")
        import dill
        resources.loader = FakeLoader(observe=measurements)
    code = diagnose_load(selected, None, measurements, bind, publish)
    assert code == 0
    assert len(events) == 9 and not forbidden.intersection(sys.modules)
    allowed = events.copy()
    blocked = []
    def refuse(label, event, *args):
        try:
            sys.audit(event, *args)
        except GuardRefusal as error:
            blocked.append(dict(case=label, diagnostic=exception_diagnostic(error, "dependency_import", "dill")))
        else:
            raise AssertionError("unsafe audit operation accepted: " + label)

    read_flags = os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT
    targets = ["NUL", "nul.txt", "nul.", "nul ", "./nul", str(root / "nul"), str(root / "nul.txt"),
        "CON", "PRN", "AUX", "COM1", "LPT1", "CONIN$", "CONOUT$", "COM¹", "LPT²",
        str(root / "CON"), str(root / "CON.txt"), str(root / "CON .txt"), str(root / "CON:stream"),
        r"\\.\NUL", r"\\.\CON", r"\\?\C:\NUL", r"\??\NUL", "//./NUL"]
    for index, target in enumerate(targets):
        refuse("device_" + str(index), "open", target, "r", read_flags)
    for mode, flags in [("a", read_flags | os.O_APPEND), ("x", read_flags | os.O_EXCL | os.O_CREAT),
            ("w+", read_flags | os.O_RDWR | os.O_TRUNC | os.O_CREAT), ("r", read_flags | 0x40000000),
            ("r", os.O_RDONLY)]:
        refuse("devnull_mode", "open", os.devnull, mode, flags)
    refuse("outside_read", "open", str(root.parent / "private-test-file"), "r", read_flags)
    refuse("dependency_write", "open", str(site / "synthetic-new-file"), "w", os.O_WRONLY | os.O_CREAT)
    refuse("outside_write", "open", str(root.parent / "private-test-file"), "w", os.O_WRONLY | os.O_CREAT)
    refuse("nul_listdir", "os.listdir", os.devnull)
    refuse("nul_remove", "os.remove", os.devnull, -1)
    refuse("nul_rename", "os.rename", str(root / "file"), os.devnull, -1, -1)
    for target in (root / "cache" / "hf" / "hub" / "new", root / "licenses" / "new"):
        refuse("readonly", "open", str(target), "w", os.O_WRONLY | os.O_CREAT)
    if sys.argv[4] == "real":
        refuse("checkpoint", "open", str(root / "unexpected.pth"), "r", read_flags)
    # The exemption must not follow a dependency's reassignment of os.devnull.
    original_null = os.devnull
    try:
        os.devnull = str(root.parent / "private-test-file")
        refuse("mutated_devnull", "open", os.devnull, "r", read_flags)
    finally:
        os.devnull = original_null
    (root / "result.json").write_text(json.dumps(dict(allowed=allowed, blocked=blocked,
        report=records[-1], model_imports=[], actual_gpu_load_attempts=0)), encoding="utf-8")


if __name__ == "__main__":
    main()
