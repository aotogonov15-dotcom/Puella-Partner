"""Exact observation wrapper, real Qt/Store/owners; only scope/native paths/provider are synthetic."""
import json
import os
from pathlib import Path
import sys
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


def run(directory):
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
    catalogue,voices=load_catalogue(paths)
    service=OpenAIChatService.offline_fake()
    wire=[]
    stream=service._client.stream
    def counted(**kwargs):
        wire.append(True)
        return stream(**kwargs)
    service._client.stream=counted
    store=ConversationStore(app_root=paths.app)
    tts=TtsService(output_dir=paths.wav,parent=app,**worker_launch(paths).tts_options())
    player=AudioPlayer(audio_output=object(),media_player_factory=FakeMediaPlayer,parent=app)
    namespace=dict(__name__='app.smoke.scoped_activation',compose=compose_persistent_application,
        app=app,profile=catalogue[0][0],store=store,paths=paths,catalogue=catalogue,voices=voices,
        service=service,tts=tts,player=player)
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
        def tick():
            try:
                if facts['stage']=='startup' and startup.settings is not None and startup._start_result is not None:
                    if startup.page=='title': QTest.mouseClick(startup.title_screen.enter,Qt.MouseButton.LeftButton)
                    startup.select_character(startup.profiles['smoke-test'],text_only=False)
                    facts['stage']='selecting'
                elif facts['stage']=='selecting' and startup.page=='create_main':
                    startup.create_main()
                    facts['stage']='ready'
                elif facts['stage']=='ready' and startup.sending_ready:
                    selection=window.persistence_product.binding.selection
                    registration.write_text(json.dumps(dict(store_id=store.store_id,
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
    assert result==0 and not facts['failures'] and facts['send_clicks']==len(wire)==1
    print(json.dumps(facts),flush=True)
    return result


if __name__=='__main__':
    raise SystemExit(run(Path(sys.argv[1])))
