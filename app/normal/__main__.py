"""Normal GUI entry; paid access always starts disabled for this process."""
import sys


def main(argv=None):
    from app.s4.__main__ import _Parser
    parser = _Parser(description="Puella Partner — キャラクター会話")
    parser.add_argument("--data-dir", help="新しい通常会話の保存先。旧データは指定しない")
    parser.add_argument("--create", action="store_true", help="未作成の保存先だけを新規作成")
    parser.add_argument("--mode", choices=("fake", "http-offline", "openai"), default="fake")
    args = parser.parse_args(argv)
    if args.create and args.data_dir is None:
        parser.error("create_requires_data_dir")
    target = None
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
        from .launch import choose_target
        target = choose_target()
        if target is None:
            return 0
    from app.s1.window import SleepFilter
    from .controller import NormalController
    from .session_runtime import SessionRuntime
    from .window import NormalWindow
    controller = NormalController(target, mode=args.mode, runtime=SessionRuntime(), parent=app)
    window = NormalWindow(controller)
    sleep_filter = SleepFilter(controller)
    app.installNativeEventFilter(sleep_filter)
    controller.closed.connect(app.quit)
    window.show()
    try:
        return app.exec()
    finally:
        app.removeNativeEventFilter(sleep_filter)


if __name__ == "__main__":
    raise SystemExit(main())
