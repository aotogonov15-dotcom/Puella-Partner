"""Exercise the bounded trial on the normal Qt GUI without network or HKCU access."""
from datetime import date, timedelta
import json
from threading import Event

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from app.llm.offline import synthetic_events
from app.normal import controller as normal
from app.normal.storage import NormalTarget
from scripts import s36_paid_once as trial
from test_normal_window import no_live_io
from test_s1_gui import wait
from test_s31_dialogue_gui import SplitBackend
from test_s31_structured_reply_probe import envelope


@pytest.fixture
def run(qapp, tmp_path, monkeypatch, no_live_io):
    windows, instruments = [], []
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)

    def start(*, with_usage=True, expire_at_connect=False, roll_day_at_connect=False):
        root = tmp_path / "paid-once"
        target = trial.seed(root)
        now = [0]
        day = date(2026, 11, 22)
        today = [day]
        send = trial.Send(root, target, day, clock=lambda: now[0], today=lambda: today[0])
        backends, reads = [], []

        class Registry(normal._SyntheticRegistry):
            @staticmethod
            def QueryValueEx(handle, name):
                reads.append(name)
                return normal._SyntheticRegistry.QueryValueEx(handle, name)

        def events(text, **kwargs):
            for event in synthetic_events(text, **kwargs):
                if event["type"] == "response.completed":
                    event["response"].update(model=trial.MODEL, service_tier="default")
                    if with_usage:
                        event["response"]["usage"] = {
                            "input_tokens": 400, "output_tokens": 60, "total_tokens": 460,
                            "input_tokens_details": {"cached_tokens": 100},
                        }
                yield event

        def backend(request, control):
            result = SplitBackend(envelope(("speech", "温かいりんご茶はいかがですか。")), step=31)
            if expire_at_connect or roll_day_at_connect:
                original = result.connect_tcp

                def late(*args, **kwargs):
                    stream = original(*args, **kwargs)
                    if expire_at_connect:
                        now[0] = trial.WINDOW_SECONDS
                    else:
                        today[0] += timedelta(days=1)
                    return stream

                result.connect_tcp = late
            backends.append(result)
            return result

        monkeypatch.setattr("test_s31_dialogue_gui.synthetic_events", events)
        factory, instrument = send.instrument(Registry)
        instrument.start()
        instruments.append(instrument)
        window = trial.make_window(target, runtime=send.runtime(registry_factory=factory, backend_factory=backend),
                                   send=send)[1]
        windows.append(window)
        window.show()
        wait(qapp, lambda: window.controller.state != "loading" and window.controller._pending is None)
        assert window.controller.idle_boundary(), (window.controller.state, window.controller.message)
        assert window.controller.snapshot.selected == trial.CONVERSATION
        return send, window, reads, backends, instrument

    yield start, windows
    for window in windows:
        close(qapp, window)
        window.deleteLater()
    for instrument in reversed(instruments):
        instrument.stop()


def close(qapp, window):
    controller = window.controller
    if controller.state != "closed":
        window.close()
        wait(qapp, lambda: controller.state == "closed")
    assert controller.storage.physically_closed


def enable(window):
    window.api_consent.click()
    window.api_button.click()
    assert window.controller.api_enabled


def submit(qapp, window):
    window.editor.setPlainText(trial.INPUT)
    window.send_button.click()
    controller = window.controller
    wait(qapp, lambda: controller.idle_boundary() and not controller._jobs and controller.session_requests_used == 1)


