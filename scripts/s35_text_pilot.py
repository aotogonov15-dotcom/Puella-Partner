"""Opt-in S35 operator entry, using the normal GUI and storage owner."""
import argparse
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic
from unittest.mock import patch

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox

from app.llm.http_client import _body
from app.llm.responses import LLMFailure, build_payload
from app.models.character_profile import CharacterProfile
from app.models.llm_settings import LLMSettings
from app.normal import controller as normal
from app.normal.backup import _digest, _read, verify_backup
from app.normal.catalog import Catalog
from app.normal.memory_context import canonical
from app.normal.metering import TokenUsage
from app.normal.session_runtime import SessionRuntime
from app.normal.settings import AppSettings, Preferences
from app.normal.storage import NormalStore, NormalTarget
from app.normal.window import NormalWindow
from app.s1.model import digest
from app.s1.window import SleepFilter
from app.services.store_exclusive import canonical_database_path
from scripts.s31_structured_sub_trial import TrialError, db_rows, publish, rendered_roles, require
from scripts.s33_text_walkthrough import check_existing_run
from scripts.s35_pilot_ledger import JST, MAX_BODY_BYTES, PLANNED_POST_USD, PilotLedger, PilotLedgerError

REPO = Path(__file__).resolve().parents[1]
PLAN = REPO / "docs/s35-two-day-pilot-plan.json"
BRANCH = "codex/s35-two-day-text-pilot"
PRODUCT = "0d1b26d7f5a99bbbfb5ac4c19b86dee47148c147"
ROOT = REPO / "outputs/s35-user-text-pilot-once"
ENDPOINT = "https://api.openai.com/v1/responses"
MODEL = "gpt-5.4-mini-2026-03-17"
DAY_SECONDS = 20 * 60
ORDER = ("a-main", "a-sub", "a-main", "b-main")


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def load_plan():
    plan = json.loads(PLAN.read_bytes())
    settings = AppSettings(LLMSettings(**plan["settings"]), 2, structured_reply=True)
    settings.validate()
    require(settings.llm == LLMSettings(
        model=MODEL, max_input_bytes=8192, max_output_tokens=512,
        read_timeout_seconds=10, total_timeout_seconds=30, reasoning_effort="none"), "fixed_settings")
    require([(s["day"], s["conversation"], s["pairs"]) for s in plan["steps"]]
            == [(1, ORDER[0], 0), (1, ORDER[1], 0), (2, ORDER[2], 1), (2, ORDER[3], 0)],
            "fixed_scenario")
    return plan, settings


def scope(root, path, allowed):
    path = Path(path)
    require(path in {root / name for name in allowed}
            and canonical_database_path(path) == path, "outside_isolation")
    return path


def seed(root, plan, settings):
    target = NormalTarget.prepare(root / "conversation", create=True)
    Preferences(target.root).save(settings)
    catalog = Catalog(target.root / "characters")
    profiles = tuple(CharacterProfile(**p) for p in plan["profiles"])
    for profile in profiles:
        catalog.save(profile)
    store = NormalStore(target, characters=catalog.characters)
    store.open()
    try:
        for name in ("a-main", "a-sub", "b-main"):
            row = plan["conversations"][name]
            profile = profiles[0 if name.startswith("a-") else 1]
            create = store.create_sub if name.endswith("sub") else store.create_main
            require(create(profile.character_id, row["title"], row["id"]).outcome == "committed",
                    "fixture_conversation")
        added = store.save_memory(profiles[0].character_id, **plan["note"],
                                  conversation_id=plan["conversations"]["a-main"]["id"])
        require(added.outcome == "committed" and added.note is not None, "fixture_note")
    finally:
        require(store.close(), "fixture_close")
    note = added.note
    note_item = dict(id=note.id, revision=note.revision, updated_at_us=note.updated_at_us)
    publish(root / "evidence/fixture.json", dict(store_id=target.store_id, note=note_item))
    return NormalTarget.prepare(target.root)


