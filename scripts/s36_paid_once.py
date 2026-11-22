"""One authorized normal-GUI POST and a separate, closed restart for review."""
import argparse
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from time import monotonic
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QLabel

from app.llm.http_client import ENDPOINT, _body
from app.llm.responses import LLMFailure, build_payload
from app.models.character_profile import CharacterProfile
from app.models.llm_settings import LLMSettings
from app.normal import controller as normal
from app.normal.catalog import Catalog
from app.normal.metering import TokenUsage
from app.normal.session_runtime import SessionRuntime
from app.normal.settings import AppSettings, Preferences, reference_price
from app.normal.storage import NormalStore, NormalTarget
from app.normal.window import NormalWindow
from app.s1.model import digest
from app.s1.window import SleepFilter
from app.services.store_exclusive import canonical_database_path
from scripts.s31_structured_sub_trial import TrialError, db_rows, publish, require
from scripts.s33_text_walkthrough import OfflineRuntime, check_existing_run
from scripts.s35_pilot_ledger import JST
from scripts.s35_text_pilot import checked_receipt

REPO = Path(__file__).resolve().parents[1]
PRODUCT = "576d27a4efce0e758e73fb123c74d75fd84fd91a"
PLAN = REPO / "docs/s36-paid-once-plan.md"
ROOT = REPO / "outputs/s36-paid-once"
MODEL = "gpt-5.4-mini-2026-03-17"
SETTINGS = AppSettings(LLMSettings(model=MODEL, reasoning_effort="none", max_input_bytes=8192,
    max_output_tokens=512, read_timeout_seconds=10, total_timeout_seconds=30), 1, structured_reply=True)
INPUT = "架空の喫茶店です。温かい飲み物を一つ、短くおすすめしてください。"
PROFILE = CharacterProfile("s36-paid-once", "紬", "わたし", ["架空の喫茶店の穏やかな店員。"],
                           ["短くやわらかな敬体。"], "来店した人を案内する。", [])
CONVERSATION = "41eda9861fe041818cd126c705a50b1d"
INPUT_BUDGET = 10240
PLAN_USD = Decimal("0.009984")
LIMIT_USD = Decimal("0.02")
WINDOW_SECONDS = 600


def wire_body(request, payload):
    return _body(dict(payload, service_tier="default"), request.llm_settings.read_timeout_seconds,
                 structured_reply=SETTINGS.structured_reply)


def checked_price():
    price = reference_price(MODEL)
    require(price is not None and (price.input_usd_per_million, price.cached_input_usd_per_million,
            price.output_usd_per_million) == (Decimal("0.75"), Decimal("0.075"), Decimal("4.50")), "price_changed")
    output = SETTINGS.llm.max_output_tokens
    require(SETTINGS.llm.max_input_bytes + 2048 == INPUT_BUDGET
            and price.cost(TokenUsage(INPUT_BUDGET, output, INPUT_BUDGET + output)) == PLAN_USD <= LIMIT_USD,
            "plan_cost_changed")
    return price


def seed(root):
    require(canonical_database_path(root.parent) == root.parent and root.parent.is_dir(), "isolation_parent")
    root.mkdir(exist_ok=False)
    (root / "evidence").mkdir()
    target = NormalTarget.prepare(root / "conversation", create=True)
    Preferences(target.root).save(SETTINGS)
    catalog = Catalog(target.root / "characters")
    catalog.save(PROFILE)
    store = NormalStore(target, characters=catalog.characters)
    store.open()
    try:
        require(store.create_main(PROFILE.character_id, "有料接続の確認", CONVERSATION).outcome == "committed",
                "fixture_main")
        require(store.snapshot(CONVERSATION).selected == CONVERSATION, "fixture_selection")
    finally:
        require(store.close(), "fixture_close")
    return NormalTarget.prepare(target.root)


def jst_day():
    return datetime.now(JST).date()


