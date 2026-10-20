"""Offline-only trial admission, durable cap, failure and distinct-PID proofs."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.models.chat_context_v2 import ChatContextSnapshotV2
from app.models.chat_execution import ResponseCompleteness
from app.models.conversation import ConversationId, TurnId
from app.models.model_capacity import CAPACITY, CapacityClock, CapacityRejected
from app.services.openai_chat_service import OpenAIChatServiceCancelled, OpenAIChatServiceError
from app.smoke.budget import RequestBudget
from app.smoke.paths import IsolationError
from app.smoke.trial import BoundedTrialService, LONG_TEXT, TrialPaths

REPO = Path(__file__).resolve().parents[1]
TRIAL = "a" * 32
STORE = "b" * 32
CONVERSATION = "c" * 32


def reopen(root, **kwargs):
    return TrialPaths(root, trial_id=TRIAL, model="gpt-5-mini", max_output_tokens=4096, **kwargs)


@pytest.fixture
def trial(tmp_path):
    return reopen(tmp_path / "trial").initialize()


def service(trial):
    result = BoundedTrialService(trial)
    result.store = SimpleNamespace(store_id=STORE)
    return result


def snapshot(number=1):
    return ChatContextSnapshotV2(ConversationId(CONVERSATION), "smoke-test", TurnId(f"{number:032x}"),
                                 number, "合成入力", LONG_TEXT, (), 0, number - 1)


def test_explicit_new_and_resume_no_reset(trial, tmp_path):
    assert len(LONG_TEXT) == 50000
    assert reopen(trial.root).reopen().identity == TRIAL
    with pytest.raises(IsolationError):
        reopen(trial.root).initialize()
    with pytest.raises(Exception):
        reopen(tmp_path / "absent").reopen()
    assert not (tmp_path / "absent").exists()
    for field in (dict(trial_id="d" * 32, model="gpt-5-mini", max_output_tokens=4096),
                  dict(trial_id=TRIAL, model="other", max_output_tokens=4096),
                  dict(trial_id=TRIAL, model="gpt-5-mini", max_output_tokens=32769),
                  dict(trial_id=TRIAL, model="gpt-5-mini", max_output_tokens=2048)):
        with pytest.raises(Exception):
            TrialPaths(trial.root, **field).reopen()


def test_three_slots_duplicates_and_no_provider_at_exhaustion(trial):
    provider = service(trial)
    for number in range(1, 4):
        result = provider.stream_snapshot_with_metrics(snapshot(number))
        assert result.completeness is ResponseCompleteness.COMPLETE
        assert len(provider.budget.inspect_trial()) == number
        with pytest.raises(OpenAIChatServiceError):
            provider.stream_snapshot_with_metrics(snapshot(number))
        assert len(provider._client.calls) == number
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(4))
    assert len(provider._client.calls) == 3
    assert all(c["model"] == CAPACITY.model and c["max_output_tokens"] == 4096
               and c["store"] is False and c["truncation"] == "disabled"
               and c["reasoning"] == {"effort": "minimal"} for c in provider._client.calls)
    assert all(c == {"max_retries": 0} for c in provider._client.options)
    with pytest.raises(OpenAIChatServiceError):
        provider.generate_reply("not a persistent snapshot")


@pytest.mark.parametrize("fault", ["auth", "timeout", "incomplete", "failed", "missing", "cancel"])
def test_failure_consumes_without_success_or_refund(trial, fault, monkeypatch):
    from app.smoke.fakes import FakeStream
    provider = service(trial)
    calls = []
    def stream(**kwargs):
        calls.append(True)
        if fault in {"auth", "timeout"}:
            raise PermissionError("dummy credential") if fault == "auth" else TimeoutError("synthetic")
        result = FakeStream()
        if fault == "missing":
            result.get_final_response = lambda: SimpleNamespace(output_text="must not speak")
        elif fault in {"incomplete", "failed"}:
            result.get_final_response = lambda: SimpleNamespace(status=fault, output_text="must not speak")
        return result
    monkeypatch.setattr(provider._client, "stream", stream)
    if fault in {"auth", "timeout", "cancel"}:
        with pytest.raises((OpenAIChatServiceError, OpenAIChatServiceCancelled)):
            provider.stream_snapshot_with_metrics(snapshot(), is_cancelled=lambda: fault == "cancel" and bool(calls))
    else:
        assert provider.stream_snapshot_with_metrics(snapshot()).completeness is not ResponseCompleteness.COMPLETE
    assert len(provider.budget.inspect_trial()) == 1 and len(calls) == 1


@pytest.mark.parametrize("point", ["publish_before", "publish_after", "commit_before", "commit_after"])
def test_quota_publication_unknown_never_recovers_slot(trial, monkeypatch, point):
    budget = RequestBudget(trial)
    publish = budget._publish
    connect = sqlite3.connect
    if point.startswith("publish"):
        def broken(path, value):
            if point == "publish_after":
                publish(path, value)
            else:
                path.with_suffix(".pending").write_bytes(b"partial")
            raise OSError("synthetic publication return loss")
        monkeypatch.setattr(budget, "_publish", broken)
    else:
        class Broken(sqlite3.Connection):
            def commit(self):
                if point == "commit_after":
                    super().commit()
                raise OSError("synthetic COMMIT uncertainty")
        monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, **kw, factory=Broken))
    with pytest.raises(OpenAIChatServiceError):
        budget.reserve_trial("d" * 64, CONVERSATION, STORE)
    monkeypatch.undo()
    if point == "commit_after":
        assert len(budget.inspect_trial()) == 1
        with pytest.raises(OpenAIChatServiceError):
            budget.reserve_trial("d" * 64, CONVERSATION, STORE)
    else:
        with pytest.raises(OpenAIChatServiceError):
            budget.reserve_trial("e" * 64, CONVERSATION, STORE)
    # No provider is present in this test: a consumed/uncertain reservation is
    # deliberately distinct from actual transport success.


def test_commit_return_loss_consumes_before_any_transport_entry(trial, monkeypatch):
    provider = service(trial)
    connect = sqlite3.connect
    class LostReturn(sqlite3.Connection):
        def commit(self):
            super().commit()
            raise OSError("synthetic commit return loss")
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, **kw, factory=LostReturn))
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot())
    assert provider._client.calls == [] and len(provider.budget.inspect_trial()) == 1
    monkeypatch.undo()
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot())
    for number in (2, 3):
        provider.stream_snapshot_with_metrics(snapshot(number))
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(4))
    assert len(provider._client.calls) == 2 and len(provider.budget.inspect_trial()) == 3


def test_publication_return_loss_blocks_transport_and_future_submissions(trial, monkeypatch):
    provider = service(trial)
    publish = provider.budget._publish
    def lost(path, value):
        publish(path, value)
        raise OSError("synthetic publication return loss")
    monkeypatch.setattr(provider.budget, "_publish", lost)
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot())
    assert provider._client.calls == []
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(2))
    assert provider._client.calls == []
    assert {p.name for p in trial.quota.iterdir()} == {"0000.json", "0001.json"}


@pytest.mark.parametrize("corrupt", ["delete_db", "reset", "schema", "delete_record", "alter_record", "plan", "character", "voice", "unknown", "settings"])
def test_changed_or_missing_data_fail_closed(trial, corrupt):
    RequestBudget(trial).reserve_trial("d" * 64, CONVERSATION, STORE)
    if corrupt == "delete_db":
        trial.budget.unlink()
    elif corrupt == "reset":
        with sqlite3.connect(trial.budget) as db:
            db.execute("UPDATE slots SET consumed=0")
            db.execute("DELETE FROM trial_requests")
    elif corrupt == "schema":
        with sqlite3.connect(trial.budget) as db:
            db.execute("CREATE TABLE unknown_config (value TEXT)")
    elif corrupt == "delete_record":
        (trial.quota / "0001.json").unlink()
    elif corrupt == "alter_record":
        (trial.quota / "0001.json").write_text("{}")
    elif corrupt == "plan":
        (trial.root / trial.TRIAL_MARKER).write_text("{}")
    elif corrupt == "character":
        (trial.characters / "smoke-test.json").write_text("{}")
    elif corrupt == "voice":
        (trial.voices / "smoke-voice.json").write_text("{}")
    elif corrupt == "settings":
        trial.settings.write_text("[unapproved]\nkey=dummy\n")
    else:
        (trial.root / "unknown.sqlite3").touch()
    with pytest.raises(Exception):
        reopen(trial.root).reopen()
    with pytest.raises(OpenAIChatServiceError):
        RequestBudget(trial).reserve_trial("e" * 64, CONVERSATION, STORE)


def test_capacity_before_budget_and_estimate_not_approval(trial):
    provider = service(trial)
    now = datetime(2026, 11, 19, tzinfo=timezone.utc).timestamp()
    provider.capacity_clock = CapacityClock(lambda: now, lambda: 0.)
    with pytest.raises(CapacityRejected):
        provider.stream_snapshot_with_metrics(snapshot())
    assert provider.budget.inspect_trial() == [] and provider._client.calls == []
    estimate = provider.estimate(input_usd_per_million="0.25", output_usd_per_million="2")
    assert estimate["wire_output_ceiling"] == 4096 and estimate["availability"] == "UNVERIFIED"
    assert not estimate["real_api_authorized"]
    provider = service(trial)
    with pytest.raises(CapacityRejected):
        provider.admit_content("あ" * 100000, "synthetic")
    assert provider.budget.inspect_trial() == []
    provider._client = None
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot())


def test_distinct_process_competition_and_abrupt_exit(trial):
    code = '''
import os, sys
from pathlib import Path
from app.smoke.trial import TrialPaths
from app.smoke.budget import RequestBudget
from app.services.openai_chat_service import OpenAIChatServiceError
p = TrialPaths(Path(sys.argv[1]), trial_id="a"*32, model="gpt-5-mini", max_output_tokens=4096)
try:
    RequestBudget(p).reserve_trial(sys.argv[2].zfill(64), "c"*32, "b"*32)
except OpenAIChatServiceError:
    sys.exit(7)
os._exit(32)
'''
    def launch(number):
        return subprocess.run([sys.executable, "-B", "-c", code, str(trial.root), str(number)],
                              cwd=REPO, capture_output=True, timeout=30).returncode
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(launch, range(1, 7)))
    assert sorted(results) == [7] * 3 + [32] * 3
    assert len(RequestBudget(trial).inspect_trial()) == 3
    assert launch(8) == 7


def test_external_kill_after_reservation_has_no_refund(trial):
    code = '''
import sys, time
from app.smoke.trial import TrialPaths
from app.smoke.budget import RequestBudget
p = TrialPaths(sys.argv[1], trial_id="a"*32, model="gpt-5-mini", max_output_tokens=4096)
RequestBudget(p).reserve_trial("d"*64, "c"*32, "b"*32)
print("reserved", flush=True)
while True:
    time.sleep(.1)
'''
    child = subprocess.Popen([sys.executable, "-B", "-c", code, str(trial.root)], cwd=REPO,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "reserved"
        child.kill()
        child.communicate(timeout=10)
        assert child.returncode != 0
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=10)
    assert len(RequestBudget(trial).inspect_trial()) == 1
    with pytest.raises(OpenAIChatServiceError):
        RequestBudget(trial).reserve_trial("d" * 64, CONVERSATION, STORE)


def test_transport_reentry_cannot_execute_same_snapshot_twice(trial, monkeypatch):
    provider = service(trial)
    stream = provider._client.stream
    def reenter(**kwargs):
        with pytest.raises(OpenAIChatServiceError):
            provider.stream_snapshot_with_metrics(snapshot())
        return stream(**kwargs)
    monkeypatch.setattr(provider._client, "stream", reenter)
    assert provider.stream_snapshot_with_metrics(snapshot()).completeness is ResponseCompleteness.COMPLETE
    assert len(provider._client.calls) == len(provider.budget.inspect_trial()) == 1


def test_cli_offline_and_no_live_switch(tmp_path):
    root = tmp_path / "cli"
    args = [sys.executable, "-B", "-m", "scripts.bounded_real_llm_trial", "--root", str(root),
            "--trial-id", TRIAL, "--model", "gpt-5-mini", "--max-output-tokens", "4096", "--persistent", "--check"]
    for extra, expected in [(["--initialize"], 0), ([], 0), (["--live"], 2), (["--base-url", "https://example.invalid"], 2), (["--initialize"], 2)]:
        result = subprocess.run(args + extra, cwd=REPO, capture_output=True, text=True, timeout=15)
        assert result.returncode == expected, (result.stdout, result.stderr)


def test_actual_launcher_uses_isolated_environment_and_normal_appclose(tmp_path):
    code = '''
import os, sys
import app.smoke.trial as trial
import scripts.bounded_real_llm_trial as launcher
compose = trial.compose_trial
products = []
def observed(app, paths):
    assert "OPENAI_API_KEY" not in os.environ and "OPENAI_BASE_URL" not in os.environ
    assert "HTTPS_PROXY" not in os.environ
    for event, args in (("socket.connect", (None, ("example.invalid", 443))), ("winreg.OpenKey", (None, "synthetic", 0, 0))):
        try:
            sys.audit(event, *args)  # synthetic audit event, no socket/registry operation
        except RuntimeError:
            pass
        else:
            raise AssertionError("offline guard missing")
    from PySide6.QtCore import QTimer
    result = compose(app, paths)
    window, close, *_ = result
    products.append((window.product_composition, window.conversation_binding.store, window.persistent_startup.settings_worker))
    timer = QTimer(app)
    def finish():
        startup = window.persistent_startup
        if startup._routed and startup.settings is not None and not startup._jobs:
            timer.stop()
            close.request_close()
    timer.timeout.connect(finish)
    timer.start(5)
    QTimer.singleShot(20000, app, lambda: os._exit(93))
    return result
trial.compose_trial = observed
assert launcher.main(["--root", sys.argv[1], "--trial-id", "a"*32, "--model", "gpt-5-mini", "--max-output-tokens", "4096", "--persistent", "--initialize"]) == 0
product, store, settings = products[0]
assert product.qt_disposed and store.observe().physically_closed and not settings._thread.is_alive()
print("launcher physical return passed")
'''
    # Pass only OS location plus known dummy credentials. Never inspect a real
    # key or copy the parent's credential-bearing environment into test data.
    environment = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    environment.update(OPENAI_API_KEY="dummy-offline-only", OPENAI_BASE_URL="https://example.invalid",
                       HTTPS_PROXY="https://example.invalid", QT_QPA_PLATFORM="offscreen",
                       USERPROFILE=str(tmp_path), HOME=str(tmp_path))
    result = subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path / "cli-graph")], cwd=REPO,
                            env=environment, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert "dummy-offline-only" not in result.stdout + result.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows product process custody")
def test_50000_history_distinct_pids_stop_close_and_fourth_draft(trial):
    reports = []
    for mode in ("first", "resume"):
        result = subprocess.run([sys.executable, "-B", str(REPO / "tests/bounded_trial_probe.py"), mode, str(trial.root)],
                                cwd=REPO, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40)
        assert result.returncode == 0, (mode, result.returncode, result.stdout, result.stderr[-2500:])
        reports.append(json.loads(result.stdout.strip().splitlines()[-1]))
    first, resumed = reports
    assert first["pid"] != resumed["pid"]
    assert first["conversation"] == resumed["conversation"] and first["store"] == resumed["store"]
    assert first["history_counts"] == [0, 1] and resumed["history_counts"] == [2]
    assert first["voices"] == 2 and resumed["voices"] == 1 and resumed["draft_preserved"]
    assert all(r["normal_appclose"] and r["physical_return"] and r["final_only"] and r["stop"] for r in reports)
    assert len(RequestBudget(trial).inspect_trial()) == 3