def verified_backup(path):
    require(verify_backup(path).code == "backup_verified", "backup_unknown")
    return file_hash(path / "manifest.json")


def match_backup(store, backup):
    files = json.loads((backup / "manifest.json").read_bytes())["files"]
    require(all(_digest(store / name, record["size"]) == record
                for name, record in files.items()), "backup_copy_mismatch")


def checked_receipt(target, generation):
    path = target.root / "usage" / (generation + ".json")
    raw = _read(path, 32768)
    return normal.UsageLedger._parse(raw, generation), sha256(raw).hexdigest()


def checked_rows(target, settled):
    rows = db_rows(target)
    by_turn = {row[1]: row for row in rows}
    require(len(rows) == len(settled), "sqlite_turn_scope")
    require({p.stem for p in (target.root / "usage").glob("*.json")}
            == {r["generation"] for r in settled}, "usage_scope")
    for record in settled:
        row = by_turn.get(record["turn_id"])
        require(row is not None and row[2] == "SUCCEEDED" and type(row[4]) is str
                and digest(row[4]) == record["reply_sha256"], "sqlite_turn_binding")
        receipt, receipt_hash = checked_receipt(target, record["generation"])
        require(receipt_hash == record["receipt_sha256"] and receipt["usage"] == record["usage"],
                "usage_binding")
    return rows


@dataclass
class Attempt:
    request: object
    body_bytes: int
    body_sha256: str
    ordinal: int | None = None
    turn_id: str | None = None
    transport: object = None
    provider: tuple | None = None
    reply_sha256: str | None = None


