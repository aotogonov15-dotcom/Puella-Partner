"""Exercise the S35 operator controls over isolated SQLite and in-memory HTTP."""

from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
import json

import pytest
from PySide6.QtWidgets import QMenu, QMessageBox

from app.normal import controller as normal
from app.normal.storage import NormalTarget
from app.s1.model import TerminalWrite
from scripts import s35_text_pilot as runner
from scripts.s35_pilot_ledger import JST, PilotLedger
from test_normal_window import no_live_io
from test_s1_gui import wait
from test_s14_data_gui import run_dialog
from test_s31_dialogue_gui import SplitBackend, select
from test_s31_structured_reply_probe import envelope


DAYS = (date(2041, 7, 8), date(2041, 7, 9))
REPLIES = (
    envelope(("speech", "集合場所は水車の前です。銀色のランタンを持っていきましょう。")),
    envelope(("speech", "りんご茶をお出しします。合言葉は琥珀のたねですね。"),
             ("narration", "紬はメモを確認する。"), ("quote", "試し点灯は夕方です。")),
    envelope(("speech", "水車の前で、銀色のランタンと温かいりんご茶ですね。合言葉はまだ聞いていません。")),
    envelope(("speech", "紙のしおりを作ろうよ。工作の予定はまだ聞いてないよ。")),
)


@pytest.fixture
def pilot_fixture(tmp_path, no_live_io):
    root = tmp_path / "isolated-pilot"
    root.mkdir()
    (root / "evidence").mkdir()
    plan, settings = runner.load_plan()
    target = runner.seed(root, plan, settings)

    def start(day):
        now = datetime.combine(DAYS[day - 1], datetime.min.time(), JST)
        ledger = PilotLedger(root / "evidence", DAYS, now=lambda: now)
        reopened = NormalTarget.prepare(target.root)
        if day == 2:
            runner.verify_previous_day(root, reopened, ledger)
        ledger.open_day(day)
        return runner.Pilot(root, reopened, day, plan, settings, ledger)

    return start


@contextmanager
def operator(qapp, monkeypatch, pilot, *, with_usage=True, tier="default", change_wire=False,
             connect=None):
    reads, backends, warnings = [], [], []

    class Registry(normal._SyntheticRegistry):
        @staticmethod
        def QueryValueEx(handle, name):
            reads.append(name)
            return normal._SyntheticRegistry.QueryValueEx(handle, name)

    from app.llm.offline import synthetic_events

    def events(text, **kwargs):
        for event in synthetic_events(text, **kwargs):
            if event["type"] == "response.completed":
                response = event["response"]
                response.update(model=runner.MODEL, service_tier=tier)
                if with_usage:
                    response["usage"] = {"input_tokens": 400, "output_tokens": 60, "total_tokens": 460,
                                         "input_tokens_details": {"cached_tokens": 100}}
            yield event

    def backend(request, _control):
        response = SplitBackend(REPLIES[pilot.reports], step=31)
        if connect is not None:
            original = response.connect_tcp
            def cross_boundary(*args, **kwargs):
                stream = original(*args, **kwargs)
                connect()
                return stream
            response.connect_tcp = cross_boundary
        backends.append((request, response))
        return response

    with monkeypatch.context() as patch:
        patch.setattr("test_s31_dialogue_gui.synthetic_events", events)
        patch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
        patch.setattr(QMessageBox, "warning", lambda *_: warnings.append(True))
        window, (transport, client, collector) = runner.make_window(
            pilot, registry_factory=Registry, backend_factory=backend)
        if change_wire:
            class ChangedWireClient(client):
                def create(self, **payload):
                    payload["max_output_tokens"] = 256
                    return super().create(**payload)

            client = ChangedWireClient
        patch.setattr(normal, "NormalTransport", transport)
        patch.setattr(normal, "OwnedClient", client)
        patch.setattr(normal, "UsageCollector", collector)
        window.show()
        try:
            wait(qapp, pilot.controller.idle_boundary)
            assert not reads and not backends and not pilot.controller.api_enabled
            yield window, reads, backends, warnings
        finally:
            controller = pilot.controller
            if controller.state != "closed":
                controller.storage._store.hook = lambda *_: None
                if controller.state in ("unsaved", "pending"):
                    controller.retry()
                    wait(qapp, controller.idle_boundary)
                controller.begin_close()
                wait(qapp, lambda: controller.state == "closed")
            window.deleteLater()


def action(window, text):
    menu = next(menu for menu in window.findChildren(QMenu) if menu.title().startswith("S35 "))
    return next(item for item in menu.actions() if item.text() == text)


