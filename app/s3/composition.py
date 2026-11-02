"""S3 composes the same S1 state/storage owner with an explicit HTTP seam."""
from app.llm.responses import LLMFailure
from app.s2.composition import create_controller as create_s2_controller


def create_controller(target, *, provider="http-offline", settings=None,
                      client_factory=None, **options):
    if provider == "openai":
        raise LLMFailure("not_authorized")
    if provider not in ("fake", "openai-offline", "http-offline"):
        raise ValueError("provider")
    if provider == "http-offline":
        from app.llm.http_offline import synthetic_client_factory
        return create_s2_controller(target, provider="openai-http-offline", settings=settings,
            client_factory=client_factory or synthetic_client_factory, **options)
    return create_s2_controller(target, provider=provider, settings=settings,
                                client_factory=client_factory, **options)