def test_paid_consent_send_save_and_closed_restart(qapp, run):
    start, windows = run
    send, window, reads, backends, instrument = start()
    controller = window.controller
    window.editor.setPlainText(trial.INPUT)
    assert controller.api_access_state == "closed" and not window.api_consent.isChecked()
    assert not window.send_button.isEnabled() and not window.api_button.isEnabled()
    assert trial.MODEL in window.applied_status.text() and "USD 0.009984" in window.applied_status.text()
    assert all(label in window.api_scope.text() for label in ("入力", "キャラ設定", "成功履歴", "メモ"))
    assert not reads and not backends and not window.audio_toggle_button.isEnabled()
    enable(window)
    assert not reads and not backends
    submit(qapp, window)
    assert reads == ["OPENAI_API_KEY"] and len(backends) == 1
    assert len(backends[0].streams) == 1 and backends[0].streams[0].closed
    assert "温かいりんご茶はいかがですか。" in window.history.toPlainText()
    assert json.loads(send.expected_body)["service_tier"] == "default"
    assert not controller.can_send and not controller.enable_api()
    QTest.mouseClick(window.usage_button, Qt.LeftButton)
    close(qapp, window)
    result = send.finish(controller, window, 0)
    assert result["estimated_usd"] == "0.0005025" and result["billing_confirmed"] is False
    assert sorted(p.name for p in send.evidence.iterdir()) == [
        "key-read-attempt.json", "post-attempt.json", "reservation.json", "send-return.json"]
    assert trial.INPUT.encode() not in b"".join(p.read_bytes() for p in send.evidence.iterdir())
    with pytest.raises(FileExistsError):
        trial.seed(send.evidence.parent)
    instrument.stop()

    target = NormalTarget.prepare(send.target.root)
    reopened, view = trial.make_window(target, runtime=trial.OfflineRuntime(), expected=result)
    windows.append(view)
    view.show()
    wait(qapp, lambda: reopened.idle_boundary() and reopened.snapshot.selected == trial.CONVERSATION)
    assert reopened.api_access_state == "closed" and not view.api_consent.isChecked()
    assert not view.api_button.isEnabled() and not view.tabs.isVisible()
    assert "送信枠 0 回" in view.applied_status.text()
    assert not reopened.enable_api()
    QTest.mouseClick(view.usage_button, Qt.LeftButton)
    assert view.observed_usage == result
    close(qapp, view)
    assert result == trial.saved(target, result["generation"], result["turn_id"])
    trial.reserve_review(send.evidence, result)
    with pytest.raises(FileExistsError):
        trial.reserve_review(send.evidence, result)
    assert reads == ["OPENAI_API_KEY"] and len(backends) == 1


def test_changed_input_stops_before_key_and_post(qapp, run):
    start, _ = run
    send, window, reads, backends, _ = start()
    enable(window)
    window.editor.setPlainText("固定入力と別の合成文")
    window.send_button.click()
    wait(qapp, lambda: send.failure is not None)
    assert not reads and not backends and not list(send.evidence.iterdir())
    assert trial.db_rows(send.target) == [] and not window.controller.enable_api()


def test_consent_withdrawn_stops_without_key_lookup(qapp, run):
    start, _ = run
    send, window, reads, backends, _ = start()
    enable(window)
    QTest.mouseClick(window.api_button, Qt.LeftButton)
    assert send.failure == "consent_withdrawn" and window.controller.api_access_state == "closed"
    assert not window.api_button.isEnabled() and not window.controller.enable_api()
    assert not reads and not backends


def test_stop_during_durable_marker_prevents_actual_hkcu_read(qapp, run, monkeypatch):
    start, _ = run
    send, window, reads, backends, _ = start()
    original = trial.publish
    publishing, release = Event(), Event()

    def hold_marker(path, record):
        if path.name == "key-read-attempt.json":
            publishing.set()
            assert release.wait(4)
        original(path, record)

    monkeypatch.setattr(trial, "publish", hold_marker)
    enable(window)
    window.editor.setPlainText(trial.INPUT)
    window.send_button.click()
    try:
        wait(qapp, publishing.is_set)
        assert window.stop_button.isEnabled()
        window.stop_button.click()
    finally:
        release.set()
    wait(qapp, lambda: window.controller.idle_boundary() and not window.controller._jobs)
    assert not reads and not backends and not send.post
    assert (send.evidence / "key-read-attempt.json").is_file()
    assert window.controller.snapshot.turns[-1].status == "CANCELLED"


@pytest.mark.parametrize("failure", ["missing_usage", "deadline_during_connect", "midnight_during_connect"])
def test_missing_usage_or_deadline_never_passes_and_consumes_attempt(qapp, run, failure):
    start, _ = run
    send, window, reads, backends, _ = start(with_usage=failure != "missing_usage",
            expire_at_connect=failure == "deadline_during_connect", roll_day_at_connect=failure == "midnight_during_connect")
    enable(window)
    submit(qapp, window)
    assert reads == ["OPENAI_API_KEY"] and len(backends) == 1
    if failure != "missing_usage":
        assert not backends[0].streams[0].writes and backends[0].streams[0].closed
    assert not window.controller.can_send and not window.controller.enable_api()
    close(qapp, window)
    with pytest.raises(trial.TrialError):
        send.finish(window.controller, window, 0)
    assert (send.evidence / "post-attempt.json").is_file() and not (send.evidence / "send-return.json").exists()
