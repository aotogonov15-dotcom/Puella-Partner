"""Exercise paid admission and usage stops with synthetic HTTP and no playback."""

from contextlib import ExitStack
from decimal import Decimal
from time import monotonic

import pytest

from app.s11 import free_input_voice_gate as scope
from scripts import s31_structured_sub_trial as s31
from scripts import s49_free_input_voice_trial as runner
from test_normal_window import gui, no_live_io
from test_s27_gui import no_physical_player
from test_s1_gui import wait
import test_s31_dialogue_gui as synthetic_dialogue
from test_s31_structured_reply_probe import envelope
from test_s31_structured_sub_trial import read, synthetic_runtime
from test_s38_reference_gui import reference_plan
from test_s8_audio import Player


@pytest.mark.parametrize("fault", ["budget", "missing_usage", "input_tokens", "tier"])
def test_paid_trial_stops_before_grant_on_invalid_budget_or_provider_metadata(
        qapp, gui, reference_plan, monkeypatch, no_physical_player, fault):
    session = scope.FreeInputVoiceSession(scope.FreeInputVoicePlan(**vars(reference_plan)), clock=monotonic)
    session.initialize()
    plan, fingerprint = runner.load_plan()
    fixture = s31._seed_fixture(plan, fingerprint, session.plan.root, "chat")
    _, target, evidence, _ = fixture
    raw = envelope(("speech", "先ほどの話題を続けましょう。"))
    runtime, reads, backends = synthetic_runtime(
        monkeypatch, raw, input_tokens=10241 if fault == "input_tokens" else 900,
        service_tier="priority" if fault == "tier" else "default")
    events = synthetic_dialogue.synthetic_events

    def events_without_usage(*args, **kwargs):
        for event in events(*args, **kwargs):
            if event["type"] == "response.completed":
                del event["response"]["usage"]
            yield event

    if fault == "missing_usage":
        monkeypatch.setattr(synthetic_dialogue, "synthetic_events", events_without_usage)
    c, w = gui(mode="openai", target=target, empty=True, runtime=runtime)

    def setup_fake_audio(trial):
        assert c.audio.configure_synthesizer(trial._fake, s31.REVISION)
        c.audio.player_factory = lambda **_: Player()
        c.audio.complete_speech = trial._hold_speech

    monkeypatch.setattr(runner.FreeInputVoiceTrial, "_install_audio", setup_fake_audio)
    monkeypatch.setattr(runner.FreeInputVoiceTrial, "_voice_bound", s31.Trial._voice_bound)
    monkeypatch.setattr(runner.FreeInputVoiceTrial, "verify_registered_source", lambda _: None)
    with ExitStack() as instrumentation:
        trial = runner.FreeInputVoiceTrial(w, fixture, session=session, player_factory=None, player=None)
        trial.instrument(instrumentation)
        w.show()
        w.audio_toggle_button.click()
        wait(qapp, lambda: c.audio_ready)
        text = "短いメモを持っていきましょう。"
        w.editor.setPlainText(text)
        assert trial.send_ready() and trial.armed is None
        w.api_consent.setChecked(True)
        w.api_button.click()
        assert c.api_enabled and not reads and not backends
        if fault == "budget":
            trial.estimated_uncached = Decimal("0.020049")
            with pytest.raises(s31.TrialError, match="s49_send_not_ready"):
                trial.arm_input(text)
            assert trial.pending is trial.armed is None
            assert s31.db_rows(target) == [] and not reads and not backends
            return

        trial.arm_input(text)
        w.send_button.click()
        wait(qapp, lambda: c.idle_boundary() and not c._jobs)
        c.disable_api()
        assert trial.held is not None and trial.key_reads == trial.dispatch_count == len(reads) == len(backends) == 1
        assert s31.db_rows(target)[0][3] == text
        if fault == "tier":
            trial.meter_pending()
            assert trial.provider_tier_matches is False
            with pytest.raises(s31.TrialError, match="s46_provider"):
                trial.release_after_review(semantic_ok=True)
        else:
            with pytest.raises(s31.TrialError, match="usage_unknown" if fault == "missing_usage" else "token_limit"):
                trial.meter_pending()
            assert read(evidence, "1-meter.json")["usage_state"] == "UNKNOWN"
        assert not any(evidence.glob("voice-grant-*.json")) and trial.generated == []