def prepare_send(qapp, pilot, window):
    controller = pilot.controller
    step = pilot.next_step()
    name = step["conversation"]
    char_id = pilot.plan["profiles"][int(name.startswith("b-"))]["character_id"]
    window.character_box.setCurrentIndex(window.character_box.findData(char_id))
    wait(qapp, lambda: controller.idle_boundary() and controller.selected_character_id == char_id)
    select(qapp, controller, window, pilot.plan["conversations"][name]["id"])
    action(window, "今回の入力を挿入").trigger()
    assert window.editor.toPlainText() == step["input"]
    window.api_consent.setChecked(True)
    window.api_button.click()
    assert controller.api_enabled and window.send_button.isEnabled()


def confirm_saved(qapp, pilot, window):
    controller = pilot.controller
    wait(qapp, lambda: controller.idle_boundary() and not controller._jobs and pilot.attempt is not None)
    assert not window.send_button.isEnabled()
    action(window, "今回の会話品質を確認して記録").trigger()
    assert not controller.api_enabled and not controller.audio.enabled


def protect(qapp, pilot, window, operation, *paths):
    dialog = run_dialog(qapp, pilot.controller, window, operation, *paths)
    assert dialog.last_result.outcome == "complete"
    dialog.close_button.click()


def test_operator_resumes_with_budget_and_verifies_both_backups_and_recovery(
        qapp, monkeypatch, pilot_fixture):
    observed = []
    for day in (1, 2):
        pilot = pilot_fixture(day)
        assert pilot.ledger.status()["per_day_attempted"] == ((0, 0) if day == 1 else (2, 0))
        assert pilot.ledger.status()["reserved_usd"] == Decimal("0.009984") * (6 - day * 2)
        assert len(pilot.rows) == (day - 1) * 2
        with operator(qapp, monkeypatch, pilot) as (window, reads, backends, warnings):
            controller = pilot.controller
            for local in range(2):
                prepare_send(qapp, pilot, window)
                window.send_button.click()
                confirm_saved(qapp, pilot, window)
                assert not warnings and pilot.failure is None and pilot.attempt is None
                assert controller.snapshot.turns[-1].assistant in window.history.toPlainText()
                assert len(reads) == len(backends) == local + 1
            assert not window.send_button.isEnabled() and not controller.enable_api()
            backup = pilot.root / pilot.backup_name
            protect(qapp, pilot, window, "create_backup", backup)
            protect(qapp, pilot, window, "verify_backup", backup)
            if day == 2:
                day_one = pilot.root / "day-1-backup"
                protect(qapp, pilot, window, "verify_backup", day_one)
                protect(qapp, pilot, window, "restore_backup", day_one, pilot.root / "recovery-check")
                assert controller.storage.target.root == pilot.target.root
            window.close_button.click()
            wait(qapp, lambda: controller.state == "closed")
            assert controller.storage.physically_closed
            pilot.finish(0)
            if day == 1:
                evidence = pilot.root / "evidence"
                tomorrow = PilotLedger(evidence, DAYS)
                with pytest.raises(runner.TrialError, match="day_1_return_unconfirmed"):
                    runner.verify_previous_day(pilot.root, pilot.target, tomorrow)
                runner.publish(evidence / "day-1-process-exit.json", dict(exit_code=0,
                    owner_return_sha256=runner.file_hash(evidence / "day-1-returned.json")))
                settings = pilot.target.root / "settings.json"
                valid = settings.read_bytes()
                settings.write_bytes(valid.replace(b"512", b"256"))
                with pytest.raises(runner.TrialError, match="backup_copy_mismatch"):
                    runner.verify_previous_day(pilot.root, pilot.target, tomorrow)
                settings.write_bytes(valid)
            assert reads == ["OPENAI_API_KEY"] * 2
            observed.extend(backends)

    settled = pilot.ledger.settled()
    assert len(observed) == len(settled) == 4
    for (request, backend), record, step in zip(observed, settled, pilot.plan["steps"]):
        assert len(backend.streams) == 1 and backend.streams[0].closed
        headers, body = b"".join(backend.streams[0].writes).split(b"\r\n\r\n", 1)
        assert headers.startswith(b"POST /v1/responses ")
        actual = json.loads(body)
        assert actual["service_tier"] == "default"
        assert actual["max_output_tokens"] == 512
        assert actual["input"][-1]["content"] == step["input"]
        assert len(request.history) == step["pairs"]
        assert bool(request.memory_context) is step["conversation"].startswith("a-")
        assert record["generation"] == request.generation
        assert len(body) <= runner.MAX_BODY_BYTES
    evidence = pilot.root / "evidence"
    assert (evidence / "day-1-returned.json").is_file() and (evidence / "day-2-returned.json").is_file()
    restored = NormalTarget.prepare(pilot.root / "recovery-check")
    assert len(runner.checked_rows(restored, settled[:2])) == 2
    assert pilot.ledger.status()["per_day_attempted"] == (2, 2)
    assert not list(pilot.root.rglob("*.wav"))


