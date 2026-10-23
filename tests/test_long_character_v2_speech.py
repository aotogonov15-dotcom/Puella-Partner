"""Normal UI final gate with Fake Speech/TTS and synchronous reentry."""
import pytest

from app.models.chat_execution import ResponseCompleteness as C
from app.models.chat_timing import ChatTimingMetrics
from app.services.openai_chat_service import OpenAIChatResult
from test_main_window import (make_activated_window, make_profile, make_voice_config,
    FakeTtsService, FakeAudioPlayer, SyncThreadPool, HoldingThreadPool)


@pytest.mark.parametrize("completeness", list(C))
def test_only_complete_canonical_final_reaches_normal_speech(qapp, monkeypatch, completeness):
    tts=FakeTtsService()
    class Provider:
        def stream_reply_with_metrics(self, user, **options):
            options["on_delta"]("暫定本文。"*30)
            assert tts.requests == []
            return OpenAIChatResult("最終本文だけ。",ChatTimingMetrics(),completeness)
    window=make_activated_window(character_profile=make_profile(voice=make_voice_config()),
        chat_service=Provider(), tts_service=tts, audio_player=FakeAudioPlayer(), thread_pool=SyncThreadPool())
    fed=[]
    original=window.speech_pipeline.feed_delta
    def feed(identity,text):
        fed.append(text)
        return original(identity,text)
    monkeypatch.setattr(window.speech_pipeline,"feed_delta",feed)
    window.message_input.setText("synthetic")
    window.send_current_message()
    assert fed == (["最終本文だけ。"] if completeness is C.COMPLETE else [])
    if completeness is C.COMPLETE:
        assert len(tts.requests)==1
        request=window._chat_interaction_ownership
        # Duplicate exact callback cannot feed a second time.
        window._on_reply_ready(request.request_id,"other")
        assert fed==["最終本文だけ。"]
    else:
        assert tts.requests==[]
    window.begin_shutdown()


def test_normal_capacity_rejection_preserves_editor_and_previous_exact_stop(qapp):
    from test_main_window import FakeChatService
    from app.models.model_capacity import CapacityReason
    provider=FakeChatService()
    provider.model_name="gpt-5-mini"
    pool=HoldingThreadPool()
    window=make_activated_window(chat_service=provider,thread_pool=pool)
    window.message_input.setText("first")
    window.send_current_message()
    request=window._chat_interaction_ownership
    provider.model_name="unsupported"
    window.message_input.setText("  unsent\u00a0 ")
    window.send_current_message()
    assert window.last_capacity_rejection is CapacityReason.MODEL
    assert window._chat_interaction_ownership is request and len(pool.workers)==1
    assert not pool.workers[0].is_stop_requested()
    assert window.message_input.text()=="  unsent\u00a0 "
    assert window.request_chat_stop() and pool.workers[0].is_stop_requested()
    window.begin_shutdown()


def test_expiry_during_acceptance_callback_preserves_previous_generation(qapp):
    from datetime import datetime,timezone
    from app.models.model_capacity import CapacityClock,admit_content
    from test_main_window import FakeChatService
    t=[datetime(2026,10,20,12,tzinfo=timezone.utc).timestamp(),0.0]
    clock=CapacityClock(lambda:t[0],lambda:t[1])
    provider=FakeChatService()
    provider.admit_content=lambda instructions,user:admit_content(instructions,user,clock=clock)
    provider.validate_capacity=clock.validate
    pool=HoldingThreadPool()
    window=make_activated_window(chat_service=provider,thread_pool=pool)
    window.message_input.setText("first")
    window.send_current_message()
    previous=window._current_chat_record()
    def cross_deadline():
        end=datetime(2026,11,19,tzinfo=timezone.utc).timestamp()
        t[1]+=end-t[0];t[0]=end
        return 1.0
    window._timer=cross_deadline
    window.message_input.setText("unsent")
    window.send_current_message()
    assert window._current_chat_record() is previous and window._is_current_generation(previous)
    assert len(pool.workers)==1 and not pool.workers[0].is_stop_requested()
    assert window.message_input.text()=="unsent"
    window.begin_shutdown()


@pytest.mark.parametrize("stop", ["stop", "shutdown", "reentry"])
def test_late_normal_final_cannot_restart_speech(qapp,monkeypatch,stop):
    from test_main_window import FakeChatService
    tts=FakeTtsService()
    pool=HoldingThreadPool()
    window=make_activated_window(character_profile=make_profile(voice=make_voice_config()),
        chat_service=FakeChatService(), tts_service=tts,audio_player=FakeAudioPlayer(),thread_pool=pool)
    window.message_input.setText("synthetic")
    window.send_current_message()
    worker=pool.workers[0]
    worker.signals.raw_delta_ready.emit(worker.interaction_id,"partial"*30)
    assert tts.requests==[]
    if stop=="stop":window.request_chat_stop()
    elif stop=="shutdown":window.begin_shutdown()
    else:
        original=window.chat_panel.finish_assistant_message
        def finish(*args):
            window.request_chat_stop()
            return original(*args)
        monkeypatch.setattr(window.chat_panel,"finish_assistant_message",finish)
    worker.signals.reply_ready.emit(worker.interaction_id,"canonical",ChatTimingMetrics())
    assert tts.requests==[]
    window.begin_shutdown()