class Send:
    def __init__(self, root, target, approved_day, *, clock=monotonic, today=jst_day):
        self.evidence, self.target = root / "evidence", target
        self.clock, self.deadline = clock, clock() + WINDOW_SECONDS
        self.approved_day, self.today = approved_day, today
        self.price = checked_price()
        self.request = self.expected_body = self.transport = self.provider = None
        self.bound_guard = None
        self.turn_id = None
        self.key_read = self.post = False
        self.failure = None

    def check(self):
        if not self.available():
            raise LLMFailure("not_authorized")

    def available(self):
        return self.failure is None and self.clock() < self.deadline and self.today() == self.approved_day

    def runtime(self, *, registry_factory, backend_factory=None):
        run = self

        class Runtime(SessionRuntime):
            def bind_request(self, gui_guard, cancelled):
                check_epoch = super().bind_request(gui_guard, cancelled)

                def check():
                    check_epoch()
                    run.check()
                run.bound_guard = check
                return check

        return Runtime(registry_factory=registry_factory, backend_factory=backend_factory)

    def prepare(self, controller, request):
        self.check()
        require(self.request is None and not controller.usage_ledger.records and not controller.usage_ledger.warnings
                and controller.preferences == SETTINGS and not controller.audio.enabled
                and not controller.audio.busy and controller.api_enabled and not db_rows(self.target), "send_preflight")
        require((request.provider, request.character_id, request.conversation_id, request.user, request.persona,
                 request.llm_settings, request.structured_reply, request.history, request.memory_context)
                == ("openai", PROFILE.character_id, CONVERSATION, INPUT,
                    PROFILE.build_instructions() + normal.STRUCTURED_GUIDANCE, SETTINGS.llm, True, (), ""), "request_scope")
        body = wire_body(request, build_payload(request))
        require(len(body) <= SETTINGS.llm.max_input_bytes, "request_body_limit")
        self.request, self.expected_body = request, body

    def reserve(self, active):
        self.check()
        require(self.request == active.request and self.turn_id is None, "reservation_scope")
        self.turn_id = active.initial.turn_id
        publish(self.evidence / "reservation.json", dict(generation=self.request.generation, turn_id=self.turn_id,
                request_bytes=len(self.expected_body), request_sha256=sha256(self.expected_body).hexdigest(),
                consent_confirmed=True))

    def instrument(self, registry_factory):
        run = self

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
                    run.check()
                    require(run.turn_id is not None and not run.key_read and name == "OPENAI_API_KEY", "credential_scope")
                    pending, _ = checked_receipt(run.target, run.request.generation)
                    require((pending["state"], pending["source"], pending["model"], pending["price"])
                            == ("pending", "provider", MODEL, run.price.to_record()), "usage_reservation")
                    publish(run.evidence / "key-read-attempt.json", dict(count=1))
                    run.key_read = True
                    run.bound_guard()
                    return inner.QueryValueEx(handle, name)

            return Registry

        class Transport(normal.NormalTransport):
            def handle_request(self, request):
                run.check()
                require(run.key_read and not run.post and request.method == "POST" and str(request.url) == ENDPOINT
                        and request.content == run.expected_body, "wire_scope")
                publish(run.evidence / "post-attempt.json", dict(count=1, endpoint=ENDPOINT))
                run.post, run.transport = True, self
                run.bound_guard()
                return super().handle_request(request)

        class Client(normal.OwnedClient):
            def create(self, **payload):
                return super().create(**payload, service_tier="default")

        class Collector(normal.UsageCollector):
            def observe(self, event):
                super().observe(event)
                if (type(event) is dict and event.get("type") == "response.completed"
                        and type(event.get("response")) is dict):
                    response = event["response"]
                    run.provider = response.get("model"), response.get("service_tier")

        return registry, patch.multiple(normal, NormalTransport=Transport, OwnedClient=Client, UsageCollector=Collector)

    def finish(self, controller, window, result):
        verify_closed(controller, result)
        require(not self.failure and self.key_read and self.post and self.transport is not None
                and self.transport._requests == 1 and self.transport.closed
                and self.provider == (MODEL, "default"), "request_not_confirmed")
        record = saved(self.target, self.request.generation, self.turn_id)
        require(window.observed_usage == record, "send_usage_view_unconfirmed")
        publish(self.evidence / "send-return.json", record)
        return record


