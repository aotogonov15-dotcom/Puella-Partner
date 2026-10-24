"""Exact observation wrapper, real Qt/Store/owners; only scope/native paths/provider are synthetic."""
import json
import os
from pathlib import Path
import sys
from time import monotonic, sleep
from types import SimpleNamespace

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from app.main import compose_persistent_application
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.openai_chat_service import OpenAIChatService
from app.services.tts_service import TtsService
from app.smoke.fakes import FakeMediaPlayer
from app.smoke.paths import SmokePaths, load_catalogue
from app.smoke.worker_launch import worker_launch
from app.smoke import scoped_activation, windows_user_paths
from scripts import scoped_live_trial, normal_gui_trial_observer as wrapper


def seed_main(paths):
    """Synthetic existing main; no trial registration/issuance or real initialize."""
    from app.models.conversation import ConversationId
    from app.models.conversation_create import CreateConversationCommand, AttemptDurability
    from app.services.user_settings import SettingsWorker, ConversationRef
    store=ConversationStore(app_root=paths.app)
    settings=None
    try:
        assert store.start().result(10).ready
        conversation=ConversationId('e'*32)
        result=store.create_conversation(CreateConversationCommand(
            store.store_id,conversation,'smoke-test',1)).future.result(10)
        assert result.attempt_durability is AttemptDurability.COMMITTED
        settings=SettingsWorker(ini_path=paths.settings,store=store)
        settings.submit('reserve_main',ConversationRef(store.store_id,'smoke-test',conversation)).result(10)
    finally:
        if settings is not None:
            settings.close()
            settings._thread.join(10)
            assert settings.physically_closed
        store.close()
        assert store.observe().physically_closed and store.dispose_qt_resources()


