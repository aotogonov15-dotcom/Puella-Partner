"""Offline-only trial admission, durable cap, failure and distinct-PID proofs."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import shutil
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.models.chat_context_v2 import ChatContextSnapshotV2
from app.models.chat_execution import ResponseCompleteness
from app.models.conversation import ConversationId, TurnId
from app.models.model_capacity import CAPACITY, CapacityClock, CapacityRejected
from app.services.openai_chat_service import OpenAIChatServiceCancelled, OpenAIChatServiceError
from app.smoke.budget import RequestBudget
from app.smoke.paths import IsolationError
from app.smoke.authority import OfflineAuthority, AUTHORITY_ROOT
from app.smoke.trial import BoundedTrialService, LONG_TEXT, TrialPaths

REPO = Path(__file__).resolve().parents[1]


def reopen(root, *, trial_id=None, **kwargs):
    if trial_id is None:
        trial_id = json.loads((Path(root) / TrialPaths.MARKER).read_text())["id"]
    return TrialPaths(root, trial_id=trial_id, model="gpt-5-mini", max_output_tokens=4096, **kwargs)


@pytest.fixture
def trial(tmp_path):
    paths = reopen(tmp_path / "trial", trial_id=uuid4().hex).initialize()
    record = OfflineAuthority(paths).registration()
    paths.store_id = record["store_id"]
    paths.conversation_id = record["conversation_id"]
    return paths


def service(trial):
    result = BoundedTrialService(trial)
    result.store = SimpleNamespace(store_id=trial.store_id)
    return result


def snapshot(trial, number=1):
    return ChatContextSnapshotV2(ConversationId(trial.conversation_id), "smoke-test", TurnId(f"{number:032x}"),
                                 number, "合成入力", LONG_TEXT, (), 0, number - 1)


def test_explicit_new_and_resume_no_reset(trial, tmp_path):
    assert len(LONG_TEXT) == 50000
    assert reopen(trial.root).reopen().identity == trial.identity
    with pytest.raises(IsolationError):
        reopen(trial.root).initialize()
    with pytest.raises(Exception):
        reopen(tmp_path / "absent", trial_id=uuid4().hex).reopen()
    assert not (tmp_path / "absent").exists()
    for field in (dict(trial_id="d" * 32, model="gpt-5-mini", max_output_tokens=4096),
                  dict(trial_id=trial.identity, model="other", max_output_tokens=4096),
                  dict(trial_id=trial.identity, model="gpt-5-mini", max_output_tokens=32769),
                  dict(trial_id=trial.identity, model="gpt-5-mini", max_output_tokens=2048)):
        with pytest.raises(Exception):
            TrialPaths(trial.root, **field).reopen()


def test_three_slots_duplicates_and_no_provider_at_exhaustion(trial):
    provider = service(trial)
    for number in range(1, 4):
        result = provider.stream_snapshot_with_metrics(snapshot(trial, number))
        assert result.completeness is ResponseCompleteness.COMPLETE
        assert len(provider.budget.inspect_trial()) == number
        with pytest.raises(OpenAIChatServiceError):
            provider.stream_snapshot_with_metrics(snapshot(trial, number))
        assert len(provider._client.calls) == number
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(trial, 4))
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
            provider.stream_snapshot_with_metrics(snapshot(trial), is_cancelled=lambda: fault == "cancel" and bool(calls))
    else:
        assert provider.stream_snapshot_with_metrics(snapshot(trial)).completeness is not ResponseCompleteness.COMPLETE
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
        budget.reserve_trial("d" * 64, trial.conversation_id, trial.store_id)
    monkeypatch.undo()
    with pytest.raises(Exception):
        budget.inspect_trial()
    with pytest.raises(OpenAIChatServiceError):
        budget.reserve_trial("e" * 64, trial.conversation_id, trial.store_id)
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
        provider.stream_snapshot_with_metrics(snapshot(trial))
    assert provider._client.calls == []
    monkeypatch.undo()
    with pytest.raises(Exception):
        provider.budget.inspect_trial()
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(trial))
    assert provider._client.calls == []



def test_publication_return_loss_blocks_transport_and_future_submissions(trial, monkeypatch):
    provider = service(trial)
    publish = provider.budget._publish
    def lost(path, value):
        publish(path, value)
        raise OSError("synthetic publication return loss")
    monkeypatch.setattr(provider.budget, "_publish", lost)
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(trial))
    assert provider._client.calls == []
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(trial, 2))
    assert provider._client.calls == []
    assert {p.name for p in OfflineAuthority(trial).external.quota.iterdir()} == {"0000.json", "0001.json"}


@pytest.mark.parametrize("corrupt", ["delete_db", "reset", "schema", "delete_record", "alter_record", "plan", "character", "voice", "unknown", "settings"])
def test_changed_or_missing_data_fail_closed(trial, corrupt):
    RequestBudget(trial).reserve_trial("d" * 64, trial.conversation_id, trial.store_id)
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
        RequestBudget(trial).reserve_trial("e" * 64, trial.conversation_id, trial.store_id)


def test_capacity_before_budget_and_estimate_not_approval(trial):
    provider = service(trial)
    now = datetime(2026, 11, 19, tzinfo=timezone.utc).timestamp()
    provider.capacity_clock = CapacityClock(lambda: now, lambda: 0.)
    with pytest.raises(CapacityRejected):
        provider.stream_snapshot_with_metrics(snapshot(trial))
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
        provider.stream_snapshot_with_metrics(snapshot(trial))


def test_distinct_process_competition_and_abrupt_exit(trial):
    code = '''
import os, sys
from pathlib import Path
from app.smoke.trial import TrialPaths
from app.smoke.budget import RequestBudget
from app.services.openai_chat_service import OpenAIChatServiceError
p = TrialPaths(Path(sys.argv[1]), trial_id=sys.argv[3], model="gpt-5-mini", max_output_tokens=4096)
try:
    from app.smoke.trial import BoundedTrialService
    from app.models.chat_context_v2 import ChatContextSnapshotV2
    from app.models.conversation import ConversationId, TurnId
    from types import SimpleNamespace
    provider=BoundedTrialService(p)
    provider.store=SimpleNamespace(store_id=sys.argv[5])
    snap=ChatContextSnapshotV2(ConversationId(sys.argv[4]),"smoke-test",TurnId(sys.argv[2].zfill(32)),1,"synthetic","synthetic",(),0,0)
    provider.stream_snapshot_with_metrics(snap)
    assert len(provider._client.calls)==1
except OpenAIChatServiceError:
    sys.exit(7)
os._exit(32)
'''
    def launch(number):
        return subprocess.run([sys.executable, "-B", "-c", code, str(trial.root), str(number), trial.identity, trial.conversation_id, trial.store_id],
                              cwd=REPO, capture_output=True, timeout=30)
    with ThreadPoolExecutor(max_workers=6) as pool:
        children = list(pool.map(launch, range(1, 7)))
    assert sorted(child.returncode for child in children) == [7] * 3 + [32] * 3, [
        (child.returncode, child.stderr.decode("utf-8", errors="replace")[-2500:]) for child in children]
    assert len(RequestBudget(trial).inspect_trial()) == 3
    assert launch(8).returncode == 7


def test_external_kill_after_reservation_has_no_refund(trial):
    code = '''
import sys, time
from app.smoke.trial import TrialPaths
from app.smoke.budget import RequestBudget
p = TrialPaths(sys.argv[1], trial_id=sys.argv[3], model="gpt-5-mini", max_output_tokens=4096)
RequestBudget(p).reserve_trial("d"*64, sys.argv[4], sys.argv[5])
print("reserved", flush=True)
while True:
    time.sleep(.1)
'''
    child = subprocess.Popen([sys.executable, "-B", "-c", code, str(trial.root), "unused", trial.identity, trial.conversation_id, trial.store_id], cwd=REPO,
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
        RequestBudget(trial).reserve_trial("d" * 64, trial.conversation_id, trial.store_id)


def test_transport_reentry_cannot_execute_same_snapshot_twice(trial, monkeypatch):
    provider = service(trial)
    stream = provider._client.stream
    def reenter(**kwargs):
        with pytest.raises(OpenAIChatServiceError):
            provider.stream_snapshot_with_metrics(snapshot(trial))
        return stream(**kwargs)
    monkeypatch.setattr(provider._client, "stream", reenter)
    assert provider.stream_snapshot_with_metrics(snapshot(trial)).completeness is ResponseCompleteness.COMPLETE
    assert len(provider._client.calls) == len(provider.budget.inspect_trial()) == 1


def test_cli_offline_and_no_live_switch(tmp_path):
    root = tmp_path / "cli"
    args = [sys.executable, "-B", "-m", "scripts.bounded_real_llm_trial", "--root", str(root),
            "--trial-id", uuid4().hex, "--model", "gpt-5-mini", "--max-output-tokens", "4096", "--persistent", "--check"]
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
assert launcher.main(["--root", sys.argv[1], "--trial-id", __import__("uuid").uuid4().hex, "--model", "gpt-5-mini", "--max-output-tokens", "4096", "--persistent", "--initialize"]) == 0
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
        result = subprocess.run([sys.executable, "-B", str(REPO / "tests/bounded_trial_probe.py"), mode, str(trial.root), trial.identity],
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


@pytest.mark.parametrize("spent", [1, 3])
@pytest.mark.parametrize("restore", ["whole_root", "same_identity_old_generation"])
def test_root_rollback_distinct_pid_has_zero_entry(trial, tmp_path, spent, restore):
    authority = OfflineAuthority(trial)
    pristine = tmp_path / "pristine"
    shutil.copytree(trial.root, pristine)
    provider = service(trial)
    for number in range(1, spent + 1):
        provider.stream_snapshot_with_metrics(snapshot(trial, number))
    assert len(provider._client.calls) == spent
    if restore == "whole_root":
        trial.root.rename(tmp_path / "spent-root")
        shutil.copytree(pristine, trial.root)
    else:
        # UUID/file identity一致でも世代が古ければ残枠がある1消費時点から拒否。
        trial.budget.write_bytes((pristine / trial.budget.name).read_bytes())
        for receipt in trial.quota.glob("000[1-3].json"):
            receipt.rename(tmp_path / ("spent-" + receipt.name))
    code = r'''
import sys
from app.smoke.trial import TrialPaths, BoundedTrialService
from app.models.chat_context_v2 import ChatContextSnapshotV2
from app.models.conversation import ConversationId, TurnId
from types import SimpleNamespace
p=TrialPaths(sys.argv[1], trial_id=sys.argv[2], model="gpt-5-mini", max_output_tokens=4096)
entries=0
try:
    service=BoundedTrialService(p)
    service.store=SimpleNamespace(store_id=sys.argv[3])
    snap=ChatContextSnapshotV2(ConversationId(sys.argv[4]),"smoke-test",TurnId("f"*32),4,"synthetic","synthetic",(),0,3)
    service.stream_snapshot_with_metrics(snap)
    entries=len(service._client.calls)
except Exception:
    pass
print(entries)
'''
    child = subprocess.run([sys.executable,"-B","-c",code,str(trial.root),trial.identity,
                            trial.store_id,trial.conversation_id],cwd=REPO,capture_output=True,text=True,timeout=20)
    assert child.returncode == 0 and child.stdout.strip() == "0", (child.stdout,child.stderr)
    with pytest.raises(Exception):
        reopen(trial.root).reopen()
    with sqlite3.connect(authority.external.budget) as db:
        assert db.execute("SELECT count(*) FROM trial_requests").fetchone() == (spent,)
    with pytest.raises(Exception):
        reopen(tmp_path / "other-root",trial_id=trial.identity).initialize()
    assert not (tmp_path / "other-root").exists()


@pytest.mark.parametrize("side", ["external", "root"])
@pytest.mark.parametrize("timing", ["before", "after"])
def test_each_publication_boundary_is_closed(trial, monkeypatch, side, timing):
    provider = service(trial)
    authority = OfflineAuthority(trial)
    target = authority.external.quota if side == "external" else trial.quota
    publish = provider.budget._publish
    def fault(path, value):
        if path.parent == target and path.name == "0001.json":
            if timing == "after":
                publish(path,value)
            else:
                path.with_suffix(".pending").write_bytes(b"partial")
            raise OSError("synthetic publication return loss")
        publish(path,value)
    monkeypatch.setattr(provider.budget,"_publish",fault)
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(trial))
    monkeypatch.undo()
    assert provider._client.calls == []
    with pytest.raises(Exception):
        trial.reopen()
    with pytest.raises(OpenAIChatServiceError):
        RequestBudget(trial).reserve_trial("f"*64,trial.conversation_id,trial.store_id)


@pytest.mark.parametrize("side", ["external", "root"])
@pytest.mark.parametrize("timing", ["before", "after"])
def test_each_commit_unknown_is_closed(trial, monkeypatch, side, timing):
    provider=service(trial)
    authority=OfflineAuthority(trial)
    target=authority.external.budget if side == "external" else trial.budget
    connect=sqlite3.connect
    class Unknown(sqlite3.Connection):
        def commit(self):
            if timing == "after":
                super().commit()
            raise OSError("synthetic COMMIT UNKNOWN")
    def connection(*args,**kwargs):
        if str(args[0]).startswith(target.as_uri()):
            kwargs["factory"]=Unknown
        return connect(*args,**kwargs)
    monkeypatch.setattr(sqlite3,"connect",connection)
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(trial))
    monkeypatch.undo()
    assert provider._client.calls == []
    if side == "external" and timing == "after":
        assert len(provider.budget.inspect_trial()) == 1
    else:
        with pytest.raises(Exception):
            provider.budget.inspect_trial()
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(trial))
    assert provider._client.calls == []


@pytest.mark.parametrize("artifact", ["missing_budget", "corrupt_budget", "missing_registration", "unknown_generation"])
def test_external_authority_missing_or_damaged_never_recreated(trial, artifact):
    authority=OfflineAuthority(trial)
    if artifact in {"missing_budget","corrupt_budget"}:
        authority.external.budget.rename(trial.logs / "original-external-budget")
        if artifact == "corrupt_budget":
            authority.external.budget.write_bytes(b"synthetic corruption")
    elif artifact == "missing_registration":
        authority.registered.rename(trial.logs / "original-registration")
    else:
        (authority.external.quota / "0009.json").write_text("{}")
    with pytest.raises(Exception):
        trial.reopen()
    with pytest.raises(OpenAIChatServiceError):
        RequestBudget(trial).reserve_trial("f"*64,trial.conversation_id,trial.store_id)
    if artifact == "missing_budget":
        assert not authority.external.budget.exists()
    # 指定外の台帳引数/環境変数は新しい認可を発行しない。
    with pytest.raises(TypeError):
        reopen(trial.root,authority_root=trial.logs)


@pytest.mark.parametrize("change", ["foreign_store", "foreign_character", "extra_conversation", "copied_id_other_file", "bootstrap", "ini"])
def test_zero_budget_always_checks_registered_store(trial, tmp_path, change):
    assert RequestBudget(trial).inspect_trial() == []
    if change == "foreign_store":
        with sqlite3.connect(trial.database) as db:
            db.execute("UPDATE store_meta SET store_id=?",(uuid4().hex,))
    elif change == "foreign_character":
        with sqlite3.connect(trial.database) as db:
            row=list(db.execute("SELECT * FROM conversations").fetchone())
            row[1]="foreign"
            db.execute("DELETE FROM conversations")
            db.execute("INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",row)
    elif change == "extra_conversation":
        with sqlite3.connect(trial.database) as db:
            db.execute("INSERT INTO conversations SELECT ?,character_id,title,state,created_at_us,updated_at_us,revision,title_revision,next_turn_seq,deleted_at_us,last_rename_op_id,delete_op_id FROM conversations",(uuid4().hex,))
    elif change == "copied_id_other_file":
        original=trial.logs / "original-store.sqlite3"
        trial.database.rename(original)
        shutil.copyfile(original,trial.database)  # metadata/Store ID完全一致でも別file
    elif change == "bootstrap":
        intent=trial.root / ".PuellaPartner.conversations.intent.v1"
        data=json.loads(intent.read_bytes())
        data["bootstrap_attempt_id"]=uuid4().hex
        intent.write_bytes(RequestBudget._bytes(data))
    else:
        trial.settings.write_text("[unregistered]\nvalue=synthetic\n")
    with pytest.raises(Exception):
        trial.reopen()
    with pytest.raises(OpenAIChatServiceError):
        RequestBudget(trial).reserve_trial("f"*64,trial.conversation_id,trial.store_id)


@pytest.mark.parametrize("point", ["before_store", "after_inventory", "after_store", "registration_after_external", "registration_after_root"])
def test_initialization_interruption_never_adopts_store(trial, tmp_path, monkeypatch, point):
    target=reopen(tmp_path / "interrupted",trial_id=uuid4().hex)
    run=subprocess.run
    def interrupted(args,**kwargs):
        if point == "before_store":
            # 正規bootstrap metadata付き既存Storeを初期inventory後に混入。
            shutil.copytree(trial.app,target.app)
            meta=json.loads((trial.root / ".PuellaPartner.conversations.intent.v1").read_bytes())
            meta["target"]=str(target.database)
            (target.root / ".PuellaPartner.conversations.intent.v1").write_bytes(RequestBudget._bytes(meta))
            return run(args,**kwargs)
        # 同じ新規Store経路の途中だけで障害を注入する隔離child。
        code=r'''
import sys,os
from app.smoke.trial import TrialPaths
p=TrialPaths(sys.argv[1],trial_id=sys.argv[2],model="gpt-5-mini",max_output_tokens=4096)
os.environ.clear(); os.environ.update(p.environment())
from scripts.bounded_real_llm_trial import offline_guard
offline_guard()
from app.smoke.budget import RequestBudget
from scripts.bounded_trial_initialize import finish
publish=RequestBudget._publish
point=sys.argv[3]
if point == "after_inventory":
    import shutil,json
    from pathlib import Path
    from app.services.conversation_store import ConversationStore
    start=ConversationStore.start
    def swapped(self,*a,**kw):
        source=Path(sys.argv[4])
        shutil.copytree(source / "PuellaPartner",p.app)
        meta=json.loads((source / ".PuellaPartner.conversations.intent.v1").read_bytes())
        meta["target"]=str(p.database)
        (p.root / ".PuellaPartner.conversations.intent.v1").write_bytes(RequestBudget._bytes(meta))
        return start(self,*a,**kw)
    ConversationStore.start=swapped
def broken(path,value):
    if point == "after_store" and path.name == "registered.json":
        raise OSError("synthetic crash after Store creation")
    publish(path,value)
    if (point == "registration_after_external" and path.name == "registered.json"
        or point == "registration_after_root" and path.name == p.REGISTRATION):
        raise OSError("synthetic registration return loss")
RequestBudget._publish=broken
finish(p)
'''
        return run([sys.executable,"-B","-c",code,str(target.root),target.identity,point,str(trial.root)],**kwargs)
    monkeypatch.setattr(subprocess,"run",interrupted)
    with pytest.raises(IsolationError):
        target.initialize()
    monkeypatch.undo()
    if point == "registration_after_root":
        assert target.reopen()  # 両方のdurable登録成立済み。初期化は再実行しない。
    else:
        with pytest.raises(Exception):
            target.reopen()
    with pytest.raises(Exception):
        target.initialize()
    if point != "registration_after_root":
        with pytest.raises(OpenAIChatServiceError):
            RequestBudget(target).reserve_trial("f"*64,trial.conversation_id,trial.store_id)


def test_zero_spend_distinct_process_restart(trial):
    args=[sys.executable,"-B","-m","scripts.bounded_real_llm_trial","--root",str(trial.root),
          "--trial-id",trial.identity,"--model","gpt-5-mini","--max-output-tokens","4096","--persistent","--check"]
    child=subprocess.run(args,cwd=REPO,capture_output=True,text=True,timeout=20)
    assert child.returncode == 0 and "reserved=0" in child.stdout,(child.stdout,child.stderr)
    assert OfflineAuthority(trial).registration()["store_id"] == trial.store_id



def test_no_redistribution_by_new_trial_or_environment(trial, tmp_path, monkeypatch):
    trial.root.rename(tmp_path / "retained-root")
    with pytest.raises(Exception):
        reopen(trial.root,trial_id=uuid4().hex).initialize()
    assert not trial.root.exists()
    monkeypatch.setenv("PUELLA_TRIAL_AUTHORITY_ROOT",str(tmp_path / "alternate"))
    with pytest.raises(Exception):
        reopen(tmp_path / "new-root",trial_id=trial.identity).initialize()
    assert not (tmp_path / "alternate").exists() and not (tmp_path / "new-root").exists()


def test_return_notification_loss_keeps_spent_without_transport(trial,monkeypatch):
    provider=service(trial)
    reserve=provider.budget.reserve_trial
    def lost(*args):
        reserve(*args)
        raise OSError("synthetic return notification lost")
    monkeypatch.setattr(provider.budget,"reserve_trial",lost)
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(trial))
    monkeypatch.undo()
    assert len(provider.budget.inspect_trial()) == 1 and provider._client.calls == []
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(trial))
    provider.stream_snapshot_with_metrics(snapshot(trial,2))
    provider.stream_snapshot_with_metrics(snapshot(trial,3))
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(snapshot(trial,4))
    assert len(provider._client.calls)==2 and len(provider.budget.inspect_trial())==3


def test_store_owner_exclusion_rechecks_before_sqlite_open(trial,monkeypatch,qapp):
    from app.services import conversation_store as module
    trial.reopen()
    original=trial.logs / "replaced-original-store.sqlite3"
    trial.database.rename(original)
    shutil.copyfile(original,trial.database)
    opened=[]
    connect=module._connect
    def observed(*args,**kwargs):
        opened.append(True)
        return connect(*args,**kwargs)
    monkeypatch.setattr(module,"_connect",observed)
    store=module.ConversationStore(app_root=trial.app,startup_guard=trial.store_boundary)
    try:
        assert not store.start().result(10).ready
    finally:
        store.close()
        assert store.observe().physically_closed and store.dispose_qt_resources()
    assert opened == []



def test_authority_rejection_keeps_accepted_terminal_and_next_draft(trial):
    child=subprocess.run([sys.executable,"-B",str(REPO / "tests/bounded_trial_probe.py"),
                          "authority-denied",str(trial.root),trial.identity],cwd=REPO,
                         capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=40)
    assert child.returncode == 0,(child.returncode,child.stdout,child.stderr[-2500:])
    facts=json.loads(child.stdout.strip().splitlines()[-1])
    assert facts["accepted_terminal_preserved"] and facts["draft_preserved"]
    assert facts["voices"] == 0 and facts["normal_appclose"] and facts["physical_return"]


def test_kill_between_external_and_root_publication_never_refunds(trial):
    code=r'''
import sys,time
from app.smoke.trial import TrialPaths
from app.smoke.budget import RequestBudget
from app.smoke.authority import OfflineAuthority
p=TrialPaths(sys.argv[1],trial_id=sys.argv[2],model="gpt-5-mini",max_output_tokens=4096)
budget=RequestBudget(p)
authority=OfflineAuthority(p)
publish=budget._publish
def pause(path,value):
    publish(path,value)
    if path.parent == authority.external.quota:
        print("external durable",flush=True)
        while True: time.sleep(.1)
budget._publish=pause
budget.reserve_trial("e"*64,sys.argv[3],sys.argv[4])
'''
    child=subprocess.Popen([sys.executable,"-B","-c",code,str(trial.root),trial.identity,trial.conversation_id,
                            trial.store_id],cwd=REPO,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        assert child.stdout.readline().strip() == "external durable"
        child.kill()
        child.communicate(timeout=10)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=10)
    assert (OfflineAuthority(trial).external.quota / "0001.json").exists()
    assert not (trial.quota / "0001.json").exists()
    with pytest.raises(Exception):
        trial.reopen()
    with pytest.raises(OpenAIChatServiceError):
        RequestBudget(trial).reserve_trial("e"*64,trial.conversation_id,trial.store_id)


@pytest.mark.parametrize("field", ["character_id","conversation_id"])
def test_current_snapshot_must_match_registration_even_at_zero(trial,field):
    from dataclasses import replace
    value = "foreign" if field == "character_id" else ConversationId(uuid4().hex)
    provider=service(trial)
    with pytest.raises(OpenAIChatServiceError):
        provider.stream_snapshot_with_metrics(replace(snapshot(trial),**{field:value}))
    assert provider.budget.inspect_trial()==[] and provider._client.calls==[]



def test_zero_budget_rejects_valid_unregistered_store_metadata(trial,tmp_path):
    other=reopen(tmp_path / "foreign",trial_id=uuid4().hex).initialize()
    record=OfflineAuthority(other).registration()
    trial.database.write_bytes(other.database.read_bytes())
    intent=trial.root / ".PuellaPartner.conversations.intent.v1"
    metadata=json.loads((other.root / intent.name).read_bytes())
    metadata["target"]=str(trial.database)
    intent.write_bytes(RequestBudget._bytes(metadata))
    trial.settings.write_bytes(other.settings.read_bytes())
    from app.services import conversation_schema_v2 as schema
    with sqlite3.connect(trial.database) as connection:
        schema.verify(connection,record["store_id"],read_only=True)
    with pytest.raises(Exception):
        trial.reopen()
    with pytest.raises(OpenAIChatServiceError):
        RequestBudget(trial).reserve_trial("f"*64,record["conversation_id"],record["store_id"])


@pytest.mark.parametrize("location",["app","conversations"])
def test_unknown_store_artifact_is_closed_at_zero(trial,location):
    directory=trial.app if location == "app" else trial.database.parent
    (directory / "unknown.sqlite3").write_bytes(b"synthetic")
    with pytest.raises(Exception):
        trial.reopen()
    with pytest.raises(OpenAIChatServiceError):
        RequestBudget(trial).reserve_trial("f"*64,trial.conversation_id,trial.store_id)


def test_prepared_identity_corruption_is_not_ignored_after_registration(trial):
    authority=OfflineAuthority(trial)
    (authority.directory / "prepared-root.json").rename(trial.logs / "original-prepared-root.json")
    (authority.directory / "prepared-root.json").write_text("{}")
    with pytest.raises(Exception):
        trial.reopen()