def saved(target, generation, turn_id):
    require(all(type(value) is str and re.fullmatch(r"[0-9a-f]{32}", value) for value in (generation, turn_id)),
            "saved_identity")
    receipt, receipt_hash = checked_receipt(target, generation)
    require((receipt["state"], receipt["outcome"], receipt["source"], receipt["model"], receipt["price"],
             receipt["billing_confirmed"])
            == ("reported", "SUCCEEDED", "provider", MODEL, checked_price().to_record(), False), "usage_not_confirmed")
    usage = TokenUsage(**receipt["usage"])
    require(0 < usage.input_tokens <= INPUT_BUDGET and 0 < usage.output_tokens <= SETTINGS.llm.max_output_tokens
            and Decimal(receipt["estimated_usd"]) <= PLAN_USD, "observed_budget_exceeded")
    rows = db_rows(target)
    require(len(rows) == 1 and rows[0][:4] == (CONVERSATION, turn_id, "SUCCEEDED", INPUT)
            and bool(rows[0][4]) and {p.stem for p in (target.root / "usage").glob("*.json")} == {generation}, "saved_scope")
    return dict(generation=generation, turn_id=turn_id, reply_sha256=digest(rows[0][4]),
                receipt_sha256=receipt_hash, usage=receipt["usage"], estimated_usd=receipt["estimated_usd"],
                billing_confirmed=False, physically_closed=True)


def verify_closed(controller, result):
    require(result == 0 and controller.state == "closed" and controller.storage.physically_closed
            and not controller.shutdown_unconfirmed and not controller._jobs and not controller.api_enabled
            and not controller.audio.enabled and not controller.usage_ledger.warnings, "close_or_save_unconfirmed")


def make_window(target, *, runtime, send=None, expected=None):
    class Controller(normal.NormalController):
        @property
        def can_send(self):
            return send is not None and send.request is None and send.available() and super().can_send

        def enable_api(self):
            if send is None or send.request is not None or not send.available():
                return False
            return super().enable_api()

        def disable_api(self):
            if send is not None:
                send.failure = "consent_withdrawn"
            return super().disable_api()

        def _prepare(self, request):
            try:
                prepared = super()._prepare(request)
                require(send is not None and window.api_consent.isChecked(), "consent_not_confirmed")
                send.prepare(self, prepared)
                return prepared
            except (TrialError, LLMFailure, OSError, ValueError, sqlite3.Error):
                if send is not None:
                    send.failure = "send_preflight"
                self._revoke_access()
                raise LLMFailure("not_authorized") from None

        def _generation(self, request):
            send.reserve(self.active)
            return super()._generation(request)

        def interrupt_resume(self):
            if send is not None:
                send.failure = "system_interrupted"
            super().interrupt_resume()

        def poll(self):
            super().poll()
            if (send is not None and self.api_enabled and
                    (not send.available() or (send.request is not None and self.idle_boundary() and not self._jobs))):
                self._revoke_access()
                self.changed.emit()

        def set_mode(self, _mode):
            return False

        def _disabled(self, *args, **kwargs):
            return False

        apply_preferences = enable_audio = configure_audio_backend = configure_irodori = protect_data = _disabled

    class Window(NormalWindow):
        observed_usage = None

        def render(self):
            super().render()
            if not hasattr(self, "data_button"):
                return
            self.setWindowTitle("Puella Partner — S36 有料接続・1件" if send is not None
                                else "Puella Partner — S36 再起動後の利用確認（送信なし）")
            self.audio_toggle_button.setEnabled(False)
            self.audio_source_box.setEnabled(False)
            self.data_button.setEnabled(False)
            if expected is not None:
                self.api_consent.setEnabled(False)
                self.api_button.setEnabled(False)
                self.connection_status.setText(self.connection_status.text().replace(
                    "同意して有効化後、送信ボタンを押すと外部送信します。", "この画面では保存済みの利用状況を確認できます。"))
                self.applied_status.setText(f"適用モデル：{MODEL} ／ この確認画面の送信枠 0 回")
            elif (send.request is not None or not send.available()) and not self.controller.api_enabled:
                self.api_consent.setEnabled(False)
                self.api_button.setEnabled(False)

        def observe_usage(self):
            actual = expected
            if send is not None:
                if send.turn_id is None or not self.controller.idle_boundary() or self.controller._jobs:
                    return
                try:
                    actual = saved(target, send.request.generation, send.turn_id)
                except (TrialError, OSError, ValueError, sqlite3.Error):
                    return  # Preserve incomplete evidence. The final adjudication will stop.
            record = self.usage_records.toPlainText()
            summary = self.usage_status.text()
            usage = actual["usage"]
            rows = self.controller.snapshot.turns if self.controller.snapshot else ()
            if (self.usage_tab is self.tabs.currentWidget() and self.usage_records.isVisible()
                and self.controller.api_access_state == "closed" and not self.api_consent.isChecked()
                and "無効（CLOSED）" in self.connection_status.text()
                and len(rows) == 1 and rows[0].id == actual["turn_id"]
                and type(rows[0].assistant) is str and digest(rows[0].assistant) == actual["reply_sha256"]
                and self.history.toPlainText() == f"あなた [保存済み]\n{INPUT}\n\nキャラクター\n{rows[0].assistant}"
                and record.startswith(f"OpenAI / {MODEL} / 成功 / 入力 {usage['input_tokens']:,}"
                    f" / 出力 {usage['output_tokens']:,} / 合計 {usage['total_tokens']:,} tokens"
                    f" / 推計 USD {actual['estimated_usd']}（")
                and f"保存済みのOpenAI報告：入力 {usage['input_tokens']:,} ／ 出力 {usage['output_tokens']:,} tokens" in summary
                and f"標準単価の既知分小計：USD {actual['estimated_usd']}\n" in summary
                and any("請求明細：未照合" in label.text() for label in self.usage_tab.findChildren(QLabel))):
                self.observed_usage = actual

    controller = Controller(target, mode="openai", runtime=runtime)
    window = Window(controller)
    window.usage_button.clicked.connect(window.observe_usage)
    return controller, window