class Pilot:
    def __init__(self, root, target, day, plan, settings, ledger, *, clock=monotonic):
        self.root, self.target, self.day = root, target, day
        self.plan, self.settings, self.ledger = plan, settings, ledger
        self.clock, self.deadline = clock, clock() + DAY_SECONDS
        note = json.loads((root / "evidence/fixture.json").read_bytes())["note"]
        require(set(note) == {"id", "revision", "updated_at_us"}, "fixture_note_binding")
        self.note = dict(**note, kind="user_note", title=plan["note"]["title"], text=plan["note"]["body"])
        self.attempt = None
        self.failure = None
        self.reports = len(ledger.settled())
        self.window = None
        self.controller = None
        self.rows = checked_rows(target, ledger.settled())
        self.backup_name = f"day-{day}-backup"

    def check_window(self):
        require(not self.failure and self.clock() < self.deadline, "pilot_window_closed")

    def next_step(self):
        if self.reports == self.day * 2:
            return None
        return self.plan["steps"][self.reports]

    def halt(self, code):
        if self.failure is None:
            self.failure = code
            if self.controller is not None:
                self.controller._revoke_access()
            try:
                publish(self.root / "evidence" / f"day-{self.day}-stop.json",
                        dict(day=self.day, reason=code, verdict="STOPPED",
                             accepted_steps=self.reports,
                             not_run=list(range(self.reports + (2 if self.attempt else 1), 5))))
            except (OSError, TrialError):
                self.failure = "stop_evidence_unconfirmed"

    def prepare(self, request):
        c, step = self.controller, self.next_step()
        self.check_window()
        require(step is not None and self.attempt is None and step["day"] == self.day
                and c.preferences == self.settings and not c.usage_ledger.warnings
                and not c.audio_ready and not c.audio.busy
                and c.api_access_state == "enabled", "preflight_unknown")
        require(checked_rows(self.target, self.ledger.settled()) == self.rows, "saved_scope_changed")
        name = step["conversation"]
        conversation = self.plan["conversations"][name]["id"]
        profile = CharacterProfile(**self.plan["profiles"][0 if name.startswith("a-") else 1])
        history = tuple((row[3], row[4]) for row in self.rows if row[0] == conversation)
        memory = canonical(dict(type="character_reference_data", character_id=profile.character_id,
                                items=[self.note])) if name.startswith("a-") else ""
        require((request.provider, request.conversation_id, request.character_id, request.character_name,
                 request.user, request.persona, request.llm_settings, request.history, request.memory_context)
                == ("openai", conversation, profile.character_id, profile.display_name,
                    step["input"], profile.build_instructions() + normal.STRUCTURED_GUIDANCE,
                    self.settings.llm, history, memory)
                and request.structured_reply is True and len(history) == step["pairs"], "request_scope")
        body = _body(dict(build_payload(request), service_tier="default"),
                     self.settings.llm.read_timeout_seconds, structured_reply=True)
        require(len(body) <= MAX_BODY_BYTES, "body_limit")
        self.attempt = Attempt(request, len(body), sha256(body).hexdigest())

    def reserve(self, active):
        require(self.attempt is not None and self.attempt.request == active.request, "reservation_scope")
        a = self.attempt
        a.turn_id = active.initial.turn_id
        a.ordinal = self.ledger.reserve(self.day, active.request.generation, body_bytes=a.body_bytes,
                                        body_sha256=a.body_sha256, turn_id=a.turn_id)

    def checked_attempt(self):
        self.check_window()
        self.ledger.assert_day(self.day)
        a = self.attempt
        require(a is not None and a.ordinal is not None, "missing_reservation")
        return a

    def instrument(self, registry_factory):
        pilot = self
        class Transport(normal.NormalTransport):
            def handle_request(self, request):
                a = pilot.checked_attempt()
                require(a.transport is None and request.method == "POST"
                        and str(request.url) == ENDPOINT, "wire_scope")
                pilot.ledger.post(a.ordinal, body_bytes=len(request.content),
                                  body_sha256=sha256(request.content).hexdigest())
                pilot.checked_attempt()
                a.transport = self
                return super().handle_request(request)

        class Client(normal.OwnedClient):
            def create(self, **payload):
                return super().create(**payload, service_tier="default")

        class Collector(normal.UsageCollector):
            def observe(self, event):
                super().observe(event)
                if isinstance(event, dict) and event.get("type") == "response.completed":
                    response = event.get("response")
                    if isinstance(response, dict):
                        pilot.checked_attempt().provider = response.get("model"), response.get("service_tier")

        def registry():
            inner = registry_factory()
            class Registry:
                HKEY_CURRENT_USER = inner.HKEY_CURRENT_USER
                KEY_QUERY_VALUE = inner.KEY_QUERY_VALUE
                REG_SZ = inner.REG_SZ
                OpenKey = staticmethod(inner.OpenKey)
                CloseKey = staticmethod(inner.CloseKey)

                @staticmethod
                def QueryValueEx(handle, name):
                    a = pilot.checked_attempt()
                    require(name == "OPENAI_API_KEY", "credential_scope")
                    pending, _ = checked_receipt(pilot.target, a.request.generation)
                    require(pending["state"] == "pending" and pending["model"] == MODEL
                            and pending["source"] == "provider", "usage_preflight")
                    pilot.ledger.key(a.ordinal)
                    pilot.checked_attempt()
                    return inner.QueryValueEx(handle, name)

            return Registry

        return registry, Transport, Client, Collector

    def assess(self, *, quality_pass):
        c, a = self.controller, self.attempt
        self.check_window()
        require(quality_pass is True and a is not None, "conversation_quality_fail_or_unknown")
        require(c.idle_boundary() and c.api_access_state == "closed" and not c._jobs
                and not c.shutdown_unconfirmed and not c.usage_ledger.warnings
                and not c.audio_ready and not c.audio.busy, "settlement_unknown")
        rows = db_rows(self.target)
        require(len(rows) == self.reports + 1 and {r[1]: r for r in rows if r[1] != a.turn_id}
                == {r[1]: r for r in self.rows}, "sqlite_scope")
        row = next((r for r in rows if r[1] == a.turn_id), None)
        require(row is not None, "sqlite_scope")
        conv, _, state, user, reply, persona_hash, context_hash = row
        r = a.request
        expected_context = digest((r.provider, r.max_output_bytes, asdict(r.llm_settings), r.history,
                                   r.user, *((r.memory_context,) if r.memory_context else ()),
                                   {"structured_reply": True}))
        require((conv, state, user, persona_hash, context_hash)
                == (r.conversation_id, "SUCCEEDED", r.user, digest(r.persona), expected_context)
                and type(reply) is str and digest(reply) == a.reply_sha256, "reply_persistence")
        speech, _, _ = rendered_roles(reply)
        require(bool(speech), "own_speech_missing")
        scoped_turns = sorted((turn for turn in c.snapshot.turns), key=lambda turn: turn.seq)
        expected = "\n\n".join(f"あなた [保存済み]\n{turn.user}\n\nキャラクター\n{turn.assistant}"
                                   for turn in scoped_turns)
        require(c.snapshot.selected == conv and scoped_turns[-1].id == a.turn_id
                and scoped_turns[-1].assistant == reply and self.window.history.toPlainText() == expected,
                "gui_reply_mismatch")
        require(a.provider == (MODEL, "default") and a.transport is not None
                and a.transport.closed and a.transport._requests == 1, "provider_or_transport_unknown")
        receipt, receipt_sha256 = checked_receipt(self.target, r.generation)
        require((receipt["model"], receipt["source"], receipt["state"], receipt["outcome"])
                == (MODEL, "provider", "reported", "SUCCEEDED")
                and receipt in c.usage_ledger.records, "usage_unknown")
        self.ledger.settle(a.ordinal, usage=TokenUsage(**receipt["usage"]), turn_id=a.turn_id,
                           receipt_sha256=receipt_sha256, reply_sha256=a.reply_sha256)
        publish(self.root / "evidence" / f"step-{a.ordinal}-result.json", {
            "technical": "PASS", "format": "PASS", "conversation_quality": "PASS",
            "reply_sha256": a.reply_sha256, "receipt_sha256": receipt_sha256,
            "turn_id": a.turn_id, "history_pairs": len(r.history)})
        self.reports += 1
        self.rows = rows
        self.attempt = None

    def finish(self, result):
        c = self.controller
        require(result == 0 and not self.failure and self.attempt is None and self.next_step() is None
                and c.state == "closed" and not c._jobs and not c.api_enabled
                and not c.shutdown_unconfirmed and not c.usage_ledger.warnings, "exit_or_day_unknown")
        settled = self.ledger.settled()
        require(checked_rows(self.target, settled) == self.rows, "after_close_scope")
        backup = self.root / self.backup_name
        backup_hash = verified_backup(backup)
        match_backup(self.target.root, backup)
        copied = NormalTarget.prepare(backup / "data")
        require(checked_rows(copied, settled) == self.rows, "backup_turn_scope")
        if self.day == 2:
            source = self.root / "day-1-backup"
            require(verified_backup(source) == self.ledger.backup_digest(1), "day_1_backup_changed")
            restored = self.root / "recovery-check"
            match_backup(restored, source)
            checked_rows(NormalTarget.prepare(restored), settled[:2])
        require(not list(self.root.rglob("*.wav")), "unexpected_audio")
        self.ledger.close_day(self.day, backup_sha256=backup_hash)
        publish(self.root / "evidence" / f"day-{self.day}-returned.json",
                dict(day=self.day, backup_sha256=backup_hash, rows_sha256=digest(self.rows),
                     owner_closed=True, event_loop_exit=result))

    def backup_paths(self, operation, paths):
        root = self.root
        require(not self.failure and self.attempt is None and self.next_step() is None, "backup_before_checks")
        if operation == "create_backup":
            return (scope(root, paths[0], (self.backup_name,)),)
        if operation == "verify_backup":
            available = (self.backup_name,) if self.day == 1 else ("day-1-backup", self.backup_name)
            return (scope(root, paths[0], available),)
        require(operation == "restore_backup" and self.day == 2, "restore_scope")
        return (scope(root, paths[0], ("day-1-backup",)), scope(root, paths[1], ("recovery-check",)))


