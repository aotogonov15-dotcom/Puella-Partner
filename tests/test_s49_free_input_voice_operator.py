"""Exercise the ordinary GUI send path with mock HTTP, registry, and Native audio."""

from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
from time import monotonic

import pytest
from PySide6.QtCore import QTimer

from app.normal.irodori_launch import canonical
from app.s11 import free_input_voice_gate as scope, gate
from scripts import s49_free_input_voice_operator as runner
from test_normal_window import no_live_io
from test_s27_gui import no_physical_player
from test_s31_structured_reply_probe import envelope
from test_s31_structured_sub_trial import PROSE, QUOTE, read, synthetic_runtime
from test_s38_reference_gui import reference_plan
from test_s8_audio import Player


MESSAGES = ("天体観測に小さな遠眼鏡を持っていきます。", "それはどこに置きましょうか。", "では帰るときはどうしましょう。")
CLIPS = ("小さな遠眼鏡ですね。", "先ほどの遠眼鏡は荷物台に置きましょう。", "帰る前に遠眼鏡を忘れずに持ち帰りましょう。")
# Reproduce the three saved segment sizes of the original run with synthetic text.
THIRD_SPEECH = ("星" * 30 + "。", "月" * 31 + "。" + "雲" * 34 + "。", "空" * 36 + "。")


