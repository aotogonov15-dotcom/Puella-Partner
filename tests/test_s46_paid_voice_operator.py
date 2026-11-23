"""Exercise the bounded S46 composition with its real owners and fake leaves."""

from concurrent.futures import Future
import os
from time import monotonic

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
    "arm_expired_closed", "arm_expired_enable_click", "arm_expired_send_click", "arm_expired_memory",
    "arm_expired_memory_failed", "arm_expired_too_late_to_prepare",
    "sub_complete_without_time_to_prepare", "prepare_click_at_cutoff", "first_audio_not_ready_at_cutoff",
    "fragmented_sub",
])
def test_dedicated_paid_voice_operator(qapp, paid_plan, monkeypatch, no_live_io, no_physical_player, fault):
    plan, _ = runner.s31.load_plan(runner.s31.PRODUCT_SEQUENCE_PLAN)
    sub_speech = "そうですね。" + SPEECH if fault == "fragmented_sub" else SPEECH
    replies = (
        envelope(("narration", "地図を開く。"),
                 ("speech", "北門広場でお会いしましょう。青い双眼鏡がよさそうです。")),
        envelope(("speech", sub_speech), ("narration", PROSE), ("quote", QUOTE)),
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
    clock_shift = 0
    session = PaidVoiceSession(paid_plan, clock=lambda: monotonic() + clock_shift)
    session.initialize()
    operator = runner._PaidVoiceOperator(session, runtime, lambda _: player, lambda: ("01", ["01"]))
    seen, errors, holding = [], [], []
    recovered_cases = {"arm_expired_closed", "arm_expired_enable_click", "arm_expired_send_click"}
    memory_cases = {"arm_expired_memory", "arm_expired_memory_failed"}
    expiry_cases = recovered_cases | memory_cases | {"arm_expired_too_late_to_prepare"}
    cutoff_cases = {"sub_complete_without_time_to_prepare", "prepare_click_at_cutoff"}
    expiry_triggered = expiry_checked = False

    def reach_last_preparation_cutoff(trial):
        nonlocal clock_shift
        clock_shift += (trial.started + trial.limits["close_start_seconds"]
                        - trial.settings.llm.total_timeout_seconds
                        - trial.limits["arm_to_send_seconds"] - trial.clock())

    def expire_armed_sub(window, trial, c):
        nonlocal clock_shift
        assert c.selected_conversation.role == "SUB" and not c.snapshot.turns
        assert trial.attempted == trial.key_reads == trial.dispatch_count == len(backends) == len(reads) == 1
        window.api_consent.setChecked(True)
        if fault == "arm_expired_send_click" or fault in memory_cases:
            window.api_button.click()
            assert c.api_enabled and window.send_button.isEnabled()
        if fault == "arm_expired_memory_failed":
            submit = c.storage.submit

            def fail_memory(operation, *args):
                if operation != "memory_context":
                    return submit(operation, *args)
                unavailable = Future()
                unavailable.set_exception(OSError("synthetic memory failure"))
                return unavailable

            monkeypatch.setattr(c.storage, "submit", fail_memory)
        if fault in memory_cases:
            window.send_button.click()
            assert c.memory_preparing and c.active is None
        if fault == "arm_expired_memory_failed":
            c._poll_memory()
            assert c.idle_boundary() and not c._memory_database_available
        clock_shift += trial.limits["arm_to_send_seconds"]
        if fault == "arm_expired_too_late_to_prepare":
            reach_last_preparation_cutoff(trial)
        elif fault == "arm_expired_enable_click":
            window.api_button.click()
        elif fault == "arm_expired_send_click":
            window.send_button.click()
        # Re-run the poll on the GUI owner immediately so the memory-preparing
        # case still has a pending local operation even if SQLite already read it.
        operator.poll()
        if fault in memory_cases:
            assert c.closing and session.failure == "s46_arm_expired"
            return
        assert not c.closing and trial.armed is None and c.api_access_state == "closed"
        assert not c.runtime.enabled and not window.api_consent.isChecked()
        assert not window.send_button.isEnabled() and not window.api_button.isEnabled()
        assert c.selected_conversation.role == "SUB" and window.editor.toPlainText() == trial.step["input"]
        assert not c.send(trial.step["input"]) and not c.enable_api()
        assert trial.attempted == len(reads) == len(backends) == 1
        assert len(trial.rows) == 1 and runner.s31.db_rows(trial.target) == trial.rows
        assert not any(operator.evidence.glob("2-*"))
        assert session.counts["generate"] == session.counts["playback"] == len(holding) == 2
        assert window.trial_notice.isVisible()
        assert "過ぎました" in window.trial_notice.text()
        if fault == "arm_expired_too_late_to_prepare":
            assert not operator.advance.isEnabled()
            assert not window.trial_buttons[operator.advance].isEnabled()
            assert "残り時間が足りません" in window.trial_notice.text()
            window.trial_buttons[operator.stop].click()
        else:
            assert operator.advance.isEnabled()
            assert window.trial_buttons[operator.advance].text() == "同じ固定入力を準備し直す"

    def drive():
        nonlocal expiry_triggered, expiry_checked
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
                layout = window.conversation_page.layout()
                editor_index = layout.indexOf(window.editor)
                assert layout.itemAt(editor_index - 2).widget() is window.trial_notice
                assert [layout.itemAt(editor_index - 1).layout().itemAt(i).widget()
                        for i in range(len(window.trial_buttons))] == list(window.trial_buttons.values())
                assert all(button.defaultAction() is action and button.isVisible()
                           for action, button in window.trial_buttons.items())
                assert not window.trial_buttons[operator.advance].isEnabled()
                if fault == "first_audio_not_ready_at_cutoff":
                    reach_last_preparation_cutoff(trial)
                    operator.poll()
                    assert not window.trial_buttons[operator.advance].isEnabled()
                    assert "残り時間が足りません" in window.trial_notice.text()
                    window.trial_buttons[operator.stop].click()
                else:
                    window.audio_toggle_button.click()
            elif player.active:
                if fault == "cancelled_playback":
                    player.stop()
                    player.release()
                elif holding[-1:] == [player.active]:
                    assert session.counts["generate"] == len(player.started)
                    assert trial.pending is not None and not c.api_enabled and not operator.advance.isEnabled()
                    if fault == "sub_complete_without_time_to_prepare" and len(player.started) == 4:
                        reach_last_preparation_cutoff(trial)
                    player.release()
                else:
                    holding.append(player.active)
                    player.finish()
            elif operator.accept.isEnabled() and trial.released_turn < trial.attempted:
                assert c.api_access_state == "closed" and not c._jobs
                assert session.counts["generate"] == len(player.started)
                assert window.trial_notice.text() == trial.steps[trial.attempted - 1]["semantic_review"]
                if fault == "human_reject":
                    window.trial_buttons[operator.reject].click()
                else:
                    window.trial_buttons[operator.accept].click()
            elif trial.armed is not None:
                if fault in expiry_cases and trial.attempted == 1 and not expiry_triggered:
                    expiry_triggered = True
                    expire_armed_sub(window, trial, c)
                    expiry_checked = True
                    return
                if not c.api_enabled:
                    window.api_consent.setChecked(True)
                    window.api_button.click()
                if window.send_button.isEnabled():
                    seen.append(c.selected_conversation.role)
                    window.send_button.click()
            elif fault in cutoff_cases and len(trial.results) == 2:
                prepare = window.trial_buttons[operator.advance]
                if fault == "prepare_click_at_cutoff":
                    assert prepare.isEnabled()
                    reach_last_preparation_cutoff(trial)
                    prepare.click()
                assert c.selected_conversation.role == "SUB"
                assert c.api_access_state == "closed" and not c.runtime.enabled
                assert trial.armed is None and trial.pending is None and not operator.selecting
                assert not prepare.isEnabled() and not operator.advance.isEnabled()
                assert "残り時間が足りません" in window.trial_notice.text()
                assert not any(operator.evidence.glob("3-*"))
                window.trial_buttons[operator.stop].click()
            elif operator.advance.isEnabled() and trial.pending is None:
                window.trial_buttons[operator.advance].click()
            elif len(trial.results) == 3:
                if fault == "missing_dispatch_receipt":
                    (operator.evidence / "1-post-dispatch.json").unlink()
                window.trial_buttons[operator.stop].click()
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
    if fault in expiry_cases:
        assert expiry_checked
    if fault is None or fault in recovered_cases or fault == "fragmented_sub":
        assert result["outcome"] == "PASS", result
        clips = [2, 1, 2] if fault == "fragmented_sub" else [2, 2, 2]
        assert result["verified_clips"] == sum(clips) and len(reads) == len(backends) == 3
        assert seen == ["MAIN", "SUB", "MAIN"]
        assert len(result["paid_receipt_sha256"]) == 21
        assert [stage["request_history_pairs"] for stage in operator.trial.results] == [0, 0, 1]
        assert [stage["registered_chunks"] for stage in operator.trial.results] == clips
        assert all(read(operator.evidence, f"{step}-timing.json")["review_seconds"] >= 0 for step in range(1, 4))
        if fault == "fragmented_sub":
            assert len(runner.s31.speech_chunks([sub_speech])) == 3
            grant = read(operator.evidence, "voice-grant-2.json")
            assert grant["chunk_sha256"] == [runner.digest(sub_speech)]
            assert operator.trial.generated[2:3] == [sub_speech]
    elif fault == "missing_dispatch_receipt":
        assert result["outcome"] == "UNKNOWN" and result["stop_code"] == "s46_final_evidence_unknown"
        assert len(reads) == len(backends) == 3
    elif fault in expiry_cases:
        assert result["outcome"] == "UNKNOWN" and result["stages"] == ["PASS", "NOT_RUN", "NOT_RUN"]
        assert len(reads) == len(backends) == 1 and len(player.started) == 2
        if fault in memory_cases:
            assert result["stop_code"] == "s46_arm_expired"
    elif fault in cutoff_cases:
        assert result["outcome"] == "UNKNOWN" and result["stages"] == ["PASS", "PASS", "NOT_RUN"]
        assert seen == ["MAIN", "SUB"] and len(reads) == len(backends) == 2 and len(player.started) == 4
    elif fault == "first_audio_not_ready_at_cutoff":
        assert result["stages"] == ["NOT_RUN", "NOT_RUN", "NOT_RUN"]
        assert not seen and not reads and not backends and not player.started
    else:
        assert result["outcome"] != "PASS" and len(reads) == len(backends) == 1, result
        assert result["stages"][-2:] == ["NOT_RUN", "NOT_RUN"]
        assert len(player.started) == int(fault == "cancelled_playback")
        assert result["cost_usd"] == "0.000999"
        if fault == "human_reject":
            assert result["outcome"] == result["stage_reports"][0]["conversation_quality"] == "FAIL"
        if fault == "http_close":
            assert not close_fault[0]


def test_paid_speech_keeps_whitespace_and_speaker_boundaries():
    voice = ["Hello!  Still here? Yes.", "次の台詞です。"]
    assert len(runner.s31.speech_chunks(voice)) == 4
    assert runner._paid_speech_chunks(voice) == voice


def test_paid_speech_combines_up_to_the_utf8_cap():
    first, second, third = [char * 39 + "。" for char in "あいう"]
    speech = [first + second + third]
    assert runner._paid_speech_chunks(speech) == [first + second, third]
    assert len((first + second).encode("utf-8")) == runner.MAX_CLIP_BYTES
