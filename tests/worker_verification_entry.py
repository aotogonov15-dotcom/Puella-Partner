"""許可されたpytestだけを外側Jobから実行する。実SDK/モデルimportは禁止。"""

import os
from pathlib import Path
import sys

repo = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(repo), str(repo / "tests")]
root, output, *tests = sys.argv[1:]
output = Path(output)
log = (output / "pytest.log").open("x", encoding="utf-8")
sys.stdout = sys.stderr = log
os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
os.environ["QT_QPA_PLATFORM"] = "offscreen"
FORBIDDEN = {"openai", "torch", "torchaudio", "torchcodec", "tensorflow", "jax", "jaxlib",
             "cupy", "triton", "dacvae", "irodori_tts", "silentcipher"}
assert not FORBIDDEN.intersection(sys.modules)


class NoRealBackend:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in FORBIDDEN:
            raise AssertionError("real backend import prohibited")


def audit(event, args):
    if event.startswith(("socket.connect", "socket.bind", "socket.getaddrinfo", "socket.sendto")):
        raise AssertionError("external networking prohibited")


sys.meta_path.insert(0, NoRealBackend())
sys.addaudithook(audit)
import pytest
from worker_verification_observer import Observer

native = "--verification-minimal-observer" not in tests
redact = "--verification-emergency-diagnostics" in tests
tests = [arg for arg in tests if arg not in {"--verification-minimal-observer", "--verification-emergency-diagnostics"}]
observer = Observer(output, native=native, redact_failures=redact)
prohibited = "tests/test_openai_chat_service.py::test_owned_sdk_client_is_created_with_retry_zero_and_closed"
exit_code = pytest.main([*tests, "-q", "-ra", "-p", "no:cacheprovider", "--basetemp=" + root,
                        "--junitxml=" + str(output / "pytest.xml"), "--deselect=" + prohibited],
                       plugins=[observer])
assert not FORBIDDEN.intersection(sys.modules)
observer.finish()
raise SystemExit(exit_code if not observer.errors else 2)