@pytest.mark.skipif(os.name != "nt", reason="Windows registered WAV custody")
@pytest.mark.parametrize("fault", [
    None, "quality", "quote_only", "receipt", "route", "playback_receipt", "meter_receipt",
    "registered_missing", "deadline", "http_close",
    "three_speech", "nine_clips", "clip_overflow",
])
def test_free_input_uses_normal_send_and_holds_audio(qapp, reference_plan, monkeypatch, no_live_io,
                                                      no_physical_player, fault):
    rights_path = Path(reference_plan.rights_record.path)
    rights = gate.decode(rights_path.read_bytes())
    raw = canonical(dict(rights, scope=scope.FreeInputVoicePlan.reference_scope)) + b"\n"
    rights_path.write_bytes(raw)
    plan = scope.FreeInputVoicePlan(**vars(replace(reference_plan, rights_record=gate.FilePin(
        str(rights_path), len(raw), sha256(raw).hexdigest()))))
    requests = []
    speech_by_turn = tuple((clip,) for clip in CLIPS)
    if fault in {"three_speech", "nine_clips", "clip_overflow"}:
        first_two = (
            (CLIPS[0], "荷札をつけておきましょう。"),
            (CLIPS[1], "荷札も見えるように置いてください。"),
        )
        if fault == "nine_clips":
            first_two = tuple((*parts, "準備を続けましょう。") for parts in first_two)
        third = (*THIRD_SPEECH, "四つ目の発話です。") if fault == "clip_overflow" else THIRD_SPEECH
        speech_by_turn = (*first_two, third)

    def respond(request):
        requests.append(request)
        speech = tuple(("speech", part) for part in speech_by_turn[MESSAGES.index(request.user)])
        if fault == "quote_only":
            speech = ()
        return envelope(("narration", PROSE), *speech[:1], ("quote", QUOTE), *speech[1:])

    runtime, reads, backends = synthetic_runtime(monkeypatch, respond, service_tier="default")
    close_fault = [fault == "http_close"]
    if fault == "http_close":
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
    clock_shift = 0
    output = "01"
    session = scope.FreeInputVoiceSession(plan, clock=lambda: monotonic() + clock_shift)
    session.initialize()
    player = Player()
    operator = runner._FreeVoiceOperator(session, runtime, lambda _: player, lambda: (output, [output]))
    if fault == "registered_missing":
        finish = operator._final

        def remove_registered_after_return():
            Path(plan.registered_pin.path).unlink()
            return finish()

        operator._final = remove_registered_after_return
    failures, consented, submitted = [], [], []

    def drive():
        nonlocal clock_shift, output
        c, w, trial = operator.controller, operator.window, operator.trial
        if w is None:
            return
        try:
            if c.closing:
                if fault == "http_close" and c.can_retry_cleanup:
                    assert w.retry_button.isEnabled()
                    assert not w.send_button.isEnabled()
                    close_fault[0] = False
                    w.retry_button.click()
                return
            if not c.audio.enabled:
                assert c.api_access_state == "closed" and not reads and not backends and not player.started
                assert not w.editor.isReadOnly() and not w.send_button.isEnabled()
                w.editor.setPlainText(MESSAGES[0])
                if fault == "deadline":
                    assert not w.editor.isReadOnly()
                    clock_shift += 541
                    operator.poll()
                    return
                w.audio_toggle_button.click()
                return
            if player.active:
                assert c.api_access_state == "closed" and not w.send_button.isEnabled()
                player.finish()
                return
            if operator.accept.isEnabled():
                index = trial.attempted - 1
                assert len(player.started) == sum(len(parts) for parts in speech_by_turn[:index])
                assert c.api_access_state == "closed"
                assert not w.api_consent.isChecked() and not w.send_button.isEnabled()
                committed = c.snapshot.turns[-1]
                assert committed.status == "SUCCEEDED" and QUOTE in committed.assistant and PROSE in committed.assistant
                assert all(part in committed.assistant for part in speech_by_turn[index])
                if fault == "quality":
                    w.trial_buttons[operator.reject].click()
                else:
                    if fault == "meter_receipt":
                        (operator.evidence / "1-meter.json").unlink()
                    w.trial_buttons[operator.accept].click()
                return
            n = len(trial.results)
            if n == 3:
                assert not w.send_button.isEnabled() and not w.api_consent.isEnabled()
                w.trial_buttons[operator.stop].click()
                return
            if not trial.send_ready() or n in submitted:
                return
            if n not in consented:
                assert c.api_access_state == "closed" and not w.send_button.isEnabled()
                w.editor.setPlainText(MESSAGES[n])
                w.api_consent.setChecked(True)
                w.api_button.click()
                assert c.api_enabled and w.send_button.isEnabled()
                consented.append(n)
                # Editing after consent and taking over 30 seconds must not expire a draft.
                w.editor.setPlainText(MESSAGES[n] + " ")
                w.editor.setPlainText(MESSAGES[n])
                clock_shift += 35
                return
            if n == 1 and fault == "receipt":
                (operator.evidence / "1-post-dispatch.json").unlink()
            if n == 1 and fault == "playback_receipt":
                (operator.evidence / "playback-1.json").unlink()
            if n == 1 and fault == "route":
                output = "02"
            submitted.append(n)
            w.send_button.click()
        except BaseException as error:
            failures.append(error)
            if player.active:
                player.stop()
            operator._abort("test_driver_unknown")

    timer, watchdog = QTimer(), QTimer()
    timer.timeout.connect(drive)
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(lambda: operator._abort("test_watchdog_unknown"))
    timer.start(10)
    watchdog.start(10000)
    try:
        result = operator.run(qapp)
    finally:
        timer.stop()
        watchdog.stop()

    assert not failures, failures
    assert result == read(operator.evidence, "result.json")
    assert result["schema"] == "puella-s49-result-v2" and result["live"] is False
    assert operator.controller.storage.physically_closed and operator.controller.audio.physically_closed
    assert not list(operator.fixture[1].root.glob("audio/**/*.wav"))
    if fault in {None, "three_speech", "nine_clips"}:
        assert result["outcome"] == "PASS", result
        assert len(reads) == len(backends) == 3
        assert result["verified_clips"] == len(player.started) == sum(len(parts) for parts in speech_by_turn)
        assert [request.user for request in requests] == list(MESSAGES)
        assert [len(request.history) for request in requests] == [0, 1, 2]
        assert operator.trial.generated == [part for parts in speech_by_turn for part in parts]
        assert len({request.conversation_id for request in requests}) == 1
        assert len(result["paid_receipt_sha256"]) == 21
        for step in range(1, 4):
            timing = read(operator.evidence, f"{step}-timing.json")
            assert timing["send_started_at"] <= timing["save_confirmed_at"]
            assert timing["send_to_save_seconds"] >= 0 and timing["review_seconds"] >= 0
            assert timing["clips"][0]["generate_request_to_return_seconds"] >= 0
            assert timing["clips"][0]["returned_to_playback_seconds"] >= 0
    elif fault == "clip_overflow":
        assert result["stages"] == ["PASS", "PASS", "UNKNOWN"]
        assert result["stop_code"] == "s46_speech_cap" and result["counts"]["generate"] == 4
        assert len(reads) == len(backends) == 3 and len(player.started) == 4
        assert not (operator.evidence / "voice-grant-3.json").exists()
        assert runner.s31.db_rows(operator.fixture[1])[-1][4].endswith("「四つ目の発話です。」")
    elif fault == "registered_missing":
        assert result["outcome"] == "UNKNOWN" and len(reads) == len(backends) == len(player.started) == 3
    elif fault == "deadline":
        assert result["stages"] == ["NOT_RUN"] * 3 and operator.recovery_text == MESSAGES[0]
        assert not reads and not backends and not player.started
        assert all(MESSAGES[0].encode() not in path.read_bytes()
                   for path in operator.evidence.glob("*.json"))
    else:
        assert result["outcome"] != "PASS"
        assert len(reads) == len(backends) == 1
        assert result["stages"][1:] == ["NOT_RUN", "NOT_RUN"]
        assert len(player.started) == int(fault in {"receipt", "route", "playback_receipt"})
        assert not close_fault[0]
