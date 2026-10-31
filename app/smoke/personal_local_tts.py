"""Explicit Offline composition of the existing persistent application owners."""
from app.services.personal_local_tts import PersonalLocalTtsLaunch


def compose_offline_local(app, paths, launch, *, composition_observer=None):
    # Reject before Store, output, GUI, runtime or model effects.
    if type(launch) is not PersonalLocalTtsLaunch or not launch.admitted() or launch.config.root != paths.root:
        raise ValueError('offline local TTS not admitted')
    from app.main import compose_persistent_application
    from app.services.conversation_store import ConversationStore
    from app.services.openai_chat_service import OpenAIChatService
    from app.smoke.paths import SmokePaths, load_catalogue
    from app.smoke.fakes import FakeMediaPlayer
    if type(paths) is not SmokePaths:
        raise ValueError('synthetic paths required')
    paths.validate()
    catalogue, voices = load_catalogue(paths)
    return compose_persistent_application(app, catalogue[0][0],
        persistence_store=ConversationStore(app_root=paths.app), settings_path=paths.settings,
        character_catalogue=catalogue, voice_profile_loader=voices, legacy_project_root=paths.root,
        composition_observer=composition_observer, chat_service=OpenAIChatService.offline_fake(),
        tts_options=launch.tts_options(),
        audio_options=dict(audio_output=object(), media_player_factory=FakeMediaPlayer))


def observe_completion(window, runs, outputs, generated):
    """Passive independent outcomes. No cleanup, acknowledgement or authority.

    Caller-owned generated/outputs/runs are bounded test evidence. This function
    does not turn silence, direct exit or semantic completion into tree return.
    """
    product = window.product_composition
    persistence = window.persistence_product
    physical = bool(runs) and all(run.observe()[0].complete for run in runs)
    storage = persistence.shutdown.observe().settled
    wav = bool(outputs) and all(not path.exists() for path in outputs) and product.tts.owned_wav_registry_closed
    return dict(generated=generated, storage_settled=storage, wav_settled=wav,
        physical_return=physical, qt_disposed=product.qt_disposed,
        native_failures=any(run.observe()[0].primary_failure or run.observe()[0].cleanup_errors for run in runs),
        real_tts='NO_GO')  # No aggregate success: settlement is not a successful save.


def compose_offline_first_trial(app, paths, launch, *, composition_observer=None):
    """One synthetic Session/Turn, same persistent owners and FakeMedia."""
    from app.services.personal_local_trial import is_trial, TEXT
    if not is_trial(launch) or not launch.admitted() or launch.config.root_path != paths.root:
        raise ValueError('synthetic first trial not admitted')
    from app.services.offline_responses import FirstTtsTrialStream
    if FirstTtsTrialStream.TEXT != TEXT:raise ValueError('fixed trial text mismatch')
    from app.services.openai_chat_service import OpenAIChatService
    # Same factory; the old Fake-only public composition remains exact-typed.
    from app.main import compose_persistent_application
    from app.services.conversation_store import ConversationStore
    from app.smoke.paths import SmokePaths, load_catalogue
    from app.smoke.fakes import FakeMediaPlayer
    if type(paths) is not SmokePaths:raise ValueError('synthetic paths required')
    paths.validate()
    catalogue, voices = load_catalogue(paths)
    if len(catalogue[0]) != 1:raise ValueError('single trial Character required')
    return compose_persistent_application(app, catalogue[0][0],
        persistence_store=ConversationStore(app_root=paths.app), settings_path=paths.settings,
        character_catalogue=catalogue, voice_profile_loader=voices, legacy_project_root=paths.root,
        composition_observer=composition_observer, chat_service=OpenAIChatService.offline_fake(first_tts_trial=True),
        tts_options=launch.tts_options(), audio_options=dict(audio_output=object(), media_player_factory=FakeMediaPlayer))