def make_window(pilot, *, registry_factory, backend_factory=None):
    registry, transport, client, collector = pilot.instrument(registry_factory)

    class Runtime(SessionRuntime):
        def bind_request(self, gui_guard, cancelled):
            epoch_guard = super().bind_request(gui_guard, cancelled)

            def guard():
                epoch_guard()
                pilot.checked_attempt()
            return guard

    runtime = Runtime(registry_factory=registry, backend_factory=backend_factory)

    class Controller(normal.NormalController):
        @property
        def can_send(self):
            return (super().can_send and pilot.failure is None and pilot.attempt is None
                    and pilot.next_step() is not None and pilot.clock() < pilot.deadline)

        def _prepare(self, request):
            try:
                prepared = super()._prepare(request)
                pilot.prepare(prepared)
                return prepared
            except Exception as error:
                pilot.halt(stop_code(error))
                raise LLMFailure("not_authorized") from None

        def _generation(self, request):
            try:
                pilot.reserve(self.active)
                return super()._generation(request)
            except Exception as error:
                pilot.halt(stop_code(error))
                raise LLMFailure("not_authorized") from None

        def _generation_final(self, event):
            if pilot.attempt is not None:
                pilot.attempt.reply_sha256 = digest(event.text)
            super()._generation_final(event)

        def _generation_failed(self, code):
            pilot.halt("generation_failed")
            super()._generation_failed(code)

        def interrupt_resume(self):
            pilot.halt("system_interrupted")
            super().interrupt_resume()

        def _write_result(self, purpose, result):
            if result.outcome != "committed":
                pilot.halt("conversation_write_unconfirmed")
            super()._write_result(purpose, result)

        def apply_preferences(self, *_args, **_kwargs):
            return False

        def cost_preview(self):
            return dict(estimated_request_usd=PLANNED_POST_USD,
                        warning="S35の各回計画額です。累計・残額はS35メニューで確認します。")

        def enable_audio(self):
            return False

        def enable_api(self):
            return (not pilot.failure and pilot.attempt is None and pilot.next_step() is not None
                    and pilot.clock() < pilot.deadline and super().enable_api())

        def set_mode(self, mode):
            return mode == "openai" and super().set_mode(mode)

        def protect_data(self, operation, *paths):
            try:
                paths = pilot.backup_paths(operation, paths)
            except Exception:
                return False
            return super().protect_data(operation, *paths)

    class Window(NormalWindow):
        def render(self):
            super().render()
            if hasattr(self, "settings_group"):
                self.provider_box.setEnabled(False)
                self.credentials_help_button.hide()
                self.audio_source_box.hide()
                self.audio_toggle_button.hide()
                self.audio_model_box.hide()
                self.apply_settings_button.setEnabled(False)

    c = pilot.controller = Controller(pilot.target, mode="openai", runtime=runtime)
    window = pilot.window = Window(c)
    menu = QMenu("S35 試用", window)
    window.menuBar().addMenu(menu)
    hint = menu.addAction("")
    hint.setEnabled(False)
    budget = menu.addAction("")
    budget.setEnabled(False)
    insert = menu.addAction("今回の入力を挿入")
    accept = menu.addAction("今回の会話品質を確認して記録")
    reject = menu.addAction("不合格・不明として試用を停止")

    def update():
        state = "停止" if pilot.failure else ("バックアップへ" if pilot.next_step() is None else
                    f"第{pilot.reports + 1}段階")
        hint.setText(f"{pilot.day}日目 / {state}")
        menu.setTitle(f"S35 {pilot.day}日目 · {state}")
        try:
            usage = pilot.ledger.status()
            counts = (f"当日予約 {usage['per_day_attempted'][pilot.day - 1]}/2、"
                      f"全体予約 {usage['attempted']}/4、POST記録 {usage['posts']}件")
            money = ("使用量・残額は照合待ち" if usage["pending"] else
                     f"推計残額 USD {usage['remaining_usd']:.6f}")
            budget.setText(f"{counts} · {money}")
        except Exception:
            budget.setText("回数・予算の状態を確認できません")
        insert.setEnabled(pilot.next_step() is not None and not pilot.failure and pilot.attempt is None
                          and c.idle_boundary())
        accept.setEnabled(pilot.attempt is not None and not pilot.failure and c.idle_boundary() and not c._jobs)

    def insert_prompt():
        step = pilot.next_step()
        if step is None:
            return
        window.editor.setPlainText(step["input"])
        window.editor.setFocus()

    def assess():
        if QMessageBox.question(window, "S35 会話品質",
                "試用計画の今回の会話品質条件を満たすと確認しましたか？",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        try:
            if c.api_enabled:
                c.disable_api()
            pilot.assess(quality_pass=True)
        except Exception as error:
            pilot.halt(stop_code(error))
            QMessageBox.warning(window, "S35 停止", "技術判定を確認できません。続きの送信を停止しました。")
        update()
        window.render()

    def stop():
        pilot.halt("conversation_quality_fail_or_unknown")
        update()
        window.render()

    def deadline():
        pilot.halt("pilot_window_closed")
        c.begin_close()

    insert.triggered.connect(insert_prompt)
    accept.triggered.connect(assess)
    reject.triggered.connect(stop)
    c.changed.connect(update)
    c.protection_completed.connect(lambda result: pilot.halt("backup_or_restore_unconfirmed")
                                   if result.outcome != "complete" else None)
    timer = QTimer(window)
    timer.setSingleShot(True)
    timer.timeout.connect(deadline)
    timer.start(max(1, int((pilot.deadline - pilot.clock()) * 1000)))
    update()
    return window, (transport, client, collector)


def run_day(app, pilot, *, registry_factory, backend_factory=None):
    window, (transport, client, collector) = make_window(
        pilot, registry_factory=registry_factory, backend_factory=backend_factory)
    filter_ = SleepFilter(pilot.controller)
    app.installNativeEventFilter(filter_)
    pilot.controller.closed.connect(app.quit)

    def choose_directory(parent, title, directory=""):
        return directory_picker(parent, title, str(pilot.root))

    def choose_destination(parent, title, directory="", *args, **kwargs):
        name = "recovery-check" if directory else pilot.backup_name
        return destination_picker(parent, title, str(pilot.root / name), *args, **kwargs)

    directory_picker, destination_picker = QFileDialog.getExistingDirectory, QFileDialog.getSaveFileName
    try:
        with (patch.object(normal, "NormalTransport", transport), patch.object(normal, "OwnedClient", client),
              patch.object(normal, "UsageCollector", collector),
              patch.object(QFileDialog, "getExistingDirectory", choose_directory),
              patch.object(QFileDialog, "getSaveFileName", choose_destination)):
            window.show()
            pilot.finish(app.exec())
    finally:
        app.removeNativeEventFilter(filter_)


def verified_binding(binding):
    def git(*args):
        return subprocess.check_output(("git", "-C", str(REPO), *args), text=True).strip()

    head = binding["approved_head"]
    require(os.name == "nt" and Path.cwd().resolve() == REPO
            and Path(sys.executable).resolve() == (REPO / ".venv/Scripts/python.exe").resolve()
            and re.fullmatch("[0-9a-f]{40}", head) is not None and git("rev-parse", "HEAD") == head
            and git("branch", "--show-current") == BRANCH
            and not git("status", "--porcelain=v1", "--untracked-files=all"), "fixed_checkout")
    require(git("merge-base", PRODUCT, head) == PRODUCT
            and git("diff", "--name-only", PRODUCT, head, "--", "app") == "app/llm/http_client.py",
            "product_base")
    require(tuple(binding[k] for k in ("plan_sha256", "launcher_sha256", "ledger_sha256")) ==
            tuple(file_hash(p) for p in (PLAN, Path(__file__), Path(__file__).with_name("s35_pilot_ledger.py"))),
            "fixed_artifacts")
    require(ROOT.parent.is_dir() and canonical_database_path(ROOT) == ROOT
            and subprocess.run(("git", "check-ignore", "-q", "--", str(ROOT.relative_to(REPO))),
                               check=False).returncode == 0, "fixed_destination")


def stop_code(error):
    return str(error) if type(error) in (TrialError, PilotLedgerError) else "pilot_unknown"


def verify_previous_day(root, target, ledger):
    evidence = root / "evidence"
    require(not (evidence / "day-1-stop.json").exists(), "day_1_stopped")
    backup = root / "day-1-backup"
    backup_hash = verified_backup(backup)
    match_backup(target.root, backup)
    settled = ledger.settled()
    rows = checked_rows(target, settled)
    receipt = evidence / "day-1-returned.json"
    exited = evidence / "day-1-process-exit.json"
    require(receipt.is_file() and exited.is_file(), "day_1_return_unconfirmed")
    expected_return = {"day": 1, "backup_sha256": backup_hash, "rows_sha256": digest(rows),
                       "owner_closed": True, "event_loop_exit": 0}
    require(rows == checked_rows(NormalTarget.prepare(backup / "data"), settled)
            and backup_hash == ledger.backup_digest(1)
            and json.loads(receipt.read_bytes()) == expected_return
            and json.loads(exited.read_bytes()) == {
                "exit_code": 0, "owner_return_sha256": file_hash(receipt)}, "day_1_return_unconfirmed")


def run_approved_day(day, args, days):
    plan, settings = load_plan()
    app = QApplication([])
    require(app.platformName().lower() == "windows", "windows_gui_required")
    app.setQuitOnLastWindowClosed(False)
    evidence = ROOT / "evidence"
    if day == 1:
        ROOT.mkdir(exist_ok=False)
        evidence.mkdir()
        publish(evidence / "binding.json", args)
    else:
        check_existing_run(ROOT)
        require(json.loads((evidence / "binding.json").read_bytes()) == args, "binding_mismatch")
    ledger = PilotLedger(evidence, days)
    if day == 1:
        ledger.open_day(day)
        target = seed(ROOT, plan, settings)
    else:
        target = NormalTarget.prepare(scope(ROOT, ROOT / "conversation", ("conversation",)))
        verify_previous_day(ROOT, target, ledger)
        ledger.open_day(day)
    require(target.store_id == json.loads((evidence / "fixture.json").read_bytes())["store_id"], "store_identity")
    pilot = Pilot(ROOT, target, day, plan, settings, ledger)

    def registry():
        import winreg
        return winreg

    try:
        run_day(app, pilot, registry_factory=registry)
    except Exception as error:
        pilot.halt(stop_code(error))
        raise


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description="S35. Run only with explicit approval of the full binding.")
    parser.add_argument("--day", type=int, choices=(1, 2), required=True)
    parser.add_argument("--operator-child", action="store_true", help=argparse.SUPPRESS)
    for option in ("day-1", "day-2", "approved-head", "plan-sha256", "launcher-sha256", "ledger-sha256"):
        parser.add_argument("--" + option, required=True)
    args = vars(parser.parse_args(argv))
    day = args.pop("day")
    child = args.pop("operator_child")
    try:
        days = tuple(date.fromisoformat(args[f"day_{number}"]) for number in (1, 2))
        require(tuple(d.isoformat() for d in days) == (args["day_1"], args["day_2"])
                and days[1] - days[0] == timedelta(days=1) and datetime.now(JST).date() == days[day - 1],
                "fixed_dates")
        verified_binding(args)
        if child:
            run_approved_day(day, args, days)
        else:
            result = subprocess.run((sys.executable, "-B", "-m", "scripts.s35_text_pilot", *argv,
                                     "--operator-child"), check=False)
            require(result.returncode == 0, "gui_process_exit_unconfirmed")
            evidence = ROOT / "evidence"
            publish(evidence / f"day-{day}-process-exit.json", dict(exit_code=result.returncode,
                    owner_return_sha256=file_hash(evidence / f"day-{day}-returned.json")))
        return 0
    except Exception as error:
        sys.stderr.write("S35 stopped: " + stop_code(error) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
