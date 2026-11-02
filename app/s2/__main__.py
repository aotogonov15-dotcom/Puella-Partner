"""S2 GUI entry. Real requests remain unavailable; no credential lookup exists."""
import argparse
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(description="Puella Partner S2 / Offline LLM接続検証")
    parser.add_argument("--sandbox", required=True, help="合成データ専用のS1/S2試験保存先")
    parser.add_argument("--create", action="store_true")
    parser.add_argument("--provider", choices=("fake", "openai-offline", "openai"), default="fake")
    parser.add_argument("--model", default="offline-test-model", help="Offline要求へ固定するモデル名")
    parser.add_argument("--max-output-tokens", type=int, default=4096)
    args = parser.parse_args(argv)
    if args.provider == "openai":
        parser.exit(2, "実OpenAI API入口はCLOSEDです。キーの読取り・client生成・通信は行いません。\n")
    from app.models.llm_settings import LLMSettings
    from app.s1.storage import Sandbox
    try:
        settings = LLMSettings(model=args.model, max_output_tokens=args.max_output_tokens)
        if args.provider != "fake":
            settings.validate()
        target = Sandbox.prepare(args.sandbox, create=args.create)
    except Exception:
        parser.exit(2, "要求設定または試験保存先を確認できません。既存データは置換しません。\n")
    from PySide6.QtWidgets import QApplication
    from app.s1.window import ConversationWindow, SleepFilter
    from .composition import create_controller
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    controller = create_controller(target, provider=args.provider, settings=settings, parent=app)
    window = ConversationWindow(controller)
    window.setWindowTitle("Puella Partner — S2 " + controller.provider_label)
    sleep_filter = SleepFilter(controller)
    app.installNativeEventFilter(sleep_filter)
    controller.closed.connect(app.quit)
    window.show()
    result = app.exec()
    app.removeNativeEventFilter(sleep_filter)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
