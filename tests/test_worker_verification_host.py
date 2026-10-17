"""長時間run前の外側watchdog帰還probe。実SDK/モデル/Qtを使わない。"""

import os
import sys

import pytest

from scripts.observe_worker_verification import VerificationHost


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows verification host")


def run(host, script, tmp_path, *, timeout=2):
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    return host.run([sys.executable, "-I", "-B", "-S", "-c", script], tmp_path, env, timeout=timeout)


@pytest.mark.parametrize("mode", ["normal", "hang", "descendant", "outer_exit"])
def test_watchdog_native_wait_stop_and_public_post_wait(tmp_path, mode):
    host = VerificationHost()
    script = "pass"
    if mode == "hang":
        script = "import time; time.sleep(60)"
    elif mode in {"descendant", "outer_exit"}:
        script = ("import os,subprocess,sys,time; "
                  "subprocess.Popen([sys.executable,'-I','-B','-S','-c','import time; time.sleep(60)']); "
                  + ("time.sleep(60)" if mode == "descendant" else "os._exit(0)"))
    report = run(host, script, tmp_path, timeout=.7 if mode != "normal" else 2)
    assert not report["host_error"] and not report["observation_errors"], report
    assert report["physical_return"] and report["job_active"] == 0
    assert report["creation"] > 0 and report["pid"] > 0
    assert report["status"] == ("exited" if mode == "normal" else
                                "residual_processes" if mode == "outer_exit" else "timeout")
    assert report["seconds"] <= report["threshold_seconds"] + 10
    waits = [e for e in host.events if e["operation"] == "WaitForSingleObject"]
    assert waits and all(e["raw_result"] in (0, 258) and e["after_ns"] >= e["before_ns"] for e in waits)
    assert any(e["operation"] == "public_post_wait" and e["raw_result"] == 0 for e in host.events)
    if mode != "normal":
        decision = next(e for e in host.events if e["operation"] == "stop_decision")
        termination = next(e for e in host.events if e["operation"] == "TerminateJobObject")
        assert decision["before_ns"] <= termination["before_ns"] <= termination["after_ns"]


def test_watchdog_assignment_failure_stops_suspended_exact_process(tmp_path):
    host = VerificationHost()
    host.kernel.AssignProcessToJobObject = lambda *a: False
    report = run(host, "import time; time.sleep(60)", tmp_path)
    assert report["host_error"] and report["status"] == "start_failed"
    assert report["physical_return"] and report["job_active"] == 0
    assert any(e["operation"] == "TerminateProcess" and e["raw_result"] for e in host.events)


def test_watchdog_observation_failure_does_not_prevent_stop(tmp_path):
    class BrokenLedger(list):
        def append(self, value):
            raise RuntimeError("synthetic observation failure")
    host = VerificationHost()
    host.events = BrokenLedger()
    report = run(host, "import time; time.sleep(60)", tmp_path, timeout=.5)
    assert report["status"] == "timeout" and not report["host_error"]
    assert report["physical_return"] and report["job_active"] == 0
    assert report["observation_errors"] > 0
