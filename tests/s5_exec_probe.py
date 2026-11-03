"""Fresh-process S5 CLI proofs with synthetic-only environment and denied real I/O."""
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
state = dict(environment_lookups=0, network_attempts=0, credential_file_reads=0,
             registry_attempts=0, forbidden_imports=0)


class DenyUnsafeImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "winreg":
            state["registry_attempts"] += 1
            raise AssertionError("actual_registry_import")
        forbidden = ("openai", "torch", "app.smoke", "app.main", "app.main_window",
                     "app.product_composition", "app.services.conversation_store",
                     "app.services.product_persistence", "app.services.openai_chat_service",
                     "app.services.tts_service", "app.services.emergency", "app.services.recovery")
        if any(fullname == name or fullname.startswith(name + ".") for name in forbidden):
            state["forbidden_imports"] += 1
            raise AssertionError("forbidden_dependency")


sys.meta_path.insert(0, DenyUnsafeImports())


def audit_registry(event, arguments):
    # Covers native winreg calls even if a module was imported by Python startup.
    if event.startswith("winreg."):
        state["registry_attempts"] += 1
        raise AssertionError("actual_registry_access")
    if event == "ctypes.dlopen" and arguments and "advapi32" in str(arguments[0]).lower():
        state["registry_attempts"] += 1
        raise AssertionError("actual_registry_native_access")


sys.addaudithook(audit_registry)
original_get, original_item = os._Environ.get, os._Environ.__getitem__
forbidden_env = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                 "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE"}


def check_env(key):
    if key.upper().startswith("OPENAI_") or key.upper() in forbidden_env:
        state["environment_lookups"] += 1
        raise AssertionError("credential_network_environment_lookup")


def guarded_get(self, key, default=None):
    check_env(key)
    return original_get(self, key, default)


def guarded_item(self, key):
    check_env(key)
    return original_item(self, key)


def no_network(*positional, **keyword):
    state["network_attempts"] += 1
    raise AssertionError("network_attempt")


def secret_path(file):
    if isinstance(file, (str, bytes, os.PathLike)):
        name = os.path.basename(os.fsdecode(file)).lower()
        return name.startswith(".env") or name in ("auth.json", "credentials.json")
    return False


def guarded_open(original):
    def opening(file, *positional, **keyword):
        if secret_path(file):
            state["credential_file_reads"] += 1
            raise AssertionError("credential_file_access")
        return original(file, *positional, **keyword)
    return opening


os._Environ.get, os._Environ.__getitem__ = guarded_get, guarded_item
builtins.open, io.open, os.open = (guarded_open(builtins.open), guarded_open(io.open),
                                  guarded_open(os.open))
socket.create_connection = socket.getaddrinfo = socket.gethostbyname = no_network
socket.gethostbyname_ex = socket.gethostbyaddr = socket.getnameinfo = no_network
socket.socket.connect = socket.socket.connect_ex = socket.socket.sendto = no_network


def hashes():
    return {str(path.relative_to(sandbox)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sandbox.rglob("*") if path.is_file()} if sandbox.exists() else {}


def run():
    from app.s5.__main__ import main
    cases = {
        "default": [], "preview": ["--preview"],
        "live": ["--live", "--sandbox", str(sandbox)],
        "offline": ["--offline", "--sandbox", str(sandbox)],
        "offline-gui": ["--offline", "--gui", "--sandbox", str(sandbox)],
        "reuse": ["--offline", "--sandbox", str(sandbox)],
        "invalid-key": ["--api-key", "synthetic-private-invalid-key"],
        "invalid-limit": ["--offline", "--max-posts", "3", "--sandbox", str(sandbox)],
        "invalid-mode": ["--live", "--offline", "--sandbox", str(sandbox)],
        "missing-sandbox": ["--offline"], "gui-without-offline": ["--gui"],
    }
    assert args.scenario in cases
    assert sandbox.exists() == (args.scenario == "reuse")
    before = hashes()
    output, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        try:
            code = main(cases[args.scenario])
        except SystemExit as error:
            code = error.code
    combined = output.getvalue() + errors.getvalue()
    for private in ("synthetic-private", "synthetic-environment-secret",
                    "synthetic-s4-offline-token", "synthetic-s5-offline-token"):
        assert private not in combined
    result = dict(scenario=args.scenario, exit_code=code)
    if args.scenario in ("default", "preview"):
        assert code == 0 and not errors.getvalue()
        value = json.loads(output.getvalue())
        assert value["model"] == "gpt-4.1-mini" and value["max_posts"] == 2
        assert value["live_gate"] == "CLOSED" and value["live_ready"] is False
        assert value["cap_usd"] == "0.05" and value["estimated_total_usd"] == "0.0018432"
        assert value["plan_sha256"] == "6b05ed0cb9761268cfd6d8fbfffc19115f8d93391fd95fa29f5dd4e8eb8bcdef"
        assert value["input_token_count_verified"] is False
        assert value["estimate_is_billing_hard_cap"] is False
        assert len(value["requests"]) == 2
        for request in value["requests"]:
            body = request["body"]
            assert body["model"] == "gpt-4.1-mini" and body["max_output_tokens"] == 64
            assert body["store"] is False and body["stream"] is True
            assert body["tools"] == [] and body["tool_choice"] == "none"
            assert len(body["input"]) == 1 and body["input"][0]["role"] == "user"
            assert request["instructions_plus_input_utf8_bytes"] <= 1024
        result["plan_sha256"] = value["plan_sha256"]
        assert not sandbox.exists()
    elif args.scenario in ("offline", "offline-gui"):
        notices = [json.loads(line) for line in errors.getvalue().splitlines() if line]
        for notice in notices:
            assert notice["event"] == "trial_waiting" and notice["normal_exit"] is False
            assert notice["mode"] == "s5-offline"
        value = json.loads(output.getvalue())
        assert code == 0 and value["mode"] == "s5-offline"
        assert value["post_attempts"] == 2 and value["reserved_posts"] == 2
        assert value["normal_exit"] and value["trial_passed"] and value["physical_return_confirmed"]
        assert value["turn_statuses"][0] == "SUCCEEDED"
        assert value["turn_statuses"][1] in ("SUCCEEDED", "CANCELLED")
        assert value["plan_sha256"] == "6b05ed0cb9761268cfd6d8fbfffc19115f8d93391fd95fa29f5dd4e8eb8bcdef"
        assert "接続確認" not in combined and "模擬返答" not in combined
        result.update(normal_exit=True, trial_passed=True, post_attempts=2,
                      plan_sha256=value["plan_sha256"])
        assert sandbox.exists() and any(path.suffix == ".sqlite3" for path in sandbox.rglob("*"))
        for path in sandbox.rglob("*"):
            if path.is_file():
                contents = path.read_bytes()
                assert b"synthetic-environment-secret" not in contents
                assert b"synthetic-s5-offline-token" not in contents
                assert b"synthetic-s4-offline-token" not in contents
    else:
        assert code == 2 and not output.getvalue() and errors.getvalue()
        if args.scenario == "live":
            assert "CLOSED" in errors.getvalue()
        if args.scenario == "reuse":
            assert hashes() == before
        else:
            assert not sandbox.exists()
    assert not any(state.values())
    return {**result, **state, "pass": True}


try:
    result = run()
except BaseException as error:
    print(json.dumps({"scenario": args.scenario, "failure_type": type(error).__name__}))
    raise SystemExit(3)
print(json.dumps(result))