def run(directory, *, smoke_route=False, delay_seconds=0, text_only=False):
    assert sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
    assert directory.is_relative_to(Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT']))
    directory.mkdir()
    wrapper.EVIDENCE=directory/'evidence'
    wrapper.EVIDENCE.mkdir()
    wrapper.AUTHORITY=directory/'authority'
    trial='a'*32
    registration=wrapper.AUTHORITY/trial/'registered.json'
    registration.parent.mkdir(parents=True)
    # Test process only. No production fallback or source seal is changed.
    scoped_activation.require_scoped_operation=lambda operation:SimpleNamespace(trial_id=trial)
    windows_user_paths.windows_user_directories=lambda:(directory/'home',directory/'local')
    # Keep the pre-import guard's environment. The production clear-env calls
    # execute against a private mapping, never the actual guarded environment.
    wrapper.os=SimpleNamespace(environ={},fsync=os.fsync)
    app=QApplication([])
    assert app.platformName()=='windows'
    paths=SmokePaths(directory/'smoke').prepare()
    if smoke_route:
        profile_path=paths.characters/'smoke-test.json'
        profile=json.loads(profile_path.read_text())
        profile['personality']=['x'*50_000]
        profile_path.write_text(json.dumps(profile))
        seed_main(paths)
    catalogue,voices=load_catalogue(paths)
    wire=[]
    namespace=dict(__name__='app.smoke.scoped_activation',app=app,paths=paths)
    if smoke_route:
        from scripts.isolated_smoke import compose_smoke
        from app.models.model_capacity import CAPACITY
        from app.services.offline_responses import FakeStream
        FakeStream.TEXT = '短い合成文。'
        namespace.update(compose_smoke=compose_smoke, capacity=CAPACITY)
        exec('def compose_scoped_trial():\n'
             '    return compose_smoke(app,paths,model=capacity.model,\n'
             '        max_output_tokens=capacity.output_reservation)\n', namespace)
    else:
        service=OpenAIChatService.offline_fake()
        stream=service._client.stream
        def counted(**kwargs):
            wire.append(True)
            return stream(**kwargs)
        service._client.stream=counted
        store=ConversationStore(app_root=paths.app)
        tts=TtsService(output_dir=paths.wav,parent=app,**worker_launch(paths).tts_options())
        player=AudioPlayer(audio_output=object(),media_player_factory=FakeMediaPlayer,parent=app)
        namespace.update(compose=compose_persistent_application,profile=catalogue[0][0],store=store,
            catalogue=catalogue,voices=voices,service=service,tts=tts,player=player)
        exec('def compose_scoped_trial():\n'
             '    return compose(app,profile,persistence_store=store,settings_path=paths.settings,\n'
             '        character_catalogue=catalogue,voice_profile_loader=voices,legacy_project_root=paths.root,\n'
             '        chat_service=service,tts_service=tts,audio_player=player)\n',namespace)
    facts=dict(synthetic_only=True,stage='startup',send_clicks=0,failures=[])
    owned=[]
    def main(arguments):
        assert arguments==['resume','--windows-gui']
        window,close,sessions,orchestrator=namespace['compose_scoped_trial']()
        owned.extend((window,close,sessions,orchestrator))
        # The wrapper checks this fixed UI label; this remains a Fake transport.
        window.setWindowTitle(window.windowTitle()+' OpenAI / Real (bounded trial)')
        window.show()
        startup=window.persistent_startup
        actual_store=window.persistence_product.store
        if smoke_route:
            # Observe the same factory route used by the real trial, with only
            # the transport, identity and input synthetic. Never activate source.
            actual_stream=window._chat_service._client.stream
            def counted_smoke(**kwargs):
                wire.append(True)
                stream=actual_stream(**kwargs)
                if delay_seconds:
                    class DelayedStream(type(stream)):
                        def __iter__(self):
                            started=monotonic()
                            sleep(delay_seconds)  # Fake provider only; Qt's loop remains running.
                            facts['fake_wait_seconds']=monotonic()-started
                            yield from super().__iter__()
                    stream=DelayedStream()
                return stream
            window._chat_service._client.stream=counted_smoke
            bridge=window.persistence_product.bridge
            resolve=bridge._voice
            def traced_voice(request):
                facts['request_text_only']=request.activation.plan.is_text_only
                try:
                    voice=resolve(request)
                except Exception as error:
                    facts['voice_error']=type(error).__name__
                    raise
                facts['voice_resolved']=voice is not None
                return voice
            bridge._voice=traced_voice
            begin=window.speech_pipeline.begin_interaction
            def traced_begin(*args,**kwargs):
                facts['begin_calls']=facts.get('begin_calls',0)+1
                result=begin(*args,**kwargs)
                facts['begin_accepted']=result
                return result
            window.speech_pipeline.begin_interaction=traced_begin
        def tick():
            try:
                if facts['stage']=='startup' and startup.settings is not None and startup._start_result is not None:
                    if startup.page=='title': QTest.mouseClick(startup.title_screen.enter,Qt.MouseButton.LeftButton)
                    if smoke_route:
                        menu=window.character_menu
                        label='Smoke Test — '+('テキストのみ' if text_only else '音声')
                        action=next(a for a in menu.actions() if a.text()==label)
                        menu.popup(window.mapToGlobal(window.rect().center()))
                        QTest.qWait(20)
                        QTest.mouseClick(menu,Qt.MouseButton.LeftButton,pos=menu.actionGeometry(action).center())
                    else:
                        startup.select_character(startup.profiles['smoke-test'],text_only=False)
                    facts['stage']='selecting'
                elif facts['stage']=='selecting' and startup.page=='create_main':
                    startup.create_main()
                    facts['stage']='ready'
                elif facts['stage']=='selecting' and startup.sending_ready:
                    assert smoke_route
                    facts['reopened_seeded_main']=startup._navigation.ref.conversation_id.value=='e'*32
                    assert facts['reopened_seeded_main']
                    facts['stage']='ready'
                elif facts['stage']=='ready' and startup.sending_ready:
                    selection=window.persistence_product.binding.selection
                    facts['ready_text_only']=startup._navigation.activation.plan.is_text_only
                    registration.write_text(json.dumps(dict(store_id=actual_store.store_id,
                        conversation_id=selection.conversation.conversation_id.value)))
                    QTest.keyClicks(window.message_input,'synthetic full wrapper input')
                    window.setWindowTitle(window.windowTitle()+' OpenAI / Real (bounded trial)')
                    facts['stage']='sending'
                    QTest.mousePress(window.send_button,Qt.MouseButton.LeftButton)
                    assert window.send_button.isDown()
                    QTest.qWait(180)
                    facts['down_after_hold']=window.send_button.isDown()
                    assert facts['down_after_hold']
                    QTest.mouseRelease(window.send_button,Qt.MouseButton.LeftButton)
                    facts['send_clicks']+=1
                    facts['stage']='response'
                elif facts['stage']=='response' and (wrapper.EVIDENCE/'gui-response-verification.json').is_file():
                    window.close()
                    if not close.is_closing:
                        QTest.mouseClick(window.persistence_product.ux.begin_close_button,Qt.MouseButton.LeftButton)
                    assert close.is_closing
                    facts['stage']='closing'
            except Exception as error:
                facts['failures'].append(dict(stage=facts['stage'],kind=type(error).__name__))
                (directory/'probe-failure.json').write_text(json.dumps(facts))
                timer.stop()
        timer=QTimer(app)
        timer.setInterval(10)
        timer.timeout.connect(tick)
        timer.start()
        return app.exec()
    scoped_live_trial.main=main
    result=wrapper.run('resume')
    facts.update(result=result,wire_calls=len(wire))
    (directory/'probe-result.json').write_text(json.dumps(facts))
    assert result==(2 if text_only else 0) and not facts['failures'] and facts['send_clicks']==len(wire)==1
    print(json.dumps(facts),flush=True)
    return 0  # Negative text-only case expects the Speech-required observer's exit2.


if __name__=='__main__':
    raise SystemExit(run(Path(sys.argv[1]),smoke_route='--smoke-route' in sys.argv[2:],
        delay_seconds=65 if '--delayed' in sys.argv[2:] else 0,text_only='--text-only' in sys.argv[2:]))