def verify_binding(binding):
    def git(*args):
        return subprocess.check_output(("git", *args), cwd=REPO, text=True, stderr=subprocess.DEVNULL).strip()

    head = binding["commit"]
    require(git("rev-parse", "HEAD") == head and not git("status", "--porcelain")
            and git("merge-base", PRODUCT, head) == PRODUCT
            and not git("diff", "--name-only", PRODUCT, head, "--", "app"), "commit_binding")
    require(sha256(PLAN.read_bytes()).hexdigest() == binding["plan_sha256"], "plan_binding")
    checked_price()


def reserve_review(evidence, expected):
    publish(evidence / "review-start.json", dict(receipt_sha256=expected["receipt_sha256"]))


def run_gui(app, target, *, runtime, send=None, expected=None):
    controller, window = make_window(target, runtime=runtime, send=send, expected=expected)
    sleep_filter = SleepFilter(controller)
    app.installNativeEventFilter(sleep_filter)
    controller.closed.connect(app.quit)
    window.show()
    try:
        result = app.exec()
    finally:
        app.removeNativeEventFilter(sleep_filter)
    verify_closed(controller, result)
    return controller, window, result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("send", "review"))
    parser.add_argument("--commit", required=True)
    parser.add_argument("--plan-sha256", required=True)
    parser.add_argument("--approved-day", required=True, help="Execution date in JST as explicitly approved")
    args = vars(parser.parse_args(argv))
    phase = args.pop("phase")
    evidence = ROOT / "evidence"
    try:
        verify_binding(args)
        day = date.fromisoformat(args["approved_day"])
        app = QApplication([])
        app.setQuitOnLastWindowClosed(False)
        require(app.platformName().lower() == "windows", "windows_gui_required")
        if phase == "send":
            require(day == jst_day(), "approved_day")
            target = seed(ROOT)
            publish(evidence / "binding.json", dict(args, store_id=target.store_id))
            send = Send(ROOT, target, day)

            def registry():
                import winreg
                return winreg

            factory, instrumentation = send.instrument(registry)
            with instrumentation:
                controller, window, result = run_gui(app, target, runtime=send.runtime(registry_factory=factory), send=send)
                send.finish(controller, window, result)
        else:
            require(canonical_database_path(ROOT) == ROOT, "isolation_root")
            check_existing_run(ROOT)
            target = NormalTarget.prepare(ROOT / "conversation")
            require(json.loads((evidence / "binding.json").read_bytes()) == dict(args, store_id=target.store_id),
                    "restart_binding")
            expected = json.loads((evidence / "send-return.json").read_bytes())
            identity = expected["generation"], expected["turn_id"]
            require(expected == saved(target, *identity), "restart_saved_mismatch")
            reserve_review(evidence, expected)
            _, window, _ = run_gui(app, target, runtime=OfflineRuntime(), expected=expected)
            require(window.observed_usage == expected == saved(target, *identity), "restart_review_unconfirmed")
            publish(evidence / "review-return.json", dict(expected, first_restart_closed=True, usage_view_confirmed=True))
    except Exception as error:
        # All evidence is body-free. Leave the fixed root in place even if the result is unknown.
        reason = str(error) if type(error) is TrialError else "unconfirmed"
        print(f"{phase}: STOPPED ({reason}); retain trial data and do not retry.", file=sys.stderr)
        return 2
    print(f"{phase}: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
