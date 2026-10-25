"""Fixed composition of existing owners, no creation/copy/source activation CLI."""
import hashlib
import json
from pathlib import Path

from app.smoke.tts_real_entry import RealTtsLaunch, RealTtsNotAuthorized


def compose_first_trial(app, launch, *, composition_observer=None):
    # Before Qt imports, path observations, Store/Media/Worker allocation.
    if type(launch) is not RealTtsLaunch or not launch.admitted():
        raise RealTtsNotAuthorized()
    from app.services.offline_responses import FirstTtsTrialStream
    plan=json.loads(launch.plan_bytes)
    if plan['text_sha256']!=hashlib.sha256(FirstTtsTrialStream.TEXT.encode()).hexdigest():
        raise RealTtsNotAuthorized()
    from app.smoke.paths import SmokePaths
    paths=SmokePaths(plan['root']) # Prepared private root only; never prepare/adopt.
    return _compose(app,paths,launch.tts_options(),real_plan=plan,
                    composition_observer=composition_observer)


def compose_fake_first_trial(app, paths, *, composition_observer=None):
    from app.smoke.paths import SmokePaths
    if type(paths) is not SmokePaths:raise ValueError('explicit isolated Fake paths required')
    from app.services.tts_service import TtsFakeWorkerLaunch
    return _compose(app,paths,TtsFakeWorkerLaunch.native_contract_tests().tts_options(),
                    composition_observer=composition_observer)


def _compose(app,paths,tts_options,*,real_plan=None,composition_observer=None):
    from app.main import compose_persistent_application
    from app.services.conversation_store import ConversationStore
    from app.services.openai_chat_service import OpenAIChatService
    from app.smoke.paths import load_catalogue
    from app.smoke.tts_trial_observer import FirstTrialObserver
    paths.validate()
    catalogue,voices=load_catalogue(paths)
    if len(catalogue[0])!=1:raise ValueError('single synthetic Character required')
    if real_plan is not None:
        profile=voices.load_resolved(catalogue[0][0].voice_profile_id)
        if Path(profile.neutral.reference_audio)!=Path(real_plan['voice']['reference']):
            raise RealTtsNotAuthorized()
    audio={}
    if real_plan is None:
        from app.smoke.fakes import FakeMediaPlayer
        audio=dict(audio_output=object(),media_player_factory=FakeMediaPlayer)
    # Existing ProductComposition retains each QObject before __init__.
    graph=compose_persistent_application(app,catalogue[0][0],
        persistence_store=ConversationStore(app_root=paths.app),settings_path=paths.settings,
        character_catalogue=catalogue,voice_profile_loader=voices,legacy_project_root=paths.root,
        composition_observer=composition_observer,
        chat_service=OpenAIChatService.offline_fake(first_tts_trial=True),
        tts_options=dict(tts_options,output_dir=paths.wav),audio_options=audio)
    try:
        observer=FirstTrialObserver(graph[0])
        return graph,observer
    except BaseException:
        graph[0].product_composition.abort_factory()
        raise
