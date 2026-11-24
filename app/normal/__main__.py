"""Normal GUI entry; paid access always starts disabled for this process."""
import sys


def main(argv=None, *, managed_voice=None, voice_runtime=None, _composition=None):
    from app.s4.__main__ import _Parser
    parser = _Parser(description="Puella Partner — キャラクター会話")
    parser.add_argument("--data-dir", help="新しい通常会話の保存先。旧データは指定しない")
    parser.add_argument("--create", action="store_true", help="未作成の保存先だけを新規作成")
    parser.add_argument("--mode", choices=("fake", "http-offline", "openai"), default="fake")
    args = parser.parse_args(argv)
    if args.create and args.data_dir is None:
        parser.error("create_requires_data_dir")
    if _composition is not None and (args.data_dir is not None or args.mode != "http-offline"
                                     or managed_voice is None):
        raise ValueError("normal_composition_refused")
    if voice_runtime is not None:
        from .managed_voice import ManagedVoiceRuntime
        if type(voice_runtime) is not ManagedVoiceRuntime or managed_voice is not None:
            raise ValueError("managed_voice_runtime_refused")
    if managed_voice is not None:
        from .managed_voice import ManagedVoiceConnection
        if type(managed_voice) is not ManagedVoiceConnection:
            raise ValueError("managed_voice_connection_refused")
    target = None
    startup_preferences = None
    startup_destination = "conversation"
    if args.data_dir is not None:
        from .storage import NormalTarget
        try:
            target = NormalTarget.prepare(args.data_dir, create=args.create)
        except Exception:
            parser.exit(2, "会話保存先を確認できません。既存データは置換しません。\n")
    from PySide6.QtWidgets import QApplication
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    if target is None:
        from .launch import choose_initial_target
        from .startup import StartupPreferences, default_startup_path
        if _composition is None:
            try:
                startup_preferences = StartupPreferences(default_startup_path())
            except Exception:
                # Optional convenience state never prevents explicit data selection.
                startup_preferences = None
            target, startup_destination = choose_initial_target(preferences=startup_preferences)
        else:
            startup_preferences = StartupPreferences(_composition.startup_path)
            _composition.check_startup(startup_preferences)
            target, startup_destination = choose_initial_target(preferences=startup_preferences, allow_manual=False)
        if target is None:
            return 0
    registered_voice_notice = ""
    unavailable = "この保存先の登録音声接続を確認できません。テキスト会話は利用できます。"
    if voice_runtime is None and managed_voice is None and startup_preferences is not None:
        from .local_voice_runtime import installed_voice_runtime
        from .tts_worker import TtsWorkerError
        try:
            voice_runtime = installed_voice_runtime(startup_preferences.path)
        except (OSError, TypeError, ValueError, TtsWorkerError):
            registered_voice_notice = unavailable
    if voice_runtime is not None:
        try:
            managed_voice = voice_runtime.bind(target)
        except ValueError:
            registered_voice_notice = unavailable
    if managed_voice is not None and (not managed_voice.matches_target(target.root, target.store_id)
            or (args.data_dir is None and managed_voice.store_id is None)):
        # Startup navigation can choose a backup or an unrelated store. Keep the
        # caller's process-local connection bound to its original destination.
        managed_voice = None
        registered_voice_notice = unavailable
    from app.s1.window import SleepFilter
    from .controller import NormalController
    from .session_runtime import SessionRuntime
    from .window import NormalWindow
    voice_options = {"managed_voice": managed_voice} if managed_voice is not None else {}
    controller_factory = NormalController if _composition is None else _composition.make_controller
    window_factory = NormalWindow if _composition is None else _composition.make_window
    controller = controller_factory(target, mode=args.mode, runtime=SessionRuntime(), parent=app, **voice_options)
    if startup_preferences is not None:
        from .startup import remember_when_ready
        remember_when_ready(controller, startup_preferences)
    sleep_filter = SleepFilter(controller)
    app.installNativeEventFilter(sleep_filter)
    controller.closed.connect(app.quit)
    try:
        try:
            window = window_factory(controller, data_destination_guard=(
                startup_preferences.check_target if startup_preferences is not None else None),
                startup_preferences=startup_preferences, startup_destination=startup_destination,
                distinguish_audio_stop=True, direct_registered_voice=True, registered_voice_notice=registered_voice_notice)
            window.show()
        except Exception:
            if _composition is None:
                raise
            _composition.fail("s51_window_unconfirmed")
            controller.begin_close()
        return app.exec()
    finally:
        app.removeNativeEventFilter(sleep_filter)


if __name__ == "__main__":
    raise SystemExit(main())
