"""S2 composition: reuse S1 owners, inject only LLM/profile boundaries."""
from functools import partial

from app.models.character_profile import CharacterProfile
from app.models.llm_settings import LLMSettings
from app.s1.controller import ConversationController
from app.s1.model import CHARACTERS
from app.llm.generation import ResponsesGeneration
from app.llm.offline import OfflineResponsesClient
from app.llm.responses import live_client_factory, prepare_request


def synthetic_profiles():
    return {cid: CharacterProfile(cid, name, "私", [persona], ["自然な日本語で話す"],
                                  "合成データによる試験会話", ["入力へ簡潔に返答する"])
            for cid, name, persona in CHARACTERS}


def create_controller(target, *, provider="openai-offline", settings=None, profiles=None,
                      client_factory=None, **options):
    profiles = synthetic_profiles() if profiles is None else profiles
    def character_source(character_id):
        profile = profiles[character_id]
        if profile.character_id != character_id:
            raise ValueError("character_identity")
        return profile.display_name, profile.build_instructions()
    if provider == "fake":
        return ConversationController(target, character_source=character_source, **options)
    factory = client_factory or (OfflineResponsesClient if provider == "openai-offline" else live_client_factory)
    return ConversationController(target, provider=provider,
        llm_settings=settings or LLMSettings(model="offline-test-model"),
        character_source=character_source, request_preparer=prepare_request,
        generation_factory=partial(ResponsesGeneration, client_factory=factory), **options)
