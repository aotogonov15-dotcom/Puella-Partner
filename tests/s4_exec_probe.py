"""Actual S4 CLI under explicit synthetic environment and deny-by-default guards."""
import argparse
import builtins
import contextlib
import hashlib
import importlib.abc
import io
import json
import os
from pathlib import Path
import socket
import sys

parser = argparse.ArgumentParser()
parser.add_argument("scenario")
parser.add_argument("sandbox")
args = parser.parse_args()
root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
sandbox = Path(args.sandbox)
state = {"environment_lookups": 0, "network_attempts": 0, "credential_file_reads": 0, "forbidden_imports": 0}


class ForbidLegacyAndSDK(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        forbidden = ("openai", "torch", "app.main", "app.main_window", "app.product_composition",
                     "app.services.conversation_store", "app.services.product_persistence",
                     "app.services.openai_chat_service", "app.services.tts_service",
                     "app.services.emergency", "app.services.recovery")
        if args.scenario not in ("offline", "offline-close-block", "offline-gui"):
            forbidden += ("httpx", "httpcore", "app.s4.runner")
        if args.scenario in ("default", "preview", "live", "invalid-key", "invalid-limit", "invalid-mode"):
            forbidden += ("app.s1.storage",)
        if any(fullname == name or fullname.startswith(name + ".") for name in forbidden):
            state["forbidden_imports"] += 1
            raise AssertionError("forbidden_dependency")


sys.meta_path.insert(0, ForbidLegacyAndSDK())
original_get, original_item = os._Environ.get, os._Environ.__getitem__
forbidden_env = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE"}


def guarded_get(self, key, default=None):
    if key.upper().startswith("OPENAI_") or key.upper() in forbidden_env:
        state["environment_lookups"] += 1
        raise AssertionError("credential_network_environment_lookup")
    return original_get(self, key, default)


def guarded_item(self, key):
    if key.upper().startswith("OPENAI_") or key.upper() in forbidden_env:
        state["environment_lookups"] += 1
        raise AssertionError("credential_network_environment_lookup")
    return original_item(self, key)


def no_network(*positional, **keyword):
    state["network_attempts"] += 1
    raise AssertionError("network_attempt")


def secret_path(file):
    if isinstance(file, (str, bytes, os.PathLike)):
        name = os.path.basename(os.fsdecode(file)).lower()
        return name.startswith(".env") or name in ("auth.json", "credentials.json")
    return False


original_builtin_open, original_io_open, original_os_open = builtins.open, io.open, os.open


def guarded_builtin_open(file, *positional, **keyword):
    if secret_path(file):
        state["credential_file_reads"] += 1
        raise AssertionError("credential_file_access")
    return original_builtin_open(file, *positional, **keyword)


def guarded_io_open(file, *positional, **keyword):
    if secret_path(file):
        state["credential_file_reads"] += 1
        raise AssertionError("credential_file_access")
    return original_io_open(file, *positional, **keyword)


def guarded_os_open(file, *positional, **keyword):
    if secret_path(file):
        state["credential_file_reads"] += 1
        raise AssertionError("credential_file_access")
    return original_os_open(file, *positional, **keyword)


os._Environ.get, os._Environ.__getitem__ = guarded_get, guarded_item
builtins.open, io.open, os.open = guarded_builtin_open, guarded_io_open, guarded_os_open
socket.create_connection = socket.getaddrinfo = socket.gethostbyname = socket.gethostbyname_ex = no_network
socket.gethostbyaddr = socket.getnameinfo = no_network
socket.socket.connect = socket.socket.connect_ex = socket.socket.sendto = no_network


def hashes():
    return {str(path.relative_to(sandbox)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sandbox.rglob("*") if path.is_file()} if sandbox.exists() else {}


def run():
    from app.s4.__main__ import main
    cases = {
        "default": [], "preview": ["--preview"],
        "offline": ["--offline", "--sandbox", str(sandbox)],
        "offline-gui": ["--offline", "--gui", "--sandbox", str(sandbox)],
        "offline-close-block": ["--offline", "--sandbox", str(sandbox)],
        "reuse": ["--offline", "--sandbox", str(sandbox)],
        "live": ["--live", "--sandbox", str(sandbox)],
        "invalid-key": ["--api-key", "synthetic-private-invalid-key"],
        "invalid-limit": ["--offline", "--max-posts", "3", "--sandbox", str(sandbox)],
        "invalid-mode": ["--live", "--offline", "--sandbox", str(sandbox)],
        "missing-sandbox": ["--offline"],
    }
    assert args.scenario in cases
    if args.scenario == "reuse":
        assert sandbox.exists()
    else:
        assert not sandbox.exists()
    before = hashes()
    close_probe = {"held": True, "waiting_observed": False, "manual_retries": 0, "failed": False}
    if args.scenario == "offline-close-block":
        from PySide6.QtCore import QTimer
        from app.llm.http_offline import SyntheticBackend, SyntheticNetworkStream
        from app.s4 import runner
        original_create = runner.create_offline_trial
        class CloseFaultStream(SyntheticNetworkStream):
            def close(self):
                if close_probe["held"]:
                    raise OSError("synthetic-private-close-detail")
                super().close()
        class CloseFaultBackend(SyntheticBackend):
            def connect_tcp(self, *positional, **keyword):
                stream = CloseFaultStream(self.wire, delay=.001)
                self.streams.append(stream)
                return stream
        def create_with_fault(target, **options):
            trial = original_create(target, backend_factory=lambda index, control: CloseFaultBackend(),
                                    close_timeout=.05, **options)
            timer = QTimer(trial)
            timer.setInterval(5)
            def observe_wait_and_manually_retry():
                summary = trial.summary()
                if (summary["wait_state"] == "awaiting_cleanup" and summary["phase"] == "closing"
                        and summary["halt_reason"] == "unconfirmed" and trial.controller.can_retry_cleanup):
                    try:
                        assert not summary["normal_exit"] and not summary["trial_passed"]
                        assert summary["post_attempts"] == 1 and summary["reserved_posts"] == 1
                        assert not summary["physical_return_confirmed"]
                        close_probe["waiting_observed"] = True
                    except AssertionError:
                        close_probe["failed"] = True
                    finally:
                        close_probe["held"] = False
                        if trial.controller.retry():
                            close_probe["manual_retries"] += 1
                        else:
                            close_probe["failed"] = True
                        timer.stop()
            timer.timeout.connect(observe_wait_and_manually_retry)
            timer.start()
            trial._entry_fault_timer = timer
            return trial
        runner.create_offline_trial = create_with_fault
    output, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        try:
            code = main(cases[args.scenario])
        except SystemExit as error:
            code = error.code
    combined = output.getvalue() + errors.getvalue()
    assert "synthetic-private" not in combined
    assert "synthetic-s4-offline-token" not in combined
    assert "synthetic-environment-secret" not in combined
    result = {"scenario": args.scenario, "exit_code": code}
    if args.scenario in ("default", "preview"):
        assert code == 0 and not errors.getvalue()
        value = json.loads(output.getvalue())
        assert value["model"] == "gpt-4.1-mini" and value["max_posts"] == 2
        assert value["live_gate"] == "CLOSED" and value["live_ready"] is False
        assert value["input_token_count_verified"] is False
        assert value["model_deprecated"] is True and value["model_shutdown_on"] == "2027-01-14"
        assert value["estimated_total_usd"] == "0.0018432" and value["cap_usd"] == "0.05"
        assert value["estimate_is_billing_hard_cap"] is False
        assert len(value["requests"]) == 2
        for request in value["requests"]:
            body = request["body"]
            assert body["model"] == "gpt-4.1-mini" and body["max_output_tokens"] == 64
            assert body["store"] is False and body["stream"] is True
            assert len(body["input"]) == 1 and body["input"][0]["role"] == "user"
            assert request["instructions_plus_input_utf8_bytes"] <= 1024
            assert len(request["body_sha256"]) == 64
        result["plan_sha256"] = value["plan_sha256"]
        assert not sandbox.exists()
    elif args.scenario in ("offline", "offline-close-block", "offline-gui"):
        notices = [json.loads(line) for line in errors.getvalue().splitlines() if line]
        for notice in notices:
            assert set(notice) == {"event", "mode", "wait_state", "phase", "normal_exit"}
            assert notice["event"] == "trial_waiting" and notice["mode"] == "offline"
            assert notice["wait_state"] == "awaiting_cleanup" and notice["normal_exit"] is False
            assert notice["phase"] in ("first_running", "second_running", "closing")
        value = json.loads(output.getvalue())
        assert "接続確認" not in combined and "模擬返答" not in combined
        if args.scenario == "offline-close-block":
            assert code == 2 and notices
            assert close_probe["waiting_observed"] and close_probe["manual_retries"] == 1
            assert not close_probe["failed"]
            assert value["normal_exit"] is True and value["trial_passed"] is False
            assert value["physical_return_confirmed"] is True
            assert value["post_attempts"] == 1 and value["reserved_posts"] == 1
            assert value["turn_statuses"] == ["SUCCEEDED", "NOT_RUN"]
            assert value["halt_reason"] == "unconfirmed"
            result.update(normal_exit=True, trial_passed=False, post_attempts=1,
                          waiting_observed=True, manual_retries=1)
        else:
            assert code == 0
            assert value["mode"] == "offline" and value["reserved_posts"] == 2 and value["post_attempts"] == 2
            assert value["normal_exit"] is True and value["trial_passed"] is True
            assert value["physical_return_confirmed"] is True
            assert value["turn_statuses"][0] == "SUCCEEDED"
            assert value["turn_statuses"][1] in ("CANCELLED", "SUCCEEDED")
            assert value["halt_reason"] == "complete"
            assert len(value["plan_sha256"]) == 64
            result.update(normal_exit=True, trial_passed=True, post_attempts=2, plan_sha256=value["plan_sha256"])
        assert sandbox.exists() and any(path.suffix == ".sqlite3" for path in sandbox.rglob("*"))
        for path in sandbox.rglob("*"):
            if path.is_file():
                contents = path.read_bytes()
                assert b"synthetic-s4-offline-token" not in contents
                assert b"synthetic-environment-secret" not in contents
    else:
        assert code == 2 and not output.getvalue()
        assert errors.getvalue()
        if args.scenario == "live":
            assert "CLOSED" in errors.getvalue()
        if args.scenario == "reuse":
            assert hashes() == before
        else:
            assert not sandbox.exists()
    assert state == {"environment_lookups": 0, "network_attempts": 0, "credential_file_reads": 0, "forbidden_imports": 0}
    return {**result, **state, "pass": True}


try:
    result = run()
except BaseException as error:
    print(json.dumps({"scenario": args.scenario, "failure_type": type(error).__name__}))
    raise SystemExit(3)
print(json.dumps(result))