def test_delayed_connect_cannot_write_post_after_deadline(qapp, monkeypatch, pilot_fixture):
    pilot = pilot_fixture(1)
    with operator(qapp, monkeypatch, pilot,
                  connect=lambda: setattr(pilot, "clock", lambda: pilot.deadline)) as (w, reads, backends, _):
        prepare_send(qapp, pilot, w)
        w.send_button.click()
        wait(qapp, lambda: pilot.controller.idle_boundary() and not pilot.controller._jobs)
        assert pilot.failure == "generation_failed"
        assert len(reads) == len(backends) == 1
        stream, = backends[0][1].streams
        assert not stream.writes and stream.closed
        assert pilot.ledger.status()["posts"] == 1 and not pilot.ledger.settled()


@pytest.mark.parametrize("fault,reason", [("missing-usage", "usage_unknown"),
                                          ("wrong-tier", "provider_or_transport_unknown")])
def test_unknown_billing_rejects_next_send(qapp, monkeypatch, pilot_fixture, fault, reason):
    pilot = pilot_fixture(1)
    with operator(qapp, monkeypatch, pilot, with_usage=fault != "missing-usage",
                  tier="priority" if fault == "wrong-tier" else "default") as (w, reads, backends, warnings):
        prepare_send(qapp, pilot, w)
        w.send_button.click()
        confirm_saved(qapp, pilot, w)
        assert warnings == [True] and pilot.failure == reason
        assert len(reads) == len(backends) == 1
        assert not w.send_button.isEnabled() and not pilot.controller.enable_api()
        assert pilot.ledger.status()["pending"] and not pilot.ledger.settled()


def test_changed_input_is_stopped_before_key_post_or_sqlite(qapp, monkeypatch, pilot_fixture):
    pilot = pilot_fixture(1)
    with operator(qapp, monkeypatch, pilot) as (window, reads, backends, _):
        prepare_send(qapp, pilot, window)
        window.editor.setPlainText("計画外の模擬入力")
        window.send_button.click()
        wait(qapp, lambda: pilot.failure is not None)
        assert pilot.failure == "request_scope"
        assert not reads and not backends and not runner.db_rows(pilot.target)
        assert pilot.ledger.status()["attempted"] == 0


def test_wire_body_mismatch_is_blocked_before_post(qapp, monkeypatch, pilot_fixture):
    pilot = pilot_fixture(1)
    with operator(qapp, monkeypatch, pilot, change_wire=True) as (window, reads, backends, warnings):
        prepare_send(qapp, pilot, window)
        window.send_button.click()
        wait(qapp, lambda: pilot.controller.idle_boundary() and not pilot.controller._jobs)
        assert not warnings and pilot.failure == "generation_failed"
        assert reads == ["OPENAI_API_KEY"] and len(backends) == 1
        assert not backends[0][1].streams
        assert pilot.ledger.status()["posts"] == 0 and not pilot.ledger.settled()
        assert not pilot.controller.enable_api()


def test_uncertain_save_stops_spending_while_existing_save_recovery_succeeds(qapp, monkeypatch, pilot_fixture):
    pilot = pilot_fixture(1)
    with operator(qapp, monkeypatch, pilot) as (window, reads, backends, _):
        def fail_terminal(stage, command, _connection):
            if stage == "before_commit" and isinstance(command, TerminalWrite):
                raise OSError("synthetic write fault")

        controller = pilot.controller
        controller.storage._store.hook = fail_terminal
        prepare_send(qapp, pilot, window)
        window.send_button.click()
        wait(qapp, lambda: controller.state == "unsaved")
        assert pilot.failure == "conversation_write_unconfirmed"
        assert not controller.api_enabled and not controller.enable_api()
        assert not controller.can_send and not pilot.ledger.settled()
        controller.storage._store.hook = lambda *_: None
        window.retry_button.click()
        wait(qapp, lambda: controller.idle_boundary() and not controller._jobs)
        assert runner.db_rows(pilot.target)[0][2] == "SUCCEEDED"
        assert len(reads) == len(backends) == 1
        assert not controller.enable_api() and pilot.ledger.status()["pending"]
