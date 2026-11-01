"""SID/ACL隔離の自己検証に成功した場合だけ限定pytestを起動する。"""

import json
import os
from pathlib import Path
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_boundary_proof import boundary_proof
from native_request_diagnostics import create_context, finish_host


def boundary_events_since(root, before):
    """Read appended records, including a Windows PID/log reused after preflight."""
    paths = set(root.glob("boundary-*.jsonl"))
    if set(before) - paths:
        raise RuntimeError("boundary evidence disappeared")
    events = []
    for path in paths:
        lines = path.read_text(encoding="utf-8").splitlines()
        offset = before.get(path, 0)
        if len(lines) < offset:
            raise RuntimeError("boundary evidence truncated")
        events.extend(json.loads(line) for line in lines[offset:])
    return events


def main():
    repo = Path(__file__).resolve().parents[1]
    root = Path(sys.argv[1]).resolve()
    fixture_root = Path(sys.argv[2]).resolve()
    if (not root.is_relative_to(repo / "outputs") or root.exists() or fixture_root == root
            or fixture_root.is_relative_to(repo) and not fixture_root.is_relative_to(root)
            or fixture_root.exists()):
        raise ValueError("new outputs evidence and separate fixtures outside repository or inside that evidence required")
    root.mkdir(parents=True)
    fixture_root.mkdir(parents=True)
    run_id = uuid4().hex
    diagnostic_context = create_context(root, run_id)
    # Native Qt/shell caches must never use the repository's working directory.
    working_directory = root / "work"
    working_directory.mkdir()
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
    for key, name in dict(HOME="home", USERPROFILE="home", LOCALAPPDATA="local", APPDATA="roaming",
                          TEMP="tmp", TMP="tmp", TMPDIR="tmp").items():
        path = root / name
        path.mkdir(exist_ok=True)
        env[key] = str(path)
    arguments = sys.argv[3:]
    windows_gui = "--windows-gui" in arguments
    arguments = [value for value in arguments if value != "--windows-gui"]
    env.update(PUELLA_NATIVE_TEST_ROOT=str(root), PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1",
               PUELLA_NATIVE_FIXTURE_ROOT=str(fixture_root),
               PYTHONUTF8="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
               QT_QPA_PLATFORM="windows" if windows_gui else "offscreen")
    env["PATH"] = str(Path(env["SystemRoot"]) / "System32")
    sys.path.insert(0, str(repo))
    from scripts.observe_worker_verification import VerificationHost
    bootstrap = repo / "scripts/native_test_bootstrap.py"
    reports = []

    def run(label, mode, arguments, expected, denial=None):
        # Each host owns and physically reaps the complete test process tree.
        before = {path: len(path.read_text(encoding="utf-8").splitlines())
                  for path in root.glob("boundary-*.jsonl")}
        command = [sys.executable, "-I", "-S", "-B", str(bootstrap), str(root), mode, *arguments]
        host = VerificationHost()
        result = host.run(command, working_directory, env, timeout=180)
        diagnostic = finish_host(root, run_id, result) if label == 'pytest' else 'UNKNOWN'
        reports.append(dict(label=label, command=command, working_directory=str(working_directory),
                            expected_exit=expected, host=result, run_id=run_id,
                            diagnostic_context=diagnostic_context, request_diagnostic=diagnostic))
        (root / "runs.json").write_text(json.dumps(reports, indent=2), encoding="utf-8")
        print(json.dumps(dict(label=label, host=result)), flush=True)
        if (result["status"] != "exited" or result["exit_code"] != expected or not result["physical_return"]
                or result["job_active"] or result["host_error"] or result["observation_errors"]):
            raise RuntimeError("isolation precondition/verification failed: " + label)
        events = boundary_events_since(root, before)
        denied = [(event["boundary"], event.get("target")) for event in events if event["kind"] == "violation"]
        ready = [event for event in events if event["kind"] == "ready"]
        finished = [event for event in events if event["kind"] == "finished"]
        children = sum(event["kind"] == "child-launched" for event in events)
        if denied != ([] if denial is None else [denial]) or not boundary_proof(events)['valid']:
            raise RuntimeError("exact boundary/process evidence mismatch: " + label)

    run("before-import", "probe", ["clean"], 0)
    for label, boundary in (("credential", "credential-or-network"),
                            ("network", "credential-or-network"), ("sdk", "sdk-constructor")):
        run("reject-" + label, "probe", [label], 86, (boundary, None))
    run("fixture-writable", "probe", ["fixture-writable"], 0)
    for label in ("sid", "acl", "ordinal", "raw-library", "unguarded-child", "raw-child"):
        expected = {"sid": ("native-library", "advapi32.dll"), "acl": ("native-library", "advapi32.dll"),
                    "raw-library": ("native-library", "advapi32.dll"), "ordinal": ("native-symbol", "#ordinal"),
                    "unguarded-child": ("child-environment", None), "raw-child": ("unguarded-child", None)}
        run("reject-" + label, "probe", [label], 86, expected[label])
    for symbol in ("OpenProcessToken", "GetTokenInformation", "ConvertSidToStringSidW",
                   "GetNamedSecurityInfoW", "SetNamedSecurityInfoW", "GetSecurityInfo", "SetSecurityInfo",
                   "ConvertStringSecurityDescriptorToSecurityDescriptorW", "GetProcAddress", "CreateProcessW"):
        run("reject-symbol-" + symbol, "probe", ["symbol", symbol], 86, ("native-symbol", symbol))
    run("guarded-child", "probe", ["child"], 0, ("native-library", "advapi32.dll"))
    run("reject-warm-native-cache","probe",["warm-native-cache"],86,("native-symbol","CreateProcessW"))
    run("reject-changed-native-environment","probe",["changed-native-environment"],86,("unguarded-native-fake","environment"))
    for target in ("cache", "output", "gui", "preserved-gui"):
        run("reject-protected-" + target, "probe", ["protected-read", target], 86, ("protected-read", None))
    probe = root / "collection_probe.py"
    probe.write_text("import ctypes\ntry:\n    ctypes.WinDLL('advapi32.dll').GetNamedSecurityInfoW\n"
                     "except RuntimeError:\n    pass\ndef test_caught_import_violation():\n    assert True\n",
                     encoding="utf-8")
    run("caught-import-in-pytest", "pytest", ["-p", "no:cacheprovider", "-q",
        "--log-file=" + str(root / "preflight-pytest.log"), str(probe)], 86, ("native-library", "advapi32.dll"))
    events = [json.loads(line) for path in root.glob("boundary-*.jsonl")
              for line in path.read_text(encoding="utf-8").splitlines()]
    assert sum(event["kind"] == "ready" for event in events) == len(reports) + 1
    assert sum(event["kind"] == "finished" for event in events) == len(reports) + 1
    (root / "preflight.json").write_text(json.dumps(dict(ready=True, processes=len(reports) + 1,
        expected_rejections=True, target_collection_started=False)), encoding="utf-8")
    if arguments == ["--preflight-only"]:
        return 0
    preflight_offsets = {path: len(path.read_text(encoding="utf-8").splitlines())
                         for path in root.glob("boundary-*.jsonl")}
    # Separate appended target records from intentional-denial probes. Windows
    # may reuse a PID, so excluding an entire existing filename loses evidence.
    arguments = ["-p", "no:cacheprovider", "-vv", "--durations=10",
                 "--log-file=" + str(root / "pytest.log"),
                 "--basetemp=" + str(fixture_root / "t"),
                 "--junitxml=" + str(root / "result.xml"), *arguments]
    run("pytest", "pytest", arguments, 0)
    evidence = boundary_events_since(root, preflight_offsets)
    ready = sum(event["kind"] == "ready" for event in evidence)
    finished = sum(event["kind"] == "finished" for event in evidence)
    launched = sum(event["kind"] == "child-launched" for event in evidence)
    violations = sum(event["kind"] == "violation" for event in evidence)
    proof=boundary_proof(evidence)
    valid = proof['valid'] and violations == 0
    proof['valid']=valid
    (root / "verification.json").write_text(json.dumps(proof), encoding="utf-8")
    if not valid:
        raise RuntimeError("descendant isolation evidence incomplete or violated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
