"""Launch only the new isolated Fake path, without importing legacy composition."""
import argparse
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(description="Puella Partner S1 / 合成データ専用Fake会話")
    parser.add_argument("--sandbox", required=True, help="明示したS1試験保存先（既存実データは指定しない）")
    parser.add_argument("--create", action="store_true", help="新規ディレクトリに試験保存先を作成（初回だけ）")
    args = parser.parse_args(argv)
    from .storage import Sandbox
    try:
        target = Sandbox.prepare(args.sandbox, create=args.create)
    except Exception:
        parser.exit(2, "S1試験保存先を確認できません。新規作成は未作成のディレクトリだけ、再起動は識別済み試験保存先だけを指定してください。\n")
    from PySide6.QtWidgets import QApplication
    from .controller import ConversationController
    from .window import ConversationWindow, SleepFilter
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    controller = ConversationController(target, parent=app)
    window = ConversationWindow(controller)
    sleep_filter = SleepFilter(controller)
    app.installNativeEventFilter(sleep_filter)
    controller.closed.connect(app.quit)
    window.show()
    result = app.exec()
    app.removeNativeEventFilter(sleep_filter)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
