"""Normal conversation CLI. Live selection remains CLOSED before key/store I/O."""
import sys

def main(argv=None):
    from app.s4.__main__ import _Parser
    parser=_Parser(description="Puella Partner — キャラクター会話")
    parser.add_argument("--data-dir",required=True,help="新しい通常会話の保存先。旧データは指定しない")
    parser.add_argument("--create",action="store_true",help="未作成の保存先だけを新規作成")
    parser.add_argument("--mode",choices=("fake","http-offline","openai"),default="fake")
    args=parser.parse_args(argv)
    if args.mode=="openai":
        parser.exit(2,"実通信入口はCLOSEDです。資格情報取得・保存先作成・通信は行いません。\n")
    from .storage import NormalTarget
    try:
        target=NormalTarget.prepare(args.data_dir,create=args.create)
    except Exception:
        parser.exit(2,"会話保存先を確認できません。既存データは置換しません。\n")
    from PySide6.QtWidgets import QApplication
    from app.s1.window import SleepFilter
    from .controller import NormalController
    from .window import NormalWindow
    app=QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    controller=NormalController(target,mode=args.mode,parent=app)
    window=NormalWindow(controller)
    sleep_filter=SleepFilter(controller)
    app.installNativeEventFilter(sleep_filter)
    controller.closed.connect(app.quit)
    window.show()
    try:
        return app.exec()
    finally:
        app.removeNativeEventFilter(sleep_filter)

if __name__=="__main__":
    raise SystemExit(main())
