"""Exercise the bounded S46 composition with its real owners and fake leaves."""

import os

import pytest
from PySide6.QtCore import QTimer

from app.s11.paid_voice_gate import PaidVoiceSession
from scripts import s46_paid_voice_trial as runner
from test_normal_window import no_live_io
from test_s27_gui import no_physical_player
from test_s31_structured_reply_probe import envelope
from test_s31_structured_sub_trial import PROSE, QUOTE, SPEECH, read, synthetic_runtime
from test_s46_paid_voice_gate import paid_plan, reference_plan
from test_s8_audio import Player


@pytest.mark.skipif(os.name != "nt", reason="Windows registered WAV custody")
@pytest.mark.parametrize("fault", [
    None, "unconfirmed_tier", "human_reject", "cancelled_playback", "http_close", "missing_dispatch_receipt",
])
def test_dedicated_paid_voice_operator(qapp, paid_plan, monkeypatch, no_live_io, no_physical_player, fault):
    plan, _ = runner.s31.load_plan(runner.s31.PRODUCT_SEQUENCE_PLAN)
    replies = (
        envelope(("narration", "地図を開く。"),
                 ("speech", "北門広場でお会いしましょう。青い双眼鏡がよさそうです。")),
        envelope(("speech", SPEECH), ("narration", PROSE), ("quote", QUOTE)),
        envelope(("speech", "北門広場へ青い双眼鏡をお持ちください。ほうじ茶は温かくし、合言葉はまだ聞いていません。")),
    )
    by_input = dict(zip((step["input"] for step in plan["steps"]), replies, strict=True))
    runtime, reads, backends = synthetic_runtime(monkeypatch, lambda request: by_input[request.user],
            service_tier="priority" if fault == "unconfirmed_tier" else "default")
    close_fault = [fault == "http_close"]
    if close_fault[0]:
        original_backend = runtime._backend_factory

        def with_close_fault(request, control):
            backend = original_backend(request, control)
            connect = backend.connect_tcp

            def connect_stream(*args, **kwargs):
                stream = connect(*args, **kwargs)
                close = stream.close

                def close_stream():
                    if close_fault[0]:
                        raise OSError("synthetic-close-fault")
                    close()

                stream.close = close_stream
                return stream

            backend.connect_tcp = connect_stream
            return backend

        runtime._backend_factory = with_close_fault
    player = Player()
    player.auto_release = False
    session = PaidVoiceSession(paid_plan)
    session.initialize()
    operator = runner._PaidVoiceOperator(session, runtime, lambda _: player, lambda: ("01", ["01"]))
    seen, errors, holding = [], [], []

    def drive():
        if operator.window is None:
            return
        if operator.controller.closing:
            if close_fault[0] and operator.window.retry_button.isEnabled() and operator.controller.can_retry_cleanup:
                close_fault[0] = False
                operator.window.retry_button.click()
            if player.active:
                player.release()
            return
        window, trial, c = operator.window, operator.trial, operator.controller
        try:
            if window.audio_toggle_button.isEnabled():
                assert not reads and not backends and not player.started and not c.api_enabled
                window.audio_toggle_button.click()
            elif player.active:
                if fault == "cancelled_playback":
                    player.stop()
                    player.release()
                elif holding[-1:] == [player.active]:
                    assert session.counts["generate"] == len(player.started)
                    assert trial.pending is not None and not c.api_enabled and not operator.advance.isEnabled()
                    player.release()
                else:
                    holding.append(player.active)
                    player.finish()
            elif operator.accept.isEnabled() and trial.released_turn < trial.attempted:
                assert c.api_access_state == "closed" and not c._jobs
                assert session.counts["generate"] == len(player.started)
                if fault == "human_reject":
                    operator.reject.trigger()
                else:
                    operator.accept.trigger()
            elif trial.armed is not None:
                if not c.api_enabled:
                    window.api_consent.setChecked(True)
                    window.api_button.click()
                if window.send_button.isEnabled():
                    seen.append(c.selected_conversation.role)
                    window.send_button.click()
            elif operator.advance.isEnabled() and trial.pending is None:
                operator.advance.trigger()
            elif len(trial.results) == 3:
                if fault == "missing_dispatch_receipt":
                    (operator.evidence / "1-post-dispatch.json").unlink()
                operator.stop.trigger()
        except BaseException as error:
            errors.append(error)
            if player.active:
                player.stop()
                player.release()
            operator._abort("test_driver_unknown")

    timer = QTimer()
    timer.timeout.connect(drive)
    timer.start(10)
    watchdog = QTimer()
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(lambda: operator._abort("test_watchdog_unknown"))
    watchdog.start(10000)
    try:
        result = operator.run(qapp)
    finally:
        timer.stop()
        watchdog.stop()
    assert not errors, errors
    assert result == read(operator.evidence, "result.json")
    assert result["owner_return"] and operator.controller.storage.physically_closed
    assert operator.controller.audio.physically_closed and not list(operator.fixture[1].root.glob("audio/**/*.wav"))
    if fault is None:
        assert result["outcome"] == "PASS", result
        assert result["verified_clips"] == 6 and len(reads) == len(backends) == 3
        assert seen == ["MAIN", "SUB", "MAIN"]
        assert len(result["paid_receipt_sha256"]) == 21
        assert [stage["request_history_pairs"] for stage in operator.trial.results] == [0, 0, 1]
        assert [stage["registered_chunks"] for stage in operator.trial.results] == [2, 2, 2]
        assert all(read(operator.evidence, f"{step}-timing.json")["review_seconds"] >= 0 for step in range(1, 4))
    elif fault == "missing_dispatch_receipt":
        assert result["outcome"] == "UNKNOWN" and result["stop_code"] == "s46_final_evidence_unknown"
        assert len(reads) == len(backends) == 3
    else:
        assert result["outcome"] != "PASS" and len(reads) == len(backends) == 1, result
        assert result["stages"][-2:] == ["NOT_RUN", "NOT_RUN"]
        assert len(player.started) == int(fault == "cancelled_playback")
        assert result["cost_usd"] == "0.000999"
        if fault == "human_reject":
            assert result["outcome"] == result["stage_reports"][0]["conversation_quality"] == "FAIL"
        if fault == "http_close":
            assert not close_fault[0]
