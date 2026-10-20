"""明示root必須のfake-only Launcher。実API/TTSの起動経路は提供しない。"""

import argparse
import os

from app.smoke.paths import SmokePaths, load_catalogue


def configure_environment(paths):
    environment = paths.environment()
    for key in list(os.environ):
        if key.upper().startswith(("OPENAI_", "HF_", "HUGGING", "PYTHON", "TORCH", "NUMBA")):
            os.environ.pop(key, None)
    os.environ.update(environment)
    import tempfile
    tempfile.tempdir = str(paths.temp)


def compose_smoke(app, paths, *, model, max_output_tokens, trial_service=None):
    from app.main import compose_persistent_application
    from app.services.conversation_store import ConversationStore
    from app.services.openai_chat_service import OpenAIChatService
    from app.smoke.budget import RequestBudget
    from app.smoke.fakes import FakeClient, FakeMediaPlayer
    from app.smoke.worker_launch import worker_launch
    from app.models.model_capacity import CAPACITY

    if not isinstance(model, str) or not model.strip():
        raise ValueError("explicit model required")
    if type(max_output_tokens) is not int or max_output_tokens <= 0:
        raise ValueError("explicit positive output token limit required")
    if model != CAPACITY.model or max_output_tokens != CAPACITY.output_reservation:
        raise ValueError("smoke requires the current text Responses capacity contract")
    catalogue, voices = load_catalogue(paths)
    launch = worker_launch(paths)
    service = trial_service or OpenAIChatService(client=FakeClient(), model_name=model, store=False,
        max_output_tokens=max_output_tokens, before_send=RequestBudget(paths).reserve,
        reasoning_effort="minimal")
    # Runtime construction also stays in the existing composition custody:
    # provide options via the product factory, never build a second owner.
    return compose_persistent_application(app, catalogue[0][0],
        persistence_store=ConversationStore(app_root=paths.app,
            startup_guard=paths.store_boundary if trial_service is not None else None), settings_path=paths.settings,
        character_catalogue=catalogue, voice_profile_loader=voices, legacy_project_root=paths.root,
        portrait_path=paths.assets / "synthetic-portrait.png",
        chat_service=service, tts_options=dict(output_dir=paths.wav, **launch.tts_options()),
        audio_options=dict(audio_output=object(), media_player_factory=FakeMediaPlayer))


def run_smoke(app, paths, *, model, max_output_tokens):
    window, *_ = compose_smoke(app, paths, model=model, max_output_tokens=max_output_tokens)
    composition = window.product_composition
    try:
        window.show()
        return app.exec()
    except BaseException:
        if not composition.qt_disposed:
            # Hand launch failure back to the same custody/AppClose owner.
            composition.abort_factory()
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--max-output-tokens", required=True, type=int)
    parser.add_argument("--fake", action="store_true", required=True)
    args = parser.parse_args(argv)
    if args.max_output_tokens <= 0 or not args.model.strip():
        parser.error("explicit model and positive output token limit required")
    try:
        paths = SmokePaths(args.root).prepare()
        # Entry point is a dedicated process; configure cache/temp before Qt
        # and provider imports. Never load .env or copy production settings.
        configure_environment(paths)
        paths.diagnostic("fake_start")
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        code = run_smoke(app, paths, model=args.model, max_output_tokens=args.max_output_tokens)
        paths.diagnostic("fake_end")
        return code
    except Exception:
        # Exception chains may contain asset paths or input; no traceback log.
        parser.exit(2, "Smoke startup refused; isolated configuration unavailable.\n")


if __name__ == "__main__":
    raise SystemExit(main())
